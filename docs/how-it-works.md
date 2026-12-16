# How it works

This page documents what the shim does and *why*, based on behaviour observed from Jira's DVCS connector
(request logs, responses, and experiments). It is not a specification of Jira, and Jira may change.

## Overview

Jira's DVCS connector has an account type called **GitHub Enterprise**. For such an account it:

1. sends the admin through an **OAuth** web flow on the host you entered,
2. calls a subset of the **GitHub v3 REST API** under `<host>/api/v3/` to list repositories, branches,
   commits and pull requests, and
3. asks the host to create **webhooks** so it can be told about changes, and receives them on its own
   endpoint, verifying an HMAC signature.

The shim implements that subset on top of the Gitea v1 API, using **one service-account token**.

## Why the shim lives on Gitea's hostname

This is the single most important deployment rule, and the one that is easiest to get wrong.

When a webhook arrives, Jira decides which linked account and repository it belongs to by comparing the
repository URL **inside the payload** against what it stored:

- the payload's repository `html_url`, with `/<owner>/<repo>` removed, must equal the account's **Host
  URL** exactly, and the payload's `owner.login` must match the linked account name (case-insensitive);
- the payload's repository `html_url` must equal (case-insensitively) the repository URL Jira stored when
  it synced, which is the `html_url` the shim returned.

Gitea always writes **its own** URLs in webhook payloads. So if Jira's Host URL were a separate shim
hostname, every webhook would fail to match. Jira then answers with a bare `404` and no explanation. The
fix is that Jira's Host URL is **Gitea's** URL, and your reverse proxy hands the few shim paths to the
shim ([examples](../examples)). Set `shim_public_url` to the same value.

(The signature is only checked after that match succeeds, so a wrong-host setup looks like a 404 and never
reaches signature errors.)

## Request flow

### Linking (OAuth)

1. Jira redirects the admin's browser to `GET /login/oauth/authorize?client_id=…&redirect_uri=…&state=…`.
   The shim checks `client_id` and that `redirect_uri` is under `jira_url`, then immediately redirects back
   with a `code`.
2. Jira's server calls `POST /login/oauth/access_token` with `client_id`, `client_secret`, `code`.
   The shim verifies all three and returns an access token. Responses are form-encoded unless the request
   sent `Accept: application/json`. Failed requests return HTTP 200 with an error body (what Jira expects),
   and the shim logs *which* check failed (never the values).

Stateless: the code is `expiry + nonce` signed with HMAC (5 minutes); the access token is derived from the
client secret. Nothing is stored. Rotating `oauth_client_secret` invalidates all tokens.

There is no user login here: whoever can reach the authorize URL with the right client ID gets a code.
Jira's admin UI is the gate; the token only unlocks read access through the shim's account.

### API calls

Every `/api/v3/*` request must carry the shim's bearer token. Implemented routes:

| Jira calls | Gitea source | Notes |
|---|---|---|
| `GET /user`, `/rate_limit` | static | |
| `GET /orgs/{org}`, `/users/{login}` | `/orgs/{org}`, `/users/{login}` | org/user type resolved for Jira |
| `GET /users/{email}` | noreply mapping, else exact-match user search | see "Author lookup" |
| `GET /orgs/{org}/repos`, `/users/{login}/repos`, `/user/repos` | repo lists | |
| `GET /repos/{o}/{r}` | `/repos/{o}/{r}` | includes `created_at`, `updated_at`, `pushed_at` |
| `GET …/branches` | `/branches` | `null` from Gitea treated as empty |
| `GET …/commits`, `…/commits/{sha}` | `/commits`, git commit | files and stats included |
| `GET …/pulls`, `…/pulls/{n}`, `…/pulls/{n}/commits` | pulls | |
| `GET …/issues/{n}/comments` | `/issues/{n}/comments` | needs the `read:issue` scope |
| `GET …/pulls/{n}/comments` | — | returns `[]` (inline review comments not mapped) |
| `GET …/events` | synthesised | see below |
| `GET/POST/PATCH/DELETE …/hooks` | Gitea hooks | see "Webhooks" |
| `GET /healthz` | — | liveness, no auth |
| browser paths `/{owner}/{repo}/…` | 302 to Gitea | `pull/N` → `pulls/N`, `tree/X` → `src/branch/X` |
| anything else | — | 404, logged as `UNIMPLEMENTED` |

Details worth knowing:

- **Pagination.** Jira follows `Link` headers. The shim rebuilds Gitea's (`limit` → `per_page`, path
  `/api/v1` → `/api/v3`) and clamps the page size to `gitea_max_page_size`.
- **Timestamps** are always `YYYY-MM-DDTHH:MM:SSZ`. Jira's parser rejects offsets and fractional seconds.
- **Path safety.** Owner/repo/ref segments are validated before being placed in a Gitea URL.
- **Events.** Gitea has no per-repository events feed in GitHub's format, but Jira's incremental ("soft")
  sync requests one and aborts on a 404. The shim synthesises one `PullRequestEvent` per recently updated
  pull request (up to 10 pages) from Gitea's pull-request list. Only pull-request events matter to Jira's
  sync, so pushes are not synthesised.
- **Author lookup.** Jira asks `GET /users/<email>` for each commit author. Gitea noreply addresses
  (`<id>+<login>@noreply.<host>`) map straight to the login; other addresses are looked up through Gitea's
  user search with an exact match (cached 10 minutes, including misses). A 404 for an unknown address is
  normal and harmless; Jira falls back to the plain commit author.

### Webhooks

Jira creates two hooks per repository (push, pull request) through `POST /repos/{o}/{r}/hooks`, passing
its own per-account webhook secret in the hook's config. The shim creates a real Gitea hook:

- URL: `<shim_public_url>/webhook/relay?target=<Jira's webhook URL>&token=<HMAC(webhook_secret, "relay:"+target)>`
- Gitea secret: **Jira's own secret**, so Gitea signs each delivery with the key Jira will verify with.
- Content type: JSON (Jira's endpoint rejects form-encoded bodies).
- Events: `push`, `pull_request`.

When Gitea delivers, `POST /webhook/relay` checks the URL token, confirms the target is under `jira_url`,
and forwards the **raw body unchanged** to Jira with `X-Hub-Signature-256: sha256=<Gitea's signature>`,
`X-GitHub-Event` and `X-GitHub-Delivery`. Jira's response status is passed back to Gitea. Because the body
is untouched, the HMAC Gitea computed is valid for Jira.

Only hooks whose URL is a shim relay URL are listed or editable through the API, so Jira never sees or
modifies your other Gitea hooks. Newer Jira versions push their secret with `PATCH …/hooks/{id}`, which is
implemented.

## Design decisions

- **One service account.** Jira cannot pass per-user identity, and DVCS data is org-wide anyway.
- **Stateless.** Signed codes, derived tokens, and a small in-memory lookup cache; run any number of
  replicas, restart freely.
- **Strict about inputs, forgiving about Gitea.** Missing fields and JSON `null`s from Gitea are normalised
  so one odd repository doesn't break a whole sync.
