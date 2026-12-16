# gitea-jira-dvcs-shim

Show Gitea branches, commits and pull requests in the **Development panel** of on-premise Jira issues,
using Jira's built-in DVCS connector.

Jira Data Center / Server's DVCS connector knows how to talk to Bitbucket, GitHub, GitHub Enterprise and
GitLab-style hosts, but not Gitea. This small service sits between the two: it **pretends to be a GitHub
Enterprise server** to Jira, and translates every request into calls to the Gitea API.

```
   Jira (DVCS connector) ──GitHub-Enterprise-style API──▶  shim  ──Gitea API──▶  Gitea
   Jira  ◀──webhook (re-signed, same body)──  shim  ◀──Gitea webhook──  Gitea
```

> **Not affiliated with or endorsed by Atlassian or the Gitea project.** "Jira" and "Atlassian" are
> trademarks of Atlassian; "Gitea" is a trademark of its respective owners. This project interoperates with
> their products through their documented, user-facing interfaces and contains none of their code.

## Status

Works end to end for the author's setup: account link (OAuth), initial and incremental repository sync,
commits, branches, pull requests (open and merged), author lookup, and near-real-time webhooks.

| Component | Tested with | Notes |
|---|---|---|
| Jira | **9.12.4** (Data Center/Server), DVCS connector plugin **6.1.4** | Other 9.x versions probably work, unverified. **Jira Cloud is not supported**: it cannot reach an on-premise host and uses a different integration. |
| Gitea | _version: fill in before release_ | Needs fine-grained token scopes (Gitea 1.20+). |
| Python | 3.9 – 3.12 | Test suite verified on 3.9 and 3.12; the CI workflow covers 3.9–3.12. |

This is an **unofficial integration of a version of Jira that is itself out of vendor support**, and it
depends on behaviours of Jira's connector that are not a published contract. Expect to re-test after Jira
upgrades. See [Limitations](#limitations).

## What you get

- Link an organisation/user in Jira (**Jira administration → DVCS accounts → "GitHub Enterprise"**).
- Jira's repository sync: branches, commits (with author, changed files, stats), pull requests and their
  commits, and comment counts.
- Issue keys in branch names, commit messages and PR titles show up in the issue's Development panel.
- Webhooks: pushes and pull-request changes reach Jira within seconds, not at the next scheduled sync.
- Browser links from Jira (repository, branch, commit, PR) open the right Gitea page.
- Stateless: nothing to back up, nothing stored. Restart it any time.

## Quick start

You need: a Gitea service account with a personal access token, a reverse proxy in front of Gitea you can
add a few routes to, and admin access to Jira.

1. **Create the token.** In Gitea, as the service account (it must be able to read the repositories you want
   linked, and create webhooks on them): *Settings → Applications → Generate token* with scopes
   `read:user`, `read:organization`, `read:repository`, `write:repository`, `read:issue`.
2. **Configure.** Copy `config.toml.example` to `config.toml` and `.env.example` to `.env`; fill them in.
   Generate the three secrets with `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`.
3. **Run it** (Docker, below, or [systemd](examples/gitea-jira-dvcs-shim.service)).
4. **Route it.** Give Gitea's hostname a few extra routes that go to the shim
   ([HAProxy](examples/haproxy.cfg), [nginx](examples/nginx.conf), [Caddy](examples/Caddyfile)).
   **The shim must be served on Gitea's own hostname.** [Why](docs/how-it-works.md#why-the-shim-lives-on-giteas-hostname).
5. **Link in Jira.** *DVCS accounts → Add*: host **GitHub Enterprise**, *Team or User Account* = the Gitea
   organisation (or user) name, *Host URL* = Gitea's URL, and the OAuth client ID / secret from your config.

Details and every click: **[docs/setup.md](docs/setup.md)**. If something fails, start at
**[docs/troubleshooting.md](docs/troubleshooting.md)**.

### Docker

```bash
cp config.toml.example config.toml && cp .env.example .env     # edit both
cp docker-compose.example.yml docker-compose.yml
docker compose up -d --build
curl -s http://127.0.0.1:8000/healthz                          # → {"status":"ok"}
```

### pip

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install .
CONFIG_FILE=config.toml uvicorn gitea_jira_dvcs.app:app --host 127.0.0.1 --port 8000
```

## Configuration

Precedence: environment variables > `.env` > `config.toml` (path overridable with `CONFIG_FILE`).
Names are case-insensitive (`GITEA_URL` = `gitea_url`). The service refuses to start if a required one is missing.

| Setting | Required | Secret | Meaning |
|---|---|---|---|
| `gitea_url` | yes | | Gitea as the **shim** reaches it (can be `http://127.0.0.1:3000`). |
| `gitea_token` | yes | **yes** | The service account's personal access token. Never sent to Jira. |
| `shim_public_url` | yes | | **Must equal Gitea's public URL** (`ROOT_URL`). Same value you give Jira as *Host URL*. |
| `jira_url` | yes | | Jira's base URL. OAuth redirects and webhook targets must be under it. |
| `oauth_client_id` | yes | | Any string; typed into Jira's form. Also used in the proxy rule for `/login/oauth/authorize`. |
| `oauth_client_secret` | yes | **yes** | Any long random string; typed into Jira's form. |
| `webhook_secret` | yes | **yes** | Signs the relay URLs placed in Gitea hooks. Not entered anywhere else. |
| `gitea_web_url` | | | Where browsers are redirected for repo links. Defaults to `gitea_url`. |
| `ca_bundle` | | | PEM file with your internal CA(s), used for TLS to Gitea and Jira. |
| `gitea_max_page_size` | | | Default `50`. Must not exceed Gitea's `[api] MAX_RESPONSE_ITEMS`. |
| `http_timeout` | | | Seconds, default `20`. |

## Security model

- Jira authenticates with a shim-issued OAuth token; **every** `/api/v3/*` route requires it. Restrict
  `/api/v3/` to Jira's address at the proxy as well (the examples do).
- OAuth is stateless: the authorization code is an HMAC-signed, 5-minute, single-purpose value and
  `redirect_uri` must be under `jira_url`. The Gitea token is never exposed to Jira.
- The webhook relay authenticates by an HMAC token in its URL and only forwards to targets under `jira_url`
  (no open relay / SSRF). The body is forwarded byte-for-byte; Jira verifies the signature itself.
- The shim acts as **one Gitea identity**. Jira users linked to an organisation can see whatever that
  account can see, so scope the service account to the repositories that should appear in Jira.
- Report vulnerabilities privately: see [SECURITY.md](SECURITY.md).

## Limitations

- **Inline pull-request review comments** are not mapped (the endpoint returns an empty list); comment
  *counts* from the issue-comments API are used.
- **One Jira DVCS account per Gitea organisation/user.** Reuse the same client ID and secret for each.
- Events are synthesised from Gitea's pull-request list, because Gitea has no GitHub-style events feed.
- Only `push` and `pull_request` webhooks are created.
- It emulates exactly the subset of the GitHub API that Jira's connector was observed to call. Unknown
  calls are logged as `UNIMPLEMENTED`; please open an issue with the line (redacted).
- Jira Cloud, GitHub.com, and Bitbucket Cloud are out of scope.

## Development

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt && pip install -e . --no-deps
pytest
```

See [CONTRIBUTING.md](CONTRIBUTING.md). Changes are listed in [CHANGELOG.md](CHANGELOG.md).

## License

[MIT](LICENSE).
