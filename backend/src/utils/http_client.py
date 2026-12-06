"""HTTP client with retry logic and rate limiting."""

import asyncio
import logging
import random
import time

import httpx
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from backend.utils.host_policy import (
    ResponseRefused,
    host_for_url,
    retry_after_seconds,
    tool_user_agent,
)
from backend.utils.shared_gate import RequestSpec, SharedGate, active_gate
from backend.utils.text_encoding import decode_page_bytes

logger = logging.getLogger(__name__)

# 401, 403, and 429 are refusals. urllib3 2 retries 429 when Retry-After is set
# even if 429 is absent from status_forcelist. Never put these on the retry list.
_NEVER_RETRY_STATUS = frozenset({401, 403, 429})


class HTTPClient:
    """HTTP client with retry logic and rate limiting."""

    DEFAULT_HEADERS = {
        "User-Agent": tool_user_agent(),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
        "Accept-Language": "ja,en-US;q=0.7,en;q=0.3",
        "Accept-Encoding": "gzip, deflate, br",
        "Connection": "keep-alive",
    }

    def __init__(
        self,
        max_retries: int = 3,
        backoff_factor: float = 0.5,
        min_request_interval: float = 1.0,
        timeout: float = 30.0,
        headers: dict[str, str] | None = None,
        retry_statuses: tuple[int, ...] | None = None,
        gate: SharedGate | None = None,
    ):
        """Initialize HTTP client.

        Args:
            max_retries: Maximum number of retry attempts
            backoff_factor: Backoff factor for retries
            min_request_interval: Minimum seconds between requests
            timeout: Request timeout in seconds
            headers: Extra headers stored on the Session and sent with every request
        """
        self.max_retries = max_retries
        self.backoff_factor = backoff_factor
        self.min_request_interval = min_request_interval
        self.timeout = timeout
        # 429 is a rate limit. Do not retry it. 5xx still may be retried.
        requested = retry_statuses if retry_statuses is not None else (500, 502, 503, 504)
        self.retry_statuses = tuple(code for code in requested if code not in _NEVER_RETRY_STATUS)
        self._extra_headers = dict(headers or {})
        self._last_request_time: float = 0
        self._session: requests.Session | None = None
        self._gate = gate
        self._success_hook = None
        self.last_response_headers: dict[str, str] = {}
        self.served_cached_copy = False

    def update_headers(self, headers: dict[str, str]) -> None:
        """Store headers on the Session so later requests send them."""
        self._extra_headers.update(headers)
        if self._session is not None:
            self._session.headers.update(headers)

    def _get_session(self) -> requests.Session:
        """Get or create requests session with retry configuration."""
        if self._session is None:
            self._session = requests.Session()
            retry_strategy = Retry(
                total=self.max_retries,
                backoff_factor=self.backoff_factor,
                status_forcelist=list(self.retry_statuses),
                allowed_methods=["GET", "HEAD", "OPTIONS", "POST"],
                respect_retry_after_header=False,
            )
            adapter = HTTPAdapter(max_retries=retry_strategy)
            self._session.mount("http://", adapter)
            self._session.mount("https://", adapter)
            self._session.headers.update(self.DEFAULT_HEADERS)
            self._session.headers.update(self._extra_headers)
        return self._session

    def _headers_for(self, headers: dict | None) -> dict[str, str]:
        """Merge default, session, and per-request headers and keep them on the Session."""
        merged = {**self.DEFAULT_HEADERS, **self._extra_headers}
        if headers:
            merged.update(headers)
        session = self._get_session()
        session.headers.update(merged)
        return merged

    def _wait_for_rate_limit(self) -> None:
        """Wait to respect rate limiting."""
        elapsed = time.time() - self._last_request_time
        if elapsed < self.min_request_interval:
            sleep_time = self.min_request_interval - elapsed + random.uniform(0, 0.5)
            time.sleep(sleep_time)

    def get(
        self,
        url: str,
        params: dict | None = None,
        headers: dict | None = None,
        encoding: str | None = None,
    ) -> str:
        """Make GET request and return response text.

        Args:
            url: URL to request
            params: Query parameters
            headers: Additional headers
            encoding: Response encoding (auto-detected if not specified)

        Returns:
            Response text content
        """
        spec = RequestSpec("GET", url, params=_str_map(params), encoding=encoding)

        def send(target: RequestSpec, *, govern: bool) -> str:
            return self._raw_get(
                target.url,
                params=target.params,
                headers=headers,
                encoding=target.encoding,
                govern=govern,
            )

        return self._dispatch(spec, send)

    def post(
        self,
        url: str,
        data: dict | None = None,
        headers: dict | None = None,
        encoding: str | None = None,
    ) -> str:
        """Make POST request and return response text.

        Args:
            url: URL to request
            data: Form body. JRA accessD expects ``cname``.
            headers: Additional headers
            encoding: Response encoding (auto-detected if not specified)

        Returns:
            Response text content
        """
        spec = RequestSpec(
            "POST",
            url,
            data=_str_map(data),
            encoding=encoding,
        )

        def send(target: RequestSpec, *, govern: bool) -> str:
            return self._raw_post(
                target.url,
                data=target.data,
                headers=headers,
                encoding=target.encoding,
                govern=govern,
            )

        return self._dispatch(spec, send)

    def _dispatch(self, spec: RequestSpec, send) -> str:
        """Governed hosts use the shared gate. Loopback keeps the instance interval."""
        host_id = host_for_url(spec.url)
        if host_id is None:
            self._wait_for_rate_limit()
            return send(spec, govern=False)
        gate = self._gate if self._gate is not None else active_gate()
        return gate.transact(
            spec,
            lambda target: send(target, govern=True),
            on_success=self._success_hook,
        )

    def _raw_get(
        self,
        url: str,
        *,
        params: dict | None,
        headers: dict | None,
        encoding: str | None,
        govern: bool,
    ) -> str:
        session = self._get_session()
        request_headers = self._headers_for(headers)
        try:
            logger.debug("Requesting: %s", url)
            response = session.get(
                url,
                params=params,
                headers=request_headers,
                timeout=self.timeout,
            )
            self._remember_response(response)
            return _accepted_body(response, encoding, govern=govern)
        except requests.RequestException as exc:
            logger.error("Request failed for %s: %s", url, exc)
            raise
        finally:
            self._last_request_time = time.time()

    def _raw_post(
        self,
        url: str,
        *,
        data: dict | None,
        headers: dict | None,
        encoding: str | None,
        govern: bool,
    ) -> str:
        session = self._get_session()
        request_headers = self._headers_for(headers)
        try:
            logger.debug("Posting: %s", url)
            response = session.post(
                url,
                data=data,
                headers=request_headers,
                timeout=self.timeout,
            )
            self._remember_response(response)
            return _accepted_body(response, encoding, govern=govern)
        except requests.RequestException as exc:
            logger.error("Request failed for %s: %s", url, exc)
            raise
        finally:
            self._last_request_time = time.time()

    def _remember_response(self, response: requests.Response) -> None:
        """Keep the headers of the last response. A cache HIT is sticky until cleared."""
        from backend.scrapers.track_freshness import cached_copy_warning

        headers = {str(key).lower(): str(value) for key, value in response.headers.items()}
        self.last_response_headers = headers
        if cached_copy_warning(headers):
            self.served_cached_copy = True

    def close(self) -> None:
        """Close the session."""
        if self._session:
            self._session.close()
            self._session = None


