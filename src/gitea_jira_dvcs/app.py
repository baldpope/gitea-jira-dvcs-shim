"""Gitea -> Jira DVCS shim.

Emulates the subset of the GitHub Enterprise v3 REST API and OAuth endpoints
that Jira's DVCS connector uses, backed by the Gitea v1 API. See README.md.
"""

import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, parse_qs, quote, urlencode, urlparse

import httpx
from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse

from .config import Settings

log = logging.getLogger("dvcs-shim")


settings = Settings()

GITEA_API = "/api/v1"
SHIM_API = "/api/v3"


# ---------------------------------------------------------------------------
# App, shared HTTP client, error format
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.client = httpx.AsyncClient(
        timeout=settings.http_timeout,
        verify=settings.ca_bundle or True,
        follow_redirects=False,
    )
    try:
        yield
    finally:
        await app.state.client.aclose()


app = FastAPI(title="Gitea-to-Jira DVCS Shim", lifespan=lifespan)


class _QuietHealthz(logging.Filter):
    """Keep the load balancer's health probes out of uvicorn's access log."""

    def filter(self, record: logging.LogRecord) -> bool:
        return "/healthz" not in record.getMessage()


logging.getLogger("uvicorn.access").addFilter(_QuietHealthz())


@app.get("/healthz", include_in_schema=False)
async def healthz():
    """Liveness only (no upstream calls, no auth). Used by HAProxy."""
    return {"status": "ok"}


def client() -> httpx.AsyncClient:
    return app.state.client


@app.exception_handler(HTTPException)
async def github_style_errors(request: Request, exc: HTTPException):
    # GitHub clients expect {"message": ...} rather than FastAPI's {"detail": ...}.
    return JSONResponse(
        status_code=exc.status_code,
        content={"message": exc.detail},
        headers=getattr(exc, "headers", None),
    )


# ---------------------------------------------------------------------------
# Gitea client helpers
# ---------------------------------------------------------------------------
_SEGMENT = re.compile(r"^[A-Za-z0-9_.\-]+$")


def gitea_path(*parts: Any) -> str:
    """Build a Gitea API path, rejecting segments that could escape it (.., /, ...)."""
    segs = []
    for p in parts:
        s = str(p)
        if s in (".", "..") or not _SEGMENT.match(s):
            raise HTTPException(status_code=404, detail="Not Found")
        segs.append(quote(s, safe=""))
    return GITEA_API + "/" + "/".join(segs)


async def gitea_request(
    method: str,
    path: str,
    *,
    params: Optional[Dict[str, Any]] = None,
    json_body: Optional[Any] = None,
    ok: Tuple[int, ...] = (200,),
    passthrough: Tuple[int, ...] = (404, 409),
) -> httpx.Response:
    """Call Gitea. Upstream errors are logged, not echoed to the caller.

    404/409 pass through (Jira handles them the way it does for GitHub: missing
    repo, empty repo). Everything else becomes 502 so that a bad service-account
    token is not mistaken for the caller's own auth failure.
    """
    url = settings.gitea_url.rstrip("/") + path
    headers = {
        "Authorization": f"token {settings.gitea_token}",
        "Accept": "application/json",
    }
    try:
        resp = await client().request(
            method, url, headers=headers, params=params, json=json_body
        )
    except httpx.HTTPError as exc:
        log.error("Gitea request failed: %s %s: %r", method, path, exc)
        raise HTTPException(status_code=502, detail="Gitea unreachable")
    if resp.status_code in ok:
        return resp
    log.warning("Gitea %s %s -> %s %s", method, path, resp.status_code, resp.text[:300])
    if resp.status_code in passthrough:
        raise HTTPException(status_code=resp.status_code, detail="Gitea: " + str(resp.status_code))
    raise HTTPException(status_code=502, detail=f"Gitea returned {resp.status_code}")


def as_list(resp: httpx.Response) -> List[Any]:
    """Gitea returns a JSON `null` instead of `[]` for some empty collections (e.g. an empty repo)."""
    return resp.json() or []


def page_params(page: int, per_page: int, **extra: Any) -> Dict[str, Any]:
    params: Dict[str, Any] = {
        "page": page,
        "limit": min(per_page, settings.gitea_max_page_size),
    }
    params.update({k: v for k, v in extra.items() if v is not None})
    return params


# Query params the shim adds for Gitea that must not leak into rewritten Link URLs.
_INTERNAL_PARAMS = {"stat", "files", "verification"}


def rewrite_url(url: str) -> str:
    """Map a Gitea API URL to the equivalent shim URL.

    Works from the URL's path rather than a string prefix, so it still works if
    Gitea's ROOT_URL differs from GITEA_URL. Gitea's `limit` becomes `per_page`.
    """
    parsed = urlparse(url)
    idx = parsed.path.find(GITEA_API)
    if idx < 0:
        return url
    rest = parsed.path[idx + len(GITEA_API):]
    query = [
        ("per_page" if k == "limit" else k, v)
        for k, v in parse_qsl(parsed.query)
        if k not in _INTERNAL_PARAMS
    ]
    out = settings.shim_public_url.rstrip("/") + SHIM_API + rest
    return out + ("?" + urlencode(query) if query else "")


