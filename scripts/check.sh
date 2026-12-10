#!/usr/bin/env bash
# The checks every PR must pass. pre-commit and CI both run this file.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

# Pinned, so a new ruff release can't fail a PR that changed nothing. Bump on purpose.
ruff=(uvx ruff@0.17.6)
"${ruff[@]}" check
"${ruff[@]}" format --check

# uv brings the Python and the dependencies, so this runs the same everywhere.
# 3.11 is the oldest Python the scripts support (CONTRIBUTING.md).
if [ -d tests ]; then
  uv run --quiet --no-project --python 3.11 --with-requirements scripts/requirements.txt \
    python -m unittest discover -s tests -t .
fi

if command -v shellcheck >/dev/null; then
  git ls-files -z '*.sh' '.githooks/*' | xargs -0 shellcheck
else
  git ls-files -z '*.sh' '.githooks/*' |
    xargs -0 docker run --rm -v "$PWD:/mnt" -w /mnt koalaman/shellcheck:stable
fi

git ls-files 'docker-compose*.yml' | while IFS= read -r f; do
  docker compose --env-file .env.example -f "$f" config -q
done
