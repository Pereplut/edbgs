"""Pydantic v2 schemas for boundary data: HTTP bodies, journal events, config.

Per CLAUDE.md, ORM objects are never handed to templates or serialised
directly — every boundary crosses through a schema (here) or a view model
(`edbgs.views`).
"""

from __future__ import annotations

__all__: list[str] = []
