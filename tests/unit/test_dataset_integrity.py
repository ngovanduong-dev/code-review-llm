import json
import shutil
from pathlib import Path

from evaluation.validate_dataset import (
    DatasetManifest,
    ManifestEntry,
    SampleGroundTruth,
    SampleInputMetadata,
    _is_non_prod_path,
    compute_manifest_sha256,
    validate_dataset,
)

DATASET_DIR = Path(__file__).resolve().parents[2] / "datasets" / "pyrevbench_120"


def _build_mini_dataset_copy(tmp_path: Path, name: str) -> Path:
    copy_dir = tmp_path / name
    (copy_dir / "input").mkdir(parents=True)
    (copy_dir / "ground_truth").mkdir(parents=True)

    full_manifest = DatasetManifest.model_validate_json(
        (DATASET_DIR / "manifest.json").read_text(encoding="utf-8")
    )
    dev_oss_pos = next(
        s for s in full_manifest.samples if s.split == "dev" and s.origin == "oss" and not s.is_negative
    )
    test_ctrl_pos = next(
        s
        for s in full_manifest.samples
        if s.split == "test" and s.origin == "controlled" and not s.is_negative
    )
    chosen: list[ManifestEntry] = [dev_oss_pos, test_ctrl_pos]

    for entry in chosen:
        shutil.copytree(DATASET_DIR / "input" / entry.sample_id, copy_dir / "input" / entry.sample_id)
        shutil.copy2(
            DATASET_DIR / "ground_truth" / f"{entry.sample_id}.json",
            copy_dir / "ground_truth" / f"{entry.sample_id}.json",
        )

    mhash = compute_manifest_sha256(
        chosen,
        total_samples=2,
        dev_count=1,
        test_count=1,
        oss_count=1,
        controlled_count=1,
        version=full_manifest.version,
    )
    mini_manifest = DatasetManifest(
        dataset_name="pyrevbench_120",
        version=full_manifest.version,
        total_samples=2,
        dev_count=1,
        test_count=1,
        oss_count=1,
        controlled_count=1,
        samples=chosen,
        manifest_sha256=mhash,
    )
    (copy_dir / "manifest.json").write_text(mini_manifest.model_dump_json(indent=2), encoding="utf-8")
    return copy_dir


def test_pyrevbench_120_manifest_integrity_and_zero_leakage() -> None:
    report = validate_dataset(DATASET_DIR)
    assert report.ok, f"Dataset validation errors: {report.errors}"
    assert report.total_samples == 120
    assert report.dev_count == 40
    assert report.test_count == 80
    assert report.oss_count == 60
    assert report.controlled_count == 60
    assert report.positive_count == 60
    assert report.negative_count == 60

    manifest = DatasetManifest.model_validate_json(
        (DATASET_DIR / "manifest.json").read_text(encoding="utf-8")
    )
    counts: dict[tuple[str, str, str], int] = {}
    for entry in manifest.samples:
        meta = SampleInputMetadata.model_validate_json(
            (DATASET_DIR / "input" / entry.sample_id / "metadata.json").read_text(encoding="utf-8")
        )
        gt = SampleGroundTruth.model_validate_json(
            (DATASET_DIR / "ground_truth" / f"{entry.sample_id}.json").read_text(encoding="utf-8")
        )
        if meta.origin == "oss" and not gt.is_negative:
            assert all(not _is_non_prod_path(f) for f in meta.files)
        kind = (
            "neg"
            if gt.is_negative
            else ("static_pos" if all(d.is_static_detectable for d in gt.defects) else "semantic_pos")
        )
        key = (entry.split, entry.origin, kind)
        counts[key] = counts.get(key, 0) + 1

    assert counts[("dev", "controlled", "static_pos")] == 6
    assert counts[("dev", "controlled", "semantic_pos")] == 6
    assert counts[("dev", "controlled", "neg")] == 8
    assert counts[("test", "controlled", "static_pos")] == 12
    assert counts[("test", "controlled", "semantic_pos")] == 12
    assert counts[("test", "controlled", "neg")] == 16
    assert counts[("dev", "oss", "static_pos")] >= 1
    assert counts[("dev", "oss", "semantic_pos")] >= 1
    assert counts[("test", "oss", "static_pos")] >= 1
    assert counts[("test", "oss", "semantic_pos")] >= 1


def test_tampered_input_fails_sha256_check(tmp_path: Path) -> None:
    copy_dir = _build_mini_dataset_copy(tmp_path, "pyrevbench_tamper")
    baseline = validate_dataset(
        copy_dir,
        expected_total=2,
        expected_dev=1,
        expected_test=1,
        expected_oss=1,
        expected_controlled=1,
    )
    assert baseline.ok, f"Baseline mini dataset error: {baseline.errors}"

    first_meta = sorted((copy_dir / "input").glob("*/metadata.json"))[0]
    first_meta.write_text(first_meta.read_text(encoding="utf-8") + " ", encoding="utf-8")
    report = validate_dataset(
        copy_dir,
        expected_total=2,
        expected_dev=1,
        expected_test=1,
        expected_oss=1,
        expected_controlled=1,
    )
    assert report.ok is False
    assert any("SHA-256 mismatch" in err for err in report.errors)


def test_split_leakage_detection(tmp_path: Path) -> None:
    copy_dir = _build_mini_dataset_copy(tmp_path, "pyrevbench_leak")
    manifest_path = copy_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    dev_entry = next(s for s in manifest["samples"] if s["split"] == "dev" and not s["is_negative"])
    test_entry = next(s for s in manifest["samples"] if s["split"] == "test" and not s["is_negative"])
    test_entry["repo"] = dev_entry["repo"]
    test_entry["primary_bug_family"] = dev_entry["primary_bug_family"]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    gt_path = copy_dir / "ground_truth" / f"{test_entry['sample_id']}.json"
    gt = json.loads(gt_path.read_text(encoding="utf-8"))
    gt["repo"] = dev_entry["repo"]
    gt["primary_bug_family"] = dev_entry["primary_bug_family"]
    gt_path.write_text(json.dumps(gt), encoding="utf-8")

    report = validate_dataset(
        copy_dir,
        expected_total=2,
        expected_dev=1,
        expected_test=1,
        expected_oss=1,
        expected_controlled=1,
    )
    assert report.ok is False
    assert any("Split leakage detected" in err for err in report.errors)
