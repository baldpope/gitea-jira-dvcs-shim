"""Tests with Gitea and Jira mocked via httpx.MockTransport (no real servers). Run: pytest -q"""

import hashlib
import hmac
import json
import os
from urllib.parse import parse_qs, urlparse

os.environ.update(
    GITEA_URL="https://gitea.test",
    GITEA_TOKEN="gitea-pat-SECRET",
    SHIM_PUBLIC_URL="https://shim.test",
    JIRA_URL="https://jira.test",
    OAUTH_CLIENT_ID="cid",
    OAUTH_CLIENT_SECRET="csecret",
    WEBHOOK_SECRET="whsecret",
)

import httpx  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from gitea_jira_dvcs import app as main  # noqa: E402

calls = []  # requests the mocked upstreams received
routes = {}  # (method, path) -> callable(request) -> httpx.Response


def upstream(request: httpx.Request) -> httpx.Response:
    calls.append(request)
    handler = routes.get((request.method, request.url.path))
    if handler is None:
        return httpx.Response(404, json={"message": "no mock"})
    return handler(request)


@pytest.fixture()
def tc():
    calls.clear()
    routes.clear()
    main._account_types.clear()
    main.app.state.client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
    return TestClient(main.app)


@pytest.fixture()
def auth():
    return {"Authorization": f"Bearer {main.access_token()}"}


# --- OAuth -----------------------------------------------------------------
def test_oauth_flow_never_leaks_gitea_pat(tc):
    r = tc.get(
        "/login/oauth/authorize",
        params={"client_id": "cid", "redirect_uri": "https://jira.test/cb", "state": "s1"},
        follow_redirects=False,
    )
    assert r.status_code in (302, 307)
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["state"] == ["s1"]
    tok = tc.post(
        "/login/oauth/access_token",
        data={"client_id": "cid", "client_secret": "csecret", "code": q["code"][0]},
        headers={"Accept": "application/json"},
    ).json()
    assert tok["access_token"].startswith("shim_")
    assert "gitea-pat-SECRET" not in json.dumps(tok)


def test_authorize_rejects_bad_client_and_foreign_redirect(tc):
    ok = {"client_id": "cid", "redirect_uri": "https://jira.test/cb"}
    assert tc.get("/login/oauth/authorize", params={**ok, "client_id": "x"}).status_code == 401
    bad = {**ok, "redirect_uri": "https://evil.test/cb"}
    assert tc.get("/login/oauth/authorize", params=bad, follow_redirects=False).status_code == 400
    # look-alike host must not pass a prefix check
    bad = {**ok, "redirect_uri": "https://jira.test.evil.test/cb"}
    assert tc.get("/login/oauth/authorize", params=bad, follow_redirects=False).status_code == 400


def test_access_token_requires_secret_and_code(tc):
    code = main.issue_code()
    for data in (
        {"client_id": "cid", "client_secret": "wrong", "code": code},
        {"client_id": "cid", "client_secret": "csecret", "code": "garbage"},
        {"client_id": "cid", "client_secret": "csecret"},
        {},
    ):
        assert "error" in tc.post("/login/oauth/access_token", data=data).text
    r = tc.post("/login/oauth/access_token", data={"client_id": "cid", "client_secret": "csecret", "code": code})
    assert "access_token=shim_" in r.text  # form-encoded when JSON isn't requested


def test_expired_code_rejected(monkeypatch):
    code = main.issue_code()
    monkeypatch.setattr(main.time, "time", lambda: 10**10)
    assert not main.code_is_valid(code)


# --- API auth --------------------------------------------------------------
def test_api_requires_shim_token(tc):
    assert tc.get("/api/v3/user").status_code == 401
    assert tc.get("/api/v3/user", headers={"Authorization": "Bearer gitea-pat-SECRET"}).status_code == 401
    assert calls == []  # never reached Gitea


