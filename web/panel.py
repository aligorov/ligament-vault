#!/usr/bin/env python3
"""
Ligament Vault — Единая HTTPS Веб-панель управления кластером (:8443)
Без внешних зависимостей (чистый Python 3 stdlib + TLS + Rate-Limit + CSRF).
"""

import hashlib
import hmac
import http.cookies
import ipaddress
import json
import os
import re
import secrets
import shlex
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

REPO_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
WEB_DIR = os.path.abspath(os.path.dirname(__file__))
sys.path.insert(0, os.path.join(REPO_DIR, "scripts", "lib"))
from audit_filters import encode_cursor, parse_audit_query
from config_db import Store
from node_address import valid_node_address

CONFIG_ROOT = os.environ.get("CONFIG_ROOT", REPO_DIR)
STATE_DIR = os.path.join(CONFIG_ROOT, ".state", "panel")

SESSIONS = {}  # token -> {"csrf": str, "exp": float}
RATE_LIMIT = {}  # ip -> [timestamps]
TASKS = {}  # task_id -> {"cmd": str, "status": str, "rc": int|None, "log": list[str], "started": float}
LOCK = threading.Lock()

SESSION_TTL = 43200  # 12 часов
MAX_FAILED_LOGINS = 10
FAIL_WINDOW_SEC = 300
MAX_TASKS_KEEP = 20
MAX_TASK_LOG_LINES = 5000
OVERVIEW_MAX_AGE = 120
OVERVIEW_TIMEOUT = 75
AUDIT_TIMEOUT = 18
AUDIT_READERS = threading.BoundedSemaphore(4)
API_DOCS_ASSETS = {
    "/api-docs": ("api-docs.html", "text/html; charset=utf-8"),
    "/api-docs/": ("api-docs.html", "text/html; charset=utf-8"),
    "/api-docs/assets/api-docs.css": ("api-docs.css", "text/css; charset=utf-8"),
    "/api-docs/assets/api-docs.js": ("api-docs.js", "text/javascript; charset=utf-8"),
}
API_DOCS_CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def read_config():
    return Store(CONFIG_ROOT).read()


def read_secrets_dict():
    return Store(CONFIG_ROOT).read(include_secrets=True)


def node_inventory(raw):
    nodes = []
    for entry in raw.split():
        fields = entry.split(":")
        if len(fields) == 3:
            address, dc, name = fields
            nodes.append({"node": name, "ip": address, "dc": dc})
    return nodes


def run_audit_query(request):
    command = ["bash", os.path.join(REPO_DIR, "scripts", "ops", "audit-query.sh")]
    with subprocess.Popen(
        command, cwd=REPO_DIR, env={**os.environ, "CONFIG_ROOT": CONFIG_ROOT},
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, encoding="utf-8", start_new_session=True,
    ) as process:
        try:
            output, _ = process.communicate(json.dumps(request, ensure_ascii=False), timeout=AUDIT_TIMEOUT)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
            raise
        if process.returncode != 0:
            raise ValueError("Audit subprocess failed")
    result = json.loads(output)
    if not isinstance(result, dict):
        raise ValueError("Invalid audit response")
    return result


def audit_page(query):
    try:
        filters, request = parse_audit_query(query)
    except ValueError as exc:
        return 400, {"code": "invalid_audit_filters", "error": str(exc)}
    not_ready = {"code": "audit_not_ready", "error": "Журнал ещё не подключён. Выполните настройку журнала на контроллере."}
    unavailable = {"code": "audit_unavailable", "error": "Не удалось прочитать журнал. Повторите запрос."}
    if not os.path.exists(os.path.join(CONFIG_ROOT, ".cluster_installed")):
        return 503, not_ready
    if not AUDIT_READERS.acquire(blocking=False):
        return 503, unavailable
    try:
        result = run_audit_query(request)
        if result.get("code") == "audit_not_ready":
            return 503, not_ready
        items = result.get("items")
        if (not isinstance(items, list) or len(items) > request["limit"]
                or not isinstance(result.get("has_more"), bool)
                or not all(isinstance(item, dict) and isinstance(item.get("received_at"), str)
                           and isinstance(item.get("event_id"), str) for item in items)):
            return 503, unavailable
        next_cursor = None
        if items and result["has_more"]:
            last = items[-1]
            next_cursor = encode_cursor(filters, last["received_at"], last["event_id"])
        nodes = node_inventory(read_config().get("CLUSTER_NODES", ""))
        return 200, {"items": items, "next_cursor": next_cursor, "nodes": [node["node"] for node in nodes],
                     "from": filters["from"], "to": filters["to"]}
    except (OSError, subprocess.SubprocessError, ValueError):
        return 503, unavailable
    finally:
        AUDIT_READERS.release()


def parse_cluster_health(output, inventory):
    expected = sorted((node["node"], node["ip"], node["dc"]) for node in inventory)
    for line in reversed(output.splitlines()):
        if line.lstrip().startswith("{"):
            health = json.loads(line)
            nodes = health.get("nodes")
            if (isinstance(nodes, list)
                    and all(isinstance(node, dict) and node.get("ssh") in ("OK", "DOWN")
                            and all(isinstance(node.get(key), str) for key in ("node", "ip", "dc"))
                            for node in nodes)
                    and sorted((node["node"], node["ip"], node["dc"]) for node in nodes) == expected
                    and type(health.get("errors")) is int and health["errors"] >= 0
                    and type(health.get("warnings")) is int and health["warnings"] >= 0
                    and isinstance(health.get("swfs_replication_healthy"), bool)):
                return health
            break
    raise ValueError("Некорректный ответ проверки узлов")


def run_cluster_health():
    command = [os.path.join(REPO_DIR, "ligactl"), "status", "--json"]
    with subprocess.Popen(command, cwd=REPO_DIR, env={**os.environ, "CONFIG_ROOT": CONFIG_ROOT},
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          text=True, errors="replace", start_new_session=True) as process:
        try:
            output, _ = process.communicate(timeout=OVERVIEW_TIMEOUT)
        except subprocess.TimeoutExpired:
            # Stop the entire probe, including SSH processes started by the CLI.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
            raise
    return output


