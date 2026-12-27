from __future__ import annotations

import httpx
import pytest

from indexer.connectors.http import Api, Etags, HttpError, Outlasted, RateLimited, unfinished
from indexer.ports import Unfinished


class Clock:
    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def api(replies, clock=None, **options):
    """An Api whose server gives these replies in order. An exception in the list is raised."""
    clock = clock or Clock()
    seen: list[httpx.Request] = []
    queue = list(replies)

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        reply = queue.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    client = httpx.Client(transport=httpx.MockTransport(handle))
    return Api("https://api.test", lambda: {"Authorization": "Bearer t"}, client=client,
               now=clock.time, sleep=clock.sleep, **options), seen, clock


def test_returns_json_with_auth_and_parameters():
    a, seen, _ = api([httpx.Response(200, json={"ok": 1})])
    assert a.get("/things", {"page": 2, "skip": None}).json() == {"ok": 1}
    assert str(seen[0].url) == "https://api.test/things?page=2"
    assert seen[0].headers["authorization"] == "Bearer t"


def test_auth_is_asked_for_on_every_request_so_tokens_can_be_renewed():
    tokens = iter(["one", "two"])
    seen = []
    client = httpx.Client(transport=httpx.MockTransport(
        lambda r: (seen.append(r.headers["authorization"]), httpx.Response(200, json={}))[1]))
    a = Api("https://api.test", lambda: {"Authorization": next(tokens)}, client=client)
    a.get("/a")
    a.get("/b")
    assert seen == ["one", "two"]


def test_retry_after_is_obeyed():
    a, seen, clock = api([httpx.Response(429, headers={"Retry-After": "7"}), httpx.Response(200, json=[])])
    a.get("/x")
    assert len(seen) == 2 and clock.sleeps == [7]


