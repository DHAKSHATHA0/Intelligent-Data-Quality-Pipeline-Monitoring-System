# Monitoring & Observability Architecture

Phase 9 integrates end-to-end telemetry, alerting, and dashboarding across the Intelligent Data Quality platform:

```
PostgreSQL (idq_app) ──┐
Airflow REST Health ───┼─▶ idq-metrics-exporter (:9108/metrics) ──┐
Storage Volume ────────┘                                          │
                                                                  ├─▶ Prometheus (:9090) ─▶ Grafana (:3000)
PostgreSQL Internals ────▶ postgres-exporter (:9187/metrics) ─────┤         │
Airflow StatsD (UDP 9125) ─▶ statsd-exporter (:9102/metrics) ─────┘         ▼
                                                                      Alertmanager (:9093)
```

---

## 1. Components & Pinned Services (`docker-compose.yml`)

| Service | Image / Entrypoint | Ports | Volume / Config | Role |
| --- | --- | --- | --- | --- |
| `metrics-exporter` | `idq-streamlit:latest` (`python -m backend.monitoring.exporter`) | `9108:9108` | `app_storage:/app/storage:ro` | Custom Prometheus `/metrics` & `/health` exporter |
| `statsd-exporter` | `prom/statsd-exporter:v0.28.0` | `9102:9102`, `9125/udp` (internal) | `monitoring/statsd/statsd_mapping.yml` | Translates Airflow StatsD metrics to Prometheus |
| `postgres-exporter` | `prometheuscommunity/postgres-exporter:v0.16.0` | `9187:9187` | Env `DATA_SOURCE_*` (`idq_app`) | PostgreSQL connections, DB sizes, locks, tuples |
| `prometheus` | `prom/prometheus:v2.55.1` | `9090:9090` | `prometheus_data`, `prometheus.yml`, `alerts.yml` | 15s scrape/eval engine with `15d` TSDB retention |
| `alertmanager` | `prom/alertmanager:v0.27.0` | `9093:9093` | `alertmanager_data`, `alertmanager.yml` | Alert deduplication, grouping, and routing |
| `grafana` | `grafana/grafana:11.3.0` | `3000:3000` | `grafana_data`, `monitoring/grafana/provisioning/` | Pre-provisioned Prometheus datasource & dashboards |

All services run on the shared `idq_default` bridge network with container healthchecks and `restart: unless-stopped`.

---

## 2. Custom IDQ Prometheus Exporter

Implemented in [backend/monitoring/collector.py](../backend/monitoring/collector.py) and [backend/monitoring/exporter.py](../backend/monitoring/exporter.py) (`prometheus-client==0.26.0`):

- **Read-only PostgreSQL telemetry**: Every SQL query section runs inside a PostgreSQL `SET TRANSACTION READ ONLY` transaction with per-section failure isolation (`idq_exporter_collection_errors_total{section}`) so one failed section never crashes the entire scrape.
- **No fabricated metrics or PII**: Metrics read directly from `idq_app`, `AirflowClient.health()`, and `shutil.disk_usage(STORAGE_LOCAL_PATH)`. User emails, tokens, passwords, and high-cardinality UUID labels are never emitted.
- **Exposed metric groups**:
  - **PostgreSQL & schema**: `idq_postgres_up`, `idq_pgvector_up`, `idq_postgres_expected_tables_present`, `idq_postgres_expected_tables_missing`
  - **Pipelines & tasks**: `idq_pipelines_configured{state}`, `idq_pipeline_runs_total{status}`, `idq_pipeline_runs_in_progress`, `idq_pipeline_last_success_timestamp_seconds`, `idq_pipeline_run_duration_seconds` (histogram by `status`), `idq_pipeline_task_runs_total{task_id,status}`, `idq_pipeline_task_retries_total{task_id}`
  - **Datasets, quality, cleaning, anomalies & auth**: `idq_datasets_total{file_format,status}`, `idq_dataset_bytes_total`, `idq_dataset_versions_total{kind}`, `idq_validation_runs_total{status}`, `idq_validation_critical_failures_total`, `idq_validation_checks_total{outcome}`, `idq_validation_quality_score_avg`, `idq_validation_quality_score_min`, `idq_validation_scored_datasets`, `idq_validation_quality_score_distribution`, `idq_cleaning_runs_total{status}`, `idq_cleaning_rows_modified_total`, `idq_cleaning_rows_removed_total`, `idq_anomaly_runs_total{status}`, `idq_anomalies_detected_total{severity,method}` (pre-initialized across all severity/method pairs), `idq_auth_login_attempts_total{outcome}`
  - **Airflow & storage**: `idq_airflow_up`, `idq_airflow_scheduler_up`, `idq_airflow_metadatabase_up`, `idq_storage_free_bytes`, `idq_storage_total_bytes`, `idq_storage_used_bytes`, `idq_exporter_scrape_duration_seconds`

---

## 3. Airflow StatsD & PostgreSQL Exporters

