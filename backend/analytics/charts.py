"""Dynamic Plotly chart builders styled in the Forest Green / Ivory / Sage theme."""

from __future__ import annotations

from typing import Any

import pandas as pd
import plotly.graph_objects as go

_FOREST = "#1B4332"
_SAGE = "#52B788"
_PALETTE = ["#1B4332", "#2D6A4F", "#40916C", "#52B788", "#74C69D", "#D97706", "#B45309"]


def _base_layout(fig: go.Figure, title: str, x_title: str = "", y_title: str = "", height: int = 360) -> go.Figure:
    fig.update_layout(
        title=title,
        xaxis_title=x_title,
        yaxis_title=y_title,
        paper_bgcolor="#FFFDF8",
        plot_bgcolor="#FFFDF8",
        margin=dict(l=24, r=24, t=48, b=24),
        height=height,
    )
    return fig


def build_bar_chart(x: list[Any], y: list[Any], title: str, x_title: str, y_title: str) -> go.Figure:
    fig = go.Figure(data=[go.Bar(x=x, y=y, marker_color=_FOREST)])
    return _base_layout(fig, title, x_title, y_title)


def build_line_chart(x: list[Any], y: list[Any], title: str, x_title: str, y_title: str) -> go.Figure:
    fig = go.Figure(data=[go.Scatter(x=x, y=y, mode="lines+markers", line=dict(color=_FOREST, width=3), marker=dict(color=_SAGE, size=7))])
    return _base_layout(fig, title, x_title, y_title)


def build_pie_chart(labels: list[Any], values: list[Any], title: str) -> go.Figure:
    fig = go.Figure(data=[go.Pie(labels=labels, values=values, hole=0.45, marker=dict(colors=_PALETTE))])
    return _base_layout(fig, title)


def build_histogram(df: pd.DataFrame, column: str, title: str | None = None) -> go.Figure:
    vals = pd.to_numeric(df[column], errors="coerce").dropna()
    fig = go.Figure(data=[go.Histogram(x=vals, marker_color=_SAGE, nbinsx=25)])
    return _base_layout(fig, title or f"Histogram: {column}", column, "Count")


def build_box_plot(df: pd.DataFrame, numeric_col: str, group_col: str | None = None, title: str | None = None) -> go.Figure:
    fig = go.Figure()
    if group_col and group_col in df.columns:
        for idx, grp in enumerate(df[group_col].dropna().astype(str).unique()[:12]):
            sub = pd.to_numeric(df.loc[df[group_col].astype(str) == grp, numeric_col], errors="coerce").dropna()
            fig.add_trace(go.Box(y=sub, name=grp, marker_color=_PALETTE[idx % len(_PALETTE)]))
        return _base_layout(fig, title or f"Box plot: {numeric_col} by {group_col}", group_col, numeric_col)
    vals = pd.to_numeric(df[numeric_col], errors="coerce").dropna()
    fig.add_trace(go.Box(y=vals, name=numeric_col, marker_color=_FOREST))
    return _base_layout(fig, title or f"Box plot: {numeric_col}", "", numeric_col)


def build_scatter_plot(df: pd.DataFrame, x_col: str, y_col: str, color_col: str | None = None, title: str | None = None) -> go.Figure:
    sample = df.head(2000)
    x_vals = pd.to_numeric(sample[x_col], errors="coerce")
    y_vals = pd.to_numeric(sample[y_col], errors="coerce")
    fig = go.Figure()
    if color_col and color_col in sample.columns:
        for idx, grp in enumerate(sample[color_col].dropna().astype(str).unique()[:10]):
            mask = sample[color_col].astype(str) == grp
            fig.add_trace(
                go.Scatter(
                    x=x_vals[mask],
                    y=y_vals[mask],
                    mode="markers",
                    name=grp,
                    marker=dict(color=_PALETTE[idx % len(_PALETTE)], size=7, opacity=0.8),
                )
            )
    else:
        fig.add_trace(go.Scatter(x=x_vals, y=y_vals, mode="markers", marker=dict(color=_FOREST, size=7, opacity=0.75)))
    return _base_layout(fig, title or f"{y_col} vs {x_col}", x_col, y_col)


def build_correlation_heatmap(columns: list[str], matrix: list[list[float | None]], title: str = "Correlation matrix") -> go.Figure:
    fig = go.Figure(
        data=go.Heatmap(
            z=matrix,
            x=columns,
            y=columns,
            zmin=-1,
            zmax=1,
            colorscale=[[0.0, "#B45309"], [0.5, "#FFFDF8"], [1.0, "#1B4332"]],
            text=[[f"{v:.2f}" if v is not None else "" for v in row] for row in matrix],
            texttemplate="%{text}",
        )
    )
    return _base_layout(fig, title, height=400)


def build_time_series_chart(trend_rows: list[dict[str, Any]], title: str, y_title: str) -> go.Figure:
    return build_line_chart(
        [r["period"] for r in trend_rows],
        [r["value"] for r in trend_rows],
        title,
        "Period",
        y_title,
    )
