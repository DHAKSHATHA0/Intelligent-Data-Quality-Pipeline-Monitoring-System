# Dependency and Version Plan

Runtime target: **Python 3.11** (verified in `.venv` as `Python 3.11.6`, Docker base `python:3.11-slim-bookworm`).

Dependencies are added incrementally per phase and pinned only after local installation and test verification.

## 1. Phases 1–12 — Installed and Pinned

*(Phase 8 pinned `requests==2.34.2` for the Airflow REST client and deploys `apache/airflow:2.10.5-python3.11` in its own container using `/opt/idq-venv` isolation.)*

### Runtime (`requirements.txt`)
| Package | Pinned Version | Role |
| --- | --- | --- |
| `streamlit` | `1.51.0` | Web UI framework |
| `sqlalchemy` | `2.0.44` | ORM and Core SQL engine |
| `alembic` | `1.16.5` | Database schema migrations |
| `psycopg[binary]` | `3.2.13` | PostgreSQL 16 driver |
| `pgvector` | `0.4.1` | SQLAlchemy `Vector` column & HNSW support |
| `pydantic` | `2.14.4` | Settings and data validation |
| `pydantic-settings` | `2.11.0` | `.env` configuration loader |
| `bcrypt` | `4.2.1` | Password hashing |
| `python-dotenv` | `1.2.4` | Environment file loading |
| `requests` | `2.34.2` | Airflow Stable REST API v1 client |
| `prometheus-client` | `0.26.0` | Prometheus custom collector and `/metrics` WSGI exporter (Phase 9) |
| `pandas` | `2.3.3` | Tabular parsing, profiling, validation, and EDA DataFrames |
| `numpy` | `2.4.6` | Numeric stats, quartiles, and histograms |
| `scipy` | `1.17.1` | Scientific/statistical dependency of Great Expectations & scikit-learn |
| `scikit-learn` | `1.8.0` | Isolation Forest, median imputation, and RobustScaler |
| `plotly` | `6.0.1` | Interactive profiling, quality, analytics, and anomaly charts |
| `openpyxl` | `3.1.5` | Excel `.xlsx` reading and Power BI export writing |
| `charset-normalizer` | `3.5.3` | Text encoding detection for CSV/JSON |
| `great-expectations` | `1.25.0` | Ephemeral Pandas expectation adapter (`backend/quality/ge_adapter.py`) |
| `sqlglot` | `26.33.0` | PostgreSQL AST validation for read-only SQL assistant |
| `openai` | `3.60.0` | Official OpenAI SDK (`text-embedding-3-small` and grounded chat) |
| `tiktoken` | `0.14.0` | BPE token counting and chunk sizing (with offline fallback) |
| `reportlab` | `4.5.1` | Pure-Python PDF generation for Phase 11 reports (`pillow==12.3.0` compatible with Streamlit `1.51.0`) |
| `boto3` | `1.44.12` | AWS SDK for production `S3DatasetStorage` via IAM task roles (default credential chain) |

### Development (`requirements-dev.txt`)
| Package | Pinned Version | Role |
| --- | --- | --- |
| `pytest` | `8.4.2` | Unit, integration, and E2E test runner |

*(Note: `pyarrow==21.0.0` is present in `.venv` as a transitive dependency of Streamlit.)*

## 2. Planned Later-Phase Libraries

Exact patch versions will be resolved, pinned in `requirements.txt` (or container-specific requirements), and documented upon entering each phase.

| Phase | Libraries | Notes & Compatibility Strategy |
| --- | --- | --- |
| Phase 6 (Analytics) | `sqlglot` (or `sqlparse`) | AST-level read-only SQL validation (`SELECT`-only allow-list). |
| Phase 7 (ML / Anomalies) | `scikit-learn` | Isolation Forest and preprocessing utilities; pin compatible with `numpy`/`scipy`. |
| Phase 8 (Airflow) | `apache-airflow` (isolated container) | Runs in its own Airflow container/venv (`apache/airflow` image) with its own metadata DB so Airflow's strict dependency pins never conflict with Streamlit/LangChain/Pydantic. |
| Phase 9 (Monitoring) | `prometheus-client` | Exposes `/metrics` endpoint for Prometheus scraping. |
| Phase 10 (GenAI & RAG) | `openai==3.60.0`, `tiktoken==0.14.0` *(LangChain omitted)* | Installed and pinned for Phase 10 Stage 2 embeddings and token chunking; compatible with `pydantic==2.14.4` and `sqlalchemy==2.0.44`. Core platform runs without `OPENAI_API_KEY`. |
| Phase 11 (Reporting) | `reportlab==4.5.1` *(with `pillow==12.3.0`)* | Installed and pinned for pure-Python PDF generation on Windows and `python:3.11-slim-bookworm`; CSV uses Python stdlib `csv`. |
| Phase 12 (AWS Prod) | `boto3==1.44.12` | Installed and pinned for `S3DatasetStorage` under `DatasetStorage` ABC via IAM roles / default credential provider chain. |
