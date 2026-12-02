FROM ghcr.io/astral-sh/uv:0.13.5 AS uv
FROM python:3.13.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SESSION_COOKIE_SECURE=true

WORKDIR /app
COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --frozen --no-dev --no-install-project --no-cache \
    && useradd --system --uid 10001 storefront \
    && install -d -o storefront /app/logs

COPY app.py alembic.ini ./
COPY domains ./domains
COPY catalog ./catalog
COPY migrations ./migrations
COPY templates ./templates
COPY --chown=storefront static ./static
COPY scripts/database.py ./scripts/database.py

USER storefront
EXPOSE 8080

# Migrations run separately before deployment. A container may restart at any time.
CMD ["sh", "-ec", ".venv/bin/python -m scripts.database check; exec .venv/bin/gunicorn --workers 1 --threads 2 --timeout 60 --bind 0.0.0.0:8080 app:app"]
