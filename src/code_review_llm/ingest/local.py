from __future__ import annotations

import ast
import difflib
import fnmatch
import hashlib
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from code_review_llm.diff import ParsedFileDiff, parse_unified_diff
from code_review_llm.domain import ChangedFile, CodeSnapshot, InputSource, PatchStatus, ReviewPolicy

_STDLIB_MODULES = sys.stdlib_module_names
_CONTEXT_IGNORED_DIRS = frozenset({".git", ".venv", "__pycache__", "node_modules", ".mypy_cache"})
_MAX_EXTRA_CONTEXT_FILES = 32
_MAX_EXTRA_FILE_BYTES = 65_536
_MAX_EXTRA_TOTAL_BYTES = 524_288


class InputRejectedError(ValueError):
    pass


@dataclass
class IngestResult:
    snapshot: CodeSnapshot
    parsed_files: list[ParsedFileDiff]
    base_contents: dict[str, str] = field(default_factory=dict)
    head_contents: dict[str, str] = field(default_factory=dict)
    skipped_files: list[str] = field(default_factory=list)

    @property
    def is_empty(self) -> bool:
        return not any(
            cf.is_supported and cf.patch_status == PatchStatus.HAS_PATCH for cf in self.snapshot.files
        )


def safe_resolve_under_root(root: Path, rel_path: str) -> Path:
    if not rel_path or "\x00" in rel_path or os.path.isabs(rel_path) or Path(rel_path).is_absolute():
        raise InputRejectedError(f"Invalid path: {rel_path}")
    root_resolved = root.resolve(strict=True)
    candidate = root_resolved / rel_path
    try:
        resolved = candidate.resolve(strict=False)
    except OSError as exc:
        raise InputRejectedError(f"Unresolvable path: {rel_path}") from exc
    if not resolved.is_relative_to(root_resolved):
        raise InputRejectedError(f"Path escapes repository root: {rel_path}")
    return resolved


def _is_excluded(path: str, globs: list[str]) -> bool:
    norm = path.replace("\\", "/")
    return any(fnmatch.fnmatchcase(norm, pat.replace("\\", "/")) for pat in globs)


def discover_imported_module_paths(sources: dict[str, str]) -> list[str]:
    candidates: list[str] = []
    seen: set[str] = set()

    def _add_mod(mod_parts: list[str]) -> None:
        if not mod_parts:
            return
        rel = "/".join(mod_parts)
        for cand in (f"{rel}.py", f"{rel}/__init__.py", f"src/{rel}.py", f"src/{rel}/__init__.py"):
            if cand not in seen and cand not in sources:
                seen.add(cand)
                candidates.append(cand)

    for path, src in sorted(sources.items()):
        if not path.endswith((".py", ".pyi")) or not src.strip():
            continue
        try:
            tree = ast.parse(src, filename=path)
        except SyntaxError:
            continue
        pkg_parts = list(Path(path.replace("\\", "/")).parts[:-1])
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top in _STDLIB_MODULES:
                        continue
                    _add_mod(alias.name.split("."))
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    up = node.level - 1
                    base = pkg_parts[: len(pkg_parts) - up] if up <= len(pkg_parts) else []
                    mod_parts = list(base) + (node.module.split(".") if node.module else [])
                    _add_mod(mod_parts)
                    for alias in node.names:
                        if alias.name != "*":
                            _add_mod(mod_parts + [alias.name])
                elif node.module:
                    top = node.module.split(".")[0]
                    if top in _STDLIB_MODULES:
                        continue
                    mod_parts = node.module.split(".")
                    _add_mod(mod_parts)
                    for alias in node.names:
                        if alias.name != "*":
                            _add_mod(mod_parts + [alias.name])
    return candidates


