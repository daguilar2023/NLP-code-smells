"""Shared clone and AST utilities for the dataset pipeline."""

from __future__ import annotations

import argparse
import ast
import io
import os
import shutil
import subprocess
import tokenize
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

EXCLUDED_DIRS = {
    ".git",
    ".venv",
    "venv",
    "env",
    "__pycache__",
    "build",
    "dist",
    "site-packages",
    "node_modules",
    ".tox",
    ".eggs",
    ".mypy_cache",
    ".pytest_cache",
}


@dataclass
class CloneStats:
    py_files: int
    functions: int
    avg_func_loc: float


@dataclass
class FunctionRecord:
    file_path: str
    function_name: str
    qualified_name: str
    class_name: str
    is_async: bool
    is_method: bool
    is_nested: bool
    start_line: int
    end_line: int
    function_loc: int
    body_loc: int
    statement_count: int
    decorator_count: int
    docstring_present: bool
    param_count_total: int
    param_count_effective: int
    positional_only_param_count: int
    positional_param_count: int
    keyword_only_param_count: int
    default_param_count: int
    has_vararg: bool
    has_kwarg: bool
    has_return_annotation: bool
    source: str


def str2bool(value: str | bool) -> bool:
    if isinstance(value, bool):
        return value
    value = value.strip().lower()
    if value in {"1", "true", "t", "yes", "y"}:
        return True
    if value in {"0", "false", "f", "no", "n"}:
        return False
    raise argparse.ArgumentTypeError(f"Cannot parse boolean value: {value}")


def repo_dir_name(full_name: str) -> str:
    return full_name.replace("/", "__")


def cleanup_repo_dir(repo_dir: Path) -> None:
    shutil.rmtree(repo_dir, ignore_errors=True)


def is_excluded_dir(name: str) -> bool:
    return name in EXCLUDED_DIRS


def iter_python_files(repo_dir: Path) -> Iterator[Path]:
    for root, dirnames, filenames in os.walk(repo_dir):
        dirnames[:] = [dirname for dirname in dirnames if not is_excluded_dir(dirname)]
        for filename in filenames:
            if filename.endswith(".py"):
                yield Path(root) / filename


def _is_docstring_expr(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Expr)
        and isinstance(getattr(node, "value", None), ast.Constant)
        and isinstance(node.value.value, str)
    )


def _strip_docstring_from_snippet(
    snippet_lines: list[str],
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    start_line: int,
) -> list[str]:
    if not node.body or not _is_docstring_expr(node.body[0]):
        return snippet_lines

    doc_node = node.body[0]
    doc_start = getattr(doc_node, "lineno", None)
    doc_end = getattr(doc_node, "end_lineno", doc_start)
    if doc_start is None or doc_end is None:
        return snippet_lines

    cleaned = snippet_lines[:]
    for line_number in range(doc_start, doc_end + 1):
        relative_index = line_number - start_line
        if 0 <= relative_index < len(cleaned):
            cleaned[relative_index] = ""
    return cleaned


def _strip_comments_from_source(source: str) -> str:
    try:
        tokens = tokenize.generate_tokens(io.StringIO(source).readline)
        cleaned_tokens = [token for token in tokens if token.type != tokenize.COMMENT]
        return tokenize.untokenize(cleaned_tokens)
    except (tokenize.TokenError, IndentationError):
        return source


def _build_function_source(
    source_lines: list[str],
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    strip_comments: bool,
    strip_docstrings: bool,
) -> str:
    start_line = getattr(node, "lineno", None)
    end_line = getattr(node, "end_lineno", None)
    if start_line is None:
        return ""
    if end_line is None:
        end_line = start_line

    snippet_lines = source_lines[start_line - 1 : end_line]
    if strip_docstrings:
        snippet_lines = _strip_docstring_from_snippet(snippet_lines, node, start_line)
    snippet = "\n".join(snippet_lines)
    if strip_comments:
        snippet = _strip_comments_from_source(snippet)
    return snippet.strip()