def probe_public_tls(domain, port):
    unavailable = {"state": "unavailable", "days_remaining": None}
    try:
        port = int(port)
        if not valid_node_address(domain) or domain == "files.company.com" or not 1 <= port <= 65535:
            return unavailable
        peer = subprocess.run(
            ["openssl", "s_client", "-connect", f"{domain}:{port}", "-servername", domain,
             "-verify_hostname", domain, "-verify_return_error"],
            input="", capture_output=True, text=True, timeout=6,
        )
        if peer.returncode:
            diagnostics = f"{peer.stdout}\n{peer.stderr}".lower()
            if "verify error" in diagnostics or "verification error" in diagnostics:
                return {"state": "invalid", "days_remaining": None}
            return unavailable
        certificate = re.search(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----",
                                peer.stdout, re.DOTALL)
        if certificate is None:
            return unavailable
        expiry = subprocess.run(
            ["openssl", "x509", "-noout", "-enddate"], input=certificate.group(0) + "\n",
            capture_output=True, text=True, timeout=2, check=True,
        ).stdout.strip()
        if not expiry.startswith("notAfter="):
            return unavailable
        days = int((ssl.cert_time_to_seconds(expiry.removeprefix("notAfter=")) - time.time()) // 86400)
        return {"state": "valid", "days_remaining": days}
    except (OSError, ValueError, subprocess.SubprocessError):
        return unavailable


class ClusterOverview:
    def __init__(self):
        self.lock = threading.Lock()
        self.context = None
        self.running = False
        self.health = None
        self.checked_at = None
        self.checked_monotonic = None
        self.error = None

    def _poll(self, context, inventory, domain, port):
        health = None
        error = None
        try:
            health = parse_cluster_health(run_cluster_health(), inventory)
            health["public_tls"] = probe_public_tls(domain, port)
        except subprocess.TimeoutExpired:
            error = "Время опроса узлов истекло. Проверьте доступность узлов по SSH."
        except ValueError:
            error = "Команда проверки не вернула данные по всем узлам. Проверьте `ligactl status --json`."
        except OSError:
            error = "Не удалось запустить проверку узлов."
        finally:
            with self.lock:
                self.running = False
                if self.context is context:
                    self.error = error
                    if health is not None and error is None:
                        self.health = health
                        self.checked_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                        self.checked_monotonic = time.monotonic()

    def view(self, config, installed, inventory, start):
        fingerprint = (installed, tuple(sorted(config.items())))
        with self.lock:
            if self.context is None or self.context[0] != fingerprint:
                # A new context must not receive an in-flight result for an old configuration.
                self.context = (fingerprint,)
                self.health = None
                self.checked_at = None
                self.checked_monotonic = None
                self.error = None
            configured = bool(inventory) and all(valid_node_address(node["ip"]) for node in inventory)
            if installed and start and configured and not self.running:
                worker = threading.Thread(target=self._poll, args=(
                    self.context, inventory, config.get("DOMAIN", ""), config.get("HTTPS_PORT", "443"),
                ), daemon=True, name="cluster-overview")
                try:
                    worker.start()
                except RuntimeError:
                    self.error = "Не удалось запустить проверку узлов."
                else:
                    self.running = True
                    self.error = None
            if installed and not configured:
                state, error = "unavailable", "Проверьте адреса узлов в настройках кластера."
            elif installed and self.running:
                state, error = "checking", None
            elif self.health is None:
                state, error = ("unavailable" if self.error else "unchecked"), self.error
            else:
                stale = self.error or time.monotonic() - self.checked_monotonic >= OVERVIEW_MAX_AGE
                state, error = ("stale" if stale else "fresh"), self.error
            return {"health": self.health, "health_state": state,
                    "checked_at": self.checked_at, "health_error": error}


CLUSTER_OVERVIEW = ClusterOverview()


def get_admin_credentials():
    cfg = read_secrets_dict()
    return cfg.get("PANEL_ADMIN_USER") or cfg["SFTPGO_ADMIN_USERNAME"], cfg["PANEL_ADMIN_PASSWORD"]


def _validate_cluster_updates(updates):
    cleaned = {}
    for k, raw in updates.items():
        v = str(raw).strip()
        if any(ch in v for ch in ("\r", "\n", "\x00")):
            raise ValueError(f"Поле {k} содержит недопустимый перенос строки")
        if k == "CLUSTER_NODES":
            tokens = v.split()
            if not tokens:
                raise ValueError("CLUSTER_NODES не может быть пустым")
            for tok in tokens:
                parts = tok.split(":")
                if len(parts) != 3:
                    raise ValueError(f"Некорректная запись узла: {tok} (ожидается адрес:dc:node)")
                if not valid_node_address(parts[0]):
                    raise ValueError(f"Некорректный DNS-адрес ноды: {parts[0]}")
                if not re.match(r"^[a-zA-Z0-9_-]{1,32}$", parts[1]) or not re.match(r"^[a-zA-Z0-9_-]{1,32}$", parts[2]):
                    raise ValueError(f"Некорректный DC/имя узла: {tok}")
            cleaned[k] = " ".join(tokens)
        elif k == "DOMAIN":
            if v and not re.match(r"^[a-zA-Z0-9.-]{1,253}$", v):
                raise ValueError("Некорректный формат домена DOMAIN")
            cleaned[k] = v
        elif k in ("HTTPS_PORT", "SFTP_PORT", "FTPS_PORT"):
            p = int(v)
            if not (1 <= p <= 65535):
                raise ValueError(f"Порт {k} должен быть в диапазоне 1..65535")
            cleaned[k] = str(p)
        elif k == "WORM_RETENTION_DAYS":
            d = int(v)
            if not (1 <= d <= 36500):
                raise ValueError("WORM_RETENTION_DAYS должен быть от 1 до 36500")
            cleaned[k] = str(d)
        elif k == "WORM_RETENTION_MODE":
            if v not in ("COMPLIANCE", "GOVERNANCE"):
                raise ValueError("WORM_RETENTION_MODE должен быть COMPLIANCE или GOVERNANCE")
            cleaned[k] = v
        elif k == "ADMIN_SSH_NET":
            nets = [x.strip() for x in re.split(r"[\s,]+", v) if x.strip()]
            if not nets:
                raise ValueError("ADMIN_SSH_NET не может быть пустым")
            for net in nets:
                ipaddress.ip_network(net, strict=False)
            cleaned[k] = " ".join(nets)
        elif k in ("LIGAMENT_2FA_ENABLED", "LIGAMENT_2FA_FAIL_OPEN"):
            if v not in ("true", "false"):
                raise ValueError(f"{k} должен быть true или false")
            cleaned[k] = v
        elif k == "LIGAMENT_2FA_API_URL":
            if v and not re.match(r"^https?://[^\s'\"\\]+$", v):
                raise ValueError("Некорректный URL Ligament 2FA")
            cleaned[k] = v
        elif k == "FAILOVER_MODE":
            if v not in ("dns", "floating-ip", "hybrid"):
                raise ValueError("FAILOVER_MODE должен быть dns, floating-ip или hybrid")
            cleaned[k] = v
        elif k == "ARBITER_IP":
            if v:
                if not valid_node_address(v):
                    raise ValueError("Укажите DNS-имя или IPv4 арбитра")
            cleaned[k] = v
    return cleaned


def ensure_tls_cert():
    cenv = read_config()
    domain = cenv.get("DOMAIN", "")
    le_crt = os.path.join(CONFIG_ROOT, ".ssl", "certificates", f"{domain}.crt")
    le_key = os.path.join(CONFIG_ROOT, ".ssl", "certificates", f"{domain}.key")
    if domain and os.path.exists(le_crt) and os.path.exists(le_key):
        return le_crt, le_key

    os.makedirs(STATE_DIR, exist_ok=True)
    crt = os.path.join(STATE_DIR, "panel.crt")
    key = os.path.join(STATE_DIR, "panel.key")
    if os.path.exists(crt) and os.path.exists(key):
        return crt, key

    sans = ["DNS:localhost", "IP:127.0.0.1"]
    if domain:
        sans.append(f"DNS:{domain}")
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("1.1.1.1", 80))
        local_ip = s.getsockname()[0]
        s.close()
        sans.append(f"IP:{local_ip}")
    except Exception:
        pass

    subprocess.run(
        [
            "openssl", "req", "-x509", "-nodes", "-newkey", "ec",
            "-pkeyopt", "ec_paramgen_curve:prime256v1",
            "-days", "825", "-keyout", key, "-out", crt,
            "-subj", "/CN=Ligament Vault Control Panel/O=Ligament",
            "-addext", f"subjectAltName={','.join(dict.fromkeys(sans))}",
        ],
        check=True,
        capture_output=True,
    )
    os.chmod(key, 0o600)
    return crt, key