@pytest.mark.parametrize("reset", ["1060", "1060000"])
def test_waits_until_the_reset_time_in_seconds_or_milliseconds(reset):
    clock = Clock(1_000_000_000.0)
    reset = str(1_000_000_060 * (1 if reset == "1060" else 1000))
    limited = httpx.Response(403, headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": reset})
    a, _, _ = api([limited, httpx.Response(200, json=[])], clock)
    a.get("/x")
    assert sum(clock.sleeps) == pytest.approx(60, abs=2)


def test_linear_names_its_limit_headers_differently():
    clock = Clock(1_000_000_000.0)
    limited = httpx.Response(429, headers={"X-RateLimit-Complexity-Remaining": "0",
                                           "X-RateLimit-Complexity-Reset": str(1_000_000_030_000)})
    a, _, _ = api([limited, httpx.Response(200, json=[])], clock)
    a.get("/x")
    assert sum(clock.sleeps) == pytest.approx(30, abs=2)


def test_an_exhausted_budget_delays_the_next_request_instead_of_provoking_a_refusal():
    clock = Clock(1_000_000_000.0)
    last = httpx.Response(200, json=1, headers={"X-RateLimit-Remaining": "0",
                                               "X-RateLimit-Reset": "1000000020"})
    a, _, _ = api([last, httpx.Response(200, json=2)], clock)
    assert a.get("/x").json() == 1 and clock.sleeps == []
    assert a.get("/y").json() == 2
    assert sum(clock.sleeps) == pytest.approx(20, abs=2)


def test_a_secondary_limit_without_headers_waits_a_minute_or_more_and_backs_off():
    slow = [httpx.Response(403, json={"message": "You have exceeded a secondary rate limit."}) for _ in "ab"]
    a, _, clock = api([*slow, httpx.Response(200, json=[])])
    a.get("/x")
    assert clock.sleeps[0] >= 60 and clock.sleeps[1] > clock.sleeps[0]


def test_an_ordinary_403_is_a_refusal_and_is_not_retried():
    a, seen, clock = api([httpx.Response(403, json={"message": "Resource not accessible"},
                                         headers={"X-RateLimit-Remaining": "4999"})])
    with pytest.raises(HttpError) as e:
        a.get("/x")
    assert e.value.status == 403 and len(seen) == 1 and clock.sleeps == []


def test_a_wait_longer_than_allowed_is_reported_not_slept():
    a, _, clock = api([httpx.Response(429, headers={"Retry-After": "9000"})], max_wait=3700)
    with pytest.raises(RateLimited) as e:
        a.get("/x")
    assert e.value.retry_at == 10_000 and clock.sleeps == []


@pytest.mark.parametrize("refusal", [
    httpx.Response(429, headers={"Retry-After": "30"}),
    httpx.Response(403, json={"message": "You have exceeded a secondary rate limit."})])
def test_a_limit_that_outlasts_the_tries_is_reported_as_a_rate_limit(refusal):
    a, seen, clock = api([refusal] * 3, tries=3)
    with pytest.raises(RateLimited) as e:
        a.get("/x")
    assert len(seen) == 3 and e.value.status == refusal.status_code
    assert e.value.retry_at > clock.now


def test_server_and_network_errors_are_retried_then_reported():
    a, seen, _ = api([httpx.Response(502), httpx.ConnectError("down"), httpx.Response(200, json=[])])
    a.get("/x")
    assert len(seen) == 3
    a, seen, _ = api([httpx.Response(500)] * 3, tries=3)
    with pytest.raises(HttpError):
        a.get("/x")
    assert len(seen) == 3
    a, _, _ = api([httpx.ConnectError("down")] * 2, tries=2)
    with pytest.raises(HttpError) as e:
        a.get("/x")
    assert e.value.status is None


def test_a_source_can_say_what_counts_as_a_rate_limit():
    def limited(r: httpx.Response) -> bool:
        return r.status_code == 400 and "RATELIMITED" in r.text

    a, seen, _ = api([httpx.Response(400, text="RATELIMITED"), httpx.Response(200, json=[])], limited=limited)
    a.post("/graphql", {"query": "{ me }"})
    assert len(seen) == 2


def test_link_header_pages_are_followed_to_the_end():
    a, seen, _ = api([
        httpx.Response(200, json=[1], headers={"Link": '<https://api.test/x?page=2>; rel="next"'}),
        httpx.Response(200, json=[2], headers={"Link": '<https://api.test/x?page=1>; rel="prev"'})])
    assert [r.json() for r in a.pages("/x", {"per_page": 1})] == [[1], [2]]
    assert str(seen[1].url) == "https://api.test/x?page=2"


def test_the_token_is_never_sent_to_another_host():
    a, seen, _ = api([httpx.Response(200, json=[], headers={"Link": '<https://evil.test/x>; rel="next"'})])
    with pytest.raises(HttpError):
        list(a.pages("/x"))
    assert len(seen) == 1
    with pytest.raises(HttpError):
        a.get("https://evil.test/x")
    a, seen, _ = api([httpx.Response(301, headers={"Location": "https://evil.test/x"}),
                      httpx.Response(200, json=[])])
    with pytest.raises(HttpError):
        a.get("/x")
    assert len(seen) == 1


def test_a_redirect_on_the_same_host_is_followed():
    a, seen, _ = api([httpx.Response(301, headers={"Location": "https://api.test/new"}),
                      httpx.Response(200, json="moved")])
    assert a.get("/old").json() == "moved"
    assert seen[1].headers["authorization"] == "Bearer t"


def test_errors_do_not_contain_the_token_or_the_response_body():
    a, _, _ = api([httpx.Response(404, json={"message": "secret text"})])
    with pytest.raises(HttpError) as e:
        a.get("/x")
    assert "secret text" not in str(e.value) and "Bearer" not in str(e.value)


def test_a_reserve_leaves_requests_for_access_checks():
    clock = Clock(1_000_000_000.0)
    headers = {"X-RateLimit-Limit": "5000", "X-RateLimit-Remaining": "400", "X-RateLimit-Reset": "1000000020"}

    def replies():
        return [httpx.Response(200, json=1, headers=headers), httpx.Response(200, json=2)]

    content, _, _ = api(replies(), clock, reserve=0.1)
    access, _, _ = api(replies(), clock)
    for a in (access, access, content):
        a.get("/x")
    assert clock.sleeps == []
    content.get("/x")
    assert sum(clock.sleeps) == pytest.approx(20, abs=2)


def test_a_reserve_does_not_turn_a_refusal_into_a_rate_limit():
    a, seen, _ = api([httpx.Response(403, json={}, headers={
        "X-RateLimit-Limit": "5000", "X-RateLimit-Remaining": "10", "X-RateLimit-Reset": "1000000020"})],
        reserve=0.1)
    with pytest.raises(HttpError):
        a.get("/x")
    assert len(seen) == 1


def test_an_unchanged_answer_is_asked_for_by_its_tag_and_reused_with_its_next_page():
    link = "<https://api.test/x?page=2>; rel=\"next\""
    first = httpx.Response(200, json=[1], headers={"ETag": "\"a\"", "Link": link})
    replies = [first, httpx.Response(200, json=[2]), httpx.Response(304), httpx.Response(200, json=[3])]
    a, seen, _ = api(replies, etags=Etags())
    assert [p.json() for p in a.pages("/x", cached=True)] == [[1], [2]]
    assert [p.json() for p in a.pages("/x", cached=True)] == [[1], [3]]
    assert [r.headers.get("if-none-match") for r in seen] == [None, None, '"a"', None]


def test_answers_are_kept_only_when_asked_and_only_as_many_as_fit():
    def tagged(n):
        return httpx.Response(200, json=n, headers={"ETag": f'"{n}"'})

    a, seen, _ = api([tagged(n) for n in range(5)], etags=Etags(limit=20))
    a.get("/a")
    a.get("/a", cached=True)
    a.get("/b", cached=True)
    a.get("/c", cached=True)
    a.get("/a", cached=True)        # the oldest had to go
    assert not any("if-none-match" in r.headers for r in seen)


def test_the_error_at_the_end_names_what_failed_once_and_never_repeats_a_message():
    bad = HttpError("GET /repos/acme/secret: HTTP 502", 502)
    e = unfinished([("a", bad), ("b", HttpError("secret", 200)), ("a", bad)])
    assert isinstance(e, Unfinished) and str(e) == "could not read a (502), b"
    assert str(unfinished([(str(n), HttpError("x")) for n in range(12)])).endswith("9 and 2 more")


def test_a_list_whose_limit_outlasted_the_tries_is_read_in_parts():
    a, _, _ = api([])

    def read(part):
        if len(part) > 2:
            raise Outlasted("too much at once", 0.0, 429)
        return dict.fromkeys(part, 1)

    assert a.split([1, 2, 3, 4], read, lambda error: None) == (dict.fromkeys([1, 2, 3, 4], 1), [])

    def waiting(part):
        raise RateLimited("wait", 0.0)

    with pytest.raises(RateLimited):
        a.split([1, 2, 3, 4], waiting, lambda error: None)
