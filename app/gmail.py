"""Gmail API sender (gmail.send scope only) and Sender interface."""

from __future__ import annotations

import base64
import json
import os
import stat
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Protocol

import httpx

GMAIL_SEND_SCOPE = "https://www.googleapis.com/auth/gmail.send"
GMAIL_SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"


@dataclass(frozen=True)
class SendResult:
    provider_id: str


class SenderError(RuntimeError):
    """Provider definitely rejected the message (safe to mark 'failed')."""


class SendTimeoutError(RuntimeError):
    """Ambiguous outcome (e.g. network timeout); must mark 'unknown', never auto-retry."""


class AuthReconnectRequiredError(RuntimeError):
    """OAuth refresh token expired or revoked (invalid_grant); user must reconnect Gmail."""


class Sender(Protocol):
    def send(self, *, to_address: str, subject: str, body: str) -> SendResult: ...


def build_mime_message(*, from_address: str, to_address: str, subject: str, body: str) -> bytes:
    """Build an RFC 5322 plain-text MIME message with header injection protection."""
    for label, value in (("from", from_address), ("to", to_address), ("subject", subject)):
        if "\r" in value or "\n" in value:
            raise ValueError(f"Header {label} tidak boleh mengandung baris baru.")
    msg = EmailMessage()
    msg["From"] = from_address.strip()
    msg["To"] = to_address.strip()
    msg["Subject"] = subject.strip()
    msg.set_content(body, subtype="plain", charset="utf-8")
    return msg.as_bytes()


def encode_gmail_raw(mime_bytes: bytes) -> str:
    return base64.urlsafe_b64encode(mime_bytes).decode("ascii")


def save_token_file(token_path: Path, data: dict[str, Any]) -> None:
    """Persist OAuth token JSON outside repo with 0600 permissions where supported (D13)."""
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    if os.name != "nt":
        token_path.chmod(stat.S_IRUSR | stat.S_IWUSR)


class DemoSender:
    """No-op sender for DEMO_MODE=1; never contacts external mail servers."""

    def __init__(self) -> None:
        self._counter = 0

    def send(self, *, to_address: str, subject: str, body: str) -> SendResult:
        self._counter += 1
        return SendResult(provider_id=f"demo-{self._counter}")


class GmailSender:
    """Sends plain-text email via Gmail REST API using an OAuth 2.0 refresh token."""

    def __init__(
        self,
        *,
        from_address: str,
        token_path: Path,
        client_id: str = "",
        client_secret: str = "",
        client: httpx.Client | None = None,
        timeout: float = 15.0,
    ) -> None:
        self.from_address = from_address
        self.token_path = token_path
        self.client_id = client_id
        self.client_secret = client_secret
        self._client = client
        self.timeout = timeout

    def _load_token(self) -> dict[str, Any]:
        if not self.token_path.exists():
            raise AuthReconnectRequiredError("Hubungkan ulang Gmail: file token OAuth tidak ditemukan.")
        try:
            return json.loads(self.token_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise AuthReconnectRequiredError("Hubungkan ulang Gmail: file token OAuth rusak.") from exc

    def _refresh_access_token(self, http: httpx.Client, token_data: dict[str, Any]) -> str:
        refresh_token = token_data.get("refresh_token")
        client_id = self.client_id or token_data.get("client_id", "")
        client_secret = self.client_secret or token_data.get("client_secret", "")
        if not refresh_token or not client_id:
            raise AuthReconnectRequiredError("Hubungkan ulang Gmail: refresh token tidak tersedia.")

        try:
            resp = http.post(
                GOOGLE_TOKEN_URL,
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "refresh_token": refresh_token,
                    "grant_type": "refresh_token",
                },
                timeout=self.timeout,
            )
        except httpx.TimeoutException as exc:
            raise SenderError("Waktu tunggu refresh token Gmail habis.") from exc
        except httpx.HTTPError as exc:
            raise SenderError(f"Gagal menghubungi OAuth Google: {exc}") from exc

        if resp.status_code == 400:
            payload = (
                resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
            )
            if payload.get("error") == "invalid_grant":
                raise AuthReconnectRequiredError(
                    "Hubungkan ulang Gmail: sesi OAuth kedaluwarsa (invalid_grant)."
                )
        if resp.status_code != 200:
            raise SenderError(f"Gagal memperbarui token Gmail (HTTP {resp.status_code}).")

        refreshed = resp.json()
        access_token = str(refreshed.get("access_token", "")).strip()
        if not access_token:
            raise AuthReconnectRequiredError("Hubungkan ulang Gmail: access token kosong.")
        token_data["access_token"] = access_token
        save_token_file(self.token_path, token_data)
        return access_token

    def send(self, *, to_address: str, subject: str, body: str) -> SendResult:
        mime_bytes = build_mime_message(
            from_address=self.from_address,
            to_address=to_address,
            subject=subject,
            body=body,
        )
        raw_payload = encode_gmail_raw(mime_bytes)
        token_data = self._load_token()
        owns_client = self._client is None
        http = self._client or httpx.Client(timeout=self.timeout)
        try:
            access_token = str(token_data.get("access_token", "")).strip()
            if not access_token:
                access_token = self._refresh_access_token(http, token_data)

            response = self._post_send(http, access_token, raw_payload)
            if response.status_code == 401:
                access_token = self._refresh_access_token(http, token_data)
                response = self._post_send(http, access_token, raw_payload)

            if response.status_code == 200:
                data = response.json()
                return SendResult(provider_id=str(data.get("id", "")))
            if response.status_code == 429:
                raise SenderError("Batas laju Gmail tercapai (HTTP 429).")
            raise SenderError(f"Gmail menolak pengiriman (HTTP {response.status_code}).")
        finally:
            if owns_client:
                http.close()

    def _post_send(self, http: httpx.Client, access_token: str, raw_payload: str) -> httpx.Response:
        try:
            return http.post(
                GMAIL_SEND_URL,
                headers={"Authorization": f"Bearer {access_token}"},
                json={"raw": raw_payload},
                timeout=self.timeout,
            )
        except httpx.TimeoutException as exc:
            raise SendTimeoutError("Timeout saat mengirim ke Gmail; status pengiriman tidak pasti.") from exc
        except httpx.HTTPError as exc:
            raise SendTimeoutError(f"Koneksi terputus saat mengirim ke Gmail: {exc}") from exc
