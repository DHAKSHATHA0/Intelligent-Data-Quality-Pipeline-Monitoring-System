# Phase 11 — Reporting & Export Management

The IDQ Reporting subsystem builds auditable, RBAC-enforced **PDF** and **CSV** reports directly from persisted PostgreSQL records and domain services (`dataset_service`, `profiling_service`, `quality_service`, `cleaning_service`, `analytics_service`, `anomaly_service`, and `pipeline_service`).

## Supported Report Categories

1. **Dataset Profiling Report (`dataset_profiling`)**: Dataset metadata, rows, columns, column types, missingness counts/percentages, duplicates, numeric distribution statistics, categorical top values, unique counts, and detected patterns/flags.
2. **Data Quality Report (`data_quality`)**: Validation run metadata, computed quality score (if computable), rules evaluated, passed/failed/warning/skipped/unavailable counts, failure rates, critical/warning issues, and column-level findings.
3. **Data Cleaning Report (`data_cleaning`)**: Cleaning run status and approval, operations performed, targeted columns, rows in/out/modified/removed, missing-cell and duplicate before-and-after impact.
4. **Business Analytics Report (`business_analytics`)**: Descriptive numeric EDA statistics, computed KPI summaries with formulas, grouped/dimension breakdowns, observed time trends, unavailable KPIs, and factual observations derived strictly from stored outputs.
5. **Anomaly Detection Report (`anomaly_detection`)**: Detection run configuration and methods, total anomaly counts, severity distribution (`low`, `medium`, `high`, `critical`), affected columns summary, bounded anomaly samples, and detection timestamps.
6. **Pipeline Execution Report (`pipeline_execution`)**: Pipeline/DAG identity, run ID, start/end timestamps, duration, overall business status, task execution statuses, retry counts, failed task details, and sanitized error logs.
7. **Comprehensive Dataset Report (`comprehensive_dataset`)**: Combines dataset overview, profiling, validation, cleaning, analytics, anomaly detection, and pipeline execution. Any missing stage is explicitly labeled `No Data Recorded` and listed under `Context & Limitations` rather than fabricated.

## Persistence & Storage Security

- **Database Metadata (`reports` table)**: Stores `id`, `owner_id`, `dataset_id`, `title`, `report_type`, `status`, `export_format`, `storage_backend`, `storage_key`, `source_refs_json`, bounded `summary_json` (for fast preview/re-export without storing binary files in DB), `file_size_bytes`, `error_message`, `expires_at` (default 30 days), and `created_at`.
- **Artifact Storage**: PDF and CSV payloads are persisted via `DatasetStorage` (`LocalDatasetStorage` in local/Docker Compose) under a non-public relative key (`reports/<owner_id>/<report_id>_<unique>_<safe_filename>`), validated by `validate_storage_key` and `validate_report_filename` to block path traversal.
- **Rollback Cleanup**: Database commit failures during report generation remove the written storage artifact automatically so corrupted or orphaned files are not retained.

## Export Safeguards

- **PDF (`reportlab==4.5.1`)**: Multi-section executive layout with metadata grid, wrapped table cells, repeating table headers, generation UTC timestamp, and `Page X of Y` footers.
- **CSV (Python `csv` module, UTF-8)**: Preserves numeric/boolean types where applicable, renders nulls/NaN as empty fields, and neutralizes spreadsheet formula injection (`=`, `+`, `-`, `@`, `\t`, `\r` prefixes on text fields) plus strips secrets/API keys/DSNs before writing.

## Authorization & Isolation

- Every report is strictly owned by its creator (`Report.owner_id == actor.id`); other users—including administrators—cannot list, preview, export, download, or delete another user's private reports.
- Dataset read authorization (`user_can_read_dataset`) is verified at generation time and revalidated on `list_reports`, `get_report`, `export_report`, and `download_report`. Revoking dataset access blocks subsequent views and downloads.
