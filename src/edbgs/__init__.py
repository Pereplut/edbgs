"""edbgs: private, multi-squadron BGS and market tracker for Elite: Dangerous.

See 00-OVERVIEW.md for scope and the decision log, and CLAUDE.md for working
conventions.

`edbgs` is the codename — the repository, the package, the Compose project
and the `EDBGS_` settings prefix all keep it. **Sich** is the name the
software presents to the people using it (00-OVERVIEW.md "Project name";
answer to OQ-08). Anything a visitor reads says Sich; anything an operator
configures says edbgs.
"""

from __future__ import annotations

from typing import Final

PROJECT_NAME: Final = "Sich"

__all__ = ["PROJECT_NAME"]