def get_orchestrator_pubkey():
    identity = read_config().get("SSH_IDENTITY_FILE") or os.path.expanduser("~/.ssh/id_ed25519")
    for candidate in (identity + ".pub",):
        if os.path.exists(candidate):
            return open(candidate, "r", encoding="utf-8").read().strip()
    return ""


def bootstrap_remote_vps_ssh(ip, ssh_port, root_password, pubkey):
    """Разово подключается к новому VPS по паролю (или существующему ключу),
    прописывает SSH-ключ оркестратора и ставит Docker при необходимости."""
    qpub = shlex.quote(pubkey)
    remote_cmd = (
        f"mkdir -p /root/.ssh && chmod 700 /root/.ssh && "
        f"touch /root/.ssh/authorized_keys && chmod 600 /root/.ssh/authorized_keys && "
        f"(grep -Fqx {qpub} /root/.ssh/authorized_keys || echo {qpub} >> /root/.ssh/authorized_keys) && "
        f"(command -v docker >/dev/null 2>&1 || (curl -fsSL https://get.docker.com | sh && systemctl enable --now docker)) && "
        f"apt-get clean >/dev/null 2>&1 || true && "
        f"echo VPS_BOOTSTRAP_OK"
    )
    base_ssh = [
        "ssh", "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ConnectTimeout=10", "-p", str(ssh_port), f"root@{ip}", remote_cmd,
    ]
    # 1. Сначала пробуем без пароля (если ключ уже был добавлен)
    r_key = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=8", "-p", str(ssh_port), f"root@{ip}", remote_cmd],
        capture_output=True, text=True, timeout=180,
    )
    if r_key.returncode == 0 and "VPS_BOOTSTRAP_OK" in r_key.stdout:
        return True, "Узел подключен по SSH-ключу, Docker готов"

    if not root_password:
        return False, "Ключ еще не прописан на целевом VPS — укажите пароль root для автоматического подключения"

    # Пароль поступает sshpass через отдельный ввод.
    if shutil_which("sshpass"):
        r_pw = subprocess.run(
            ["sshpass", "-d", "0", *base_ssh], input=root_password + "\n",
            capture_output=True, text=True, timeout=180,
        )
        if r_pw.returncode == 0 and "VPS_BOOTSTRAP_OK" in r_pw.stdout:
            return True, "SSH-ключ автоматически установлен по паролю, Docker готов"
        return False, (r_pw.stderr or r_pw.stdout or "Ошибка подключения по SSH").strip()

    # 3. Fallback через stdlib pty (если sshpass не установлен)
    import pty
    pid, fd = pty.fork()
    if pid == 0:
        os.execvp("ssh", base_ssh)
    output = b""
    pw_sent = False
    deadline = time.time() + 180
    while time.time() < deadline:
        try:
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            output += chunk
            low = output.lower()
            if (b"password:" in low) and not pw_sent:
                os.write(fd, (root_password + "\n").encode("utf-8"))
                pw_sent = True
        except OSError:
            break
    os.close(fd)
    _, status = os.waitpid(pid, 0)
    decoded = output.decode("utf-8", "replace")
    if os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0 and "VPS_BOOTSTRAP_OK" in decoded:
        return True, "SSH-ключ установлен, Docker готов"
    return False, "Не удалось подключиться по SSH (проверьте IP, порт и пароль root)"


def shutil_which(cmd):
    for p in os.environ.get("PATH", "").split(os.pathsep):
        full = os.path.join(p, cmd)
        if os.path.isfile(full) and os.access(full, os.X_OK):
            return full
    return None


