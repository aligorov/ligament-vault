"""Runs inside the writable Patroni container. Credentials arrive via SSH and stdin."""
import argparse
import json
import sys

import psycopg2
from psycopg2 import sql


def provision_client_audit(cur):
    cur.execute("""CREATE TABLE IF NOT EXISTS public.client_events(
        event_id text PRIMARY KEY, node text NOT NULL, received_at timestamptz NOT NULL DEFAULT now(),
        event jsonb NOT NULL)""")
    cur.execute("GRANT INSERT ON public.client_events TO client_logger")
    cur.execute("SELECT 1 FROM pg_roles WHERE rolname = 'client_audit_reader'")
    operation = "ALTER ROLE" if cur.fetchone() else "CREATE ROLE"
    cur.execute(operation + " client_audit_reader LOGIN NOINHERIT NOSUPERUSER NOCREATEDB "
                "NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD NULL")
    cur.execute("""CREATE OR REPLACE VIEW public.client_audit_events AS
        SELECT event_id, received_at, node,
            event->>'time' AS event_at,
            event->>'username' AS username,
            event->>'sender' AS operation,
            event->>'protocol' AS protocol,
            COALESCE(NULLIF(event->>'client_ip', ''), NULLIF(event->>'ip', ''),
                     NULLIF(event->>'remote_addr', '')) AS client_address,
            event->>'virtual_path' AS path,
            event->>'virtual_target_path' AS target_path,
            event->'size_bytes' AS size_bytes,
            event->'elapsed_ms' AS elapsed_ms,
            event->>'connection_id' AS connection_id,
            event->>'method' AS method,
            event->>'login_type' AS login_type,
            COALESCE(event->>'failed' = 'true' OR event->>'sender' = 'connection_failed', false) AS failed
        FROM public.client_events""")
    cur.execute("GRANT USAGE ON SCHEMA public TO client_audit_reader")
    cur.execute("REVOKE ALL ON public.client_events FROM client_audit_reader")
    cur.execute("GRANT SELECT ON public.client_audit_events TO client_audit_reader")
    # CREATE INDEX CONCURRENTLY may leave an invalid index after interruption.
    cur.execute("SELECT indisvalid FROM pg_index "
                "WHERE indexrelid = to_regclass('public.client_events_received_cursor_idx')")
    index = cur.fetchone()
    if index and not index[0]:
        cur.execute("DROP INDEX CONCURRENTLY public.client_events_received_cursor_idx")
        index = None
    if index is None:
        cur.execute("CREATE INDEX CONCURRENTLY client_events_received_cursor_idx "
                    "ON public.client_events (received_at DESC, event_id DESC)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port")
    parser.add_argument("--audit-only", action="store_true")
    args = parser.parse_args()
    passwords = json.load(sys.stdin)
    conn = psycopg2.connect(dbname="postgres", user="postgres", host="/var/run/postgresql", port=args.port)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("SELECT pg_is_in_recovery()")
        if cur.fetchone()[0]:
            return 2
        roles = [("client_logger", None)]
        if not args.audit_only:
            roles = [("sftpgo", "sftpgo"), ("seaweedfs", "seaweedfs_filer"), *roles]
        for role, database in roles:
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role,))
            operation = "ALTER ROLE" if cur.fetchone() else "CREATE ROLE"
            cur.execute(sql.SQL(operation + " {} LOGIN PASSWORD %s").format(sql.Identifier(role)), (passwords[role],))
            if database:
                cur.execute("SELECT 1 FROM pg_database WHERE datname=%s", (database,))
                if not cur.fetchone():
                    cur.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(sql.Identifier(database), sql.Identifier(role)))
        provision_client_audit(cur)
    conn.close()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (psycopg2.OperationalError, psycopg2.errors.ReadOnlySqlTransaction):
        sys.exit(2)
