import json
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from web import panel


class ClusterOverviewTest(unittest.TestCase):
    def setUp(self):
        self.overview = panel.ClusterOverview()
        self.config = {"CLUSTER_NODES": "n1.test:dc1:node1", "DOMAIN": "files.test", "HTTPS_PORT": "8444"}
        self.inventory = panel.node_inventory(self.config["CLUSTER_NODES"])
        self.report = {"nodes": [{**self.inventory[0], "ssh": "DOWN"}], "errors": 1, "warnings": 0,
                       "swfs_replication_healthy": False}

    def view(self, start=False, installed=True):
        return self.overview.view(self.config, installed, self.inventory, start)

    def completed(self):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            result = self.view()
            if result["health_state"] != "checking":
                return result
            time.sleep(0.005)
        self.fail("overview worker did not finish")

    def test_background_probe_is_shared_and_retains_data_on_timeout(self):
        entered = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def delayed_probe():
            entered.set()
            release.wait(2)
            return json.dumps(self.report)

        with patch.object(panel, "run_cluster_health", side_effect=delayed_probe) as probe, \
                patch.object(panel, "probe_public_tls", return_value={"state": "valid", "days_remaining": 60}) as tls:
            self.assertEqual(self.view()["health_state"], "unchecked")
            self.assertIsNone(self.view(start=True, installed=False)["health"])
            probe.assert_not_called()
            self.assertEqual(self.view(start=True)["health_state"], "checking")
            self.assertTrue(entered.wait(1))
            self.assertEqual(self.view(start=True)["health_state"], "checking")
            release.set()
            fresh = self.completed()
            probe.assert_called_once()
            tls.assert_called_once_with("files.test", "8444")
        self.assertEqual(fresh["health_state"], "fresh")
        self.assertEqual(fresh["health"]["errors"], 1)
        with patch.object(panel, "run_cluster_health", side_effect=subprocess.TimeoutExpired("ligactl", 75)):
            self.view(start=True)
            stale = self.completed()
        self.assertEqual(stale["health_state"], "stale")
        self.assertEqual(stale["checked_at"], fresh["checked_at"])
        self.assertEqual(stale["health"], fresh["health"])
        self.assertIn("истекло", stale["health_error"])
        self.config["HTTPS_PORT"] = "8445"
        self.assertIsNone(self.view()["health"])

    def test_invalid_response_has_no_invented_health(self):
        with patch.object(panel, "run_cluster_health", return_value='{"nodes": []}'):
            self.view(start=True)
            result = self.completed()
        self.assertEqual(result["health_state"], "unavailable")
        self.assertIsNone(result["health"])
        self.assertIsNone(result["checked_at"])

    def test_cli_nonzero_exit_can_report_failed_nodes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "report.json").write_text(json.dumps(self.report), encoding="utf-8")
            cli = root / "ligactl"
            cli.write_text('#!/bin/sh\ncat report.json\nexit 1\n', encoding="utf-8")
            cli.chmod(0o755)
            with patch.object(panel, "REPO_DIR", tmp):
                output = panel.run_cluster_health()
        self.assertEqual(panel.parse_cluster_health(output, self.inventory), self.report)

    def test_tls_uses_configured_dns_name_and_port(self):
        failure = subprocess.CompletedProcess([], 1, "", "verify error: hostname mismatch")
        with patch.object(panel.subprocess, "run", return_value=failure) as probe:
            result = panel.probe_public_tls("files.test", "8444")
        self.assertEqual(result, {"state": "invalid", "days_remaining": None})
        arguments = probe.call_args.args[0]
        self.assertEqual(arguments[arguments.index("-connect") + 1], "files.test:8444")
        self.assertEqual(arguments[arguments.index("-verify_hostname") + 1], "files.test")