def test_path_traversal_is_blocked(tc, auth):
    assert tc.get("/api/v3/repos/../branches", headers=auth).status_code == 404
    assert tc.get("/api/v3/repos/%2e%2e/x/branches", headers=auth).status_code == 404
    assert all("/admin" not in str(c.url) for c in calls)


# --- Pagination ------------------------------------------------------------
def test_link_header_rewritten_with_per_page(tc, auth):
    def h(req):
        assert req.url.params["limit"] == "50"  # clamped to Gitea's max
        link = (
            '<https://other-root.test/gitea/api/v1/orgs/acme/repos?limit=50&page=2>; rel="next", '
            '<https://other-root.test/gitea/api/v1/orgs/acme/repos?limit=50&page=9>; rel="last"'
        )
        return httpx.Response(200, json=[], headers={"Link": link})

    routes[("GET", "/api/v1/orgs/acme/repos")] = h
    r = tc.get("/api/v3/orgs/acme/repos?per_page=100", headers=auth)
    assert r.headers["link"] == (
        '<https://shim.test/api/v3/orgs/acme/repos?per_page=50&page=2>; rel="next", '
        '<https://shim.test/api/v3/orgs/acme/repos?per_page=50&page=9>; rel="last"'
    )


def test_internal_params_stripped_and_has_more_fallback(tc, auth):
    routes[("GET", "/api/v1/repos/o/r/commits")] = lambda req: httpx.Response(
        200, json=[], headers={"X-HasMore": "true"}
    )
    r = tc.get("/api/v3/repos/o/r/commits?per_page=10&sha=main", headers=auth)
    assert 'rel="next"' in r.headers["link"] and "page=2" in r.headers["link"]
    assert "stat" not in r.headers["link"]
    q = calls[-1].url.params
    assert q["stat"] == "false" and q["files"] == "false" and q["sha"] == "main"


# --- Commits / PRs -----------------------------------------------------------
GITEA_COMMIT = {
    "sha": "abc",
    "html_url": "https://gitea.test/o/r/commit/abc",
    "commit": {
        "message": "PROJ-1 fix",
        "author": {"name": "A", "email": "a@x", "date": "2026-01-01T00:00:00Z"},
        "committer": {"name": "A", "email": "a@x", "date": "2026-01-01T00:00:00Z"},
    },
    "author": None,
    "parents": [{"sha": "p1"}],
}


def test_commit_detail_and_null_author(tc, auth):
    routes[("GET", "/api/v1/repos/o/r/git/commits/abc")] = lambda req: httpx.Response(
        200,
        json={**GITEA_COMMIT, "files": [{"filename": "a.py", "status": "added"}],
              "stats": {"total": 3, "additions": 3, "deletions": 0}},
    )
    c = tc.get("/api/v3/repos/o/r/commits/abc", headers=auth).json()
    assert c["author"] is None
    assert c["files"][0]["filename"] == "a.py" and c["stats"]["total"] == 3


def test_pulls_sort_mapping_and_fields(tc, auth):
    pr = {
        "id": 1, "number": 7, "state": "closed", "title": "PROJ-1", "html_url": "u",
        "created_at": "t", "updated_at": "t", "closed_at": "t", "merged_at": "t", "merged": True,
        "user": {"login": "a", "id": 2},
        "head": {"ref": "f", "sha": "1", "repo": None},
        "base": {"ref": "main", "sha": "2", "repo": {"id": 5, "name": "r", "full_name": "o/r", "html_url": "h"}},
    }
    routes[("GET", "/api/v1/repos/o/r/pulls")] = lambda req: httpx.Response(200, json=[pr])
    out = tc.get("/api/v3/repos/o/r/pulls?sort=updated&direction=desc&state=all", headers=auth).json()
    assert calls[-1].url.params["sort"] == "recentupdate"
    assert out[0]["merged"] is True and out[0]["head"]["repo"] is None
    assert out[0]["base"]["repo"]["full_name"] == "o/r"
    # Gitea's own sort values (echoed in Link URLs) pass through
    tc.get("/api/v3/repos/o/r/pulls?sort=leastupdate", headers=auth)
    assert calls[-1].url.params["sort"] == "leastupdate"


