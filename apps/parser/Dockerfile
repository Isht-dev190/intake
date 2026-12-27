# The untrusted parser (ADR 0010). Built from the repo root: `docker compose build parser`.
# Base images are pinned by digest; Dependabot's docker ecosystem proposes updates.

FROM ghcr.io/astral-sh/uv:0.13.7@sha256:96f40d3904aad8d0bd010539001d36c8e2188b981e1334471a90c4a1d93bb490 AS uv

FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS base
# Tesseract (Apache-2.0) for OCR, Indonesian and English data (follow-up 144). No compilers in
# the runtime image. /opt/tessdata-images is the same data without the orientation model
# (osd.traineddata): image inputs run with it, so Docling skips Tesseract's orientation guess
# (child.py, IMAGE_TESSDATA). The build fails if any linked file is missing.
RUN apt-get update \
 && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng tesseract-ocr-ind \
 && rm -rf /var/lib/apt/lists/* \
 && mkdir /opt/tessdata-images \
 && for name in eng.traineddata ind.traineddata configs tessconfigs; do \
      test -e "/usr/share/tesseract-ocr/5/tessdata/$name" \
      && ln -s "/usr/share/tesseract-ocr/5/tessdata/$name" "/opt/tessdata-images/$name" || exit 1; \
    done
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH=/opt/venv/bin:$PATH \
    # The parser has no network at run time: every model is baked in below.
    HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1 \
    INTAKE_PARSER_MODELS=/opt/models \
    OMP_NUM_THREADS=2 \
    # Cleanup kills processes and empties /tmp: the supervisor refuses to run without this.
    INTAKE_PARSER_SANDBOX=1

FROM base AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/opt/venv UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /src
COPY apps/parser/pyproject.toml apps/parser/uv.lock apps/parser/.python-version ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev --no-install-project
# Models: fetched once, at build time, from their published sources. Before the source COPY, with
# only the fetch script (it imports nothing from the package, only Docling, installed above), so a
# change to the rest of the parser's source reuses this layer and downloads nothing (follow-up
# 121). A change to the lock file or to models.py still fetches again, as it should.
COPY apps/parser/src/intake_parser/models.py /build/fetch_models.py
RUN HF_HUB_OFFLINE=0 TRANSFORMERS_OFFLINE=0 python /build/fetch_models.py /opt/models
# The models must be exactly the committed ones (review 1.4, M9). After a Docling upgrade, copy
# the new manifest out of the build (`/opt/models/MANIFEST.sha256`) and review the change.
COPY apps/parser/models.sha256 /src/models.sha256
RUN cmp /src/models.sha256 /opt/models/MANIFEST.sha256 \
 || { diff /src/models.sha256 /opt/models/MANIFEST.sha256; exit 1; }
COPY apps/parser/src ./src
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev --no-editable

FROM base AS runtime
COPY --from=build /opt/venv /opt/venv
COPY --from=build /opt/models /opt/models
# Two user IDs (ADR 0010, amended 2026-12-24). The supervisor runs as root, but Compose and CI
# drop every capability except SETUID, SETGID and KILL (Docker gives none to a non-root user, and
# the supervisor needs those to start children as another user and to kill what they leave). It
# refuses to start with any other capability. Each child runs as parse-child (10010, below), with
# no capabilities; nothing in the image is writable by either.
RUN groupadd --gid 10010 parse-child \
 && useradd --uid 10010 --gid 10010 --no-create-home --shell /usr/sbin/nologin parse-child
USER 0:0
WORKDIR /tmp
EXPOSE 8080
# -I: the supervisor is root, and /tmp (its working directory, writable by children) must never be
# on its import path; -B: nothing writes bytecode.
ENTRYPOINT ["python", "-I", "-B", "-m", "intake_parser.supervisor"]
# The commit this image was built from (compose.yaml passes it; follow-up 44). Last, so a new
# commit rebuilds no layer above.
ARG GIT_REVISION=unknown
LABEL org.opencontainers.image.revision=$GIT_REVISION

# Test image: the runtime plus pytest and the tests, run with the same restrictions in CI.
FROM runtime AS test
USER root
COPY --from=uv /uv /usr/local/bin/uv
COPY apps/parser/pyproject.toml apps/parser/uv.lock /src/
# This layer sits on the runtime's, so every source change reruns it; the cache mount (BuildKit's,
# shared with the build stage) keeps the dev wheels, so only the first build, a lock change or a
# pruned builder cache downloads them (follow-up 321). Copy mode: the cache is another filesystem.
RUN --mount=type=cache,target=/root/.cache/uv cd /src \
 && UV_PROJECT_ENVIRONMENT=/opt/venv UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    uv sync --frozen --inexact --only-group dev --no-install-project \
 && rm /usr/local/bin/uv
COPY apps/parser/tests /opt/tests
# For the type check in CI (`--entrypoint python ... -m mypy`), against the installed packages.
COPY apps/parser/src /src/src
WORKDIR /src
# Root with only SETUID, SETGID and KILL, as in production (see the runtime stage).
USER 0:0
ENTRYPOINT ["python", "-m", "pytest", "-p", "no:cacheprovider", "/opt/tests"]
