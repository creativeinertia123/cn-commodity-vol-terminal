from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

import requests

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class BrowserHttpSession:
    """HTTP wrapper forcing a real browser User-Agent on attempt 1 and every retry.

    TLS certificate verification is mandatory and verify=False is rejected. Only
    optional legacy HTTP fallback paths use HTTP; primary market data is TqSdk.
    """

    def __init__(self, timeout_s: float = 15.0) -> None:
        self.timeout_s = timeout_s
        self.session = requests.Session()
        self.session.headers["User-Agent"] = BROWSER_UA
        self.audit: list[dict[str, Any]] = []

    def request(self, method: str, url: str, *, headers: dict[str, str] | None = None,
                retries: int = 1, **kwargs: Any) -> requests.Response:
        if kwargs.get("verify") is False:
            raise ValueError("TLS certificate verification cannot be disabled")
        kwargs["verify"] = True
        kwargs.setdefault("timeout", self.timeout_s)
        merged = dict(headers or {})
        merged["User-Agent"] = BROWSER_UA
        last_exc: Exception | None = None
        for attempt in range(1, max(1, retries) + 1):
            try:
                resp = self.session.request(method.upper(), url, headers=merged, **kwargs)
                self.audit.append({"method": method.upper(), "host": urlsplit(url).hostname,
                                   "attempt": attempt, "status": resp.status_code, "browser_ua_first_attempt": True})
                if resp.status_code < 500 and resp.status_code not in (403, 412, 429):
                    return resp
                last_exc = RuntimeError(f"HTTP status {resp.status_code}")
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                self.audit.append({"method": method.upper(), "host": urlsplit(url).hostname,
                                   "attempt": attempt, "error": type(exc).__name__, "browser_ua_first_attempt": True})
        raise last_exc if last_exc is not None else RuntimeError("HTTP request failed")

    def get(self, url: str, **kwargs: Any) -> requests.Response:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> requests.Response:
        return self.request("POST", url, **kwargs)