_LINK_RE = re.compile(r'<([^>]*)>\s*;\s*rel="([^"]*)"')


def rewrite_link_header(link_header: Optional[str]) -> Optional[str]:
    if not link_header:
        return None
    parts = [f'<{rewrite_url(u)}>; rel="{rel}"' for u, rel in _LINK_RE.findall(link_header)]
    return ", ".join(parts) or None


def apply_pagination(
    request: Request, response: Response, upstream: httpx.Response, page: int, per_page: int
) -> None:
    """Copy pagination to the response as a GitHub-style Link header."""
    link = rewrite_link_header(upstream.headers.get("Link"))
    if not link and upstream.headers.get("X-HasMore", "").lower() == "true":
        # Some Gitea versions signal more pages only via X-HasMore.
        query = dict(request.query_params)
        query.update(page=page + 1, per_page=per_page)
        nxt = settings.shim_public_url.rstrip("/") + request.url.path + "?" + urlencode(query)
        link = f'<{nxt}>; rel="next"'
    if link:
        response.headers["Link"] = link


# ---------------------------------------------------------------------------
# 1. OAuth 2.0 handshake (satisfies the "GitHub Enterprise" DVCS account setup)
#
# Stateless: the authorization code is an HMAC-signed expiry + nonce, and the
# access token is an HMAC derived from the client secret. The Gitea PAT is never
# exposed. Rotating OAUTH_CLIENT_SECRET invalidates all issued tokens.
# ---------------------------------------------------------------------------
CODE_TTL_SECONDS = 300


def _eq(a: str, b: str) -> bool:
    """Constant-time string compare that tolerates non-ASCII input."""
    return hmac.compare_digest(a.encode(), b.encode())


def _sign(msg: str) -> str:
    return hmac.new(settings.oauth_client_secret.encode(), msg.encode(), hashlib.sha256).hexdigest()


def issue_code() -> str:
    body = f"{int(time.time()) + CODE_TTL_SECONDS}.{secrets.token_hex(8)}"
    return f"{body}.{_sign('code:' + body)}"


def code_is_valid(code: str) -> bool:
    try:
        exp, nonce, sig = code.split(".")
        return int(exp) >= time.time() and _eq(sig, _sign(f"code:{exp}.{nonce}"))
    except ValueError:
        return False


def access_token() -> str:
    return "shim_" + _sign("access-token")


def _same_origin_prefix(url: str, base: str) -> bool:
    """True if `url` is `base` itself or lives underneath it (same scheme+host+port)."""
    u, b = urlparse(url), urlparse(base)
    if (u.scheme, u.netloc.lower()) != (b.scheme, b.netloc.lower()):
        return False
    bp = b.path.rstrip("/")
    return u.path == bp or u.path.startswith(bp + "/") or bp == ""


@app.get("/login/oauth/authorize")
async def oauth_authorize(client_id: str, redirect_uri: str, state: Optional[str] = None):
    if not _eq(client_id, settings.oauth_client_id):
        raise HTTPException(status_code=401, detail="Unknown client_id")
    if not _same_origin_prefix(redirect_uri, settings.jira_url):
        raise HTTPException(status_code=400, detail="redirect_uri must be on JIRA_URL")
    params = {"code": issue_code()}
    if state:
        params["state"] = state
    sep = "&" if "?" in redirect_uri else "?"
    return RedirectResponse(url=f"{redirect_uri}{sep}{urlencode(params)}")


async def _read_params(request: Request) -> Dict[str, str]:
    raw = await request.body()
    if "json" in request.headers.get("content-type", ""):
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            return {}
        return {k: str(v) for k, v in data.items()} if isinstance(data, dict) else {}
    return {k: v[0] for k, v in parse_qs(raw.decode("utf-8", "replace")).items()}


@app.post("/login/oauth/access_token")
async def oauth_access_token(request: Request):
    p = await _read_params(request)
    # Query-string params are accepted too (some clients send them that way).
    for k, v in request.query_params.items():
        p.setdefault(k, v)
    id_ok = _eq(p.get("client_id", ""), settings.oauth_client_id)
    secret_ok = _eq(p.get("client_secret", ""), settings.oauth_client_secret)
    code_ok = code_is_valid(p.get("code", ""))
    if not (id_ok and secret_ok and code_ok):
        # Never log the values themselves, only which check failed.
        log.warning(
            "OAuth token request rejected: client_id_ok=%s client_secret_ok=%s code_ok=%s "
            "params_received=%s content_type=%r",
            id_ok, secret_ok, code_ok, sorted(p), request.headers.get("content-type"),
        )
        return JSONResponse(
            status_code=200,  # GitHub reports OAuth errors with 200 + error body
            content={"error": "bad_verification_code", "error_description": "invalid client or code"},
        )
    result = {"access_token": access_token(), "token_type": "bearer", "scope": "repo,admin:repo_hook,read:org"}
    # GitHub answers form-encoded unless the client asks for JSON.
    if "application/json" in request.headers.get("accept", ""):
        return JSONResponse(content=result)
    return Response(content=urlencode(result), media_type="application/x-www-form-urlencoded")


