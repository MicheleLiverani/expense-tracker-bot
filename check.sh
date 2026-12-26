#!/bin/sh
# Run every check before a commit.
set -e
uv run ruff check --fix -q
uv run ruff format -q
uv run ty check
uv run pytest -q
