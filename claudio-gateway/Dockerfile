# claudio-gateway runs on its own: it needs no Claudio web UI and no Clams.
# Build from the repository root:
#   docker build -f claudio-gateway/Dockerfile -t claudio-gateway .
FROM python:3.12-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Only the gateway's own sources are copied, which is the point: this image has
# nothing from claudio-backend, claudio-frontend or Clams in it.
COPY claudio-gateway/pyproject.toml claudio-gateway/README.md ./claudio-gateway/
COPY claudio-gateway/src ./claudio-gateway/src

RUN pip install ./claudio-gateway

# Unprivileged runtime user; the store and the Telegram offset live on volumes.
RUN useradd --create-home --uid 10001 gateway \
 && mkdir -p /var/lib/claudio-gateway \
 && chown -R gateway:gateway /var/lib/claudio-gateway
USER gateway

ENV CLAUDIO_GATEWAY_DATA_DIR=/var/lib/claudio-gateway \
    CLAUDIO_GATEWAY_CONFIG=/etc/claudio-gateway/gateway.toml

VOLUME ["/var/lib/claudio-gateway"]
EXPOSE 8081

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python3 -m claudio_gateway.main --healthcheck --config "$CLAUDIO_GATEWAY_CONFIG" || exit 1

ENTRYPOINT ["python3", "-m", "claudio_gateway"]
CMD ["--config", "/etc/claudio-gateway/gateway.toml", "--status-port", "8081"]
