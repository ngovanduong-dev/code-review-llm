from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from evaluation.metrics import (
        BootstrapCI as BootstrapCI,
    )
    from evaluation.metrics import (
        EvaluationSummary as EvaluationSummary,
    )
    from evaluation.metrics import (
        EvaluationView as EvaluationView,
    )
    from evaluation.metrics import (
        MacroMetrics as MacroMetrics,
    )
    from evaluation.metrics import (
        MatchedPair as MatchedPair,
    )
    from evaluation.metrics import (
        MatchOutcome as MatchOutcome,
    )
    from evaluation.metrics import (
        McNemarResult as McNemarResult,
    )
    from evaluation.metrics import (
        MetricTriple as MetricTriple,
    )
    from evaluation.metrics import (
        PairedBootstrapReport as PairedBootstrapReport,
    )
    from evaluation.metrics import (
        SampleEvalRecord as SampleEvalRecord,
    )
    from evaluation.metrics import (
        build_sample_mcnemar_outcomes as build_sample_mcnemar_outcomes,
    )
    from evaluation.metrics import (
        evaluate_records as evaluate_records,
    )
    from evaluation.metrics import (
        hungarian_min_cost as hungarian_min_cost,
    )
    from evaluation.metrics import (
        match_predictions_to_gold as match_predictions_to_gold,
    )
    from evaluation.metrics import (
        mcnemar_test as mcnemar_test,
    )
    from evaluation.metrics import (
        paired_cluster_bootstrap as paired_cluster_bootstrap,
    )
    from evaluation.report_gen import (
        ExperimentComparisonRow as ExperimentComparisonRow,
    )
    from evaluation.report_gen import (
        ParetoPoint as ParetoPoint,
    )
    from evaluation.report_gen import (
        generate_ablation_chart as generate_ablation_chart,
    )
    from evaluation.report_gen import (
        generate_pareto_chart as generate_pareto_chart,
    )
    from evaluation.report_gen import (
        render_evaluation_markdown as render_evaluation_markdown,
    )
    from evaluation.report_gen import (
        write_evaluation_bundle as write_evaluation_bundle,
    )
    from evaluation.runner import (
        CachingReplayProvider as CachingReplayProvider,
    )
    from evaluation.runner import (
        CheckpointStore as CheckpointStore,
    )
    from evaluation.runner import (
        DeterministicStaticEngine as DeterministicStaticEngine,
    )
    from evaluation.runner import (
        build_provider as build_provider,
    )
    from evaluation.runner import (
        load_dataset_sample_ingest as load_dataset_sample_ingest,
    )
    from evaluation.runner import (
        run_experiment as run_experiment,
    )
    from evaluation.runner import (
        run_zero_call_verify_ablation as run_zero_call_verify_ablation,
    )
    from evaluation.validate_dataset import (
        PERMISSIVE_LICENSES as PERMISSIVE_LICENSES,
    )
    from evaluation.validate_dataset import (
        DatasetManifest as DatasetManifest,
    )
    from evaluation.validate_dataset import (
        GoldDefect as GoldDefect,
    )
    from evaluation.validate_dataset import (
        ManifestEntry as ManifestEntry,
    )
    from evaluation.validate_dataset import (
        SampleGroundTruth as SampleGroundTruth,
    )
    from evaluation.validate_dataset import (
        SampleInputMetadata as SampleInputMetadata,
    )
    from evaluation.validate_dataset import (
        ValidationReport as ValidationReport,
    )
    from evaluation.validate_dataset import (
        compute_directory_sha256 as compute_directory_sha256,
    )
    from evaluation.validate_dataset import (
        compute_file_sha256 as compute_file_sha256,
    )
    from evaluation.validate_dataset import (
        compute_manifest_sha256 as compute_manifest_sha256,
    )
    from evaluation.validate_dataset import (
        validate_dataset as validate_dataset,
    )

