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
                server, 'route_director', side_effect=lambda req: dict(req, director_engine='9b')) as route:
            with self.assertRaisesRegex(ValueError, '不會自動降級'):
                server.start({'dual_director': True, 'dual_director_version': 2})
        routed = route.call_args.args[0]
        self.assertTrue(routed['single_director_27b'])
        self.assertNotIn('dual_director', routed)
        self.assertNotIn('dual_director_version', routed)

    def test_native_writer_uses_ordinary_config_and_immutable_local_plan(self):
        req = dict(self.req, dual_director_version=2)
        self.seg['motion_frames'] = ['f3', 'f2', 'f1', 'f0']
        self.seg['previous_end_state'] = {'pose': 'moving'}
        self.seg['dual_director_cache'] = {'event': 'OLD WATER'}
        source = copy.deepcopy(self.seg['director_plan'])
        defaults = {'rewriter': {'model': 'native9b', 'thinking': False,
                                 'max_length': 8192, 'temperature': 0.7, 'top_p': 0.8}}
        def writer(cfg, local_req, seg, originals, tail, rewrite, progress):
            self.assertNotIn('director35', cfg)
            self.assertNotIn('_director35_server', cfg)
            self.assertEqual(cfg['rewriter'], defaults['rewriter'])
            self.assertEqual(seg['motion_frames'], ['f3', 'f2', 'f1', 'f0'])
            self.assertEqual(seg['previous_end_state'], {'pose': 'moving'})
            self.assertEqual(originals, ['one', 'two'])
            self.assertEqual(tail, 'f4')
            self.assertTrue(local_req['lean_commission'])
            self.assertFalse(local_req['story_plan'])
            self.assertEqual(seg['director_plan']['handoff_version'], 1)
            self.assertIn('S1 pivots', seg['director_plan']['event'])
            self.assertNotIn('OLD WATER', seg['director_plan']['event'])
            seg['end_state'] = {'pose': 'settled'}
            seg['prompt_profile'] = {'writer_calls': 1}
            return 'NATIVE H3'
        with mock.patch('banana_mv.services.load_config', return_value=defaults), mock.patch(
                'banana_mv.shoot_plan.write_shoot_prompt', side_effect=writer) as write:
            prompt = server.local_prompt(self.cfg, req, self.seg, ['one', 'two'], 'f4')
        self.assertEqual(prompt, 'NATIVE H3')
        self.assertEqual(write.call_count, 1)
        self.assertEqual(self.seg['director_plan'], source)
        self.assertEqual(self.seg['end_state'], {'pose': 'settled'})
        self.assertEqual(self.seg['prompt_profile']['source'], 'dual_director_native_9b')

    def test_global_scan_feedback_and_original_prompt_reach_native_writer(self):
        req = dict(self.req, director_engine='bonsai-27b',
                   single_director_27b=True)
        req.pop('dual_director')
        cfg = dict(self.cfg, director35={'engine': 'bonsai-27b'})
        before = copy.deepcopy(self.seg['director_plan'])
        self.seg['prompt'] = ('subject_definitions:\\n<Subject 3> = <Picture 4>\\n'
                              'detailed_description:\\n[Shot 1] Existing shot.\\n')
        self.seg['director_plan']['repair_note'] = (
            'GLOBAL SCAN REPAIR: Subject 3 re-enters instead of staying in one lane.\\n'
            'FIXED FACTS: Follow the original performer; keep valid camera choreography.'
        )
        note = self.seg['director_plan']['repair_note']
        with mock.patch('banana_mv.shoot_plan.write_shoot_prompt',
                        return_value='fixed H3 prompt') as writer:
            result = server.local_prompt(cfg, req, self.seg, ['one', 'two'], False)
        candidate = writer.call_args.args[2]
        self.assertEqual(result, 'fixed H3 prompt')
        self.assertEqual(candidate['scan_repair_note'], note)
        self.assertIn('[Shot 1] Existing shot.', candidate['scan_repair_previous_h3'])
        self.assertEqual(candidate['director_plan']['shots'], before['shots'])
        self.assertNotIn('GLOBAL SCAN REPAIR', candidate['director_plan']['event'])
        self.assertEqual(self.seg['director_plan']['repair_note'], note)

    def test_single_bonsai_writer_preserves_gpu_transport_and_six_fields(self):
        req = dict(self.req, director_engine='bonsai-27b', single_director_27b=True)
        req.pop('dual_director')
        cfg = dict(self.cfg, director35={'engine': 'bonsai-27b'})
        source = copy.deepcopy(self.seg['director_plan'])
        with mock.patch('banana_mv.shoot_plan.write_shoot_prompt',
                        return_value='H3 SIX FIELDS') as writer:
            result = server.local_prompt(cfg, req, self.seg, ['one', 'two'], 'tail')
        self.assertEqual(result, 'H3 SIX FIELDS')
        self.assertEqual(writer.call_count, 1)
        passed_cfg, passed_req = writer.call_args.args[:2]
        self.assertEqual(passed_cfg['director35']['engine'], 'bonsai-27b')
        self.assertNotIn('_director35_server', passed_cfg)
        self.assertTrue(passed_cfg['_native_h3_27b'])
        self.assertTrue(passed_cfg['rewriter']['thinking'])
        self.assertEqual(passed_req['director_engine'], 'bonsai-27b')
        self.assertFalse(passed_req['story_plan'])
        self.assertEqual(self.seg['director_plan'], source)
        self.assertEqual(self.seg['prompt_profile']['source'], 'whole_song_native_27b')

    def test_single_bonsai_failure_uses_only_one_9b_backup(self):
        req = dict(self.req, director_engine='bonsai-27b',
                   single_director_27b=True, dual_director_version=2)
        cfg = dict(self.cfg, director35={'engine': 'bonsai-27b'})
        defaults = {'rewriter': {'model': 'native9b', 'thinking': False,
                                 'max_length': 8192}}
        with mock.patch('banana_mv.services.load_config', return_value=defaults), mock.patch(
                'banana_mv.shoot_plan.write_shoot_prompt',
                side_effect=[ValueError('27B invalid format'), '9B BACKUP']) as writer:
            result = server.local_prompt(cfg, req, self.seg, ['one', 'two'], False)
        self.assertEqual(result, '9B BACKUP')
        self.assertEqual(writer.call_count, 2)
        self.assertIn('director35', writer.call_args_list[0].args[0])
        self.assertNotIn('director35', writer.call_args_list[1].args[0])
        self.assertEqual(self.seg['writer_fallback']['engine'], '9b')
        self.assertEqual(self.seg['prompt_profile']['source'], 'whole_song_fallback_9b')

    def test_single_bonsai_preflight_missing_routes_to_9b(self):
        req = {'director_engine': 'bonsai-27b', 'rewriter_thinking': True,
               'single_director_27b': True, 'whole_song_director': True,
               'dual_director': True}
        with mock.patch('banana_mv.director35.preflight', side_effect=ValueError('missing')):
            routed = server.route_director(req)
        self.assertEqual(routed['director_engine'], '9b')
        self.assertFalse(routed['whole_song_director'])
        self.assertFalse(routed['dual_director'])
        self.assertFalse(routed['single_director_27b'])
        self.assertIn('unavailable', routed['director_route'])

    def test_resume_migrates_only_unapproved_old_dual(self):
        self.seg['dual_director_cache'] = {'event': 'OLD WATER'}
        job = {'request': dict(self.req), 'segments': [self.seg]}
        approved = copy.deepcopy(job)
        approved['plan_approved'] = 'digest'
        self.assertFalse(dual_director.upgrade_unapproved(approved))
        self.assertIn('dual_director_cache', approved['segments'][0])
        self.assertTrue(dual_director.upgrade_unapproved(job))
        self.assertTrue(dual_director.native_mode(job['request']))
        self.assertNotIn('dual_director_cache', self.seg)
        self.assertEqual(self.seg['legacy_dual_director_cache']['event'], 'OLD WATER')
        self.assertTrue(self.seg['refresh_prompt'])
        self.assertFalse(dual_director.upgrade_unapproved(job))

    def test_native_writer_integration_uses_guide_images_and_fixed_cut_clock(self):
        from PIL import Image
        from test_shoot_plan import ShootPlanTests
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images, cfg, request = ShootPlanTests().fixture(root, 'chain5')
            req = dict(request, **self.req, dual_director_version=2,
                       segment_seconds=5, lyrics_reference_version=2)
            req['srt_cues'] = [{'start': 5.5, 'end': 6.5, 'text': '[S1] test lyric'}]
            self.seg.update(index=1, start=5, song_seconds=10, segment_count=2,
                            motion_frames=[], previous_end_state='motion: leaning forward')
            self.seg['fixed_reference_settings'] = (
                'subject_definitions:\nUse stable identities.\nsummary:\n'
                '<Picture 1> = S1 = Lead\n<Picture 2> = S2 = Dancer\n'
                'retention_analysis:\nPreserve the original song.\ndetailed_description:')
            for i in range(4):
                path = root / f'motion{i}.png'
                Image.new('RGB', (8, 8)).save(path)
                self.seg['motion_frames'].append(str(path))
            raw = ('subject_definitions:\n<Subject 1> Lead from <Picture 2>.\n'
                   '<Subject 2> Dancer from <Picture 3>.\nsummary:\nBand.\n'
                   'retention_analysis:\n<Audio 1>: fully_copy.\ndetailed_description:\n'
                   '[Shot 1] Native first action.\n[Shot 2] At 00:02.100, Native second action.\n'
                   'overall_soundscape:\nnew sound\nnon_diegetic_music:\nnew music\n'
                   'END_STATE:\nmotion: leaning forward')
            defaults = {'rewriter': {'model': 'native9b', 'thinking': False,
                                     'max_length': 8192, 'temperature': 0.7, 'top_p': 0.8}}
            writer = mock.Mock(return_value=raw)
            with mock.patch('banana_mv.services.load_config', return_value=defaults), mock.patch.object(
                    server.backend, 'rewrite_local', writer):
                prompt = server.local_prompt(cfg, req, self.seg, images, images[0])
            self.assertEqual(writer.call_count, 1)
            _, system, parts, _ = writer.call_args.args
            self.assertIn('OFFICIAL_NATIVE_GUIDE_MARKER', system)
            self.assertEqual(sum(k == 'image' for k, _ in parts), 7)
            self.assertIn('S1 = <Picture 2> (Lead)', parts[0][1])
            self.assertIn('Preserve the original song.', parts[0][1])
            self.assertNotIn('subject_definitions:', parts[0][1])
            self.assertNotIn('detailed_description:', parts[0][1])
            self.assertIn('S1 pivots', parts[0][1])
            self.assertNotIn('FUTURE_STORY_MARKER', parts[0][1])
            self.assertIn('[Shot 2] At 00:00.208, Native first action.', prompt)
            self.assertIn('[Shot 3] At 00:02.208, Native second action.', prompt)
            self.assertIn('0.708–1.708s: <Picture 2>', prompt)
            self.assertNotIn('S1 pivots', prompt)
            self.assertNotIn('new sound', prompt)
            self.assertNotIn('END_STATE', prompt)
            self.assertEqual(self.seg['motion_frames_to_9b'], 4)
            self.assertEqual(self.seg['prompt_profile']['source'], 'dual_director_native_9b')

    def test_native_writer_rejects_missing_or_extra_shots(self):
        raw = ('subject_definitions:\nLead.\nsummary:\nBand.\n'
               'retention_analysis:\nAudio.\ndetailed_description:\n'
               '[Shot 1] Only one shot.\noverall_soundscape:\nSong.\nnon_diegetic_music:\nSong.')
        with self.assertRaisesRegex(SceneStateError, 'all 2 planned shots'):
            dual_director.finalize_native_shots(raw, self.seg['director_plan']['shots'], 0)

    def test_bonsai_native_act09_rejection_preserves_cut_clock_and_other_shots(self):
        from test_shoot_plan import ShootPlanTests

        with tempfile.TemporaryDirectory() as tmp:
            images, cfg, request = ShootPlanTests().fixture(Path(tmp), 'chain5')
            cfg['director35'] = {'engine': 'bonsai-27b'}
            cfg['rewriter'] = {'thinking': False, 'model': 'native9b'}
            req = dict(request, **self.req, dual_director_version=2,
                       director_engine='bonsai-27b', segment_seconds=15,
                       lyrics_reference_version=2)
            req['srt_cues'] = [
                {'start': 120, 'end': 122.9, 'text': '[S5] first lyric'},
                {'start': 122.9, 'end': 124, 'text': '[S1] next lyric'},
            ]
            self.seg.update(index=8, start=120, seconds=15, song_seconds=204.84,
                            segment_count=14, motion_frames=[])
            self.seg['fixed_reference_settings'] = '<Picture 1> = S1 = Lead\n<Picture 2> = S5 = Dancer'
            self.seg['director_plan']['shots'][1].update(frame=96, frames=264, bindings='S5', visual='S5 watches.')
            self.seg['director_plan']['shots'][0]['frames'] = 96
            source = copy.deepcopy(self.seg['director_plan'])
            feedback = 'Lead advances silently until song time 02:02.900.'

            def draft(first, second):
                return ('subject_definitions:\n<Subject 1> Lead uses <Picture 2>.\n'
                        '<Subject 5> Dancer uses <Picture 3>.\nsummary:\nBand.\n'
                        'retention_analysis:\n<Audio 1>: fully_copy.\ndetailed_description:\n'
                        f'[Shot 1] {first}\n[Shot 2] At 00:04.000, {second}\n'
                        'overall_soundscape:\nOriginal song.\nnon_diegetic_music:\nOriginal song.')

            original = draft('A 24mm low-angle camera tracks <Subject 1> singing immediately.',
                             'The camera holds on <Subject 5>.')
            revised = draft('A 24mm low-angle camera tracks <Subject 1> advancing silently until his cue.',
                            'An unwanted change follows <Subject 5>.')
            writer = mock.Mock(side_effect=[
                original, json.dumps({'approved': False, 'shot': 2, 'feedback': feedback}), revised,
            ])
            progress = mock.Mock()
            with mock.patch('banana_mv.services.load_config', return_value=cfg), mock.patch.object(
                    server.backend, 'rewrite_local', writer):
                prompt = server.local_prompt(cfg, req, self.seg, images, images[0], progress=progress)

            first, audit, repair = writer.call_args_list
            self.assertTrue(first.args[0]['free_after_rewrite'])
            self.assertNotIn('director35', repair.args[0])
            self.assertEqual(audit.args[0]['director35']['engine'], 'bonsai-27b')
            self.assertNotIn('_director35_server', audit.args[0])
            review = json.loads(audit.args[2][0][1])
            self.assertEqual(review['clip_start_song_seconds'], 120)
            self.assertIn('0.208–3.108s: <Picture 3>', review['native_h3_prompt'])
            self.assertIn('3.108–4.208s: <Picture 2>', review['native_h3_prompt'])
            self.assertIn('rejected native [Shot 1] only', repair.args[2][0][1])
            self.assertIn('[Shot 2] At 00:00.208, A 24mm low-angle camera tracks <Subject 1> advancing silently', prompt)
            self.assertIn('[Shot 3] At 00:04.208, The camera holds on <Subject 5>.', prompt)
            self.assertNotIn('unwanted change', prompt)
            self.assertEqual(self.seg['director_plan'], source)
            entries = [call.args[0]['director_agent_review'] for call in progress.call_args_list
                       if 'director_agent_review' in call.args[0]]
            self.assertEqual([entry['status'] for entry in entries], ['reviewing', 'rejected', 'revised'])
            self.assertEqual(entries[-1]['shot'], 2)
