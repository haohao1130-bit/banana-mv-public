"""Regression coverage for the optional two-director path, without a GPU."""
import copy
import json
import tempfile
from pathlib import Path
from unittest import TestCase, mock

from banana_mv import dual_director, server, whole_song
from banana_mv.scene_state import SceneStateError


class DualDirectorTests(TestCase):
    def setUp(self):
        self.req = {'whole_song_director': True, 'dual_director': True,
                    'director_schema': whole_song.VERSION}
        self.seg = {'index': 0, 'start': 0, 'seconds': 5, 'handoff_overlap_frames': 5,
                    'fixed_reference_settings': '<Picture 1> = S1 = Lead\n<Picture 2> = S2 = Dancer',
                    'director_plan': {'mode': 'dance', 'shots': [
                        {'frame': 0, 'frames': 48, 'mode': 'dance',
                         'bindings': 'S1', 'visual': 'S1 pivots on the left foot.'},
                        {'frame': 48, 'frames': 72, 'mode': 'dance',
                         'bindings': 'S2', 'visual': 'S2 lowers the arms.'}]}}
        self.cfg = {'director35': {'context': 32768}, '_director35_server': object(),
                    'rewriter': {'thinking': True, 'max_length': 16384}}
        self.valid = json.dumps({'details': [
            {'index': 1, 'detail': 'Weight settles over the supporting foot.'},
            {'index': 2, 'detail': 'Sleeve fabric settles with the movement.'}]})

    def test_prepare_keeps_source_and_reuses_cached_details(self):
        source = copy.deepcopy(self.seg['director_plan'])
        with tempfile.TemporaryDirectory() as tmp:
            rewrite = mock.Mock(return_value=self.valid)
            self.assertTrue(dual_director.prepare(self.cfg, self.req, self.seg, Path(tmp), rewrite))
            self.assertFalse(dual_director.prepare(self.cfg, self.req, self.seg, Path(tmp), rewrite))
            self.assertEqual(rewrite.call_count, 1)
            cfg, _, parts, _ = rewrite.call_args.args
            self.assertNotIn('director35', cfg)
            self.assertNotIn('_director35_server', cfg)
            self.assertFalse(cfg['rewriter']['thinking'])
            self.assertTrue(cfg['free_after_rewrite'])
            commission = json.loads(parts[0][1])
            self.assertEqual(len(commission['shots']), 2)
            self.assertNotIn('whole_song_outline', commission)
            self.assertTrue((Path(tmp)/'dual_9b_01_attempt_1.txt').is_file())
        self.assertEqual(source, self.seg['director_plan'])
        row = dual_director.cached_row(self.req, self.seg)
        self.assertEqual([s['frame'] for s in row['shots']], [0, 48])
        self.assertEqual([s['bindings'] for s in row['shots']], ['S1', 'S2'])
        self.assertTrue(row['shots'][0]['visual'].startswith(source['shots'][0]['visual']))
        with mock.patch.object(server.backend, 'rewrite_local') as rewrite:
            prompt = server.local_prompt(self.cfg, self.req, self.seg, ['one', 'two'], True)
            rewrite.assert_not_called()
        self.assertIn('Weight settles over the supporting foot.', prompt)
        self.assertIn('S1 (Lead): <Picture 2>', prompt)
        self.assertIn('[Shot 2] At 00:00.208,', prompt)
        self.assertIn('[Shot 3] At 00:02.208,', prompt)
        self.assertEqual(source, self.seg['director_plan'])
        self.assertEqual(self.seg['prompt_profile']['source'], 'dual_director_35b_9b')

    def test_invalid_details_retry_then_stop(self):
        invalid = json.dumps({'details': [
            {'index': 1, 'detail': 'S2 enters with <Picture 2>.'},
            {'index': 2, 'detail': ''}]})
        with tempfile.TemporaryDirectory() as tmp:
            rewrite = mock.Mock(return_value=invalid)
            with self.assertRaises(SceneStateError):
                dual_director.prepare(self.cfg, self.req, self.seg, Path(tmp), rewrite)
            self.assertEqual(rewrite.call_count, 2)
            self.assertNotIn('dual_director_cache', self.seg)
            self.assertTrue((Path(tmp)/'dual_9b_01_attempt_2.txt').is_file())

    def test_cache_rejects_changed_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            dual_director.prepare(self.cfg, self.req, self.seg, Path(tmp), mock.Mock(return_value=self.valid))
        self.seg['director_plan']['shots'][0]['visual'] += ' Changed.'
        with self.assertRaises(SceneStateError):
            dual_director.cached_row(self.req, self.seg)

    def test_old_mode_does_not_call_second_director(self):
        req = dict(self.req, dual_director=False)
        with mock.patch.object(server.backend, 'rewrite_local') as rewrite:
            prompt = server.local_prompt(self.cfg, req, self.seg, ['one', 'two'], False)
            rewrite.assert_not_called()
        self.assertNotIn('Weight settles', prompt)
        self.assertEqual(self.seg['prompt_profile']['source'], 'whole_song_slots')

    def test_api_rejects_invalid_or_nonlocal_dual(self):
        with self.assertRaisesRegex(ValueError, '布林值'):
            server.start({'dual_director': 'true'})
        with mock.patch.object(server.backend, 'PORT', 8190):
            with self.assertRaisesRegex(ValueError, '5070'):
                server.start({'dual_director': True})
        with mock.patch.object(server.backend, 'PORT', 8193), mock.patch.object(
                server, 'route_director', side_effect=lambda req: dict(req, director_engine='9b')):
            with self.assertRaisesRegex(ValueError, '不會自動降級'):
                server.start({'dual_director': True})
