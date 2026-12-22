FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DESK_DATA_DIR=/app/data \
    DESK_REPORT_DIR=/app/reports \
    DESK_BIND_HOST=0.0.0.0 \
    DESK_SCHEDULE_AT=06:00 \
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

# Read-only dashboard + daily UTC scheduler (public data, simulated paper trading only).
# First start runs one pipeline pass with the Rule baseline and optional ML comparison so the
# dashboard has both families; later runs schedule at 06:00 UTC. Use `desk serve --run-now`
# as a custom command to run the rule-only baseline.
CMD ["sh", "-c", "exec desk serve --run-now --include-ml"]
