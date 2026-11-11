# shellcheck shell=bash
# Sourced by the scripts so they read .env exactly as docker compose does.
# The caller sets REPO_ROOT.

# A checkout without .env (a fresh clone, CI) falls back to .env.example's documented defaults.
compose() {
  local env_file="$REPO_ROOT/.env"
  [ -f "$env_file" ] || env_file="$REPO_ROOT/.env.example"
  docker compose -f "$REPO_ROOT/docker-compose.yml" -p "${COMPOSE_PROJECT_NAME:-media-stack}" \
    --env-file "$env_file" "$@"
}

# env_value NAME DEFAULT prints NAME as compose interpolates ${NAME:-DEFAULT}:
# shell env first, then the env file, with compose's own quoting and comment rules.
env_value() {
  local vars line
  vars="$(compose config --environment)" || return
  line="$(grep -m1 "^$1=" <<<"$vars")" || true
  line="${line#*=}"
  echo "${line:-$2}"
}