async def require_auth(authorization: Optional[str] = Header(default=None)) -> None:
    scheme, _, cred = (authorization or "").partition(" ")
    if scheme.lower() not in ("bearer", "token") or not _eq(cred.strip(), access_token()):
        raise HTTPException(
            status_code=401, detail="Bad credentials", headers={"WWW-Authenticate": "Bearer"}
        )


api = APIRouter(prefix=SHIM_API, dependencies=[Depends(require_auth)])


# ---------------------------------------------------------------------------
# 2. User, organization & repository discovery
# ---------------------------------------------------------------------------
_account_types: Dict[str, str] = {}


async def account_type(login: str) -> str:
    """'Organization' or 'User' (Gitea's repo `owner` object does not say)."""
    if login not in _account_types:
        resp = await gitea_request("GET", gitea_path("orgs", login), ok=(200, 404), passthrough=())
        _account_types[login] = "Organization" if resp.status_code == 200 else "User"
    return _account_types[login]


async def map_repo(r: Dict[str, Any], owner_type: Optional[str] = None) -> Dict[str, Any]:
    owner = r["owner"]["login"]
    name = r["name"]
    base = settings.shim_public_url.rstrip("/") + SHIM_API
    return {
        "id": r["id"],
        "name": name,
        "full_name": f"{owner}/{name}",
        "private": r.get("private", False),
        "fork": r.get("fork", False),
        "owner": {
            "login": owner,
            "id": r["owner"]["id"],
            "avatar_url": r["owner"].get("avatar_url"),
            "type": owner_type or await account_type(owner),
        },
        "html_url": r.get("html_url"),
        "url": f"{base}/repos/{owner}/{name}",
        "default_branch": r.get("default_branch", "main"),
        # Jira's scheduled "repositories with updates" job dereferences pushed_at (NPE if
        # absent). Gitea has no pushed_at; its repo updated_at advances on every push.
        "created_at": iso_z(r.get("created_at")),
        "updated_at": iso_z(r.get("updated_at")),
        "pushed_at": iso_z(r.get("updated_at") or r.get("created_at")),
    }


@api.get("/user")
async def get_user():
    data = (await gitea_request("GET", GITEA_API + "/user")).json()
    login = data.get("login")
    return {
        "login": login,
        "id": data.get("id"),
        "avatar_url": data.get("avatar_url"),
        "url": f"{settings.shim_public_url.rstrip('/')}{SHIM_API}/users/{login}",
        "html_url": f"{settings.gitea_url.rstrip('/')}/{login}",
        "type": "User",
    }


@api.get("/rate_limit")
async def rate_limit():
    window = {"limit": 5000, "remaining": 5000, "reset": int(time.time()) + 3600}
    return {"resources": {"core": window}, "rate": window}


@api.get("/orgs/{org}")
async def get_org(org: str):
    data = (await gitea_request("GET", gitea_path("orgs", org))).json()
    return {
        "login": data.get("username") or data.get("name") or org,
        "id": data.get("id"),
        "url": f"{settings.shim_public_url.rstrip('/')}{SHIM_API}/orgs/{org}",
        "avatar_url": data.get("avatar_url"),
        "type": "Organization",
    }


# Jira resolves commit authors by calling GET /users/<email>. Gitea has no such lookup,
# so map the two forms that occur: Gitea's own noreply addresses ("<id>+<login>@noreply.<host>")
# and real addresses (exact-match search; Gitea only reveals emails it is allowed to show).
_NOREPLY = re.compile(r"^\d+\+([A-Za-z0-9_.\-]+)@noreply\.", re.IGNORECASE)
_EMAIL_TTL = 600.0
_email_cache: Dict[str, Tuple[float, Optional[str]]] = {}


async def resolve_login(identifier: str) -> str:
    """A login, or an email address translated to a Gitea login (404 if unknown)."""
    if "@" not in identifier:
        return identifier
    m = _NOREPLY.match(identifier)
    if m:
        return m.group(1)
    key = identifier.lower()
    hit = _email_cache.get(key)
    if hit and time.time() - hit[0] < _EMAIL_TTL:
        login = hit[1]
    else:
        resp = await gitea_request("GET", GITEA_API + "/users/search", params={"q": identifier, "limit": 10})
        found = (resp.json() or {}).get("data") or []
        login = next((u.get("login") for u in found if (u.get("email") or "").lower() == key), None)
        _email_cache[key] = (time.time(), login)  # negative results are cached too
    if not login:
        raise HTTPException(status_code=404, detail="Not Found")
    return login


