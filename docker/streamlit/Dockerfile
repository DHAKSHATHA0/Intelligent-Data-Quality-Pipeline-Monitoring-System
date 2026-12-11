FROM python:3.11-slim-bookworm AS builder

WORKDIR /build

ENV PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

RUN python -m venv /opt/idq-venv
COPY requirements.txt .
RUN /opt/idq-venv/bin/pip install --upgrade pip \
    && /opt/idq-venv/bin/pip install -r requirements.txt

FROM python:3.11-slim-bookworm AS runtime

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    PATH="/opt/idq-venv/bin:$PATH"

RUN apt-get update \
    && apt-get install -y --no-install-recommends libpq5 \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --uid 50000 --gid 0 --home-dir /app --shell /sbin/nologin idq

COPY --from=builder /opt/idq-venv /opt/idq-venv
COPY alembic.ini .
COPY alembic ./alembic
COPY backend ./backend
COPY frontend ./frontend
COPY scripts ./scripts
COPY .streamlit ./.streamlit

RUN mkdir -p /app/storage/raw /app/storage/processed /app/storage/reports \
    && chown -R 50000:0 /app \
    && chmod -R g+rwX /app/storage

USER idq

EXPOSE 8501

STOPSIGNAL SIGTERM

CMD ["sh", "-c", "python scripts/migrate.py && streamlit run frontend/app.py --server.address=0.0.0.0 --server.port=8501 --server.headless=true"]