def test_upstream_errors_do_not_leak(tc, auth):
    routes[("GET", "/api/v1/user")] = lambda req: httpx.Response(401, text="token gitea-pat-SECRET bad")
    r = tc.get("/api/v3/user", headers=auth)
    assert r.status_code == 502 and "SECRET" not in r.text


def test_owner_type_detection(tc, auth):
    routes[("GET", "/api/v1/orgs/acme")] = lambda req: httpx.Response(200, json={"username": "acme", "id": 1})
    routes[("GET", "/api/v1/orgs/bob")] = lambda req: httpx.Response(404, json={})
    routes[("GET", "/api/v1/users/bob")] = lambda req: httpx.Response(200, json={"login": "bob", "id": 2})
    assert tc.get("/api/v3/users/acme", headers=auth).json()["type"] == "Organization"
    assert tc.get("/api/v3/users/bob", headers=auth).json()["type"] == "User"


# --- Hooks -----------------------------------------------------------------
JIRA_HOOK = "https://jira.test/rest/bitbucket/1.0/repository/3/sync?a=1&b=2"


def test_hook_create_list_roundtrip(tc, auth):
    stored = []

    def create(req):
        body = json.loads(req.content)
        # Gitea must sign with *Jira's* secret so Jira can verify the relayed delivery
        assert body["config"]["secret"] == "jira-hook-secret"
        assert "whsecret" not in req.content.decode()
        stored.append({"id": 11, "active": True, "events": body["events"], "config": body["config"]})
        return httpx.Response(201, json=stored[0])

    routes[("POST", "/api/v1/repos/o/r/hooks")] = create
    routes[("GET", "/api/v1/repos/o/r/hooks")] = lambda req: httpx.Response(
        200, json=stored + [{"id": 99, "active": True, "config": {"url": "https://unrelated.test/h"}}]
    )
    r = tc.post(
        "/api/v3/repos/o/r/hooks",
        json={"config": {"url": JIRA_HOOK, "secret": "jira-hook-secret"}},
        headers=auth,
    )
    assert r.status_code == 201 and r.json()["config"]["url"] == JIRA_HOOK
    # relay URL carries the target (with its '&') and an auth token
    relay_url = stored[0]["config"]["url"]
    q = parse_qs(urlparse(relay_url).query)
    assert q["target"] == [JIRA_HOOK] and q["token"] == [main.relay_token(JIRA_HOOK)]
    # list shows Jira's URL (so Jira recognises its hook) and hides unrelated hooks
    listed = tc.get("/api/v3/repos/o/r/hooks", headers=auth).json()
    assert [h["id"] for h in listed] == [11]
    assert listed[0]["config"]["url"] == JIRA_HOOK


def test_hook_create_without_jira_secret_warns(tc, auth, caplog):
    routes[("POST", "/api/v1/repos/o/r/hooks")] = lambda req: httpx.Response(
        201, json={"id": 1, "config": json.loads(req.content)["config"]}
    )
    with caplog.at_level("WARNING", logger="dvcs-shim"):
        r = tc.post("/api/v3/repos/o/r/hooks", json={"config": {"url": JIRA_HOOK}}, headers=auth)
    assert r.status_code == 201 and "sent no hook secret" in caplog.text


def test_hook_create_rejects_foreign_target(tc, auth):
    r = tc.post("/api/v3/repos/o/r/hooks", json={"config": {"url": "http://169.254.169.254/"}}, headers=auth)
    assert r.status_code == 422 and calls == []


