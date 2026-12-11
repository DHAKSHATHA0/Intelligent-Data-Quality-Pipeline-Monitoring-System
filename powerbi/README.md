# Power BI Integration Guide

Intelligent Data Quality exports Power BI-ready datasets and exposes PostgreSQL reporting views. It does **not** automatically generate `.pbix` Power BI report files.

## Option 1: Export Files (CSV & Excel)

1. Open **Business Analytics -> Business KPIs** in the Streamlit UI and click **Export analytics workbook (.xlsx for Power BI)** (sheets: `KPI_Summary`, `Numeric_EDA`, `Missing_Summary`, and mapped breakdown sheets).
2. Or download any cleaned dataset version from **Data Cleaning -> Versions & Downloads**, or SQL query results from **Safe SQL Assistant -> Download SQL results (.csv)**.
3. In **Power BI Desktop**: **Get data -> Text/CSV** or **Excel workbook**, select the exported file, and click **Load**.

## Option 2: Connect Power BI Desktop to PostgreSQL Reporting Views

Migration `7b3c9e1a2d40` creates three read-only reporting views in `idq_app`:
- `pbi_dataset_overview` — Dataset metadata, owner username, version numbers, row/column counts.
- `pbi_validation_summary` — Historical validation run scores, critical failure flags, and check counts.
- `pbi_analytics_kpis` — Saved analytics runs and `metric_json` KPI results.

### Connection Steps
1. Ensure PostgreSQL is reachable (`localhost:5433` locally, or your Amazon RDS endpoint in production) using a read-only database user.
2. In **Power BI Desktop**: **Get data -> Database -> PostgreSQL database**.
3. Enter **Server**: `localhost:5433` and **Database**: `idq_app` (choose **Import** or **DirectQuery**).
4. Authenticate with your read-only PostgreSQL role and select `pbi_dataset_overview`, `pbi_validation_summary`, and `pbi_analytics_kpis` in Navigator.
5. For `pbi_analytics_kpis.metric_json`, use **Power Query Editor -> Transform -> Parse -> JSON** to expand nested KPI fields as needed.
