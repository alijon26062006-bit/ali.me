"""Supplier (auto-delivery) adapters: FazerCards (https://api.fzr.cards/api/v2, keys `fc_…`) and
Donatix (https://donatix.tj/api/v1, keys `dx_…`). The key's prefix picks the supplier.

The rest of the bot only calls `supplier.deliver()`, `supplier.check()`, `supplier.check_account()`
and `supplier.products()`. Without SUPPLIER_API_KEY the bot uses `ManualSupplier` and orders go to
admins for manual delivery. FazerCards has no guild bots, so those still go through Donatix when a
Donatix key is kept (DONATIX_API_KEY / setting donatix_api_key), otherwise admins deliver them by hand.
"""
import asyncio
import logging
import os
import re
import time
import uuid
from collections import deque
from dataclasses import dataclass, field

import aiohttp

from .config import config

log = logging.getLogger(__name__)

# Donatix error codes that mean "the customer typed a wrong account" — refunded automatically.
WRONG_ACCOUNT_CODES = {"player_not_found", "account_not_found", "invalid_field", "missing_field", "invalid_clan_id"}

# Free Fire guild bots (Donatix /glory): our product sku is "glory:<region>", supplier order ids look like "gl-15"
GLORY_PREFIX = "glory:"
GLORY_REGION_WORDS = {"cis": ("cis", "ru", "rus", "russia", "снг", "россия")}


@dataclass
class DeliveryResult:
    status: str          # done | pending | failed | manual
    ref: str = ""        # supplier order id (dx-…)
    message: str = ""
    code: str = ""       # supplier error code
    delivery: list = field(default_factory=list)  # codes/keys for gift cards, if any


class RateLimiter:
    """At most `per_minute` calls in any 60 s window; extra callers wait their turn (FIFO)."""

    def __init__(self, per_minute: int):
        self.per_minute = max(1, per_minute)
        self.calls: deque[float] = deque()
        self.lock = asyncio.Lock()

    def waiting_seconds(self) -> float:
        now = time.monotonic()
        while self.calls and now - self.calls[0] >= 60:
            self.calls.popleft()
        return 0 if len(self.calls) < self.per_minute else 60 - (now - self.calls[0]) + 0.05

    async def acquire(self, max_wait: float | None = None) -> bool:
        async with self.lock:
            while (wait := self.waiting_seconds()) > 0:
                if max_wait is not None and wait > max_wait:
                    return False
                await asyncio.sleep(wait)
            self.calls.append(time.monotonic())
            return True


class SupplierError(Exception):
    def __init__(self, message: str, code: str = "", status: int = 0):
        super().__init__(message)
        self.code = code
        self.status = status


class ManualSupplier:
    enabled = False
    name = "дастӣ"
    short = "дастӣ"

    async def deliver(self, sku: str, fields: dict, quantity: int | None, order_code: str) -> DeliveryResult:
        return DeliveryResult("manual", message="Supplier API is not configured")

    async def check(self, ref: str) -> DeliveryResult:
        return DeliveryResult("manual")

    async def check_account(self, sku: str, fields: dict) -> dict:
        return {"supported": False}

    async def products(self, kind: str) -> list[dict]:
        return []

    async def usd_rate(self) -> float | None:
        return None

    async def categories(self) -> list[dict]:
        return []

    async def balance(self) -> str:
        return "—"

    async def balance_usd(self) -> float | None:
        return None

    async def close(self):
        pass


