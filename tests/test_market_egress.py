"""`FR-MKT-06`: market data is never forwarded to a third party.

06-PLAN.md makes this a Phase 7 acceptance criterion and asks for it to be
"asserted by an egress test". The requirement is a *negative* one — nothing
leaves — and a negative is not provable by exercising a code path, because
the code path that would break it is the one nobody wrote yet. So this is a
structural test over the source tree, and it is deliberately blunt:

1. The market package imports no network client at all. Not "does not call
   one" — does not have one to call.
2. Every outbound host named anywhere in `src/` is on a three-entry
   allowlist, each with a reason. Adding a fourth is a deliberate act that
   fails this test until somebody writes down why.

Both checks read the source rather than the import graph, so a client
imported inside a function body is caught too.

The EDDN direction is the one that matters most, and it is worth being
explicit about why it is not symmetrical: this project *subscribes* to the
EDDN relay and never publishes to it. A ZeroMQ `SUB` socket cannot send
(`edbgs.eddn.relay`), which is the structural half of the same guarantee.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src" / "edbgs"
MARKET = SRC / "market"

# Libraries that can open an outbound connection. `zmq` is here even though
# the relay socket is subscribe-only: the market package still has no
# business holding one.
NETWORK_MODULES = frozenset(
    {
        "httpx",
        "requests",
        "aiohttp",
        "urllib",
        "urllib3",
        "http",
        "socket",
        "smtplib",
        "ftplib",
        "zmq",
        "websockets",
    }
)

# Every host the application may name, and why. Market data reaches none of
# them: EDSM and EDDN are read-only inbound sources, and Inara is a link in
# an anchor tag that the reader's browser follows, not something we fetch
# (`D-01`).
ALLOWED_HOSTS = {
    "www.edsm.net": "EDSM read-only API (FR-ING-07)",
    "eddn.edcd.io": "EDDN relay, subscribe-only, and its schema refs (FR-ING-06)",
    "inara.cz": "outbound deep links rendered in pages, never fetched (D-01, FR-UI-08)",
    # A GET of a timestamp, with no request body and no query but a date
    # range: nothing of this deployment's data is expressible in it, let
    # alone market data (`FR-BGS-07`, `OQ-02`, `D-35`).
    "tick.edcd.io": "community tick API, read-only (FR-BGS-07, D-35)",
}

_IMPORT = re.compile(r"^\s*(?:import|from)\s+([A-Za-z_][\w.]*)", re.MULTILINE)
_URL = re.compile(r"(?:https?|tcp|ws|wss)://([A-Za-z0-9.\-]+)")


def _python_files(root: Path) -> list[Path]:
    return sorted(path for path in root.rglob("*.py") if "__pycache__" not in path.parts)


class TestMarketPackageHasNoNetworkClient:
    """`FR-MKT-06`, structurally: you cannot send what you cannot open."""

    @pytest.mark.parametrize("path", _python_files(MARKET), ids=lambda p: p.name)
    def test_no_network_library_is_imported(self, path: Path) -> None:
        imported = {
            match.split(".")[0] for match in _IMPORT.findall(path.read_text("utf-8"))
        }
        offending = imported & NETWORK_MODULES

        assert not offending, (
            f"{path.relative_to(SRC.parent.parent)} imports {sorted(offending)}. "
            f"FR-MKT-06: market data is never forwarded to any third party, and "
            f"the market package holds no client that could forward it."
        )

    def test_the_package_was_actually_scanned(self) -> None:
        """A glob that matched nothing would pass the test above silently."""
        names = {path.name for path in _python_files(MARKET)}

        assert {"ingest.py", "parser.py", "eddn.py", "queries.py"} <= names


class TestNoUnexpectedEgress:
    """No host reaches the source without a recorded reason."""

    def test_every_outbound_host_is_allowlisted(self) -> None:
        found: dict[str, set[str]] = {}
        for path in _python_files(SRC):
            for host in _URL.findall(path.read_text("utf-8")):
                found.setdefault(host, set()).add(path.name)

        unexpected = {
            host: sorted(files)
            for host, files in found.items()
            if host not in ALLOWED_HOSTS
        }

        assert not unexpected, (
            f"Unrecognised outbound host(s): {unexpected}. Add it to "
            f"ALLOWED_HOSTS with a reason, or do not contact it. FR-MKT-06 "
            f"and D-01 both constrain what this application may talk to."
        )

    def test_the_relay_socket_cannot_publish(self) -> None:
        """EDDN is subscribed to, never submitted to (`FR-MKT-06`).

        A `SUB` socket has no send path, so "we never publish market data to
        EDDN" is a property of the socket type rather than of anyone
        remembering not to call `send`.
        """
        source = (SRC / "eddn" / "relay.py").read_text("utf-8")

        assert "zmq.SUB" in source
        assert "zmq.PUB" not in source
        assert ".send(" not in source
