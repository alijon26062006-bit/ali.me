"""DCPay: automatic payment confirmation for Dushanbe City card transfers.

The bot creates an invoice (POST /api/v1/invoices); DCPay answers with the exact amount with dirams
(50.01) and the card. The customer transfers exactly that amount; DCPay sees the bank notice and sends
the webhook `invoice.paid` (POST /dcpay/webhook). Only then the request counts as paid.

Keys come from the environment (DCPAY_API_KEY, DCPAY_WEBHOOK_SECRET) or from /panel; never from code.
Without DCPAY_API_KEY the old flow stays: card number + receipt photo checked by admins.
"""
import asyncio
import hashlib
import hmac
import logging
import os
import time

import aiohttp

from .config import config

log = logging.getLogger(__name__)

DEFAULT_URL = "https://pay.2-29-11-118.sslip.io"
SIGNATURE_TOLERANCE = 300  # seconds between the webhook's t= and our clock
# errors after which the shop falls back to the manual card + receipt flow and admins are told why
ADMIN_ERRORS = {"invalid_api_key", "unauthorized", "balance_low", "shop_blocked", "shop_not_ready"}


class DCPayError(Exception):
    def __init__(self, message: str, code: str = "", status: int = 0):
        super().__init__(message)
        self.code = code
        self.status = status


def api_key() -> str:
    return (config.overrides.get("dcpay_api_key") or os.getenv("DCPAY_API_KEY", "")).strip()


def enabled() -> bool:
    return api_key().startswith("dcp_") and config.overrides.get("dcpay_off") != "1"


def base_url() -> str:
    return (os.getenv("DCPAY_API_URL", "") or DEFAULT_URL).rstrip("/")


def webhook_secrets() -> list[str]:
    """The secret from .env and the one DCPay returned when the bot registered its webhook address."""
    found = [os.getenv("DCPAY_WEBHOOK_SECRET", ""), config.overrides.get("dcpay_webhook_secret", "")]
    return [s for s in dict.fromkeys(found) if s]


def verify_signature(secret: str, header: str, body: bytes, now: float | None = None) -> bool:
    """X-DCPay-Signature: t=<unix>,v1=<hex>; v1 == hex(HMAC-SHA256(secret, f"{t}." + raw body)), |now - t| <= 300."""
    parts = dict(p.strip().split("=", 1) for p in (header or "").split(",") if "=" in p)
    ts, sig = parts.get("t", ""), parts.get("v1", "")
    if not secret or not ts.isdigit() or not sig:
        return False
    if abs((now if now is not None else time.time()) - int(ts)) > SIGNATURE_TOLERANCE:
        return False
    mac = hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(mac, sig)


class DCPay:
    def __init__(self):
        self._session: aiohttp.ClientSession | None = None

    async def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
        return self._session

    async def request(self, method: str, path: str, *, json: dict | None = None, data=None, retries: int = 2) -> dict:
        headers = {"Authorization": f"Bearer {api_key()}", "Accept": "application/json"}
        last: Exception | None = None
        for attempt in range(retries + 1):
            try:
                session = await self._http()
                async with session.request(method, base_url() + path, json=json, data=data, headers=headers) as r:
                    body = await r.json(content_type=None) if r.content_length != 0 else {}
                    body = body if isinstance(body, dict) else {}
                    if r.status >= 400:
                        e = body.get("error") if isinstance(body.get("error"), dict) else {}
                        err = DCPayError(e.get("message") or f"HTTP {r.status}", e.get("code", ""), r.status)
                        if (r.status >= 500 or r.status == 429) and attempt < retries:  # safe to repeat
                            last = err
                            await _sleep(1 + attempt * 2)
                            continue
                        raise err
                    return body
            except (aiohttp.ClientError, TimeoutError) as e:  # network / timeout: repeat, order_id keeps it safe
                last = DCPayError(f"network: {str(e)[:120]}", "network")
                if attempt < retries:
                    await _sleep(1 + attempt * 2)
                    continue
        raise last or DCPayError("network", "network")

    async def create_invoice(self, amount: float, order_id: str, description: str = "",
                             metadata: dict | None = None, lifetime_minutes: int | None = None) -> dict:
        body: dict = {"amount": f"{amount:.2f}", "order_id": order_id}
        if description:
            body["description"] = description[:200]
        if metadata:
            body["metadata"] = metadata
        if lifetime_minutes:
            body["lifetime_minutes"] = max(5, min(1440, lifetime_minutes))
        return await self.request("POST", "/api/v1/invoices", json=body)

    async def get_invoice(self, invoice_id: int) -> dict:
        return await self.request("GET", f"/api/v1/invoices/{int(invoice_id)}")

    async def cancel_invoice(self, invoice_id: int) -> dict:
        return await self.request("POST", f"/api/v1/invoices/{int(invoice_id)}/cancel")

    async def send_receipt(self, invoice_id: int, content: bytes, filename: str, content_type: str) -> dict:
        form = aiohttp.FormData()
        form.add_field("file", content, filename=filename, content_type=content_type)
        return await self.request("POST", f"/api/v1/invoices/{int(invoice_id)}/receipt", data=form, retries=0)

    async def set_webhook(self, url: str) -> dict:
        return await self.request("PUT", "/api/v1/webhook", json={"url": url})

    async def test_webhook(self) -> dict:
        return await self.request("POST", "/api/v1/webhook/test")

    async def me(self) -> dict:
        return await self.request("GET", "/api/v1/me")

    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()


async def _sleep(seconds: float):
    await asyncio.sleep(seconds)


dcpay = DCPay()
