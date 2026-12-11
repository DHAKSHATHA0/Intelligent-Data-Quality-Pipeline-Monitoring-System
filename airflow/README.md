# Apache Airflow Orchestration

Airflow runs via Docker Compose (`airflow-init`, `airflow-webserver`, `airflow-scheduler`) using `LocalExecutor` and the separate `airflow` metadata database.

See [docs/AIRFLOW_DESIGN.md](../docs/AIRFLOW_DESIGN.md) for DAG structure, XCom contracts, configuration examples, and troubleshooting.
