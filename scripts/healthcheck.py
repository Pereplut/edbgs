"""The external health check.

Implements NFR-OPS-06: "An external check polls `/healthz` on a schedule and
alerts (ntfy or Discord webhook) when EDDN's last-message age exceeds 1 h,
the last EDSM poll is older than 18 h, or queue depth exceeds a threshold
(200 jobs by default, `--queue-max-depth`).
Silent staleness must not be the discovery mechanism."

**This must run outside the Compose stack** (`AS-15`): "A monitor inside the
stack cannot report that the stack is down." Put it on the host's cron, or
better on a second machine — a check that dies with the thing it watches
reports nothing at exactly the moment it matters.

It deliberately has no dependency on this project: standard library only, so
it can be copied to a machine that has never heard of `edbgs`.

    python scripts/healthcheck.py --url https://your-host/healthz \\
        --notify https://ntfy.sh/your-private-topic

Exit codes: 0 healthy, 1 degraded or stale, 2 unreachable. Cron alerts on a
non-zero exit even when `--notify` is not given, so the notification channel
is a convenience rather than the mechanism.

`OQ-10` — which channel, and who receives it — is still open. `--notify`
takes any URL that accepts a POST body, which covers ntfy and a Discord
webhook alike, so the decision does not block the check from existing.
"""

from __future__ import annotations

import argparse
import json
import ssl
import sys
import urllib.error
import urllib.request
from typing import Any

DEFAULT_EDDN_MAX_AGE = 3600.0
DEFAULT_EDSM_MAX_AGE = 18 * 3600.0
DEFAULT_WORKER_MAX_AGE = 300.0
# `NFR-OPS-06`'s third threshold. 200 is a judgement rather than a measured
# figure: an upload enqueues one job per batch, so a depth in the low tens is
# an ordinary busy evening and a depth in the hundreds means the worker is
# not keeping up or has stopped taking work. Configurable because the right
# number depends on how many pilots a squadron has.
DEFAULT_QUEUE_MAX_DEPTH = 200


def fetch(url: str, *, timeout: float, insecure: bool) -> dict[str, Any]:
    context: ssl.SSLContext | None = None
    if insecure:
        # For a local bring-up behind Caddy's self-signed internal CA. Never
        # for a real deployment: it disables the check's own transport
        # security, and the check is the thing you trust when nothing else
        # is reporting.
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE

    request = urllib.request.Request(url, headers={"User-Agent": "edbgs-healthcheck/1"})
    with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
        payload = json.loads(response.read())
    if not isinstance(payload, dict):
        raise ValueError("healthz did not return an object")
    return payload


def evaluate(
    payload: dict[str, Any],
    *,
    eddn_max_age: float,
    edsm_max_age: float,
    worker_max_age: float,
    queue_max_depth: int = DEFAULT_QUEUE_MAX_DEPTH,
) -> list[str]:
    """Return the problems found. An empty list means healthy.

    A `null` age means "never" — never connected, never polled — which for a
    long-running deployment is a problem, not a pass. That is the silent
    staleness the requirement is about.
    """
    problems: list[str] = []

    if payload.get("status") != "ok":
        failed = [
            name
            for name, check in (payload.get("checks") or {}).items()
            if isinstance(check, dict) and not check.get("ok")
        ]
        problems.append(f"status={payload.get('status')} failing={failed or 'unknown'}")

    worker_age = (payload.get("worker") or {}).get("last_heartbeat_age_seconds")
    if worker_age is None:
        problems.append("worker has never checked in")
    elif worker_age > worker_max_age:
        problems.append(f"worker last beat {_age(worker_age)} ago")

    eddn = payload.get("eddn") or {}
    eddn_age = eddn.get("last_message_age_seconds")
    # Disconnection and staleness are separate facts and are reported
    # separately: a subscriber can be disconnected seconds after its last
    # message (the container was just stopped), and reporting only the age
    # would call that healthy until an hour had passed.
    if not eddn.get("connected"):
        problems.append("EDDN is not connected to the relay")
    if eddn_age is None:
        problems.append("EDDN has never delivered a message")
    elif eddn_age > eddn_max_age:
        problems.append(f"EDDN last message {_age(eddn_age)} ago")

    edsm_age = (payload.get("edsm") or {}).get("last_poll_age_seconds")
    if edsm_age is None:
        problems.append("EDSM has never been polled")
    elif edsm_age > edsm_max_age:
        problems.append(f"EDSM last polled {_age(edsm_age)} ago")

    # `NFR-OPS-06`'s third threshold. A missing or null depth is *not* a
    # problem: an older deployment that predates the field, or a Redis the
    # endpoint could not read, is a different fault and `checks.redis` is
    # what reports it. Treating absence as a breach here would alert twice
    # for one cause and, worse, alert on a field that simply is not there.
    depth = payload.get("queue_depth")
    if isinstance(depth, int) and depth > queue_max_depth:
        problems.append(f"worker queue depth {depth} over {queue_max_depth}")

    return problems


