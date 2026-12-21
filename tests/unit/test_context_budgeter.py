from code_review_llm.context import estimate_tokens, pack_context_batches, pack_context_budget
from code_review_llm.domain import ContextPolicy, ReviewPolicy
from code_review_llm.ingest import ingest_snapshot_pair


def test_estimate_tokens_handles_empty_and_short_text() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens("a") == 1
    assert estimate_tokens("abcd") == 1
    assert estimate_tokens("abcde") == 2


def test_deleted_python_file_indexes_base_contents() -> None:
    deleted_src = "def removed_helper(x: int) -> int:\n    return x + 42\n"
    ing = ingest_snapshot_pair(
        "org/demo",
        base_files={"deleted.py": deleted_src},
        head_files={},
    )
    bundle = pack_context_budget(
        ing.parsed_files,
        ing.base_contents,
        ing.head_contents,
        ContextPolicy.DIFF_AST,
        ReviewPolicy(max_input_tokens=4000),
    )
    assert bundle.is_full_coverage is True
    assert len(bundle.chunks) == 1
    assert bundle.chunks[0].file_path == "deleted.py"
    assert bundle.chunks[0].ast_symbol_name == "removed_helper"


def test_single_pass_trims_ast_context_when_diff_fits() -> None:
    body = "\n".join(f"    val_{i} = helper({i})" for i in range(45))
    base_src = (
        f"def helper(n: int) -> int:\n    return n * 2\n\ndef compute() -> int:\n{body}\n    return 0\n"
    )
    head_src = base_src.replace("return 0", "return 1")
    ing = ingest_snapshot_pair(
        "org/demo",
        base_files={"mod.py": base_src},
        head_files={"mod.py": head_src},
    )
    diff_only = pack_context_budget(
        ing.parsed_files,
        ing.base_contents,
        ing.head_contents,
        ContextPolicy.DIFF_ONLY,
        ReviewPolicy(max_input_tokens=4000),
        prompt_overhead_tokens=500,
    )
    diff_ast = pack_context_budget(
        ing.parsed_files,
        ing.base_contents,
        ing.head_contents,
        ContextPolicy.DIFF_AST,
        ReviewPolicy(max_input_tokens=4000),
        prompt_overhead_tokens=500,
    )
    assert diff_ast.total_estimated_tokens > diff_only.total_estimated_tokens
    tight_budget = diff_only.total_estimated_tokens + 10
    trimmed = pack_context_budget(
        ing.parsed_files,
        ing.base_contents,
        ing.head_contents,
        ContextPolicy.DIFF_AST,
        ReviewPolicy(max_input_tokens=tight_budget),
        prompt_overhead_tokens=500,
    )
    assert trimmed.is_full_coverage is False
    assert len(trimmed.chunks) == 1
    assert trimmed.chunks[0].selection_reason == "budget-trimmed-to-diff"
    assert trimmed.chunks[0].ast_context_text is None
    assert any("Trimmed AST context" in w for w in trimmed.warnings)


def test_pack_context_batches_empty_files_returns_single_empty_bundle() -> None:
    bundles = pack_context_batches(
        [],
        {},
        {},
        ContextPolicy.DIFF_AST,
        ReviewPolicy(max_input_tokens=2000),
    )
    assert len(bundles) == 1
    assert bundles[0].chunks == []
    assert bundles[0].is_full_coverage is True


