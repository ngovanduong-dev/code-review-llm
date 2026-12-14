from __future__ import annotations

import base64
import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import httpx

from code_review_llm.diff.parser import _detect_language
from code_review_llm.domain import ChangedFile, ChangeType, InputSource, PatchStatus, ReviewPolicy
from code_review_llm.ingest.local import (
    IngestResult,
    InputRejectedError,
    _is_excluded,
    build_ingest_result,
    discover_imported_module_paths,
)

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_LINK_NEXT_RE = re.compile(r'<([^>]+)>;\s*rel="next"')
_BINARY_EXTS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".pdf",
        ".zip",
        ".gz",
        ".tar",
        ".whl",
        ".so",
        ".dll",
        ".exe",
        ".pyc",
        ".pyo",
        ".bin",
    }
)


class GitHubAPIError(RuntimeError):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(f"GitHub API HTTP {status_code}: {detail}")
        self.status_code = status_code
        self.detail = detail

    @property
    def retryable(self) -> bool:
        return self.status_code in (429, 500, 502, 503, 504)


@dataclass(frozen=True)
class GitHubConfig:
    token: str | None = None
    api_base: str = "https://api.github.com"
    timeout_seconds: float = 30.0


@dataclass(frozen=True)
class GitHubPRMetadata:
    repo_full_name: str
    pr_number: int
    title: str
    description: str | None
    base_sha: str
    head_sha: str
    merge_base_sha: str
    source_branch: str
    target_branch: str
    pr_status: str
    is_fork: bool
    head_repo_full_name: str | None


