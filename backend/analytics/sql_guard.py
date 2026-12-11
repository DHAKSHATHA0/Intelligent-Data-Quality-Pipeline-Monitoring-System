"""AST-based read-only SQL validator using sqlglot. Never relies on keyword filtering alone."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

from backend.services.errors import AnalyticsError

BLOCKED_NODE_TYPES: tuple[type[exp.Expression], ...] = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Drop,
    exp.Alter,
    exp.Create,
    exp.Command,
    exp.Merge,
    exp.Copy,
    exp.TruncateTable,
    exp.Grant,
    exp.Transaction,
    exp.Commit,
    exp.Rollback,
    exp.Set,
    exp.Into,
    exp.Lock,
)

BLOCKED_FUNCTIONS: frozenset[str] = frozenset(
    {
        "pg_sleep",
        "pg_read_file",
        "pg_read_binary_file",
        "pg_ls_dir",
        "pg_stat_file",
        "pg_terminate_backend",
        "pg_cancel_backend",
        "lo_import",
        "lo_export",
        "lo_unlink",
        "dblink",
        "dblink_exec",
        "dblink_connect",
        "query_to_xml",
        "inet_server_addr",
        "inet_client_addr",
        "current_setting",
        "set_config",
    }
)

_SAFE_PARAM_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass(frozen=True)
class SqlValidationResult:
    normalized_sql: str
    applied_limit: int
    tables_referenced: tuple[str, ...]
    parameter_names: tuple[str, ...]


def validate_readonly_sql(
    raw_sql: str,
    *,
    allowed_tables: Iterable[str] = ("dataset",),
    allowed_columns: Iterable[str] | None = None,
    max_rows: int = 500,
    provided_params: dict[str, object] | None = None,
) -> SqlValidationResult:
    """Parse `raw_sql` as a Postgres AST, enforce SELECT-only + allow-lists, and clamp LIMIT."""
    if not raw_sql or not raw_sql.strip():
        raise AnalyticsError("Enter a SQL SELECT query.", "invalid_sql")
    if max_rows < 1:
        raise AnalyticsError("max_rows must be positive.", "invalid_sql")

    try:
        statements = sqlglot.parse(raw_sql, read="postgres")
    except ParseError as exc:
        raise AnalyticsError(f"SQL syntax error: {exc}", "invalid_sql") from exc

    statements = [s for s in statements if s is not None]
    if len(statements) != 1:
        raise AnalyticsError("Only a single SQL SELECT statement is permitted.", "unsafe_sql")

    stmt = statements[0]
    if not isinstance(stmt, (exp.Select, exp.Union)):
        raise AnalyticsError("Only SELECT queries are permitted.", "unsafe_sql")

    if stmt.args.get("into") is not None:
        raise AnalyticsError("SELECT ... INTO is not permitted.", "unsafe_sql")

    for node in stmt.walk():
        if isinstance(node, BLOCKED_NODE_TYPES):
            raise AnalyticsError(
                f"Disallowed SQL operation '{type(node).__name__}'. Only read-only SELECT queries are permitted.",
                "unsafe_sql",
            )
        if isinstance(node, exp.Anonymous):
            fn_name = (node.name or "").strip().lower()
            if fn_name in BLOCKED_FUNCTIONS:
                raise AnalyticsError(f"Function '{fn_name}' is not permitted.", "unsafe_sql")
        if isinstance(node, exp.Func):
            fn_sql = node.sql_name().strip().lower()
            if fn_sql in BLOCKED_FUNCTIONS:
                raise AnalyticsError(f"Function '{fn_sql}' is not permitted.", "unsafe_sql")

    cte_names: set[str] = set()
    cte_columns: set[str] = set()
    with_clause = stmt.args.get("with")
    if isinstance(with_clause, exp.With):
        for cte in with_clause.expressions:
            alias = cte.alias_or_name.strip().lower()
            if alias:
                cte_names.add(alias)
            inner = cte.this
            if isinstance(inner, (exp.Select, exp.Union)):
                cte_columns.update(_extract_select_aliases(inner))

    allowed_table_set = {t.strip().lower() for t in allowed_tables}
    referenced_tables: list[str] = []
    table_aliases: set[str] = set()

    for table_node in stmt.find_all(exp.Table):
        if table_node.db or table_node.catalog:
            raise AnalyticsError("Schema-qualified or catalog-qualified table references are not permitted.", "unsafe_sql")
        t_name = table_node.name.strip().lower()
        if not t_name:
            raise AnalyticsError("Invalid empty table reference.", "unsafe_sql")
        if t_name not in allowed_table_set and t_name not in cte_names:
            raise AnalyticsError(
                f"Table '{table_node.name}' is not in the approved allow-list ({', '.join(sorted(allowed_table_set))}).",
                "unsafe_table",
            )
        referenced_tables.append(t_name)
        alias = table_node.alias.strip().lower() if table_node.alias else ""
        if alias:
            table_aliases.add(alias)

    if not referenced_tables:
        raise AnalyticsError("Query must select from an approved table (e.g., FROM dataset).", "unsafe_sql")

    select_aliases = _extract_select_aliases(stmt) | cte_columns
    allowed_col_set = {c.strip().lower() for c in allowed_columns} if allowed_columns is not None else None
    valid_qualifiers = allowed_table_set | cte_names | table_aliases

    for col_node in stmt.find_all(exp.Column):
        if col_node.db:
            raise AnalyticsError("Qualified schema column references are not permitted.", "unsafe_sql")
        if col_node.table and col_node.table.strip().lower() not in valid_qualifiers:
            raise AnalyticsError(
                f"Unknown or unauthorized table qualifier '{col_node.table}'.",
                "unsafe_column",
            )
        if isinstance(col_node.this, exp.Star):
            continue
        col_name = col_node.name.strip().lower()
        if allowed_col_set is not None and col_name not in allowed_col_set and col_name not in select_aliases:
            raise AnalyticsError(f"Column '{col_node.name}' is not in the dataset schema.", "unsafe_column")

    param_names: list[str] = []
    for ph in stmt.find_all(exp.Placeholder):
        pname = str(ph.this or "").strip()
        if not pname or not _SAFE_PARAM_RE.fullmatch(pname):
            raise AnalyticsError("Only named :identifier query placeholders are supported.", "invalid_sql")
        if pname not in param_names:
            param_names.append(pname)

    if provided_params is not None:
        missing = [p for p in param_names if p not in provided_params]
        if missing:
            raise AnalyticsError(f"Missing SQL parameter(s): {', '.join(missing)}.", "invalid_sql")

    # Enforce row limit via AST
    limit_node = stmt.args.get("limit")
    applied_limit = max_rows
    if isinstance(limit_node, exp.Limit) and isinstance(limit_node.expression, exp.Literal) and limit_node.expression.is_int:
        requested = int(limit_node.expression.this)
        if requested < 1:
            raise AnalyticsError("LIMIT must be at least 1.", "invalid_sql")
        applied_limit = min(requested, max_rows)
        if requested > max_rows:
            stmt = stmt.limit(applied_limit, copy=True)
    else:
        stmt = stmt.limit(max_rows, copy=True)

    normalized_sql = stmt.sql(dialect="postgres")
    return SqlValidationResult(
        normalized_sql=normalized_sql,
        applied_limit=applied_limit,
        tables_referenced=tuple(dict.fromkeys(referenced_tables)),
        parameter_names=tuple(param_names),
    )


def _extract_select_aliases(node: exp.Expression) -> set[str]:
    aliases: set[str] = set()
    for alias_node in node.find_all(exp.Alias):
        if alias_node.alias:
            aliases.add(alias_node.alias.strip().lower())
    return aliases
