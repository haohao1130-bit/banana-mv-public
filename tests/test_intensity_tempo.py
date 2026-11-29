import unittest
from banana_mv.director import INTENSITY


class IntensityTempoTests(unittest.TestCase):
    def test_high_and_extreme_pin_source_tempo(self):
        for level in ('high', 'extreme'):
            text = INTENSITY[level].lower()
            self.assertIn('source track tempo', text)
            self.assertNotIn('energetic', text)
            self.assertNotIn('cinematic peaks', text)

    def test_extreme_forbids_speed_cues(self):
        text = INTENSITY['extreme'].lower()
        self.assertIn('no sped-up', text)
        self.assertIn('rapid', text)


if __name__ == '__main__':
    unittest.main()
