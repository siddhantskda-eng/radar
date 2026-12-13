# Radar: `radar serve` (scheduler, link service on 8600, web UI on 8501).
# Build: docker build -t radar .   Run: docker compose up -d (see docs/deploy.md)
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /bin/uv

WORKDIR /app

# Dependencies first, so code changes reuse this layer.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project

COPY src ./src
COPY config.example.yaml ./
RUN uv sync --locked --no-dev \
    && useradd --create-home --uid 1000 radar \
    && mkdir -p /app/data \
    && chown radar:radar /app/data

USER radar
ENV PATH="/app/.venv/bin:$PATH"

# data/ holds the database, profile, snapshots and logs: keep it on a volume.
VOLUME ["/app/data"]
EXPOSE 8501 8600

HEALTHCHECK --interval=1m --timeout=5s --start-period=30s \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8501/_stcore/health', timeout=4)"

CMD ["radar", "serve", "--host", "0.0.0.0"]
