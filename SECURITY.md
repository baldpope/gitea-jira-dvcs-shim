# Security policy

## Reporting a vulnerability

Please **do not open a public issue** for a security problem. Use the repository host's private
vulnerability reporting ("Report a vulnerability" on the Security tab) or contact the maintainers privately
through the channel listed on the repository's profile page.

Include what you observed, the version (`gitea_jira_dvcs.__version__`), and steps to reproduce. Redact
hostnames, tokens and secrets. You can expect an acknowledgement; there is no guaranteed response time for
a volunteer-maintained project.

## Scope and design notes

The shim holds a Gitea token with read access to repositories and write access to webhooks, and it is
reachable by Jira and (for the webhook relay) by Gitea. Areas of particular interest: OAuth/token handling,
the webhook relay (SSRF, signature handling), path handling towards Gitea, and anything that could leak
the Gitea token or the shim's secrets.

If you have deployed it: keep `/api/v3/` restricted to Jira's address, keep `.env` out of version control,
rotate `OAUTH_CLIENT_SECRET` and `WEBHOOK_SECRET` if they are ever exposed (then re-link the Jira account),
and use a Gitea service account limited to the repositories Jira should see.
