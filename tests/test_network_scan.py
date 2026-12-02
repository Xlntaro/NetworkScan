import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import network_scan as n


class NetworkScanTests(unittest.TestCase):
    @patch.object(n.subprocess, "run")
    def test_unreachable_network_is_offline_but_other_errors_are_reported(self, run):
        run.return_value = subprocess.CompletedProcess([], 2, stderr="ping: connect: Network is unreachable\n")
        self.assertFalse(n.check("1.1.1.1"))
        run.return_value = subprocess.CompletedProcess([], 2, stderr="ping: invalid option\n")
        with self.assertRaisesRegex(RuntimeError, "invalid option"):
            n.check("1.1.1.1")

    def test_transitions_and_recovery(self):
        state = {"pending": []}
        self.assertTrue(n.transition(state, True, "1.1.1.1", "t1"))
        self.assertFalse(n.transition(state, True, "1.1.1.1", "t2"))
        self.assertTrue(n.transition(state, False, "1.1.1.1", "t3"))
        self.assertTrue(n.transition(state, True, "1.1.1.1", "t4"))
        self.assertEqual([e["status"] for e in state["pending"]], ["ONLINE", "OFFLINE", "RECOVERED"])
        self.assertEqual(len({e["id"] for e in state["pending"]}), 3)

    def test_failed_delivery_keeps_event_for_next_run(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            settings = {"Target": "example.org"}
            with patch.object(n, "STATE_DIR", directory), patch.object(n, "config", return_value=settings), \
                 patch.object(n, "check", return_value=True), patch.object(n, "send", side_effect=OSError("offline")):
                self.assertEqual(n.main(), 1)
            state = json.loads((directory / "state.json").read_text())
            event_id = state["pending"][0]["id"]
            with patch.object(n, "STATE_DIR", directory), patch.object(n, "config", return_value=settings), \
                 patch.object(n, "check", return_value=True), patch.object(n, "send") as send:
                self.assertEqual(n.main(), 0)
            self.assertEqual(send.call_args.args[1]["id"], event_id)
            self.assertEqual(json.loads((directory / "state.json").read_text())["pending"], [])

    def test_config_does_not_execute_shell(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text("WEBHOOK_URL='https://script.google.com/macros/s/abc/exec'\n"
                            "API_KEY='" + "a" * 64 + "'\nTarget='$(touch bad)'\n")
            with self.assertRaises(ValueError):
                n.config(path)


if __name__ == "__main__":
    unittest.main()
