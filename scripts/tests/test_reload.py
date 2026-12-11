#!/usr/bin/env python3
"""Tests for reloading workers with new code (reload.py)."""

import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import reload  # noqa: E402


class Reloading(unittest.TestCase):
    def test_reads_the_commit_from_a_ref_or_packed_refs(self):
        with tempfile.TemporaryDirectory() as repo:
            git = os.path.join(repo, '.git')
            os.makedirs(os.path.join(git, 'refs', 'heads'))
            with open(os.path.join(git, 'HEAD'), 'w') as f:
                f.write('ref: refs/heads/master\n')
            with open(os.path.join(git, 'packed-refs'), 'w') as f:
                f.write('# pack-refs\nabc123 refs/heads/master\n')
            self.assertEqual(reload.commit(repo), 'abc123')
            with open(os.path.join(git, 'refs', 'heads', 'master'), 'w') as f:
                f.write('def456\n')
            self.assertEqual(reload.commit(repo), 'def456')

    def test_only_reloads_when_asked(self):
        r = reload.Reloader()
        self.assertIsNone(r.due())
        r.request()
        self.assertEqual(r.due(), 'reload requested')

    def test_code_that_does_not_compile_is_not_loaded(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, 'good.py'), 'w') as f:
                f.write('x = 1\n')
            self.assertIsNone(reload.compile_error(d))
            with open(os.path.join(d, 'bad.py'), 'w') as f:
                f.write('def broken(:\n')
            self.assertIn('bad.py', reload.compile_error(d))
            r = reload.Reloader()
            r.request()
            with mock.patch.object(reload, 'compile_error', return_value='bad.py: invalid syntax'), \
                    mock.patch.object(reload.os, 'execv') as execv:
                r.reload('test')
            execv.assert_not_called()
            self.assertIsNone(r.due())          # the request is used up; the worker carries on

    def test_good_code_replaces_the_process(self):
        r = reload.Reloader()
        with mock.patch.object(reload, 'compile_error', return_value=None), \
                mock.patch.object(reload.os, 'execv') as execv:
            r.reload('test')
        execv.assert_called_once_with(sys.executable, [sys.executable] + sys.argv)


if __name__ == '__main__':
    unittest.main()
