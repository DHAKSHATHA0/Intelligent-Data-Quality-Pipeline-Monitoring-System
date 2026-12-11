# Apache Airflow Orchestration Design

## 1. Architecture & Executor

- **Airflow Image**: `apache/airflow:2.10.5-python3.11` ([docker/airflow/Dockerfile](file:///c:/Users/DHAKSHATHA%20SELVARAJ/OneDrive/Desktop/project/docker/airflow/Dockerfile)).
- **Executor**: `LocalExecutor` running `airflow-webserver` (`:8080`) and `airflow-scheduler` containers.
- **Metadata Isolation**: Airflow metadata is stored in the dedicated `airflow` database (`postgresql+psycopg2://.../airflow`), strictly separated from the application business database `idq_app`.
- **Dependency Isolation**: Application services run inside `/opt/idq-venv` inside the Airflow image so Airflow's internal pins (`SQLAlchemy 1.4`) never conflict with `backend/`'s `SQLAlchemy 2.0`, `Pydantic 2.14`, `Scikit-learn 1.8`, or `Great Expectations 1.25`.
- **Storage**: `app_storage` Docker volume is shared at `/app/storage` across `streamlit`, `airflow-webserver`, and `airflow-scheduler`. DataFrames never flow through Airflow XCom; tasks pass UUIDs and compact metadata (`<= 4 KB`).

## 2. DAGs

### `data_quality_pipeline`
`validate_dataset_reference` -> `profile_dataset` -> `validate_dataset` -> `clean_dataset` -> `run_analytics` -> `detect_anomalies` -> `finalize_pipeline_run`

- Each task calls `backend.pipelines.task_runner` via `/opt/idq-venv/bin/python`.
- Disabled stages record `TaskStatus.SKIPPED`.
- When `clean_dataset` produces a cleaned `DatasetVersion`, its `version_id` is passed via compact XCom to downstream analytics and anomaly stages.
- `finalize_pipeline_run` uses `TriggerRule.ALL_DONE` to reconcile `PipelineBusinessStatus` (`succeeded`, `partial`, `failed`) and send configured `Notification` records.
- `on_failure_callback` records task failure details without corrupting completed upstream outputs.

### `pipeline_schedule_dispatcher`
Runs every 5 minutes (`*/5 * * * *`), inspects active/unpaused `pipelines` rows with `schedule IS NOT NULL`, evaluates due cron/preset schedules, prevents overlapping active runs, and triggers `data_quality_pipeline`.

## 3. Configuration Example (`config_json`)

```json
{
  "version_id": null,
  "enabled_stages": ["profiling", "quality", "cleaning", "analytics", "anomaly"],
  "cleaning_operations": [
    {"operation_type": "remove_duplicates", "config": {"keep": "first"}}
  ],
  "analytics_config": {"mapping": {"revenue_col": "revenue"}},
  "anomaly_config": {"zscore_threshold": 3.0, "iforest_contamination": 0.05},
  "retries": 1,
  "retry_delay_seconds": 30,
  "execution_timeout_seconds": 600,
  "fail_on_critical_quality": false,
  "allow_concurrent_runs": false,
  "notify_on_failure": true,
  "notify_on_success": false
}
```

## 4. Local Docker Startup & Resource Requirements

- **Recommended Docker resources**: 4+ GB RAM, 2+ CPU cores.
- **Start stack**:
  ```bash
  docker compose up -d --build
  ```
- **Web UIs**:
  - Streamlit: `http://localhost:8501`
  - Airflow Webserver: `http://localhost:8080`
- **Environment variables** (see `.env.example`):
  `AIRFLOW_BASE_URL`, `AIRFLOW_USERNAME`, `AIRFLOW_PASSWORD`, `AIRFLOW_DAG_ID`, `AIRFLOW_FERNET_KEY`.

## 5. Troubleshooting

- **Streamlit reports Airflow unavailable**: Verify `airflow-webserver` and `airflow-scheduler` are healthy (`docker compose ps`) and `AIRFLOW_BASE_URL` matches the caller network (`http://airflow-webserver:8080` inside Compose, `http://localhost:8080` from host).
- **Duplicate run rejected**: A run is already `queued` or `running` for that `(pipeline_id, dataset_id)`. Sync status or enable `allow_concurrent_runs` if concurrent runs are intended.
- **Task log fetch returns 404/unavailable**: Ensure `airflow_logs` volume is mounted on both `airflow-webserver` and `airflow-scheduler`.

