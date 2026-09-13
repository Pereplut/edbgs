"""Static parse of `docker-compose.yml` asserting NFR-OPS-05 / D-16.

"A reverse proxy (Caddy) terminates TLS and is the only container publishing
a port ... No application port is reachable from outside the host"
(NFR-OPS-05). Phase 0 acceptance (06-PLAN.md): "Caddy is the only container
publishing a port; `docker compose ps` shows no host binding on `web`,
`postgres` or `redis`."

This is a YAML parse, not a running-Docker check, so it needs no services
and belongs in the fast tier.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
COMPOSE_PATH = REPO_ROOT / "docker-compose.yml"

PORT_PUBLISHING_SERVICE = "proxy"
NO_PORT_SERVICES = {"web", "worker", "eddn", "postgres", "redis"}
ALL_EXPECTED_SERVICES = NO_PORT_SERVICES | {PORT_PUBLISHING_SERVICE}


def _load_compose() -> dict[str, Any]:
    assert COMPOSE_PATH.exists(), (
        f"{COMPOSE_PATH} not found - docker-compose.yml (owned by the "
        "app-skeleton work) has not been created yet"
    )

    try:
        import yaml
    except ImportError:
        pytest.skip(
            "PyYAML not installed; add `pyyaml` as a dev dependency to run "
            "this NFR-OPS-05 test"
        )

    with COMPOSE_PATH.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)

    assert isinstance(data, dict), f"{COMPOSE_PATH} did not parse to a YAML mapping"
    return data


def _service_ports(service: dict[str, Any]) -> list[Any]:
    ports = service.get("ports")
    return ports if isinstance(ports, list) else []


def test_compose_declares_all_phase_0_services() -> None:
    compose = _load_compose()
    services = compose.get("services")
    assert isinstance(services, dict) and services, (
        f"{COMPOSE_PATH} has no `services` mapping"
    )

    missing = ALL_EXPECTED_SERVICES - services.keys()
    assert not missing, f"docker-compose.yml is missing expected services: {sorted(missing)}"


def test_only_proxy_publishes_a_host_port() -> None:
    compose = _load_compose()
    services = compose["services"]

    missing = ALL_EXPECTED_SERVICES - services.keys()
    assert not missing, f"docker-compose.yml is missing expected services: {sorted(missing)}"

    proxy_ports = _service_ports(services[PORT_PUBLISHING_SERVICE])
    assert proxy_ports, (
        "`proxy` declares no `ports:` binding, but it must be the only "
        "container publishing a port (NFR-OPS-05)"
    )

    for name in sorted(NO_PORT_SERVICES):
        ports = _service_ports(services[name])
        assert not ports, (
            f"service `{name}` declares host port binding(s) {ports!r}; only "
            "`proxy` may publish a port (NFR-OPS-05: 'Caddy is the only "
            "container publishing a port')"
        )
