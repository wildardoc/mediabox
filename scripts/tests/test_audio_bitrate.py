"""Surround tracks get bitrates that scale with their channels."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import media_update  # noqa: E402


def probe(*audio):
    streams = [{'index': 0, 'codec_type': 'video', 'codec_name': 'h264', 'pix_fmt': 'yuv420p',
                'width': 1920, 'height': 1080, 'color_transfer': 'bt709'}]
    for i, (ch, layout) in enumerate(audio, 1):
        streams.append({'index': i, 'codec_type': 'audio', 'codec_name': 'eac3', 'channels': ch,
                        'channel_layout': layout, 'bit_rate': '640000', 'tags': {'language': 'eng'}})
    return {'streams': streams, 'format': {'duration': '3600'}}


def bitrates(cmd):
    """Output audio bitrates by output index, from -b:a:N arguments."""
    cmd = cmd[0] if isinstance(cmd, tuple) else cmd     # (args, has_audio)
    return {a.split(':')[-1]: cmd[i + 1] for i, a in enumerate(cmd) if a.startswith('-b:a:')}


class SurroundBitrateTest(unittest.TestCase):
    def test_51(self):
        cmd = media_update.build_ffmpeg_command('/x/f.mkv', probe((6, '5.1(side)')), force_stereo=True)
        self.assertEqual(bitrates(cmd), {'0': '384k'})          # the stereo track is VBR

    def test_71(self):
        cmd = media_update.build_ffmpeg_command('/x/f.mkv', probe((8, '7.1')), force_stereo=True)
        self.assertEqual(sorted(bitrates(cmd).values()), ['384k', '512k'])

    def test_stereo_unchanged(self):
        cmd = media_update.build_ffmpeg_command('/x/f.mkv', probe((2, 'stereo')))
        self.assertEqual(set(bitrates(cmd).values()), {'192k'})

    def test_helper(self):
        self.assertEqual([media_update.aac_bitrate(c) for c in (1, 2, 6, 8)], ['192k', '192k', '384k', '512k'])


if __name__ == '__main__':
    unittest.main()
