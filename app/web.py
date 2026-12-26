"""FastAPI web entrypoint for Jajaki."""

from __future__ import annotations

import hmac
import secrets
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from queue import Empty, LifoQueue
from typing import Annotated, Any

import psycopg
from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from app import outbox
from app.auth import (
    SESSION_COOKIE,
    LoginRateLimiter,
    make_session_token,
    verify_password,
    verify_session_token,
)
from app.config import Settings
from app.contacts import normalize_email, normalize_phone_id
from app.crawler import CrawlResult, FetchFailedError, crawl_website
from app.db import (
    DashboardCounts,
    LeadInput,
    approve_all_drafts,
    check_db_health,
    count_places_requests_today,
    create_campaign,
    get_campaign,
    get_connection,
    get_dashboard_counts,
    get_lead,
    is_suppressed,
    list_campaigns,
    list_leads,
    list_leads_with_email,
    list_outbox,
    list_suppressions,
    log_lead_event,
    record_places_request,
    record_wa_opt_in,
    refresh_place_lead,
    save_enriched_email,
    update_lead_user_fields,
    upsert_leads,
)
from app.gmail import DemoSender, GmailSender, Sender
from app.gmaps import ScrapeEmptyError, scrape_gmaps_page
from app.leads import MAX_CSV_BYTES, export_leads_csv, parse_csv_bytes
from app.netguard import BlockedURL
from app.overpass import (
    AREA_PRESETS,
    AreaTooLargeError,
    InvalidQueryError,
    UpstreamBusyError,
    fetch_overpass,
    overpass_to_lead_inputs,
)
from app.places import (
    PlacesDeniedError,
    PlacesQuotaExceededError,
    fetch_place_details,
    search_places,
)
from app.templating import render as render_body
from app.templating import render_subject
from app.tracking import GIF_1X1, parse_tracking_token, record_open
from app.whatsapp import (
    CloudSendResult,
    TemplateNotApprovedError,
    WhatsAppCloudClient,
    WhatsAppError,
    build_manual_wa_link,
)
from app.worker import run_worker_batch

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
CSRF_COOKIE = "jajaki_csrf"
OverpassFetcher = Callable[[str, str], dict[str, Any]]
WebsiteCrawler = Callable[[str], CrawlResult]
PlacesSearcher = Callable[[str], list[LeadInput]]
PlacesRefresher = Callable[[str], LeadInput]
GmapsScraper = Callable[[str], list[LeadInput]]
WaCloudSender = Callable[[str, str, str], CloudSendResult]


def _error_response(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"error": {"code": code, "message": message}})


def _wants_json(request: Request, fmt: str | None = None) -> bool:
    if fmt == "json":
        return True
    accept = request.headers.get("accept", "")
    return "application/json" in accept and "text/html" not in accept


def _extract_host(host_header: str) -> str:
    raw = host_header.strip().lower()
    if raw.startswith("["):
        return raw.split("]", 1)[0] + "]"
    return raw.split(":", 1)[0]


