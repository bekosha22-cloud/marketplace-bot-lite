"""SHOP2TOPUP REST API v1 client (Python 3.10+ stdlib only)."""
from __future__ import annotations

import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from email.utils import parsedate_to_datetime
from typing import Any


def _parse_retry_after(raw: Any, default: int = 5) -> int:
    if raw is None:
        return default
    try:
        return max(1, min(int(float(raw)), 60))
    except (TypeError, ValueError):
        pass
    try:
        dt = parsedate_to_datetime(str(raw).strip())
        delta = dt.timestamp() - time.time()
        return max(1, min(int(delta), 60))
    except Exception:
        return default

BASE_URL = "https://shop2topup.com/api/endpoints/v1"


class Shop2TopupError(RuntimeError):
    def __init__(self, status: int, code: str, message: str, details: dict[str, Any] | None = None):
        super().__init__(f"[{status}] {code}: {message}")
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}

    @property
    def outcome_unknown(self) -> bool:
        return (
            self.status in (0, 408)
            or 500 <= self.status < 600
            or self.code in ("TIMEOUT", "NETWORK_ERROR", "INVALID_JSON")
        )


class Shop2TopupClient:
    def __init__(self, api_key: str, base_url: str = BASE_URL, timeout: int = 25):
        if not api_key or "." not in api_key:
            raise ValueError("S2T_API_KEY must have format '<keyId>.<secret>'")
        self.api_key = api_key.strip()
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        max_retries: int = 2,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "User-Agent": "shop2topup-reseller-bot/1.0",
            "Accept": "application/json",
        }
        data: bytes | None = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode("utf-8")

        for attempt in range(max_retries + 1):
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                    try:
                        body = json.loads(raw) if raw else {}
                    except json.JSONDecodeError as exc:
                        raise Shop2TopupError(
                            resp.status,
                            "INVALID_JSON",
                            f"Invalid JSON response: {exc}",
                        ) from exc
                    if not isinstance(body, dict):
                        raise Shop2TopupError(resp.status, "INVALID_JSON", "Expected a JSON object")
                    if body.get("success") is False:
                        err = body.get("error") or {}
                        raise Shop2TopupError(
                            resp.status,
                            str(err.get("code") or body.get("code") or "API_ERROR"),
                            str(err.get("message") or body.get("msg") or "Unknown API error"),
                            err.get("details"),
                        )
                    return body
            except urllib.error.HTTPError as exc:
                try:
                    raw = exc.read().decode("utf-8", errors="replace")
                    try:
                        body = json.loads(raw)
                    except json.JSONDecodeError:
                        body = {}
                    if not isinstance(body, dict):
                        body = {}
                    err = body.get("error") or {}
                    code = str(err.get("code") or body.get("code") or f"HTTP_{exc.code}")
                    msg = str(err.get("message") or body.get("msg") or raw[:200])
                    retry_after = err.get("retry_after") or (
                        exc.headers.get("Retry-After") if exc.headers else None
                    )
                    if exc.code == 429 and attempt < max_retries:
                        wait_s = _parse_retry_after(retry_after, default=5)
                        time.sleep(wait_s)
                        continue
                    raise Shop2TopupError(exc.code, code, msg, err.get("details")) from exc
                finally:
                    exc.close()
            except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
                reason = getattr(exc, "reason", None)
                is_timeout = isinstance(exc, TimeoutError) or isinstance(reason, TimeoutError)
                code = "TIMEOUT" if is_timeout else "NETWORK_ERROR"
                detail = str(reason or exc)
                raise Shop2TopupError(0, code, detail) from exc

        raise Shop2TopupError(429, "RATE_LIMIT_EXCEEDED", "Retries exhausted")

    def get_account(self) -> dict[str, Any]:
        return self._request("GET", "/account")

    def list_categories(self) -> list[dict[str, Any]]:
        res = self._request("GET", "/catalog/categories")
        return res.get("data") or res.get("categories") or []

    def list_subcategories(self, category_id: int) -> list[dict[str, Any]]:
        q = urllib.parse.urlencode({"categoryId": category_id})
        res = self._request("GET", f"/catalog/subcategories?{q}")
        return res.get("data") or res.get("subcategories") or []

    def get_category_requirements(self, category_id: int) -> list[dict[str, Any]]:
        res = self._request("GET", f"/catalog/category/{category_id}/requirements")
        return res.get("data") or res.get("requirements") or []

    def get_item_price(self, item_id: int) -> dict[str, Any]:
        return self._request("GET", f"/catalog/subcategory/{item_id}/price")

    def validate_player(self, item_id: int, requirements: dict[str, str]) -> dict[str, Any]:
        body: dict[str, Any] = {"sub_category_id": item_id, **requirements}
        return self._request("POST", "/player/validate", body)

    def create_order(
        self,
        order_id: str,
        item_id: int,
        quantity: int,
        requirements: dict[str, str],
        expected_unit_price: str,
    ) -> dict[str, Any]:
        body = {
            "order_id": order_id,
            "sub_category_id": item_id,
            "quantity": quantity,
            "requirements": requirements,
            "expected_unit_price": expected_unit_price,
        }
        return self._request("POST", "/orders/create", body)

    def get_order(self, order_id: str) -> dict[str, Any]:
        return self._request("GET", f"/orders/{order_id}")
