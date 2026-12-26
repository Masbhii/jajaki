"""Phase 8 tests: three-path WhatsApp (wa.me, Cloud API, Baileys) and opt-in endpoints."""

from __future__ import annotations

import os

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

from app import outbox
from app.config import Settings
from app.db import LeadInput, apply_schema, upsert_lead
from app.web import create_app
from app.whatsapp import (
    BaileysAdapter,
    CloudSendResult,
    TemplateNotApprovedError,
    WhatsAppCloudClient,
)

DSN = os.environ.get("TEST_DATABASE_URL", "")
requires_db = pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL belum diisi")


def test_cloud_api_sends_approved_template_and_gives_actionable_error() -> None:
    def handler_ok(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer tok"
        return httpx.Response(
            200,
            json={"messages": [{"id": "wamid.123"}], "conversation": {"id": "conv.456"}},
        )

    client = WhatsAppCloudClient(
        phone_number_id="1001",
        access_token="tok",
        client=httpx.Client(transport=httpx.MockTransport(handler_ok)),
    )
    res = client.send_template(to_number="+6281234567890", template_name="perkenalan_b2b")
    assert res == CloudSendResult(
        template_name="perkenalan_b2b",
        message_id="wamid.123",
        conversation_id="conv.456",
    )

    # Landline rejected
    with pytest.raises(ValueError, match="seluler"):
        client.send_template(to_number="+622189831234", template_name="perkenalan_b2b")

    # Unapproved template returns actionable message
    def handler_unapproved(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": {"code": 132001, "message": "Template name does not exist in the translation"}},
        )

    bad_client = WhatsAppCloudClient(
        phone_number_id="1001",
        access_token="tok",
        client=httpx.Client(transport=httpx.MockTransport(handler_unapproved)),
    )
    with pytest.raises(TemplateNotApprovedError, match="Meta Business Manager"):
        bad_client.send_template(to_number="+6281234567890", template_name="belum_disetujui")


def test_baileys_adapter_requires_prior_reply_and_mobile() -> None:
    http = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"id": "b-1"})))
    adapter = BaileysAdapter(client=http)

    with pytest.raises(PermissionError, match="pernah membalas"):
        adapter.send_reply(to_number="+6281234567890", message="Halo", has_replied=False)

    with pytest.raises(ValueError, match="seluler"):
        adapter.send_reply(to_number="+622189831234", message="Halo", has_replied=True)

    res = adapter.send_reply(to_number="+6281234567890", message="Halo kembali", has_replied=True)
    assert res.message_id == "b-1"


@requires_db
def test_wa_endpoints_and_ui_button_visibility() -> None:
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("DROP TABLE IF EXISTS events, outbox, campaigns, suppressions, leads")
        apply_schema(conn)
        no_wa_id, _ = upsert_lead(conn, LeadInput(source="manual", source_ref="wa-1", name="Tanpa WA"))
        landline_id, _ = upsert_lead(
            conn, LeadInput(source="manual", source_ref="wa-2", name="Kantor", wa_number="+622189831234")
        )
        mobile_id, _ = upsert_lead(
            conn, LeadInput(source="manual", source_ref="wa-3", name="Seluler", wa_number="+6281234567890")
        )

    def fake_cloud(to_number: str, template_name: str, _lang: str) -> CloudSendResult:
        if template_name == "unapproved":
            raise TemplateNotApprovedError("Template belum disetujui di Meta Business Manager.")
        return CloudSendResult(template_name=template_name, message_id="wm-1", conversation_id="cv-1")

    client = TestClient(
        create_app(Settings(database_url=DSN, enforce_csrf=False), wa_cloud_sender=fake_cloud)
    )

    # Without wa_number, button is absent and endpoint rejects
    html = client.get("/leads").text
    assert f"/leads/{no_wa_id}/wa-link" not in html
    assert f"/leads/{mobile_id}/wa-link" in html

    assert client.get(f"/leads/{no_wa_id}/wa-link").json()["error"]["code"] == "NOT_MOBILE"
    assert client.get(f"/leads/{landline_id}/wa-link").json()["error"]["code"] == "NOT_MOBILE"

    ok_link = client.get(f"/leads/{mobile_id}/wa-link?message=Halo+tim")
    assert ok_link.status_code == 200
    assert ok_link.json()["url"].startswith("https://wa.me/6281234567890?text=")
    assert ok_link.json()["status"] == "opened_only"

    # Opt-in requires note
    assert (
        client.post(f"/leads/{mobile_id}/opt-in", data={"note": "   "}).json()["error"]["code"]
        == "NOTE_REQUIRED"
    )
    assert client.post(f"/leads/{mobile_id}/opt-in", data={"note": "Formulir web"}).status_code == 200

    # Cloud API actionable error vs success
    bad_tpl = client.post(f"/leads/{mobile_id}/wa-cloud", data={"template_name": "unapproved"})
    assert bad_tpl.status_code == 400
    assert bad_tpl.json()["error"]["code"] == "TEMPLATE_NOT_APPROVED"
    assert "Meta Business Manager" in bad_tpl.json()["error"]["message"]

    good_tpl = client.post(f"/leads/{mobile_id}/wa-cloud", data={"template_name": "promo_ok"})
    assert good_tpl.status_code == 200
    assert good_tpl.json()["conversation_id"] == "cv-1"

    # WhatsApp suppression blocks wa-link
    with psycopg.connect(DSN, autocommit=True) as conn:
        outbox.suppress(conn, "+6281234567890", "STOP WA", channel="whatsapp")
    assert client.get(f"/leads/{mobile_id}/wa-link").status_code == 403
