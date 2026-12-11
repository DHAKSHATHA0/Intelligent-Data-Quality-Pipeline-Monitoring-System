# Intelligent Data Quality & Pipeline Monitoring System (IDQ)

An end-to-end, database-backed data quality, cleaning, exploratory analytics, anomaly detection, workflow orchestration, observability, GenAI RAG assistant, and reporting platform built for auditable analytical workflows.

## Architecture Overview

- **Presentation (`frontend/`)**: Streamlit application (`1.51.0`) with role-aware navigation, interactive Plotly visualizations, SQL assistant, AI chat/knowledge base UI, and reporting downloads.
- **Domain Services (`backend/services/`, `backend/reporting/`)**: Transaction-owning Python services returning detached frozen dataclasses with strict RBAC (`admin`, `data_engineer`, `data_analyst`), dataset sharing grants, and private ownership isolation for AI conversations and reports.
- **Storage (`backend/ingestion/storage.py`)**: Swappable `DatasetStorage` abstraction supporting `LocalDatasetStorage` (local/Docker development) and `S3DatasetStorage` (`boto3` with IAM task roles, server-side encryption, prefix isolation, and no silent overwrites).
- **Persistence (`backend/database/`)**: PostgreSQL 16 + `pgvector` managed via SQLAlchemy 2.0 and Alembic migrations (`idq_app` / `idq_test` plus isolated `airflow` metadata database).
- **Orchestration (`airflow/`, `backend/pipelines/`)**: Apache Airflow `2.10.5` (`LocalExecutor`) running `data_quality_pipeline` and `pipeline_schedule_dispatcher` inside an isolated `/opt/idq-venv`.
- **Observability (`backend/monitoring/`, `monitoring/`)**: Custom Prometheus `/metrics` & `/health` / `/ready` exporter, `statsd-exporter`, `postgres-exporter`, 10 Prometheus alert rules, Alertmanager, and a 24-panel Grafana dashboard.
- **GenAI Assistant (`backend/ai/`)**: Token chunking (`tiktoken`), `text-embedding-3-small` pgvector HNSW retrieval, bounded live SQL evidence collection, prompt-injection hardening, and deterministic offline fallback when `OPENAI_API_KEY` is unset.
- **Reporting (`backend/reporting/`)**: Seven verified PDF (`reportlab`) and formula-safe UTF-8 CSV report builders (`dataset_profiling`, `data_quality`, `data_cleaning`, `business_analytics`, `anomaly_detection`, `pipeline_execution`, `comprehensive_dataset`).

## Technology Stack

- **Language & Core**: Python 3.11, Pydantic 2.14, SQLAlchemy 2.0, Alembic
- **Database**: PostgreSQL 16 with `pgvector`
- **Processing & ML**: Pandas, NumPy, SciPy, Scikit-Learn, Great Expectations, SQLGlot
- **UI & Visualization**: Streamlit, Plotly, ReportLab, OpenPyXL
- **Orchestration & Monitoring**: Apache Airflow 2.10.5, Prometheus, Alertmanager, Grafana, StatsD
- **Cloud & AI**: AWS SDK (`boto3`), OpenAI SDK (`openai`), `tiktoken`, Terraform (`infra/terraform/`)

## Local Setup (Virtual Environment)

1. Create and activate Python 3.11 `.venv` and install pinned dependencies:
   ```bash
   python -m venv .venv
   pip install -r requirements.txt -r requirements-dev.txt
   ```
2. Copy `.env.example` to `.env` and adjust local values if needed:
   ```bash
   cp .env.example .env
   ```
3. Start PostgreSQL (`idq-postgres`) or the full local stack with Docker Compose (below), then run migrations and start Streamlit:
   ```bash
   python scripts/migrate.py
   streamlit run frontend/app.py
   ```

## Docker Compose Stack (Local Development)

Launch all 10 containerized services (`postgres`, `airflow-webserver`, `airflow-scheduler`, `streamlit`, `metrics-exporter`, `statsd-exporter`, `postgres-exporter`, `prometheus`, `alertmanager`, `grafana`):

