from __future__ import annotations

import json

import pytest
import responses
from helpers import make_config

from emu_scim_ad_sync.scim_client import ScimClient, ScimError, SlidingWindowLimiter

BASE = "https://api.github.com/scim/v2/enterprises/acme"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("GITHUB_SCIM_TOKEN", "test-token")
    cfg = make_config()
    cfg.github.page_size = 2
    sleeps = []
    c = ScimClient(cfg.github, sleep=sleeps.append)
    c.sleeps = sleeps
    return c


def user_res(i, **kw):
    res = {
        "id": f"id{i}",
        "userName": f"u{i}",
        "externalId": f"ext{i}",
        "active": True,
        "name": {"givenName": "G", "familyName": "F"},
        "displayName": "G F",
        "emails": [{"value": f"u{i}@x.com", "primary": True, "type": "work"}],
        "roles": [{"value": "Enterprise Owner"}],
    }
    res.update(kw)
    return res


@responses.activate
def test_headers_and_pagination(client):
    responses.add(
        responses.GET,
        f"{BASE}/Users",
        json={"totalResults": 3, "Resources": [user_res(1), user_res(2)]},
        match=[responses.matchers.query_param_matcher({"startIndex": "1", "count": "2"})],
    )
    responses.add(
        responses.GET,
        f"{BASE}/Users",
        json={"totalResults": 3, "Resources": [user_res(3)]},
        match=[responses.matchers.query_param_matcher({"startIndex": "3", "count": "2"})],
    )
    users = client.list_users()
    assert [u.id for u in users] == ["id1", "id2", "id3"]
    assert users[0].roles == ["enterprise_owner"]
    req = responses.calls[0].request
    assert req.headers["Authorization"] == "Bearer test-token"
    assert req.headers["User-Agent"].startswith("emu-scim-ad-sync/")
    assert req.headers["Accept"] == "application/scim+json"


@responses.activate
def test_retries_429_with_retry_after_then_succeeds(client):
    responses.add(responses.POST, f"{BASE}/Users", status=429, headers={"Retry-After": "7"})
    responses.add(responses.POST, f"{BASE}/Users", status=502)
    responses.add(responses.POST, f"{BASE}/Users", status=201, json=user_res(9))
    user = client.create_user({"userName": "u9"})
    assert user.id == "id9"
    assert client.sleeps[0] == 7.0
    assert len(client.sleeps) == 2
    assert json.loads(responses.calls[0].request.body) == {"userName": "u9"}


@responses.activate
def test_secondary_rate_limit_403_is_retried(client):
    responses.add(
        responses.GET,
        f"{BASE}/Groups",
        status=403,
        json={"message": "You have exceeded a secondary rate limit"},
    )
    responses.add(responses.GET, f"{BASE}/Groups", json={"totalResults": 0, "Resources": []})
    assert client.list_groups() == []
    assert client.sleeps == [60.0]


@responses.activate
def test_client_error_raises_without_retry(client):
    responses.add(responses.PATCH, f"{BASE}/Users/abc", status=400, json={"detail": "bad"})
    with pytest.raises(ScimError) as err:
        client.set_user_active("abc", False)
    assert err.value.status == 400
    assert len(responses.calls) == 1
    body = json.loads(responses.calls[0].request.body)
    assert body["Operations"] == [{"op": "replace", "value": {"active": False}}]


@responses.activate
def test_gives_up_after_max_retries(client):
    client.cfg.max_retries = 2
    responses.add(responses.DELETE, f"{BASE}/Users/abc", status=503)
    with pytest.raises(ScimError, match="after 2 retries"):
        client.delete_user("abc")
    assert len(responses.calls) == 3


@responses.activate
def test_delete_204_returns_none_and_ghe_base_url(monkeypatch):
    monkeypatch.setenv("GITHUB_SCIM_TOKEN", "t")
    cfg = make_config()
    cfg.github.base_url = "https://api.octo.ghe.com/"
    responses.add(
        responses.DELETE, "https://api.octo.ghe.com/scim/v2/enterprises/acme/Groups/g1", status=204
    )
    ScimClient(cfg.github, sleep=lambda s: None).delete_group("g1")


def test_sliding_window_limiter_blocks_when_full():
    now = [0.0]
    slept = []

    def sleep(s):
        slept.append(s)
        now[0] += s

    lim = SlidingWindowLimiter(2, window=100, clock=lambda: now[0], sleep=sleep)
    lim.acquire()
    now[0] = 10
    lim.acquire()
    lim.acquire()
    assert slept == [90.0]
    assert now[0] == 100
