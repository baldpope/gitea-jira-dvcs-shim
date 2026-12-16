# Changelog

All notable changes are listed here. Format: [Keep a Changelog](https://keepachangelog.com/); versions follow [SemVer](https://semver.org/).

## [Unreleased]

## [0.1.0]

First public release.

- GitHub-Enterprise-style API for Jira's DVCS connector, backed by the Gitea v1 API: organisations, users,
  repositories, branches, commits, pull requests, pull-request commits and comments.
- Stateless OAuth (HMAC-signed authorization code; shim-issued access token; Gitea token never exposed).
- Webhook relay: creates real Gitea hooks via Jira's hook API calls, forwards the raw body with a translated
  signature header; supports hook updates (`PATCH`) used by newer Jira versions.
- Synthesised repository events feed (from Gitea's pull-request list) for Jira's incremental sync.
- Author lookup by email (Gitea noreply addresses and exact-match user search).
- Browser-link redirects from GitHub-style URLs to Gitea pages.
- Configuration via `config.toml`, `.env` and environment variables; fail-fast validation.
- Examples for HAProxy, nginx, Caddy, systemd and Docker.
