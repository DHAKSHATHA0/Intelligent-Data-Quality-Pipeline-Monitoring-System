"""Automated dataset profiling and historical snapshot comparison."""

from __future__ import annotations

from backend.profiling.comparison import compare_snapshots
from backend.profiling.profiler import DataProfiler

__all__ = ["DataProfiler", "compare_snapshots"]