def test_hook_delete_propagates_errors(tc, auth):
    routes[("DELETE", "/api/v1/repos/o/r/hooks/5")] = lambda req: httpx.Response(204)
    assert tc.delete("/api/v3/repos/o/r/hooks/5", headers=auth).status_code == 204
    assert tc.delete("/api/v3/repos/o/r/hooks/6", headers=auth).status_code == 404


# --- Relay -------------------------------------------------------------------
JIRA_SECRET = b"jira-hook-secret"


def gitea_sig(body: bytes) -> str:
    # what Gitea sends in X-Gitea-Signature: hex HMAC-SHA256 with the hook's secret (= Jira's)
    return hmac.new(JIRA_SECRET, body, hashlib.sha256).hexdigest()


def relay(tc, payload, *, event="pull_request", target="https://jira.test/hook", token=True, signature=True):
    body = json.dumps(payload).encode()
    headers = {"X-Gitea-Event": event, "X-Gitea-Delivery": "d-1", "Content-Type": "application/json"}
    if signature:
        headers["X-Gitea-Signature"] = gitea_sig(body)
    params = {"target": target}
    if token:
        params["token"] = token if isinstance(token, str) else main.relay_token(target)
    return tc.post("/webhook/relay", params=params, content=body, headers=headers), body


def test_relay_passes_body_through_with_hub_signature(tc):
    seen = {}

    def jira(req):
        seen["headers"], seen["body"] = req.headers, req.content
        return httpx.Response(202, text="ok")

    routes[("POST", "/hook")] = jira
    r, body = relay(tc, {"action": "synchronized", "number": 1})
    assert r.status_code == 202
    assert seen["body"] == body  # byte-for-byte: Jira verifies a signature over it
    expected = "sha256=" + hmac.new(JIRA_SECRET, seen["body"], hashlib.sha256).hexdigest()
    assert seen["headers"]["x-hub-signature-256"] == expected  # what Jira recomputes
    assert seen["headers"]["x-github-event"] == "pull_request"
    assert seen["headers"]["x-github-delivery"] == "d-1"


def test_relay_rejects_bad_token_and_foreign_target(tc):
    assert relay(tc, {}, token=False)[0].status_code == 401
    assert relay(tc, {}, token="deadbeef")[0].status_code == 401
    # a valid token for one target is useless for another
    other = main.relay_token("https://jira.test/other")
    assert relay(tc, {}, token=other)[0].status_code == 401
    # even with a correct token, targets outside Jira are refused
    evil = "http://10.0.0.5/admin"
    assert relay(tc, {}, target=evil, token=main.relay_token(evil))[0].status_code == 400
    assert calls == []


def test_relay_ignores_unsubscribed_events_and_reports_jira_down(tc):
    assert relay(tc, {}, event="issues")[0].status_code == 204 and calls == []

    def boom(req):
        raise httpx.ConnectError("down")

    routes[("POST", "/hook")] = boom
    assert relay(tc, {})[0].status_code == 502


def test_relay_logs_when_jira_rejects(tc, caplog):
    routes[("POST", "/hook")] = lambda req: httpx.Response(401, text="no sig")
    with caplog.at_level("WARNING", logger="dvcs-shim"):
        r, _ = relay(tc, {})
    assert r.status_code == 401 and "Jira answered 401" in caplog.text


def test_relay_bad_token_logs_without_secrets(tc, caplog):
    with caplog.at_level("WARNING", logger="dvcs-shim"):
        relay(tc, {}, token="deadbeef")
    assert "bad or missing relay token" in caplog.text
    assert "deadbeef" not in caplog.text and "whsecret" not in caplog.text


# --- Catch-all ---------------------------------------------------------------
def test_unimplemented_route_is_logged_as_404(tc, auth, caplog):
    with caplog.at_level("WARNING", logger="dvcs-shim"):
        r = tc.get("/api/v3/repos/o/r/stargazers", headers=auth)
    assert r.status_code == 404 and r.json() == {"message": "Not Found"}
    assert "UNIMPLEMENTED" in caplog.text


