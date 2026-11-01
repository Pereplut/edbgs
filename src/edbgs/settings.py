"""Application configuration.

Implements NFR-OPS-01 (Compose-first deployment, unchanged between home
server and VPS), feeds the health checks in NFR-OPS-03, and carries the
Phase 1 identity settings: session cookie signing (`FR-AUTH-03`),
invitation lifetime (`FR-AUTH-02`) and the privacy notice version
acknowledged at invitation acceptance (`NFR-PRIV-04`).

Values are sourced from the environment (prefix ``EDBGS_``) and optionally
a local ``.env`` file.
"""

from __future__ import annotations

import secrets
from functools import lru_cache
from typing import Self

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Sentinel written into `.env.example` and used by Compose's default
# substitution. Refused outright when `env == "production"`: a predictable
# signing key means forgeable session cookies (NFR-SEC-01).
INSECURE_SECRET_KEY = "dev-insecure-change-me"


class Settings(BaseSettings):
    """Process-wide configuration, read once and cached via `get_settings`."""

    model_config = SettingsConfigDict(
        env_prefix="EDBGS_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    env: str = "development"
    log_level: str = "INFO"

    database_url: str = "postgresql+asyncpg://edbgs:edbgs@postgres:5432/edbgs"
    redis_url: str = "redis://redis:6379/0"

    healthcheck_timeout_seconds: float = 2.0

    # --- Identity (Phase 1) -------------------------------------------------
    # Signs the session cookie. Empty means "generate an ephemeral key at
    # startup", which is acceptable outside production (every restart logs
    # everyone out) and refused inside it.
    secret_key: str = ""

    session_cookie_name: str = "edbgs_session"
    session_cookie_secure: bool = True
    session_max_age_seconds: int = 14 * 24 * 60 * 60

    # 24 hours, per the answer to OQ-04 in 07-OPEN-QUESTIONS.md. FR-AUTH-02
    # originally said 7 days; the requirement text records the amendment.
    invitation_ttl_hours: int = Field(default=24, ge=1)

    # Version string recorded in `user.privacy_notice_version` when an
    # invitee acknowledges the notice (NFR-PRIV-04). Bump it when the notice
    # text changes; existing acknowledgements then read as out of date.
    # Bumped for Phase 9: the notice now states the retention period as a
    # number of days rather than "a schedule set by the operator", which
    # `NFR-PRIV-04` requires and `OQ-05` finally fixed. A changed notice
    # means existing acknowledgements read as out of date, which is the
    # intended effect and not a migration.
    privacy_notice_version: str = "2026-10-31"

    # --- Ingestion (Phase 2) ------------------------------------------------
    # FR-ING-01: "<= 4 MB each (configurable), <= 50 MB per request". `AS-02`
    # records why the cap is per file and configurable: long sessions produce
    # files above 4 MB, so the limit has to move and its rejection has to be
    # explicit rather than a truncated read.
    max_journal_file_bytes: int = Field(default=4 * 1024 * 1024, ge=1024)
    max_upload_request_bytes: int = Field(default=50 * 1024 * 1024, ge=1024)
    max_upload_files: int = Field(default=50, ge=1)

    # --- Plugin ingest (Phase 8) --------------------------------------------
    # 05-API.md `POST /ingest/journal-lines`: "<= 1000 lines". The plugin
    # batches every 30 s or 200 lines (`UC-02`), so the cap is five times a
    # full batch — room for a client that fell behind and is catching up,
    # without letting one request carry a whole session.
    max_plugin_batch_lines: int = Field(default=1000, ge=1)

    # --- Community tick API (FR-BGS-07, OQ-02) ------------------------------
    # `OQ-02` is answered: EDCD's BGS tick detector. Configurable because a
    # deployment with no outbound access should be able to turn it off
    # cleanly rather than log a failed poll every ten minutes — the inferred
    # detector works without it, which is the whole point of having two
    # signals (`D-35`).
    tick_api_url: str = "https://tick.edcd.io"
    tick_api_enabled: bool = True
    tick_api_timeout_seconds: float = Field(default=10.0, gt=0)
    # How far back the daily reconciliation looks. Wider than
    # `detect_and_resolve_ticks`' 96-hour lookback, so every tick that
    # detector can still newly infer is inside the range this can confirm.
    tick_api_backfill_days: int = Field(default=7, ge=1)

    # --- Metrics (Phase 9, NFR-OPS-04, D-38) --------------------------------
    # Bearer token for `/metrics`. **Empty disables the endpoint**, which is
    # the safe default: queue depth and ingest volume are not secrets but they
    # are an activity signal, and `NFR-OPS-05` means the only thing a scraper
    # can reach is whatever Caddy exposes. A session cannot be used here -
    # Prometheus does not log in - so a shared token it sends as a bearer is
    # the mechanism that fits.
    metrics_token: str = ""

    # --- Maintenance mode (Phase 9, NFR-OPS-07, D-37) -----------------------
    # A static override that forces read-only mode on. The normal toggle is a
    # Redis key (`edbgs.maintenance`), because changing a setting means
    # recreating the container - and recreating `web` runs `alembic upgrade
    # head` on start, which is the migration the mode exists to gate. This is
    # for bringing a deployment up already closed.
    maintenance_mode: bool = False

    # --- Retention (Phase 9, FR-ING-12, OQ-05) ------------------------------
    # 180 days, answered by `OQ-05`. This bounds how far back a *reparse* can
    # reach (`FR-ING-14`), not how long anything is visible: derived rows are
    # forever either way.
    #
    # The purge drops whole monthly partitions, so a partition survives until
    # its newest possible row is past the cutoff. The effective boundary is
    # therefore the start of the oldest retained partition - up to a month
    # older than `now - retention_days` - and that is the figure recorded and
    # shown, because rounding it to 180 days would claim raw events we no
    # longer hold. Never trimmed to the cutoff by deleting rows inside a
    # partition: that is the mass delete the partitioning exists to avoid.
    raw_event_retention_days: int = Field(default=180, ge=1)

    # --- EDDN (Phase 4) -----------------------------------------------------
    eddn_relay_url: str = "tcp://eddn.edcd.io:9500"
    # 03-ARCHITECTURE.md: "a stalled connection (no message for
    # EDDN_STALL_SECONDS, default 300) is torn down and re-established". A
    # quiet socket is indistinguishable from a working one until you time
    # out on it, and that silence is the failure mode NFR-OPS-06 exists for.
    eddn_stall_seconds: float = Field(default=300.0, gt=0)
    # NFR-OPS-06 alerts above these; /healthz reports the ages so the
    # external check does not have to know the thresholds itself.
    eddn_alert_after_seconds: float = Field(default=3600.0, gt=0)
    edsm_alert_after_seconds: float = Field(default=18 * 3600.0, gt=0)
    # Seconds between systems in the twice-daily poll. Sequential and
    # spaced on purpose: 200 monitored systems (`FR-MON-06`) firing at
    # once twice a day would look like an attack on a volunteer service,
    # and the cycle has hours of headroom.
    edsm_poll_spacing_seconds: float = Field(default=2.0, ge=0)

    @model_validator(mode="after")
    def _require_real_secret_in_production(self) -> Self:
        if self.env == "production" and self.secret_key in ("", INSECURE_SECRET_KEY):
            raise ValueError(
                "EDBGS_SECRET_KEY must be set to a random value when "
                "EDBGS_ENV=production (generate one with: "
                'python -c "import secrets; print(secrets.token_urlsafe(48))"'
                ")"
            )
        return self

    @property
    def effective_secret_key(self) -> str:
        """The key used to sign session cookies.

        Falls back to a per-process random key outside production, so a
        developer never has to configure anything to log in; the cost is
        that sessions do not survive a restart.
        """
        return self.secret_key or _ephemeral_secret_key()


@lru_cache
def _ephemeral_secret_key() -> str:
    return secrets.token_urlsafe(48)


@lru_cache
def get_settings() -> Settings:
    """Return the cached, process-wide `Settings` instance.

    Cached (rather than re-read per call) so repeated lookups in request
    handlers and worker jobs are cheap; tests can bypass the cache by
    constructing `Settings` directly or by calling `get_settings.cache_clear()`.
    """
    return Settings()