def _age(seconds: float) -> str:
    """A readable age. `0.0 h` for a 3-second-old value helps nobody."""
    if seconds < 90:
        return f"{seconds:.0f} s"
    if seconds < 5400:
        return f"{seconds / 60:.0f} min"
    return f"{seconds / 3600:.1f} h"


def notify(url: str, message: str, *, timeout: float) -> None:
    """POST the message. Works with ntfy, a Discord webhook, or anything else.

    A failure to notify is reported but never masks the original problem:
    the exit code still says the deployment is unwell.
    """
    body = message.encode("utf-8")
    headers = {"Content-Type": "text/plain", "Title": "edbgs health"}
    if "discord.com/api/webhooks" in url:
        body = json.dumps({"content": message}).encode("utf-8")
        headers = {"Content-Type": "application/json"}

    request = urllib.request.Request(url, data=body, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout):
            pass
    except (urllib.error.URLError, TimeoutError) as exc:
        print(f"warning: could not send notification: {exc}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True, help="the deployment's /healthz URL")
    parser.add_argument("--notify", help="URL to POST an alert to (ntfy, Discord, ...)")
    parser.add_argument("--timeout", type=float, default=15.0)
    parser.add_argument("--eddn-max-age", type=float, default=DEFAULT_EDDN_MAX_AGE)
    parser.add_argument("--edsm-max-age", type=float, default=DEFAULT_EDSM_MAX_AGE)
    parser.add_argument("--worker-max-age", type=float, default=DEFAULT_WORKER_MAX_AGE)
    parser.add_argument(
        "--queue-max-depth", type=int, default=DEFAULT_QUEUE_MAX_DEPTH
    )
    parser.add_argument(
        "--insecure",
        action="store_true",
        help="skip TLS verification (local bring-up behind Caddy's internal CA only)",
    )
    parser.add_argument(
        "--quiet", action="store_true", help="print nothing when healthy"
    )
    args = parser.parse_args(argv)

    try:
        payload = fetch(args.url, timeout=args.timeout, insecure=args.insecure)
    except Exception as exc:  # noqa: BLE001 - unreachable is itself the alert
        message = f"edbgs UNREACHABLE at {args.url}: {exc}"
        print(message, file=sys.stderr)
        if args.notify:
            notify(args.notify, message, timeout=args.timeout)
        return 2

    problems = evaluate(
        payload,
        eddn_max_age=args.eddn_max_age,
        edsm_max_age=args.edsm_max_age,
        worker_max_age=args.worker_max_age,
        queue_max_depth=args.queue_max_depth,
    )

    if not problems:
        if not args.quiet:
            print("edbgs healthy")
        return 0

    message = "edbgs UNHEALTHY: " + "; ".join(problems)
    print(message, file=sys.stderr)
    if args.notify:
        notify(args.notify, message, timeout=args.timeout)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