class GitHubClient:
    def __init__(
        self,
        config: GitHubConfig | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        cfg = config or GitHubConfig()
        self.api_base = cfg.api_base.rstrip("/")
        self.timeout_seconds = cfg.timeout_seconds
        self._token = cfg.token if cfg.token is not None else os.environ.get("GITHUB_TOKEN", "")
        self._client = http_client

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def _resolve_url(self, path_or_url: str) -> str:
        if path_or_url.startswith(("http://", "https://")):
            base = urlparse(self.api_base)
            parsed = urlparse(path_or_url)
            base_prefix = base.path.rstrip("/")
            valid_path = parsed.path == base.path or parsed.path.startswith(base_prefix + "/")
            if parsed.scheme != base.scheme or parsed.netloc != base.netloc or not valid_path:
                raise InputRejectedError(f"Disallowed external pagination URL: {path_or_url}")
            return path_or_url
        if not path_or_url.startswith("/"):
            path_or_url = "/" + path_or_url
        return f"{self.api_base}{path_or_url}"

    def _request(
        self,
        method: str,
        path_or_url: str,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> httpx.Response:
        url = self._resolve_url(path_or_url)
        client = self._client or httpx.Client(timeout=self.timeout_seconds)
        owns_client = self._client is None
        try:
            resp = client.request(
                method,
                url,
                headers=self._headers(),
                params=params,
                json=json_body,
                timeout=self.timeout_seconds,
            )
        finally:
            if owns_client:
                client.close()
        return resp

    def get_json(self, path_or_url: str, params: dict[str, Any] | None = None) -> Any:
        resp = self._request("GET", path_or_url, params=params)
        if resp.status_code >= 400:
            raise GitHubAPIError(resp.status_code, resp.text[:300])
        return resp.json()

    def _paginate(self, path: str, max_pages: int = 20) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        next_url: str | None = path
        params: dict[str, Any] | None = {"per_page": 100}
        pages = 0
        while next_url and pages < max_pages:
            resp = self._request("GET", next_url, params=params)
            params = None
            if resp.status_code >= 400:
                raise GitHubAPIError(resp.status_code, resp.text[:300])
            items = resp.json()
            if isinstance(items, list):
                out.extend(x for x in items if isinstance(x, dict))
            pages += 1
            link_hdr = resp.headers.get("Link", "")
            m = _LINK_NEXT_RE.search(link_hdr)
            next_url = m.group(1) if m else None
        return out

    def get_pull_request(self, repo_full_name: str, pr_number: int) -> dict[str, Any]:
        data = self.get_json(f"/repos/{repo_full_name}/pulls/{pr_number}")
        return dict(data) if isinstance(data, dict) else {}

    def get_compare_merge_base(self, repo_full_name: str, base_sha: str, head_sha: str) -> str:
        data = self.get_json(f"/repos/{repo_full_name}/compare/{base_sha}...{head_sha}")
        if isinstance(data, dict):
            mb = data.get("merge_base_commit") or {}
            if isinstance(mb, dict) and mb.get("sha"):
                return str(mb["sha"])
        return base_sha

    def list_pull_files(
        self,
        repo_full_name: str,
        pr_number: int,
        max_pages: int = 20,
    ) -> list[dict[str, Any]]:
        return self._paginate(f"/repos/{repo_full_name}/pulls/{pr_number}/files", max_pages=max_pages)

    def get_file_content(self, repo_full_name: str, rel_path: str, ref: str) -> str | None:
        encoded = quote(rel_path, safe="/")
        resp = self._request("GET", f"/repos/{repo_full_name}/contents/{encoded}", params={"ref": ref})
        if resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            raise GitHubAPIError(resp.status_code, resp.text[:300])
        try:
            data = resp.json()
        except ValueError:
            return resp.text
        if isinstance(data, dict):
            size_val = data.get("size")
            if isinstance(size_val, int) and size_val > 1_048_576:
                raise InputRejectedError(f"File exceeds 1 MiB limit: {rel_path}")
            raw_content = data.get("content")
            if isinstance(raw_content, str):
                if data.get("encoding") == "base64":
                    raw_bytes = base64.b64decode(raw_content)
                    return raw_bytes.decode("utf-8", errors="replace")
                return raw_content
        return None

    def list_issue_comments(self, repo_full_name: str, pr_number: int) -> list[dict[str, Any]]:
        return self._paginate(f"/repos/{repo_full_name}/issues/{pr_number}/comments", max_pages=10)

    def create_issue_comment(self, repo_full_name: str, pr_number: int, body: str) -> dict[str, Any]:
        resp = self._request(
            "POST",
            f"/repos/{repo_full_name}/issues/{pr_number}/comments",
            json_body={"body": body},
        )
        if resp.status_code >= 400:
            raise GitHubAPIError(resp.status_code, resp.text[:300])
        return dict(resp.json())

    def update_issue_comment(self, repo_full_name: str, comment_id: str | int, body: str) -> dict[str, Any]:
        resp = self._request(
            "PATCH",
            f"/repos/{repo_full_name}/issues/comments/{comment_id}",
            json_body={"body": body},
        )
        if resp.status_code >= 400:
            raise GitHubAPIError(resp.status_code, resp.text[:300])
        return dict(resp.json())

    def list_review_comments(self, repo_full_name: str, pr_number: int) -> list[dict[str, Any]]:
        return self._paginate(f"/repos/{repo_full_name}/pulls/{pr_number}/comments", max_pages=10)

    def create_review_comment(
        self,
        repo_full_name: str,
        pr_number: int,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        resp = self._request(
            "POST",
            f"/repos/{repo_full_name}/pulls/{pr_number}/comments",
            json_body=payload,
        )
        if resp.status_code >= 400:
            raise GitHubAPIError(resp.status_code, resp.text[:300])
        return dict(resp.json())

    def list_pull_reviews(self, repo_full_name: str, pr_number: int) -> list[dict[str, Any]]:
        return self._paginate(f"/repos/{repo_full_name}/pulls/{pr_number}/reviews", max_pages=10)

    def create_pull_review(
        self,
        repo_full_name: str,
        pr_number: int,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        resp = self._request(
            "POST",
            f"/repos/{repo_full_name}/pulls/{pr_number}/reviews",
            json_body=payload,
        )
        if resp.status_code >= 400:
            raise GitHubAPIError(resp.status_code, resp.text[:300])
        return dict(resp.json())


def _validate_rel_path(path: str) -> None:
    if not path or "\x00" in path or ".." in Path(path).parts or os.path.isabs(path):
        raise InputRejectedError(f"Unsafe GitHub PR file path rejected: {path}")


def _build_git_patch_block(
    old_path: str | None,
    new_path: str | None,
    change_type: ChangeType,
    patch: str,
) -> str:
    if change_type == ChangeType.ADDED and new_path:
        header = [
            f"diff --git a/{new_path} b/{new_path}",
            "new file mode 100644",
            "--- /dev/null",
            f"+++ b/{new_path}",
        ]
    elif change_type == ChangeType.DELETED and old_path:
        header = [
            f"diff --git a/{old_path} b/{old_path}",
            "deleted file mode 100644",
            f"--- a/{old_path}",
            "+++ /dev/null",
        ]
    elif change_type == ChangeType.RENAMED and old_path and new_path:
        header = [
            f"diff --git a/{old_path} b/{new_path}",
            "similarity index 90%",
            f"rename from {old_path}",
            f"rename to {new_path}",
            f"--- a/{old_path}",
            f"+++ b/{new_path}",
        ]
    else:
        a_p = old_path or new_path or ""
        b_p = new_path or old_path or ""
        header = [f"diff --git a/{a_p} b/{b_p}", f"--- a/{a_p}", f"+++ b/{b_p}"]
    return "\n".join(header) + "\n" + patch.rstrip("\n")


def ingest_github_pr(
    repo_full_name: str,
    pr_number: int,
    client: GitHubClient | None = None,
    policy: ReviewPolicy | None = None,
    allow_fork_prs: bool = False,
) -> tuple[IngestResult, GitHubPRMetadata]:
    if not _REPO_RE.match(repo_full_name):
        raise InputRejectedError(f"Invalid GitHub repository slug: {repo_full_name}")
    if pr_number <= 0:
        raise InputRejectedError(f"PR number must be positive: {pr_number}")

    gh = client or GitHubClient()
    pol = policy or ReviewPolicy()

    try:
        pr_data = gh.get_pull_request(repo_full_name, pr_number)
    except (GitHubAPIError, httpx.HTTPError) as exc:
        raise InputRejectedError(f"Failed to fetch PR metadata: {exc}") from exc

    base_obj = pr_data.get("base") or {}
    head_obj = pr_data.get("head") or {}
    base_sha = str(base_obj.get("sha") or "")
    head_sha = str(head_obj.get("sha") or "")
    if not base_sha or not head_sha:
        raise InputRejectedError("PR metadata missing base or head SHA")

    head_repo = head_obj.get("repo") if isinstance(head_obj.get("repo"), dict) else None
    head_repo_full = str(head_repo.get("full_name")) if head_repo and head_repo.get("full_name") else None
    is_fork = head_repo_full is None or head_repo_full.lower() != repo_full_name.lower()
    if is_fork and not allow_fork_prs:
        raise InputRejectedError(f"Fork PRs are blocked by policy for {repo_full_name}#{pr_number}")

    try:
        merge_base_sha = gh.get_compare_merge_base(repo_full_name, base_sha, head_sha)
        pr_files = gh.list_pull_files(repo_full_name, pr_number)
    except (GitHubAPIError, httpx.HTTPError) as exc:
        raise InputRejectedError(f"Failed to fetch PR diff details: {exc}") from exc

    pr_state = str(pr_data.get("state") or "open").upper()
    pr_status = (
        "MERGED"
        if pr_data.get("merged") or pr_data.get("merged_at")
        else ("CLOSED" if pr_state == "CLOSED" else "OPEN")
    )
    meta = GitHubPRMetadata(
        repo_full_name=repo_full_name,
        pr_number=pr_number,
        title=str(pr_data.get("title") or f"PR #{pr_number}"),
        description=str(pr_data["body"]) if pr_data.get("body") is not None else None,
        base_sha=base_sha,
        head_sha=head_sha,
        merge_base_sha=merge_base_sha,
        source_branch=str(head_obj.get("ref") or "head"),
        target_branch=str(base_obj.get("ref") or "main"),
        pr_status=pr_status,
        is_fork=is_fork,
        head_repo_full_name=head_repo_full,
    )

    diff_blocks: list[str] = []
    base_contents: dict[str, str] = {}
    head_contents: dict[str, str] = {}
    unpatched_files: list[ChangedFile] = []

    for item in pr_files:
        filename = str(item.get("filename") or "")
        _validate_rel_path(filename)
        raw_prev = item.get("previous_filename")
        if raw_prev is not None:
            _validate_rel_path(str(raw_prev))
        status_str = str(item.get("status") or "modified").lower()
        if status_str == "added":
            ctype = ChangeType.ADDED
            old_p: str | None = None
            new_p: str | None = filename
        elif status_str in ("removed", "deleted"):
            ctype = ChangeType.DELETED
            old_p = filename
            new_p = None
        elif status_str == "renamed":
            ctype = ChangeType.RENAMED
            old_p = str(raw_prev) if raw_prev else filename
            new_p = filename
        else:
            ctype = ChangeType.MODIFIED
            old_p = filename
            new_p = filename

        disp = new_p or old_p or ""
        patch = item.get("patch")
        is_py = disp.lower().endswith((".py", ".pyi"))
        excluded = _is_excluded(disp, pol.exclude_globs)

        if isinstance(patch, str) and patch.strip():
            diff_blocks.append(_build_git_patch_block(old_p, new_p, ctype, patch))
            if is_py and not excluded:
                try:
                    if old_p:
                        b_txt = gh.get_file_content(repo_full_name, old_p, merge_base_sha)
                        if b_txt is not None:
                            base_contents[old_p] = b_txt
                    if new_p:
                        h_txt = gh.get_file_content(repo_full_name, new_p, head_sha)
                        if h_txt is not None:
                            head_contents[new_p] = h_txt
                except (GitHubAPIError, httpx.HTTPError) as exc:
                    raise InputRejectedError(f"Failed to fetch file content for {disp}: {exc}") from exc
        else:
            add_c = int(item.get("additions") or 0)
            del_c = int(item.get("deletions") or 0)
            ext = Path(disp).suffix.lower()
            if excluded or not is_py:
                is_bin = ext in _BINARY_EXTS
                unpatched_files.append(
                    ChangedFile(
                        old_path=old_p,
                        new_path=new_p,
                        change_type=ctype,
                        patch_status=PatchStatus.BINARY if is_bin else PatchStatus.OUT_OF_SCOPE,
                        language="Binary" if is_bin else _detect_language(disp),
                        additions_count=add_c,
                        deletions_count=del_c,
                        is_supported=False,
                    )
                )
            else:
                p_status = (
                    PatchStatus.HAS_PATCH
                    if ctype == ChangeType.RENAMED and add_c == 0 and del_c == 0
                    else PatchStatus.MISSING_PATCH
                )
                unpatched_files.append(
                    ChangedFile(
                        old_path=old_p,
                        new_path=new_p,
                        change_type=ctype,
                        patch_status=p_status,
                        language="Python",
                        additions_count=add_c,
                        deletions_count=del_c,
                        is_supported=True,
                    )
                )

    if head_contents:
        extra_fetched = 0
        for cand_path in discover_imported_module_paths(head_contents):
            if extra_fetched >= 8:
                break
            if cand_path in head_contents or _is_excluded(cand_path, pol.exclude_globs):
                continue
            try:
                _validate_rel_path(cand_path)
                c_txt = gh.get_file_content(repo_full_name, cand_path, head_sha)
            except (GitHubAPIError, httpx.HTTPError, InputRejectedError):
                continue
            if c_txt is not None and len(c_txt.encode("utf-8")) <= 65_536:
                head_contents[cand_path] = c_txt
                extra_fetched += 1

    combined_diff = "\n".join(diff_blocks)
    result = build_ingest_result(
        repo_full_name=repo_full_name,
        input_source=InputSource.GITHUB_PR,
        base_sha=base_sha,
        head_sha=head_sha,
        merge_base_sha=merge_base_sha,
        diff_text=combined_diff,
        base_contents=base_contents,
        head_contents=head_contents,
        policy=pol,
        pr_number=pr_number,
        pr_title=meta.title,
        pr_description=meta.description,
    )

    if unpatched_files:
        supported_total = sum(1 for cf in result.snapshot.files if cf.is_supported) + sum(
            1 for cf in unpatched_files if cf.is_supported
        )
        if supported_total > pol.max_files_limit:
            raise InputRejectedError(
                f"Supported file count {supported_total} exceeds max_files_limit={pol.max_files_limit}"
            )
        all_files = list(result.snapshot.files) + unpatched_files
        extra_hash_seed = "|".join(
            f"{f.display_path}:{f.patch_status.value}:{f.additions_count}:{f.deletions_count}"
            for f in unpatched_files
        )
        full_hash = hashlib.sha256(f"{combined_diff}\n{extra_hash_seed}".encode()).hexdigest()
        updated_snap = result.snapshot.model_copy(
            update={
                "diff_hash": full_hash,
                "total_files": len(all_files),
                "total_additions": sum(f.additions_count for f in all_files),
                "total_deletions": sum(f.deletions_count for f in all_files),
                "files": all_files,
            }
        )
        extra_skipped = [f.display_path for f in unpatched_files if not f.is_supported]
        result = IngestResult(
            snapshot=updated_snap,
            parsed_files=result.parsed_files,
            base_contents=result.base_contents,
            head_contents=result.head_contents,
            skipped_files=result.skipped_files + extra_skipped,
        )

    return result, meta