def test_gitea_path_guard():
    from fastapi import HTTPException

    assert main.gitea_path("repos", "o", "r.git-x_1") == "/api/v1/repos/o/r.git-x_1"
    for bad in ("..", ".", "", "a/b", "a?b", "a#b", "a b"):
        with pytest.raises(HTTPException):
            main.gitea_path("repos", bad)


def test_config_toml_with_env_override(tmp_path, monkeypatch):
    from gitea_jira_dvcs import config

    cfg = tmp_path / "c.toml"
    cfg.write_text('gitea_url = "https://from-toml"\njira_url = "https://j"\nhttp_timeout = 3.5\n')
    monkeypatch.setitem(config.Settings.model_config, "toml_file", str(cfg))
    monkeypatch.delenv("GITEA_URL")  # the module-level test env would otherwise win
    monkeypatch.setenv("JIRA_URL", "https://from-env")
    s = config.Settings()
    assert s.gitea_url == "https://from-toml"  # file supplies non-secrets
    assert s.jira_url == "https://from-env"  # env wins over file
    assert s.http_timeout == 3.5


def test_healthz_is_open_and_not_logged_as_unimplemented(tc, caplog):
    with caplog.at_level("WARNING", logger="dvcs-shim"):
        r = tc.get("/healthz")
    assert r.status_code == 200 and r.json() == {"status": "ok"}
    assert "UNIMPLEMENTED" not in caplog.text and calls == []


def test_rejected_token_request_logs_reason_not_values(tc, caplog):
    with caplog.at_level("WARNING", logger="dvcs-shim"):
        tc.post("/login/oauth/access_token", data={"client_id": "cid", "client_secret": "WRONGSECRET", "code": main.issue_code()})
    assert "client_id_ok=True client_secret_ok=False code_ok=True" in caplog.text
    assert "WRONGSECRET" not in caplog.text and "csecret" not in caplog.text


@pytest.mark.parametrize(
    "gitea_path_, shim_path",
    [
        ("/api/v1/repos/o/r/branches", "/api/v3/repos/o/r/branches"),
        ("/api/v1/repos/o/r/commits", "/api/v3/repos/o/r/commits"),
        ("/api/v1/repos/o/r/pulls", "/api/v3/repos/o/r/pulls"),
        ("/api/v1/repos/o/r/pulls/1/commits", "/api/v3/repos/o/r/pulls/1/commits"),
        ("/api/v1/orgs/acme/repos", "/api/v3/orgs/acme/repos"),
        ("/api/v1/repos/o/r/hooks", "/api/v3/repos/o/r/hooks"),
    ],
)
def test_gitea_null_body_means_empty_list(tc, auth, gitea_path_, shim_path):
    # Gitea answers 200 + `null` for empty collections such as the branches of an empty repo.
    routes[("GET", gitea_path_)] = lambda req: httpx.Response(200, content=b"null", headers={"content-type": "application/json"})
    r = tc.get(shim_path, headers=auth)
    assert r.status_code == 200 and r.json() == []


