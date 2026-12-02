import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('football_heartbeat', Path(__file__).resolve().parents[1] / 'harness/heartbeat.py')
heartbeat = importlib.util.module_from_spec(spec)
spec.loader.exec_module(heartbeat)


class HeartbeatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='football-heartbeat-unit-')
        self.state = Path(self.tmp.name)
        self.config = self.state / 'config.json'
        self.config.write_text(json.dumps({'state_dir': str(self.state), 'check_timeout_seconds': 60,
                                           'heartbeat_slack_seconds': 0, 'paused_alert_seconds': 100}))

    def tearDown(self):
        self.tmp.cleanup()

    def beat(self, at, pid=None, paused=False):
        (self.state / 'heartbeat.json').write_text(json.dumps({'pid': pid or os.getpid(), 'at': at, 'paused': paused}))

    def test_stale_or_dead_supervisor_notifies_once_then_recovers(self):
        with patch.object(heartbeat, 'notify') as notify:
            self.beat(1000)
            self.assertTrue(heartbeat.check(self.config, t=2000))
            self.assertTrue(heartbeat.check(self.config, t=2010))
            self.assertEqual(notify.call_count, 1)
            self.beat(2015)
            self.assertEqual(heartbeat.check(self.config, t=2020), [])
            self.assertEqual(notify.call_args.args[0], 'Supervisor recovered')
            self.beat(2025, pid=2 ** 22 + 12345)
            self.assertIn('not running', heartbeat.check(self.config, t=2030)[0])

    def test_long_pause_is_reported_after_the_threshold(self):
        with patch.object(heartbeat, 'notify'):
            self.beat(1000, paused=True)
            self.assertEqual(heartbeat.check(self.config, t=1001), [])
            self.beat(1150, paused=True)
            self.assertIn('paused', heartbeat.check(self.config, t=1151)[0])


if __name__ == '__main__':
    unittest.main()
