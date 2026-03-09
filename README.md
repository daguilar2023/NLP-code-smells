# code-smell-codex

Small reproducible pipeline to collect a high-quality set of Python repositories from GitHub for function-level code smell research.

## Project layout

```text
.
├── data/
│   ├── processed/
│   └── raw/
├── scripts/
│   ├── auto_collect_repos.py
│   ├── extract_function_dataset.py
│   └── repo_pipeline_utils.py
├── .env.example
├── .gitignore
├── README.md
└── requirements.txt
```

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Edit `.env` and set a real token:

```bash
GITHUB_TOKEN=ghp_your_real_token_here
```

Never commit `.env` (it is ignored by `.gitignore`).

## Run the collector

Small test run:

```bash
python scripts/auto_collect_repos.py --n 20 --out data/raw/repos.csv --do-clone false
```

Stricter run with clone-based filters:

```bash
python scripts/auto_collect_repos.py \
  --n 300 \
  --out data/raw/repos.csv \
  --min-stars 50 \
  --min-size 100 \
  --pushed-after 2023-01-01 \
  --min-python-bytes 50000 \
  --min-python-pct 0.10 \
  --do-clone true \
  --keep-clones false \
  --out-clone-dir data/raw/clones \
  --min-py-files 100 \
  --min-functions 1000
```

Debug mode (disables threshold filtering):

```bash
python scripts/auto_collect_repos.py --n 50 --keep-all
```

## Build the function dataset

After you have `data/raw/repos.csv`, run the second stage to clone each accepted repo at its recorded `snapshot_sha`, parse Python files with AST, and write a function-level dataset.

Small test run:

```bash
python scripts/extract_function_dataset.py \
  --repos-csv data/raw/repos.csv \
  --out data/processed/functions.csv \
  --limit-repos 5 \
  --include-source true \
  --strip-comments true \
  --strip-docstrings true
```

Larger run:

```bash
python scripts/extract_function_dataset.py \
  --repos-csv data/raw/repos.csv \
  --out data/processed/functions.csv \
  --clone-dir data/raw/clones \
  --keep-clones false \
  --include-source true \
  --strip-comments true \
  --strip-docstrings true \
  --long-function-loc 50 \
  --many-params-threshold 5
```

The processed dataset includes one row per function with:

- repo identifiers and snapshot metadata
- file path, function name, qualified name, and source text
- AST-derived features such as parameter counts, function LOC, body LOC, decorator count, and docstring presence
- simple heuristic labels for `long_function` and `many_parameters`
- optional cleaned `function_source` text with comments and docstrings stripped before writing CSV

## Notes

- `--n` is the number of **search candidates**, not guaranteed final rows.
- Strict thresholds often require a larger `--n` to end up with 50–200 accepted repos.
- If `--do-clone true` and cloning fails for a repo, that repo is skipped.
- Output CSV includes metadata, language stats (`python_bytes`, `python_pct`), reproducibility snapshot (`snapshot_sha`), and clone-derived stats when enabled.
- The second-stage extractor uses `snapshot_sha` so the function dataset stays tied to the repo snapshot recorded in `repos.csv`.
