"""Configuration for the shim.

Sources, highest priority first:
  1. environment variables
  2. .env file
  3. config.toml (path overridable with CONFIG_FILE)

Convention: URLs and other non-secrets go in config.toml; secrets
(GITEA_TOKEN, OAUTH_CLIENT_SECRET, WEBHOOK_SECRET) go in .env or the real
environment. Anything can be set in any source. Values without a default are
required: the service refuses to start if one is missing.
"""

import os
from typing import Optional, Tuple, Type

from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
        toml_file=os.environ.get("CONFIG_FILE", "config.toml"),
    )

    gitea_url: str  # as the shim reaches it, e.g. https://gitea.corp
    gitea_token: str  # PAT of the Gitea service account  (secret)
    shim_public_url: str  # as Jira and Gitea reach the shim, e.g. https://dvcs-shim.corp
    jira_url: str  # OAuth redirects and relay targets must live under this
    oauth_client_id: str
    oauth_client_secret: str  # (secret)
    webhook_secret: str  # shared HMAC secret between Gitea and the relay  (secret)

    # Where browsers are sent for Jira's repo/branch/PR links. Defaults to gitea_url; set it
    # if gitea_url is an internal address (e.g. http://127.0.0.1:3000) browsers can't reach.
    gitea_web_url: Optional[str] = None

    ca_bundle: Optional[str] = None  # PEM file for internal CAs (Gitea and Jira TLS)
    gitea_max_page_size: int = 50  # Gitea's [api] MAX_RESPONSE_ITEMS
    http_timeout: float = 20.0

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: Type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> Tuple[PydanticBaseSettingsSource, ...]:
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            TomlConfigSettingsSource(settings_cls),
            file_secret_settings,
        )