def test_pack_context_batches_splits_multiple_files_into_full_coverage_batches() -> None:
    base_files: dict[str, str] = {}
    head_files: dict[str, str] = {}
    for idx in range(3):
        lines = "\n".join(f"    x{j} = {j}" for j in range(12))
        b = f"def fn_{idx}():\n{lines}\n    return 0\n"
        h = b.replace("return 0", f"return {idx + 1}")
        base_files[f"m{idx}.py"] = b
        head_files[f"m{idx}.py"] = h

    ing = ingest_snapshot_pair("org/demo", base_files=base_files, head_files=head_files)
    full_single = pack_context_budget(
        ing.parsed_files,
        ing.base_contents,
        ing.head_contents,
        ContextPolicy.DIFF_AST,
        ReviewPolicy(max_input_tokens=10000),
        prompt_overhead_tokens=100,
    )
    per_chunk = max(c.estimated_tokens for c in full_single.chunks)
    batch_budget = 100 + per_chunk + 20
    batches = pack_context_batches(
        ing.parsed_files,
        ing.base_contents,
        ing.head_contents,
        ContextPolicy.DIFF_AST,
        ReviewPolicy(max_input_tokens=batch_budget),
        prompt_overhead_tokens=100,
        max_batches=4,
    )
    assert len(batches) >= 2
    assert all(b.is_full_coverage for b in batches)
    packed_files = [c.file_path for b in batches for c in b.chunks]
    assert sorted(packed_files) == ["m0.py", "m1.py", "m2.py"]


def test_pack_context_batches_max_batches_trims_and_omits_trailing_chunks() -> None:
    base_files: dict[str, str] = {}
    head_files: dict[str, str] = {}
    for idx in range(4):
        body = "\n".join(f"    step_{j} = {j}" for j in range(25))
        b = f"def worker_{idx}():\n{body}\n    return 0\n"
        h = b.replace("return 0", f"return {idx + 1}")
        base_files[f"f{idx}.py"] = b
        head_files[f"f{idx}.py"] = h

    ing = ingest_snapshot_pair("org/demo", base_files=base_files, head_files=head_files)
    diff_probe = pack_context_budget(
        ing.parsed_files,
        ing.base_contents,
        ing.head_contents,
        ContextPolicy.DIFF_ONLY,
        ReviewPolicy(max_input_tokens=10000),
        prompt_overhead_tokens=100,
    )
    ast_probe = pack_context_budget(
        ing.parsed_files,
        ing.base_contents,
        ing.head_contents,
        ContextPolicy.DIFF_AST,
        ReviewPolicy(max_input_tokens=10000),
        prompt_overhead_tokens=100,
    )
    one_diff = diff_probe.chunks[0].estimated_tokens
    one_ast = ast_probe.chunks[0].estimated_tokens
    assert one_ast > one_diff

    # Fits 1 full AST chunk + 1 trimmed diff-only chunk inside batch 2, while omitting the 4th chunk.
    cap_budget = 100 + one_ast + one_diff + 1
    batches = pack_context_batches(
        ing.parsed_files,
        ing.base_contents,
        ing.head_contents,
        ContextPolicy.DIFF_AST,
        ReviewPolicy(max_input_tokens=cap_budget),
        prompt_overhead_tokens=100,
        max_batches=2,
    )
    assert len(batches) == 2
    assert batches[-1].is_full_coverage is False
    all_reasons = [c.selection_reason for b in batches for c in b.chunks]
    assert "budget-trimmed-to-diff" in all_reasons
    assert any("Omitted" in w for w in batches[-1].warnings)
    assert batches[-1].omitted_files


def test_pack_context_batches_all_chunks_oversized_falls_back_to_single() -> None:
    huge = "def huge():\n" + "\n".join(f"    v{i} = {i}" for i in range(60)) + "\n"
    ing = ingest_snapshot_pair(
        "org/demo",
        base_files={"a.py": "def huge():\n    pass\n", "b.py": "def huge():\n    pass\n"},
        head_files={"a.py": huge, "b.py": huge},
    )
    batches = pack_context_batches(
        ing.parsed_files,
        ing.base_contents,
        ing.head_contents,
        ContextPolicy.DIFF_AST,
        ReviewPolicy(max_input_tokens=110),
        prompt_overhead_tokens=100,
        max_batches=4,
    )
    assert len(batches) == 1
    assert batches[0].is_full_coverage is False
    assert batches[0].omitted_files == ["a.py", "b.py"]
