"""R29 UI build invariants, including the two optional local release inputs."""
import os
from pathlib import Path
import struct
import unittest
import zlib

import patch_controller_settings_ui as avm
import patch_repeat_ui as patch

SOURCE = Path(os.environ.get('CR100_R29_DIR', Path(__file__).resolve().parents[2] /
              'Cr100-Emulator/workspace/projects/cr100-firmware/build/releases/re100-r29'))


class ControllerRepeatUI(unittest.TestCase):
    def test_unknown_build_is_rejected(self):
        with self.assertRaises(ValueError):
            patch.RepeatUI().patch(b'unknown')

    def test_actions_and_bitmap(self):
        for body in (patch.menu(), patch.save()):
            records = avm.records(body)
            boundaries = {record.start for record in records} | {len(body)}
            for record in records:
                if record.code in (0x99, 0x9d):
                    self.assertIn(record.end + struct.unpack('<h', record.payload)[0], boundaries)
            for token in (patch.TRACK, patch.OFF):
                self.assertIn(avm.literal(token), body)
        self.assertIn(avm.literal('queue.repeat.set'), patch.save())
        self.assertEqual(len(zlib.decompress(patch.repeat_bitmap()[7:])), 21 * 13 * 4)

    @unittest.skipUnless(SOURCE.is_dir(), 'Set CR100_R29_DIR to check local RE100 R29 firmware')
    def test_both_movies_change_only_the_three_callbacks(self):
        for name in patch.MOVIES:
            with self.subTest(movie=name):
                original = (SOURCE / name).read_bytes()
                result = patch.RepeatUI().patch(original)
                before, after = avm.inspect(original)[0], avm.inspect(result)[0]
                self.assertEqual([a[0] for a in before], [a[0] for a in after])
                self.assertCountEqual([a[0] for a, b in zip(before, after) if a != b],
                                      [patch.MENU, patch.SAVE, patch.ICON])
                for literal in ('Repeat Track', 'Repeat Queue', 'CR100_UIPlaybackIcon', 'SHUFFLE_REPEAT_ONE'):
                    self.assertIn(avm.literal(literal), result)