- **Airflow StatsD**: `x-airflow-common` in `docker-compose.yml` configures `AIRFLOW__METRICS__STATSD_ON=true` targeting `statsd-exporter:9125` with prefix `airflow`. [statsd/statsd_mapping.yml](statsd/statsd_mapping.yml) maps scheduler heartbeats, DAG parse timings, executor slots (`airflow_executor_open_slots`, `running_tasks`, `queued_tasks`), task starts/finishes, DAG run durations, and regex-based operator outcomes.
- **PostgreSQL Exporter**: Scrapes `postgres:5432/${POSTGRES_DB}` (`pg_up`, `pg_stat_activity_count`, `pg_database_size_bytes`, transaction/tuple stats).

---

## 4. Alert Rules & Alertmanager

[prometheus/alerts.yml](prometheus/alerts.yml) defines 10 alert rules routed to Alertmanager (`alertmanager:9093`):

| Alert Rule | Severity | `for` | Trigger Condition Summary |
| --- | --- | --- | --- |
| `IdqPostgresDown` | `critical` | `1m` | `idq_postgres_up == 0` or `postgres-exporter` target down |
| `IdqAirflowDown` | `critical` | `2m` | `idq_airflow_up == 0` |
| `IdqAirflowSchedulerUnhealthy` | `critical` | `2m` | `idq_airflow_up == 1` and `idq_airflow_scheduler_up == 0` |
| `IdqMetricsExporterDown` | `critical` | `1m` | `up{job="metrics-exporter"} == 0` |
| `IdqLowStorageSpace` | `warning` | `5m` | Storage free ratio `< 15%` |
| `IdqPipelineRunFailed` | `warning` | `1m` | `increase(idq_pipeline_runs_total{status="failed"}[15m]) > 0` |
| `IdqPipelineTaskRetrying` | `warning` | `1m` | `sum(increase(idq_pipeline_task_retries_total[15m])) > 0` |
| `IdqCriticalQualityFailure` | `critical` | `1m` | `increase(idq_validation_critical_failures_total[15m]) > 0` |
| `IdqHighSeverityAnomaliesSpike` | `warning` | `2m` | `sum(increase(idq_anomalies_detected_total{severity=~"high|critical"}[15m])) >= 5` |
| `IdqAuthFailureSpike` | `warning` | `1m` | `increase(idq_auth_login_attempts_total{outcome="failed"}[10m]) >= 10` |

[alertmanager/alertmanager.yml](alertmanager/alertmanager.yml) groups alerts by `alertname` and `severity` and routes to `idq-local-receiver`.

---

## 5. Grafana Provisioning & Dashboard

- **Datasource**: [grafana/provisioning/datasources/prometheus.yml](grafana/provisioning/datasources/prometheus.yml) auto-provisions default Prometheus datasource (`uid: prometheus`, `http://prometheus:9090`).
- **Dashboard**: [grafana/provisioning/dashboards/dashboards.yml](grafana/provisioning/dashboards/dashboards.yml) loads [grafana/provisioning/dashboards/idq_platform_overview.json](grafana/provisioning/dashboards/idq_platform_overview.json) (`IDQ Platform Overview`, 24 panels/rows across **System Health**, **Pipeline Monitoring**, **Data Quality & Cleaning**, **Anomaly Detection**, and **Infrastructure**).

---

## 6. Local Development vs. Production Configuration

- **Local development**: Credentials (`POSTGRES_USER`, `POSTGRES_PASSWORD`, `GRAFANA_ADMIN_USER`, `GRAFANA_ADMIN_PASSWORD`, `AIRFLOW_USERNAME`, `AIRFLOW_PASSWORD`) come from `.env`; monitoring UIs bind locally on `http://localhost:9090` (Prometheus), `http://localhost:9093` (Alertmanager), `http://localhost:3000` (Grafana), and `http://localhost:9108/metrics` (IDQ exporter).
- **Production requirements**:
  - Replace all local dev credentials and `SECRET_KEY` (`APP_ENV=production` rejects dev secrets).
  - Do not expose Prometheus, Alertmanager, or exporter ports publicly; place Grafana behind HTTPS/reverse proxy with SSO/strong admin credentials.
  - Replace `idq-local-receiver` in `alertmanager.yml` with approved production receivers (SMTP/Slack/PagerDuty/SNS) supplied securely outside git.
  - Use a dedicated read-only PostgreSQL monitoring role for `postgres-exporter` and `metrics-exporter`.

---

## 7. Known Verification Limitations

- Live end-to-end alert firing and resolution (`inactive → pending → firing → resolved`) were verified for `IdqPipelineRunFailed`, `IdqPipelineTaskRetrying`, `IdqCriticalQualityFailure`, `IdqHighSeverityAnomaliesSpike`, `IdqLowStorageSpace` (via an isolated 16 MB RAM `tmpfs` test), and `IdqMetricsExporterDown` (container stop/start).
- `IdqPostgresDown`, `IdqAirflowDown`, `IdqAirflowSchedulerUnhealthy`, and `IdqAuthFailureSpike` were validated via PromQL evaluation against live Prometheus and unit/integration outage tests rather than shutting down PostgreSQL/Airflow containers or triggering failed logins against `idq_app`.
- Alertmanager runs with `idq-local-receiver` only; external email/Slack/webhook delivery is not configured until deployment.
