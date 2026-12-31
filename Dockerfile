ARG PYTHON_IMAGE=python:3.14-slim

# ── builder: the runtime dependency set, installed FROM poetry.lock (what luxaudit scans is what ships)
FROM ${PYTHON_IMAGE} AS builder
ARG POETRY_VERSION=2.4.3
RUN pip install --no-cache-dir "poetry==${POETRY_VERSION}"
ENV POETRY_NO_INTERACTION=1 \
    POETRY_VIRTUALENVS_IN_PROJECT=true \
    POETRY_CACHE_DIR=/tmp/poetry-cache
WORKDIR /app
COPY pyproject.toml poetry.lock README.md VERSION ./
RUN poetry install --only main --no-root && rm -rf "$POETRY_CACHE_DIR"
COPY app/ app/
RUN pip --python /app/.venv/bin/python install --no-cache-dir --no-deps .

# ── builder-dev: + the dev extras (pytest, pytest-asyncio, pytest-aiohttp, pytest-xdist, coverage), from the same lock
FROM builder AS builder-dev
RUN poetry install --only main --extras dev --no-root && rm -rf "$POETRY_CACHE_DIR"

# ── production: lean runtime
FROM ${PYTHON_IMAGE} AS production
# The base image's OS packages, upgraded to their current security fixes. The image block passes
# today's UTC date, so the build cache serves this layer for at most a day.
ARG OS_UPGRADE_DATE
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*

RUN groupadd -r govee && useradd -r -g govee -d /app govee

WORKDIR /app

COPY --from=builder /app/.venv /app/.venv
# The app never runs pip, and pip vendors its own urllib3 and msgpack, which no upgrade reaches:
# pip is uninstalled from the venv and the system Python (only ensurepip's bundled wheel, which
# nothing imports, stays in the base image).
RUN /app/.venv/bin/python -m pip uninstall -y pip && python -m pip uninstall -y pip
COPY assets/ assets/
COPY scripts/healthcheck.py scripts/healthcheck.py
ENV PATH="/app/.venv/bin:$PATH"

RUN mkdir -p /data && chown govee:govee /data
VOLUME /data

# Bytecode is compiled here because the runtime user cannot write __pycache__.
RUN python -m compileall -q -j 0 $(python -c 'import sysconfig; p = sysconfig.get_paths(); print(p["stdlib"], p["purelib"])') || true; python -m compileall -q -j 0 /app

USER govee

ENV GOVEE_CACHE_DIR=/data

EXPOSE 8056

# The daemon touches /tmp/alive every 15 s while its web API answers (app/health/heartbeat.py).
HEALTHCHECK --interval=30s --timeout=10s --start-period=120s --retries=3 \
    CMD ["python", "-I", "-S", "/app/scripts/healthcheck.py", "alive", "/tmp/alive", "60"]

ENTRYPOINT ["python", "-m", "app.main"]

# OCI provenance (repo.oci_image_labels): the release passes these; a local build reads "unknown".
# Last in the stage: the commit and time change at every build, and each step below them runs again.
ARG BUILD_VERSION=unknown
ARG BUILD_COMMIT=unknown
ARG BUILD_TIMESTAMP=unknown
LABEL org.opencontainers.image.version=$BUILD_VERSION \
      org.opencontainers.image.revision=$BUILD_COMMIT \
      org.opencontainers.image.created=$BUILD_TIMESTAMP \
      org.opencontainers.image.source="https://github.com/luxardolabs/govee2mqtt-py"

# ── test: what `make test` builds (luxarch --emit test-block). Never deployed.
FROM production AS test
COPY --from=builder-dev /app/.venv /app/.venv
# The dev venv brings pip back; the suite runs without it, as the shipped runtime does.
USER root
RUN /app/.venv/bin/python -m pip uninstall -y pip
USER govee
COPY tests/ tests/
ENTRYPOINT []
