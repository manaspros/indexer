"""HTTP for connectors: retries, rate limits and paging. For reads only, since it repeats requests."""
from __future__ import annotations

import time
from collections.abc import Callable, Iterator, Mapping
from typing import Any

import httpx

MINUTE = 60.0


class HttpError(Exception):
    """The source refused or could not be reached. status is None when there was no usable response.

    The message leaves out the body, which may hold content the reader of a log may not see.
    """

    def __init__(self, message: str, status: int | None = None, body: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.body = body


class RateLimited(HttpError):
    """The wait is longer than this caller allows. Resume after retry_at, in epoch seconds."""

    def __init__(self, message: str, retry_at: float, status: int | None = None) -> None:
        super().__init__(message, status)
        self.retry_at = retry_at


def default_limited(response: httpx.Response) -> bool:
    if response.status_code == 429:
        return True
    return response.status_code == 403 and (
        "retry-after" in response.headers
        or _reset_time(response) is not None
        or "rate limit" in response.text.lower())


def _reset_time(response: httpx.Response, reserve: float = 0.0) -> float | None:
    """When a used-up budget refills, in epoch seconds. None if every budget has more than `reserve` left.

    Reads every "*-remaining" header, since Linear has one budget for requests and one for complexity.
    """
    resets = []
    for name, value in response.headers.items():
        if not (name.startswith("x-ratelimit-") and name.endswith("-remaining")):
            continue
        budget = name.removesuffix("remaining")
        try:
            limit = float(response.headers.get(budget + "limit", 0))
            reset = float(response.headers[budget + "reset"])
            used_up = float(value) <= limit * reserve
        except (KeyError, ValueError):
            continue
        if used_up:
            resets.append(reset / 1000 if reset > 1e11 else reset)      # Linear sends milliseconds
    return max(resets, default=None)


class Api:
    """One source's API. `auth` gives the headers of each request, so a short-lived token can be renewed.

    `reserve` is the share of each rate limit to leave unused. A connector gives its content requests one
    Api with a reserve, and its access checks another without, so that a long backfill cannot use up the
    requests needed to notice that somebody lost access. Each Api waits on its own, so one that sleeps does
    not hold up the other. An instance may be used from several threads.
    """

    def __init__(self, base_url: str, auth: Callable[[], Mapping[str, str]], *,
                 client: httpx.Client | None = None, now: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep, tries: int = 6, max_wait: float = 3700,
                 reserve: float = 0.0,
                 limited: Callable[[httpx.Response], bool] | None = None) -> None:
        self.base = httpx.URL(base_url.rstrip("/") + "/")
        self.auth = auth
        self.client = client or httpx.Client(timeout=30)
        self.now, self.sleep = now, sleep
        self.tries, self.max_wait, self.reserve = tries, max_wait, reserve
        self.limited = limited or default_limited
        self._not_before = 0.0

    def get(self, path: str, params: Mapping[str, Any] | None = None,
            headers: Mapping[str, str] | None = None) -> httpx.Response:
        return self._send("GET", path, params=params, headers=headers)

    def post(self, path: str, json: Any = None, data: Mapping[str, Any] | None = None) -> httpx.Response:
        """For GraphQL and for APIs that read with POST."""
        return self._send("POST", path, json=json, data=data)

    def pages(self, path: str, params: Mapping[str, Any] | None = None) -> Iterator[httpx.Response]:
        """Every page of a list that names the next one in its Link header."""
        response = self.get(path, params)
        yield response
        while next_url := response.links.get("next", {}).get("url"):
            response = self.get(next_url)
            yield response

    def _url(self, path: str) -> httpx.URL:
        url = httpx.URL(path) if "://" in path else self.base.join(path.lstrip("/"))
        if (url.scheme, url.host, url.port) != (self.base.scheme, self.base.host, self.base.port):
            raise HttpError(f"refused to send credentials to {url.host}")
        return url

    def _send(self, method: str, path: str, *, params: Mapping[str, Any] | None = None,
              headers: Mapping[str, str] | None = None, **content: Any) -> httpx.Response:
        url = self._url(path)
        if params:
            url = url.copy_merge_params({k: v for k, v in params.items() if v is not None})
        what = f"{method} {url.path}"
        for attempt in range(self.tries):
            self._wait_until(self._not_before, what)
            try:
                response = self.client.request(method, url, headers={**self.auth(), **(headers or {})},
                                               follow_redirects=False, **content)
            except httpx.TransportError as e:
                if attempt + 1 == self.tries:
                    raise HttpError(f"{what}: {type(e).__name__}") from e
                self.sleep(2.0 ** attempt)
                continue
            if response.is_redirect:
                url = self._url(str(response.next_request.url))
                continue
            limited = self.limited(response)
            self._note_budget(response, limited, attempt)
            if limited:
                continue
            if response.status_code >= 500 and attempt + 1 < self.tries:
                self.sleep(2.0 ** attempt)
                continue
            if response.is_success:
                return response
            raise HttpError(f"{what}: HTTP {response.status_code}", response.status_code, response.text)
        raise HttpError(f"{what}: gave up after {self.tries} tries")

    def _note_budget(self, response: httpx.Response, limited: bool, attempt: int) -> None:
        reset = _reset_time(response, self.reserve)
        if limited and (after := response.headers.get("retry-after", "")).replace(".", "", 1).isdigit():
            self._not_before = self.now() + float(after)
        elif reset is not None:
            # One second more, because the reset time is rounded and the clocks differ.
            self._not_before = min(reset + 1, self.now() + 2 * 3600)
        elif limited:
            self._not_before = self.now() + MINUTE * 2 ** attempt

    def _wait_until(self, when: float, what: str) -> None:
        wait = when - self.now()
        if wait <= 0:
            return
        if wait > self.max_wait:
            raise RateLimited(f"{what}: rate limited for {wait:.0f} seconds", when)
        self.sleep(wait)
