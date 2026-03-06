#!/usr/bin/env python3
"""Collect Python repositories from GitHub for code-smell datasets."""

from __future__ import annotations

import argparse
import ast
import csv
import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

GITHUB_API = "https://api.github.com"

CSV_FIELDS = [
    "repo_id",
    "full_name",
    "html_url",
    "clone_url",
    "stars",
    "forks",
    "open_issues",
    "size_kb",
    "default_branch",
    "license",
    "pushed_at",
    "created_at",
    "archived",
    "disabled",
    "is_fork",
    "python_bytes",
    "python_pct",
    "snapshot_sha",
    "py_files",
    "functions",
    "avg_func_loc",
]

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


def str2bool(value: str | bool) -> bool:
    if isinstance(value, bool):
        return value
    value = value.strip().lower()
    if value in {"1", "true", "t", "yes", "y"}:
        return True
    if value in {"0", "false", "f", "no", "n"}:
        return False
    raise argparse.ArgumentTypeError(f"Cannot parse boolean value: {value}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Collect high-quality Python repositories from GitHub."
    )
    parser.add_argument("--n", type=int, default=200, help="Number of candidates to pull from search.")
    parser.add_argument("--out", type=str, default="data/raw/repos.csv", help="Output CSV path.")
    parser.add_argument("--min-stars", type=int, default=50, help="Minimum stars in search query.")
    parser.add_argument("--min-size", type=int, default=100, help="Minimum repo size in KB in search query.")
    parser.add_argument(
        "--pushed-after",
        type=str,
        default=None,
        help="Optional filter in YYYY-MM-DD format, e.g. 2024-01-01.",
    )
    parser.add_argument(
        "--min-python-bytes",
        type=int,
        default=50_000,
        help="Minimum bytes attributed to Python from GitHub Languages API.",
    )
    parser.add_argument(
        "--min-python-pct",
        type=float,
        default=0.10,
        help="Minimum Python byte fraction from GitHub Languages API.",
    )
    parser.add_argument(
        "--do-clone",
        type=str2bool,
        default=False,
        help="Whether to clone repos and compute AST-based code stats (true/false).",
    )
    parser.add_argument(
        "--keep-clones",
        type=str2bool,
        default=False,
        help="Keep local clones after analysis (true/false).",
    )
    parser.add_argument(
        "--out-clone-dir",
        type=str,
        default="data/raw/clones",
        help="Directory for local clones when --do-clone=true.",
    )
    parser.add_argument(
        "--min-py-files",
        type=int,
        default=100,
        help="Minimum .py files required when --do-clone=true.",
    )
    parser.add_argument(
        "--min-functions",
        type=int,
        default=1000,
        help="Minimum number of Python functions required when --do-clone=true.",
    )
    parser.add_argument(
        "--keep-all",
        action="store_true",
        help="Debug option: disable threshold filtering (clone failures still skipped).",
    )
    parser.add_argument(
        "--api-sleep",
        type=float,
        default=0.2,
        help="Sleep between GitHub API requests in seconds.",
    )
    return parser.parse_args()


def build_search_query(min_stars: int, min_size: int, pushed_after: str | None) -> str:
    terms = [
        "language:Python",
        "fork:false",
        "archived:false",
        f"stars:>={min_stars}",
        f"size:>={min_size}",
    ]
    if pushed_after:
        terms.append(f"pushed:>={pushed_after}")
    return " ".join(terms)


def rate_limit_wait_seconds(headers: dict[str, str]) -> int | None:
    retry_after = headers.get("Retry-After")
    if retry_after:
        try:
            return int(float(retry_after)) + 1
        except ValueError:
            pass

    remaining = headers.get("X-RateLimit-Remaining")
    reset = headers.get("X-RateLimit-Reset")
    if remaining == "0" and reset:
        try:
            reset_ts = int(reset)
            return max(reset_ts - int(time.time()), 0) + 1
        except ValueError:
            return None
    return None


def github_get_json(
    session: requests.Session,
    token: str,
    endpoint: str,
    *,
    params: dict[str, Any] | None = None,
    api_sleep: float = 0.2,
    retries: int = 6,
) -> dict[str, Any]:
    url = endpoint if endpoint.startswith("http") else f"{GITHUB_API}{endpoint}"
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    for attempt in range(1, retries + 1):
        try:
            response = session.get(url, headers=headers, params=params, timeout=30)
        except requests.RequestException as exc:
            wait = min(2**attempt, 60)
            print(f"[api] request failed ({exc}); retrying in {wait}s")
            time.sleep(wait)
            continue

        if response.status_code == 200:
            if api_sleep > 0:
                time.sleep(api_sleep)
            return response.json()

        if response.status_code in {403, 429}:
            wait = rate_limit_wait_seconds(response.headers) or min(2**attempt, 60)
            print(
                f"[api] rate-limited ({response.status_code}) on {url}; "
                f"waiting {wait}s before retry"
            )
            time.sleep(wait)
            continue

        if response.status_code >= 500:
            wait = min(2**attempt, 60)
            print(
                f"[api] server error ({response.status_code}) on {url}; "
                f"retrying in {wait}s"
            )
            time.sleep(wait)
            continue

        raise RuntimeError(
            f"GitHub API error {response.status_code} for {url}: {response.text[:200]}"
        )

    raise RuntimeError(f"Failed to fetch {url} after {retries} retries.")