def _text_from_response(response: requests.Response, requested: str | None) -> str:
    """Unicode text. EUC-JP bytes are not decoded as UTF-8."""
    content_type = response.headers.get("Content-Type")
    return decode_page_bytes(
        response.content,
        requested=requested,
        content_type=content_type,
    )


def _str_map(bag: dict | None) -> dict[str, str] | None:
    if not bag:
        return None
    return {str(key): str(value) for key, value in bag.items()}


def _accepted_body(response: requests.Response, encoding: str | None, *, govern: bool) -> str:
    """Text from a response. A governed refusal is raised before the body is returned."""
    body = ""
    try:
        body = _text_from_response(response, encoding)
    except Exception:
        body = response.text or ""
    if govern:
        refused = _refusal(response, body)
        if refused is not None:
            raise refused
    try:
        response.raise_for_status()
    except requests.HTTPError:
        logger.error("Request failed with HTTP %s", response.status_code)
        raise
    return body


def _refusal(response: requests.Response, body: str) -> ResponseRefused | None:
    status = response.status_code
    retry_after = retry_after_seconds(response.headers.get("Retry-After"), time.time())
    if status == 429:
        return ResponseRefused(
            "returned 429",
            status=429,
            reason="http_429",
            retry_after=retry_after,
        )
    if status == 401:
        return ResponseRefused("requires login", status=401, reason="login")
    if status == 403:
        reason = _block_reason(body) or "http_403"
        return ResponseRefused(
            "returned 403",
            status=403,
            reason=reason,
            retry_after=retry_after,
        )
    if status < 400:
        reason = _block_reason(body)
        if reason:
            message = "returned a captcha" if reason == "captcha" else "returned a challenge"
            if reason == "http_403":
                message = "returned 403"
            return ResponseRefused(message, status=None, reason=reason)
    return None


