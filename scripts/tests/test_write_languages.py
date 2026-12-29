import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))


@unittest.skipUnless(shutil.which('ffmpeg'), 'needs ffmpeg')
class WriteAudioLanguagesTest(unittest.TestCase):
    """A file whose only problem was untagged (but English) audio gets the
    heard language written in, so the library scan stops finding it."""

    def test_tags_written(self):
        import media_update
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        path = os.path.join(d, 'Show - S01E01.mp4')
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc=size=64x48:rate=5:duration=1',
                        '-f', 'lavfi', '-i', 'sine=duration=1', '-f', 'lavfi', '-i', 'sine=duration=1',
                        '-map', '0', '-map', '1', '-map', '2', '-c:v', 'libx264', '-c:a', 'aac',
                        '-ac:a:0', '6', '-ac:a:1', '2', path], check=True)

        def probe():
            out = subprocess.run(['ffprobe', '-v', 'error', '-show_streams', '-of', 'json', path],
                                 capture_output=True, text=True, check=True).stdout
            return json.loads(out)

        p = probe()
        for st in p['streams']:
            if st['codec_type'] == 'audio':
                st.setdefault('tags', {})['language'] = 'eng'
        media_update.write_audio_languages(path, p)
        langs = [st.get('tags', {}).get('language') for st in probe()['streams'] if st['codec_type'] == 'audio']
        self.assertEqual(langs, ['eng', 'eng'])
        self.assertEqual(os.listdir(d), ['Show - S01E01.mp4'])     # no temp file left


if __name__ == '__main__':
    unittest.main()
