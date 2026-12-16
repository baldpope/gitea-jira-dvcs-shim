# Contributing

Thanks for helping. Most useful contributions: reports of Jira/Gitea version combinations that work or
don't, `UNIMPLEMENTED` calls from your logs, and fixes for them.

## Development setup

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt && pip install -e . --no-deps
pytest
```

The code supports Python 3.9+; avoid newer-only syntax (`X | Y` annotations, `match`) in `src/`.
Tests use a faked Gitea and need no network.

## Reporting a bug

Open an issue using the template. **Redact** hostnames, IP addresses, tokens, secrets, e-mail addresses and
repository names unless they're public. Log lines from the shim are the most useful evidence (the shim does
not log secret values).

## Ground rules for changes

- **Describe observed behaviour; do not paste vendor code.** Jira's DVCS connector is proprietary. Do not
  contribute decompiled or copied Atlassian source, class dumps, or binaries, and do not attach them to
  issues. Write what you *observed* (a request, a response, a log line, a documented behaviour) and cite
  public documentation where it exists.
- Add or update a test for every behaviour change. If the change is based on something Jira does, a test
  that fakes the request Jira sent is ideal.
- Keep it stateless and keep secrets out of logs.
- Update `CHANGELOG.md` under *Unreleased*.

## Licensing

By contributing you agree your contribution is licensed under the project's MIT license.