def _block_reason(body: str) -> str | None:
    from backend.scrapers.page_fallback import page_block_reason

    return page_block_reason(body)


class AsyncHTTPClient:
    """Async HTTP client with retry logic and rate limiting."""

    DEFAULT_HEADERS = HTTPClient.DEFAULT_HEADERS

    def __init__(
        self,
        max_retries: int = 3,
        backoff_factor: float = 0.5,
        min_request_interval: float = 1.0,
        timeout: float = 30.0,
    ):
        """Initialize async HTTP client."""
        self.max_retries = max_retries
        self.backoff_factor = backoff_factor
        self.min_request_interval = min_request_interval
        self.timeout = timeout
        self._last_request_time: float = 0
        self._client: httpx.AsyncClient | None = None
        self._lock = asyncio.Lock()

    async def _get_client(self) -> httpx.AsyncClient:
        """Get or create async client."""
        if self._client is None:
            self._client = httpx.AsyncClient(
                headers=self.DEFAULT_HEADERS,
                timeout=httpx.Timeout(self.timeout),
                follow_redirects=True,
            )
        return self._client

    async def _wait_for_rate_limit(self) -> None:
        """Wait to respect rate limiting."""
        async with self._lock:
            elapsed = time.time() - self._last_request_time
            if elapsed < self.min_request_interval:
                sleep_time = self.min_request_interval - elapsed + random.uniform(0, 0.5)
                await asyncio.sleep(sleep_time)
            self._last_request_time = time.time()

    async def get(
        self,
        url: str,
        params: dict | None = None,
        headers: dict | None = None,
    ) -> str:
        """Make async GET request.

        Args:
            url: URL to request
            params: Query parameters
            headers: Additional headers

        Returns:
            Response text content
        """
        if host_for_url(url) is not None:
            return await asyncio.to_thread(self._sync_get, url, params, headers)
        await self._wait_for_rate_limit()

        client = await self._get_client()
        request_headers = {**self.DEFAULT_HEADERS}
        if headers:
            request_headers.update(headers)

        for attempt in range(self.max_retries + 1):
            try:
                logger.debug(f"Async requesting: {url} (attempt {attempt + 1})")
                response = await client.get(url, params=params, headers=request_headers)
                response.raise_for_status()
                return decode_page_bytes(
                    response.content,
                    requested=None,
                    content_type=response.headers.get("content-type"),
                )

            except httpx.HTTPError as e:
                status = getattr(getattr(e, "response", None), "status_code", None)
                if status in {401, 403, 429} or attempt == self.max_retries:
                    logger.error(f"Async request failed for {url}: {e}")
                    raise
                wait_time = self.backoff_factor * (2**attempt)
                logger.warning(f"Request failed, retrying in {wait_time}s: {e}")
                await asyncio.sleep(wait_time)

        raise RuntimeError("Unexpected end of retry loop")

    def _sync_get(
        self,
        url: str,
        params: dict | None,
        headers: dict | None,
    ) -> str:
        """Governed async calls share the same gate as the sync client."""
        client = HTTPClient(
            max_retries=self.max_retries,
            backoff_factor=self.backoff_factor,
            timeout=self.timeout,
        )
        try:
            return client.get(url, params=params, headers=headers)
        finally:
            client.close()

    async def close(self) -> None:
        """Close the async client."""
        if self._client:
            await self._client.aclose()
            self._client = None
