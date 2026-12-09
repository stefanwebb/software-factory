#!/usr/bin/env bash
# This repository's checks. Exit 0 only when a branch is fit for review.
#
# The factory's gate runs the main checkout's copy of this script with a job's
# worktree as the working directory, before reviewers start and again before
# merging. Keep it fast, deterministic and non-interactive: no watch modes, no
# prompts, nothing that rewrites files (no --fix, no snapshot updates).
set -euo pipefail

uv sync --frozen --quiet
uv run ruff check src tests --select F,E9
uv run pytest -q
