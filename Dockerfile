# Pull the base image from Google's Docker Hub mirror. Anonymous Docker Hub pulls are
# rate-limited and return HTTP 429 during Coolify rebuilds; cached mirror pulls do not
# count against that limit. See "Docker Hub rate limit and the base image" in
# docs/DEPLOYMENT.md.
FROM mirror.gcr.io/library/python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DESK_DATA_DIR=/app/data \
    DESK_REPORT_DIR=/app/reports \
    DESK_BIND_HOST=0.0.0.0 \
    DESK_SCHEDULE_AT= \
    PORT=8000

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir . \
    && mkdir -p /app/data /app/reports

VOLUME ["/app/data", "/app/reports"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('PORT', '8000') + '/healthz', timeout=4)"

# Paper-trading agent dashboard + continuous paper loop (public data, simulated trading only).
# The serve command starts the dashboard and runs a paper cycle loop. Each cycle fetches a short
# fresh window of public candles, refreshes strategy signals, and trades with the risk policy.
CMD ["sh", "-c", "exec desk serve --include-ml --paper-interval 300 --paper-refresh-days 3"]
