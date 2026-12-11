FROM apache/airflow:2.10.5-python3.11

USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends libpq5 \
    && rm -rf /var/lib/apt/lists/*

# Isolated virtualenv for IDQ domain services so Airflow's internal pins never conflict
# with SQLAlchemy 2.0 / Pydantic 2.14 / Scikit-learn / Great Expectations.
RUN python -m venv /opt/idq-venv

COPY requirements.txt /tmp/idq-requirements.txt
RUN /opt/idq-venv/bin/pip install --no-cache-dir --upgrade pip \
    && /opt/idq-venv/bin/pip install --no-cache-dir -r /tmp/idq-requirements.txt \
    && rm -f /tmp/idq-requirements.txt

WORKDIR /app
COPY alembic.ini /app/alembic.ini
COPY alembic /app/alembic
COPY backend /app/backend
COPY scripts /app/scripts
COPY airflow/dags /opt/airflow/dags

RUN mkdir -p /app/storage/raw /app/storage/processed \
    && chown -R airflow:root /app /opt/idq-venv /opt/airflow/dags

USER airflow
ENV PYTHONPATH=/app \
    IDQ_PYTHON_BIN=/opt/idq-venv/bin/python \
    IDQ_WORKDIR=/app

