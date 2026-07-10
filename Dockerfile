FROM python:3.12-slim AS base

RUN groupadd -r govee && useradd -r -g govee -d /app govee

WORKDIR /app

COPY pyproject.toml .
COPY src/ src/
COPY assets/ assets/

RUN pip install --no-cache-dir .

RUN mkdir -p /data && chown govee:govee /data
VOLUME /data

USER govee

ENV GOVEE_CACHE_DIR=/data

EXPOSE 8056

ENTRYPOINT ["python", "-m", "govee2mqtt"]
