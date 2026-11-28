#!/usr/bin/env bash
# ============================================================================
# cluster-health.sh — Сводная диагностика и статус кластера
# ============================================================================
# Вызов: ./clusterctl status [--json] [--strict]
# ============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
export SCRIPT_DIR

# shellcheck source=../lib/common.sh
source "${SCRIPT_DIR}/scripts/lib/common.sh"
# shellcheck source=../lib/deploy.sh
source "${SCRIPT_DIR}/scripts/lib/deploy.sh"

load_cluster_env "${CONFIG_ROOT:-${SCRIPT_DIR}}"

JSON_OUT=false
STRICT_MODE=false
WARNINGS=0
ERRORS=0
NODES_JSON=()
FIRST_VOTER=""
REACHABLE_VOTERS=0
PG_PRIMARIES=0
PG_SYNC_STANDBYS=null
EXPECTED_VOTERS=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        --json)   JSON_OUT=true; shift ;;
        --strict) STRICT_MODE=true; shift ;;
        *)        log_error "Неизвестный флаг status: $1"; exit 1 ;;
    esac
done

check_node_health() {
    local ip="$1" dc="$2" name="$3" idx="$4"
    local is_voter=false
    if is_quorum_node "$idx" "$name"; then is_voter=true; EXPECTED_VOTERS=$((EXPECTED_VOTERS+1)); fi

    if [[ "${DRY_RUN:-false}" == "true" ]]; then
        if [[ "${JSON_OUT}" == "true" ]]; then
            NODES_JSON+=("$(jq -cn --arg node "$name" --arg ip "$ip" --arg dc "$dc" \
                '{$node, $ip, $dc, status: "dry-run"}')")
        else
            log_info "[DRY-RUN] Диагностика ${name} (${ip}, ${dc})"
        fi
        return 0
    fi

    local raw ntp_offset="N/A" disk_pct="N/A" patroni_role="DOWN" swfs_vol="DOWN" swfs_filer="DOWN" sftpgo_up="DOWN" haproxy_up="DOWN"
    if ! raw=$(remote_exec_stdin "${ip}" "${REMOTE_BASE_DIR}" "${PATRONI_API_PORT:-8008}" "${SWFS_VOLUME_PORT:-8082}" "${SWFS_FILER_PORT:-8888}" "${HAPROXY_PG_PORT:-5433}" "$is_voter" "${ETCD_CLIENT_PORT:-2379}" <<'REMOTE_HEALTH'
set -o pipefail
BDIR="$1"; PPORT="$2"; VPORT="$3"; FPORT="$4"; HPORT="$5"
NTP=$(chronyc tracking 2>/dev/null | awk '/System time/{printf "%.1fms", $4*1000}' || echo "N/A")
DISK=$(df -h / | awk 'NR==2{print $5}' || echo "N/A")
PROLE=$(curl -sf --cacert "${BDIR}/certs/ca.crt" --max-time 3 "https://127.0.0.1:${PPORT}/patroni" 2>/dev/null | jq -r '.role // "ERR"' || echo "DOWN")
VSTAT=$(curl -sf --max-time 3 "http://127.0.0.1:${VPORT}/healthz" >/dev/null 2>&1 || curl -sf --max-time 3 "http://127.0.0.1:${VPORT}/status" >/dev/null 2>&1 && echo "OK" || echo "DOWN")
FSTAT=$(curl -sf --max-time 3 "http://127.0.0.1:${FPORT}/healthz" >/dev/null 2>&1 && echo "OK" || echo "DOWN")
HSTAT=$(python3 -c "import socket; s=socket.create_connection(('127.0.0.1', ${HPORT}), 2); s.close()" 2>/dev/null && echo "OK" || echo "DOWN")
SCID=$(cd "${BDIR}" 2>/dev/null && docker compose ps -q sftpgo | head -n1 || true)
SSTAT="DOWN"
if [[ -n "${SCID}" ]] && docker exec "${SCID}" sftpgo ping --config-file /etc/sftpgo/sftpgo.json >/dev/null 2>&1; then
    SSTAT="OK"
fi
ESTAT=SKIP
if [[ "$6" == true ]]; then
    ESTAT=DOWN
    if (cd "$BDIR" && docker compose exec -T etcd etcdctl --endpoints="https://127.0.0.1:$7" --dial-timeout=2s --command-timeout=4s --cacert=/certs/ca.crt --cert=/certs/etcd-client.crt --key=/certs/etcd-client.key endpoint health >/dev/null 2>&1); then ESTAT=OK; fi
fi
echo "${NTP}|${DISK}|${PROLE}|${VSTAT}|${FSTAT}|${HSTAT}|${SSTAT}|${ESTAT}"
REMOTE_HEALTH
    ); then raw=""; fi
    local etcd_state ssh_state=OK
    if [[ "${raw##*$'\n'}" == *'|'*'|'*'|'*'|'*'|'*'|'*'|'* ]]; then
        IFS='|' read -r ntp_offset disk_pct patroni_role swfs_vol swfs_filer haproxy_up sftpgo_up etcd_state <<< "${raw##*$'\n'}"
    else
        ssh_state=DOWN; etcd_state=DOWN
    fi
    if [[ "$is_voter" == true && "$etcd_state" == OK ]]; then
        REACHABLE_VOTERS=$((REACHABLE_VOTERS+1))
        [[ -n "$FIRST_VOTER" ]] || FIRST_VOTER="$ip"
    fi

    case "$patroni_role" in
        master|primary)
            PG_PRIMARIES=$((PG_PRIMARIES+1))
            local synced
            synced=$(remote_exec_stdin "$ip" "$REMOTE_BASE_DIR" "${PG_PORT:-15432}" <<'CHECK_SYNC' || true
set -euo pipefail
cd "$1"
docker compose exec -T -u postgres patroni psql -p "$2" -d postgres -XAt -c "SELECT count(*) FROM pg_stat_replication WHERE state='streaming' AND sync_state IN ('sync','quorum')"
CHECK_SYNC
            )
            if [[ "$synced" =~ ^[0-9]+$ ]]; then PG_SYNC_STANDBYS=$synced; fi
            ;;
    esac
    [[ "${patroni_role}" == "DOWN" || "${patroni_role}" == "ERR" ]] && ERRORS=$((ERRORS + 1))
    [[ "${swfs_vol}" == "DOWN" || "${swfs_filer}" == "DOWN" ]]     && ERRORS=$((ERRORS + 1))
    [[ "${haproxy_up}" == "DOWN" || "${sftpgo_up}" == "DOWN" ]]    && WARNINGS=$((WARNINGS + 1))

    if [[ "${JSON_OUT}" == "true" ]]; then
        NODES_JSON+=("$(jq -cn --arg node "$name" --arg ip "$ip" --arg dc "$dc" \
            --arg ssh "$ssh_state" --arg etcd "$etcd_state" --arg ntp_offset "$ntp_offset" \
            --arg disk_root "$disk_pct" --arg patroni_role "$patroni_role" --arg swfs_volume "$swfs_vol" \
            --arg swfs_filer "$swfs_filer" --arg haproxy "$haproxy_up" --arg sftpgo "$sftpgo_up" \
            '{$node, $ip, $dc, $ssh, $etcd, $ntp_offset, $disk_root, $patroni_role, $swfs_volume, $swfs_filer, $haproxy, $sftpgo}')")
    else
        printf "  %-8s %-15s %-5s NTP:%-9s Disk:%-5s PG:%-8s HAProxy:%-4s Vol:%-4s Filer:%-4s SFTPGo:%s\n" \
            "${name}" "${ip}" "${dc}" "${ntp_offset}" "${disk_pct}" "${patroni_role}" "${haproxy_up}" "${swfs_vol}" "${swfs_filer}" "${sftpgo_up}"
    fi
}

