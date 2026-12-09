"""Multi-vendor compatibility benchmark runner package."""

from .matrix_runner import (
    CASE05_DATASHEET_BENCH_CASE,
    DEFAULT_BENCH_CASES,
    BenchCaseSpec,
    BenchMatrixReport,
    CaseEvalOutcome,
    VendorEvalSummary,
    evaluate_case_assertions,
    load_providers_from_yaml,
    render_compatibility_markdown,
    run_benchmark_matrix,
)

__all__ = [
    "BenchCaseSpec",
    "BenchMatrixReport",
    "CASE05_DATASHEET_BENCH_CASE",
    "CaseEvalOutcome",
    "DEFAULT_BENCH_CASES",
    "VendorEvalSummary",
    "evaluate_case_assertions",
    "load_providers_from_yaml",
    "render_compatibility_markdown",
    "run_benchmark_matrix",
]
