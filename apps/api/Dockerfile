# API and stage workers (trusted services). Built from the repo root: `docker compose build`.
# The parse driver runs from this image in Compose (ADR 0010), as do all services in the `full`
# profile (ADR 0006).

FROM ghcr.io/astral-sh/uv:0.13.7@sha256:96f40d3904aad8d0bd010539001d36c8e2188b981e1334471a90c4a1d93bb490 AS uv

FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PATH=/opt/venv/bin:$PATH

FROM base AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/opt/venv UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /src/apps/api
COPY apps/api/pyproject.toml apps/api/uv.lock apps/api/.python-version ./
COPY packages/schemas /src/packages/schemas
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev --no-install-project
COPY apps/api/src ./src
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev --no-editable
# Every entry point imports without the dev dependencies (a 1.2 module imported type stubs).
RUN python -c "import intake_api.app, intake_api.worker, intake_api.dbadmin, intake_api.devsetup"

FROM base AS runtime
COPY --from=build /opt/venv /opt/venv
RUN useradd --uid 10002 --no-create-home --shell /usr/sbin/nologin intake
USER 10002:10002
WORKDIR /tmp
CMD ["intake-api"]
# The commit this image was built from (compose.yaml passes it to every service built from this
# file; follow-ups 44, 331), as on the parser image. Last, so a new commit rebuilds no layer above.
ARG GIT_REVISION=unknown
LABEL org.opencontainers.image.revision=$GIT_REVISION
