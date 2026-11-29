import unittest
from banana_mv.shoot_plan import CLIP_INTENSITY, LEAN_INTENSITY


class ShootTempoTests(unittest.TestCase):
    def test_extreme_lean_pins_track_tempo(self):
        text = LEAN_INTENSITY['extreme'].lower()
        self.assertIn('track tempo', text)
        self.assertNotIn('fast speed', text)
        self.assertNotIn('fast motivated', text)

    def test_clip_intensity_has_no_free_speed_request(self):
        for level in ('high', 'extreme'):
            text = CLIP_INTENSITY[level].lower()
            self.assertIn('tempo', text)
            self.assertNotIn('commit to direction, extent and speed', text)


if __name__ == '__main__':
    unittest.main()
