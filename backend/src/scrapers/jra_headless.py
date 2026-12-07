"""Optional Playwright fetch for JRA public pages.

The context uses the tool User-Agent. A 401, 403, captcha, or login wall
stops the request. This module does not impersonate a browser, rotate
proxies, or open a second browser after a refusal. Playwright is optional:
a missing browser falls back to the HTTP client when the caller asked for
that, and never raises ImportError to the command. One navigation is one
request on the shared gate.
"""

from __future__ import annotations

import html
import logging
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from backend.scrapers.jra_gate import GATE_EXCEPTIONS
from backend.scrapers.page_fallback import (
    HEADLESS_UNAVAILABLE,
    PAGE_FORBIDDEN,
    PAGE_LOGIN,
    AccessBlocked,
    HeadlessUnavailableError,
    _blocked_for_page,
    await_page_ready,
    looks_like_login_wall,
)
from backend.scrapers.track_freshness import cached_copy_warning, fresh_track_headers
from backend.utils.host_policy import ResponseRefused, host_for_url, tool_user_agent
from backend.utils.shared_gate import RequestSpec, active_gate

logger = logging.getLogger(__name__)

FetchMode = Literal["html", "headless", "auto"]
HEADLESS_RENDER_FAILED = "headless render failed"
MIN_INTERVAL = 1.5

_shared: HeadlessSession | None = None


def close_shared() -> None:
    """Close the process-wide browser, if a JRA fetch opened one."""
    global _shared
    if _shared is not None:
        _shared.close()
        _shared = None


def shared_session() -> HeadlessSession:
    """One Chromium for JRA card, odds, payout, and track requests."""
    global _shared
    if _shared is None:
        _shared = HeadlessSession()
    return _shared


def running_shared_session() -> HeadlessSession | None:
    """The Chromium already started for this process, or None.

    Does not launch a browser. A second Playwright driver must not be started
    while this session is open.
    """
    if _shared is None or _shared._browser is None:
        return None
    return _shared


def _with_query(url: str, params: dict[str, str] | None) -> str:
    if not params:
        return url
    parts = urlsplit(url)
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    pairs.extend((key, value) for key, value in params.items())
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(pairs), parts.fragment))


def _denied(status: int | None, body: str) -> AccessBlocked | None:
    if status == 429:
        return AccessBlocked(429, "returned 429", reason="http_429")
    if status in {401, 403}:
        message = PAGE_FORBIDDEN if status == 403 else PAGE_LOGIN
        reason = "http_403" if status == 403 else "login"
        return AccessBlocked(status, message, reason=reason)
    if looks_like_login_wall(body):
        return AccessBlocked(401, PAGE_LOGIN, reason="login")
    return _blocked_for_page(body)