@api.get("/users/{login}")
async def get_account(login: str):
    """GitHub's /users/{x} also answers for organizations (type tells which), and Jira passes emails."""
    login = await resolve_login(login)
    typ = await account_type(login)
    if typ == "Organization":
        return await get_org(login)
    data = (await gitea_request("GET", gitea_path("users", login))).json()
    out = {
        "login": data.get("login"),
        "id": data.get("id"),
        "avatar_url": data.get("avatar_url"),
        "url": f"{settings.shim_public_url.rstrip('/')}{SHIM_API}/users/{login}",
        "html_url": f"{settings.gitea_url.rstrip('/')}/{login}",
        "type": "User",
    }
    if data.get("full_name"):
        out["name"] = data["full_name"]
    if data.get("email"):
        out["email"] = data["email"]
    return out


async def _repo_list(request, response, path, page, per_page, owner_type=None):
    resp = await gitea_request("GET", path, params=page_params(page, per_page))
    apply_pagination(request, response, resp, page, per_page)
    return [await map_repo(r, owner_type) for r in as_list(resp)]


@api.get("/orgs/{org}/repos")
async def get_org_repos(
    org: str, request: Request, response: Response,
    page: int = Query(1, ge=1), per_page: int = Query(30, ge=1, le=100),
):
    return await _repo_list(request, response, gitea_path("orgs", org, "repos"), page, per_page, "Organization")


@api.get("/users/{login}/repos")
async def get_account_repos(
    login: str, request: Request, response: Response,
    page: int = Query(1, ge=1), per_page: int = Query(30, ge=1, le=100),
):
    typ = await account_type(login)
    path = gitea_path("orgs", login, "repos") if typ == "Organization" else gitea_path("users", login, "repos")
    return await _repo_list(request, response, path, page, per_page, typ)


@api.get("/user/repos")
async def get_user_repos(
    request: Request, response: Response,
    page: int = Query(1, ge=1), per_page: int = Query(30, ge=1, le=100),
):
    return await _repo_list(request, response, GITEA_API + "/user/repos", page, per_page)


@api.get("/repos/{owner}/{repo}")
async def get_repo(owner: str, repo: str):
    return await map_repo((await gitea_request("GET", gitea_path("repos", owner, repo))).json())


# ---------------------------------------------------------------------------
# 3. Branches, commits & pull requests
# ---------------------------------------------------------------------------
def commit_url(owner: str, repo: str, sha: str) -> str:
    return f"{settings.shim_public_url.rstrip('/')}{SHIM_API}/repos/{owner}/{repo}/commits/{sha}"


@api.get("/repos/{owner}/{repo}/branches")
async def get_branches(
    owner: str, repo: str, request: Request, response: Response,
    page: int = Query(1, ge=1), per_page: int = Query(30, ge=1, le=100),
):
    resp = await gitea_request(
        "GET", gitea_path("repos", owner, repo, "branches"), params=page_params(page, per_page)
    )
    apply_pagination(request, response, resp, page, per_page)
    return [
        {
            "name": b["name"],
            "protected": b.get("protected", False),
            "commit": {"sha": b["commit"]["id"], "url": commit_url(owner, repo, b["commit"]["id"])},
        }
        for b in as_list(resp)
    ]


def map_commit(c: Dict[str, Any], owner: str, repo: str) -> Dict[str, Any]:
    info = c.get("commit") or {}
    out: Dict[str, Any] = {
        "sha": c["sha"],
        "url": commit_url(owner, repo, c["sha"]),
        "html_url": c.get("html_url"),
        "commit": {
            "message": info.get("message", ""),
            "author": info.get("author") or {},
            "committer": info.get("committer") or {},
        },
        # GitHub returns null when the commit email maps to no account.
        "author": c.get("author") or None,
        "committer": c.get("committer") or None,
        "parents": [{"sha": p["sha"]} for p in c.get("parents") or []],
    }
    if c.get("files") is not None:
        out["files"] = [
            {
                "filename": f.get("filename"),
                "status": f.get("status", "modified"),
                "additions": f.get("additions", 0),
                "deletions": f.get("deletions", 0),
                "changes": f.get("additions", 0) + f.get("deletions", 0),
            }
            for f in c["files"]
        ]
    if c.get("stats"):
        s = c["stats"]
        out["stats"] = {
            "total": s.get("total", 0),
            "additions": s.get("additions", 0),
            "deletions": s.get("deletions", 0),
        }
    return out


