# syntax=docker/dockerfile:1
FROM python:3.12-slim

# Deno is the JavaScript runtime yt-dlp needs for YouTube.
ARG DENO_VERSION=2.9.8
ARG YTDLP_VERSION=2026.11.23
ARG TARGETARCH

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    DENO_INSTALL=/usr/local \
    HOME=/home/app

RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      ca-certificates \
      curl \
      ffmpeg \
      tzdata \
      unzip \
 && rm -rf /var/lib/apt/lists/*

RUN set -eux; \
    case "${TARGETARCH:-amd64}" in \
      amd64) deno_arch="x86_64" ;; \
      arm64) deno_arch="aarch64" ;; \
      *) echo "unsupported TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -fsSL --retry 3 \
      "https://github.com/denoland/deno/releases/download/v${DENO_VERSION}/deno-${deno_arch}-unknown-linux-gnu.zip" \
      -o /tmp/deno.zip; \
    unzip /tmp/deno.zip -d /usr/local/bin; \
    rm /tmp/deno.zip; \
    deno --version

RUN useradd --create-home --uid 1000 --shell /usr/sbin/nologin app \
 && mkdir -p /app /data/inbox /data/state \
 && chown -R app:app /app /data

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
# yt-dlp[default] ships the EJS challenge solver scripts; Deno (installed
# above) executes them. Without EJS some YouTube formats fail with a bot check.
RUN pip install --no-cache-dir . "yt-dlp[default]==${YTDLP_VERSION}"

# streamrip pins Pillow<11, which conflicts with the card renderer's
# Pillow>=11. Keep the optional provider in its own venv; the bot calls the
# `rip` entry point as a subprocess.
RUN python -m venv /opt/streamrip \
 && /opt/streamrip/bin/pip install --no-cache-dir --disable-pip-version-check \
      streamrip==2.1.0 \
 && ln -s /opt/streamrip/bin/rip /usr/local/bin/rip

COPY FONTS ./FONTS

USER app

EXPOSE 8080

ENTRYPOINT ["python", "-m", "spotify_bot"]
CMD ["run"]