class HeadlessSession:
    """One Chromium. Tool User-Agent. Spacing comes from the shared gate."""

    def __init__(self, min_interval: float = MIN_INTERVAL) -> None:
        self.min_interval = min_interval
        self._last = 0.0
        self._playwright: Any = None
        self._browser: Any = None
        self.last_response_headers: dict[str, str] = {}
        self.served_cached_copy = False

    def close(self) -> None:
        if self._browser is not None:
            self._browser.close()
            self._browser = None
        if self._playwright is not None:
            self._playwright.stop()
            self._playwright = None

    def get(
        self,
        url: str,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        encoding: str | None = None,
    ) -> str:
        """GET a public URL. Extra headers are ignored so the UA stays the browser's."""
        del headers, encoding
        target = _with_query(url, params)
        return self._run(lambda page: self._goto(page, target), url=target)

    def post(
        self,
        url: str,
        data: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        encoding: str | None = None,
    ) -> str:
        """POST the public form fields. JRA access pages send ``cname``."""
        del headers, encoding
        fields = data or {}
        return self._run(lambda page: self._submit(page, url, fields), url=url, jra_post=True)

    def _browser_or_raise(self) -> Any:
        if self._browser is not None:
            return self._browser
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise HeadlessUnavailableError(HEADLESS_UNAVAILABLE) from exc
        try:
            self._playwright = sync_playwright().start()
            self._browser = self._playwright.chromium.launch(headless=True)
        except Exception as exc:
            self.close()
            raise HeadlessUnavailableError(HEADLESS_UNAVAILABLE) from exc
        return self._browser

    def _run(
        self,
        navigate: Callable[[Any], None],
        *,
        url: str,
        jra_post: bool = False,
    ) -> str:
        spec = RequestSpec("POST" if jra_post else "GET", url)

        def send(_spec: RequestSpec) -> str:
            try:
                return self._navigate(navigate, jra_post=jra_post)
            except AccessBlocked as blocked:
                raise ResponseRefused(
                    str(blocked),
                    status=blocked.status,
                    reason=blocked.reason or "http_403",
                    retry_after=getattr(blocked, "retry_after", None),
                ) from blocked

        try:
            if host_for_url(url) is None:
                return self._navigate(navigate, jra_post=jra_post)
            return active_gate().transact(spec, send)
        except ResponseRefused as refused:
            raise AccessBlocked(
                refused.status,
                str(refused),
                reason=refused.reason
                if refused.reason
                in {
                    "captcha",
                    "challenge",
                    "login",
                    "http_403",
                    "http_429",
                }
                else "http_403",
                retry_after=refused.retry_after,
                host=host_for_url(url) if host_for_url(url) else None,
            ) from refused

    def _navigate(self, navigate: Callable[[Any], None], *, jra_post: bool) -> str:
        browser = self._browser_or_raise()
        context = browser.new_context(user_agent=tool_user_agent())
        page = context.new_page()
        try:
            navigate(page)
            response = getattr(page, "_last_response", None)
            status = response.status if response is not None else None
            self._remember_headers(response)
            body = str(page.content())
            self._count_json(page)
        finally:
            self._last = time.perf_counter()
            page.close()
            context.close()
        blocked = _denied(status if isinstance(status, int) else None, body)
        if blocked is not None:
            raise blocked
        if jra_post and "パラメータエラー" in body:
            logger.warning("JRA rejected the cname. The error page is not parsed into prices.")
        return body

    @staticmethod
    def _count_json(page: Any) -> None:
        """Count JSON the rendered document already inlined. Prices stay in the DOM parsers."""
        try:
            payloads = page.evaluate(
                """() => {
                    const out = [];
                    for (const script of document.scripts) {
                        const type = (script.getAttribute('type') || '').toLowerCase();
                        const text = (script.textContent || '').trim();
                        if (!text) continue;
                        if (type.includes('json') || text.startsWith('{') || text.startsWith('[')) {
                            out.push(text);
                        }
                    }
                    return out.length;
                }"""
            )
        except Exception as exc:
            logger.debug("Headless JSON scan failed: %s", exc)
            return
        if isinstance(payloads, int) and payloads:
            logger.debug("Headless document inlined %s JSON script(s)", payloads)

    def _remember_headers(self, response: object) -> None:
        raw = getattr(response, "headers", None) if response is not None else None
        headers = {str(key).lower(): str(value) for key, value in dict(raw or {}).items()}
        self.last_response_headers = headers
        if cached_copy_warning(headers):
            self.served_cached_copy = True

    @staticmethod
    def _goto(page: Any, url: str) -> None:
        fresh = fresh_track_headers(url)
        if fresh and hasattr(page, "set_extra_http_headers"):
            page.set_extra_http_headers(fresh)
        response = page.goto(url, wait_until="domcontentloaded", timeout=30_000)
        page._last_response = response
        status = response.status if response is not None else None
        if status not in {401, 403, 429}:
            await_page_ready(page, url)

    @staticmethod
    def _submit(page: Any, url: str, fields: dict[str, str]) -> None:
        host = urlsplit(url).netloc
        inputs = "".join(
            f"<input name='{html.escape(key, quote=True)}' "
            f"value='{html.escape(str(value), quote=True)}'>"
            for key, value in fields.items()
        )
        page.goto("about:blank")
        page.set_content(
            f"<form id='f' method='POST' action='{html.escape(url, quote=True)}'>{inputs}</form>"
        )
        page.locator("#f").wait_for(state="attached")
        # set_content is a navigation. Wait for the form action, not the form document.
        with page.expect_navigation(
            wait_until="domcontentloaded",
            timeout=30_000,
            url=lambda target: bool(host) and host in target,
        ) as navigation:
            page.locator("#f").evaluate("form => form.submit()")
        page._last_response = navigation.value