def fetch_candidates(
    session: requests.Session,
    token: str,
    *,
    n: int,
    min_stars: int,
    min_size: int,
    pushed_after: str | None,
    api_sleep: float,
) -> list[dict[str, Any]]:
    query = build_search_query(min_stars=min_stars, min_size=min_size, pushed_after=pushed_after)
    candidates: list[dict[str, Any]] = []
    page = 1

    while len(candidates) < n and page <= 10:
        per_page = min(100, n - len(candidates))
        print(f"[search] page {page}, target {n}, collected {len(candidates)}")
        payload = github_get_json(
            session,
            token,
            "/search/repositories",
            params={"q": query, "sort": "stars", "order": "desc", "per_page": per_page, "page": page},
            api_sleep=api_sleep,
        )
        items = payload.get("items", [])
        if not items:
            print("[search] no more results from GitHub search.")
            break

        candidates.extend(items)
        print(f"[search] page {page} returned {len(items)} items.")

        if len(items) < per_page:
            break
        page += 1

    if page > 10 and len(candidates) < n:
        print("[search] hit GitHub Search API 1000-result cap before reaching requested candidates.")

    return candidates[:n]


def fetch_language_stats(
    session: requests.Session,
    token: str,
    full_name: str,
    *,
    api_sleep: float,
) -> tuple[int, float]:
    language_data = github_get_json(
        session, token, f"/repos/{full_name}/languages", api_sleep=api_sleep
    )
    total_bytes = sum(int(v) for v in language_data.values())
    python_bytes = int(language_data.get("Python", 0))
    python_pct = (python_bytes / total_bytes) if total_bytes else 0.0
    return python_bytes, python_pct


def fetch_snapshot_sha(
    session: requests.Session,
    token: str,
    full_name: str,
    default_branch: str,
    *,
    api_sleep: float,
) -> str:
    if not default_branch:
        return ""
    try:
        branch_data = github_get_json(
            session,
            token,
            f"/repos/{full_name}/branches/{default_branch}",
            api_sleep=api_sleep,
        )
    except RuntimeError as exc:
        print(f"[warn] failed to fetch snapshot SHA for {full_name}: {exc}")
        return ""
    return str(branch_data.get("commit", {}).get("sha", "") or "")


def is_excluded_dir(name: str) -> bool:
    return name in EXCLUDED_DIRS


def analyze_python_tree(repo_dir: Path) -> CloneStats:
    py_files = 0
    function_count = 0
    function_locs: list[int] = []

    for root, dirnames, filenames in os.walk(repo_dir):
        dirnames[:] = [d for d in dirnames if not is_excluded_dir(d)]
        for filename in filenames:
            if not filename.endswith(".py"):
                continue

            py_files += 1
            file_path = Path(root) / filename
            try:
                source = file_path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue

            try:
                tree = ast.parse(source)
            except SyntaxError:
                continue

            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    function_count += 1
                    start = getattr(node, "lineno", None)
                    end = getattr(node, "end_lineno", None)
                    if start is not None:
                        if end is None:
                            end = start
                        function_locs.append(max(1, int(end) - int(start) + 1))

    avg_func_loc = (sum(function_locs) / len(function_locs)) if function_locs else 0.0
    return CloneStats(py_files=py_files, functions=function_count, avg_func_loc=round(avg_func_loc, 2))


