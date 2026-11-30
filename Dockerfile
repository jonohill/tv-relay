FROM python:3.12-slim AS base

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg procps \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_DEV=1

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-install-project

COPY tv_relay ./tv_relay
RUN uv sync --locked

ENV PATH="/app/.venv/bin:$PATH"

# Runs the suite against the ffmpeg that ships, which can behave differently
# from a developer's.
FROM base AS test
ENV UV_NO_DEV=false
RUN uv sync --locked
COPY channels.example.toml ./
COPY tests ./tests
RUN pytest -q

FROM base

RUN useradd --system --home-dir /app relay \
    && mkdir -p /config /data \
    && chown relay /data
USER relay

ENV TV_RELAY_CHANNELS_FILE=/config/channels.toml \
    TV_RELAY_SEGMENT_DIR=/data/segments

EXPOSE 8000

# Single process only: sessions and channel state live in memory.
CMD ["uvicorn", "tv_relay.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
