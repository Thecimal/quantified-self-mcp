# Dockerfile for quantified-self-mcp (https://github.com/Thecimal/quantified-self-mcp)
#
# This server is Python-only (FastMCP) — there is no server.js / Node.js
# entrypoint anywhere in this repo. Building from an explicit Python base
# image here, instead of relying on Glama's generic buildpack, guarantees
# `python` and `pip` are actually present in the image and that the
# platform launches `python server.py` (not a Node.js fallback).
#
# Build:
#   docker build -t quantified-self-mcp .
# Run (stdio MCP server):
#   docker run -i --rm -v "$PWD/data:/data" quantified-self-mcp

FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/uv

ENV PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

# Install locked runtime dependencies first so this layer is cached across source edits.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# Application source. init_db.py and sample_data are included so the
# server can be seeded with example data inside the container.
# import_adapters.py is required by init_db.py (it's not optional glue —
# init_db.py imports from it directly) for any --source, not just
# apple-health, so it has to ship alongside the other three .py files.
COPY server.py init_db.py logic.py metric_registry.py analytics.py evidence.py import_adapters.py data_health.py doctor.py errors.py ingest.py privacy.py schemas.py source_coverage.py telemetry.py http_auth.py ./
COPY tools ./tools
COPY db ./db
COPY qs_evidence ./qs_evidence
COPY integrations ./integrations
COPY sample_data ./sample_data

RUN mkdir -p /data

# health.db lives here by default (see server.py). Point it at Glama's
# persistent volume mount (/data) so a redeploy doesn't wipe your data;
# override with your own path if you're not on Glama.
ENV HEALTH_DB_PATH=/data/health.db

# Talks to its client over stdio — Glama (and Claude Desktop) wrap stdio
# servers automatically, so the container just needs to run the process.
ENTRYPOINT ["python", "server.py"]
