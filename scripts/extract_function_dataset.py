#!/usr/bin/env python3
"""Build a function-level dataset from collected repositories.

run:

python3 scripts/extract_function_dataset.py \
  --repos-csv data/raw/repos.csv \
  --out data/processed/functions_features_only.csv \
  --clone-dir data/raw/clones \
  --keep-clones false \
  --include-source false



"""

from __future__ import annotations

import argparse
import csv
from pathlib import Path
from typing import Any

from repo_pipeline_utils import cleanup_repo_dir, materialize_repo, scan_repo_functions, str2bool

FUNCTION_FIELDS = [
    "function_id",
    "repo_id",
    "full_name",
    "html_url",
    "default_branch",
    "license",
    "snapshot_sha",
    "stars",
    "python_bytes",
    "python_pct",
    "repo_py_files",
    "repo_functions",
    "file_path",
    "function_name",
    "qualified_name",
    "class_name",
    "is_async",
    "is_method",
    "is_nested",
    "start_line",
    "end_line",
    "function_loc",
    "body_loc",
    "statement_count",
    "decorator_count",
    "docstring_present",
    "param_count_total",
    "param_count_effective",
    "positional_only_param_count",
    "positional_param_count",
    "keyword_only_param_count",
    "default_param_count",
    "has_vararg",
    "has_kwarg",
    "has_return_annotation",
    "long_function",
    "many_parameters",
    "function_source",
]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Extract function-level samples and structural features from collected repos."
    )
    parser.add_argument(
        "--repos-csv",
        type=str,
        default="data/raw/repos.csv",
        help="Input repository CSV produced by auto_collect_repos.py.",
    )
    parser.add_argument(
        "--out",
        type=str,
        default="data/processed/functions.csv",
        help="Output CSV for extracted functions.",
    )
    parser.add_argument(
        "--clone-dir",
        type=str,
        default="data/raw/clones",
        help="Directory used for temporary repo clones.",
    )
    parser.add_argument(
        "--keep-clones",
        type=str2bool,
        default=False,
        help="Keep cloned repositories after extraction (true/false).",
    )
    parser.add_argument(
        "--limit-repos",
        type=int,
        default=None,
        help="Optional maximum number of repositories to process.",
    )
    parser.add_argument(
        "--max-functions-per-repo",
        type=int,
        default=None,
        help="Optional cap on written functions per repository.",
    )
    parser.add_argument(
        "--include-source",
        type=str2bool,
        default=True,
        help="Include raw function source in the output CSV (true/false).",
    )
    parser.add_argument(
        "--strip-comments",
        type=str2bool,
        default=True,
        help="Strip comment tokens from function_source when source is included (true/false).",
    )
    parser.add_argument(
        "--strip-docstrings",
        type=str2bool,
        default=True,
        help="Strip function docstrings from function_source when source is included (true/false).",
    )
    parser.add_argument(
        "--long-function-loc",
        type=int,
        default=50,
        help="LOC threshold used to flag long functions.",
    )
    parser.add_argument(
        "--many-params-threshold",
        type=int,
        default=5,
        help="Effective parameter threshold used to flag too many parameters.",
    )
    return parser.parse_args()


def read_repo_rows(csv_path: Path) -> list[dict[str, str]]:
    with csv_path.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    required_columns = {"full_name", "clone_url", "default_branch", "snapshot_sha"}
    if not rows:
        return rows
    missing = required_columns.difference(rows[0].keys())
    if missing:
        raise ValueError(f"Missing required repo CSV columns: {sorted(missing)}")
    return rows


def build_function_id(
    repo_full_name: str,
    snapshot_sha: str,
    file_path: str,
    qualified_name: str,
    start_line: int,
) -> str:
    return f"{repo_full_name}:{snapshot_sha}:{file_path}:{qualified_name}:{start_line}"


