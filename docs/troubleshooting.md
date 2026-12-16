# Troubleshooting

Run the shim at INFO level (the default) and watch its log while you reproduce. It logs every call it
cannot serve as `UNIMPLEMENTED`, every rejected OAuth step (which check failed, never values), and every
time Jira rejects a relayed webhook (status and response body).

## Linking the account

**"Error obtaining access token. Response is invalid: No 'access_token' found in response"**
Jira's *OAuth Secret* doesn't match `OAUTH_CLIENT_SECRET`, the client ID doesn't match, or the shim was
started before you saved `.env`. The shim's log says which check failed. Fix the value and restart; if you
changed the secret, re-link.

**Jira's browser lands on a Gitea page instead of returning**
The proxy sent `/login/oauth/authorize` to Gitea. Check the `client_id` rule matches `oauth_client_id`
exactly.

**Token exchange never arrives / Jira times out**
`/login/oauth/access_token` is only routed for Jira's source address. The address the proxy sees may differ
from Jira's own (NAT, load balancer); check the proxy log.

## Syncing

**No repositories listed, or `403` in the shim log for Gitea calls**
The service account can't see the organisation or lacks scopes. Check membership and the token scopes in
[setup.md](setup.md). Gitea `403` on `issues/{n}/comments` = missing `read:issue`.

**Pages of commits/branches seem truncated or repeat**
Set `gitea_max_page_size` to Gitea's `[api] MAX_RESPONSE_ITEMS` (default 50 in both). Gitea silently caps larger page sizes, which confuses paging if the two disagree.

**`UNIMPLEMENTED GET …`**
Jira asked for something the shim doesn't emulate. If a sync fails around it, open an issue with the line
(hostnames redacted). Some are harmless.

**`/users/<email>` 404**
Normal: no Gitea user has that e-mail. Jira falls back to the plain commit author. To get avatars/links,
make sure the address is on the Gitea user's profile. Whether the service account can *see* that address
in user search depends on Gitea's visibility rules (it may need to be an instance admin, or the user may
need a public e-mail); noreply addresses always resolve.

**Initial sync is slow**
Normal for large histories; `timeout server 120s` in the proxy keeps long pages from being cut.

**A repository is missing and the log shows a 500**
Please report it. Empty repositories are handled; other shapes of Gitea data may not be.

## Webhooks (near-real-time updates)

Symptom: Development panel updates only on scheduled/manual sync.

1. **Does Gitea deliver?** *Repository → Settings → Webhooks → Recent Deliveries*. No deliveries: hook
   missing (re-link / re-sync so Jira creates it). Delivery error "host not allowed": add the host to
   `[webhook] ALLOWED_HOST_LIST` in `app.ini`.
2. **What does the delivery return?**

   | Response | Meaning |
   |---|---|
   | `204` | Jira accepted it. Done. |
   | `404` with a **blank body and ~0 ms** | Jira could not match the payload to a linked repository. Almost always: Jira's *Host URL* ≠ Gitea's URL (the shim on a separate hostname), or the account name ≠ the repository owner. See [why](how-it-works.md#why-the-shim-lives-on-giteas-hostname). Remove and re-add the account with the right Host URL (it can't be edited). |
   | `401` | Two possible sources; the shim log tells them apart. **Shim:** log says `Webhook relay rejected (401): bad or missing relay token`: `WEBHOOK_SECRET` changed since the hook was created, so re-link/re-sync to recreate hooks. **Jira:** log says `Jira answered 401`: signature rejected or missing, i.e. the hook's secret isn't Jira's current account secret (stale/duplicate hooks from a previous link) or a proxy altered the body. Delete old shim hooks on the repo and re-link/re-sync. |
   | `415` | Something sent a non-JSON content type. Hooks created by the shim are JSON; delete hand-made ones. |
   | `400` from the shim's relay | The hook's target isn't under `jira_url` (the shim refuses to relay elsewhere). |
   | `502` | The shim couldn't reach Jira: check `jira_url`, TLS (`ca_bundle`), firewall. |

3. **Duplicate hooks.** Re-linking an account leaves the old account's hooks behind; you'll see paired
   401/204 results. Delete the stale hooks.
4. The shim's log line `Jira answered <status>` followed by the body (when not 2xx) and the payload's
   repository URL shows exactly what was forwarded.

## Behind the proxy

- Gitea's UI returns **503** after you add rules: the catch-all `use_backend gitea` (or equivalent) was
  lost or placed before the shim rules.
- `/api/v3/...` returns **403** to Jira: the source-address ACL doesn't match the address the proxy sees.
- A proxy/WAF that rewrites bodies breaks webhook signatures (401).

## TLS

Private CA: set `ca_bundle` to a PEM bundle with the issuing CA; it's used for both Gitea and Jira.
Jira itself must also trust Gitea's certificate (add it to the JVM trust store) or it will fail to connect.

## Still stuck

Open an issue using the template. Include versions, the shim log around the failure, and the Gitea
delivery response (redacted).
