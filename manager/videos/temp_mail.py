"""Zero-dependency temporary email clients (Mail.tm primary, GuerrillaMail fallback)."""

from __future__ import annotations

import json
import re
import secrets
import string
import time
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener


_URL_RE = re.compile(r'https?://[^\s<>"\']+')


def _random_str(length: int = 10) -> str:
    alphabet = string.ascii_lowercase + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


class BaseTempMailClient:
    """Shared polling logic for temporary email providers."""

    email: str | None = None

    def create_inbox(self, prefix: str | None = None) -> str:
        raise NotImplementedError

    def list_messages(self) -> list[dict[str, Any]]:
        raise NotImplementedError

    def get_message_text(self, msg: dict[str, Any]) -> str:
        raise NotImplementedError

    def wait_for_confirmation_url(
        self,
        timeout: int = 90,
        poll_interval: int = 3,
        sender_hint: str = "pythonanywhere.com",
    ) -> str:
        """Poll inbox until a PythonAnywhere confirmation URL arrives or timeout expires."""
        deadline = time.monotonic() + timeout
        seen_ids: set[str] = set()

        while time.monotonic() < deadline:
            for msg in self.list_messages():
                msg_id = str(msg.get("id") or msg.get("mail_id") or "")
                if not msg_id or msg_id in seen_ids:
                    continue
                seen_ids.add(msg_id)

                sender = str(
                    (msg.get("from") or {}).get("address", "")
                    if isinstance(msg.get("from"), dict)
                    else msg.get("mail_from", "")
                ).lower()
                if "guerrillamail" in sender:
                    continue
                if sender_hint and sender and sender_hint.lower() not in sender:
                    continue

                body = self.get_message_text(msg)
                urls = _URL_RE.findall(body or "")
                confirm_urls = [u for u in urls if "pythonanywhere.com" in u and "confirm" in u.lower()]
                if confirm_urls:
                    return confirm_urls[0]
                pa_urls = [u for u in urls if "pythonanywhere.com" in u]
                if pa_urls:
                    return pa_urls[0]

            time.sleep(poll_interval)

        raise TimeoutError(f"Tasdiqlash xati {timeout}s ichida kelmadi ({self.email})")


class MailTmClient(BaseTempMailClient):
    """Client for https://api.mail.tm (primary)."""

    API_BASE = "https://api.mail.tm"

    def __init__(self, timeout: int = 15) -> None:
        self.timeout = timeout
        self.token: str | None = None
        self.email: str | None = None
        self.password: str | None = None
        self._opener = build_opener(ProxyHandler({}))

    def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        auth: bool = False,
    ) -> Any:
        url = f"{self.API_BASE}{path}"
        headers = {
            "Accept": "application/json",
            "User-Agent": "HLSClusterTempMail/1.0",
        }
        data: bytes | None = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode("utf-8")
        if auth and self.token:
            headers["Authorization"] = f"Bearer {self.token}"

        req = Request(url, data=data, headers=headers, method=method)
        for attempt in range(5):
            try:
                with self._opener.open(req, timeout=self.timeout) as resp:
                    raw = resp.read().decode("utf-8")
                    return json.loads(raw) if raw else None
            except HTTPError as exc:
                err = exc.read().decode("utf-8", errors="replace")
                if exc.code == 429 and attempt < 4:
                    retry_after = exc.headers.get("Retry-After")
                    delay = float(retry_after) if retry_after and retry_after.isdigit() else 3.0 * (attempt + 1)
                    time.sleep(delay)
                    continue
                raise RuntimeError(f"Mail.tm HTTP {exc.code}: {err}") from exc

    def get_domains(self) -> list[str]:
        res = self._request("GET", "/domains")
        items = res.get("hydra:member", []) if isinstance(res, dict) else res
        return [d["domain"] for d in items if d.get("isActive", True) and d.get("domain")]

    def create_inbox(self, prefix: str | None = None, password: str | None = None) -> str:
        domains = self.get_domains()
        if not domains:
            raise RuntimeError("No active Mail.tm domains available.")

        username = prefix or f"pa_{_random_str(10)}"
        self.email = f"{username}@{domains[0]}"
        self.password = password or _random_str(16)

        self._request(
            "POST",
            "/accounts",
            payload={"address": self.email, "password": self.password},
        )
        token_res = self._request(
            "POST",
            "/token",
            payload={"address": self.email, "password": self.password},
        )
        self.token = token_res["token"]
        return self.email

    def list_messages(self) -> list[dict[str, Any]]:
        res = self._request("GET", "/messages", auth=True)
        if isinstance(res, dict):
            return res.get("hydra:member", [])
        return res or []

    def fetch_message(self, msg_id: str) -> dict[str, Any]:
        return self._request("GET", f"/messages/{msg_id}", auth=True)

    def get_message_text(self, msg: dict[str, Any]) -> str:
        full = self.fetch_message(str(msg["id"]))
        html = full.get("html")
        html_str = "\n".join(html) if isinstance(html, list) else str(html or "")
        return f"{full.get('subject', '')}\n{full.get('text', '')}\n{html_str}"