def start_async_task(label, argv):
    task_id = uuid.uuid4().hex[:12]
    with LOCK:
        for t in TASKS.values():
            if t["status"] == "running":
                return None, "Другая задача уже выполняется — дождитесь ее завершения в консоли"
        if len(TASKS) >= MAX_TASKS_KEEP:
            done_ids = sorted(
                (k for k, v in TASKS.items() if v["status"] != "running"),
                key=lambda k: TASKS[k]["started"],
            )
            for old_id in done_ids[: len(TASKS) - MAX_TASKS_KEEP + 1]:
                TASKS.pop(old_id, None)
        TASKS[task_id] = {
            "id": task_id,
            "label": label,
            "status": "running",
            "rc": None,
            "log": [f"▶ Запуск: {label}"],
            "started": time.time(),
        }

    def runner():
        env = {**os.environ, "CONFIG_ROOT": CONFIG_ROOT}
        try:
            proc = subprocess.Popen(
                argv,
                cwd=REPO_DIR,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            assert proc.stdout is not None
            for line in proc.stdout:
                clean = re.sub(r"\x1b\[[0-9;]*m", "", line.rstrip("\n"))
                with LOCK:
                    log_arr = TASKS[task_id]["log"]
                    if len(log_arr) >= MAX_TASK_LOG_LINES:
                        del log_arr[:500]
                    log_arr.append(clean)
            rc = proc.wait()
            with LOCK:
                TASKS[task_id]["rc"] = rc
                TASKS[task_id]["status"] = "success" if rc == 0 else "failed"
                TASKS[task_id]["log"].append(f"■ Завершено с кодом {rc}")
        except Exception as exc:
            with LOCK:
                TASKS[task_id]["rc"] = 1
                TASKS[task_id]["status"] = "failed"
                TASKS[task_id]["log"].append(f"[ERROR] {exc}")

    threading.Thread(target=runner, daemon=True).start()
    return task_id, None


class PanelHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def send_security_headers(self, csp=None):
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Strict-Transport-Security", "max-age=31536000")
        self.send_header(
            "Content-Security-Policy",
            csp or "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
        )

    def send_json(self, code, payload, extra_headers=None):
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_security_headers()
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def read_body_json(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > 1_048_576:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def _is_rate_limited(self, client_ip):
        now = time.time()
        with LOCK:
            attempts = [t for t in RATE_LIMIT.get(client_ip, []) if now - t < FAIL_WINDOW_SEC]
            if attempts:
                RATE_LIMIT[client_ip] = attempts
            else:
                RATE_LIMIT.pop(client_ip, None)
            if len(RATE_LIMIT) > 4096:
                stale = [ip for ip, ts_list in RATE_LIMIT.items() if not ts_list or now - ts_list[-1] >= FAIL_WINDOW_SEC]
                for ip in stale:
                    RATE_LIMIT.pop(ip, None)
            return len(attempts) >= MAX_FAILED_LOGINS

    def _record_auth_failure(self, client_ip):
        now = time.time()
        with LOCK:
            attempts = [t for t in RATE_LIMIT.get(client_ip, []) if now - t < FAIL_WINDOW_SEC]
            attempts.append(now)
            RATE_LIMIT[client_ip] = attempts

    def check_session(self, require_csrf=False):
        self._rate_limited = False
        client_ip = self.client_address[0]
        auth_hdr = self.headers.get("Authorization", "")
        if auth_hdr.startswith("Bearer "):
            if self._is_rate_limited(client_ip):
                self._rate_limited = True
                return False
            _, admin_pw = get_admin_credentials()
            if admin_pw and hmac.compare_digest(auth_hdr[7:].strip(), admin_pw):
                with LOCK:
                    RATE_LIMIT.pop(client_ip, None)
                return True
            self._record_auth_failure(client_ip)
            return False

        cookie_hdr = self.headers.get("Cookie", "")
        jar = http.cookies.SimpleCookie()
        jar.load(cookie_hdr)
        sid = jar["lv_session"].value if "lv_session" in jar else ""
        now = time.time()
        with LOCK:
            expired = [k for k, v in SESSIONS.items() if v["exp"] < now]
            for k in expired:
                SESSIONS.pop(k, None)
            sess = SESSIONS.get(sid)
            if not sess or sess["exp"] < now:
                SESSIONS.pop(sid, None)
                return False
            if require_csrf:
                csrf = self.headers.get("X-CSRF-Token", "")
                if not csrf or not hmac.compare_digest(csrf, sess["csrf"]):
                    return False
            return True

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path in API_DOCS_ASSETS:
            filename, media_type = API_DOCS_ASSETS[path]
            try:
                with open(os.path.join(WEB_DIR, filename), "rb") as asset:
                    body = asset.read()
            except OSError:
                self.send_json(503, {"error": "Документация API временно недоступна"})
                return
            self.send_response(200)
            self.send_header("Content-Type", media_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            self.send_security_headers(API_DOCS_CSP)
            self.end_headers()
            self.wfile.write(body)
            return

        if path in ("/", "/index.html"):
            with open(os.path.join(WEB_DIR, "index.html"), "rb") as f:
                html = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.send_security_headers()
            self.end_headers()
            self.wfile.write(html)
            return

        if path == "/api/v1/health":
            self.send_json(200, {"ok": True})
            return

        if path == "/api/v1/auth/session":
            if not self.check_session():
                code = 429 if getattr(self, "_rate_limited", False) else 401
                self.send_json(code, {"authenticated": False})
                return
            jar = http.cookies.SimpleCookie(self.headers.get("Cookie", ""))
            sid = jar["lv_session"].value if "lv_session" in jar else ""
            csrf = SESSIONS.get(sid, {}).get("csrf", "")
            self.send_json(200, {"authenticated": True, "csrf": csrf})
            return

        if not self.check_session():
            if getattr(self, "_rate_limited", False):
                self.send_json(429, {"error": "Слишком много неудачных попыток. Подождите 5 минут."})
            else:
                self.send_json(401, {"error": "Требуется авторизация"})
            return

        if path == "/api/v1/openapi.json":
            try:
                with open(os.path.join(WEB_DIR, "openapi.json"), encoding="utf-8") as spec:
                    schema = json.load(spec)
            except (OSError, ValueError):
                self.send_json(503, {"error": "Описание OpenAPI временно недоступно"})
                return
            self.send_json(200, schema)
            return

        if path == "/api/v1/overview":
            cenv = read_config()
            installed = os.path.exists(os.path.join(CONFIG_ROOT, ".cluster_installed"))
            nodes_raw = cenv.get("CLUSTER_NODES", "")
            inventory = node_inventory(nodes_raw)
            start_probe = parse_qs(parsed.query).get("live") == ["1"]
            overview = CLUSTER_OVERVIEW.view(cenv, installed, inventory, start_probe)

            pubkey = get_orchestrator_pubkey()
            senv = read_secrets_dict()
            bk_ak = senv.get("BACKUP_S3_ACCESS_KEY", "")
            bk_sk = senv.get("BACKUP_S3_SECRET_KEY", "")
            backup_configured = bool(bk_ak and "FIXME" not in bk_ak and bk_sk and "FIXME" not in bk_sk)
            self.send_json(
                200,
                {
                    "installed": installed,
                    "inventory": inventory,
                    "orchestrator_pubkey": pubkey,
                    "backup_configured": backup_configured,
                    "config": {
                        "PROJECT_NAME": cenv.get("PROJECT_NAME", "Ligament Vault"),
                        "CLUSTER_SLUG": cenv.get("CLUSTER_SLUG", "ligament-vault"),
                        "CLUSTER_NODES": nodes_raw,
                        "DOMAIN": cenv.get("DOMAIN", ""),
                        "HTTPS_PORT": cenv.get("HTTPS_PORT", "443"),
                        "SFTP_PORT": cenv.get("SFTP_PORT", "2022"),
                        "FTPS_PORT": cenv.get("FTPS_PORT", "21"),
                        "ADMIN_SSH_NET": cenv.get("ADMIN_SSH_NET", "0.0.0.0/0"),
                        "WORM_RETENTION_MODE": cenv.get("WORM_RETENTION_MODE", "COMPLIANCE"),
                        "WORM_RETENTION_DAYS": cenv.get("WORM_RETENTION_DAYS", "365"),
                        "LIGAMENT_2FA_ENABLED": cenv.get("LIGAMENT_2FA_ENABLED", "false"),
                        "LIGAMENT_2FA_API_URL": cenv.get("LIGAMENT_2FA_API_URL", ""),
                        "LIGAMENT_2FA_FAIL_OPEN": cenv.get("LIGAMENT_2FA_FAIL_OPEN", "false"),
                        "FAILOVER_MODE": cenv.get("FAILOVER_MODE", "dns"),
                        "ARBITER_IP": cenv.get("ARBITER_IP", ""),
                        "BACKUP_S3_ENDPOINT": "" if "backup-provider.com" in senv.get("BACKUP_S3_ENDPOINT", "") else senv.get("BACKUP_S3_ENDPOINT", ""),
                        "BACKUP_S3_REGION": senv.get("BACKUP_S3_REGION", "us-east-1"),
                        "BACKUP_S3_BUCKET": senv.get("BACKUP_S3_BUCKET", ""),
                    },
                    **overview,
                },
            )
            return

        if path == "/api/v1/audit/events":
            self.send_json(*audit_page(parsed.query))
            return

        if path == "/api/v1/users":
            installed = os.path.exists(os.path.join(CONFIG_ROOT, ".cluster_installed"))
            if not installed:
                self.send_json(200, {"users": [], "installed": False})
                return
            res = subprocess.run(
                [os.path.join(REPO_DIR, "ligactl"), "user", "list", "--json"],
                cwd=REPO_DIR,
                env={**os.environ, "CONFIG_ROOT": CONFIG_ROOT},
                capture_output=True,
                text=True,
                timeout=20,
            )
            if res.returncode != 0:
                self.send_json(500, {"error": res.stderr.strip() or "Не удалось получить список пользователей"})
                return
            try:
                users = json.loads(res.stdout)
            except Exception:
                users = []
            f_res = subprocess.run(
                [os.path.join(REPO_DIR, "ligactl"), "user", "list-folders"],
                cwd=REPO_DIR,
                env={**os.environ, "CONFIG_ROOT": CONFIG_ROOT},
                capture_output=True,
                text=True,
                timeout=15,
            )
            try:
                folders = json.loads(f_res.stdout) if f_res.returncode == 0 else []
            except Exception:
                folders = []
            self.send_json(200, {"users": users, "folders": folders, "installed": True})
            return

        if path == "/api/v1/tasks":
            with LOCK:
                items = sorted(TASKS.values(), key=lambda x: x["started"], reverse=True)[:10]
                summary = [{k: v for k, v in t.items() if k != "log"} | {"lines": len(t["log"])} for t in items]
            self.send_json(200, {"tasks": summary})
            return

        if path.startswith("/api/v1/tasks/"):
            tid = path.rsplit("/", 1)[-1]
            qs = parse_qs(parsed.query)
            offset = int(qs.get("offset", ["0"])[0])
            with LOCK:
                t = TASKS.get(tid)
                if not t:
                    self.send_json(404, {"error": "Задача не найдена"})
                    return
                chunk = t["log"][offset:]
                payload = {
                    "id": t["id"],
                    "label": t["label"],
                    "status": t["status"],
                    "rc": t["rc"],
                    "elapsed_sec": int(time.time() - t["started"]),
                    "next_offset": offset + len(chunk),
                    "lines": chunk,
                }
            self.send_json(200, payload)
            return

        self.send_json(404, {"error": "Not found"})

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        client_ip = self.client_address[0]

        if path == "/api/v1/auth/login":
            now = time.time()
            with LOCK:
                attempts = [t for t in RATE_LIMIT.get(client_ip, []) if now - t < FAIL_WINDOW_SEC]
                RATE_LIMIT[client_ip] = attempts
                if len(attempts) >= MAX_FAILED_LOGINS:
                    self.send_json(429, {"error": "Слишком много попыток входа. Подождите 5 минут."})
                    return

            body = self.read_body_json()
            exp_user, exp_pw = get_admin_credentials()
            in_user = str(body.get("username", ""))
            in_pw = str(body.get("password", ""))
            if exp_pw and hmac.compare_digest(in_user, exp_user) and hmac.compare_digest(in_pw, exp_pw):
                sid = secrets.token_urlsafe(32)
                csrf = secrets.token_hex(16)
                with LOCK:
                    SESSIONS[sid] = {"csrf": csrf, "exp": now + SESSION_TTL}
                    RATE_LIMIT.pop(client_ip, None)
                cookie = f"lv_session={sid}; HttpOnly; Secure; SameSite=Strict; Path=/; Max-Age={SESSION_TTL}"
                self.send_json(200, {"ok": True, "csrf": csrf}, extra_headers={"Set-Cookie": cookie})
            else:
                with LOCK:
                    RATE_LIMIT.setdefault(client_ip, []).append(now)
                self.send_json(401, {"error": "Неверный логин или пароль"})
            return

        if path == "/api/v1/auth/logout":
            jar = http.cookies.SimpleCookie(self.headers.get("Cookie", ""))
            if "lv_session" in jar:
                with LOCK:
                    SESSIONS.pop(jar["lv_session"].value, None)
            self.send_json(200, {"ok": True}, extra_headers={"Set-Cookie": "lv_session=; HttpOnly; Secure; SameSite=Strict; Path=/; Max-Age=0"})
            return

        if not self.check_session(require_csrf=True):
            if getattr(self, "_rate_limited", False):
                self.send_json(429, {"error": "Слишком много неудачных попыток. Подождите 5 минут."})
            else:
                self.send_json(403, {"error": "Сессия истекла или некорректный CSRF-токен"})
            return

        body = self.read_body_json()

        if path == "/api/v1/nodes/connect":
            ip = str(body.get("ip", "")).strip()
            ssh_port = int(body.get("ssh_port") or 22)
            root_pw = str(body.get("password", ""))
            dc_input = str(body.get("dc", "")).strip()
            auto_join = bool(body.get("auto_join", False))

            if not valid_node_address(ip):
                self.send_json(400, {"error": "Укажите корректный DNS-адрес или IPv4 VPS"})
                return
            pubkey = get_orchestrator_pubkey()
            if not pubkey:
                self.send_json(500, {"error": "На главном сервере не найден SSH-ключ (/root/.ssh/id_ed25519.pub)"})
                return

            if os.environ.get("DRY_RUN") == "true":
                ok, msg = True, "[DRY-RUN] VPS подключен"
            else:
                ok, msg = bootstrap_remote_vps_ssh(ip, ssh_port, root_pw, pubkey)
            if not ok:
                self.send_json(400, {"error": msg})
                return

            cenv = read_config()
            existing = [e for e in cenv.get("CLUSTER_NODES", "").split() if "FIXME" not in e]
            installed = os.path.exists(os.path.join(CONFIG_ROOT, ".cluster_installed"))

            # Если кластер уже установлен и включен auto_join — запускаем живой scale add!
            if installed and auto_join:
                next_idx = len(existing) + 1
                dc = dc_input or f"dc{next_idx}"
                role = str(body.get("role", "edge")).strip() or "edge"
                ligactl = os.path.join(REPO_DIR, "ligactl")
                tid, err = start_async_task(
                    f"Ввод нового VPS {ip} ({dc}) в работающий кластер",
                    [ligactl, "scale", "add", "--ip", ip, "--dc", dc, "--role", role, "--yes"],
                )
                if err:
                    self.send_json(409, {"error": err})
                    return
                self.send_json(200, {"ok": True, "message": msg, "task_id": tid, "joined_live": True})
                return

            # Иначе добавляем узел в список CLUSTER_NODES для первичного объединения в кластер
            already_ips = {e.split(":")[0] for e in existing}
            if ip not in already_ips:
                next_idx = len(existing) + 1
                dc = dc_input or f"dc{next_idx}"
                name = f"node{next_idx}"
                existing.append(f"{ip}:{dc}:{name}")
                try:
                    Store(CONFIG_ROOT).update({"CLUSTER_NODES": " ".join(existing), "ADMIN_SSH_PORT": str(ssh_port)}, expected={"CLUSTER_NODES": cenv["CLUSTER_NODES"]})
                except ValueError as err:
                    self.send_json(409, {"error": str(err)})
                    return
                ck = os.path.join(CONFIG_ROOT, ".state", "checkpoints.install")
                if os.path.exists(ck):
                    os.remove(ck)

            self.send_json(200, {"ok": True, "message": msg, "cluster_nodes": " ".join(existing), "joined_live": False})
            return

        if path == "/api/v1/nodes/remove":
            target_node = str(body.get("node", "")).strip()
            if not re.match(r"^[a-zA-Z0-9_-]+$", target_node):
                self.send_json(400, {"error": "Некорректное имя узла"})
                return
            installed = os.path.exists(os.path.join(CONFIG_ROOT, ".cluster_installed"))
            cenv = read_config()
            existing = [e for e in cenv.get("CLUSTER_NODES", "").split() if "FIXME" not in e]

            if not installed:
                kept = [e for e in existing if e.split(":")[-1] != target_node]
                # Перенумеровываем dcN:nodeN по порядку, чтобы не было дыр до установки
                reindexed = [f"{e.split(':')[0]}:dc{i+1}:node{i+1}" for i, e in enumerate(kept)]
                try:
                    Store(CONFIG_ROOT).update({"CLUSTER_NODES": " ".join(reindexed)}, expected={"CLUSTER_NODES": cenv["CLUSTER_NODES"]})
                except ValueError as err:
                    self.send_json(409, {"error": str(err)})
                    return
                ck = os.path.join(CONFIG_ROOT, ".state", "checkpoints.install")
                if os.path.exists(ck):
                    os.remove(ck)
                self.send_json(200, {"ok": True, "removed_preinstall": True, "cluster_nodes": " ".join(reindexed)})
                return

            if len(existing) <= 3:
                self.send_json(400, {"error": "В работающем кластере из 3 нод нельзя просто удалить узел (потеряется кворум) — используйте кнопку «Заменить» на новый IP!"})
                return
            ligactl = os.path.join(REPO_DIR, "ligactl")
            tid, err = start_async_task(f"Безопасный вывод узла {target_node} из кластера", [ligactl, "scale", "remove", "--node", target_node, "--yes"])
            if err:
                self.send_json(409, {"error": err})
                return
            self.send_json(200, {"ok": True, "removed_preinstall": False, "task_id": tid})
            return

        if path == "/api/v1/nodes/replace":
            target_node = str(body.get("node", "")).strip()
            new_ip = str(body.get("new_ip", "")).strip()
            ssh_port = int(body.get("ssh_port") or 22)
            root_pw = str(body.get("password", ""))
            if not re.match(r"^[a-zA-Z0-9_-]+$", target_node) or not valid_node_address(new_ip):
                self.send_json(400, {"error": "Укажите корректное имя узла и новый DNS-адрес или IPv4"})
                return
            pubkey = get_orchestrator_pubkey()
            if os.environ.get("DRY_RUN") != "true":
                ok, msg = bootstrap_remote_vps_ssh(new_ip, ssh_port, root_pw, pubkey)
                if not ok:
                    self.send_json(400, {"error": msg})
                    return
            installed = os.path.exists(os.path.join(CONFIG_ROOT, ".cluster_installed"))
            cenv = read_config()
            existing = [e for e in cenv.get("CLUSTER_NODES", "").split() if "FIXME" not in e]
            if not installed:
                updated = []
                for e in existing:
                    parts = e.split(":")
                    if len(parts) >= 3 and parts[2] == target_node:
                        updated.append(f"{new_ip}:{parts[1]}:{parts[2]}")
                    else:
                        updated.append(e)
                try:
                    Store(CONFIG_ROOT).update({"CLUSTER_NODES": " ".join(updated)}, expected={"CLUSTER_NODES": cenv["CLUSTER_NODES"]})
                except ValueError as err:
                    self.send_json(409, {"error": str(err)})
                    return
                ck = os.path.join(CONFIG_ROOT, ".state", "checkpoints.install")
                if os.path.exists(ck):
                    os.remove(ck)
                self.send_json(200, {"ok": True, "replaced_preinstall": True, "cluster_nodes": " ".join(updated)})
                return
            ligactl = os.path.join(REPO_DIR, "ligactl")
            tid, err = start_async_task(f"Замена узла {target_node} -> {new_ip}", [ligactl, "scale", "replace", "--old", target_node, "--new-ip", new_ip, "--yes"])
            if err:
                self.send_json(409, {"error": err})
                return
            self.send_json(200, {"ok": True, "replaced_preinstall": False, "task_id": tid})
            return

        if path == "/api/v1/config":
            allowed_cluster = (
                "CLUSTER_NODES", "DOMAIN", "HTTPS_PORT", "ADMIN_SSH_NET", "SFTP_PORT", "FTPS_PORT",
                "WORM_RETENTION_MODE", "WORM_RETENTION_DAYS", "LIGAMENT_2FA_ENABLED",
                "LIGAMENT_2FA_API_URL", "LIGAMENT_2FA_FAIL_OPEN", "FAILOVER_MODE", "ARBITER_IP",
            )
            c_updates_raw = {k: body[k] for k in allowed_cluster if k in body}
            try:
                c_updates = _validate_cluster_updates(c_updates_raw)
            except ValueError as exc:
                self.send_json(400, {"error": str(exc)})
                return

            allowed_secrets = (
                "CF_DNS_API_TOKEN", "LIGAMENT_2FA_API_TOKEN",
                "BACKUP_S3_ENDPOINT", "BACKUP_S3_REGION", "BACKUP_S3_BUCKET",
                "BACKUP_S3_ACCESS_KEY", "BACKUP_S3_SECRET_KEY", "BACKUP_ENCRYPTION_KEY",
            )
            s_updates = {k: body[k] for k in allowed_secrets if k in body and body[k]}
            if c_updates or s_updates:
                try:
                    Store(CONFIG_ROOT).update({**c_updates, **s_updates})
                except ValueError as exc:
                    self.send_json(400, {"error": str(exc)})
                    return
                except Exception as exc:
                    self.send_json(500, {"error": str(exc)})
                    return
            self.send_json(200, {"ok": True})
            return

        if path == "/api/v1/storage/s3-folder":
            if not os.path.exists(os.path.join(CONFIG_ROOT, ".cluster_installed")):
                self.send_json(400, {"error": "Сначала завершите установку кластера во вкладке «Установка и Масштаб»"})
                return
            fname = str(body.get("name", "")).strip()
            endpoint = str(body.get("endpoint", "")).strip()
            bucket = str(body.get("bucket", "")).strip()
            region = str(body.get("region", "us-east-1")).strip() or "us-east-1"
            ak = str(body.get("access_key", "")).strip()
            sk = str(body.get("secret_key", ""))
            if not re.match(r"^[a-zA-Z0-9_-]+$", fname) or not endpoint or not bucket or not ak or not sk:
                self.send_json(400, {"error": "Заполните имя папки (латиница), Endpoint, Bucket, Access Key и Secret Key"})
                return
            cmd = [
                os.path.join(REPO_DIR, "ligactl"), "user", "add-s3-folder",
                "--name", fname, "--endpoint", endpoint, "--bucket", bucket,
                "--region", region, "--access-key", ak, "--secret-key-stdin",
            ]
            res = subprocess.run(cmd, cwd=REPO_DIR, env={**os.environ, "CONFIG_ROOT": CONFIG_ROOT}, input=sk, capture_output=True, text=True, timeout=25)
            if res.returncode != 0:
                self.send_json(400, {"error": (res.stderr.strip() or res.stdout.strip() or "Ошибка подключения S3").splitlines()[-1]})
                return
            self.send_json(200, {"ok": True, "name": fname})
            return

        if path == "/api/v1/users":
            if not os.path.exists(os.path.join(CONFIG_ROOT, ".cluster_installed")):
                self.send_json(400, {"error": "Кластер еще устанавливается (или не развернут). Откройте вкладку «Консоль задач», дождитесь завершения Стадии 5 и повторите."})
                return
            uname = str(body.get("username", "")).strip()
            profile = str(body.get("profile", "dual")).strip()
            quota_gb = str(body.get("quota_gb", "0")).strip() or "0"
            ssh_key = str(body.get("ssh_key", "")).strip()
            pw = str(body.get("password", ""))
            req_2fa = bool(body.get("require_2fa", False))

            cmd = [os.path.join(REPO_DIR, "ligactl"), "user", "add", "--username", uname, "--profile", profile, "--quota-gb", quota_gb]
            child_env = {**os.environ, "CONFIG_ROOT": CONFIG_ROOT}
            if not pw and not ssh_key:
                pw = secrets.token_urlsafe(24)
            if pw:
                cmd += ["--password-stdin"]
            if ssh_key:
                cmd += ["--ssh-key", ssh_key]
            if req_2fa:
                cmd += ["--require-2fa"]

            res = subprocess.run(cmd, cwd=REPO_DIR, env=child_env, input=pw if pw else None, capture_output=True, text=True, timeout=30)
            if res.returncode != 0:
                raw_err = (res.stderr.strip() or res.stdout.strip())
                if "ConnectionRefusedError" in raw_err or "Errno 111" in raw_err or "недоступен на 127.0.0.1:8081" in raw_err:
                    raw_err = "Сервис SFTPGo (127.0.0.1:8081) еще не запущен на активном узле — проверьте статус кластера во вкладке «Консоль задач»."
                else:
                    err_lines = [ln.strip() for ln in raw_err.splitlines() if ln.strip() and not ln.strip().startswith(("File ", "Traceback "))]
                    raw_err = err_lines[-1] if err_lines else "Ошибка создания клиента"
                self.send_json(400, {"error": raw_err})
                return
            self.send_json(200, {"ok": True, "username": uname, "password": pw})
            return

        if path == "/api/v1/users/action":
            act = str(body.get("action", ""))
            uname = str(body.get("username", ""))
            if act not in ("disable", "enable", "disconnect", "set-quota") or not uname:
                self.send_json(400, {"error": "Некорректное действие"})
                return
            cmd = [os.path.join(REPO_DIR, "ligactl"), "user", act, "--username", uname]
            if act == "set-quota":
                cmd += ["--quota-gb", str(body.get("quota_gb", "0"))]
            res = subprocess.run(cmd, cwd=REPO_DIR, env={**os.environ, "CONFIG_ROOT": CONFIG_ROOT}, capture_output=True, text=True, timeout=25)
            if res.returncode != 0:
                self.send_json(400, {"error": res.stderr.strip() or res.stdout.strip()})
                return
            self.send_json(200, {"ok": True})
            return

        if path == "/api/v1/tasks/start":
            action = str(body.get("action", ""))
            ligactl = os.path.join(REPO_DIR, "ligactl")
            mapping = {
                "preflight": ("Проверка готовности VPS (Preflight)", [ligactl, "preflight"]),
                "install": ("Полная установка кластера (Стадии 0–5)", [ligactl, "install", "--yes"]),
                "install-resume": ("Продолжение установки (--resume)", [ligactl, "install", "--yes", "--resume"]),
                "sync-config": ("Применение конфигурации и UFW (sync-config)", [ligactl, "sync-config"]),
                "verify-sprint1": ("Приемочный тест S3 + WORM (Sprint 1)", [ligactl, "verify", "--sprint", "1"]),
                "pki-status": ("Проверка сроков mTLS сертификатов", [ligactl, "pki", "status"]),
                "pki-rotate": ("Бесшовная ротация mTLS сертификатов", [ligactl, "pki", "rotate", "--all", "--yes"]),
                "backup-incr": ("Инкрементальный бэкап БД + SeaweedFS", ["bash", os.path.join(REPO_DIR, "scripts/ops/backup-job.sh"), "incr"]),
                "backup-full": ("Полный бэкап БД + SeaweedFS", ["bash", os.path.join(REPO_DIR, "scripts/ops/backup-job.sh"), "full"]),
                "backup-verify": ("Проверка восстановления из внешнего S3 (verify-restore)", ["bash", os.path.join(REPO_DIR, "scripts/ops/backup-job.sh"), "verify-restore"]),
                "upgrade": ("Rolling-обновление кластера", [ligactl, "upgrade", "--yes"]),
                "self-update": ("Обновление Ligament Vault с GitHub", [ligactl, "panel", "update", "--defer-restart"]),
                "prepare-client-audit": ("Подключение журнала действий", [ligactl, "audit", "prepare"]),
            }
            if action == "scale-add":
                ip = str(body.get("ip", "")).strip()
                dc = str(body.get("dc", "")).strip()
                role = str(body.get("role", "edge")).strip()
                if not valid_node_address(ip) or not re.match(r"^[a-zA-Z0-9_-]+$", dc) or role not in ("edge", "quorum"):
                    self.send_json(400, {"error": "Укажите корректные IP, DC и роль (edge/quorum)"})
                    return
                label, argv = (f"Добавление ноды {ip} ({dc}, {role})", [ligactl, "scale", "add", "--ip", ip, "--dc", dc, "--role", role, "--yes"])
            elif action in mapping:
                label, argv = mapping[action]
            else:
                self.send_json(400, {"error": f"Неизвестная операция: {action}"})
                return

            tid, err = start_async_task(label, argv)
            if err:
                self.send_json(409, {"error": err})
                return
            self.send_json(200, {"ok": True, "task_id": tid})
            return

        self.send_json(404, {"error": "Not found"})


def main():
    cenv = read_config()
    port = int(cenv["PANEL_PORT"])
    bind_addr = cenv["PANEL_BIND"]
    crt, key = ensure_tls_cert()

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.load_cert_chain(certfile=crt, keyfile=key)

    ThreadingHTTPServer.allow_reuse_address = True
    srv = ThreadingHTTPServer((bind_addr, port), PanelHandler)
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    print(f"[Ligament Vault UI] HTTPS панель запущена на https://{bind_addr}:{port}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
