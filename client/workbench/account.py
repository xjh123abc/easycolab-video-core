"""Colab account authorization for the loopback workbench."""
from __future__ import annotations

import asyncio
import re
import secrets
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

from google_auth_oauthlib.flow import InstalledAppFlow
from oauthlib.oauth2 import OAuth2Error
from requests import RequestException

import colab_bridge

LOGIN_TTL = 600
AUTH_CODE = re.compile(r"[A-Za-z0-9_./+=-]{4,2048}")
ACCOUNT_MASK = re.compile(r"[^\s@]{1,2}\*{3}[^\s@]?@[A-Za-z0-9.-]{1,253}")


class LoginError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(repr=False)
class PendingLogin:
    cookie: str
    flow: InstalledAppFlow
    expires: float


class ColabAccount:
    def __init__(self) -> None:
        self.state = "unknown"
        self.label = ""
        self.pending: PendingLogin | None = None
        self._checked_at = 0.0
        self._lock = asyncio.Lock()

    def public(self) -> dict:
        result = {"state": self.state}
        if self.state == "signed-in" and self.label:
            result["account"] = self.label
        return result

    def set_state(self, state: str, account: str = "") -> None:
        if state != self.state:
            self.label = ""
        self.state = state
        if state == "signed-in" and ACCOUNT_MASK.fullmatch(account):
            self.label = account
        self._checked_at = time.monotonic()

    async def refresh(self, *, force: bool = False) -> dict:
        async with self._lock:
            if force or not self._checked_at or time.monotonic() - self._checked_at >= 30:
                try:
                    signed_in = await asyncio.to_thread(colab_bridge._has_valid_token)
                    self.set_state("signed-in" if signed_in else "signed-out")
                except (OSError, ValueError, RuntimeError):
                    self.set_state("unknown")
            return self.public()

    async def start(self) -> tuple[dict, str | None]:
        status = await self.refresh(force=True)
        if status["state"] == "signed-in":
            return {"ok": True, "loggedIn": True, "message": "此电脑已经登录 Google Colab。", **status}, None
        if status["state"] == "unknown":
            raise LoginError("auth-unavailable", "暂时无法读取本机登录状态，请重试。")
        try:
            flow = colab_bridge.new_colab_oauth_flow()
            url, _ = flow.authorization_url(prompt="select_account consent", token_usage="remote")
            parsed = urlsplit(url)
            if (parsed.scheme != "https" or parsed.netloc != "accounts.google.com"
                    or not parsed.path.startswith("/o/oauth2/") or not flow.code_verifier):
                raise ValueError("Invalid Google authorization configuration")
        except (OSError, ValueError, RuntimeError):
            raise LoginError("auth-unavailable", "暂时打不开 Google 授权页，请检查网络后重试。") from None
        key = secrets.token_urlsafe(32)
        self.pending = PendingLogin(key, flow, time.monotonic() + LOGIN_TTL)
        return {"ok": True, "url": url, "message": "请在 Google 完成授权，再把授权码填回工作台。"}, key

    def _flow_for(self, cookie: str) -> PendingLogin:
        pending = self.pending
        if not pending or not secrets.compare_digest(pending.cookie, cookie):
            raise LoginError("auth-expired", "请重新打开 Google 授权页，再复制新的授权码。")
        if time.monotonic() >= pending.expires:
            self.pending = None
            raise LoginError("auth-expired", "本次登录已过期，请重新打开 Google 授权页。")
        return pending

    async def complete(self, cookie: str, value: str) -> dict:
        pending = self._flow_for(cookie)
        code = value.strip() if isinstance(value, str) else ""
        if not AUTH_CODE.fullmatch(code):
            raise LoginError("auth-code-rejected", "请粘贴 Google 页面显示的完整授权码。")
        status = await self.refresh(force=True)
        if status["state"] == "signed-in":
            self.pending = None
            return {"ok": True, "loggedIn": True, "message": "此电脑已经登录 Google Colab。", **status}
        if status["state"] == "unknown":
            raise LoginError("auth-unavailable", "暂时无法读取本机登录状态，请重试。")
        async with self._lock:
            try:
                await asyncio.to_thread(pending.flow.fetch_token, code=code, timeout=30)
            except OAuth2Error as error:
                if getattr(error, "error", "") == "invalid_grant":
                    raise LoginError("auth-code-rejected", "授权码无效或已用过，请复制正确的码，或重新打开 Google 授权页。") from None
                raise LoginError("auth-unavailable", "Google 暂时无法完成授权，请重新打开授权页后再试。") from None
            except (RequestException, ValueError):
                raise LoginError("auth-unavailable", "暂时无法连接 Google，请检查网络后重试。") from None
            try:
                await asyncio.to_thread(colab_bridge.activate_colab_credentials, pending.flow.credentials)
            except (OSError, ValueError, RuntimeError):
                self.pending = None
                raise LoginError("auth-expired", "登录未能保存，请重新打开 Google 授权页再试。") from None
            self.set_state("signed-in")
            self.pending = None
        return {"ok": True, "loggedIn": True, "message": "Google Colab 已登录，现在可以申请算力。", **self.public()}

    def cancel(self, cookie: str) -> None:
        if self.pending and secrets.compare_digest(self.pending.cookie, cookie):
            self.pending = None