@api.get("/repos/{owner}/{repo}/commits")
async def get_commits(
    owner: str, repo: str, request: Request, response: Response,
    sha: Optional[str] = None,
    page: int = Query(1, ge=1), per_page: int = Query(30, ge=1, le=100),
):
    # stat/files/verification make Gitea's list endpoint much slower; Jira asks
    # for per-commit detail via /commits/{sha} when it needs them.
    resp = await gitea_request(
        "GET",
        gitea_path("repos", owner, repo, "commits"),
        params=page_params(page, per_page, sha=sha, stat="false", files="false", verification="false"),
    )
    apply_pagination(request, response, resp, page, per_page)
    return [map_commit(c, owner, repo) for c in as_list(resp)]


@api.get("/repos/{owner}/{repo}/commits/{sha}")
async def get_commit(owner: str, repo: str, sha: str):
    resp = await gitea_request(
        "GET",
        gitea_path("repos", owner, repo, "git", "commits", sha),
        params={"stat": "true", "files": "true", "verification": "false"},
    )
    return map_commit(resp.json(), owner, repo)


# Gitea's PR list takes its own sort vocabulary; Link URLs echo it back to us,
# so those values are accepted as-is on subsequent pages.
_GITEA_PR_SORTS = {"oldest", "recentupdate", "leastupdate", "mostcomment", "leastcomment", "priority", "recentclose"}


def gitea_pr_sort(sort: Optional[str], direction: Optional[str]) -> Optional[str]:
    if sort in _GITEA_PR_SORTS:
        return sort
    asc = direction == "asc"
    if sort == "updated":
        return "leastupdate" if asc else "recentupdate"
    if sort == "created" and asc:
        return "oldest"
    return None  # Gitea default: newest first


def _parse_ts(value: Any) -> Optional[datetime]:
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def iso_z(value: Any) -> Any:
    """Normalise a timestamp to `YYYY-MM-DDTHH:MM:SSZ`, the only form (besides a naive one)
    that Jira's GitHub client parses: no offsets, no fractional seconds."""
    dt = _parse_ts(value)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if dt else value


