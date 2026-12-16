# Setup guide

Time needed: about 30 minutes once you have proxy and Jira admin access.

## 0. Prerequisites

- Gitea with HTTPS, behind a reverse proxy you control (HAProxy, nginx, Caddy…).
- Jira Data Center/Server with the bundled DVCS connector plugin, and Jira-administrator access.
- A host to run the shim on. It can be the Gitea host: it listens on loopback only.
- Jira's server must be able to reach Gitea's public URL, and Gitea's server must be able to reach
  Jira's URL (for the relayed webhooks).

## 1. Gitea service account and token

1. Create a dedicated user, e.g. `jira-dvcs`. Add it to every organisation you want visible in Jira with
   at least read access to the repositories, plus permission to manage webhooks (repository admin, or
   organisation owner, for the repos you link).
2. Sign in as that user → *Settings → Applications → Generate New Token*. Scopes:

   | Scope | Why |
   |---|---|
   | `read:user` | author lookup |
   | `read:organization` | organisation info |
   | `read:repository` | repos, branches, commits, PRs |
   | `write:repository` | create/update/delete webhooks |
   | `read:issue` | PR comments are read through the issues API |

   Scopes cannot be edited later; generate a new token if you forgot one.
3. If your webhooks target a private/loopback address (they do, if the shim is on the same host), allow it
   in Gitea's `app.ini` and restart Gitea:

   ```ini
   [webhook]
   ALLOWED_HOST_LIST = gitea.example.com
   ```

   Gitea blocks private targets by default; use the hostname (or `*`/`private`) that the **webhook URL**
   uses. Gitea's own public hostname is the target here, so it must resolve to something Gitea may call.

## 2. Configure the shim

```bash
cp config.toml.example config.toml
cp .env.example .env
python3 -c "import secrets; print(secrets.token_urlsafe(32))"   # run three times
```

- `.env`: `GITEA_TOKEN` (from step 1), `OAUTH_CLIENT_SECRET` and `WEBHOOK_SECRET` (two fresh random values).
- `config.toml`: `gitea_url`, `shim_public_url` (**= Gitea's public URL**), `jira_url`, `oauth_client_id`.

`WEBHOOK_SECRET` is *only* for the shim; it is not entered in Gitea or Jira. Don't change it after hooks
exist (hooks would stop authenticating until re-created by re-linking).

If your Gitea or Jira certificate comes from a private CA, set `ca_bundle` to a PEM file containing it.

## 3. Run it

- **Docker:** `docker compose up -d --build` (see `docker-compose.example.yml`).
- **systemd:** follow the header of [examples/gitea-jira-dvcs-shim.service](../examples/gitea-jira-dvcs-shim.service).

Check: `curl -s http://127.0.0.1:8000/healthz` → `{"status":"ok"}`. If it exits instead, the log lists the
missing settings.

## 4. Route it through the proxy

Add the routes from one of the [examples](../examples) to **Gitea's** hostname (see
[reverse-proxy.md](reverse-proxy.md)). Reload the proxy, then check from the Jira server:

```bash
curl -si https://gitea.example.com/api/v3/user | head -1      # → 401 (shim answers; no token yet)
curl -si https://gitea.example.com/api/v1/version | head -1   # → 200 (still Gitea)
```

A `401` from `/api/v3/user` means the shim is reachable on that path. `404`/Gitea's HTML page means the
route is not in place.

## 5. Link the account in Jira

*Jira administration → Applications → DVCS accounts → Link Bitbucket Cloud or GitHub account*
(wording varies by version).

| Field | Value |
|---|---|
| Host | **GitHub Enterprise** |
| Team or User Account | the Gitea **organisation** (or user) name, e.g. `devops` |
| Host URL | Gitea's public URL, e.g. `https://gitea.example.com` (no trailing slash, no path) |
| OAuth Key | `oauth_client_id` |
| OAuth Secret | `OAUTH_CLIENT_SECRET` |

Leave *Auto Link New Repositories* and *Enable Smart Commits* as you prefer. Click *Add*; Jira sends your
browser through the authorize URL and returns. The repositories list fills in and Jira starts syncing.

Notes:

- **One Jira account per Gitea organisation.** For 20 organisations add 20 accounts; reuse the same OAuth
  Key/Secret and change only *Team or User Account*.
- The *Host URL* cannot be edited afterwards. To change it, remove the account and add it again.
- Removing and re-adding an account creates new hooks; delete stale ones (see troubleshooting).

## 6. Check it works

1. Create a branch named after an issue key (`PROJ-123-test`), push a commit mentioning the key, open a PR.
2. Within a few seconds the issue's **Development** panel should show them (webhooks). Without webhooks it
   shows up at the next scheduled sync (Jira DVCS *Sync* button forces one).
3. In Gitea, *Repository → Settings → Webhooks* should list two hooks pointing at `/webhook/relay` and
   *Recent Deliveries* should show `204`.

Initial sync of a large history takes a while; the shim log shows the calls it is serving.
