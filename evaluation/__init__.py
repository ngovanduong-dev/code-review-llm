from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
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
