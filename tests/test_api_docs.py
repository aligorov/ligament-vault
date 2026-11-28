import http.client
import json
import threading
import time
import unittest
from unittest.mock import patch

from web import panel


class ApiDocsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = panel.ThreadingHTTPServer(("127.0.0.1", 0), panel.PanelHandler)
        cls.addClassCleanup(cls.server.server_close)
        thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(thread.join, timeout=1)
        cls.addClassCleanup(cls.server.shutdown)

    def get(self, path, token=None):
        headers = {"Cookie": f"lv_session={token}"} if token else {}
        client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=4)
        try:
            client.request("GET", path, headers=headers)
            response = client.getresponse()
            return response.status, response.headers, response.read()
        finally:
            client.close()

    def test_panel_opens_local_docs_and_only_supported_assets_are_served(self):
        status, _, main_page = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn(b'href="/api-docs"', main_page)
        for path, media in (("/api-docs", "text/html"), ("/api-docs/", "text/html"),
                            ("/api-docs/assets/api-docs.css", "text/css"),
                            ("/api-docs/assets/api-docs.js", "text/javascript")):
            with self.subTest(path=path):
                status, headers, body = self.get(path)
                self.assertEqual(status, 200)
                self.assertEqual(headers.get_content_type(), media)
                self.assertEqual(headers["Cache-Control"], "no-cache")
                self.assertIn("connect-src 'self'", headers["Content-Security-Policy"])
                self.assertTrue(body)
        with patch.dict(panel.SESSIONS, {"docs-test": {"exp": time.time() + 60}}):
            self.assertEqual(self.get("/api-docs/assets/../panel.py", "docs-test")[0], 404)

    def test_schema_download_still_requires_a_session(self):
        self.assertEqual(self.get("/api/v1/openapi.json")[0], 401)
        with patch.dict(panel.SESSIONS, {"docs-test": {"exp": time.time() + 60}}):
            status, headers, body = self.get("/api/v1/openapi.json", "docs-test")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        spec = json.loads(body)
        self.assertEqual(spec["openapi"], "3.1.0")
        self.assertIn("/api/v1/audit/events", spec["paths"])
