# Single image for all three application processes (web, worker, eddn).
# docker-compose.yml selects the process via `command:` per service — see
# NFR-OPS-01 / D-06 (three processes, one deployable image).

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Dependencies first for better layer caching.
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir .

COPY alembic.ini ./alembic.ini
COPY migrations ./migrations
# Jinja templates and the stylesheet live at the repo root (CLAUDE.md
# "Layout") rather than inside the package, so they are copied rather
# than installed. WORKDIR is /app, which is where the app looks first.
COPY templates ./templates
COPY static ./static

RUN useradd --create-home --uid 1000 edbgs \
    && chown -R edbgs:edbgs /app
USER edbgs

# No EXPOSE: application containers publish no ports (NFR-OPS-05). Caddy
# alone binds a host port; it reaches `web` over the internal Compose
# network on the port uvicorn listens on below.

# --proxy-headers so the app sees the scheme and client address the proxy
# saw, not the internal hop (see docker-compose.yml for why that is safe).
CMD ["uvicorn", "edbgs.main:app", "--host", "0.0.0.0", "--port", "8000", \n     "--proxy-headers", "--forwarded-allow-ips", "*"]
