FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY pyproject.toml README.md ./
COPY app ./app
COPY migrations ./migrations
COPY alembic.ini ./
COPY config ./config
COPY fixtures ./fixtures
COPY evals ./evals
COPY scripts ./scripts
COPY docs ./docs

RUN pip install --no-cache-dir . \
    && useradd --create-home --uid 10001 appuser \
    && mkdir -p /data /app/var \
    && chown -R appuser:appuser /app /data

USER appuser

ENV APP_ENV=demo \
    APP_HOST=0.0.0.0 \
    APP_PORT=8080 \
    DATABASE_URL=sqlite:////data/demo.sqlite3 \
    MODEL_MODE=rules \
    CLOCK_MODE=demo \
    CHANNEL_MODE=local_sink \
    EXTERNAL_CALLS_ENABLED=false \
    MAX_EXTERNAL_COST_USD_PER_DAY=0

EXPOSE 8080

CMD ["python", "-m", "app", "serve", "--host", "0.0.0.0", "--port", "8080", "--no-worker"]