@pytest.mark.parametrize(
    "path, expected",
    [
        ("/DevOps/terraform/compare", "https://gitea.test/DevOps/terraform/compare"),
        ("/DevOps/terraform", "https://gitea.test/DevOps/terraform"),
        ("/DevOps/terraform/commit/abc123", "https://gitea.test/DevOps/terraform/commit/abc123"),
        ("/DevOps/terraform/pull/7", "https://gitea.test/DevOps/terraform/pulls/7"),
        ("/DevOps/terraform/tree/feature/x", "https://gitea.test/DevOps/terraform/src/branch/feature/x"),
        ("/DevOps/terraform/compare/main...f?expand=1", "https://gitea.test/DevOps/terraform/compare/main...f?expand=1"),
    ],
)
def test_browser_links_redirect_to_gitea(tc, path, expected):
    r = tc.get(path, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == expected


def test_redirect_does_not_swallow_api_or_junk(tc, caplog):
    for p in ("/api/v3/nope", "/login/x/y", "/webhook/x", "/onlyone"):
        assert tc.get(p, follow_redirects=False).status_code == 404, p
    assert tc.post("/DevOps/terraform/compare", follow_redirects=False).status_code == 404  # GET only
    assert main.gitea_web_location("../x/y", "") is None and main.gitea_web_location("x/../y", "") is None
    # whatever the path looks like, a redirect can only ever point at the Gitea host
    r = tc.get("//evil.test/x/y", follow_redirects=False)
    assert r.headers["location"].startswith("https://gitea.test/")


# --- Events feed (Jira's soft sync aborts if /events 404s) -------------------------
def _pr(id_, number, updated, created="2026-12-01T10:00:00Z", state="open", merged=False):
    return {
        "id": id_, "number": number, "state": state, "title": f"DEVOPS-{number} t", "html_url": f"https://g/pr/{number}",
        "created_at": created, "updated_at": updated, "merged": merged, "merged_at": updated if merged else None,
        "user": {"login": "a", "id": 1},
        "head": {"ref": "f", "sha": "1", "repo": None},
        "base": {"ref": "main", "sha": "2", "repo": {"id": 5, "name": "r", "full_name": "o/r", "html_url": "h"}},
    }


def test_events_feed_shape_for_jira(tc, auth):
    prs = [_pr(11, 3, "2026-12-16T02:10:00+02:00"), _pr(10, 2, "2026-12-15T09:00:00Z", merged=True, state="closed"),
           _pr(9, 1, "2026-12-01T10:00:00Z")]
    routes[("GET", "/api/v1/repos/o/r/pulls")] = lambda req: httpx.Response(200, json=prs)
    ev = tc.get("/api/v3/repos/o/r/events?per_page=100&page=1", headers=auth).json()
    p = calls[-1].url.params
    assert p["state"] == "all" and p["sort"] == "recentupdate" and p["limit"] == "50"  # clamped
    assert [e["type"] for e in ev] == ["PullRequestEvent"] * 3
    # created_at in the only format Jira parses: UTC, 'Z', no offset or fraction
    assert [e["created_at"] for e in ev] == ["2026-12-16T00:10:00Z", "2026-12-15T09:00:00Z", "2026-12-01T10:00:00Z"]
    assert len({e["id"] for e in ev}) == 3 and all(isinstance(e["id"], str) for e in ev)
    assert [e["payload"]["action"] for e in ev] == ["synchronize", "closed", "opened"]
    pl = ev[0]["payload"]
    assert pl["number"] == 3 and pl["pull_request"]["id"] == 11 and pl["pull_request"]["number"] == 3


def test_event_id_changes_when_pr_is_updated(tc, auth):
    state = {"upd": "2026-12-16T00:00:00Z"}
    routes[("GET", "/api/v1/repos/o/r/pulls")] = lambda req: httpx.Response(200, json=[_pr(1, 1, state["upd"])])
    first = tc.get("/api/v3/repos/o/r/events", headers=auth).json()[0]["id"]
    assert tc.get("/api/v3/repos/o/r/events", headers=auth).json()[0]["id"] == first  # stable
    state["upd"] = "2026-12-16T00:05:00Z"
    assert tc.get("/api/v3/repos/o/r/events", headers=auth).json()[0]["id"] != first  # new activity => new event


def test_events_pagination_and_empty(tc, auth):
    routes[("GET", "/api/v1/repos/o/r/pulls")] = lambda req: httpx.Response(
        200, json=[_pr(1, 1, "2026-12-16T00:00:00Z")], headers={"Link": '<https://gitea.test/api/v1/repos/o/r/pulls?page=2&limit=30>; rel="next"'}
    )
    r = tc.get("/api/v3/repos/o/r/events?per_page=30&page=1", headers=auth)
    assert r.headers["link"].startswith("<https://shim.test/api/v3/repos/o/r/events?") and 'page=2' in r.headers["link"] and 'rel="next"' in r.headers["link"]
    assert "link" not in tc.get("/api/v3/repos/o/r/events?page=10", headers=auth).headers  # capped at MAX_EVENT_PAGES
    assert tc.get("/api/v3/repos/o/r/events?page=11", headers=auth).json() == []
    routes[("GET", "/api/v1/repos/o/r/pulls")] = lambda req: httpx.Response(200, content=b"null")
    r = tc.get("/api/v3/repos/o/r/events?per_page=1", headers=auth)
    assert r.status_code == 200 and r.json() == []


def test_pr_timestamps_normalised_and_comments(tc, auth):
    routes[("GET", "/api/v1/repos/o/r/pulls/3")] = lambda req: httpx.Response(200, json=_pr(11, 3, "2026-12-16T02:10:00.123+02:00"))
    pr = tc.get("/api/v3/repos/o/r/pulls/3", headers=auth).json()
    assert pr["updated_at"] == "2026-12-16T00:10:00Z"
    routes[("GET", "/api/v1/repos/o/r/issues/3/comments")] = lambda req: httpx.Response(
        200, json=[{"id": 4, "body": "hi", "html_url": "u", "created_at": "2026-12-16T00:00:00Z", "updated_at": "2026-12-16T00:00:00Z", "user": {"login": "a", "id": 1}}]
    )
    c = tc.get("/api/v3/repos/o/r/issues/3/comments", headers=auth).json()
    assert c[0]["body"] == "hi" and c[0]["user"]["login"] == "a"
    assert tc.get("/api/v3/repos/o/r/pulls/3/comments", headers=auth).json() == []


def test_repo_objects_carry_pushed_at_for_jiras_scheduled_sync(tc, auth):
    repo = {"id": 1, "name": "r", "private": False, "html_url": "h", "default_branch": "main",
            "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-12-16T02:00:00+02:00",
            "owner": {"login": "acme", "id": 9}}
    routes[("GET", "/api/v1/orgs/acme/repos")] = lambda req: httpx.Response(200, json=[repo])
    routes[("GET", "/api/v1/orgs/acme")] = lambda req: httpx.Response(200, json={"username": "acme", "id": 9})
    r = tc.get("/api/v3/orgs/acme/repos", headers=auth).json()[0]
    assert r["pushed_at"] == "2026-12-16T00:00:00Z" and r["updated_at"] == r["pushed_at"]
    assert r["created_at"] == "2026-01-01T00:00:00Z"
    # an untouched repo still gets a pushed_at (never null)
    repo2 = {**repo, "updated_at": None}
    routes[("GET", "/api/v1/orgs/acme/repos")] = lambda req: httpx.Response(200, json=[repo2])
    assert tc.get("/api/v3/orgs/acme/repos", headers=auth).json()[0]["pushed_at"] == "2026-01-01T00:00:00Z"


def test_hook_patch_pushes_jiras_secret_and_ignores_foreign_hooks(tc, auth):
    mine = {"id": 11, "active": True, "events": ["push"], "config": {"url": main.relay_url_for(JIRA_HOOK), "content_type": "json"}}
    foreign = {"id": 99, "active": True, "events": ["push"], "config": {"url": "https://unrelated.test/h"}}
    sent = {}

    def patch(req):
        sent.update(json.loads(req.content))
        return httpx.Response(200, json={**mine, "config": sent["config"]})

    routes[("GET", "/api/v1/repos/o/r/hooks/11")] = lambda req: httpx.Response(200, json=mine)
    routes[("GET", "/api/v1/repos/o/r/hooks/99")] = lambda req: httpx.Response(200, json=foreign)
    routes[("PATCH", "/api/v1/repos/o/r/hooks/11")] = patch
    r = tc.patch("/api/v3/repos/o/r/hooks/11", json={"config": {"secret": "new-jira-token"}}, headers=auth)
    assert r.status_code == 200 and r.json()["config"]["url"] == JIRA_HOOK
    assert sent["config"]["secret"] == "new-jira-token"
    assert parse_qs(urlparse(sent["config"]["url"]).query)["target"] == [JIRA_HOOK]  # kept without Jira resending it
    assert sent["events"] == ["push", "pull_request"]
    # unrelated hooks are off limits, and targets outside Jira are refused
    assert tc.patch("/api/v3/repos/o/r/hooks/99", json={"config": {"secret": "x"}}, headers=auth).status_code == 404
    bad = tc.patch("/api/v3/repos/o/r/hooks/11", json={"config": {"url": "http://evil.test/"}}, headers=auth)
    assert bad.status_code == 422


def test_hooks_are_always_json_even_if_jira_asks_for_form(tc, auth):
    seen = {}

    def create(req):
        seen.update(json.loads(req.content))
        return httpx.Response(201, json={"id": 1, "config": seen["config"]})

    routes[("POST", "/api/v1/repos/o/r/hooks")] = create
    tc.post("/api/v3/repos/o/r/hooks", json={"config": {"url": JIRA_HOOK, "secret": "s", "content_type": "form"}}, headers=auth)
    assert seen["config"]["content_type"] == "json"  # Jira's endpoint returns 415 for form bodies


def test_relay_forwards_form_body_and_content_type_unchanged(tc):
    seen = {}

    def jira(req):
        seen["ct"], seen["body"], seen["sig"] = req.headers["content-type"], req.content, req.headers["x-hub-signature-256"]
        return httpx.Response(204)

    routes[("POST", "/hook")] = jira
    body = b"payload=%7B%22a%22%3A1%7D"
    sig = hmac.new(JIRA_SECRET, body, hashlib.sha256).hexdigest()
    r = tc.post("/webhook/relay", params={"target": "https://jira.test/hook", "token": main.relay_token("https://jira.test/hook")},
                content=body, headers={"X-Gitea-Event": "push", "X-Gitea-Signature": sig, "Content-Type": "application/x-www-form-urlencoded"})
    assert r.status_code == 204
    assert seen["ct"] == "application/x-www-form-urlencoded" and seen["body"] == body and seen["sig"] == "sha256=" + sig


def test_user_lookup_by_email(tc, auth):
    main._email_cache.clear()
    user = {"login": "alice", "id": 2, "avatar_url": "a", "full_name": "Alice Example", "email": "alice@example.com"}
    routes[("GET", "/api/v1/orgs/alice")] = lambda req: httpx.Response(404, json={})
    routes[("GET", "/api/v1/users/alice")] = lambda req: httpx.Response(200, json=user)
    searches = []

    def search(req):
        searches.append(req.url.params["q"])
        return httpx.Response(200, json={"ok": True, "data": [
            {"login": "other", "email": "other@example.com"}, user]})

    routes[("GET", "/api/v1/users/search")] = search
    # noreply addresses map straight to the login, with no search
    r = tc.get("/api/v3/users/2%2Balice%40noreply.example.com", headers=auth)
    assert r.status_code == 200 and r.json()["login"] == "alice" and searches == []
    # real address: exact email match from Gitea's search, cached afterwards
    r = tc.get("/api/v3/users/alice%40example.com", headers=auth).json()
    assert r["login"] == "alice" and r["name"] == "Alice Example" and r["type"] == "User"
    tc.get("/api/v3/users/Alice%40example.com", headers=auth)
    assert searches == ["alice@example.com"]
    # unknown address: 404 (what a GitHub server answers), and also cached
    assert tc.get("/api/v3/users/nobody%40x.test", headers=auth).status_code == 404
    assert tc.get("/api/v3/users/nobody%40x.test", headers=auth).status_code == 404
    assert searches == ["alice@example.com", "nobody@x.test"]