check_pgbackrest_backup() {
    local ip="$1" info latest
    local access_key="${BACKUP_S3_ACCESS_KEY:-}" secret_key="${BACKUP_S3_SECRET_KEY:-}"
    if [[ -z "$access_key" || "$access_key" == *FIXME* || -z "$secret_key" || "$secret_key" == *FIXME* ||
          -z "${BACKUP_S3_BUCKET:-}" || -z "${BACKUP_S3_ENDPOINT:-}" ]]; then
        backup_status=not_configured
        return 0
    fi
    [[ -n "$ip" ]] || return 0
    if ! info=$(remote_exec_stdin "$ip" "$REMOTE_BASE_DIR" "$CLUSTER_SLUG" 2>/dev/null <<'REMOTE_BACKUP'
set -euo pipefail
cd "$1"
docker compose exec -T -u postgres patroni pgbackrest --stanza="$2" info --output=json
REMOTE_BACKUP
    ); then
        return 0
    fi

    # pgBackRest can return successful JSON with an error inside the stanza status.
    if ! latest=$(jq -er --arg stanza "$CLUSTER_SLUG" '
        .[] | select(.name == $stanza and (.status.code == 0 or .status.code == 2))
        | select((.backup | type) == "array")
        | [.backup[] | select(.error != true)] as $backups
        | if ($backups | length) == 0 then
            ["empty", "none", ""]
          else
            ($backups | max_by(.timestamp.stop // 0)) as $backup
            | select(($backup.label | type) == "string" and ($backup.label | length) > 0)
            | ["available", $backup.label,
                ($backup.timestamp.stop | if type == "number" then todateiso8601 else "" end)]
          end | @tsv
    ' <<< "$info" 2>/dev/null); then
        return 0
    fi
    IFS=$'\t' read -r backup_status last_backup last_backup_at <<< "$latest"
}

if [[ "${JSON_OUT}" != "true" ]]; then
    log_step "Состояние узлов кластера"
fi
for_each_node check_node_health

swfs_repl_ok=true
swfs_replication_policy="${SWFS_DEFAULT_REPLICATION:-100}"
ssl_days="N/A"
last_backup="N/A"
backup_status=unavailable
last_backup_at=""

if [[ "${DRY_RUN:-false}" != "true" ]]; then
    if (( PG_PRIMARIES != 1 )); then
        ERRORS=$((ERRORS+1))
    elif (( ${PG_SYNC_STANDBY_COUNT:-0} > 0 )) && { [[ "$PG_SYNC_STANDBYS" == null ]] || (( PG_SYNC_STANDBYS < PG_SYNC_STANDBY_COUNT )); }; then
        ERRORS=$((ERRORS+1))
        if [[ "$JSON_OUT" != true ]]; then log_error "Синхронные реплики: $PG_SYNC_STANDBYS, цель $PG_SYNC_STANDBY_COUNT"; fi
    fi
    if (( EXPECTED_VOTERS == 0 || REACHABLE_VOTERS < EXPECTED_VOTERS / 2 + 1 )); then
        ERRORS=$((ERRORS+1))
    elif (( REACHABLE_VOTERS != EXPECTED_VOTERS )); then
        WARNINGS=$((WARNINGS+1))
    fi
    local_ip="$FIRST_VOTER"
    if [[ -z "$local_ip" ]]; then
        swfs_repl_ok=false
    else
        master_peers=$(build_swfs_master_peers)
        dry_fix=$(remote_exec "${local_ip}" "FCID=\$(cd '${REMOTE_BASE_DIR}' && docker compose ps -q swfs-filer | head -n1); [[ -n \"\${FCID}\" ]] && docker exec -i \"\${FCID}\" weed shell -master='${master_peers}' -filer='127.0.0.1:${SWFS_FILER_PORT:-8888}' <<< $'lock\nvolume.fix.replication\nunlock' || echo 'ERR'" 2>/dev/null || echo "ERR")
        if echo "${dry_fix}" | grep -qiE "replicating|copying|deleting|under[ -]replicated|over[ -]replicated|flag provided|\bERR\b|error:" ||
            ! verify_volume_placement "$local_ip" >/dev/null; then
            swfs_repl_ok=false
            WARNINGS=$((WARNINGS + 1))
            if [[ "${JSON_OUT}" != "true" ]]; then
                log_warn "SeaweedFS: не подтверждены метки и размещение томов для политики ${swfs_replication_policy}"
            fi
        else
            if [[ "${JSON_OUT}" != "true" ]]; then
                log_info "  ✅ Репликация томов SeaweedFS в норме"
            fi
        fi
    fi
    cert_path="${CONFIG_ROOT:-${SCRIPT_DIR}}/.ssl/certificates/${DOMAIN}.crt"
    if [[ -f "${cert_path}" ]]; then
        ssl_days=$(python3 - "${cert_path}" <<'PYEOF'
import datetime, subprocess, sys
out = subprocess.check_output(["openssl", "x509", "-in", sys.argv[1], "-noout", "-enddate"], text=True).strip()
dt_str = out.split("=", 1)[1].replace(" GMT", "").strip()
exp = datetime.datetime.strptime(dt_str, "%b %d %H:%M:%S %Y").replace(tzinfo=datetime.timezone.utc)
print((exp - datetime.datetime.now(datetime.timezone.utc)).days)
PYEOF
        ) || ssl_days="N/A"
        if [[ "${ssl_days}" != "N/A" ]] && (( ssl_days < 14 )); then
            WARNINGS=$((WARNINGS + 1))
        fi
    else
        WARNINGS=$((WARNINGS + 1))
    fi

    check_pgbackrest_backup "$local_ip"

    if [[ "${JSON_OUT}" != "true" ]]; then
        log_step "SSL и Бэкапы"
        log_info "  SSL (${DOMAIN}): осталось дней = ${ssl_days}"
        case "$backup_status" in
            not_configured) log_info "  pgBackRest: репозиторий не настроен" ;;
            unavailable)    log_info "  pgBackRest: не удалось проверить репозиторий" ;;
            *)              log_info "  Последний pgBackRest бэкап: ${last_backup}" ;;
        esac
    fi