def _run_git(repo_dir: Path, args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def _git_show_text(repo_dir: Path, rev: str, path: str) -> str | None:
    proc = _run_git(repo_dir, ["show", f"{rev}:{path}"], check=False)
    if proc.returncode != 0:
        return None
    return proc.stdout


def _build_unified_diff_from_pair(base_files: dict[str, str], head_files: dict[str, str]) -> str:
    all_paths = sorted(set(base_files) | set(head_files))
    chunks: list[str] = []
    for p in all_paths:
        old_txt = base_files.get(p)
        new_txt = head_files.get(p)
        if old_txt == new_txt:
            continue
        old_lines = (old_txt or "").splitlines(keepends=True)
        new_lines = (new_txt or "").splitlines(keepends=True)
        from_file = "/dev/null" if old_txt is None else f"a/{p}"
        to_file = "/dev/null" if new_txt is None else f"b/{p}"
        header = f"diff --git a/{p} b/{p}\n"
        udiff = "".join(
            difflib.unified_diff(
                old_lines,
                new_lines,
                fromfile=from_file,
                tofile=to_file,
            )
        )
        if udiff:
            chunks.append(header + udiff)
    return "\n".join(chunks)


def build_ingest_result(
    repo_full_name: str,
    input_source: InputSource,
    base_sha: str,
    head_sha: str,
    merge_base_sha: str,
    diff_text: str,
    base_contents: dict[str, str],
    head_contents: dict[str, str],
    policy: ReviewPolicy | None = None,
    pr_number: int | None = None,
    pr_title: str | None = None,
    pr_description: str | None = None,
) -> IngestResult:
    pol = policy or ReviewPolicy()
    parsed = parse_unified_diff(diff_text)
    diff_hash = hashlib.sha256(diff_text.encode("utf-8")).hexdigest()

    domain_files: list[ChangedFile] = []
    kept_parsed: list[ParsedFileDiff] = []
    skipped: list[str] = []
    supported_count = 0
    supported_diff_lines = 0
    total_snapshot_bytes = 0
    per_file_cap = 1_048_576

    for pf in parsed:
        disp = pf.display_path
        if disp and ("\x00" in disp or ".." in Path(disp).parts or os.path.isabs(disp)):
            raise InputRejectedError(f"Unsafe diff path rejected: {disp}")

        b_txt = base_contents.get(pf.old_path) if pf.old_path else None
        h_txt = head_contents.get(pf.new_path) if pf.new_path else None
        old_lc = len(b_txt.splitlines()) if b_txt is not None else 0
        new_lc = len(h_txt.splitlines()) if h_txt is not None else 0

        dom = pf.to_domain(old_line_count=old_lc, new_line_count=new_lc)
        if _is_excluded(disp, pol.exclude_globs) or not dom.is_supported:
            dom = dom.model_copy(
                update={
                    "is_supported": False,
                    "patch_status": PatchStatus.BINARY if pf.is_binary else PatchStatus.OUT_OF_SCOPE,
                }
            )
            skipped.append(disp)
            domain_files.append(dom)
            continue

        f_bytes = len((b_txt or "").encode("utf-8")) + len((h_txt or "").encode("utf-8"))
        if (
            len((h_txt or "").encode("utf-8")) > per_file_cap
            or len((b_txt or "").encode("utf-8")) > per_file_cap
        ):
            raise InputRejectedError(f"File exceeds 1 MiB limit: {disp}")
        total_snapshot_bytes += f_bytes
        if total_snapshot_bytes > pol.max_snapshot_bytes:
            raise InputRejectedError(
                f"Snapshot size {total_snapshot_bytes} exceeds max_snapshot_bytes={pol.max_snapshot_bytes}"
            )

        supported_count += 1
        if supported_count > pol.max_files_limit:
            raise InputRejectedError(
                f"Supported file count {supported_count} exceeds max_files_limit={pol.max_files_limit}"
            )
        supported_diff_lines += pf.additions_count + pf.deletions_count
        if supported_diff_lines > pol.max_diff_lines:
            raise InputRejectedError(
                f"Changed line count {supported_diff_lines} exceeds max_diff_lines={pol.max_diff_lines}"
            )

        domain_files.append(dom)
        kept_parsed.append(pf)

    snapshot = CodeSnapshot(
        repo_full_name=repo_full_name,
        input_source=input_source,
        base_commit_sha=base_sha,
        head_commit_sha=head_sha,
        merge_base_sha=merge_base_sha,
        diff_hash=diff_hash,
        total_files=len(domain_files),
        total_additions=sum(f.additions_count for f in domain_files),
        total_deletions=sum(f.deletions_count for f in domain_files),
        files=domain_files,
        pr_number=pr_number,
        pr_title=pr_title,
        pr_description=pr_description,
    )
    clean_base = {k: v for k, v in base_contents.items() if not _is_excluded(k, pol.exclude_globs)}
    clean_head = {k: v for k, v in head_contents.items() if not _is_excluded(k, pol.exclude_globs)}
    return IngestResult(
        snapshot=snapshot,
        parsed_files=kept_parsed,
        base_contents=clean_base,
        head_contents=clean_head,
        skipped_files=skipped,
    )


def ingest_snapshot_pair(
    repo_full_name: str,
    base_files: dict[str, str],
    head_files: dict[str, str],
    diff_text: str | None = None,
    base_sha: str | None = None,
    head_sha: str | None = None,
    merge_base_sha: str | None = None,
    policy: ReviewPolicy | None = None,
    pr_number: int | None = None,
    pr_title: str | None = None,
    pr_description: str | None = None,
    input_source: InputSource = InputSource.LOCAL_CLI,
) -> IngestResult:
    for p in set(base_files) | set(head_files):
        if "\x00" in p or ".." in Path(p).parts or os.path.isabs(p):
            raise InputRejectedError(f"Unsafe snapshot path rejected: {p}")
    effective_diff = (
        diff_text if diff_text is not None else _build_unified_diff_from_pair(base_files, head_files)
    )
    b_sha = base_sha or hashlib.sha256(str(sorted(base_files.items())).encode("utf-8")).hexdigest()
    h_sha = head_sha or hashlib.sha256(str(sorted(head_files.items())).encode("utf-8")).hexdigest()
    mb_sha = merge_base_sha or b_sha
    return build_ingest_result(
        repo_full_name=repo_full_name,
        input_source=input_source,
        base_sha=b_sha,
        head_sha=h_sha,
        merge_base_sha=mb_sha,
        diff_text=effective_diff,
        base_contents=dict(base_files),
        head_contents=dict(head_files),
        policy=policy,
        pr_number=pr_number,
        pr_title=pr_title,
        pr_description=pr_description,
    )


def ingest_local_repo(
    repo_dir: Path,
    base_ref: str = "HEAD~1",
    head_ref: str = "HEAD",
    include_working_tree: bool = False,
    repo_full_name: str | None = None,
    policy: ReviewPolicy | None = None,
) -> IngestResult:
    if base_ref.startswith("-") or head_ref.startswith("-"):
        raise InputRejectedError("Git ref must not start with '-'")
    root = repo_dir.resolve(strict=True)
    try:
        base_sha = _run_git(root, ["rev-parse", base_ref]).stdout.strip()
        if include_working_tree:
            head_base_sha = _run_git(root, ["rev-parse", "HEAD"]).stdout.strip()
            merge_base_sha = _run_git(root, ["merge-base", base_sha, head_base_sha]).stdout.strip()
            diff_text = _run_git(root, ["diff", "--no-ext-diff", "--unified=3", merge_base_sha]).stdout
            head_sha = f"WT-{hashlib.sha256(diff_text.encode('utf-8')).hexdigest()[:12]}"
        else:
            head_sha = _run_git(root, ["rev-parse", head_ref]).stdout.strip()
            merge_base_sha = _run_git(root, ["merge-base", base_sha, head_sha]).stdout.strip()
            diff_text = _run_git(
                root, ["diff", "--no-ext-diff", "--unified=3", merge_base_sha, head_sha]
            ).stdout
    except subprocess.CalledProcessError as exc:
        raise InputRejectedError(f"Git inspection failed: {exc.stderr.strip()}") from exc

    pol = policy or ReviewPolicy()
    parsed = parse_unified_diff(diff_text)
    base_contents: dict[str, str] = {}
    head_contents: dict[str, str] = {}
    for pf in parsed:
        if _is_excluded(pf.display_path, pol.exclude_globs):
            continue
        if pf.old_path:
            safe_resolve_under_root(root, pf.old_path)
            b_txt = _git_show_text(root, merge_base_sha, pf.old_path)
            if b_txt is not None:
                base_contents[pf.old_path] = b_txt
        if pf.new_path:
            target = safe_resolve_under_root(root, pf.new_path)
            if include_working_tree:
                if target.is_file():
                    head_contents[pf.new_path] = target.read_text(encoding="utf-8", errors="replace")
            else:
                h_txt = _git_show_text(root, head_sha, pf.new_path)
                if h_txt is not None:
                    head_contents[pf.new_path] = h_txt

    if head_contents:
        if include_working_tree:
            repo_py = []
            for fp in sorted(root.rglob("*.py*")):
                if not fp.is_file() or not fp.name.endswith((".py", ".pyi")):
                    continue
                rel = fp.relative_to(root).as_posix()
                if any(part in _CONTEXT_IGNORED_DIRS for part in Path(rel).parts):
                    continue
                repo_py.append(rel)
        else:
            ls_proc = _run_git(root, ["ls-tree", "-r", "--name-only", head_sha], check=False)
            repo_py = [
                ln.strip() for ln in ls_proc.stdout.splitlines() if ln.strip().endswith((".py", ".pyi"))
            ]
        imported_order = discover_imported_module_paths(head_contents)
        imported_rank = {p: i for i, p in enumerate(imported_order)}
        changed_dirs = {str(Path(p).parent).replace("\\", "/") for p in head_contents}
        candidates = [p for p in repo_py if p not in head_contents and not _is_excluded(p, pol.exclude_globs)]
        candidates.sort(
            key=lambda p: (
                0
                if p in imported_rank
                else (1 if str(Path(p).parent).replace("\\", "/") in changed_dirs else 2),
                imported_rank.get(p, 999999),
                p,
            )
        )
        loaded_extra = 0
        loaded_bytes = 0
        for rel in candidates:
            if loaded_extra >= _MAX_EXTRA_CONTEXT_FILES or loaded_bytes >= _MAX_EXTRA_TOTAL_BYTES:
                break
            try:
                target = safe_resolve_under_root(root, rel)
            except InputRejectedError:
                continue
            if include_working_tree:
                if not target.is_file():
                    continue
                txt: str | None = target.read_text(encoding="utf-8", errors="replace")
            else:
                txt = _git_show_text(root, head_sha, rel)
            if txt is None:
                continue
            raw_len = len(txt.encode("utf-8"))
            if raw_len > _MAX_EXTRA_FILE_BYTES or loaded_bytes + raw_len > _MAX_EXTRA_TOTAL_BYTES:
                continue
            head_contents[rel] = txt
            loaded_extra += 1
            loaded_bytes += raw_len

    name = repo_full_name or f"local/{root.name}"
    return build_ingest_result(
        repo_full_name=name,
        input_source=InputSource.LOCAL_CLI,
        base_sha=base_sha,
        head_sha=head_sha,
        merge_base_sha=merge_base_sha,
        diff_text=diff_text,
        base_contents=base_contents,
        head_contents=head_contents,
        policy=pol,
    )
