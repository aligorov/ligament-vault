from datetime import datetime, timedelta, timezone
import http.client
import importlib.util
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from web import panel
from audit_filters import encode_cursor, parse_audit_query


SCRIPT = Path(panel.REPO_DIR) / "scripts" / "ops" / "audit-query.py"
SPEC = importlib.util.spec_from_file_location("audit_query", SCRIPT)
AUDIT_QUERY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(AUDIT_QUERY)


class AuditFilterTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 28, 15, tzinfo=timezone.utc)

    def test_cursor_preserves_the_original_range_and_filter(self):
        query = urlencode({"q": "файл%_", "protocol": "sftp", "operation": "Upload"})
        filters, request = parse_audit_query(query, self.now)
        self.assertEqual(request["protocol"], "SFTP")
        self.assertEqual(request["limit"], 50)
        at = (self.now - timedelta(seconds=10)).isoformat()
        cursor = encode_cursor(filters, at, "id:1000")
        next_filters, next_request = parse_audit_query(
            query + "&" + urlencode({"cursor": cursor}), self.now + timedelta(minutes=30)
        )
        self.assertEqual(next_filters, filters)
        self.assertEqual(next_request["before"], [at, "id:1000"])
        with self.assertRaisesRegex(ValueError, "другому поиску"):
            parse_audit_query(urlencode({"q": "other", "cursor": cursor}))

    def test_bad_filters_rejected(self):
        for query in ("result=failed", "limit=101", "operation=Unknown", "q=x&q=y", "q=%FF",
                      "from=2026-01-01T00:00Z&to=2026-03-01T00:00Z", "node=some.host",
                      "from=2026-01-01T00:00", "cursor=not-json", "q=" + "x" * 129):
            with self.subTest(query=query), self.assertRaises(ValueError):
                parse_audit_query(query, self.now)

    def test_query_has_bound_literal_filters_and_a_tuple_cursor(self):
        filters, request = parse_audit_query(urlencode({
            "q": "Кот%'_\"", "client": "alice", "node": "node1", "result": "error",
            "operation": "connection_failed", "limit": 2,
        }), self.now)
        request["before"] = [filters["from"], "id:12"]
        statement, parameters = AUDIT_QUERY.build_query(request)
        self.assertNotIn(request["q"], statement)
        self.assertIn("strpos(lower(target_path), lower(%s))", statement)
        self.assertIn("(received_at, event_id) < (%s, %s)", statement)
        self.assertEqual(parameters.count(request["q"]), 5)
        self.assertIn(True, parameters)
        self.assertEqual(parameters[-1], 3)

    def test_event_timestamp_retains_utc_from_sftpgo_log(self):
        self.assertEqual(AUDIT_QUERY.event_timestamp("2026-11-28T19:20:08.414"), "2026-11-28T19:20:08.414000+00:00")
        self.assertEqual(AUDIT_QUERY.event_timestamp("2026-11-28T22:20:08+03:00"), "2026-11-28T19:20:08+00:00")
        self.assertIsNone(AUDIT_QUERY.event_timestamp("unparseable"))


class AuditEndpointTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        config = patch.object(panel, "CONFIG_ROOT", directory.name)
        sessions = patch.dict(panel.SESSIONS, {"audit-test-sid": {"exp": time.time() + 60}})
        for context in (config, sessions):
            context.start()
            self.addCleanup(context.stop)
        self.marker = Path(directory.name) / ".cluster_installed"
        self.server = panel.ThreadingHTTPServer(("127.0.0.1", 0), panel.PanelHandler)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, timeout=1)
        self.addCleanup(self.server.shutdown)

    def request(self, query="", auth=True):
        headers = {"Cookie": "lv_session=audit-test-sid"} if auth else {}
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=4)
        try:
            connection.request("GET", "/api/v1/audit/events?" + query, headers=headers)
            response = connection.getresponse()
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_requires_session_and_reports_missing_installation(self):
        with patch.object(panel, "run_audit_query") as query:
            self.assertEqual(self.request(auth=False)[0], 401)
            self.assertEqual(self.request("limit=999")[0], 400)
            self.assertEqual(self.request()[1]["code"], "audit_not_ready")
            query.assert_not_called()

    def test_returns_page_with_independent_health_and_next_cursor(self):
        self.marker.touch()
        event = {"event_id": "id:12", "received_at": "2026-11-28T10:00:00+00:00",
                 "node": "node1", "operation": "login", "failed": False}
        with patch.object(panel, "run_audit_query", return_value={"items": [event], "has_more": True}), \
                patch.object(panel, "read_config", return_value={"CLUSTER_NODES": "n1.test:dc1:node1"}):
            code, data = self.request(urlencode({"from": "2026-11-28T09:00:00Z",
                                                 "to": "2026-11-28T11:00:00Z", "limit": 1}))
        self.assertEqual(code, 200)
        self.assertEqual(data["items"], [event])
        self.assertEqual(data["nodes"], ["node1"])
        self.assertIsInstance(data["next_cursor"], str)

    def test_missing_schema_is_distinct_from_unavailable_database(self):
        self.marker.touch()
        for err in ("audit_not_ready", "audit_unavailable"):
            with self.subTest(err=err), patch.object(panel, "run_audit_query", return_value={"code": err}):
                code, data = self.request()
                self.assertEqual(code, 503)
                self.assertEqual(data["code"], err)