def create_app(
    settings: Settings | None = None,
    *,
    overpass_fetcher: OverpassFetcher | None = None,
    website_crawler: WebsiteCrawler | None = None,
    places_searcher: PlacesSearcher | None = None,
    places_refresher: PlacesRefresher | None = None,
    gmaps_scraper: GmapsScraper | None = None,
    wa_cloud_sender: WaCloudSender | None = None,
    email_sender: Sender | None = None,
) -> FastAPI:
    cfg = settings or Settings.from_env()
    application = FastAPI(title="Jajaki")
    application.state.settings = cfg
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    login_limiter = LoginRateLimiter()
    conn_pool: LifoQueue[psycopg.Connection] = LifoQueue(maxsize=4)

    @contextmanager
    def _db_conn() -> Iterator[psycopg.Connection]:
        conn: psycopg.Connection | None = None
        try:
            candidate = conn_pool.get_nowait()
            if not candidate.closed:
                conn = candidate
        except Empty:
            pass
        if conn is None:
            conn = get_connection(cfg.database_url)
        try:
            yield conn
        except psycopg.Error:
            conn.close()
            raise
        else:
            if not conn.closed:
                try:
                    conn_pool.put_nowait(conn)
                except Exception:  # noqa: BLE001
                    conn.close()

    @application.middleware("http")
    async def check_host_and_auth(request: Request, call_next: Callable[..., Any]) -> Response:
        host = _extract_host(request.headers.get("host", ""))
        if cfg.allowed_hosts and host not in cfg.allowed_hosts:
            return _error_response(403, "HOST_NOT_ALLOWED", "Header Host tidak diizinkan.")
        path = request.url.path
        if cfg.auth_required and path not in {"/health", "/login"} and not path.startswith("/t/"):
            session_cookie = request.cookies.get(SESSION_COOKIE, "")
            if verify_session_token(session_cookie, cfg.secret_key) is None:
                if request.method == "GET" and "text/html" in request.headers.get("accept", ""):
                    return RedirectResponse(url="/login", status_code=303)
                return _error_response(401, "AUTH_REQUIRED", "Silakan masuk terlebih dahulu.")
        return await call_next(request)

    @application.exception_handler(HTTPException)
    async def http_exception_handler(_request: Request, exc: HTTPException) -> JSONResponse:
        if isinstance(exc.detail, dict) and "code" in exc.detail:
            return JSONResponse(status_code=exc.status_code, content={"error": exc.detail})
        return _error_response(exc.status_code, "HTTP_ERROR", str(exc.detail))

    async def verify_csrf(request: Request) -> None:
        if not cfg.enforce_csrf:
            return
        cookie_token = request.cookies.get(CSRF_COOKIE, "")
        submitted = request.headers.get("x-csrf-token", "")
        if not submitted:
            content_type = request.headers.get("content-type", "")
            if "form" in content_type or "multipart" in content_type:
                form = await request.form()
                raw_val = form.get("csrf_token", "")
                submitted = raw_val if isinstance(raw_val, str) else ""
        if not cookie_token or not submitted or not hmac.compare_digest(cookie_token, submitted):
            raise HTTPException(
                status_code=403,
                detail={"code": "CSRF_INVALID", "message": "Token CSRF tidak valid atau hilang."},
            )

    csrf_dep = Depends(verify_csrf)

    def _render_html(request: Request, name: str, context: dict[str, Any]) -> HTMLResponse:
        token = request.cookies.get(CSRF_COOKIE) or secrets.token_hex(32)
        response = templates.TemplateResponse(
            request=request,
            name=name,
            context={**context, "csrf_token": token},
        )
        if CSRF_COOKIE not in request.cookies:
            response.set_cookie(CSRF_COOKIE, token, httponly=False, samesite="lax")
        return response

    def _fetch_osm(area: str, category: str) -> dict[str, Any]:
        if overpass_fetcher is not None:
            return overpass_fetcher(area, category)
        return fetch_overpass(area, category, cache_dir=cfg.cache_dir)

    def _crawl(url: str) -> CrawlResult:
        if website_crawler is not None:
            return website_crawler(url)
        return crawl_website(url)

    def _search_places(query: str) -> list[LeadInput]:
        if places_searcher is not None:
            return places_searcher(query)
        return search_places(query, api_key=cfg.places_api_key)

    def _refresh_place(place_id: str) -> LeadInput:
        if places_refresher is not None:
            return places_refresher(place_id)
        return fetch_place_details(place_id, api_key=cfg.places_api_key)

    def _scrape_gmaps(query: str) -> list[LeadInput]:
        if gmaps_scraper is not None:
            return gmaps_scraper(query)
        return scrape_gmaps_page(query)

    def _send_wa_cloud(to_number: str, template_name: str, language_code: str) -> CloudSendResult:
        if wa_cloud_sender is not None:
            return wa_cloud_sender(to_number, template_name, language_code)
        client = WhatsAppCloudClient(
            phone_number_id=cfg.wa_phone_number_id,
            access_token=cfg.wa_access_token,
        )
        return client.send_template(
            to_number=to_number,
            template_name=template_name,
            language_code=language_code,
        )

    @application.get("/health")
    def health() -> JSONResponse:
        if not check_db_health(cfg.database_url):
            return _error_response(503, "DB_UNAVAILABLE", "Database tidak dapat diakses.")
        return JSONResponse(
            status_code=200,
            content={"status": "ok", "database": "ok", "demo_mode": cfg.demo_mode},
        )

    @application.get("/", response_class=HTMLResponse)
    def index(request: Request) -> HTMLResponse:
        db_ok = check_db_health(cfg.database_url)
        counts = DashboardCounts()
        if db_ok:
            try:
                with get_connection(cfg.database_url) as conn:
                    counts = get_dashboard_counts(conn)
            except psycopg.Error:
                db_ok = False
        return _render_html(
            request,
            "index.html",
            {
                "db_ok": db_ok,
                "demo_mode": cfg.demo_mode,
                "daily_send_cap": cfg.daily_send_cap,
                "counts": counts,
            },
        )

    @application.post("/imports/osm", dependencies=[csrf_dep])
    def import_osm(
        area: Annotated[str, Form()],
        category: Annotated[str, Form()],
    ) -> JSONResponse:
        try:
            payload = _fetch_osm(area, category)
        except AreaTooLargeError as exc:
            return _error_response(400, "AREA_TOO_LARGE", str(exc))
        except InvalidQueryError as exc:
            return _error_response(400, "INVALID_INPUT", str(exc))
        except UpstreamBusyError as exc:
            return _error_response(503, "UPSTREAM_BUSY", str(exc))

        items = overpass_to_lead_inputs(payload, category=category.strip().lower())
        try:
            with get_connection(cfg.database_url) as conn:
                stats = upsert_leads(conn, items)
        except psycopg.Error:
            return _error_response(503, "DB_UNAVAILABLE", "Database tidak dapat diakses.")

        return JSONResponse(
            status_code=200,
            content={
                "source": "osm",
                "inserted": stats.inserted,
                "updated": stats.updated,
                "total": len(items),
                "attribution": "© OpenStreetMap contributors",
            },
        )

    @application.post("/imports/csv", dependencies=[csrf_dep])
    async def import_csv(file: Annotated[UploadFile, File()]) -> JSONResponse:
        raw = await file.read(MAX_CSV_BYTES + 1)
        try:
            parsed = parse_csv_bytes(raw)
        except ValueError as exc:
            return _error_response(400, "FILE_INVALID", str(exc))

        items = [
            LeadInput(
                source="csv",
                source_ref=row.source_ref,
                name=row.name,
                category=row.category,
                address=row.address,
                city=row.city,
                website=row.website,
                phone=row.phone,
                email=row.email,
                email_source="csv" if row.email else None,
            )
            for row in parsed.rows
        ]
        try:
            with get_connection(cfg.database_url) as conn:
                stats = upsert_leads(conn, items)
        except psycopg.Error:
            return _error_response(503, "DB_UNAVAILABLE", "Database tidak dapat diakses.")

        return JSONResponse(
            status_code=200,
            content={
                "source": "csv",
                "inserted": stats.inserted,
                "updated": stats.updated,
                "rejected": [{"row_number": r.row_number, "reason": r.reason} for r in parsed.rejected],
            },
        )

    @application.post("/imports/places", dependencies=[csrf_dep])
    def import_places(query: Annotated[str, Form()]) -> JSONResponse:
        clean_query = " ".join(query.split())
        if not clean_query:
            return _error_response(400, "INVALID_INPUT", "Kata kunci pencarian Places wajib diisi.")
        try:
            with get_connection(cfg.database_url) as conn:
                used_today = count_places_requests_today(conn)
        except psycopg.Error:
            return _error_response(503, "DB_UNAVAILABLE", "Database tidak dapat diakses.")

        if used_today >= cfg.places_daily_quota:
            return _error_response(429, "QUOTA_EXCEEDED", "Kuota harian Google Places telah tercapai.")

        try:
            items = _search_places(clean_query)
        except PlacesQuotaExceededError as exc:
            return _error_response(429, "QUOTA_EXCEEDED", str(exc))
        except PlacesDeniedError as exc:
            return _error_response(403, "PLACES_DENIED", str(exc))
        except ValueError as exc:
            return _error_response(400, "INVALID_INPUT", str(exc))

        try:
            with get_connection(cfg.database_url) as conn:
                stats = upsert_leads(conn, items)
                record_places_request(conn, f"search:{clean_query[:80]}")
        except psycopg.Error:
            return _error_response(503, "DB_UNAVAILABLE", "Database tidak dapat diakses.")

        return JSONResponse(
            status_code=200,
            content={
                "source": "places",
                "inserted": stats.inserted,
                "updated": stats.updated,
                "total": len(items),
                "attribution": "Powered by Google",
            },
        )

    @application.post("/leads/{lead_id}/refresh", dependencies=[csrf_dep])
    def refresh_lead(lead_id: int) -> JSONResponse:
        try:
            with get_connection(cfg.database_url) as conn:
                lead = get_lead(conn, lead_id)
                used_today = count_places_requests_today(conn)
        except psycopg.Error:
            return _error_response(503, "DB_UNAVAILABLE", "Database tidak dapat diakses.")

        if lead is None:
            return _error_response(404, "NOT_FOUND", "Prospek tidak ditemukan.")
        if lead.source != "places":
            return _error_response(400, "INVALID_INPUT", "Penyegaran hanya tersedia untuk prospek Places.")
        if used_today >= cfg.places_daily_quota:
            return _error_response(429, "QUOTA_EXCEEDED", "Kuota harian Google Places telah tercapai.")

        try:
            refreshed = _refresh_place(lead.source_ref)
        except PlacesQuotaExceededError as exc:
            return _error_response(429, "QUOTA_EXCEEDED", str(exc))
        except PlacesDeniedError as exc:
            return _error_response(403, "PLACES_DENIED", str(exc))

        try:
            with get_connection(cfg.database_url) as conn:
                refresh_place_lead(conn, lead_id, refreshed)
                record_places_request(conn, f"refresh:{lead.source_ref}")
                updated_lead = get_lead(conn, lead_id)
        except psycopg.Error:
            return _error_response(503, "DB_UNAVAILABLE", "Database tidak dapat diakses.")

        return JSONResponse(
            status_code=200,
            content={
                "lead_id": lead_id,
                "fetched_at": updated_lead.fetched_at.isoformat()
                if updated_lead and updated_lead.fetched_at
                else None,
            },
        )

    @application.post("/imports/gmaps", dependencies=[csrf_dep])
    def import_gmaps(query: Annotated[str, Form()]) -> JSONResponse:
        clean_query = " ".join(query.split())
        if not clean_query:
            return _error_response(400, "INVALID_INPUT", "Kata kunci pencarian Google Maps wajib diisi.")
        try:
            items = _scrape_gmaps(clean_query)
        except ScrapeEmptyError as exc:
            return _error_response(404, "SCRAPE_EMPTY", str(exc))
        except ValueError as exc:
            return _error_response(400, "INVALID_INPUT", str(exc))

        try:
            with get_connection(cfg.database_url) as conn:
                stats = upsert_leads(conn, items)
        except psycopg.Error:
            return _error_response(503, "DB_UNAVAILABLE", "Database tidak dapat diakses.")

        return JSONResponse(
            status_code=200,
            content={
                "source": "gmaps",
                "inserted": stats.inserted,
                "updated": stats.updated,
                "total": len(items),
            },
        )

    @application.get("/leads", response_model=None)
    def leads_page(
        request: Request,
        after: str | None = Query(default=None),
        size: int = Query(default=50),
        q: str | None = Query(default=None),
        format: str | None = Query(default=None),
    ) -> HTMLResponse | JSONResponse:
        after_id: int | None = None
        if after is not None and after.strip() != "":
            try:
                after_id = int(after)
            except ValueError:
                return _error_response(400, "BAD_CURSOR", "Parameter cursor 'after' tidak valid.")
            if after_id < 0:
                return _error_response(400, "BAD_CURSOR", "Parameter cursor 'after' tidak valid.")

        if not 1 <= size <= 200:
            return _error_response(400, "INVALID_INPUT", "Ukuran halaman harus antara 1 dan 200.")

        try:
            with _db_conn() as conn:
                items, next_cursor = list_leads(conn, after=after_id, size=size, q=q)
        except psycopg.Error:
            return _error_response(503, "DB_UNAVAILABLE", "Database tidak dapat diakses.")

        if _wants_json(request, format):
            return JSONResponse(
                status_code=200,
                content={
                    "items": [
                        {
                            "id": item.id,
                            "source": item.source,
                            "source_ref": item.source_ref,
                            "name": item.name,
                            "category": item.category,
                            "city": item.city,
                            "website": item.website,
                            "phone": item.phone,
                            "email": item.email,
                            "employees": item.employees,
                            "size_bucket": item.size_bucket,
                        }
                        for item in items
                    ],
                    "next_cursor": next_cursor,
                },
            )

        has_osm = any(item.source == "osm" for item in items)
        return _render_html(
            request,
            "leads.html",
            {
                "leads": items,
                "next_cursor": next_cursor,
                "q": q or "",
                "size": size,
                "presets": sorted(AREA_PRESETS.keys()),
                "has_osm": has_osm,
            },
        )

    @application.get("/leads/export.csv")
    def export_leads() -> Response:
        try:
            with get_connection(cfg.database_url) as conn:
                items, _ = list_leads(conn, size=200)
        except psycopg.Error:
            return _error_response(503, "DB_UNAVAILABLE", "Database tidak dapat diakses.")
        csv_body = export_leads_csv(
            [
                {
                    "name": item.name,
                    "source": item.source,
                    "city": item.city,
                    "email": item.email,
                    "phone": item.phone,
                    "website": item.website,
                    "size_bucket": item.size_bucket,
                }
                for item in items
            ]
        )
        return Response(
            content=csv_body,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="leads.csv"'},
        )

    @application.post("/leads/{lead_id}/enrich", dependencies=[csrf_dep])
    def enrich_lead(lead_id: int) -> JSONResponse:
        try:
            with get_connection(cfg.database_url) as conn:
                lead = get_lead(conn, lead_id)
        except psycopg.Error:
            return _error_response(503, "DB_UNAVAILABLE", "Database tidak dapat diakses.")

        if lead is None:
            return _error_response(404, "NOT_FOUND", "Prospek tidak ditemukan.")
        if not lead.website:
            return _error_response(400, "FETCH_FAILED", "Prospek tidak memiliki alamat website.")

        try:
            result = _crawl(lead.website)
        except BlockedURL as exc:
            return _error_response(400, "URL_BLOCKED", str(exc))
        except FetchFailedError as exc:
            return _error_response(502, "FETCH_FAILED", str(exc))

        chosen = result.emails[0] if result.emails else None
        try:
            with get_connection(cfg.database_url) as conn:
                save_enriched_email(conn, lead_id, chosen)
        except psycopg.Error:
            return _error_response(503, "DB_UNAVAILABLE", "Database tidak dapat diakses.")

        return JSONResponse(
            status_code=200,
            content={
                "lead_id": lead_id,
                "email": chosen,
                "emails_found": result.emails,
                "pages_fetched": result.pages_fetched,
                "blocked_by_robots": result.blocked_by_robots,
            },
        )

    @application.post("/leads/{lead_id}/opt-in", dependencies=[csrf_dep])
    def record_lead_opt_in(
        lead_id: int,
        note: Annotated[str, Form()] = "",
        wa_number: Annotated[str, Form()] = "",
    ) -> JSONResponse:
        clean_note = note.strip()
        if not clean_note:
            return _error_response(400, "NOTE_REQUIRED", "Catatan asal persetujuan WhatsApp wajib diisi.")

        normalized_wa: str | None = None
        if wa_number.strip():
            normalized_wa = normalize_phone_id(wa_number)
            if normalized_wa is None:
                return _error_response(400, "NOT_MOBILE", "Format nomor WhatsApp Indonesia tidak valid.")

        try:
            with get_connection(cfg.database_url) as conn:
                lead = get_lead(conn, lead_id)
                if lead is None:
                    return _error_response(404, "NOT_FOUND", "Prospek tidak ditemukan.")
                if normalized_wa is not None:
                    update_lead_user_fields(conn, lead_id, wa_number=normalized_wa)
                record_wa_opt_in(conn, lead_id, clean_note)
                log_lead_event(conn, lead_id, "wa_opt_in", clean_note)
        except psycopg.Error:
            return _error_response(503, "DB_UNAVAILABLE", "Database tidak dapat diakses.")

        return JSONResponse(status_code=200, content={"lead_id": lead_id, "wa_opt_in_note": clean_note})

    @application.get("/leads/{lead_id}/wa-link")
    def get_lead_wa_link(
        lead_id: int,
        message: str = Query(default="Halo, perkenalkan kami ingin berbagi informasi produk."),
    ) -> JSONResponse:
        try:
            with get_connection(cfg.database_url) as conn:
                lead = get_lead(conn, lead_id)
                if lead is None:
                    return _error_response(404, "NOT_FOUND", "Prospek tidak ditemukan.")
                if not lead.wa_number:
                    return _error_response(400, "NOT_MOBILE", "Prospek belum memiliki nomor WhatsApp.")
                if is_suppressed(conn, lead.wa_number, channel="whatsapp"):
                    return _error_response(403, "SUPPRESSED", "Nomor ini berada dalam daftar STOP WhatsApp.")
        except psycopg.Error:
            return _error_response(503, "DB_UNAVAILABLE", "Database tidak dapat diakses.")

        try:
            url = build_manual_wa_link(lead.wa_number, message)
        except ValueError as exc:
            return _error_response(400, "NOT_MOBILE", str(exc))

        return JSONResponse(
            status_code=200,
            content={
                "lead_id": lead_id,
                "wa_number": lead.wa_number,
                "url": url,
                "status": "opened_only",
            },
        )

    @application.post("/leads/{lead_id}/wa-cloud", dependencies=[csrf_dep])
    def send_lead_wa_cloud(
        lead_id: int,
        template_name: Annotated[str, Form()],
        language_code: Annotated[str, Form()] = "id",
    ) -> JSONResponse:
        try:
            with get_connection(cfg.database_url) as conn:
                lead = get_lead(conn, lead_id)
                if lead is None:
                    return _error_response(404, "NOT_FOUND", "Prospek tidak ditemukan.")
                if not lead.wa_number:
                    return _error_response(400, "NOT_MOBILE", "Prospek belum memiliki nomor WhatsApp.")
                if is_suppressed(conn, lead.wa_number, channel="whatsapp"):
                    return _error_response(403, "SUPPRESSED", "Nomor ini berada dalam daftar STOP WhatsApp.")
        except psycopg.Error:
            return _error_response(503, "DB_UNAVAILABLE", "Database tidak dapat diakses.")

        if cfg.demo_mode:
            return JSONResponse(
                status_code=200,
                content={
                    "lead_id": lead_id,
                    "template_name": template_name,
                    "message_id": "demo-wa",
                    "conversation_id": "demo-conv",
                    "demo_mode": True,
                },
            )

        try:
            res = _send_wa_cloud(lead.wa_number, template_name, language_code)
        except TemplateNotApprovedError as exc:
            return _error_response(400, "TEMPLATE_NOT_APPROVED", str(exc))
        except ValueError as exc:
            return _error_response(400, "NOT_MOBILE", str(exc))
        except WhatsAppError as exc:
            return _error_response(502, "WA_FAILED", str(exc))

        try:
            with get_connection(cfg.database_url) as conn:
                log_lead_event(
                    conn,
                    lead_id,
                    "wa_cloud_sent",
                    f"template={res.template_name} conv={res.conversation_id or '-'} msg={res.message_id}",
                )
        except psycopg.Error:
            pass

        return JSONResponse(
            status_code=200,
            content={
                "lead_id": lead_id,
                "template_name": res.template_name,
                "message_id": res.message_id,
                "conversation_id": res.conversation_id,
            },
        )

    @application.get("/campaigns", response_class=HTMLResponse)
    def campaigns_page(request: Request) -> HTMLResponse:
        try:
            with get_connection(cfg.database_url) as conn:
                campaigns = list_campaigns(conn)
                messages = list_outbox(conn, limit=100)
        except psycopg.Error:
            campaigns = []
            messages = []
        return _render_html(
            request,
            "campaigns.html",
            {"campaigns": campaigns, "messages": messages, "demo_mode": cfg.demo_mode},
        )

    @application.post("/campaigns", dependencies=[csrf_dep])
    def create_campaign_endpoint(
        name: Annotated[str, Form()],
        subject_template: Annotated[str, Form()],
        body_template: Annotated[str, Form()],
        sender_identity: Annotated[str, Form()] = "",
        contact_reason: Annotated[str, Form()] = "",
    ) -> JSONResponse:
        clean_sender = " ".join(sender_identity.split())
        clean_reason = " ".join(contact_reason.split())
        if not clean_sender or not clean_reason:
            return _error_response(
                400,
                "TEMPLATE_INVALID",
                "Identitas pengirim dan alasan menghubungi wajib diisi.",
            )
        full_body_template = (
            f"{body_template.rstrip()}\n\nPengirim: {clean_sender}\nAlasan menghubungi: {clean_reason}"
        )
        sample_values = {"nama": "Contoh Usaha", "kota": "Bandung"}
        try:
            preview_subject = render_subject(subject_template, sample_values)
            preview_body = render_body(full_body_template, sample_values)
        except ValueError as exc:
            return _error_response(400, "TEMPLATE_INVALID", str(exc))

        try:
            with get_connection(cfg.database_url) as conn:
                campaign = create_campaign(
                    conn,
                    name=name,
                    subject_template=subject_template,
                    body_template=full_body_template,
                )
        except ValueError as exc:
            return _error_response(400, "TEMPLATE_INVALID", str(exc))
        except psycopg.Error:
            return _error_response(503, "DB_UNAVAILABLE", "Database tidak dapat diakses.")

        return JSONResponse(
            status_code=200,
            content={
                "id": campaign.id,
                "name": campaign.name,
                "preview": {"subject": preview_subject, "body": preview_body},
            },
        )

    @application.post("/campaigns/{campaign_id}/drafts", dependencies=[csrf_dep])
    def create_campaign_drafts(campaign_id: int) -> JSONResponse:
        try:
            with get_connection(cfg.database_url) as conn:
                campaign = get_campaign(conn, campaign_id)
                if campaign is None:
                    return _error_response(404, "NOT_FOUND", "Kampanye tidak ditemukan.")
                if not campaign.subject_template or not campaign.body_template:
                    return _error_response(400, "TEMPLATE_INVALID", "Template kampanye belum lengkap.")

                recipients = list_leads_with_email(conn)
                if not recipients:
                    return _error_response(400, "NO_RECIPIENTS", "Belum ada prospek yang memiliki email.")

                created = 0
                skipped = 0
                for lead in recipients:
                    assert lead.email is not None
                    values = {"nama": lead.name, "kota": lead.city or "Indonesia"}
                    try:
                        subject = render_subject(campaign.subject_template, values)
                        body = render_body(campaign.body_template, values)
                    except ValueError as exc:
                        return _error_response(400, "TEMPLATE_INVALID", str(exc))
                    if outbox.enqueue_draft(conn, campaign.name, lead.id, lead.email, subject, body):
                        created += 1
                    else:
                        skipped += 1
        except psycopg.Error:
            return _error_response(503, "DB_UNAVAILABLE", "Database tidak dapat diakses.")

        return JSONResponse(
            status_code=200,
            content={"campaign_id": campaign_id, "created": created, "skipped": skipped},
        )

    @application.post("/campaigns/{campaign_id}/approve-all", dependencies=[csrf_dep])
    def approve_campaign_all(campaign_id: int) -> JSONResponse:
        try:
            with get_connection(cfg.database_url) as conn:
                campaign = get_campaign(conn, campaign_id)
                if campaign is None:
                    return _error_response(404, "NOT_FOUND", "Kampanye tidak ditemukan.")
                approved_count = approve_all_drafts(conn, campaign.name)
        except psycopg.Error:
            return _error_response(503, "DB_UNAVAILABLE", "Database tidak dapat diakses.")
        return JSONResponse(status_code=200, content={"campaign_id": campaign_id, "approved": approved_count})

    @application.post("/outbox/{outbox_id}/approve", dependencies=[csrf_dep])
    def approve_outbox_item(outbox_id: int) -> JSONResponse:
        try:
            with get_connection(cfg.database_url) as conn:
                ok = outbox.approve(conn, outbox_id)
        except psycopg.Error:
            return _error_response(503, "DB_UNAVAILABLE", "Database tidak dapat diakses.")
        if not ok:
            return _error_response(409, "NOT_DRAFT", "Pesan tidak berada pada status draft.")
        return JSONResponse(status_code=200, content={"outbox_id": outbox_id, "status": "approved"})

    @application.post("/outbox/{outbox_id}/retry", dependencies=[csrf_dep])
    def retry_outbox_item(outbox_id: int, include_unknown: bool = Query(default=False)) -> JSONResponse:
        try:
            with get_connection(cfg.database_url) as conn:
                ok = outbox.retry(conn, outbox_id, include_unknown=include_unknown)
        except psycopg.Error:
            return _error_response(503, "DB_UNAVAILABLE", "Database tidak dapat diakses.")
        if not ok:
            return _error_response(409, "NOT_RETRYABLE", "Pesan tidak dapat dikirim ulang.")
        return JSONResponse(status_code=200, content={"outbox_id": outbox_id, "status": "approved"})

    @application.get("/suppressions", response_class=HTMLResponse)
    def suppressions_page(request: Request) -> HTMLResponse:
        try:
            with get_connection(cfg.database_url) as conn:
                items = list_suppressions(conn)
        except psycopg.Error:
            items = []
        return _render_html(request, "suppressions.html", {"suppressions": items})

    @application.post("/suppressions", dependencies=[csrf_dep])
    def add_suppression(
        address: Annotated[str, Form()],
        reason: Annotated[str, Form()] = "STOP",
        channel: Annotated[str, Form()] = "email",
    ) -> JSONResponse:
        if channel not in {"email", "whatsapp"}:
            return _error_response(400, "ADDRESS_INVALID", "Kanal harus 'email' atau 'whatsapp'.")

        normalized = normalize_email(address) if channel == "email" else normalize_phone_id(address)

        if normalized is None:
            return _error_response(400, "ADDRESS_INVALID", "Alamat atau nomor tidak valid.")

        clean_reason = " ".join(reason.split()) or "STOP"
        try:
            with get_connection(cfg.database_url) as conn:
                outbox.suppress(conn, normalized, clean_reason, channel=channel)
        except psycopg.Error:
            return _error_response(503, "DB_UNAVAILABLE", "Database tidak dapat diakses.")

        return JSONResponse(
            status_code=200,
            content={"address": normalized, "channel": channel, "reason": clean_reason},
        )

    @application.get("/login", response_class=HTMLResponse)
    def login_page(request: Request) -> HTMLResponse:
        return _render_html(request, "login.html", {"error_message": None})

    @application.post("/login", dependencies=[csrf_dep])
    def login_submit(
        request: Request,
        username: Annotated[str, Form()],
        password: Annotated[str, Form()],
    ) -> Response:
        client_ip = request.client.host if request.client else "unknown"
        if login_limiter.is_limited(client_ip):
            return _error_response(
                429,
                "RATE_LIMITED",
                "Terlalu banyak percobaan masuk gagal. Coba lagi dalam beberapa menit.",
            )

        valid_user = hmac.compare_digest(username.strip(), cfg.admin_username)
        valid_pass = bool(cfg.admin_password_hash) and verify_password(cfg.admin_password_hash, password)
        if not (valid_user and valid_pass):
            login_limiter.record_failure(client_ip)
            return _error_response(401, "INVALID_CREDENTIALS", "Nama pengguna atau kata sandi salah.")

        login_limiter.reset(client_ip)
        token = make_session_token(cfg.admin_username, cfg.secret_key)
        response = JSONResponse(status_code=200, content={"status": "ok", "username": cfg.admin_username})
        response.set_cookie(SESSION_COOKIE, token, httponly=True, samesite="lax")
        return response

    @application.post("/logout", dependencies=[csrf_dep])
    def logout_submit() -> JSONResponse:
        response = JSONResponse(status_code=200, content={"status": "logged_out"})
        response.delete_cookie(SESSION_COOKIE)
        return response

    @application.post("/worker/run", dependencies=[csrf_dep])
    def trigger_worker() -> JSONResponse:
        if cfg.demo_mode:
            sender: Sender = DemoSender()
            min_delay, max_delay = 0.0, 0.0
        elif email_sender is not None:
            sender = email_sender
            min_delay, max_delay = 0.0, 0.0
        else:
            sender = GmailSender(
                from_address=cfg.gmail_from_address,
                token_path=cfg.gmail_token_path,
            )
            min_delay, max_delay = 60.0, 180.0

        try:
            with get_connection(cfg.database_url) as conn:
                summary = run_worker_batch(
                    conn,
                    sender,
                    daily_cap=cfg.daily_send_cap,
                    min_delay=min_delay,
                    max_delay=max_delay,
                    sleep_fn=(lambda _: None) if cfg.demo_mode else __import__("time").sleep,
                )
        except psycopg.Error:
            return _error_response(503, "DB_UNAVAILABLE", "Database tidak dapat diakses.")

        return JSONResponse(
            status_code=200,
            content={
                "demo_mode": cfg.demo_mode,
                "sent": summary.sent,
                "failed": summary.failed,
                "unknown": summary.unknown,
                "expired_stuck": summary.expired_stuck,
                "stopped_reason": summary.stopped_reason,
            },
        )

    @application.get("/t/{token}.gif")
    def tracking_pixel(token: str) -> Response:
        outbox_id = parse_tracking_token(token, cfg.secret_key)
        if outbox_id is not None:
            try:
                with get_connection(cfg.database_url) as conn:
                    record_open(conn, outbox_id)
            except psycopg.Error:
                pass
        return Response(
            content=GIF_1X1,
            media_type="image/gif",
            headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
        )

    return application


app = create_app()
