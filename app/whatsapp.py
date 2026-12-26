"""Three-path WhatsApp outreach: manual wa.me link, Meta Cloud API, and Baileys adapter (D6)."""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from app.contacts import is_mobile_id, wa_link

GRAPH_API_BASE = "https://graph.facebook.com/v21.0"
_TEMPLATE_ERROR_CODES = {132000, 132001, 132005, 132012, 132015}


class WhatsAppError(RuntimeError):
    """Base error for WhatsApp delivery failures."""


class TemplateNotApprovedError(WhatsAppError):
    """Meta Cloud API rejected the template because it does not exist or is not approved."""


@dataclass(frozen=True)
class CloudSendResult:
    template_name: str
    message_id: str
    conversation_id: str | None


@dataclass(frozen=True)
class BaileysSendResult:
    message_id: str


def build_manual_wa_link(wa_number: str, message: str) -> str:
    """Path 1 (default): click-to-chat wa.me link. A human presses send (D6)."""
    return wa_link(wa_number, message, opted_in=True)


class WhatsAppCloudClient:
    """Path 2: official Meta WhatsApp Cloud API for pre-approved templates."""

    def __init__(
        self,
        *,
        phone_number_id: str,
        access_token: str,
        client: httpx.Client | None = None,
        timeout: float = 15.0,
    ) -> None:
        self.phone_number_id = phone_number_id.strip()
        self.access_token = access_token.strip()
        self._client = client
        self.timeout = timeout

    def send_template(
        self,
        *,
        to_number: str,
        template_name: str,
        language_code: str = "id",
    ) -> CloudSendResult:
        if not is_mobile_id(to_number):
            raise ValueError("Nomor bukan nomor seluler.")
        clean_tpl = template_name.strip()
        if not clean_tpl:
            raise ValueError("Nama template WhatsApp wajib diisi.")
        if not self.phone_number_id or not self.access_token:
            raise WhatsAppError("Kredensial WhatsApp Cloud API belum dikonfigurasi.")

        owns_client = self._client is None
        http = self._client or httpx.Client(timeout=self.timeout)
        try:
            response = http.post(
                f"{GRAPH_API_BASE}/{self.phone_number_id}/messages",
                headers={"Authorization": f"Bearer {self.access_token}"},
                json={
                    "messaging_product": "whatsapp",
                    "to": to_number.removeprefix("+"),
                    "type": "template",
                    "template": {
                        "name": clean_tpl,
                        "language": {"code": language_code},
                    },
                },
                timeout=self.timeout,
            )
        except httpx.HTTPError as exc:
            raise WhatsAppError(f"Gagal menghubungi WhatsApp Cloud API: {exc}") from exc
        finally:
            if owns_client:
                http.close()

        if response.status_code != 200:
            payload = (
                response.json()
                if response.headers.get("content-type", "").startswith("application/json")
                else {}
            )
            err = payload.get("error") or {}
            code = err.get("code")
            err_msg = str(err.get("message") or "")
            if code in _TEMPLATE_ERROR_CODES or "template" in err_msg.lower():
                raise TemplateNotApprovedError(
                    f"Template '{clean_tpl}' belum disetujui di Meta Business Manager. "
                    "Ajukan dan tunggu persetujuan template sebelum mengirim."
                )
            raise WhatsAppError(f"WhatsApp Cloud API menolak permintaan (HTTP {response.status_code}).")

        data = response.json()
        messages = data.get("messages") or [{}]
        msg_id = str(messages[0].get("id") or "")
        conv_id = data.get("conversation", {}).get("id") or messages[0].get("conversation_id")
        return CloudSendResult(
            template_name=clean_tpl,
            message_id=msg_id,
            conversation_id=str(conv_id) if conv_id else None,
        )


class BaileysAdapter:
    """Path 3 (optional): local Node.js Baileys bridge; strictly restricted to contacts who replied (D6)."""

    def __init__(
        self,
        *,
        bridge_url: str = "http://127.0.0.1:3001/send",
        client: httpx.Client | None = None,
        timeout: float = 10.0,
    ) -> None:
        self.bridge_url = bridge_url
        self._client = client
        self.timeout = timeout

    def send_reply(self, *, to_number: str, message: str, has_replied: bool) -> BaileysSendResult:
        if not has_replied:
            raise PermissionError(
                "Jalur Baileys hanya diizinkan untuk kontak yang sudah pernah membalas sebelumnya."
            )
        if not is_mobile_id(to_number):
            raise ValueError("Nomor bukan nomor seluler.")
        clean_msg = " ".join(message.split())
        if not clean_msg:
            raise ValueError("Pesan kosong.")

        owns_client = self._client is None
        http = self._client or httpx.Client(timeout=self.timeout)
        try:
            response = http.post(
                self.bridge_url,
                json={"to": to_number.removeprefix("+"), "text": clean_msg},
                timeout=self.timeout,
            )
        except httpx.HTTPError as exc:
            raise WhatsAppError(f"Bridge Baileys tidak dapat dihubungi: {exc}") from exc
        finally:
            if owns_client:
                http.close()

        if response.status_code != 200:
            raise WhatsAppError(f"Bridge Baileys mengembalikan status HTTP {response.status_code}.")
        data = response.json()
        return BaileysSendResult(message_id=str(data.get("id") or ""))
