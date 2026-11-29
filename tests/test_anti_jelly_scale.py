import unittest
from unittest.mock import patch

from banana_mv import anti_jelly, server
from banana_mv.core import align_frames, build_workflow


class AntiJellySpatialScaleTests(unittest.TestCase):
    def build(self, **options):
        with patch.object(server.backend, 'PORT', 8193):
            return build_workflow('ref.png', 'source.wav', 864, 480, align_frames(15 * 24), 'A shot', 70,
                                  **server.graph_options(dict(sampling_steps=12, anti_jelly=True, **options), 15))

    def test_default_keeps_spatial_scale_one(self):
        self.assertEqual(self.build()['tlu_repair']['inputs']['spatial_scale'], 1.0)
        self.assertEqual(self.build(anti_jelly_spatial_scale=1.0), self.build())

    def test_switch_changes_only_repair_spatial_scale(self):
        base = self.build()
        scaled = self.build(anti_jelly_spatial_scale=1.5)
        self.assertEqual(scaled['tlu_repair']['inputs']['spatial_scale'], 1.5)
        base['tlu_repair']['inputs']['spatial_scale'] = 1.5
        self.assertEqual(scaled, base)

    def test_rejects_unsupported_scale(self):
        for bad in (2.0, '1.5', True):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, '1.0 或 1.5'):
                server.graph_options({'anti_jelly': True, 'anti_jelly_spatial_scale': bad}, 15)

    def test_add_temporal_repair_validates_scale(self):
        with self.assertRaisesRegex(ValueError, '1.0 或 1.5'):
            anti_jelly.add_temporal_repair({}, h3_nvfp4=False, native_sound=None, spatial_scale=1.25)


if __name__ == '__main__':
    unittest.main()
