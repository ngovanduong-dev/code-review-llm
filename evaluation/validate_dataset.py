from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from code_review_llm.diff import parse_unified_diff
from code_review_llm.domain import Category, DiffSide, ReviewPolicy, Severity
from code_review_llm.ingest import InputRejectedError, ingest_snapshot_pair

PERMISSIVE_LICENSES = frozenset({"MIT", "Apache-2.0", "BSD-3-Clause", "BSD-2-Clause", "ISC", "PSF-2.0"})
_FORBIDDEN_INPUT_KEYS = frozenset({"defects", "bug_family", "primary_bug_family", "is_negative"})
_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_NON_PROD_SEGMENTS = frozenset(
    {"tests", "test", "scripts", "dummyserver", "docs", "examples", "benchmarks", "benchmark"}
)
_LEAKY_TITLE_RE = re.compile(
    r"\b(revert|bugfix)\b|\bfix(?:ed|es|ing)?\s+(?:bug|crash|issue|error|regression)\b",
    re.IGNORECASE,
)


def _is_non_prod_path(path: str) -> bool:
    norm = path.replace("\\", "/").lstrip("./")
    parts = norm.split("/")
    if any(seg in _NON_PROD_SEGMENTS for seg in parts[:-1]):
        return True
    fname = parts[-1]
    return fname.startswith("test_") or fname.endswith("_test.py") or fname in {"conftest.py", "setup.py"}


class SampleInputMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sample_id: str = Field(min_length=1)
    split: Literal["dev", "test"]
    repo: str = Field(min_length=1)
    origin: Literal["oss", "controlled"]
    license: str = Field(min_length=1)
    base_sha: str = Field(min_length=1)
    head_sha: str = Field(min_length=1)
    provenance_method: (
        Literal["forward_commit", "bug_intro_commit", "reversed_bugfix_commit", "controlled_synthetic"] | None
    ) = None
    source_commit_sha: str | None = None
    commit_url: str | None = None
    pr_title: str | None = None
    pr_description: str | None = None
    diff_size_stratum: Literal["SMALL", "MEDIUM", "LARGE"]
    changed_lines: int = Field(ge=0)
    files: list[str] = Field(min_length=1)


class GoldDefect(BaseModel):
    model_config = ConfigDict(extra="forbid")

    defect_id: str = Field(min_length=1)
    file_path: str = Field(min_length=1)
    diff_side: DiffSide
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    category: Category
    severity: Severity
    bug_family: str = Field(min_length=1)
    description: str = Field(min_length=1)
    is_static_detectable: bool

    @model_validator(mode="after")
    def check_lines(self) -> GoldDefect:
        if self.end_line < self.start_line:
            raise ValueError("end_line must be >= start_line")
        return self


