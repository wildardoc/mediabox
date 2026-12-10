"""env_config reads .env the way docker compose does."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
import env_config  # noqa: E402


class LoadEnv(unittest.TestCase):
    def test_inline_comments_and_quotes(self):
        keys = ('T_SMART', 'T_QUOTED', 'T_HASH', 'T_PLAIN')
        for k in keys:
            os.environ.pop(k, None)
        with tempfile.NamedTemporaryFile('w', suffix='.env', delete=False) as f:
            f.write("T_SMART=true           # Enable targeted scanning\n"
                    "T_QUOTED=\"a # not a comment\"\n"
                    "T_HASH=abc#def\n"
                    "T_PLAIN=value\n")
        try:
            env_config.load_env_file(f.name)
            self.assertEqual(os.environ['T_SMART'], 'true')
            self.assertEqual(os.environ['T_QUOTED'], 'a # not a comment')
            self.assertEqual(os.environ['T_HASH'], 'abc#def')
            self.assertEqual(os.environ['T_PLAIN'], 'value')
            self.assertEqual(env_config.get_env_value('T_SMART', env_file=f.name), 'true')
        finally:
            os.unlink(f.name)
            for k in keys:
                os.environ.pop(k, None)


if __name__ == '__main__':
    unittest.main()
