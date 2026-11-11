# Contributing

These are the conventions for every change to media-stack, whether a person or an agent makes it. `/code-review` checks changes against this file.

## Workflow

1. Work starts from a GitHub issue.
2. Each issue is built on its own branch, in its own git worktree, off `main`.
3. Changes land through a pull request the owner reviews with `/code-review` and `/thermo-nuclear-code-quality-review`.
4. Land it with `land-pr <number>` from the main checkout. It rebase-merges, so every commit survives on `main`, and cleans up the branch and worktree only after GitHub confirms the merge.

## Branches

`<type>/<short-slug>`, using the commit types below, for example `feat/config-backup`.

## Commits

[Conventional Commits](https://www.conventionalcommits.org): `type(scope): subject`, imperative, no trailing period.

- **Types:** `feat`, `fix`, `refactor`, `test`, `docs`, `build`, `ci`, `chore`, `perf`, `revert`.
- **Scopes:** one of `compose` (the stack definition), `scripts`, `importer` (the Letterboxd importer), or none for repo-wide changes.
- **One logical change per commit.** Tests go in the commit of the feature they test.

## Pull requests

- **Title:** a Conventional Commit subject.
- **Body:** the template: why, what changed, scope, tradeoffs, blast radius, verification.
- **Closing issues:** `Closes #N`.

## Code

- **Public repo.** Nothing personal or secret is committed: no `.env`, `config/`, `data/`, API keys, LAN addresses, usernames or watchlist exports. `.gitignore` covers the folders; you cover the content.
- **One `/data` mount.** Every media service mounts `${DATA_ROOT}` at `/data`. Never split downloads and libraries into separate mounts, or hardlinks silently become copies.
- **Storage is configured in `.env` only.** Paths go through `CONFIG_ROOT` and `DATA_ROOT`; scripts read them through `scripts/lib/env.sh`, which asks `docker compose`, so shell overrides, quoting and comments resolve exactly as compose resolves them.
- **Scripts that change live data** (Radarr, qBittorrent, files under `data/`) default to safe behaviour and offer `--dry-run`.
- **Scripts are idempotent.** Running one twice converges to the same state.
- **Comments only explain a non-obvious _why_.** A deliberate shortcut gets `# shortcut: <the limit>, <when to upgrade>`.
- **Python:** 3.11+, standard library plus `requests` (`scripts/requirements.txt`). No new dependency for a few lines.
- **Shell:** `bash` with `set -euo pipefail`, clean under `shellcheck`.

## Tests

- Python logic gets `unittest` tests in `tests/`, testing behaviour through the script's functions, with HTTP calls faked at the client boundary.
- Anything that touches the running stack is proven with `scripts/verify.sh` (once it exists) or a recorded run in the PR's Verification section.

## Checks

`scripts/check.sh` runs every check a PR must pass: ruff (a pinned version), the unit tests once `tests/` exists (on Python 3.11 through `uv`, which also installs `scripts/requirements.txt`), shellcheck (through Docker when it isn't installed) and `docker compose config`. Run it before opening a PR; the pre-commit hook and CI run the same script.

### Git hooks

Turn them on once per clone:

```sh
git config core.hooksPath .githooks
```

- `pre-commit` runs `scripts/check.sh`.
- `commit-msg` rejects anything that isn't a Conventional Commit with one of the scopes above (`!` after the scope marks a breaking change). It lets through only the messages git writes itself: `fixup!`/`squash!`/`amend!` (CI rejects those, so squash before pushing), `Merge branch …` and `Revert "…"`. CI runs it on the PR title and every commit subject, so the pattern lives in one place.

### CI

`.github/workflows/ci.yml` runs `scripts/check.sh` on every PR and push to `main`, except docs-only changes (`paths-ignore`). `.github/workflows/commits.yml` runs the Conventional Commits check on every PR, docs-only included. Both use Linux runners only and cancel superseded runs. The jobs are inlined rather than calling the shared private `ci-workflows` repo, because a public repo can't call workflows from a private one.