class SampleGroundTruth(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sample_id: str = Field(min_length=1)
    split: Literal["dev", "test"]
    repo: str = Field(min_length=1)
    origin: Literal["oss", "controlled"]
    primary_bug_family: str = Field(min_length=1)
    is_negative: bool
    defects: list[GoldDefect] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_negative_consistency(self) -> SampleGroundTruth:
        if self.is_negative and self.defects:
            raise ValueError("Negative sample must have empty defects list")
        if not self.is_negative and not self.defects:
            raise ValueError("Positive sample must have at least one defect")
        return self


class ManifestEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sample_id: str = Field(min_length=1)
    split: Literal["dev", "test"]
    repo: str = Field(min_length=1)
    origin: Literal["oss", "controlled"]
    license: str = Field(min_length=1)
    primary_bug_family: str = Field(min_length=1)
    is_negative: bool
    diff_size_stratum: Literal["SMALL", "MEDIUM", "LARGE"]
    input_sha256: str = Field(min_length=64, max_length=64)
    ground_truth_sha256: str = Field(min_length=64, max_length=64)


class DatasetManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dataset_name: str = Field(min_length=1)
    version: str = Field(min_length=1)
    total_samples: int = Field(ge=0)
    dev_count: int = Field(ge=0)
    test_count: int = Field(ge=0)
    oss_count: int = Field(ge=0)
    controlled_count: int = Field(ge=0)
    samples: list[ManifestEntry]
    manifest_sha256: str = Field(min_length=64, max_length=64)


@dataclass
class ValidationReport:
    ok: bool
    errors: list[str] = field(default_factory=list)
    total_samples: int = 0
    dev_count: int = 0
    test_count: int = 0
    oss_count: int = 0
    controlled_count: int = 0
    positive_count: int = 0
    negative_count: int = 0


def _normalize_lf(raw: bytes) -> bytes:
    return raw.replace(b"\r\n", b"\n")


def compute_file_sha256(path: Path) -> str:
    raw = _normalize_lf(path.read_bytes())
    return hashlib.sha256(raw).hexdigest()


def compute_directory_sha256(directory: Path) -> str:
    hasher = hashlib.sha256()
    files = sorted(
        (p for p in directory.rglob("*") if p.is_file()),
        key=lambda p: p.relative_to(directory).as_posix(),
    )
    for fpath in files:
        rel = fpath.relative_to(directory).as_posix().encode("utf-8")
        data = _normalize_lf(fpath.read_bytes())
        hasher.update(rel)
        hasher.update(b"\x00")
        hasher.update(data)
        hasher.update(b"\x00")
    return hasher.hexdigest()


def compute_manifest_sha256(
    samples: list[ManifestEntry],
    total_samples: int,
    dev_count: int,
    test_count: int,
    oss_count: int,
    controlled_count: int,
    dataset_name: str = "pyrevbench_120",
    version: str = "1.0",
) -> str:
    payload = {
        "dataset_name": dataset_name,
        "version": version,
        "total_samples": total_samples,
        "dev_count": dev_count,
        "test_count": test_count,
        "oss_count": oss_count,
        "controlled_count": controlled_count,
        "samples": [s.model_dump(mode="json") for s in sorted(samples, key=lambda x: x.sample_id)],
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _load_tree_files(root_dir: Path) -> dict[str, str]:
    if not root_dir.is_dir():
        return {}
    out: dict[str, str] = {}
    for fpath in sorted(root_dir.rglob("*")):
        if fpath.is_file():
            rel = fpath.relative_to(root_dir).as_posix()
            out[rel] = fpath.read_text(encoding="utf-8")
    return out


def _check_git_tracking(dataset_dir: Path, sample_ids: list[str]) -> list[str]:
    errors: list[str] = []
    ds_resolved = dataset_dir.resolve()
    repo_root = ds_resolved.parents[1]
    if not (repo_root / ".git").exists():
        return errors
    try:
        ds_rel = ds_resolved.relative_to(repo_root).as_posix()
    except ValueError:
        return errors

    expected_paths: list[str] = [f"{ds_rel}/manifest.json"]
    for sid in sample_ids:
        expected_paths.append(f"{ds_rel}/ground_truth/{sid}.json")
        in_dir = ds_resolved / "input" / sid
        if in_dir.is_dir():
            for fpath in sorted(in_dir.rglob("*")):
                if fpath.is_file():
                    expected_paths.append(fpath.relative_to(repo_root).as_posix())

    ign = subprocess.run(
        ["git", "-C", str(repo_root), "check-ignore", "--stdin"],
        input="\n".join(expected_paths),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    ignored = [ln.strip() for ln in ign.stdout.splitlines() if ln.strip()]
    if ignored:
        errors.append(f"Dataset files matched .gitignore ({len(ignored)}): {ignored[:5]}")

    ls = subprocess.run(
        ["git", "-C", str(repo_root), "ls-files", "--", ds_rel],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if ls.returncode == 0:
        tracked = {ln.strip() for ln in ls.stdout.splitlines() if ln.strip()}
        untracked = [p for p in expected_paths if p not in tracked]
        if untracked:
            errors.append(f"Dataset files not tracked by git ({len(untracked)}): {untracked[:5]}")
    return errors


def validate_dataset(
    dataset_dir: Path,
    expected_total: int = 120,
    expected_dev: int = 40,
    expected_test: int = 80,
    expected_oss: int = 60,
    expected_controlled: int = 60,
    check_git_tracked: bool = True,
) -> ValidationReport:
    errors: list[str] = []
    manifest_path = dataset_dir / "manifest.json"
    if not manifest_path.is_file():
        return ValidationReport(ok=False, errors=[f"Missing manifest.json at {manifest_path}"])

    try:
        manifest = DatasetManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValidationError, ValueError) as exc:
        return ValidationReport(ok=False, errors=[f"Invalid manifest.json: {exc}"])

    expected_mhash = compute_manifest_sha256(
        manifest.samples,
        total_samples=manifest.total_samples,
        dev_count=manifest.dev_count,
        test_count=manifest.test_count,
        oss_count=manifest.oss_count,
        controlled_count=manifest.controlled_count,
        dataset_name=manifest.dataset_name,
        version=manifest.version,
    )
    if manifest.manifest_sha256 != expected_mhash:
        errors.append("Manifest SHA-256 mismatch")

    actual_total = len(manifest.samples)
    actual_dev = sum(1 for s in manifest.samples if s.split == "dev")
    actual_test = sum(1 for s in manifest.samples if s.split == "test")
    actual_oss = sum(1 for s in manifest.samples if s.origin == "oss")
    actual_ctrl = sum(1 for s in manifest.samples if s.origin == "controlled")

    if actual_total != expected_total or manifest.total_samples != expected_total:
        errors.append(f"Expected {expected_total} samples, got {actual_total}")
    if actual_dev != expected_dev or manifest.dev_count != expected_dev:
        errors.append(f"Expected {expected_dev} dev samples, got {actual_dev}")
    if actual_test != expected_test or manifest.test_count != expected_test:
        errors.append(f"Expected {expected_test} test samples, got {actual_test}")
    if actual_oss != expected_oss or manifest.oss_count != expected_oss:
        errors.append(f"Expected {expected_oss} OSS samples, got {actual_oss}")
    if actual_ctrl != expected_controlled or manifest.controlled_count != expected_controlled:
        errors.append(f"Expected {expected_controlled} controlled samples, got {actual_ctrl}")

    seen_ids: set[str] = set()
    seen_oss_commits: set[tuple[str, str]] = set()
    seen_source_commits: set[tuple[str, str]] = set()
    dev_pairs: set[tuple[str, str]] = set()
    test_pairs: set[tuple[str, str]] = set()
    pos_count = 0
    neg_count = 0
    strata_counts: dict[tuple[str, str, str], int] = {}

    for entry in manifest.samples:
        if entry.sample_id in seen_ids:
            errors.append(f"Duplicate sample_id: {entry.sample_id}")
            continue
        seen_ids.add(entry.sample_id)

        if entry.license not in PERMISSIVE_LICENSES:
            errors.append(f"Non-permissive license {entry.license} in {entry.sample_id}")

        sample_in_dir = dataset_dir / "input" / entry.sample_id
        gt_path = dataset_dir / "ground_truth" / f"{entry.sample_id}.json"
        meta_path = sample_in_dir / "metadata.json"
        patch_path = sample_in_dir / "diff.patch"

        if not sample_in_dir.is_dir():
            errors.append(f"Missing input dir for {entry.sample_id}")
            continue
        if not gt_path.is_file():
            errors.append(f"Missing ground truth file for {entry.sample_id}")
            continue
        if not meta_path.is_file() or not patch_path.is_file():
            errors.append(f"Missing metadata.json or diff.patch for {entry.sample_id}")
            continue

        actual_in_sha = compute_directory_sha256(sample_in_dir)
        if actual_in_sha != entry.input_sha256:
            errors.append(f"Input SHA-256 mismatch for {entry.sample_id}")

        actual_gt_sha = compute_file_sha256(gt_path)
        if actual_gt_sha != entry.ground_truth_sha256:
            errors.append(f"Ground-truth SHA-256 mismatch for {entry.sample_id}")

        try:
            raw_meta_dict = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(f"Invalid JSON metadata for {entry.sample_id}: {exc}")
            continue

        if isinstance(raw_meta_dict, dict):
            leaked_keys = _FORBIDDEN_INPUT_KEYS & set(raw_meta_dict.keys())
            if leaked_keys:
                errors.append(f"Label leakage in {entry.sample_id}/metadata.json: {sorted(leaked_keys)}")

        try:
            meta = SampleInputMetadata.model_validate(raw_meta_dict)
            gt = SampleGroundTruth.model_validate_json(gt_path.read_text(encoding="utf-8"))
        except ValidationError as exc:
            errors.append(f"Schema validation error in {entry.sample_id}: {exc}")
            continue

        if meta.sample_id != entry.sample_id or gt.sample_id != entry.sample_id:
            errors.append(f"sample_id mismatch in {entry.sample_id}")
        if meta.split != entry.split or gt.split != entry.split:
            errors.append(f"split mismatch in {entry.sample_id}")
        if meta.repo != entry.repo or gt.repo != entry.repo:
            errors.append(f"repo mismatch in {entry.sample_id}")
        if meta.origin != entry.origin or gt.origin != entry.origin:
            errors.append(f"origin mismatch in {entry.sample_id}")
        if meta.license != entry.license:
            errors.append(f"license mismatch in {entry.sample_id}")
        if gt.is_negative != entry.is_negative or gt.primary_bug_family != entry.primary_bug_family:
            errors.append(f"ground truth mismatch with manifest in {entry.sample_id}")

        if meta.origin == "oss":
            if not _SHA40_RE.match(meta.base_sha) or not _SHA40_RE.match(meta.head_sha):
                errors.append(f"OSS sample {entry.sample_id} missing 40-char commit SHA")
            if not meta.commit_url or not meta.commit_url.startswith("https://github.com/"):
                errors.append(f"OSS sample {entry.sample_id} missing GitHub commit_url")
            ckey = (meta.repo, meta.head_sha)
            if ckey in seen_oss_commits:
                errors.append(f"Duplicate OSS commit {ckey} in {entry.sample_id}")
            seen_oss_commits.add(ckey)
            if manifest.version != "1.0":
                if meta.provenance_method not in {
                    "forward_commit",
                    "bug_intro_commit",
                    "reversed_bugfix_commit",
                }:
                    errors.append(f"OSS sample {entry.sample_id} invalid provenance_method")
                if not meta.source_commit_sha or not _SHA40_RE.match(meta.source_commit_sha):
                    errors.append(f"OSS sample {entry.sample_id} missing 40-char source_commit_sha")
                else:
                    skey = (meta.repo, meta.source_commit_sha)
                    if skey in seen_source_commits:
                        errors.append(f"Duplicate source commit {skey} in {entry.sample_id}")
                    seen_source_commits.add(skey)
                if not gt.is_negative:
                    non_prod_files = [fp for fp in meta.files if _is_non_prod_path(fp)]
                    if non_prod_files:
                        errors.append(
                            f"OSS positive {entry.sample_id} includes non-prod paths: {non_prod_files}"
                        )
                    has_sem = any(not d.is_static_detectable for d in gt.defects)
                    if has_sem:
                        if meta.provenance_method not in {"bug_intro_commit", "reversed_bugfix_commit"}:
                            errors.append(
                                f"OSS semantic positive {entry.sample_id} invalid provenance_method"
                            )
                        title_desc = f"{meta.pr_title or ''}\n{meta.pr_description or ''}"
                        if _LEAKY_TITLE_RE.search(title_desc):
                            errors.append(
                                f"OSS semantic positive {entry.sample_id} title/description leaks bugfix"
                            )

        if gt.is_negative:
            neg_count += 1
            kind = "neg"
        else:
            pos_count += 1
            kind = "static_pos" if all(d.is_static_detectable for d in gt.defects) else "semantic_pos"
        s_key = (entry.split, entry.origin, kind)
        strata_counts[s_key] = strata_counts.get(s_key, 0) + 1

        target_pairs = dev_pairs if entry.split == "dev" else test_pairs
        target_pairs.add((entry.repo, entry.primary_bug_family))
        target_pairs.add((gt.repo, gt.primary_bug_family))
        for df in gt.defects:
            target_pairs.add((gt.repo, df.bug_family))

        diff_text = patch_path.read_text(encoding="utf-8")
        base_files = _load_tree_files(sample_in_dir / "base")
        head_files = _load_tree_files(sample_in_dir / "head")

        parsed = parse_unified_diff(diff_text)
        if not parsed:
            errors.append(f"Empty parsed diff in {entry.sample_id}")
            continue

        try:
            ingest = ingest_snapshot_pair(
                repo_full_name=meta.repo,
                base_files=base_files,
                head_files=head_files,
                diff_text=diff_text,
                base_sha=meta.base_sha,
                head_sha=meta.head_sha,
                policy=ReviewPolicy(max_files_limit=20, max_diff_lines=1000),
                pr_title=meta.pr_title,
                pr_description=meta.pr_description,
            )
            if ingest.is_empty:
                errors.append(f"Ingest produced empty supported changes in {entry.sample_id}")
        except InputRejectedError as exc:
            errors.append(f"Ingest rejected {entry.sample_id}: {exc}")
            continue

        for df in gt.defects:
            if meta.origin == "oss" and manifest.version != "1.0" and _is_non_prod_path(df.file_path):
                errors.append(
                    f"OSS defect {df.defect_id} targets non-prod path {df.file_path} in {entry.sample_id}"
                )
            side_map = head_files if df.diff_side == DiffSide.RIGHT else base_files
            src = side_map.get(df.file_path)
            if src is None:
                errors.append(
                    f"Defect {df.defect_id} references missing file {df.file_path} in {entry.sample_id}"
                )
                continue
            max_ln = len(src.splitlines())
            if df.end_line > max_ln:
                errors.append(
                    f"Defect {df.defect_id} line {df.end_line} > {max_ln} in {entry.sample_id}/{df.file_path}"
                )

    leaked_pairs = dev_pairs & test_pairs
    if leaked_pairs:
        sample_leak = sorted(leaked_pairs)[:5]
        errors.append(f"Split leakage detected on (repo, bug_family): {sample_leak}")

    if expected_total == 120 and manifest.version != "1.0":
        if pos_count != 60 or neg_count != 60:
            errors.append(f"Expected 60 pos / 60 neg, got {pos_count} pos / {neg_count} neg")
        ctrl_checks = (
            (("dev", "controlled", "static_pos"), 6),
            (("dev", "controlled", "semantic_pos"), 6),
            (("dev", "controlled", "neg"), 8),
            (("test", "controlled", "static_pos"), 12),
            (("test", "controlled", "semantic_pos"), 12),
            (("test", "controlled", "neg"), 16),
        )
        for key, exp_val in ctrl_checks:
            got_val = strata_counts.get(key, 0)
            if got_val != exp_val:
                errors.append(f"Controlled split mismatch for {key}: expected {exp_val}, got {got_val}")
        oss_static_total = strata_counts.get(("dev", "oss", "static_pos"), 0) + strata_counts.get(
            ("test", "oss", "static_pos"), 0
        )
        oss_sem_total = strata_counts.get(("dev", "oss", "semantic_pos"), 0) + strata_counts.get(
            ("test", "oss", "semantic_pos"), 0
        )
        if not (14 <= oss_sem_total <= 16) or (oss_static_total + oss_sem_total != 24):
            errors.append(
                f"OSS positive balance invalid: static={oss_static_total}, semantic={oss_sem_total}"
            )
        for sp in ("dev", "test"):
            if strata_counts.get((sp, "oss", "static_pos"), 0) < 1:
                errors.append(f"OSS {sp} split missing static positive sample")
            if strata_counts.get((sp, "oss", "semantic_pos"), 0) < 1:
                errors.append(f"OSS {sp} split missing semantic positive sample")

    if check_git_tracked:
        errors.extend(_check_git_tracking(dataset_dir, [e.sample_id for e in manifest.samples]))

    return ValidationReport(
        ok=len(errors) == 0,
        errors=errors,
        total_samples=actual_total,
        dev_count=actual_dev,
        test_count=actual_test,
        oss_count=actual_oss,
        controlled_count=actual_ctrl,
        positive_count=pos_count,
        negative_count=neg_count,
    )


def main() -> int:
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("datasets/pyrevbench_120")
    report = validate_dataset(target)
    print(
        f"Dataset {target}: ok={report.ok} total={report.total_samples} "
        f"(dev={report.dev_count}, test={report.test_count}, "
        f"oss={report.oss_count}, controlled={report.controlled_count}, "
        f"pos={report.positive_count}, neg={report.negative_count})"
    )
    if not report.ok:
        for err in report.errors[:20]:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
