"""Read one bounded audit page through Patroni's local PostgreSQL socket."""

from datetime import datetime, timezone
import json
import math
import sys


def build_query(request):
    limit = request["limit"]
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Invalid limit")
    conditions = ["received_at >= %s", "received_at < %s"]
    parameters = [request["from"], request["to"]]
    equal_filters = {
        "client": "username", "operation": "operation", "protocol": "upper(protocol)", "node": "node",
    }
    for field, column in equal_filters.items():
        if field in request:
            conditions.append(f"{column} = %s")
            parameters.append(request[field])
    if "result" in request:
        conditions.append("failed = %s")
        parameters.append(request["result"] == "error")
    if "q" in request:
        columns = ("username", "client_address", "path", "target_path", "connection_id")
        conditions.append("(" + " OR ".join(f"strpos(lower({column}), lower(%s)) > 0" for column in columns) + ")")
        parameters.extend([request["q"]] * len(columns))
    if "before" in request:
        conditions.append("(received_at, event_id) < (%s, %s)")
        parameters.extend(request["before"])

    parameters.append(limit + 1)
    statement = """
        SELECT event_id, received_at, event_at, node, username, operation, protocol,
               client_address, path, target_path, size_bytes, elapsed_ms, connection_id,
               method, login_type, failed
        FROM public.client_audit_events
        WHERE """ + " AND ".join(conditions) + """
        ORDER BY received_at DESC, event_id DESC
        LIMIT %s
    """
    return statement, parameters


def json_number(value):
    if type(value) is int or (type(value) is float and math.isfinite(value)):
        return value
    return None


def event_timestamp(value):
    if not isinstance(value, str) or "T" not in value or len(value) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(value.removesuffix("Z") + ("+00:00" if value.endswith("Z") else ""))
        # SFTPGo's --log-utc-time writes UTC without a zone suffix in JSON logs.
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError):
        return None


def read_audit_page(port, request):
    from contextlib import closing
    import psycopg2
    from psycopg2.extras import RealDictCursor

    statement, parameters = build_query(request)
    with closing(psycopg2.connect(
        dbname="postgres", user="client_audit_reader", host="/var/run/postgresql", port=port,
        connect_timeout=3, options="-c statement_timeout=2000 -c default_transaction_read_only=on",
    )) as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
        cursor.execute("SELECT pg_is_in_recovery() AS replica")
        if cursor.fetchone()["replica"]:
            return {"retry": True}
        cursor.execute(statement, parameters)
        rows = cursor.fetchall()

    limit = request["limit"]
    for row in rows:
        row["received_at"] = row["received_at"].astimezone(timezone.utc).isoformat()
        row["event_at"] = event_timestamp(row["event_at"])
        for field in ("size_bytes", "elapsed_ms"):
            row[field] = json_number(row[field])
    return {"items": rows[:limit], "has_more": len(rows) > limit}


def main():
    import psycopg2

    try:
        request = json.loads(sys.stdin.read(8193))
        output = read_audit_page(sys.argv[1], request)
    except (psycopg2.errors.UndefinedTable, psycopg2.errors.InsufficientPrivilege):
        output = {"code": "audit_not_ready"}
    except psycopg2.OperationalError as exc:
        if 'role "client_audit_reader" does not exist' in str(exc):
            output = {"code": "audit_not_ready"}
        else:
            output = {"retry": True}
    except (KeyError, TypeError, ValueError, psycopg2.Error):
        output = {"code": "audit_unavailable"}
    print(json.dumps(output, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
