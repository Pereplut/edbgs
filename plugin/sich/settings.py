"""Plugin configuration: the URL, the token, and the batch size.

Implements the "token config" half of 06-PLAN.md's Phase 8 plugin line.
Kept separate from `load.py` so the defaults and the validation can be
tested without EDMC's `config` module, which only exists inside EDMC.

**The token is a secret in somebody else's config file.** EDMC stores
plugin settings in its own config (registry on Windows, a plist or ini
elsewhere), which is not encrypted and is not ours. Two consequences the
code honours: the token is never written to a log (`NFR-SEC-01`), and the
settings UI shows it masked, so a pilot screen-sharing EDMC does not
broadcast an ingest credential.
"""

from __future__ import annotations

from dataclasses import dataclass

CONFIG_PREFIX = "sich_"
URL_KEY = f"{CONFIG_PREFIX}url"
TOKEN_KEY = f"{CONFIG_PREFIX}token"
MAX_LINES_KEY = f"{CONFIG_PREFIX}max_lines"
MAX_SECONDS_KEY = f"{CONFIG_PREFIX}max_seconds"
ENABLED_KEY = f"{CONFIG_PREFIX}enabled"


@dataclass(frozen=True, slots=True)
class PluginSettings:
    """What the plugin needs to run, as read from EDMC's config."""

    url: str = ""
    token: str = ""
    max_lines: int = 200
    max_seconds: float = 30.0
    enabled: bool = True

    @property
    def is_configured(self) -> bool:
        return bool(self.url.strip()) and bool(self.token.strip())

    @property
    def is_active(self) -> bool:
        return self.enabled and self.is_configured

    def masked_token(self) -> str:
        """The token as the settings panel shows it (`NFR-SEC-01`)."""
        token = self.token.strip()
        if not token:
            return ""
        if len(token) <= 8:
            return "*" * len(token)
        return f"{token[:4]}{'*' * (len(token) - 8)}{token[-4:]}"

    def describe(self) -> str:
        """A status line that never contains the token."""
        if not self.enabled:
            return "Disabled in settings."
        if not self.url.strip():
            return "No Sich URL configured."
        if not self.token.strip():
            return "No API token configured."
        return f"Sending to {self.url.strip().rstrip('/')}."


def problems(url: str, token: str) -> list[str]:
    """What is wrong with these settings, in words a pilot can act on.

    Validated here rather than at send time, because a typo in a URL
    otherwise shows up as "unreachable, spooled" — which reads like the
    server being down and sends the pilot looking in the wrong place.
    """
    found: list[str] = []
    cleaned = url.strip()
    if not cleaned:
        found.append("The Sich URL is empty.")
    elif not cleaned.startswith(("http://", "https://")):
        found.append("The Sich URL must start with https:// (or http:// locally).")
    elif cleaned.startswith("http://") and not _is_local(cleaned):
        # A bearer token over plain http is a token on the wire. Local
        # development is the one case where that is a deliberate trade.
        found.append(
            "That URL is not encrypted. Use https:// — the API token is "
            "sent with every batch."
        )
    if not token.strip():
        found.append("The API token is empty. Create one on your profile page.")
    return found


def _is_local(url: str) -> bool:
    host = url.removeprefix("http://").split("/", 1)[0].split(":", 1)[0]
    return host in {"localhost", "127.0.0.1", "::1", "[::1]"}


__all__ = [
    "ENABLED_KEY",
    "MAX_LINES_KEY",
    "MAX_SECONDS_KEY",
    "TOKEN_KEY",
    "URL_KEY",
    "PluginSettings",
    "problems",
]
