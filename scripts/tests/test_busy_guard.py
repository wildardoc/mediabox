"""busy_guard: limit a conversion to the cores viewers don't need, freeze
only when too few are left, and give the cores back after a quiet spell."""
import os
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import busy_guard  # noqa: E402


class CoresAllowedTest(unittest.TestCase):
    def setUp(self):
        for k in ('CONVERSION_BUSY_MODE', 'CONVERSION_CORES_PER_VIEWER', 'CONVERSION_MIN_CORES'):
            os.environ.pop(k, None)

    def test_quiet_gets_everything(self):
        self.assertEqual(busy_guard.cores_allowed([], 16), 16)

    def test_each_viewer_keeps_six_free(self):
        self.assertEqual(busy_guard.cores_allowed(['tunarr'], 16), 10)
        self.assertEqual(busy_guard.cores_allowed(['tunarr', 'plex'], 16), 4)

    def test_too_few_left_freezes(self):
        self.assertEqual(busy_guard.cores_allowed(['a', 'b', 'c'], 16), 0)

    def test_pause_mode_freezes_on_any_viewer(self):
        os.environ['CONVERSION_BUSY_MODE'] = 'pause'
        self.assertEqual(busy_guard.cores_allowed(['tunarr'], 16), 0)

    def test_whole_cores_first(self):
        order = busy_guard.cpu_order()
        self.assertEqual(sorted(order), sorted(os.sched_getaffinity(0)))


class RunGuardedTest(unittest.TestCase):
    def setUp(self):
        os.environ.pop('CONVERSION_BUSY_MODE', None)
        os.environ['CONVERSION_BUSY_GUARD'] = 'true'

    def run_with(self, script, seconds=7):
        """script: list of busy-reason lists, one per poll (last one repeats)."""
        polls = []

        def check():
            polls.append(1)
            return script[min(len(polls), len(script)) - 1]
        limits = []
        with mock.patch.object(busy_guard, 'limit_cpus', lambda pid, n: limits.append(n)), \
                mock.patch.object(os, 'cpu_count', return_value=16):
            r = busy_guard.run_guarded(['sleep', str(seconds)], check=check, poll=1, quiet=2)
        self.assertEqual(r.returncode, 0)
        return limits

    def test_one_viewer_throttles_then_all_cores_come_back(self):
        limits = self.run_with([['tunarr'], ['tunarr'], [], [], [], [], []])
        self.assertEqual(limits, [10, 16])

    def test_second_viewer_tightens_at_once(self):
        limits = self.run_with([['a'], ['a', 'b']], seconds=4)
        self.assertEqual(limits, [10, 4])

    def test_three_viewers_freeze_and_resume(self):
        limits = self.run_with([['a', 'b', 'c'], ['a', 'b', 'c'], [], [], [], [], []], seconds=4)
        self.assertEqual(limits, [16])     # frozen (no pinning), then back on all


class LoadRuleTest(unittest.TestCase):
    def test_spare_cores(self):
        import busy_guard as bg
        for k in ('CONVERSION_SPARE_HEADROOM', 'CONVERSION_MIN_CORES'):
            os.environ.pop(k, None)
        self.assertEqual(bg.spare_cores(None, 16), 16)
        self.assertEqual(bg.spare_cores(0.4, 16), 16)          # quiet: all of them
        self.assertEqual(bg.spare_cores(3.0, 16), 11)
        self.assertEqual(bg.spare_cores(6.0, 16), 8)
        self.assertEqual(bg.spare_cores(10.6, 16), 0)    # 16 - 11 - 2 = 3 < 4: freeze

    def test_meter_leaves_out_its_own_process(self):
        import busy_guard as bg
        import subprocess
        import time
        spin = subprocess.Popen([sys.executable, '-c', 'while True: pass'])
        try:
            mine = bg.CpuMeter(spin.pid)
            everyone = bg.CpuMeter()
            mine.others(), everyone.others()
            time.sleep(2)
            a, b = mine.others(), everyone.others()
            self.assertGreater(b - a, 0.6)               # the spinner's ~1 CPU counted only once
        finally:
            spin.kill()
            spin.wait()


if __name__ == '__main__':
    unittest.main()
