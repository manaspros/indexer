"""HTTP for connectors: retries, rate limits and paging. For reads only, since it repeats requests."""
from __future__ import annotations

import threading
import time
import zlib
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import Any

import httpx

from ..ports import Unfinished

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


class Outlasted(RateLimited):
    """The limit outlasted the tries. Unlike a long wait it fails this request only: the next may pass, so a
    caller that keeps readers current goes on with the other lists."""


def ends_the_read(error: HttpError) -> bool:
    """Whether asking for less cannot help: the token is refused, or the wait is too long for this caller. A
    limit that only outlasted the tries lets a smaller request through often enough."""
    return error.status == 401 or isinstance(error, RateLimited) and not isinstance(error, Outlasted)


def code(error: HttpError) -> str:
    """What may be shown of an error: its status. Its message can hold the names of private things."""
    if isinstance(error, RateLimited):
        return " (rate limited)"
    return f" ({error.status})" if error.status and error.status != 200 else ""


def unfinished(failed: Sequence[tuple[str, HttpError]]) -> Unfinished:
    """The error for the end of a run that read everything but these."""
    parts = list(dict.fromkeys(what + code(e) for what, e in failed))
    more = f" and {len(parts) - 10} more" if len(parts) > 10 else ""
    return Unfinished(f"could not read {', '.join(parts[:10])}{more}")


class Etags:
    """Answers kept in memory, compressed, so that a source can say "not modified" instead of repeating them.

    GitHub does not count such a reply against the hourly limit. The oldest answers go first when it is full.
    """

    def __init__(self, limit: int = 64_000_000) -> None:
        self._limit, self._size = limit, 0
        self._kept: OrderedDict[str, tuple[str, str, bytes]] = OrderedDict()
        self._lock = threading.Lock()       # the jobs of one source share it

    def tag(self, url: str) -> str | None:
        with self._lock:
            kept = self._kept.get(url)
            return kept[0] if kept else None

    def keep(self, url: str, response: httpx.Response) -> None:
        if tag := response.headers.get("etag"):
            body = zlib.compress(response.content)
            with self._lock:
                self._drop(url)
                self._kept[url] = tag, response.headers.get("link", ""), body
                self._size += len(body)
                while self._size > self._limit:
                    self._drop(next(iter(self._kept)))

    def answer(self, url: str, tag: str, request: httpx.Request) -> httpx.Response | None:
        """The kept answer with this tag, if it was not dropped or replaced meanwhile."""
        with self._lock:
            kept = self._kept.get(url)
            if not kept or kept[0] != tag:
                return None
            self._kept.move_to_end(url)
        headers = {"link": kept[1]} if kept[1] else {}
        return httpx.Response(200, headers=headers, content=zlib.decompress(kept[2]), request=request)

    def _drop(self, url: str) -> None:
        if kept := self._kept.pop(url, None):
            self._size -= len(kept[2])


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
                 limited: Callable[[httpx.Response], bool] | None = None,
                 etags: Etags | None = None) -> None:
        self.base = httpx.URL(base_url.rstrip("/") + "/")
        self.auth = auth
        self.client = client or httpx.Client(timeout=30)
        self.now, self.sleep = now, sleep
        self.tries, self.max_wait, self.reserve = tries, max_wait, reserve
        self.limited = limited or default_limited
        self.etags = etags
        self._not_before = 0.0

    def get(self, path: str, params: Mapping[str, Any] | None = None,
            headers: Mapping[str, str] | None = None, *, cached: bool = False) -> httpx.Response:
        """cached: ask only whether the answer changed, if we have it. The source confirms it either way, so
        the answer is as fresh as any other."""
        return self._send("GET", path, params=params, headers=headers, cached=cached)

    def post(self, path: str, json: Any = None, data: Mapping[str, Any] | None = None) -> httpx.Response:
        """For GraphQL and for APIs that read with POST."""
        return self._send("POST", path, json=json, data=data)

    def pages(self, path: str, params: Mapping[str, Any] | None = None, *,
              cached: bool = False) -> Iterator[httpx.Response]:
        """Every page of a list that names the next one in its Link header."""
        response = self.get(path, params, cached=cached)
        yield response
        while next_url := response.links.get("next", {}).get("url"):
            response = self.get(next_url, cached=cached)
            yield response

    def split(self, records: list, read: Callable[[list], dict],
              alive: Callable[[HttpError], None]) -> tuple[dict, list]:
        """read(records), or as much of it as can be had, and the records whose failure spoils the rest.

        alive(error) must raise if the whole source is down. The same error is raised if no record of ten or
        more can be read: then the fault is in the question, not in one of them.
        """
        try:
            return read(records), []
        except HttpError as e:
            if ends_the_read(e):
                raise
            alive(e)
            error = e
        found, bad = {}, []

        def halves(part: list) -> None:
            for half in part[:len(part) // 2], part[len(part) // 2:]:
                try:
                    found.update(read(half))
                except HttpError as e:
                    if ends_the_read(e):
                        raise
                    if len(half) == 1:
                        bad.extend(half)
                    else:
                        halves(half)

        if len(records) == 1:
            return found, list(records)
        tries, self.tries = self.tries, 2       # do not wait half a minute for each part
        try:
            halves(records)
        finally:
            self.tries = tries
        if len(bad) == len(records) >= 10:
            raise error
        return found, bad

    def _url(self, path: str) -> httpx.URL:
        url = httpx.URL(path) if "://" in path else self.base.join(path.lstrip("/"))
        if (url.scheme, url.host, url.port) != (self.base.scheme, self.base.host, self.base.port):
            raise HttpError(f"refused to send credentials to {url.host}")
        return url

    def _send(self, method: str, path: str, *, params: Mapping[str, Any] | None = None,
              headers: Mapping[str, str] | None = None, cached: bool = False,
              **content: Any) -> httpx.Response:
        etags = self.etags if cached else None
        url = self._url(path)
        if params:
            url = url.copy_merge_params({k: v for k, v in params.items() if v is not None})
        what = f"{method} {url.path}"
        refused: int | None = None      # the status, if the last answer was a rate limit
        for attempt in range(self.tries):
            self._wait_until(self._not_before, what)
            refused = None
            tag = etags.tag(str(url)) if etags else None
            ask = {"If-None-Match": tag} if tag else {}
            try:
                response = self.client.request(method, url, headers={**self.auth(), **ask, **(headers or {})},
                                               follow_redirects=False, **content)
            except httpx.TransportError as e:
                if attempt + 1 == self.tries:
                    raise HttpError(f"{what}: {type(e).__name__}") from e
                self.sleep(2.0 ** attempt)
                continue
            if response.has_redirect_location:
                url = self._url(str(response.next_request.url))
                continue
            limited = self.limited(response)
            self._note_budget(response, limited, attempt)
            if limited:
                refused = response.status_code
                continue
            if response.status_code >= 500 and attempt + 1 < self.tries:
                self.sleep(2.0 ** attempt)
                continue
            if response.status_code == 304 and etags and tag:
                if kept := etags.answer(str(url), tag, response.request):
                    return kept
                continue        # dropped meanwhile, so the next try asks for all of it
            if response.is_success:
                if etags:
                    etags.keep(str(url), response)
                return response
            raise HttpError(f"{what}: HTTP {response.status_code}", response.status_code, response.text)
        if refused is not None:
            raise Outlasted(f"{what}: rate limited, gave up after {self.tries} tries",
                              max(self._not_before, self.now()), refused)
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
