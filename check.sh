#!/bin/sh
# Run every check before a commit. Test files run in parallel, at most 4 at a time.
set -e
uv run ruff check --fix -q
uv run ruff format -q
{
    echo "ty check"
    for file in tests/test_*.py; do echo "pytest -q -p no:cacheprovider $file"; done
} | xargs -P 4 -I{} sh -c 'out=$(uv run {} 2>&1) || { echo "$out"; exit 1; }; echo "{}: $(echo "$out" | tail -1)"'