class DonatixSupplier:
    enabled = True
    name = "Donatix API"
    short = "Donatix"

    def __init__(self, base_url: str, api_key: str):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self._session: aiohttp.ClientSession | None = None
        self._account_cache: dict[tuple, tuple[float, dict]] = {}
        # Donatix limits per key: 60 orders, 120 status checks, 60 account checks a minute — keep a margin.
        self.order_limit = RateLimiter(int(os.getenv("SUPPLIER_ORDERS_PER_MIN", "50")))
        self.status_limit = RateLimiter(int(os.getenv("SUPPLIER_STATUS_PER_MIN", "100")))
        self.account_limit = RateLimiter(int(os.getenv("SUPPLIER_ACCOUNT_PER_MIN", "50")))

    async def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=40),
                                                  headers={"X-API-Key": self.api_key, "Accept": "application/json"})
        return self._session

    async def request(self, method: str, path: str, *, json: dict | None = None, params: dict | None = None,
                      idempotency_key: str | None = None) -> dict:
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
        for attempt in range(3):
            session = await self._http()
            async with session.request(method, self.base_url + path, json=json, params=params, headers=headers) as r:
                data = await r.json(content_type=None) if r.content_length != 0 else {}
                data = data if isinstance(data, dict) else {}
                if r.status == 429 and attempt < 2:  # rate limited: wait as told, then retry
                    await asyncio.sleep(min(int(r.headers.get("Retry-After", "5") or 5), 30))
                    continue
                if r.status >= 400 or data.get("ok") is False:
                    raise SupplierError(data.get("error") or f"HTTP {r.status}", data.get("code", ""), r.status)
                return data
        raise SupplierError("rate limited", "rate_limited", 429)

    # ---------------- catalog
    async def products(self, kind: str) -> list[dict]:
        items, offset = [], 0
        while True:
            data = await self.request("GET", "/products", params={"kind": kind, "limit": 500, "offset": offset})
            page = data.get("items") or []
            items += page
            if len(page) < 500:
                return items
            offset += 500

    @property
    def origin(self) -> str:
        """https://donatix.tj — prefix for relative image paths."""
        m = re.match(r"(https?://[^/]+)", self.base_url)
        return m.group(1) if m else ""

    async def categories(self) -> list[dict]:
        """Games/brands with their pictures: v1 /categories plus the FazerCards-compatible v2 /topups list."""
        found: list[dict] = []
        urls = [self.base_url + "/categories"]
        if self.base_url.endswith("/v1"):
            urls.append(self.base_url[:-3] + "/v2/topups")
        for url in urls:
            try:
                session = await self._http()
                async with session.get(url) as r:
                    data = await r.json(content_type=None)
                if isinstance(data, dict):
                    data = next((v for k, v in data.items() if isinstance(v, list)), [])
                found += [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []
            except Exception as e:
                log.warning("categories %s: %s", url, e)
        return found

    async def usd_rate(self) -> float | None:
        """Somoni per 1 USD as published in /payments/methods (format not fixed in the docs, so search for it)."""
        try:
            data = await self.request("GET", "/payments/methods")
        except Exception as e:
            log.warning("usd rate: %s", e)
            return None
        return _find_rate(data)

    # ---------------- orders
    @staticmethod
    def _parse(order: dict) -> DeliveryResult:
        status = str(order.get("status", "")).lower()
        ref = str(order.get("order_id") or order.get("id") or "")
        delivery = order.get("delivery") or []
        if isinstance(delivery, (str, dict)):
            delivery = [delivery]
        if status == "completed":
            return DeliveryResult("done", ref, delivery=delivery)
        if status == "failed":
            return DeliveryResult("failed", ref, str(order.get("error") or "failed"))
        return DeliveryResult("pending", ref)

    async def glory_region(self, want: str) -> str:
        """Donatix region id for our region key (e.g. cis), from GET /glory/regions; an admin can force one
        with the glory_region setting. Cached for an hour."""
        forced = config.overrides.get("glory_region", "").strip()
        if forced:
            return forced
        cached = getattr(self, "_glory_regions", None)
        if not cached or cached[0] < time.time():
            data = await self.request("GET", "/glory/regions")
            self._glory_regions = cached = (time.time() + 3600, [x for x in data.get("items") or [] if isinstance(x, dict)])
        words = GLORY_REGION_WORDS.get(want, (want,))
        for item in cached[1]:
            names = {str(item.get(k, "")).strip().lower() for k in ("id", "code", "name")}
            if names & set(words) or any(w in n for n in names for w in words if len(w) > 3):
                return str(item["id"])
        return ""

    @staticmethod
    def _glory_parse(order: dict) -> DeliveryResult:
        """Launched bots (running / already stopped) count as delivered: after the start the money is not returned."""
        status = str(order.get("status", "")).lower()
        ref = str(order.get("id") or "")
        clan = order.get("clan") or {}
        info = f"{clan.get('name', '')} · {order.get('bots', '?')} bot" if clan else ""
        if status in ("running", "stopped"):
            return DeliveryResult("done", ref, info)
        if status == "failed":
            return DeliveryResult("failed", ref, str(order.get("error") or "launch_failed"), "launch_failed")
        return DeliveryResult("pending", ref)

    async def _deliver_glory(self, sku: str, fields: dict, order_code: str) -> DeliveryResult:
        clan_id = str(fields.get("clan_id") or next(iter(fields.values()), "")).strip()
        await self.order_limit.acquire()
        try:
            region = await self.glory_region(sku[len(GLORY_PREFIX):])
            if not region:
                return DeliveryResult("failed", message="Donatix: регион барои ботҳои гилдия ёфт нашуд", code="invalid_region")
            data = await self.request("POST", "/glory/orders", json={"region": region, "clan_id": clan_id},
                                      idempotency_key=f"{order_code}-glory-{uuid.uuid4().hex[:12]}")
            return self._glory_parse(data.get("order") or data)
        except SupplierError as e:
            log.warning("Donatix glory %s failed: %s (%s)", order_code, e, e.code)
            return DeliveryResult("failed", message=str(e)[:300], code=e.code)
        except Exception as e:
            log.exception("Donatix glory %s", order_code)
            return DeliveryResult("failed", message=f"network: {str(e)[:200]}", code="network")

    async def deliver(self, sku: str, fields: dict, quantity: int | None, order_code: str) -> DeliveryResult:
        if not sku:
            return DeliveryResult("manual", message="Product has no supplier product_id")
        if sku.startswith(GLORY_PREFIX):
            return await self._deliver_glory(sku, fields, order_code)
        body = {"product_id": sku, "fields": fields}
        if quantity:
            body["quantity"] = quantity
        await self.order_limit.acquire()  # over the limit the order simply waits its turn
        try:
            data = await self.request("POST", "/orders", json=body,
                                      idempotency_key=f"{order_code}-{sku}-{uuid.uuid4().hex[:12]}")
            return self._parse(data.get("order") or {})
        except SupplierError as e:
            log.warning("Donatix order %s failed: %s (%s)", order_code, e, e.code)
            return DeliveryResult("failed", message=str(e)[:300], code=e.code)
        except Exception as e:  # network error: the order may or may not exist — admins decide
            log.exception("Donatix order %s", order_code)
            return DeliveryResult("failed", message=f"network: {str(e)[:200]}", code="network")

    async def check(self, ref: str) -> DeliveryResult:
        await self.status_limit.acquire()
        try:
            if ref.startswith("gl-"):
                data = await self.request("GET", f"/glory/orders/{ref}")
                return self._glory_parse(data.get("order") or {})
            data = await self.request("GET", f"/orders/{ref}")
            return self._parse(data.get("order") or {})
        except SupplierError as e:
            if e.status == 404:
                return DeliveryResult("failed", ref, str(e), e.code)
            return DeliveryResult("pending", ref, str(e))
        except Exception as e:
            return DeliveryResult("pending", ref, str(e)[:200])

    async def check_account(self, sku: str, fields: dict) -> dict:
        """{'supported': bool, 'valid': bool, 'player_name': str}; cached 10 min to respect rate limits."""
        if sku.startswith(GLORY_PREFIX):  # clans can't be checked in advance
            return {"supported": False}
        key = (sku, tuple(sorted(fields.items())))
        cached = self._account_cache.get(key)
        if cached and cached[0] > time.time():
            return cached[1]
        if not await self.account_limit.acquire(max_wait=3):  # busy: skip the nickname, don't block the buyer
            return {"supported": False}
        try:
            data = await self.request("POST", "/accounts/check", json={"product_id": sku, "fields": fields})
            result = {"supported": bool(data.get("supported", True)), "valid": bool(data.get("valid", True)),
                      "player_name": data.get("player_name") or ""}
        except SupplierError as e:
            if e.code in WRONG_ACCOUNT_CODES:
                result = {"supported": True, "valid": False, "player_name": ""}
            else:
                return {"supported": False, "error": str(e)}
        except Exception as e:
            return {"supported": False, "error": str(e)[:200]}
        self._account_cache[key] = (time.time() + 600, result)
        return result

    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()

    async def balance_usd(self) -> float | None:
        try:
            data = await self.request("GET", "/balance")
            return float(data.get("balance", 0))
        except Exception as e:
            log.warning("balance: %s", e)
            return None

    async def balance(self) -> str:
        try:
            data = await self.request("GET", "/balance")
            return f"{float(data.get('balance', 0)):.2f} {data.get('currency', 'USD')}"
        except Exception as e:
            return f"хато: {str(e)[:80]}"


def _find_rate(obj, depth: int = 0) -> float | None:
    """Looks for a somoni-per-dollar number (5..30) under a key that mentions rate/курс/tjs."""
    if depth > 5:
        return None
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            if any(w in kl for w in ("rate", "курс", "tjs", "somoni")) and not isinstance(v, (dict, list)):
                try:
                    num = float(v)
                    if 5 <= num <= 30:
                        return num
                except (TypeError, ValueError):
                    pass
        for v in obj.values():
            found = _find_rate(v, depth + 1)
            if found:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = _find_rate(v, depth + 1)
            if found:
                return found
    return None


FAZER_URL = "https://api.fzr.cards/api/v2"
DONATIX_URL = "https://donatix.tj/api/v1"
FZ_PREFIX = "fz:"            # top-up sku: "fz:<category_id>:<offer_id>"
FZ_STARS = "fz_stars"        # Telegram Stars, quantity in dx_quantity
FZ_PREMIUM = "fz_premium_"   # Telegram Premium: fz_premium_3m / 6m / 12m
FZ_DONE = {"completed", "complete", "done", "success", "succeeded", "delivered", "fulfilled"}
FZ_FAILED = {"failed", "fail", "error", "refunded", "refund", "cancelled", "canceled", "rejected", "declined", "expired"}


def _fz_code(e: "SupplierError") -> str:
    """FazerCards error codes are not listed in the docs: map the ones the bot reacts to by their meaning."""
    text = f"{e.code} {e}".lower()
    if "insufficient" in text or "not enough" in text or "недостаточно" in text or e.status == 402:
        return "insufficient_balance"
    if any(w in text for w in ("player_not_found", "invalid_player", "player id", "invalid id", "user not found",
                               "username not found", "account_not_found", "invalid_username")):
        return "player_not_found"
    return e.code


class FazerCardsSupplier(DonatixSupplier):
    """FazerCards public API v2. Same interface as DonatixSupplier; `products()` returns items in the
    Donatix /products shape so the catalog builder works unchanged."""
    name = "FazerCards API"
    short = "FazerCards"
    sync_interval = 1800  # the catalog is one request per game, so refresh it every 30 minutes

    def __init__(self, base_url: str, api_key: str, glory: "DonatixSupplier | None" = None):
        super().__init__(base_url, api_key)
        self.glory = glory  # Donatix, only for Free Fire guild bots
        self._offers: dict[str, tuple[str, str]] = {}
        self._validate: tuple[float, dict] | None = None

    async def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=40),
                headers={"X-API-Key": self.api_key, "Accept": "application/json", "User-Agent": "donat-bot/1.0"})
        return self._session

    # ---------------- catalog
    async def _topup_categories(self) -> list[dict]:
        items, cursor = [], None
        for _ in range(50):
            params = {"limit": 500, "include_ui": 1, **({"cursor": cursor} if cursor else {})}
            data = await self.request("GET", "/topups", params=params)
            items += [x for x in data.get("items") or [] if isinstance(x, dict) and x.get("category_id")]
            meta = data.get("meta") or {}
            cursor = meta.get("next_cursor")
            if not cursor or not meta.get("has_more", True):
                break
        return items

    @staticmethod
    def _field(f: dict) -> dict:
        options = [o.get("value") or o.get("label") or o.get("name") for o in f.get("options") or [] if isinstance(o, dict)]
        options = [str(o) for o in options if o]
        hint = " / ".join(options[:6]) + (" …" if len(options) > 6 else "")
        return {"key": str(f.get("key") or "player_id"), "label": str(f.get("label") or ""),
                "placeholder": str(f.get("placeholder") or hint or f.get("label") or "")}

    async def products(self, kind: str) -> list[dict]:
        if kind == "telegram_stars":
            data = await self.request("GET", "/telegram/stars")
            return [{"product_id": FZ_STARS, "name": "Telegram Stars", "price_usd": data.get("price_per_star"),
                     "min_quantity": data.get("min_amount") or 50, "max_quantity": data.get("max_amount") or 100000}]
        if kind == "telegram_premium":
            data = await self.request("GET", "/telegram/premium")
            return [{"product_id": f"{FZ_PREMIUM}{p['months']}m", "name": f"Telegram Premium {p['months']}",
                     "price_usd": p.get("price_usd")} for p in data.get("plans") or [] if p.get("months")]
        if kind != "topup":
            return []
        cats = await self._topup_categories()
        gate = asyncio.Semaphore(4)

        async def offers(cat: dict) -> list[dict]:
            async with gate:
                try:
                    data = await self.request("GET", "/topups/offers",
                                              params={"category_id": cat["category_id"], "include_ui": 1})
                except Exception as e:
                    log.warning("FazerCards offers %s: %s", cat.get("category_id"), e)
                    return []
            cid = str(cat["category_id"])
            fields = [self._field(f) for f in data.get("fields") or [] if isinstance(f, dict)] or [{"key": "player_id"}]
            out = []
            for o in data.get("offers") or []:
                if not isinstance(o, dict) or not o.get("offer_id"):
                    continue
                sku = f"{FZ_PREFIX}{cid}:{o['offer_id']}"
                self._offers[sku] = (cid, str(o["offer_id"]))
                out.append({"product_id": sku, "category_id": cid, "category_name": data.get("name") or cat.get("name"),
                            "region": "", "title": o.get("name"), "name": o.get("name"),
                            "price_usd": o.get("price_usd"), "fields": fields,
                            "image": o.get("imageurl") or ""})
            return out

        result = []
        for chunk in await asyncio.gather(*(offers(c) for c in cats)):
            result += chunk
        return result

    @property
    def origin(self) -> str:
        return "https://api.fzr.cards"

    async def categories(self) -> list[dict]:
        try:
            return [{**c, "image": c.get("imageurl") or ""} for c in await self._topup_categories()]
        except Exception as e:
            log.warning("FazerCards categories: %s", e)
            return []

    async def usd_rate(self) -> float | None:
        return None  # FazerCards works in USD only: the somoni rate is set in the panel

    # ---------------- orders
    @staticmethod
    def _parse(order: dict) -> DeliveryResult:
        status = str(order.get("status", "")).lower()
        ref = next((str(v) for k in ("id", "order_id", "public_id", "orderId", "publicId")
                    if re.fullmatch(r"ord-\d+", str(v := order.get(k, "")))), "")
        ref = ref or str(order.get("id") or order.get("order_id") or "")
        delivery = order.get("delivery") or order.get("codes") or order.get("keys") or []
        if isinstance(delivery, (str, dict)):
            delivery = [delivery]
        if status in FZ_DONE:
            return DeliveryResult("done", ref, delivery=delivery)
        if status in FZ_FAILED:
            reason = order.get("error") or order.get("failReason") or order.get("fail_reason") or order.get("note") or status
            return DeliveryResult("failed", ref, str(reason)[:300])
        return DeliveryResult("pending", ref)

    def _split(self, sku: str) -> tuple[str, str]:
        if sku in self._offers:
            return self._offers[sku]
        cid, _, offer = sku[len(FZ_PREFIX):].partition(":")
        return cid, offer

    async def deliver(self, sku: str, fields: dict, quantity: int | None, order_code: str) -> DeliveryResult:
        if not sku:
            return DeliveryResult("manual", message="Product has no supplier product_id")
        if sku.startswith(GLORY_PREFIX):
            if self.glory:
                return await self.glory.deliver(sku, fields, quantity, order_code)
            return DeliveryResult("manual", message="FazerCards ботҳои гилдия надорад — дастӣ иҷро кунед")
        username = "@" + str(fields.get("telegram_username") or next(iter(fields.values()), "")).strip().lstrip("@")
        if sku == FZ_STARS:
            path, body = "/telegram/stars/buy", {"telegram_username": username, "quantity": int(quantity or 50)}
        elif sku.startswith(FZ_PREMIUM):
            months = int(re.sub(r"\D", "", sku[len(FZ_PREMIUM):]) or 3)
            path, body = "/telegram/premium/buy", {"telegram_username": username, "months": months}
        elif sku.startswith(FZ_PREFIX):
            cid, offer = self._split(sku)
            check = await self.check_account(sku, fields)
            if check.get("supported") and check.get("valid") is False:  # nothing is charged for a typo
                return DeliveryResult("failed", message="ID нодуруст", code="player_not_found")
            path, body = "/topups/order", {"category_id": cid, "offer_id": offer, "fields": fields}
        else:
            return DeliveryResult("manual", message=f"Unknown product {sku}")
        await self.order_limit.acquire()
        try:
            data = await self.request("POST", path, json=body, idempotency_key=f"{order_code}-{uuid.uuid4().hex[:16]}")
            order = data.get("order") if isinstance(data.get("order"), dict) else data
            result = self._parse(order)
            if not result.ref:  # accepted, but we can't follow it: let admins confirm
                return DeliveryResult("failed", message="FazerCards: рақами фармоиш нест, дар панел санҷед", code="no_ref")
            return result
        except SupplierError as e:
            code = _fz_code(e)
            log.warning("FazerCards order %s failed: %s (%s)", order_code, e, code)
            return DeliveryResult("failed", message=str(e)[:300], code=code)
        except Exception as e:
            log.exception("FazerCards order %s", order_code)
            return DeliveryResult("failed", message=f"network: {str(e)[:200]}", code="network")

    async def check(self, ref: str) -> DeliveryResult:
        if not ref.startswith("ord-"):  # gl-… guild bots and dx-… orders sent before the switch live at Donatix
            return await self.glory.check(ref) if self.glory else DeliveryResult("pending", ref, "Donatix order")
        await self.status_limit.acquire()
        try:
            data = await self.request("GET", f"/orders/{ref}")
            return self._parse(data.get("order") or {})
        except SupplierError as e:
            if e.status == 404:
                return DeliveryResult("failed", ref, str(e), e.code)
            return DeliveryResult("pending", ref, str(e))
        except Exception as e:
            return DeliveryResult("pending", ref, str(e)[:200])

    async def _validate_games(self) -> dict:
        """category_id -> fields of games whose Player ID FazerCards can check (cached for an hour)."""
        if self._validate and self._validate[0] > time.time():
            return self._validate[1]
        data = await self.request("GET", "/topups/validate-id")
        games = {str(x["category_id"]): x.get("fields") or [] for x in data.get("items") or []
                 if isinstance(x, dict) and x.get("category_id")}
        self._validate = (time.time() + 3600, games)
        return games

    async def check_account(self, sku: str, fields: dict) -> dict:
        if not sku.startswith(FZ_PREFIX):
            return {"supported": False}
        cid, _ = self._split(sku)
        key = (cid, tuple(sorted(fields.items())))
        cached = self._account_cache.get(key)
        if cached and cached[0] > time.time():
            return cached[1]
        try:
            games = await self._validate_games()
        except Exception as e:
            return {"supported": False, "error": str(e)[:200]}
        # the check uses one id per game ("free_fire") while the shop has one per region ("free_fire_cis")
        vid = max((g for g in games if cid == g or cid.startswith(g + "_")), key=len, default="")
        if not vid:
            return {"supported": False}
        wanted = [str(f.get("key")) for f in games[vid] if isinstance(f, dict) and f.get("key")]
        body = {k: str(fields[k]) for k in wanted if k in fields}
        if wanted and not body and len(wanted) == 1 and len(fields) == 1:  # same value, other key name
            body = {wanted[0]: str(next(iter(fields.values())))}
        if not await self.account_limit.acquire(max_wait=3):
            return {"supported": False}
        try:
            data = await self.request("POST", "/topups/validate-id", json={"category_id": vid, "fields": body or fields})
            result = {"supported": True, "valid": bool(data.get("valid")), "player_name": data.get("player_name") or ""}
        except Exception as e:  # 422: couldn't confirm, 502/503: check is down — never block the order for it
            return {"supported": False, "error": str(e)[:200]}
        self._account_cache[key] = (time.time() + 600, result)
        return result

    async def close(self):
        await super().close()
        if self.glory:
            await self.glory.close()


def supplier_kind(key: str) -> str:
    return "fazer" if key.startswith("fc_") else "donatix" if key else ""


def supplier_name(key: str) -> str:
    return {"fazer": "FazerCards", "donatix": "Donatix"}.get(supplier_kind(key), "—")


class SupplierSwitch:
    """The supplier everyone imports. The API key can be replaced at runtime (/panel) without a restart."""

    def __init__(self):
        self.impl = ManualSupplier()
        self.configure(config.overrides.get("supplier_api_key") or config.supplier_api_key)

    def configure(self, key: str):
        url = config.supplier_api_url
        if supplier_kind(key) == "fazer":
            dx_key = config.overrides.get("donatix_api_key") or config.donatix_api_key
            glory = DonatixSupplier(DONATIX_URL, dx_key) if dx_key.startswith("dx_") else None
            self.impl = FazerCardsSupplier(url if "fzr" in url else FAZER_URL, key, glory)
        elif key:
            self.impl = DonatixSupplier(url if "donatix" in url else DONATIX_URL, key)
        else:
            self.impl = ManualSupplier()

    def __getattr__(self, name):
        return getattr(self.impl, name)


supplier = SupplierSwitch()
