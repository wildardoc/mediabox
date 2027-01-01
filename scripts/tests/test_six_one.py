"""A 6.1 source gets a 5.1 and the dialogue stereo, like a 7.1 source."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ffmpeg_probe  # noqa: E402
import media_update  # noqa: E402


def probe(*audio, codec='dts'):
    streams = [{'index': 0, 'codec_type': 'video', 'codec_name': 'h264', 'pix_fmt': 'yuv420p',
                'width': 1920, 'height': 1080, 'color_transfer': 'bt709'}]
    for i, (ch, layout) in enumerate(audio, 1):
        streams.append({'index': i, 'codec_type': 'audio', 'codec_name': codec, 'channels': ch,
                        'channel_layout': layout, 'bit_rate': '1500000', 'tags': {'language': 'eng'}})
    return {'streams': streams, 'format': {'duration': '3600'}}


def filters(args):
    return args[args.index('-filter_complex') + 1]


class FiveOnePanTest(unittest.TestCase):
    def test_71_unchanged(self):
        self.assertEqual(media_update.five_one_pan(8, '7.1'),
                         'c0=c0|c1=c1|c2=c2|c3=c3|c4=c4+0.7*c6|c5=c5+0.7*c7')

    def test_61_folds_back_centre_into_sides(self):
        # 6.1 = FL FR FC LFE BC SL SR
        self.assertEqual(media_update.five_one_pan(7, '6.1'),
                         'c0=c0|c1=c1|c2=c2|c3=c3|c4=c5+0.7*c4|c5=c6+0.7*c4')

    def test_61_back(self):
        # 6.1(back) = FL FR FC LFE BL BR BC
        self.assertEqual(media_update.five_one_pan(7, '6.1(back)'),
                         'c0=c0|c1=c1|c2=c2|c3=c3|c4=c4+0.7*c6|c5=c5+0.7*c6')

    def test_no_51_needed_or_unknown(self):
        self.assertIsNone(media_update.five_one_pan(6, '5.1'))
        self.assertIsNone(media_update.five_one_pan(7, '6.1(front)'))


class SixOneCommandTest(unittest.TestCase):
    def test_61_gets_61_51_and_stereo_from_the_51(self):
        args, _ = media_update.build_ffmpeg_command('/x/f.mkv', probe((7, '6.1')))
        fc = filters(args)
        self.assertIn('pan=5.1|c0=c0|c1=c1|c2=c2|c3=c3|c4=c5+0.7*c4|c5=c6+0.7*c4', fc)
        self.assertIn('[for_stereo]pan=stereo', fc)
        self.assertEqual([args[i + 1] for i, a in enumerate(args) if a.startswith('-ch_layout:a:')],
                         ['6.1', '5.1', 'stereo'])
        self.assertIn('title=6.1 Surround', args)


class SixOneRuleTest(unittest.TestCase):
    def test_61_alone_breaks_the_rules(self):
        self.assertIn('audio_tracks_not_7_6_2ch', ffmpeg_probe.track_rule_issues(probe((7, '6.1'), codec='aac')))

    def test_61_51_stereo_complies(self):
        self.assertEqual(ffmpeg_probe.track_rule_issues(
            probe((7, '6.1'), (6, '5.1'), (2, 'stereo'), codec='aac')), [])


if __name__ == '__main__':
    unittest.main()