class GuerrillaMailClient(BaseTempMailClient):
    """Client for https://api.guerrillamail.com/ajax.php (fallback)."""

    API_BASE = "https://api.guerrillamail.com/ajax.php"

    def __init__(self, sid_token: str | None = None, timeout: int = 15) -> None:
        self.timeout = timeout
        self.sid_token = sid_token
        self.email: str | None = None
        self._opener = build_opener(ProxyHandler({}))

    def _request(
        self,
        f_name: str,
        method: str = "GET",
        data: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        query = dict(params or {})
        query["f"] = f_name
        if self.sid_token:
            query["sid_token"] = self.sid_token

        url = f"{self.API_BASE}?{urlencode(query)}"
        headers = {
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
        }
        encoded_data: bytes | None = None
        if method == "POST" and data is not None:
            encoded_data = urlencode(data).encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"

        req = Request(url, data=encoded_data, headers=headers, method=method)
        with self._opener.open(req, timeout=self.timeout) as resp:
            res_data = json.loads(resp.read().decode("utf-8"))

        if res_data.get("sid_token"):
            self.sid_token = res_data["sid_token"]
        if res_data.get("email_addr"):
            self.email = res_data["email_addr"]
        return res_data

    def create_inbox(self, prefix: str | None = None) -> str:
        res = self._request("get_email_address")
        if prefix:
            res = self._request(
                "set_email_user",
                method="POST",
                data={"email_user": prefix, "domain": "guerrillamail.com", "sid_token": self.sid_token},
            )
        self.email = res.get("email_addr")
        if not self.email:
            raise RuntimeError("Failed to obtain GuerrillaMail address.")
        return self.email

    def list_messages(self) -> list[dict[str, Any]]:
        res = self._request("get_email_list", params={"offset": 0})
        return res.get("list") or []

    def fetch_message(self, email_id: str) -> dict[str, Any]:
        return self._request("fetch_email", params={"email_id": email_id})

    def get_message_text(self, msg: dict[str, Any]) -> str:
        full = self.fetch_message(str(msg["mail_id"]))
        return f"{full.get('mail_subject', '')}\n{full.get('mail_body', '')}"


def create_temp_mail(provider: str = "mail.tm", fallback: bool = True) -> BaseTempMailClient:
    """Initialize a temporary email inbox, defaulting to Mail.tm with GuerrillaMail fallback."""
    order = ["mail.tm", "guerrillamail"] if provider == "mail.tm" else ["guerrillamail", "mail.tm"]
    if not fallback:
        order = [provider]

    last_err: Exception | None = None
    for name in order:
        try:
            client: BaseTempMailClient = MailTmClient() if name == "mail.tm" else GuerrillaMailClient()
            client.create_inbox()
            return client
        except Exception as exc:
            last_err = exc
    raise RuntimeError(f"Barcha temp-mail servislari ishlamadi: {last_err}")
