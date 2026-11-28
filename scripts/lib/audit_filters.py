"""Validate web audit filters and encode a cursor for a fixed result set."""

import base64
import binascii
from datetime import datetime, timedelta, timezone
import json
import re
from urllib.parse import parse_qs


OPERATIONS = {
    "login", "connection_failed", "Upload", "Download", "Rename", "Remove", "Mkdir",
    "Rmdir", "Symlink", "Chmod", "Chown", "Chtimes", "Copy",
}
PROTOCOLS = {"SFTP", "FTP", "FTPS", "SSH", "HTTP", "HTTPS", "DAV", "WEBDAV", "SCP"}
FILTERS = {"from", "to", "q", "client", "operation", "result", "protocol", "node", "limit", "cursor"}
NODE = re.compile(r"[A-Za-z0-9_-]{1,32}")
CURSOR = re.compile(r"[A-Za-z0-9_-]{1,2048}")


def parse_timestamp(value):
    if not isinstance(value, str) or "T" not in value or len(value) > 64:
        raise ValueError("Укажите дату и время с часовым поясом.")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise ValueError("Укажите дату и время с часовым поясом.") from exc


def encode_cursor(filters, received_at, event_id):
    payload = [filters, received_at, event_id]
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(value):
    try:
        if not CURSOR.fullmatch(value):
            raise ValueError
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
        filters, received_at, event_id = json.loads(raw)
        if (not isinstance(filters, dict) or not isinstance(event_id, str)
                or not 1 <= len(event_id) <= 128 or any(ord(c) < 32 for c in event_id)):
            raise ValueError
        return filters, parse_timestamp(received_at), event_id
    except (ValueError, TypeError, UnicodeError, binascii.Error) as exc:
        raise ValueError("Неверный курсор. Начните поиск заново.") from exc


def parse_audit_query(query, now=None):
    try:
        values = parse_qs(query, keep_blank_values=True, errors="strict", max_num_fields=10)
    except ValueError as exc:
        raise ValueError("Неверные параметры поиска.") from exc
    if not values.keys() <= FILTERS or any(len(value) != 1 for value in values.values()):
        raise ValueError("Неверные параметры поиска.")
    options = {key: items[0] for key, items in values.items()}
    cursor = decode_cursor(options["cursor"]) if options.get("cursor") else None
    end = parse_timestamp(options["to"]) if options.get("to") else (
        parse_timestamp(cursor[0].get("to")) if cursor else now or datetime.now(timezone.utc)
    )
    try:
        start = parse_timestamp(options["from"]) if options.get("from") else (
            parse_timestamp(cursor[0].get("from")) if cursor else end - timedelta(days=1)
        )
    except OverflowError as exc:
        raise ValueError("Неверный период поиска.") from exc
    if not timedelta(0) < end - start <= timedelta(days=31):
        raise ValueError("Выберите период от начала до конца, не длиннее 31 дня.")

    filters = {"from": start.isoformat(), "to": end.isoformat()}
    for key in ("q", "client"):
        value = options.get(key, "").strip()
        if len(value) > 128 or any(ord(c) < 32 for c in value):
            raise ValueError("Строка поиска должна содержать до 128 символов без управляющих знаков.")
        if value:
            filters[key] = value
    for key, allowed in (("operation", OPERATIONS), ("result", {"ok", "error"}), ("protocol", PROTOCOLS)):
        value = options.get(key, "")
        if key == "protocol":
            value = value.upper()
        if value and value not in allowed:
            raise ValueError("Неверное значение фильтра.")
        if value:
            filters[key] = value
    if node := options.get("node"):
        if not NODE.fullmatch(node):
            raise ValueError("Неверное имя узла.")
        filters["node"] = node

    limit = options.get("limit", "50")
    if not re.fullmatch(r"[1-9][0-9]{0,2}", limit) or int(limit) > 100:
        raise ValueError("Размер страницы должен быть от 1 до 100.")
    request = {**filters, "limit": int(limit)}
    if cursor:
        old_filters, at, event_id = cursor
        if old_filters != filters or not start <= at < end:
            raise ValueError("Курсор относится к другому поиску. Начните поиск заново.")
        request["before"] = [at.isoformat(), event_id]
    return filters, request