_LAZY_IMPORTS: dict[str, tuple[str, str]] = {
    "BootstrapCI": ("evaluation.metrics", "BootstrapCI"),
    "EvaluationSummary": ("evaluation.metrics", "EvaluationSummary"),
    "EvaluationView": ("evaluation.metrics", "EvaluationView"),
    "MacroMetrics": ("evaluation.metrics", "MacroMetrics"),
    "MatchedPair": ("evaluation.metrics", "MatchedPair"),
    "MatchOutcome": ("evaluation.metrics", "MatchOutcome"),
    "McNemarResult": ("evaluation.metrics", "McNemarResult"),
    "MetricTriple": ("evaluation.metrics", "MetricTriple"),
    "PairedBootstrapReport": ("evaluation.metrics", "PairedBootstrapReport"),
    "SampleEvalRecord": ("evaluation.metrics", "SampleEvalRecord"),
    "build_sample_mcnemar_outcomes": ("evaluation.metrics", "build_sample_mcnemar_outcomes"),
    "evaluate_records": ("evaluation.metrics", "evaluate_records"),
    "hungarian_min_cost": ("evaluation.metrics", "hungarian_min_cost"),
    "match_predictions_to_gold": ("evaluation.metrics", "match_predictions_to_gold"),
    "mcnemar_test": ("evaluation.metrics", "mcnemar_test"),
    "paired_cluster_bootstrap": ("evaluation.metrics", "paired_cluster_bootstrap"),
    "ExperimentComparisonRow": ("evaluation.report_gen", "ExperimentComparisonRow"),
    "ParetoPoint": ("evaluation.report_gen", "ParetoPoint"),
    "generate_ablation_chart": ("evaluation.report_gen", "generate_ablation_chart"),
    "generate_pareto_chart": ("evaluation.report_gen", "generate_pareto_chart"),
    "render_evaluation_markdown": ("evaluation.report_gen", "render_evaluation_markdown"),
    "write_evaluation_bundle": ("evaluation.report_gen", "write_evaluation_bundle"),
    "CachingReplayProvider": ("evaluation.runner", "CachingReplayProvider"),
    "CheckpointStore": ("evaluation.runner", "CheckpointStore"),
    "DeterministicStaticEngine": ("evaluation.runner", "DeterministicStaticEngine"),
    "build_provider": ("evaluation.runner", "build_provider"),
    "load_dataset_sample_ingest": ("evaluation.runner", "load_dataset_sample_ingest"),
    "run_experiment": ("evaluation.runner", "run_experiment"),
    "run_zero_call_verify_ablation": ("evaluation.runner", "run_zero_call_verify_ablation"),
    "PERMISSIVE_LICENSES": ("evaluation.validate_dataset", "PERMISSIVE_LICENSES"),
    "DatasetManifest": ("evaluation.validate_dataset", "DatasetManifest"),
    "GoldDefect": ("evaluation.validate_dataset", "GoldDefect"),
    "ManifestEntry": ("evaluation.validate_dataset", "ManifestEntry"),
    "SampleGroundTruth": ("evaluation.validate_dataset", "SampleGroundTruth"),
    "SampleInputMetadata": ("evaluation.validate_dataset", "SampleInputMetadata"),
    "ValidationReport": ("evaluation.validate_dataset", "ValidationReport"),
    "compute_directory_sha256": ("evaluation.validate_dataset", "compute_directory_sha256"),
    "compute_file_sha256": ("evaluation.validate_dataset", "compute_file_sha256"),
    "compute_manifest_sha256": ("evaluation.validate_dataset", "compute_manifest_sha256"),
    "validate_dataset": ("evaluation.validate_dataset", "validate_dataset"),
}

__all__ = sorted(_LAZY_IMPORTS.keys())


def __getattr__(name: str) -> Any:
    target = _LAZY_IMPORTS.get(name)
    if target is None:
        raise AttributeError(f"module 'evaluation' has no attribute {name!r}")
    mod_name, attr_name = target
    module = importlib.import_module(mod_name)
    val = getattr(module, attr_name)
    globals()[name] = val
    return val


def __dir__() -> list[str]:
    return list(__all__)