fi

if [[ "${JSON_OUT}" == "true" ]]; then
    nodes_joined=$(IFS=,; printf '%s' "${NODES_JSON[*]-}")
    jq -cn --argjson nodes "[$nodes_joined]" --argjson pg_primaries "$PG_PRIMARIES" \
        --argjson pg_sync_standbys "$PG_SYNC_STANDBYS" --argjson pg_sync_target "${PG_SYNC_STANDBY_COUNT:-0}" \
        --argjson etcd_healthy_voters "$REACHABLE_VOTERS" --argjson etcd_expected_voters "$EXPECTED_VOTERS" \
        --argjson swfs_replication_healthy "$swfs_repl_ok" --arg swfs_replication_policy "$swfs_replication_policy" \
        --arg ssl_days_remaining "$ssl_days" --arg last_backup "$last_backup" \
        --arg backup_status "$backup_status" --arg last_backup_at "$last_backup_at" \
        --argjson warnings "$WARNINGS" --argjson errors "$ERRORS" \
        '{$nodes, $pg_primaries, $pg_sync_standbys, $pg_sync_target, $etcd_healthy_voters, $etcd_expected_voters,
          $swfs_replication_healthy, $swfs_replication_policy, $ssl_days_remaining, $last_backup, $backup_status,
          last_backup_at: (if $last_backup_at == "" then null else $last_backup_at end), $warnings, $errors}'
fi

if (( ERRORS > 0 )); then
    if [[ "${JSON_OUT}" != "true" ]]; then
        log_error "Статус: CRITICAL (errors=${ERRORS}, warnings=${WARNINGS})"
    fi
    exit 1
fi

if [[ "${STRICT_MODE}" == "true" && "${WARNINGS}" -gt 0 ]]; then
    if [[ "${JSON_OUT}" != "true" ]]; then
        log_error "Статус (--strict): найдены предупреждения (${WARNINGS})"
    fi
    exit 1
fi

if [[ "${JSON_OUT}" != "true" ]]; then
    log_info "✅ Кластер здоров (warnings=${WARNINGS})"
fi
