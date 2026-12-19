"""Gemini 3 Months Reseller API client (https://subcription.online/api/v1/gemini-3m)."""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

BASE_URL = "https://subcription.online/api/v1/gemini-3m"

_G3M_ERROR_MESSAGES_RU: dict[str, str] = {
    "wrong_password": "Неверный пароль от аккаунта Google.",
    "2fa_not_enabled": "На аккаунте не включена двухфакторная аутентификация (2FA).",
    "invalid_2fa": "Неверный ключ Authenticator (2FA) или неверные/уже использованные резервные коды.",
    "2fa_option_unavailable_need_backup": "Вход через Authenticator сейчас недоступен для этого аккаунта — нужны два 8-значных резервных кода.",
    "2fa_option_unavailable_need_totp": "Вход по резервным кодам недоступен для этого аккаунта — нужен ключ Authenticator (2FA).",
    "2fa_option_unavailable": "Выбранный способ проверки 2FA недоступен для этого аккаунта.",
    "parental_supervision": "На аккаунте включён родительский контроль (Family Link) — активация невозможна.",
    "payment_risk_blocked": "Google отклонил операцию по проверке безопасности аккаунта.",
    "payment_profile_exists": "На аккаунте уже существует платёжный профиль Google — его нужно закрыть перед активацией.",
    "google_one_already_active": "На этом аккаунте уже активна или была ранее подписка Google One / Gemini Pro.",
    "captcha_blocked": "Google запросил капчу при входе — попробуйте другой способ 2FA или другой аккаунт.",
    "login_notification_denied": "Отклонён запрос подтверждения входа на устройстве.",
    "backup_code_not_enabled": "На аккаунте не настроены 8-значные резервные коды 2FA.",
    "name_field_not_found": "Аккаунт требует дополнительной проверки Google — попробуйте другой способ 2FA или другой аккаунт.",
    "cannot_cancel_in_queue": "Задачу нельзя отменить: она уже запущена в работу.",
    "task_not_cancelable": "Эту задачу уже нельзя отменить.",
    "invalid_cdk": "Неверный или неизвестный CDK-ключ.",
    "rate_limited": "Превышен лимит запросов к API, нужно подождать.",
    "upstream_unavailable": "Сервер активации временно недоступен, повторите чуть позже.",
    "submission_outcome_unknown": "Таймаут провайдера при отправке задачи (повтор безопасен с тем же ключом).",
    "provider_status_unconfirmed": "Статус провайдера временно не подтверждён — проверяем повторно.",
    "network_error": "Временная сетевая ошибка при активации.",
    "system_channel_error": "Временный системный сбой канала активации.",
    "unknown_error": "Неизвестная ошибка провайдера при активации.",
}


def translate_g3m_error(error_code: str | None, fallback_message: str | None = None) -> str:
    code = str(error_code or "").strip().lower()
    if code in _G3M_ERROR_MESSAGES_RU:
        return _G3M_ERROR_MESSAGES_RU[code]
    if fallback_message:
        return str(fallback_message).strip()
    if code:
        return f"Ошибка активации ({code})."
    return "Ошибка активации в API."


def mask_cdk(cdk: str | None) -> str:
    s = str(cdk or "").strip()
    if not s:
        return "не задан"
    if len(s) <= 8:
        return s[:2] + "…" + s[-2:]
    return f"{s[:4]}…{s[-4:]}"


class Gemini3MError(RuntimeError):
    def __init__(
        self,
        status: int,
        error_code: str,
        message: str,
        *,
        retry_after: int | None = None,
        details: dict[str, Any] | None = None,
    ):
        super().__init__(f"[{status}] {error_code}: {message}")
        self.status = status
        self.error_code = error_code
        self.message = message
        self.retry_after = retry_after
        self.details = details or {}

    @property
    def outcome_unknown(self) -> bool:
        code = str(self.error_code or "").strip().lower()
        return (
            self.status in (0, 408)
            or 500 <= self.status < 600
            or code in (
                "timeout",
                "network_error",
                "upstream_unavailable",
                "submission_outcome_unknown",
                "provider_status_unconfirmed",
                "invalid_json",
            )
        )