def make_function_row(repo_row: dict[str, str], function_row: dict[str, Any]) -> dict[str, Any]:
    return {
        "function_id": build_function_id(
            repo_full_name=repo_row.get("full_name", ""),
            snapshot_sha=repo_row.get("snapshot_sha", ""),
            file_path=function_row["file_path"],
            qualified_name=function_row["qualified_name"],
            start_line=function_row["start_line"],
        ),
        "repo_id": repo_row.get("repo_id", ""),
        "full_name": repo_row.get("full_name", ""),
        "html_url": repo_row.get("html_url", ""),
        "default_branch": repo_row.get("default_branch", ""),
        "license": repo_row.get("license", ""),
        "snapshot_sha": repo_row.get("snapshot_sha", ""),
        "stars": repo_row.get("stars", ""),
        "python_bytes": repo_row.get("python_bytes", ""),
        "python_pct": repo_row.get("python_pct", ""),
        "repo_py_files": repo_row.get("py_files", ""),
        "repo_functions": repo_row.get("functions", ""),
        **function_row,
    }


def main() -> int:
    args = parse_args()

    repos_csv = Path(args.repos_csv)
    if not repos_csv.exists():
        print(f"Missing input CSV: {repos_csv}")
        return 1

    try:
        repo_rows = read_repo_rows(repos_csv)
    except ValueError as exc:
        print(str(exc))
        return 1
    if args.limit_repos is not None:
        repo_rows = repo_rows[: args.limit_repos]

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    clone_dir = Path(args.clone_dir)
    clone_dir.mkdir(parents=True, exist_ok=True)

    total_functions = 0
    processed_repos = 0

    with out_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FUNCTION_FIELDS)
        writer.writeheader()

        for index, repo_row in enumerate(repo_rows, start=1):
            full_name = repo_row.get("full_name", "")
            clone_url = repo_row.get("clone_url", "")
            default_branch = repo_row.get("default_branch", "")
            snapshot_sha = repo_row.get("snapshot_sha", "")

            if not full_name or not clone_url:
                print(f"[repo {index}/{len(repo_rows)}] skip: missing clone metadata")
                continue

            print(f"[repo {index}/{len(repo_rows)}] {full_name}")
            repo_dir = materialize_repo(
                clone_url=clone_url,
                full_name=full_name,
                default_branch=default_branch,
                out_clone_dir=clone_dir,
                snapshot_sha=snapshot_sha,
                shallow=True,
            )
            if repo_dir is None:
                print("  skip: clone or snapshot checkout failed")
                continue

            try:
                py_files, functions = scan_repo_functions(
                    repo_dir,
                    include_source=args.include_source,
                    strip_comments=args.strip_comments,
                    strip_docstrings=args.strip_docstrings,
                )
            finally:
                if not args.keep_clones:
                    cleanup_repo_dir(repo_dir)

            if not functions:
                print("  skip: no parseable Python functions found")
                continue

            written_for_repo = 0
            for record in functions:
                function_row = {
                    "file_path": record.file_path,
                    "function_name": record.function_name,
                    "qualified_name": record.qualified_name,
                    "class_name": record.class_name,
                    "is_async": record.is_async,
                    "is_method": record.is_method,
                    "is_nested": record.is_nested,
                    "start_line": record.start_line,
                    "end_line": record.end_line,
                    "function_loc": record.function_loc,
                    "body_loc": record.body_loc,
                    "statement_count": record.statement_count,
                    "decorator_count": record.decorator_count,
                    "docstring_present": record.docstring_present,
                    "param_count_total": record.param_count_total,
                    "param_count_effective": record.param_count_effective,
                    "positional_only_param_count": record.positional_only_param_count,
                    "positional_param_count": record.positional_param_count,
                    "keyword_only_param_count": record.keyword_only_param_count,
                    "default_param_count": record.default_param_count,
                    "has_vararg": record.has_vararg,
                    "has_kwarg": record.has_kwarg,
                    "has_return_annotation": record.has_return_annotation,
                    "long_function": record.function_loc >= args.long_function_loc,
                    "many_parameters": record.param_count_effective >= args.many_params_threshold,
                    "function_source": record.source,
                }
                repo_row["py_files"] = repo_row.get("py_files") or str(py_files)
                repo_row["functions"] = repo_row.get("functions") or str(len(functions))
                writer.writerow(make_function_row(repo_row, function_row))
                written_for_repo += 1
                total_functions += 1
                if args.max_functions_per_repo is not None and written_for_repo >= args.max_functions_per_repo:
                    break

            processed_repos += 1
            print(
                f"  keep: wrote {written_for_repo} functions "
                f"from {py_files} Python files ({processed_repos} repos processed)"
            )

    print(
        f"[done] wrote {total_functions} functions from {processed_repos} repos "
        f"to {out_path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
