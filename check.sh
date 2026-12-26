#!/bin/sh
# Run every check before a commit.
set -e
uv run ruff check --fix -q
uv run ruff format -q
uv run ty check -q
uv run pytest -q