```bash
docker compose up -d --build
```

- **Streamlit UI**: `http://localhost:8501`
- **Airflow Webserver**: `http://localhost:8080`
- **Prometheus Metrics Exporter**: `http://localhost:9108/metrics` (`/health`, `/ready`)
- **Prometheus**: `http://localhost:9090`
- **Alertmanager**: `http://localhost:9093`
- **Grafana**: `http://localhost:3000`

*(Never run `docker compose down -v` if you want to preserve PostgreSQL data and stored datasets.)*

## Environment Variables

All runtime settings are centralized in [backend/core/config.py](backend/core/config.py) and documented in [.env.example](.env.example).

| Variable Group | Key Variables | Notes |
| --- | --- | --- |
| Environment & Security | `APP_ENV`, `SECRET_KEY`, `PASSWORD_ROUNDS`, `ALLOW_REGISTRATION` | Production startup rejects `dev-only-change-me` and `<32`-char `SECRET_KEY`. |
| Database & Pooling | `DATABASE_URL`, `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `DB_POOL_TIMEOUT_SECONDS`, `DB_POOL_RECYCLE_SECONDS`, `DB_CONNECT_TIMEOUT_SECONDS` | Production rejects `idq_dev_password`. |
| Storage | `STORAGE_BACKEND` (`local`/`s3`), `STORAGE_LOCAL_PATH`, `AWS_REGION`, `S3_BUCKET_NAME`, `S3_DATASET_PREFIX`, `S3_REPORT_PREFIX`, `S3_KMS_KEY_ID` | S3 requires `AWS_REGION` and `S3_BUCKET_NAME`; ECS relies on IAM task roles instead of static keys. |
| Airflow | `AIRFLOW_BASE_URL`, `AIRFLOW_USERNAME`, `AIRFLOW_PASSWORD`, `AIRFLOW_DAG_ID`, `AIRFLOW_REQUEST_TIMEOUT_SECONDS` | Production requires a non-default `AIRFLOW_PASSWORD`. |
| GenAI (Optional) | `OPENAI_API_KEY`, `OPENAI_CHAT_MODEL`, `OPENAI_EMBEDDING_MODEL`, `OPENAI_REQUEST_TIMEOUT_SECONDS` | Core platform and offline evidence assistant operate without `OPENAI_API_KEY`. |

## Running Tests

Integration and E2E tests execute against PostgreSQL `idq_test` (never `idq_app`), while S3 storage tests use an in-memory fake `boto3` client without requiring AWS credentials:

```bash
pytest -v
pip check
```

## AWS Production Architecture

Production Infrastructure as Code lives in [infra/terraform/](infra/terraform/) and is detailed in [docs/AWS_DEPLOYMENT.md](docs/AWS_DEPLOYMENT.md):
- **Networking**: VPC with public subnets (ALB), private app subnets (ECS Fargate + S3 Gateway VPC endpoint + optional NAT Gateway), and isolated private DB subnets (RDS).
- **Compute**: Amazon ECS Fargate cluster running hardened non-root containers (`streamlit`, `metrics-exporter`, and dedicated `airflow-webserver` / `airflow-scheduler` tasks) pulled from encrypted ECR repositories.
- **Database**: Private Amazon RDS PostgreSQL 16 instance with storage encryption, forced SSL, Secrets Manager master-password management, and `pgvector` support.
- **Object Storage**: Private Amazon S3 bucket (`datasets/` and `reports/` prefixes) with Public Access Block, versioning, SSE-AES256/KMS encryption, TLS-only bucket policy, and expiration lifecycle rules.
- **Secrets & Logs**: AWS Secrets Manager references (no hardcoded credentials) and CloudWatch Log Groups + alarms.

## Screenshots

*(Reserved for future UI, Grafana, and Airflow screenshots in `docs/screenshots/`: no fabricated screenshots are committed.)*
