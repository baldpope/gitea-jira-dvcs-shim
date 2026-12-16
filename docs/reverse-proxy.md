# Reverse proxy

The shim serves a handful of paths on **Gitea's own hostname**; everything else must keep going to Gitea.
Why: [how-it-works.md](how-it-works.md#why-the-shim-lives-on-giteas-hostname).

| Path | To | Condition |
|---|---|---|
| `/api/v3/*` | shim | only Jira's source address (others get 403) |
| `/webhook/relay` | shim | any (the shim authenticates the URL token) |
| `/login/oauth/authorize` | shim | only when `client_id` = your `oauth_client_id` |
| `/login/oauth/access_token` | shim | only from Jira's source address |
| everything else | Gitea | |

`/login/oauth/*` are paths Gitea itself uses (when *Gitea* is an OAuth provider), which is why the shim
only takes them under the conditions above.

Order matters: the shim rules must be evaluated **before** the catch-all that sends the host to Gitea.
Forgetting the catch-all after adding your rules makes Gitea's UI return 503.

## Examples

| Proxy | File | Verified |
|---|---|---|
| HAProxy | [examples/haproxy.cfg](../examples/haproxy.cfg) | `haproxy -c` passes; live-tested with Jira |
| nginx | [examples/nginx.conf](../examples/nginx.conf) | `nginx -t` passes; not live-tested |
| Caddy | [examples/Caddyfile](../examples/Caddyfile) | `caddy validate` passes; not live-tested |

Adapt: hostname, Jira's address (as the proxy sees it, which may be a NAT/load-balancer address), the
`client_id`, backend addresses, TLS.

If Jira's source address isn't stable or visible to the proxy, drop the source restriction, but then rely on
the shim's token requirement alone for `/api/v3/*`.

## Quick tests

```bash
curl -si https://gitea.example.com/api/v1/version                 # Gitea JSON
curl -si https://gitea.example.com/api/v3/user                    # 401 from the shim (from Jira's address) / 403 elsewhere
curl -si 'https://gitea.example.com/login/oauth/authorize?client_id=wrong'   # Gitea's page, not the shim
```
