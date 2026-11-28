#!/usr/bin/env bash
# Enable the audit reader and collectors on a cluster with the audit Compose services.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=../lib/common.sh
source "${SCRIPT_DIR}/scripts/lib/common.sh"
# shellcheck source=../lib/deploy.sh
source "${SCRIPT_DIR}/scripts/lib/deploy.sh"
load_cluster_env

if [[ "${DRY_RUN:-false}" == true ]]; then
    log_info "[DRY-RUN] Проверка конфигурации, миграция журнала и запуск сборщиков на $(get_node_count) узлах"
    exit 0
fi

check_audit_stack() {
    local host="$1" name="$3"
    log_info "Проверка журнала на ${name}"
    remote_exec_stdin "$host" "$REMOTE_BASE_DIR" <<'REMOTE'
set -euo pipefail
cd "$1"
if ! docker compose config --format json | jq -e '
    .services["client-audit"] != null and
    ((.services.sftpgo.command // []) | index("/logs/events.log") != null)
' >/dev/null; then
    echo 'Стек этой ноды ещё не поддерживает журнал. На контроллере примените ligactl sync-config --skip-ufw и повторите подключение.' >&2
    exit 1
fi
REMOTE
}
for_each_node check_audit_stack

primary=$(find_writable_pg_primary_ip) || { log_error 'Не найден основной PostgreSQL'; exit 1; }
log_step 'Подготовка таблицы и роли чтения журнала'
remote_exec_private_stdin "$primary" AUDIT_DB_PASSWORD "$REMOTE_BASE_DIR" "$PG_PORT" \
    "$(cat "${SCRIPT_DIR}/scripts/ops/provision-db.py")" <<'REMOTE'
set -euo pipefail
cd "$1"
printf '%s' "$AUDIT_DB_PASSWORD" | python3 -c 'import json, sys; json.dump({"client_logger": sys.stdin.read()}, sys.stdout)' |
    docker compose exec -T -u postgres patroni /usr/bin/python3 -c "$3" "$2" --audit-only
REMOTE

start_collector() {
    local host="$1" name="$2" AUDIT_NODE_CONFIG
    # remote_exec_private_stdin reads this value by name and keeps it out of the process environment.
    # shellcheck disable=SC2034
    AUDIT_NODE_CONFIG=$(python3 - "${SCRIPT_DIR}/scripts/lib" "$(state_root)" "$name" <<'PY'
import json
import sys

sys.path.insert(0, sys.argv[1])
from config_db import Store
from node_config import client_audit_config

json.dump(client_audit_config(Store(sys.argv[2]).read(True), sys.argv[3]), sys.stdout)
PY
    )
    log_info "Запуск сбора событий на ${name}"
    remote_exec_private_stdin "$host" AUDIT_NODE_CONFIG "$REMOTE_BASE_DIR" "$SFTPGO_DATA_DIR" \
        "$(cat "${SCRIPT_DIR}/scripts/ops/client-audit.py")" <<'REMOTE'
set -euo pipefail
umask 077
cd "$1"
install -d -m 700 -o 1000 -g 1000 "$2-audit/logs" "$2-audit/spool"
config_tmp=$(mktemp configs/client-audit.json.XXXXXXXX)
script_tmp=$(mktemp configs/client-audit.py.XXXXXXXX)
trap 'rm -f "$config_tmp" "$script_tmp"' EXIT
printf '%s' "$AUDIT_NODE_CONFIG" > "$config_tmp"
printf '%s\n' "$3" > "$script_tmp"
chown 1000:1000 "$config_tmp"
chmod 644 "$script_tmp"
compose_args=()
if ! cmp -s "$config_tmp" configs/client-audit.json || ! cmp -s "$script_tmp" configs/client-audit.py; then
    mv -f "$config_tmp" configs/client-audit.json
    mv -f "$script_tmp" configs/client-audit.py
    compose_args+=(--force-recreate)
fi
docker compose up -d --no-deps "${compose_args[@]}" client-audit
cid=$(docker compose ps -q sftpgo)
if [[ -z "$cid" ]] || ! docker inspect --format '{{json .Config.Cmd}}' "$cid" |
    jq -e 'index("/logs/events.log") != null' >/dev/null; then
    docker compose up -d --no-deps sftpgo
fi
for _ in {1..5}; do
    if docker compose exec -T client-audit /usr/bin/python3 -c '
import json
import psycopg2
with psycopg2.connect(**json.load(open("/app/config.json"))["postgres"]) as connection:
    with connection.cursor() as cursor:
        cursor.execute("SELECT has_table_privilege(current_user, %s, %s)", ("public.client_events", "INSERT"))
        if not cursor.fetchone()[0]:
            raise SystemExit(1)
' >/dev/null 2>&1; then
        exit 0
    fi
    sleep 2
done
echo 'Сборщик журнала не подключился к PostgreSQL.' >&2
exit 1
REMOTE
}

active=$(resolve_current_active_ip)
for index in $(seq 1 "$(get_node_count)"); do
    host=$(get_node_ip "$index")
    if [[ "$host" != "$active" ]]; then
        start_collector "$host" "$(get_node_name "$index")"
    else
        active_name=$(get_node_name "$index")
    fi
done
if [[ -n "${active_name:-}" ]]; then
    start_collector "$active" "$active_name"
fi
log_info 'Журнал готов. Откройте вкладку «Журнал действий».'
