# Stage 1: Build our patched dotdot Rust binary (120s buffer, silent keepalive, self-healing daily side chat)
FROM rust:1.88-slim-bookworm AS builder
RUN apt-get update && apt-get install -y --no-install-recommends pkg-config libssl-dev ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY dotdot/ /src/
RUN cargo build --release --locked

# Stage 2: Hardened non-root production runtime (~120 MB, zero Chrome/PipeWire/Bluetooth/USB required)
FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl git tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && useradd -u 1000 -m -s /bin/bash musebridge

WORKDIR /app

# Install Meta muse-gadget-sdk (used for daily side chat creation & status checks)
RUN pip install --no-cache-dir \
      "git+https://github.com/facebookincubator/muse-gadget-sdk@main#subdirectory=linux"

# Copy compiled dotdot binary and bridge scripts
COPY --from=builder /src/target/release/dotdot /usr/local/bin/dotdot
COPY ensure_daily_sidechat.py /app/ensure_daily_sidechat.py
COPY docker-bridge/bridge_web.py /app/bridge_web.py
COPY docker-bridge/entrypoint.sh /app/entrypoint.sh
RUN chmod +x /usr/local/bin/dotdot /app/ensure_daily_sidechat.py /app/bridge_web.py /app/entrypoint.sh \
    && mkdir -p /app/data /app/backups /app/certs \
    && chown -R 1000:1000 /app

USER 1000:1000

VOLUME ["/app/data", "/app/backups", "/app/certs"]
EXPOSE 8765 8766

ENV DOTDOT_DATA_DIR=/app/data \
    DOTDOT_BACKUP_DIR=/app/backups \
    DOTDOT_WEB_PORT=8766 \
    DOTDOT_WS_PORT=8765 \
    MUSEGADGET_STATE_DIR=/app/data/musegadget \
    DOTDOT_CONFIG=/app/data/config.local.toml \
    DOTDOT_DAILY_SIDECHAT_SCRIPT=/app/ensure_daily_sidechat.py \
    DOTDOT_DAILY_SIDECHAT_PYTHON=/usr/local/bin/python3 \
    FLASHER_URL=http://muse-flasher:8767 \
    HOME=/app/data

ENTRYPOINT ["/app/entrypoint.sh"]
