# Quality Score Contract

The Intelligent Data Quality platform calculates a transparent, rule-based quality score for each `ValidationRun`.

> **Important scope note:** This metric measures **adherence to configured validation rules** for a specific dataset version and rule set. It is **not** a universal data accuracy score.

## 1. Check Statuses and Scoring Weights

Each rule $i$ in a validation run has:
- `weight` $w_i \in (0, 100]$ (configured per rule)
- `severity` $\in \{\text{info}, \text{warning}, \text{critical}\}$
- `status` $\in \{\text{passed}, \text{warning}, \text{failed}, \text{skipped}, \text{unavailable}\}$

Credit factor $c_i$ by check status:

| Check status | Credit factor $c_i$ | Included in denominator? | Notes |
| --- | --- | --- | --- |
| `passed` | `1.0` | Yes | All evaluated rows satisfied the rule. |
| `warning` | `0.5` | Yes | Partial credit when a warning-severity or soft-threshold rule triggers without full failure. |
| `failed` | `0.0` | Yes | Rule failed. |
| `skipped` | — | No | Rule was disabled or intentionally skipped for this run. |
| `unavailable` | — | No | Required column(s) or reference dataset are missing from the dataset version. |

## 2. Formula

Let $S = \{ i \mid \text{status}_i \in \{\text{passed}, \text{warning}, \text{failed}\} \}$ be the set of applicable, executed checks.

- **Empty dataset rule (`row_count == 0`):**
  An empty dataset cannot receive a passing score. `quality_score` is set to `0.00` and `has_critical_failure` is set to `true`.
- **No applicable checks ($\sum_{i \in S} w_i = 0$):**
  `quality_score` is `NULL` (`None` in Python) rather than `0` or `100`, indicating the run was not scorable.
- **Standard non-empty run ($\sum_{i \in S} w_i > 0$):**

$$
\text{quality\_score} = \text{round}\left( 100 \times \frac{\sum_{i \in S} w_i \cdot c_i}{\sum_{i \in S} w_i},\; 2 \right)
$$

Dimension sub-scores (across `completeness`, `uniqueness`, `validity`, `consistency`, `accuracy`, `timeliness`) use the exact same formula restricted to checks in that `QualityDimension`.

## 3. Severity and Critical Failure Handling

Severity does not alter the formula weight $w_i$ directly (weights express relative importance explicitly). Instead:
- A `critical` rule failure records `status = 'failed'` (credit `0.0`) and sets `validation_runs.has_critical_failure = true`.
- A `warning` rule failure records `status = 'warning'` (credit `0.5`) without setting `has_critical_failure`.
- An `info` rule failure records `status = 'warning'` (credit `0.5`, with `details_json["informational"] = true`) so informational notices are visible without blocking critical-failure gates.
- The UI and reports display `has_critical_failure`, `passed_count`, `failed_count`, `warning_count`, `skipped_count`, and `unavailable_count` alongside `quality_score` so a high weighted percentage never conceals a critical failure.
- A `warning` check or low `quality_score` is a **data-quality outcome**, never an Airflow task crash or pipeline execution failure.
