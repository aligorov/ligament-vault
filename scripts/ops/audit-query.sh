#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=../lib/common.sh
source "${SCRIPT_DIR}/scripts/lib/common.sh"
load_cluster_env "${CONFIG_ROOT:-${SCRIPT_DIR}}"

request=$(cat)
helper=$(<"${SCRIPT_DIR}/scripts/ops/audit-query.py")
ssh_args=(-o StrictHostKeyChecking=accept-new -o ConnectTimeout=3 -o BatchMode=yes
          -o ServerAliveInterval=3 -o ServerAliveCountMax=2 -p "${ADMIN_SSH_PORT:-22}")
if [[ -n "${SSH_IDENTITY_FILE:-}" ]]; then
    ssh_args+=(-i "${SSH_IDENTITY_FILE}")
fi

query_node() {
    local node="$1" arg
    {
        printf 'set --'
        for arg in "$REMOTE_BASE_DIR" "${PATRONI_API_PORT:-8008}" "$PG_PORT" "$helper" "$request"; do
            printf ' %s' "$(_shell_quote_posix "$arg")"
        done
        printf '\n'
        cat <<'REMOTE'
set -euo pipefail
cd "$1"
curl --fail --silent --max-time 2 --cacert certs/ca.crt \
    "https://127.0.0.1:$2/primary" >/dev/null || exit 1
printf '%s' "$5" | docker compose exec -T -u postgres patroni /usr/bin/python3 -c "$4" "$3"
REMOTE
    } | ssh "${ssh_args[@]}" "root@$node" 'bash /dev/fd/3 3<&0 </dev/null'
}

nodes=()
while IFS= read -r node; do
    nodes+=("$node")
done < <(get_node_ips)
for attempt in 1 2; do
    for node in "${nodes[@]}"; do
        if output=$(query_node "$node") && [[ -n "$output" && "$output" != '{"retry": true}' ]]; then
            printf '%s\n' "$output"
            exit 0
        fi
    done
    if (( attempt == 1 )); then
        sleep 1
    fi
done
printf '{"code":"audit_unavailable"}\n'
