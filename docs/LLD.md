# Low-level design

## Module map

| Module | Package | Responsibility |
| --- | --- | --- |
| Settings | `backend/core/config.py` | Environment configuration and production secret checks |
| Security | `backend/core/security.py` | Password policy, bcrypt, token digests |
| Schema | `backend/database/models.py` | SQLAlchemy models and PostgreSQL enums |
| Sessions | `backend/database/session.py` | Engine and short-lived sessions |
| Databases | `backend/database/admin.py` | Creates `idq_app`, `idq_test`, and empty `airflow` |
| Identity | `backend/services/auth_service.py` | Register, sign in, revoke, enable, disable |
| Authorization | `backend/services/authorization.py` | Dataset read/write and pipeline permission |
| Ingestion | `backend/ingestion/` | `DatasetStorage` ABC, `LocalDatasetStorage`, `S3DatasetStorage` (`boto3`), unified `resolve_storage_backend`, validators, readers, `DataSource` |
| Datasets | `backend/services/dataset_service.py` | Upload, metadata registration, listing, preview, download, sharing grants |
| Profiling | `backend/profiling/` & `backend/services/profiling_service.py` | `DataProfiler`, `compare_snapshots`, snapshot persistence, authorization |
| Quality | `backend/quality/` & `backend/services/quality_service.py` | Custom rules, `GreatExpectationsAdapter`, weighted score, run history & comparison |
| Cleaning | `backend/cleaning/` & `backend/services/cleaning_service.py` | Cleaning operations, preview, explicit approval, versioned `CLEANED` artifacts |
| Analytics | `backend/analytics/` & `backend/services/analytics_service.py` | EDA, configurable KPIs, Plotly charts, `sqlglot` AST SQL guard, Power BI exports |
| ML / Anomalies | `backend/ml/` & `backend/services/anomaly_service.py` | Z-score, MAD, IQR, Isolation Forest, volume/schema drift, time-series, run history |
| Orchestration | `backend/pipelines/`, `backend/services/pipeline_service.py`, `airflow/dags/` | Airflow REST client, isolated `/opt/idq-venv` task runner, cron dispatcher, run sync |
| Monitoring | `backend/monitoring/`, `monitoring/` | Read-only PostgreSQL/Airflow/storage Prometheus `/metrics` exporter, StatsD & Postgres exporters, Prometheus alerts, Alertmanager, Grafana provisioning |
| GenAI / RAG | `backend/ai/`, `backend/services/ai_service.py` | Token chunking, `text-embedding-3-small` embeddings, authorized pgvector retrieval, live IDQ evidence collector, grounded OpenAI/offline assistant |
| Reporting | `backend/reporting/`, `backend/services/report_service.py` | 7 report builders over persisted records, ReportLab PDF & safe UTF-8 CSV exporters, `reports` persistence, ownership isolation & RBAC revalidation |
| Health | `backend/services/health_service.py` | Live server, extension, and table status |
| UI | `frontend/app.py` and `frontend/ui/` | Renders service results |

Later AWS production phase implements S3 storage adapter without changing service callers.

## Request path

1. Streamlit keeps only the session token in `st.session_state`.
2. Every rerun resolves that token through `user_from_token`.
3. The service loads the user from PostgreSQL and rejects revoked, expired, or disabled sessions.
4. Pages call a service function with an open session and then close it.
5. Services commit their own transactions.

Streamlit session state is not the user store.

## Identity rules

- Public registration may request analyst or engineer.
- The first account is an administrator, whatever role was requested.
- Later self-registration cannot create an administrator. `scripts/create_admin.py` can.
- `ALLOW_REGISTRATION=false` closes public registration. The script bypasses that flag.
- Eight failed sign-ins for one email inside 15 minutes lock that email. The lock does not record further failures, so the window can expire.
- Unknown emails and wrong passwords return the same message. A disabled account is reported only after the password matches.
- Disabling an account revokes its open sessions.
- An administrator cannot disable their own account.

## Authorization rules

- An active administrator can read and write every dataset.
- An owner can read and write that dataset.
- A `read` grant allows read. A `write` grant allows read and write.
- A missing dataset and a forbidden dataset both return false.
- Pipeline management is allowed for an active administrator or data engineer. The pipeline page does not exist yet; the rule is already tested.

Analyst and engineer ownership rules are the same. The role difference is pipeline operation, which Phase 8 will enforce with the same function.

## Identifiers

Primary keys are UUIDs generated in the application. The system pipeline row uses a fixed UUID so migrations and tests can find it:

`11111111-1111-4111-8111-111111111111`

That row is configuration. It is not a pipeline execution and it has no schedule.

## Quality score contract

The formula is fixed in `docs/QUALITY_SCORE.md`. Phase 4 implements it. The schema already stores `quality_score`, the check counts, and `has_critical_failure` separately so a high weighted score cannot hide a critical failure.

## Orchestration contract

Airflow will pass dataset and run IDs, not dataframes. Intermediate files go to the storage backend. Application tables record business status. Airflow's own database records scheduler state. A data-quality warning is not a task failure.

## Errors

Service errors carry a stable `code` and a message safe to show. Database connection failures are logged as `database_unavailable` without the connection URL and shown as "The application database is unavailable."