class HeadlessTransport:
    """Send JRA requests through the browser when ``fetch_mode`` asks for it.

    ``html`` uses the inner client. ``headless`` and ``auto`` try the browser
    first. A missing browser or a render error falls back to the inner client.
    ``headless`` records a warning for that fallback. ``auto`` does not.
    A refusal is not sent again through HTTP.
    """

    def __init__(
        self,
        inner: object,
        *,
        mode_of: Callable[[], str],
        session: object | None = None,
    ) -> None:
        self._inner = inner
        self._mode_of = mode_of
        self._session = session
        self.used_headless = False
        self.fallback_warning: str | None = None
        self.last_response_headers: dict[str, str] = {}
        self.served_cached_copy = False

    def _mode(self) -> str:
        mode = self._mode_of()
        if mode in {"headless", "auto"}:
            return mode
        return "html"

    def _note(self, message: str) -> None:
        if self.fallback_warning is None:
            self.fallback_warning = message
        elif message not in self.fallback_warning:
            self.fallback_warning = f"{self.fallback_warning}; {message}"

    def _browser(self) -> object:
        if self._session is None:
            self._session = shared_session()
        return self._session

    def _inner_call(self, method: str, url: str, **kwargs: object) -> str:
        fn = getattr(self._inner, method)
        body = fn(url, **kwargs)
        if not isinstance(body, str):
            raise TypeError("JRA HTTP client did not return text")
        return body

    def _call(self, method: str, url: str, **kwargs: object) -> str:
        if self._mode() == "html":
            self.used_headless = False
            return self._inner_call(method, url, **kwargs)
        try:
            session = self._browser()
            fn = getattr(session, method)
            body = fn(url, **kwargs)
        except AccessBlocked:
            self.used_headless = False
            raise
        except HeadlessUnavailableError:
            self.used_headless = False
            if self._mode() == "headless":
                self._note(HEADLESS_UNAVAILABLE)
            return self._inner_call(method, url, **kwargs)
        except GATE_EXCEPTIONS:
            raise
        except Exception as exc:
            logger.warning("Headless fetch failed for %s: %s", url, exc)
            self.used_headless = False
            if self._mode() == "headless":
                self._note(HEADLESS_RENDER_FAILED)
            return self._inner_call(method, url, **kwargs)
        if not isinstance(body, str):
            raise TypeError("Headless fetch did not return text")
        self.used_headless = True
        return body

    def _capture_headers(self) -> None:
        if self.used_headless and self._session is not None:
            source = self._session
        else:
            source = self._inner
        headers = getattr(source, "last_response_headers", None)
        self.last_response_headers = dict(headers or {})
        if getattr(source, "served_cached_copy", False):
            self.served_cached_copy = True

    @contextmanager
    def cache_metadata(self, **fields: str) -> Iterator[None]:
        """Forward cache metadata to the inner client. The form body stays as posted."""
        binder = getattr(self._inner, "cache_metadata", None)
        if callable(binder) and fields:
            with binder(**fields):
                yield
            return
        yield

    def get(
        self,
        url: str,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        encoding: str | None = None,
    ) -> str:
        try:
            return self._call("get", url, params=params, headers=headers, encoding=encoding)
        finally:
            self._capture_headers()

    def post(
        self,
        url: str,
        data: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        encoding: str | None = None,
    ) -> str:
        try:
            return self._call("post", url, data=data, headers=headers, encoding=encoding)
        finally:
            self._capture_headers()

    def close(self) -> None:
        closer = getattr(self._inner, "close", None)
        if callable(closer):
            closer()