def map_pr_repo(r: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not r:
        return None  # fork deleted
    return {
        "id": r.get("id"),
        "name": r.get("name"),
        "full_name": r.get("full_name"),
        "html_url": r.get("html_url"),
    }


def map_pr(pr: Dict[str, Any]) -> Dict[str, Any]:
    user = pr.get("user") or {}
    return {
        "id": pr["id"],
        "number": pr["number"],
        "state": pr["state"],
        "title": pr["title"],
        "body": pr.get("body") or "",
        "html_url": pr["html_url"],
        "created_at": iso_z(pr["created_at"]),
        "updated_at": iso_z(pr["updated_at"]),
        "closed_at": iso_z(pr.get("closed_at")),
        "merged_at": iso_z(pr.get("merged_at")),
        "merged": bool(pr.get("merged") or pr.get("merged_at")),
        "merge_commit_sha": pr.get("merge_commit_sha"),
        "comments": pr.get("comments", 0),
        "user": {"login": user.get("login"), "id": user.get("id"), "avatar_url": user.get("avatar_url")},
        "head": {
            "ref": pr["head"]["ref"],
            "sha": pr["head"]["sha"],
            "label": pr["head"].get("label"),
            "repo": map_pr_repo(pr["head"].get("repo")),
        },
        "base": {
            "ref": pr["base"]["ref"],
            "sha": pr["base"]["sha"],
            "label": pr["base"].get("label"),
            "repo": map_pr_repo(pr["base"].get("repo")),
        },
    }


@api.get("/repos/{owner}/{repo}/pulls")
async def get_pulls(
    owner: str, repo: str, request: Request, response: Response,
    state: str = "all", sort: Optional[str] = None, direction: Optional[str] = None,
    page: int = Query(1, ge=1), per_page: int = Query(30, ge=1, le=100),
):
    resp = await gitea_request(
        "GET",
        gitea_path("repos", owner, repo, "pulls"),
        params=page_params(
            page, per_page,
            state=state if state in ("open", "closed", "all") else "all",
            sort=gitea_pr_sort(sort, direction),
        ),
    )
    apply_pagination(request, response, resp, page, per_page)
    return [map_pr(pr) for pr in as_list(resp)]


@api.get("/repos/{owner}/{repo}/pulls/{number}")
async def get_pull(owner: str, repo: str, number: int):
    return map_pr((await gitea_request("GET", gitea_path("repos", owner, repo, "pulls", number))).json())


@api.get("/repos/{owner}/{repo}/pulls/{number}/commits")
async def get_pull_commits(
    owner: str, repo: str, number: int, request: Request, response: Response,
    page: int = Query(1, ge=1), per_page: int = Query(30, ge=1, le=100),
):
    resp = await gitea_request(
        "GET",
        gitea_path("repos", owner, repo, "pulls", number, "commits"),
        params=page_params(page, per_page, files="false", verification="false"),
    )
    apply_pagination(request, response, resp, page, per_page)
    return [map_commit(c, owner, repo) for c in as_list(resp)]


def _pr_comment(c: Dict[str, Any]) -> Dict[str, Any]:
    u = c.get("user") or {}
    return {
        "id": c["id"],
        "body": c.get("body") or "",
        "html_url": c.get("html_url"),
        "created_at": iso_z(c.get("created_at")),
        "updated_at": iso_z(c.get("updated_at")),
        "user": {"login": u.get("login"), "id": u.get("id"), "avatar_url": u.get("avatar_url")},
    }


@api.get("/repos/{owner}/{repo}/issues/{number}/comments")
async def get_issue_comments(
    owner: str, repo: str, number: int, request: Request, response: Response,
    page: int = Query(1, ge=1), per_page: int = Query(30, ge=1, le=100),
):
    # Gitea models PRs as issues, so PR conversation comments live here too.
    resp = await gitea_request(
        "GET", gitea_path("repos", owner, repo, "issues", number, "comments"),
        params=page_params(page, per_page),
    )
    apply_pagination(request, response, resp, page, per_page)
    return [_pr_comment(c) for c in as_list(resp)]


@api.get("/repos/{owner}/{repo}/pulls/{number}/comments")
async def get_pull_review_comments(owner: str, repo: str, number: int):
    # Inline review comments are not mapped (Gitea nests them under reviews); Jira only
    # counts them, so an empty list is accepted.
    return []


# Jira's soft sync reads GET /repos/{o}/{r}/events (GitHub's activity feed) to discover
# changed pull requests, and aborts the sync if it 404s. Gitea has no such feed, so one
# is synthesised from the PR list: one PullRequestEvent per PR, newest update first.
# Jira dedupes by id and stops at events older than its last save point, so the id
# changes whenever a PR is updated and created_at is the PR's updated_at.
MAX_EVENT_PAGES = 10


def pr_event(pr: Dict[str, Any]) -> Dict[str, Any]:
    updated = _parse_ts(pr.get("updated_at")) or _parse_ts(pr.get("created_at")) or datetime.fromtimestamp(0, timezone.utc)
    if pr.get("merged") or pr.get("merged_at") or pr.get("state") == "closed":
        action = "closed"
    elif iso_z(pr.get("created_at")) == iso_z(pr.get("updated_at")):
        action = "opened"
    else:
        action = "synchronize"
    user = pr.get("user") or {}
    repo = (pr.get("base") or {}).get("repo") or {}
    return {
        "id": f"pr-{pr['id']}-{int(updated.timestamp())}",
        "type": "PullRequestEvent",
        "public": True,
        "created_at": updated.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "actor": {"login": user.get("login"), "id": user.get("id"), "avatar_url": user.get("avatar_url")},
        "repo": {"id": repo.get("id"), "name": repo.get("full_name"), "url": repo.get("html_url")},
        "payload": {
            "action": action,
            "number": pr["number"],
            "pull_request": {
                "id": pr["id"],
                "number": pr["number"],
                "state": pr["state"],
                "title": pr["title"],
                "html_url": pr["html_url"],
                "updated_at": iso_z(pr.get("updated_at")),
            },
        },
    }


@api.get("/repos/{owner}/{repo}/events")
async def get_events(
    owner: str, repo: str, request: Request, response: Response,
    page: int = Query(1, ge=1), per_page: int = Query(30, ge=1, le=100),
):
    if page > MAX_EVENT_PAGES:
        return []
    size = min(per_page, settings.gitea_max_page_size)
    resp = await gitea_request(
        "GET", gitea_path("repos", owner, repo, "pulls"),
        params=page_params(page, size, state="all", sort="recentupdate"),
    )
    prs = as_list(resp)
    more = 'rel="next"' in resp.headers.get("Link", "") or resp.headers.get("X-HasMore", "").lower() == "true"
    if more and page < MAX_EVENT_PAGES:
        q = dict(request.query_params)
        q.update(page=page + 1, per_page=size)
        nxt = settings.shim_public_url.rstrip("/") + request.url.path + "?" + urlencode(q)
        response.headers["Link"] = f'<{nxt}>; rel="next"'
    return [pr_event(pr) for pr in prs]


# ---------------------------------------------------------------------------
# 4. Webhook registration & event relay (Gitea -> shim -> Jira)
# ---------------------------------------------------------------------------
RELAY_PATH = "/webhook/relay"
# Jira only acts on push and pull_request deliveries (it rejects other types with a 422).
GITEA_HOOK_EVENTS = ["push", "pull_request"]


def relay_base() -> str:
    return settings.shim_public_url.rstrip("/") + RELAY_PATH


def relay_token(target: str) -> str:
    """Authenticates a relay URL without server-side state: only someone holding
    WEBHOOK_SECRET can mint a token for a given target."""
    return hmac.new(settings.webhook_secret.encode(), b"relay:" + target.encode(), hashlib.sha256).hexdigest()


def relay_url_for(target: str) -> str:
    return relay_base() + "?" + urlencode({"target": target, "token": relay_token(target)})


def target_from_relay_url(url: str) -> Optional[str]:
    if not url.startswith(relay_base()):
        return None
    vals = parse_qs(urlparse(url).query).get("target")
    return vals[0] if vals else None


def hook_view(h: Dict[str, Any], target: str) -> Dict[str, Any]:
    return {
        "id": h["id"],
        "name": "web",
        "active": h.get("active", True),
        "events": h.get("events", GITEA_HOOK_EVENTS),
        "config": {"url": target, "content_type": "json"},
    }


@api.get("/repos/{owner}/{repo}/hooks")
async def list_hooks(owner: str, repo: str):
    """Only hooks created through the shim are listed, shown with Jira's own URL."""
    out: List[Dict[str, Any]] = []
    page = 1
    while True:
        resp = await gitea_request(
            "GET", gitea_path("repos", owner, repo, "hooks"),
            params={"page": page, "limit": settings.gitea_max_page_size},
        )
        hooks = as_list(resp)
        for h in hooks:
            target = target_from_relay_url((h.get("config") or {}).get("url", ""))
            if target:
                out.append(hook_view(h, target))
        if len(hooks) < settings.gitea_max_page_size:
            return out
        page += 1


@api.post("/repos/{owner}/{repo}/hooks", status_code=201)
async def create_hook(owner: str, repo: str, request: Request):
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    config = (body or {}).get("config") or {}
    target = config.get("url", "")
    if not _same_origin_prefix(target, settings.jira_url):
        raise HTTPException(status_code=422, detail="Hook URL must be on JIRA_URL")
    # Jira verifies X-Hub-Signature-256 on its webhook endpoint with the secret it
    # chose for this hook. Gitea signs deliveries with whatever secret we register,
    # so register Jira's: the relay can then pass the signature straight through.
    jira_secret = config.get("secret")
    # Always JSON: Jira's /webhook/github endpoint answers 415 to form-encoded bodies.
    content_type = "json"
    log.info("Jira hook request for %s/%s: events=%s content_type=%r config_keys=%s secret=%s",
             owner, repo, (body or {}).get("events"), config.get("content_type"),
             sorted(config), "yes" if jira_secret else "no")
    if not jira_secret:
        log.warning(
            "Jira sent no hook secret for %s/%s; falling back to WEBHOOK_SECRET. "
            "Jira will probably reject these deliveries as unsigned.", owner, repo,
        )
    resp = await gitea_request(
        "POST",
        gitea_path("repos", owner, repo, "hooks"),
        json_body={
            "type": "gitea",
            "active": True,
            "events": GITEA_HOOK_EVENTS,
            "config": {
                "url": relay_url_for(target),
                "content_type": content_type,
                "secret": jira_secret or settings.webhook_secret,
            },
        },
        ok=(200, 201),
    )
    return hook_view(resp.json(), target)


@api.patch("/repos/{owner}/{repo}/hooks/{hook_id}")
async def update_hook(owner: str, repo: str, hook_id: int, request: Request):
    """Jira (9.4.11+) pushes its per-account webhook secret to existing hooks with PATCH."""
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    path = gitea_path("repos", owner, repo, "hooks", hook_id)
    existing = (await gitea_request("GET", path)).json()
    current_target = target_from_relay_url((existing.get("config") or {}).get("url", ""))
    if not current_target:
        # Not one of ours: never let Jira edit unrelated hooks on the repo.
        raise HTTPException(status_code=404, detail="Not Found")
    cfg = (body or {}).get("config") or {}
    target = cfg.get("url") or current_target
    if not _same_origin_prefix(target, settings.jira_url):
        raise HTTPException(status_code=422, detail="Hook URL must be on JIRA_URL")
    new_config: Dict[str, Any] = {
        "url": relay_url_for(target),
        "content_type": "json",
    }
    if cfg.get("secret"):
        new_config["secret"] = cfg["secret"]  # Gitea keeps the old one if omitted
    log.info("Jira updated hook %s/%s#%s (secret %s)", owner, repo, hook_id,
             "replaced" if cfg.get("secret") else "unchanged")
    resp = await gitea_request(
        "PATCH", path,
        json_body={"config": new_config, "events": GITEA_HOOK_EVENTS,
                   "active": body.get("active", existing.get("active", True))},
        ok=(200, 201),
    )
    return hook_view(resp.json(), target)


@api.delete("/repos/{owner}/{repo}/hooks/{hook_id}", status_code=204)
async def delete_hook(owner: str, repo: str, hook_id: int):
    await gitea_request(
        "DELETE", gitea_path("repos", owner, repo, "hooks", hook_id), ok=(200, 204)
    )
    return Response(status_code=204)


@app.post(RELAY_PATH)
async def relay_gitea_webhook(
    request: Request,
    target: str = Query(...),
    token: Optional[str] = Query(default=None),
    x_gitea_event: Optional[str] = Header(default=None),
    x_gitea_delivery: Optional[str] = Header(default=None),
    x_gitea_signature: Optional[str] = Header(default=None),
):
    """Forward a Gitea webhook to Jira, unmodified, with the signature header Jira expects.

    The body is passed through byte-for-byte: Gitea signed it with Jira's own hook
    secret (see create_hook), and Jira verifies that signature, so the relay can
    neither verify nor re-create it, and must not alter the body. The relay itself
    is protected by `token`, so it cannot be used as an open proxy; forged payloads
    are rejected by Jira's signature check.
    """
    if not token or not _eq(token, relay_token(target)):
        log.warning("Webhook relay rejected (401): bad or missing relay token (hook created by an older shim version?)")
        raise HTTPException(status_code=401, detail="Bad relay token")
    # Defence in depth: never relay outside Jira.
    if not _same_origin_prefix(target, settings.jira_url):
        raise HTTPException(status_code=400, detail="target must be on JIRA_URL")
    if x_gitea_event not in GITEA_HOOK_EVENTS:
        return Response(status_code=204)  # not an event we relay
    raw = await request.body()

    headers = {
        # Gitea sends either application/json or application/x-www-form-urlencoded
        # (payload=<urlencoded json>), as the hook was created; pass it through untouched.
        "Content-Type": request.headers.get("content-type", "application/json"),
        "X-GitHub-Event": x_gitea_event,  # names are identical for these events
        "User-Agent": "GitHub-Hookshot/shim",
    }
    if x_gitea_delivery:
        headers["X-GitHub-Delivery"] = x_gitea_delivery
    if x_gitea_signature:
        headers["X-Hub-Signature-256"] = "sha256=" + x_gitea_signature
    else:
        log.warning("Delivery %r has no X-Gitea-Signature; Jira will reject it as unsigned", x_gitea_delivery)
    try:
        resp = await client().post(target, content=raw, headers=headers)
    except httpx.HTTPError as exc:
        log.error("Relay to Jira failed: %r", exc)
        raise HTTPException(status_code=502, detail="Jira unreachable")
    if resp.status_code >= 400:
        log.warning("Jira answered %s to relayed %r delivery %r: %.200s",
                    resp.status_code, x_gitea_event, x_gitea_delivery, resp.text)
        # Jira identifies the repository from the payload. Show what we sent so it can be
        # compared with the repository URL shown on Jira's DVCS accounts page.
        try:
            r = (json.loads(raw).get("repository") or {})
            log.warning(
                "  payload repository: id=%r full_name=%r html_url=%r clone_url=%r owner=%r",
                r.get("id"), r.get("full_name"), r.get("html_url"), r.get("clone_url"),
                (r.get("owner") or {}).get("login") or (r.get("owner") or {}).get("username"),
            )
        except (ValueError, AttributeError):
            pass
    return Response(status_code=resp.status_code, content=resp.content,
                    media_type=resp.headers.get("content-type"))


# ---------------------------------------------------------------------------
# 5. Catch-all: log whatever Jira asks for that the shim doesn't implement.
#    Must stay registered last. Use the log to find endpoints still to add.
# ---------------------------------------------------------------------------
app.include_router(api)


# Jira builds repo/branch/PR links GitHub-style under the host URL it was given (the
# shim), so a click in the Development panel lands here. Send browsers to Gitea.
_RESERVED_FIRST_SEGMENTS = {"api", "login", "webhook", "healthz"}
_WEB_PATH_MAP = [  # GitHub web path -> Gitea web path
    (re.compile(r"^pull/(\d+)(/.*)?$"), r"pulls/\1\2"),
    (re.compile(r"^tree/(.+)$"), r"src/branch/\1"),
]


def gitea_web_location(path: str, query: str) -> Optional[str]:
    parts = path.split("/")
    if len(parts) < 2 or parts[0].lower() in _RESERVED_FIRST_SEGMENTS:
        return None
    if not (_SEGMENT.match(parts[0]) and _SEGMENT.match(parts[1])) or parts[0] in (".", "..") or parts[1] in (".", ".."):
        return None
    rest = "/".join(parts[2:])
    for pattern, repl in _WEB_PATH_MAP:
        if pattern.match(rest):
            rest = pattern.sub(repl, rest)
            break
    base = (settings.gitea_web_url or settings.gitea_url).rstrip("/")
    loc = f"{base}/{quote(parts[0])}/{quote(parts[1])}" + (f"/{quote(rest, safe='/')}" if rest else "")
    return loc + (f"?{query}" if query else "")


@app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"], include_in_schema=False)
async def unmatched(path: str, request: Request):
    if request.method == "GET":
        loc = gitea_web_location(path, request.url.query)
        if loc:
            log.info("Redirecting browser link /%s to Gitea", path)
            return RedirectResponse(url=loc, status_code=302)
    log.warning("UNIMPLEMENTED %s %r query=%r", request.method, "/" + path, request.url.query)
    return JSONResponse(status_code=404, content={"message": "Not Found"})