def clone_and_analyze_repo(
    clone_url: str,
    full_name: str,
    default_branch: str,
    out_clone_dir: Path,
    keep_clones: bool,
) -> CloneStats | None:
    repo_dir = out_clone_dir / full_name.replace("/", "__")
    if repo_dir.exists():
        shutil.rmtree(repo_dir, ignore_errors=True)

    clone_cmd = ["git", "clone", "--depth", "1", "--single-branch"]
    if default_branch:
        clone_cmd.extend(["--branch", default_branch])
    clone_cmd.extend([clone_url, str(repo_dir)])

    result = subprocess.run(clone_cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        stderr = result.stderr.strip().splitlines()
        message = stderr[-1] if stderr else "unknown git clone error"
        print(f"  [clone] failed: {message}")
        shutil.rmtree(repo_dir, ignore_errors=True)
        return None

    try:
        stats = analyze_python_tree(repo_dir)
    finally:
        if not keep_clones:
            shutil.rmtree(repo_dir, ignore_errors=True)
    return stats


def extract_license(item: dict[str, Any]) -> str:
    license_obj = item.get("license") or {}
    return str(license_obj.get("spdx_id") or license_obj.get("name") or "")


def make_row(
    item: dict[str, Any],
    *,
    python_bytes: int,
    python_pct: float,
    snapshot_sha: str,
    clone_stats: CloneStats | None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "repo_id": item.get("id"),
        "full_name": item.get("full_name"),
        "html_url": item.get("html_url"),
        "clone_url": item.get("clone_url"),
        "stars": item.get("stargazers_count"),
        "forks": item.get("forks_count"),
        "open_issues": item.get("open_issues_count"),
        "size_kb": item.get("size"),
        "default_branch": item.get("default_branch"),
        "license": extract_license(item),
        "pushed_at": item.get("pushed_at"),
        "created_at": item.get("created_at"),
        "archived": item.get("archived"),
        "disabled": item.get("disabled"),
        "is_fork": item.get("fork"),
        "python_bytes": python_bytes,
        "python_pct": round(python_pct, 4),
        "snapshot_sha": snapshot_sha,
        "py_files": "",
        "functions": "",
        "avg_func_loc": "",
    }

    if clone_stats is not None:
        row["py_files"] = clone_stats.py_files
        row["functions"] = clone_stats.functions
        row["avg_func_loc"] = clone_stats.avg_func_loc

    return row


def main() -> int:
    args = parse_args()
    load_dotenv()

    token = os.getenv("GITHUB_TOKEN")
    if not token:
        print("Missing GITHUB_TOKEN. Add it to your environment or .env file.")
        return 1

    if args.n <= 0:
        print("--n must be > 0.")
        return 1

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    out_clone_dir = Path(args.out_clone_dir)
    if args.do_clone:
        out_clone_dir.mkdir(parents=True, exist_ok=True)

    session = requests.Session()

    candidates = fetch_candidates(
        session,
        token,
        n=args.n,
        min_stars=args.min_stars,
        min_size=args.min_size,
        pushed_after=args.pushed_after,
        api_sleep=args.api_sleep,
    )
    print(f"[search] pulled {len(candidates)} candidate repositories.")

    rows: list[dict[str, Any]] = []

    for idx, item in enumerate(candidates, start=1):
        full_name = str(item.get("full_name") or "")
        if not full_name:
            print(f"[repo {idx}/{len(candidates)}] skip: missing full_name")
            continue

        print(f"[repo {idx}/{len(candidates)}] {full_name}")

        try:
            python_bytes, python_pct = fetch_language_stats(
                session, token, full_name, api_sleep=args.api_sleep
            )
        except RuntimeError as exc:
            print(f"  skip: language stats failed ({exc})")
            continue

        if not args.keep_all and python_bytes < args.min_python_bytes:
            print(f"  skip: python_bytes {python_bytes} < min {args.min_python_bytes}")
            continue
        if not args.keep_all and python_pct < args.min_python_pct:
            print(f"  skip: python_pct {python_pct:.4f} < min {args.min_python_pct}")
            continue

        default_branch = str(item.get("default_branch") or "")
        snapshot_sha = fetch_snapshot_sha(
            session, token, full_name, default_branch, api_sleep=args.api_sleep
        )

        clone_stats: CloneStats | None = None
        if args.do_clone:
            clone_url = str(item.get("clone_url") or "")
            clone_stats = clone_and_analyze_repo(
                clone_url=clone_url,
                full_name=full_name,
                default_branch=default_branch,
                out_clone_dir=out_clone_dir,
                keep_clones=args.keep_clones,
            )
            if clone_stats is None:
                print("  skip: clone failed (repo not included).")
                continue

            if not args.keep_all and clone_stats.py_files < args.min_py_files:
                print(f"  skip: py_files {clone_stats.py_files} < min {args.min_py_files}")
                continue

            if not args.keep_all and clone_stats.functions < args.min_functions:
                print(f"  skip: functions {clone_stats.functions} < min {args.min_functions}")
                continue

        rows.append(
            make_row(
                item,
                python_bytes=python_bytes,
                python_pct=python_pct,
                snapshot_sha=snapshot_sha,
                clone_stats=clone_stats,
            )
        )
        print(f"  keep: accepted ({len(rows)} total)")

    with out_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(rows)

    print(f"[done] wrote {len(rows)} repos to {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