def _run_command(cmd: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def _command_error(result: subprocess.CompletedProcess[str]) -> str:
    stderr = result.stderr.strip().splitlines()
    stdout = result.stdout.strip().splitlines()
    if stderr:
        return stderr[-1]
    if stdout:
        return stdout[-1]
    return "unknown command error"


def _clone_repo(
    clone_url: str,
    repo_dir: Path,
    default_branch: str,
    *,
    shallow: bool,
) -> bool:
    clone_cmd = ["git", "clone", "--single-branch"]
    if shallow:
        clone_cmd.extend(["--depth", "1"])
    if default_branch:
        clone_cmd.extend(["--branch", default_branch])
    clone_cmd.extend([clone_url, str(repo_dir)])
    result = _run_command(clone_cmd)
    if result.returncode == 0:
        return True
    print(f"  [clone] failed: {_command_error(result)}")
    cleanup_repo_dir(repo_dir)
    return False


def _checkout_snapshot(repo_dir: Path, snapshot_sha: str, default_branch: str) -> bool:
    current_sha = _run_command(["git", "rev-parse", "HEAD"], cwd=repo_dir)
    if current_sha.returncode == 0 and current_sha.stdout.strip() == snapshot_sha:
        return True

    checkout_cmd = ["git", "checkout", "--detach", snapshot_sha]
    checkout_result = _run_command(checkout_cmd, cwd=repo_dir)
    if checkout_result.returncode == 0:
        return True

    if default_branch:
        for depth in ("50", "250"):
            fetch_result = _run_command(
                ["git", "fetch", "--depth", depth, "origin", default_branch],
                cwd=repo_dir,
            )
            if fetch_result.returncode != 0:
                continue
            checkout_result = _run_command(checkout_cmd, cwd=repo_dir)
            if checkout_result.returncode == 0:
                return True

    fetch_by_sha = _run_command(["git", "fetch", "origin", snapshot_sha], cwd=repo_dir)
    if fetch_by_sha.returncode == 0:
        checkout_result = _run_command(checkout_cmd, cwd=repo_dir)
        if checkout_result.returncode == 0:
            return True

    return False


def materialize_repo(
    clone_url: str,
    full_name: str,
    default_branch: str,
    out_clone_dir: Path,
    *,
    snapshot_sha: str = "",
    shallow: bool = True,
) -> Path | None:
    repo_dir = out_clone_dir / repo_dir_name(full_name)
    if repo_dir.exists():
        cleanup_repo_dir(repo_dir)

    if not _clone_repo(clone_url, repo_dir, default_branch, shallow=shallow):
        return None

    if snapshot_sha and not _checkout_snapshot(repo_dir, snapshot_sha, default_branch):
        if shallow:
            print("  [clone] snapshot not in shallow history; retrying with full clone")
            cleanup_repo_dir(repo_dir)
            if not _clone_repo(clone_url, repo_dir, default_branch, shallow=False):
                return None
            if _checkout_snapshot(repo_dir, snapshot_sha, default_branch):
                return repo_dir
        print(f"  [clone] failed to checkout snapshot {snapshot_sha}")
        cleanup_repo_dir(repo_dir)
        return None

    return repo_dir


class _FunctionExtractor(ast.NodeVisitor):
    def __init__(
        self,
        relative_path: str,
        source: str,
        include_source: bool,
        *,
        strip_comments: bool,
        strip_docstrings: bool,
    ) -> None:
        self.relative_path = relative_path
        self.source_lines = source.splitlines()
        self.include_source = include_source
        self.strip_comments = strip_comments
        self.strip_docstrings = strip_docstrings
        self.records: list[FunctionRecord] = []
        self.class_stack: list[str] = []
        self.function_stack: list[str] = []

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.class_stack.append(node.name)
        self.generic_visit(node)
        self.class_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._record_function(node, is_async=False)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._record_function(node, is_async=True)

    def _record_function(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef,
        *,
        is_async: bool,
    ) -> None:
        record = self._build_record(node, is_async=is_async)
        if record is not None:
            self.records.append(record)

        self.function_stack.append(node.name)
        self.generic_visit(node)
        self.function_stack.pop()

    def _build_record(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef,
        *,
        is_async: bool,
    ) -> FunctionRecord | None:
        start_line = getattr(node, "lineno", None)
        end_line = getattr(node, "end_lineno", None)
        if start_line is None:
            return None
        if end_line is None:
            end_line = start_line

        is_nested = bool(self.function_stack)
        is_method = bool(self.class_stack) and not is_nested
        class_name = self.class_stack[-1] if self.class_stack else ""
        qualified_parts = [*self.class_stack, *self.function_stack, node.name]
        source = ""
        if self.include_source:
            source = _build_function_source(
                self.source_lines,
                node,
                strip_comments=self.strip_comments,
                strip_docstrings=self.strip_docstrings,
            )

        posonly_count = len(node.args.posonlyargs)
        positional_count = len(node.args.args)
        keyword_only_count = len(node.args.kwonlyargs)
        default_count = len(node.args.defaults) + sum(
            1 for default in node.args.kw_defaults if default is not None
        )
        total_params = posonly_count + positional_count + keyword_only_count
        if node.args.vararg is not None:
            total_params += 1
        if node.args.kwarg is not None:
            total_params += 1

        effective_params = total_params
        if is_method and node.args.args:
            receiver_name = node.args.args[0].arg
            if receiver_name in {"self", "cls"}:
                effective_params -= 1

        docstring = ast.get_docstring(node, clean=False)
        first_body_line = start_line
        if node.body:
            first_body_line = getattr(node.body[0], "lineno", start_line)

        return FunctionRecord(
            file_path=self.relative_path,
            function_name=node.name,
            qualified_name=".".join(qualified_parts),
            class_name=class_name,
            is_async=is_async,
            is_method=is_method,
            is_nested=is_nested,
            start_line=start_line,
            end_line=end_line,
            function_loc=max(1, end_line - start_line + 1),
            body_loc=max(1, end_line - first_body_line + 1),
            statement_count=len(node.body),
            decorator_count=len(node.decorator_list),
            docstring_present=bool(docstring),
            param_count_total=total_params,
            param_count_effective=max(0, effective_params),
            positional_only_param_count=posonly_count,
            positional_param_count=positional_count,
            keyword_only_param_count=keyword_only_count,
            default_param_count=default_count,
            has_vararg=node.args.vararg is not None,
            has_kwarg=node.args.kwarg is not None,
            has_return_annotation=node.returns is not None,
            source=source,
        )


def extract_functions_from_file(
    repo_dir: Path,
    file_path: Path,
    *,
    include_source: bool,
    strip_comments: bool,
    strip_docstrings: bool,
) -> list[FunctionRecord]:
    try:
        source = file_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []

    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []

    relative_path = str(file_path.relative_to(repo_dir))
    extractor = _FunctionExtractor(
        relative_path=relative_path,
        source=source,
        include_source=include_source,
        strip_comments=strip_comments,
        strip_docstrings=strip_docstrings,
    )
    extractor.visit(tree)
    return extractor.records


def scan_repo_functions(
    repo_dir: Path,
    *,
    include_source: bool,
    strip_comments: bool = False,
    strip_docstrings: bool = False,
) -> tuple[int, list[FunctionRecord]]:
    py_files = 0
    records: list[FunctionRecord] = []
    for file_path in iter_python_files(repo_dir):
        py_files += 1
        records.extend(
            extract_functions_from_file(
                repo_dir,
                file_path,
                include_source=include_source,
                strip_comments=strip_comments,
                strip_docstrings=strip_docstrings,
            )
        )
    return py_files, records


def analyze_python_tree(repo_dir: Path) -> CloneStats:
    py_files, records = scan_repo_functions(repo_dir, include_source=False)
    avg_func_loc = 0.0
    if records:
        avg_func_loc = sum(record.function_loc for record in records) / len(records)
    return CloneStats(
        py_files=py_files,
        functions=len(records),
        avg_func_loc=round(avg_func_loc, 2),
    )
