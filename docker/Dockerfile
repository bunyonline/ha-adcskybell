FROM ghcr.io/alexxit/go2rtc:latest AS go2rtc

FROM debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    SKYBELL_STATE_FILE=/data/state.json

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    python3 \
    python3-gi \
    gir1.2-gstreamer-1.0 \
    gstreamer1.0-tools \
    gstreamer1.0-plugins-base \
    gstreamer1.0-plugins-good \
    gstreamer1.0-plugins-bad \
    gstreamer1.0-libav \
    ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY --from=go2rtc /usr/local/bin/go2rtc /usr/local/bin/go2rtc

WORKDIR /app
COPY pyproject.toml ./
COPY skybell ./skybell
COPY docker/go2rtc.yaml /config/go2rtc.yaml
COPY docker/entrypoint.sh /app/docker/entrypoint.sh

RUN chmod +x /app/docker/entrypoint.sh && mkdir -p /data

ENTRYPOINT ["/app/docker/entrypoint.sh"]
