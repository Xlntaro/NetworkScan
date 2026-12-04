import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import network_scan as n


class NetworkScanTests(unittest.TestCase):
    def test_low_space_removes_whole_oldest_day_until_above_threshold(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            state = {'status': 'OFFLINE', 'pending': [
                {'id': 'a', 'time': '2026-01-01T01:00:00+00:00'},
                {'id': 'b', 'time': '2026-01-01T22:00:00+00:00'},
                {'id': 'c', 'time': '2026-01-02T01:00:00+00:00'},
            ]}
            n.save(path, state)
            with patch.object(n.shutil, 'disk_usage', side_effect=[
                SimpleNamespace(total=100, free=10), SimpleNamespace(total=100, free=11)
            ]):
                n.prune_queue(path, state)
            self.assertEqual([event['id'] for event in state['pending']], ['c'])
            self.assertEqual(json.loads(path.read_text()), state)
            self.assertEqual(state['status'], 'OFFLINE')

    def test_low_space_can_empty_queue_and_new_event_is_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            state = {'status': 'OFFLINE', 'pending': [{'id': 'a', 'time': '2026-01-01T01:00:00+00:00'}]}
            n.save(path, state)
            with patch.object(n.shutil, 'disk_usage', return_value=SimpleNamespace(total=100, free=5)):
                n.prune_queue(path, state)
            self.assertEqual(state['pending'], [])
            n.transition(state, True, '1.1.1.1', '2026-01-02T00:00:00+00:00')
            n.save(path, state)
            self.assertEqual(json.loads(path.read_text())['pending'][0]['status'], 'RECOVERED')

    def test_failed_pruning_preserves_queue(self):
        state = {'pending': [{'id': 'a', 'time': '2026-01-01T00:00:00+00:00'}]}
        with patch.object(n.shutil, 'disk_usage', return_value=SimpleNamespace(total=100, free=5)), \
             patch.object(n, 'save', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                n.prune_queue(Path('/tmp/state.json'), state)
        self.assertEqual(len(state['pending']), 1)

    @patch.object(n.subprocess, "run")
    def test_unreachable_network_is_offline_but_other_errors_are_reported(self, run):
        run.return_value = subprocess.CompletedProcess([], 2, stderr="ping: connect: Network is unreachable\n")
        self.assertFalse(n.check("1.1.1.1"))
        run.return_value = subprocess.CompletedProcess([], 2, stderr="ping: invalid option\n")
        with self.assertRaisesRegex(RuntimeError, "invalid option"):
            n.check("1.1.1.1")

    def test_every_check_is_logged_and_first_online_after_outage_is_recovered(self):
        state = {"pending": []}
        for index, online in enumerate((True, True, False, False, True, True)):
            n.transition(state, online, "1.1.1.1", f"t{index}")
        self.assertEqual([e["status"] for e in state["pending"]],
                         ["ONLINE", "ONLINE", "OFFLINE", "OFFLINE", "RECOVERED", "ONLINE"])
        self.assertEqual(len({e["id"] for e in state["pending"]}), 6)

    def test_failed_delivery_keeps_event_for_next_run(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            settings = {"Target": "example.org"}
            with patch.object(n, "STATE_DIR", directory), patch.object(n, "config", return_value=settings), \
                 patch.object(n, "check", return_value=True), patch.object(n, "clock_synced", return_value=True):
                with patch.object(n, "send", side_effect=OSError("response timed out")) as failed_send:
                    self.assertEqual(n.main(), 1)
                attempted_ids = [e["id"] for e in failed_send.call_args.args[1]]
                state = json.loads((directory / "state.json").read_text())
                self.assertEqual([e["id"] for e in state["pending"]], attempted_ids)
                with patch.object(n, "send") as send:
                    self.assertEqual(n.main(), 0)
                batch = send.call_args.args[1]
            self.assertEqual([e["id"] for e in batch[:-1]], attempted_ids)
            self.assertEqual([e["status"] for e in batch], ["POWER_ON", "ONLINE", "ONLINE"])
            self.assertEqual(json.loads((directory / "state.json").read_text())["pending"], [])

    def test_reboot_before_sync_leaves_old_times_unknown_and_recovers_current_boot(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            boot_id = directory / "boot_id"
            boot_id.write_text("old-boot")
            settings = {"Target": "example.org"}
            with patch.object(n, "STATE_DIR", directory), patch.object(n, "BOOT_ID_PATH", boot_id), \
                 patch.object(n, "config", return_value=settings), patch.object(n, "send") as send, \
                 patch.object(n, "check") as check, patch.object(n, "clock_synced") as synced, \
                 patch.object(n.time, "clock_gettime") as uptime:
                check.return_value, synced.return_value, uptime.return_value = False, False, 90
                self.assertEqual(n.main(), 0)
                send.assert_not_called()

                boot_id.write_text("new-boot")
                uptime.return_value = 30
                self.assertEqual(n.main(), 0)
                first_batch = [n.wire_event(event) for event in send.call_args.args[1]]
                self.assertEqual([event["status"] for event in first_batch], ["POWER_ON", "OFFLINE", "POWER_OFF"])
                self.assertEqual([event["time"] for event in first_batch], ["", "", ""])
                self.assertIn("uptime=90s", first_batch[-1]["message"])

                check.return_value, synced.return_value, uptime.return_value = True, True, 300
                self.assertEqual(n.main(), 0)
                batch = [n.wire_event(event) for event in send.call_args.args[1]]
                self.assertEqual([event["status"] for event in batch], ["POWER_ON", "OFFLINE", "RECOVERED"])
                boot_time, offline_time, recovered_time = [n.dt.datetime.fromisoformat(event["time"]) for event in batch]
                self.assertEqual((offline_time - boot_time).total_seconds(), 30)
                self.assertEqual((recovered_time - boot_time).total_seconds(), 300)

    def test_acknowledgement_keeps_new_check_recorded_during_delivery(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)

            def record_during_send(settings, events):
                with (directory / "lock").open("a") as lock:
                    n.fcntl.flock(lock, n.fcntl.LOCK_EX | n.fcntl.LOCK_NB)
                self.assertEqual(n.main(), 0)

            with patch.object(n, "STATE_DIR", directory), \
                 patch.object(n, "config", return_value={"Target": "example.org"}), \
                 patch.object(n, "check", return_value=True), patch.object(n, "clock_synced", return_value=True), \
                 patch.object(n, "send", side_effect=record_during_send) as send:
                self.assertEqual(n.main(), 0)
                send.assert_called_once()
            pending = json.loads((directory / "state.json").read_text())["pending"]
            self.assertEqual([event["status"] for event in pending], ["ONLINE"])
            self.assertNotIn(pending[0]["id"], [event["id"] for event in send.call_args.args[1]])

    def test_config_does_not_execute_shell(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text("WEBHOOK_URL='https://script.google.com/macros/s/abc/exec'\n"
                            "API_KEY='" + "a" * 64 + "'\nTarget='$(touch bad)'\n")
            with self.assertRaises(ValueError):
                n.config(path)


if __name__ == "__main__":
    unittest.main()