class Gemini3MClient:
    def __init__(self, base_url: str = BASE_URL, timeout: int = 25):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _request(
        self,
        method: str,
        path: str,
        *,
        cdk: str | None = None,
        payload: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        max_retries: int = 2,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        headers: dict[str, str] = {
            "User-Agent": "funpay-g3m-reseller-bot/1.0",
            "Accept": "application/json",
        }
        if cdk:
            headers["Authorization"] = f"Bearer {cdk.strip()}"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key.strip()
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
                        raise Gemini3MError(
                            resp.status,
                            "INVALID_JSON",
                            f"Invalid JSON response: {exc}",
                        ) from exc
                    if not isinstance(body, dict):
                        raise Gemini3MError(
                            resp.status,
                            "INVALID_JSON",
                            "JSON response must be an object",
                        )
                    if resp.status == 202 and body.get("error_code") == "submission_outcome_unknown":
                        if attempt < max_retries:
                            time.sleep(2.0 * (attempt + 1))
                            continue
                        raise Gemini3MError(
                            202,
                            "submission_outcome_unknown",
                            str(body.get("message") or "Provider submission outcome unknown"),
                            details=body,
                        )
                    if body.get("success") is False:
                        raise Gemini3MError(
                            resp.status,
                            str(body.get("error_code") or "api_error"),
                            str(body.get("message") or "Unknown API error"),
                            retry_after=body.get("retry_after"),
                            details=body,
                        )
                    return body
            except urllib.error.HTTPError as exc:
                try:
                    raw = exc.read().decode("utf-8", errors="replace")
                    try:
                        body = json.loads(raw) if raw else {}
                    except json.JSONDecodeError:
                        body = {}
                    if not isinstance(body, dict):
                        body = {}
                    code = str(body.get("error_code") or f"HTTP_{exc.code}")
                    msg = str(body.get("message") or exc.reason or raw[:200] or f"HTTP {exc.code}")
                    retry_after_raw = body.get("retry_after")
                    if retry_after_raw is None and exc.headers:
                        retry_after_raw = exc.headers.get("Retry-After")
                    try:
                        retry_after = int(retry_after_raw) if retry_after_raw is not None else None
                    except (TypeError, ValueError):
                        retry_after = None

                    if exc.code in (429, 502, 504) and attempt < max_retries and method.upper() == "GET":
                        delay = min(max(retry_after or 2, 1), 10)
                        time.sleep(delay)
                        continue
                    if exc.code == 429 and idempotency_key and attempt < max_retries:
                        delay = min(max(retry_after or 3, 1), 10)
                        time.sleep(delay)
                        continue
                    raise Gemini3MError(
                        exc.code,
                        code,
                        msg,
                        retry_after=retry_after,
                        details=body,
                    ) from exc
                finally:
                    exc.close()
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if attempt < max_retries and (method.upper() == "GET" or idempotency_key):
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise Gemini3MError(0, "network_error", str(exc)) from exc

        raise Gemini3MError(0, "unknown_error", "Exhausted retries")

    def get_balance(self, cdk: str) -> dict[str, Any]:
        return self._request("GET", "/balance", cdk=cdk)

    def get_queue(self, cdk: str) -> dict[str, Any]:
        return self._request("GET", "/queue", cdk=cdk)

    def submit_task(
        self,
        cdk: str,
        *,
        email: str,
        password: str,
        verification_method: str,
        secret_key: str | None = None,
        backup_code_1: str | None = None,
        backup_code_2: str | None = None,
        idempotency_key: str,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "email": email.strip(),
            "password": password,
            "verification_method": verification_method,
        }
        if verification_method == "authenticator":
            payload["secret_key"] = str(secret_key or "").strip().replace(" ", "").upper()
        elif verification_method == "backup_code":
            payload["backup_code_1"] = str(backup_code_1 or "").strip()
            payload["backup_code_2"] = str(backup_code_2 or "").strip()
        else:
            raise ValueError(f"Unsupported verification_method: {verification_method}")
        return self._request(
            "POST",
            "/tasks",
            cdk=cdk,
            payload=payload,
            idempotency_key=idempotency_key,
        )

    def get_task(self, cdk: str, task_id: int | str) -> dict[str, Any]:
        return self._request("GET", f"/tasks/{task_id}", cdk=cdk)

    def list_tasks(self, cdk: str, limit: int = 50) -> dict[str, Any]:
        lim = max(1, min(100, int(limit)))
        return self._request("GET", f"/tasks?limit={lim}", cdk=cdk)

    def cancel_task(self, cdk: str, task_id: int | str) -> dict[str, Any]:
        return self._request("POST", f"/tasks/{task_id}/cancel", cdk=cdk, payload={})
