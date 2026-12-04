"""Exercise whole-MV planning, review and H3 handoff without a GPU."""
from contextlib import ExitStack
import json
from unittest import TestCase, mock

from banana_mv import server, whole_song
from banana_mv.core import segments
import test_plan_review


class WholeSongTests(TestCase):
    setUp = test_plan_review.PlanReviewTests.setUp
    plan = test_plan_review.PlanReviewTests.plan

    def test_outline_deduplicates_timed_brief_without_losing_global_notes(self):
        brief = ('全片採用紅色逆光。\n'
                 'ACT 01｜00:00.000–00:15.000\nS1 重踏。\n'
                 'ACT 02｜00:15.000–00:30.000\nS2 轉身。\n'
                 '一、全片規則\n禁止角色分身。')
        fixed, chapters = whole_song.parse_timed_source(brief)
        task = {'brief': brief, 'music': {}, 'author_setup': 'S1 與 S2',
                'clip_windows': [{'source_notes': [chapter]} for chapter in chapters]}
        result = whole_song._outline_task(task)
        self.assertEqual(result['brief'], fixed)
        self.assertIn('全片採用紅色逆光。', result['brief'])
        self.assertIn('禁止角色分身。', result['brief'])
        self.assertNotIn('S1 重踏。', result['brief'])
        self.assertEqual(result['clip_windows'], task['clip_windows'])
        self.assertEqual(json.dumps(result, ensure_ascii=False).count('S1 重踏。'), 1)
        self.assertEqual(task['brief'], brief)

    def test_outline_keeps_rough_brief_and_incomplete_mapping(self):
        brief = '五人爭奪舞台，最後一起定格。'
        task = {'brief': brief, 'music': {}, 'clip_windows': [{'source_notes': []}]}
        self.assertEqual(whole_song._outline_task(task)['brief'], brief)
        timed = 'ACT 01｜00:00.000–00:15.000\nS1 重踏。\nACT 02｜00:15.000–00:30.000\nS2 轉身。'
        _, chapters = whole_song.parse_timed_source(timed)
        task = {'brief': timed, 'music': {}, 'clip_windows': [{'source_notes': chapters[:1]}]}
        self.assertEqual(whole_song._outline_task(task)['brief'], timed)

    def test_outline_dedup_does_not_change_shot_skip_detection(self):
        brief = 'ACT 01｜00:00.000–00:15.000\nS1 重踏。\nSHOT 01｜低角度追拍'
        _, chapters = whole_song.parse_timed_source(brief)
        task = {'brief': brief, 'music': {}, 'clip_windows': [{'source_notes': chapters}]}
        self.assertIsNotNone(whole_song.authored_beats(task))
        result = whole_song._outline_task(task)
        self.assertEqual(whole_song.authored_beats(result), whole_song.authored_beats(task))

    def test_authored_cast_is_in_h3_definitions_with_shifted_continuation_refs(self):
        setup = '\n'.join((
            '<Picture 1> = S1 = Vocalist',
            '<Picture 2> = S2 = Dancer',
            '<Picture 3> and <Picture 4> = S3 = Lead',
            '<Picture 5> = Stage layout',
        ))
        req = {'whole_song_director': True}
        segment = {
            'start': 0, 'seconds': 15, 'fixed_reference_settings': setup,
            'director_plan': {'shots': [
                {'frame': 0, 'bindings': '', 'visual': 'The cast performs.'},
                {'frame': 48, 'bindings': '', 'visual': 'Close-up of S3.'},
            ]},
        }
        prompt = whole_song.h3_prompt(req, segment, 5, True)
        definitions = prompt.split('\n\nsummary:', 1)[0]
        self.assertIn('<Picture 1> is the supplied opening continuity frame.', definitions)
        self.assertIn('S1 (Vocalist): <Picture 2>.', definitions)
        self.assertIn('S2 (Dancer): <Picture 3>.', definitions)
        self.assertIn('S3 (Lead): <Picture 4>, <Picture 5>.', definitions)
        self.assertNotIn('<Picture 6>', definitions)
        self.assertIn('one physical instance', definitions)
        self.assertIn('explicitly scripted doubles', definitions)
        self.assertIn('[Shot 2] At 00:02.000, Close-up of <Subject 3>.', prompt)
        self.assertNotIn('one physical instance', whole_song.h3_prompt({}, segment, 5, False))

    def test_pasted_partial_native_setup_compiles_without_duplicate_sections(self):
        from banana_mv.direction_contract import validate_h3_sections
        setup = ('subject_definitions:\n<Subject 1> — S1（蕉大師）: <Picture 1>.\n'
                 'summary:\n【共同設定】\n<Picture 1>＝S1＝蕉大師：黑金長袍。\n'
                 '<Picture 2>＝S2＝小語：白金髮飾。\n'
                 'retention_analysis:\nPreserve the supplied audio.\n'
                 'detailed_description:')
        segment = {'start': 15, 'seconds': 15, 'handoff_overlap_frames': 5,
                   'fixed_reference_settings': setup,
                   'director_plan': {'event': 'S1 sings.', 'shots': [
                       {'frame': 0, 'bindings': 'S1', 'visual': 'S1 sings.'}]}}
        saved = json.dumps(segment, ensure_ascii=False)
        for tail in (False, True):
            for compile_prompt in (whole_song.h3_prompt, whole_song.direct_script_prompt):
                with self.subTest(tail=tail, route=compile_prompt.__name__):
                    prompt = compile_prompt({'whole_song_director': True}, segment, 2, tail)
                    validate_h3_sections(prompt)
                    self.assertIn('黑金長袍。', prompt)
                    self.assertIn('白金髮飾。', prompt)
                    self.assertIn('Preserve the supplied audio.', prompt)
                    self.assertEqual(json.dumps(segment, ensure_ascii=False), saved)
                    self.assertEqual(prompt.count('\nsummary:'), 1)
        self.assertEqual(whole_song.flatten_setup_headings('普通共同設定'), '普通共同設定')
        self.assertEqual(whole_song.flatten_setup_headings(whole_song.flatten_setup_headings(setup)),
                         whole_song.flatten_setup_headings(setup))

    def test_whole_song_compiles_five_cast_rows_after_handoff(self):
        names = ('蕉大師', '蕉彌', '西索', '酷洛洛', '小語')
        setup = '\n'.join(f'<Picture {i}> = S{i} = {name}'
                          for i, name in enumerate(names, 1))
        shots = [{'frame': (i - 1) * 48, 'bindings': f'S{i}{name}（Picture {i}）',
                  'visual': f'[Shot {i}] S{i} 轉身，鏡頭低機位追拍。'}
                 for i, name in enumerate(names, 1)]
        segment = {'start': 15, 'seconds': 15, 'handoff_overlap_frames': 5,
                   'fixed_reference_settings': setup, 'director_plan': {'shots': shots}}
        req = {'whole_song_director': True}
        saved = json.dumps(segment, ensure_ascii=False)
        for tail, offset in ((False, 0), (True, 1)):
            with self.subTest(tail=tail):
                prompt = whole_song.h3_prompt(req, segment, 5, tail)
                definitions, body = prompt.split('\n\ndetailed_description:', 1)
                for i, name in enumerate(names, 1):
                    self.assertIn(f'<Subject {i}> — S{i} ({name}): <Picture {i+offset}>.', definitions)
                    self.assertIn(
                        f'<Subject {i}>{name}（<Picture {i+offset}>） <Subject {i}> 轉身', body)
                self.assertEqual(body.count('[Shot '), 5 + offset)
                self.assertEqual(json.dumps(segment, ensure_ascii=False), saved)
                if tail:
                    self.assertIn('[Shot 2] At 00:00.208,', body)

    def test_whole_song_repairs_explicit_mismatch_without_touching_props_or_wardrobe(self):
        setup = ('<Picture 1> = S1 = 主唱\n'
                 '<Picture 2> and <Picture 3> = S4 = 舞者\n'
                 '<Picture 4> = 舞台')
        shots = [{'frame': 0, 'bindings': 'S1主唱（Picture 2）；S4舞者（Picture 3）',
                  'visual': '[Shot 8] At 00:00.000, S4 換上紅色外套，S1 回頭。'
                            '以 Picture 4 為舞台參考。'},
                 {'frame': 48, 'bindings': 'S1（<Picture 3>）；S4（Picture 1）',
                  'visual': '[Shot 9] 低機位跟拍 S4，S9 在背景。'}]
        segment = {'start': 15, 'seconds': 15, 'fixed_reference_settings': setup,
                   'director_plan': {'shots': shots}}
        prompt = whole_song.h3_prompt({'whole_song_director': True}, segment, 4, True)
        body = prompt.split('\n\ndetailed_description:', 1)[1]
        self.assertIn('<Subject 1>主唱（<Picture 2>）', body)
        self.assertIn('<Subject 4>舞者（<Picture 4>）', body)
        self.assertIn('<Subject 1>（<Picture 2>）', body)
        self.assertIn('<Subject 4>（<Picture 3>, <Picture 4>）', body)
        self.assertIn('<Subject 4> 換上紅色外套，<Subject 1> 回頭。', body)
        self.assertIn('以 <Picture 5> 為舞台參考。', body)
        self.assertIn('S9 在背景。', body)
        self.assertEqual(body.count('[Shot '), 2)
        self.assertNotIn('[Shot 8]', body)
        self.assertNotIn('[Shot 9]', body)
        shots[0]['visual'] = '追拍 Picture 5'
        with self.assertRaises(ValueError):
            whole_song.h3_prompt({'whole_song_director': True}, segment, 4, True)

    def test_single_call_from_audio_through_review_to_h3(self):
        self.job['request'].update(
            director_schema=whole_song.VERSION, audio_analysis=False, preview_zh=True,
            prompt='終於帶我來玩水了，@圖片1 是小語',
            lyrics='', srt_cues=[{'start': 2, 'end': 4, 'text': '歌曲參考'}],
        )
        self.job['segments'] = segments(9, 4)
        for segment in self.job['segments']:
            segment.update(song_seconds=9, segment_count=3)
        self.model.return_value = {
            'setup': '夏日寫實，<Picture 1> 是小語。',
            'shots': [
                {'at': 0, 'mode': 'story', 'visual': '小語入園'},
                {'at': 3, 'mode': 'comedy', 'visual': '滑水出發',
                 'continuation': '延續滑行，落水後笑出聲'},
                {'at': 6, 'mode': 'story', 'visual': '夕陽下揮手',
                 },
            ],
        }
        analysis = mock.Mock(return_value={'pulse': None})
        evidence = {'transient_candidates_s': [1.25]}
        with mock.patch.object(server, 'load_analysis', analysis), mock.patch.object(
            server, 'segment_evidence', return_value=evidence
        ):
            self.plan()
        analysis.assert_called_once()
        self.model.assert_called_once()
        task = json.loads(self.model.call_args.args[2][0][1])
        self.assertIn('終於帶我來玩水了', task['brief'])
        self.assertNotIn('clip_windows', task)
        self.assertEqual(task['music']['transient_candidates_s'], [1.25, 5.25])
        self.assertEqual(task['srt'][0]['start'], 2)

        saved = server.read_state(self.job['id'])
        with mock.patch.object(server.threading, 'Thread'):
            approved = server.open_furnace(self.job['id'], saved['plan_revision'])
        with ExitStack() as stack:
            for obj, name, value in [
                (server, 'valid_part', lambda p, *_: p.is_file()),
                (server, 'audio_window', lambda src, dest, *_: dest.write_bytes(b'audio')),
                (server, 'wait_generation', mock.Mock(return_value={})),
                (server, 'video_info', mock.Mock(return_value={})),
                (server.backend, 'comfy_download', lambda c, i, d: d.write_bytes(b'raw')),
                (server, 'trim_video', lambda s, d, *_, **kw: d.write_bytes(b'part')),
                (server, 'assemble', lambda p, s, d, *_: d.write_bytes(b'final')),
                (server, 'export_finished_video', mock.Mock()),
            ]:
                stack.enter_context(mock.patch.object(obj, name, value))
            server.worker(approved, self.cfg, self.images, self.root/'song.wav', self.root/'song.wav')
        self.assertEqual(approved['status'], 'done', approved.get('error'))
        self.model.assert_called_once()
        prompts = [call.args[1]['7']['inputs']['prompt'] for call in self.queue.call_args_list]
        self.assertEqual(len(prompts), 3)
        self.assertIn('At 00:03.000, 滑水出發', prompts[0])
        self.assertNotIn('夕陽下揮手', prompts[0])
        self.assertIn('延續滑行', prompts[1])
        self.assertNotIn('滑水出發', prompts[1])
        self.assertIn('Continue this shot already in progress.', prompts[2])
        self.assertIn('夕陽下揮手', prompts[2])

    def test_35b_writes_groups_with_shared_context_then_reuses_stored_plan(self):
        from banana_mv import director35

        total = 82.560
        req = self.job['request']
        req.update(whole_song_director=True, director_engine='35b',
                   director_schema=whole_song.VERSION, director='auto',
                   action_lora_scope='segment', project_scope='full',
                   shared_setup='@圖片1 = 西索 = S1。和 @圖片2 = 庫洛洛 搭檔。',
                   prompt='ACT 01｜00:09.000–00:13.000\n兩位舞者交換位置。',
                   ending_policy_version=2, lyrics='前段歌詞', srt_cues=[
                       {'start': 0.5, 'end': 1.5, 'text': '[S1] 前段歌詞'},
                       {'start': 9.5, 'end': 11.2, 'text': '[S2] 跨段歌詞'},
                       {'start': 80.25, 'end': 82.2, 'text': '[S1] 最後一句'},
                   ], lyrics_reference_version=2)
        self.cfg['director35'] = director35.options(req)
        self.job.update(duration=total, segments=segments(total, 10))
        for seg in self.job['segments']:
            seg.update(song_seconds=total, segment_count=9)
        clips = [{'index': i + 1, 'handoff': f'Position after slot {i + 1}.', 'shots': [
            {'at': 0, 'mode': 'dance' if i == 0 else 'story',
             'visual': f'Wide handheld shot number {i + 1}, tracking <Picture 1>.'}]}
                 for i in range(9)]
        self.model.side_effect = [
            {'setup': 'Evening backlight follows the cast.',
             'beats': [{'index': i + 1, 'event': f'Performance beat {i + 1}.',
                        **({'activity': 'Dance', 'style': 'vogue, waacking',
                            'scene': '黑色伸展台，紅色側光', 'cast': '<Picture 1>、<Picture 2>',
                            'formation': '<Picture 1> left, <Picture 2> right, facing camera'}
                           if i == 0 else {'activity': 'moonwalking'} if i == 1 else {})}
                       for i in range(9)],
             'notebook': '第一人稱迎擊留到第 8 段；甩外套母題在第 9 段回收。'},
            {'clips': clips[:7]},
            {'clips': clips[7:]},
        ]
        analysis = {'pulse': None}
        evidence = {'transient_candidates_s': [1.25], 'relative_energy': 'high',
                    'music_structure': {'bpm': 120, 'downbeats_s': [0, 2.56], 'sections': [
                        {'start_s': 0, 'end_s': 2, 'predicted_label': 'chorus'}]}}
        with mock.patch.object(server, 'load_analysis', return_value=analysis), mock.patch.object(
            server, 'segment_evidence', return_value=evidence
        ):
            self.plan()
        self.assertEqual(self.model.call_count, 3)
        calls = self.model.call_args_list
        task = json.loads(calls[0].args[2][0][1])
        self.assertIn('<Picture 1> = 西索', task['author_setup'])
        self.assertEqual(task['srt'][-1]['start'], 80.25)
        self.assertEqual(len(task['clip_windows']), 9)
        self.assertEqual(task['clip_windows'][-1]['end'], total)
        self.assertEqual(task['clip_windows'][1]['source_notes'][0]['start'], 9.0)
        self.assertEqual(task['clip_windows'][1]['source_notes'][0]['end'], 13.0)
        self.assertEqual(task['brief'], '')
        self.assertEqual(task['clip_windows'][1]['source_notes'][0]['actions'], ['兩位舞者交換位置。'])
        # The outline leaves shot timing to later passes: no per-beat arrays.
        self.assertNotIn('transient_candidates_s', task['music'])
        self.assertNotIn('predicted_downbeats_s', task['music'])
        self.assertNotIn('transient_candidates_s', task['clip_windows'][1])
        self.assertNotIn('predicted_downbeats_s', task['clip_windows'][1])
        self.assertEqual(task['clip_windows'][1]['energy'], 'high')
        self.assertIn('Supported activities: ', calls[0].args[1])

        first_batch = json.loads(calls[1].args[2][-1][1])
        prefix = calls[1].args[2][:-1]
        self.assertTrue(any(kind == 'image' for kind, _ in prefix))
        self.assertIn('whole_song_outline', json.loads(prefix[-1][1]))
        self.assertNotIn('whole_song_outline', first_batch)
        self.assertEqual([window['index'] for window in first_batch['clip_windows']], list(range(1, 8)))
        self.assertEqual(first_batch['incoming_handoff'], '')
        first, second = first_batch['clip_windows'][:2]
        self.assertEqual(first['srt'][-1]['clip_end'], 10.0)
        self.assertEqual(second['srt'], [
            {'clip_start': 0.0, 'clip_end': 1.2, 'text': '[S2] 跨段歌詞'},
        ])
        self.assertEqual(second['transient_candidates_s'], [1.25])
        self.assertEqual(second['predicted_downbeats_s'], [0, 2.56])
        self.assertEqual(first['planned'], {
            'activity': 'dance', 'style': 'vogue, waacking',
            'scene': '黑色伸展台，紅色側光', 'cast': '<Picture 1>、<Picture 2>',
            'formation': '<Picture 1> left, <Picture 2> right, facing camera'})
        self.assertIn('你是 BANANAMV 的編劇', calls[0].args[1])
        self.assertIn('REFERENCE INDEX', calls[0].args[1])
        self.assertIn('wing chun', calls[0].args[1])
        self.assertIn('reference_examples', first_batch)
        self.assertNotIn('planned', second)  # unsupported activity is dropped, not fatal
        first_system = calls[1].args[1]
        self.assertIn('SHOT CRAFT', first_system)
        for instruction in (
            'DIRECTOR\'S DELIVERABLE', 'actual decisions', 'not just into your thinking',
            'weight transfer', 'Camera speed is independent of performer speed',
            'fast melodic subdivisions', 'Do not convert every transient',
            'preserve its shot count', 'Do not redesign',
        ):
            self.assertIn(instruction, first_system)
            self.assertIn(instruction, calls[-1].args[1])
            self.assertNotIn(instruction, calls[0].args[1])
        self.assertIn('knee-height 24mm', first_batch['reference_examples'][0])
        self.assertEqual(len(first_batch['reference_examples']), 1)
        self.assertNotIn('knee-height 24mm', first_system)
        self.assertEqual(second['source_notes'][0]['title'], 'ACT 01')
        self.assertEqual(second['source_notes'][0]['start_s'], 0.0)
        self.assertEqual(second['source_notes'][0]['end_s'], 3.0)
        self.assertNotIn('start', second)
        self.assertNotIn('end', second)
        self.assertNotIn('ending', first_batch)
        self.assertNotIn('end_time', second['ending'])
        self.assertEqual(task['music']['predicted_bpm'], 120)
        self.assertEqual(task['clip_windows'][0]['sections'][0]['predicted_label'], 'chorus')
        system = calls[-1].args[1]
        batch = json.loads(calls[-1].args[2][-1][1])
        self.assertIn('finished English H3 camera prose', system)
        self.assertIn(whole_song.CAST_CONTINUITY, system)
        self.assertEqual(json.loads(prefix[-1][1])['outline_notes'],
                         ['第一人稱迎擊留到第 8 段；甩外套母題在第 9 段回收。'])
        self.assertEqual(calls[1].args[2][:-1], calls[2].args[2][:-1])
        self.assertEqual(batch['required_clip_indices'], [8, 9])
        self.assertEqual(batch['incoming_handoff'], 'Position after slot 7.')
        prior, last_window = batch['clip_windows']
        self.assertEqual(last_window['srt'][0]['clip_start'], 0.25)
        self.assertEqual(last_window['predicted_downbeats_s'], [0])
        self.assertAlmostEqual(prior['ending']['settle_by'],
                               task['ending']['settle_by'] - 70, places=6)
        self.assertEqual(last_window['ending']['end_time'], 2.56)
        self.assertNotIn('shot number 1', json.dumps(batch))
        self.assertEqual(self.job['whole_song_progress']['completed'], 9)

        last = self.job['segments'][-1]
        last['handoff_overlap_frames'] = 5
        packed = server.local_prompt(self.cfg, req, last, self.images, True)
        self.assertIn('At 00:00.208,', packed)
        self.assertIn('0.458–2.408s: <Picture 2>', packed)
        self.assertIn('tracking <Picture 2>', packed)
        self.assertNotIn('最後一句', packed)
        self.assertNotIn('shot number 1,', packed)
        del last['handoff_overlap_frames']

        with mock.patch.object(server.threading, 'Thread'), mock.patch(
            'banana_mv.director35.preflight', side_effect=AssertionError('shot phase needs no 35B')
        ):
            approved = server.open_furnace(self.job['id'], self.job['plan_revision'])
        with ExitStack() as stack:
            for obj, name, value in [
                (server, 'valid_part', lambda p, *_: p.is_file()),
                (server, 'audio_window', lambda src, dest, *_: dest.write_bytes(b'audio')),
                (server, 'wait_generation', mock.Mock(return_value={})),
                (server, 'video_info', mock.Mock(return_value={})),
                (server.backend, 'comfy_download', lambda c, i, d: d.write_bytes(b'raw')),
                (server, 'trim_video', lambda s, d, *_, **kw: d.write_bytes(b'part')),
                (server, 'assemble', lambda p, s, d, *_: d.write_bytes(b'final')),
                (server, 'export_finished_video', mock.Mock()),
            ]:
                stack.enter_context(mock.patch.object(obj, name, value))
            server.worker(approved, self.cfg, self.images, self.root/'song.wav', self.root/'song.wav')
        self.assertEqual(approved['status'], 'done', approved.get('error'))
        self.assertEqual(self.model.call_count, 3)
        self.assertEqual(self.queue.call_count, 9)
        self.assertEqual(server.graph_options(req, 10, self.job['segments'][0])['director_mode'], 'dance')

    def test_full_director_requires_rewrite_and_reserves_long_35b_output(self):
        from banana_mv.director35 import options

        with self.assertRaisesRegex(ValueError, '自動導演'):
            server.start({'whole_song_director': True, 'director_engine': '35b', 'direct_script': True})
        cfg = options({'whole_song_director': True, 'director_engine': '35b',
                       'director35_context': 8192, 'director35_output': 2048,
                       'rewriter_thinking': True})
        self.assertEqual((cfg['ctx'], cfg['max_tokens'], cfg['reasoning_budget']), (32768, 16384, 4096))

    def test_35b_restarts_at_first_invalid_slot_and_keeps_the_outline(self):
        self.job['request'].update(whole_song_director=True, director_engine='35b',
                                  director_schema=whole_song.VERSION)
        self.job['segments'] = segments(39, 15)
        for seg in self.job['segments']:
            seg.update(song_seconds=39, segment_count=3)
        clips = [{'index': i, 'handoff': f'Position {i}',
                  'shots': [{'at': 0, 'mode': 'story', 'visual': f'Shot {i}.'}]}
                 for i in range(1, 4)]
        invalid = dict(clips[1], shots=[
            {'at': at, 'mode': 'story', 'visual': 'Absolute song time.'}
            for at in (15, 18, 21, 24, 27)
        ])
        self.model.side_effect = [
            {'beats': [{'index': i, 'event': f'Beat {i}'} for i in range(1, 4)]},
            {'clips': [clips[0], invalid, clips[2]]},
            {'clips': clips[1:]},
        ]
        worker_args = (self.job, self.cfg, self.images, self.root/'song.wav', self.root/'song.wav')
        with mock.patch.object(server, 'load_analysis', return_value={'pulse': None}), mock.patch.object(
            server, 'segment_evidence', return_value={}
        ):
            self.lock.acquire()
            server.worker(*worker_args)
            self.assertEqual(self.job['status'], 'error')
            self.assertIn('第 2 槽第 1 鏡起點無效', self.job['error'])
            self.assertEqual(self.job['whole_song_progress']['completed'], 1)
            self.assertFalse((self.work/'director_plan.json').exists())
            self.queue.assert_not_called()

            self.job = server.read_state(self.job['id'])
            self.job.update(status='running', resuming=True)
            self.job.pop('error', None)
            self.lock.acquire()
            server.worker(self.job, *worker_args[1:])

        self.assertEqual(self.job['status'], 'plan_ready', self.job.get('error'))
        self.assertEqual(self.model.call_count, 3)
        retry = json.loads(self.model.call_args_list[-1].args[2][-1][1])
        self.assertEqual([window['index'] for window in retry['clip_windows']], [2, 3])
        self.assertEqual(retry['incoming_handoff'], 'Position 1')
        self.assertIn('起點無效', retry['previous_validation_error'])
        self.assertIn('Shot 1.', self.job['segments'][0]['director_plan']['event'])
        self.assertTrue((self.work/'director_plan.json').is_file())
        self.queue.assert_not_called()

    def test_35b_retries_rough_outline_contract_before_writing_dual_director_slots(self):
        brief = '五位表演者互相搶唱、搶舞台、搶鏡頭，最後完成聯合演出。'
        req = {'whole_song_director': True, 'dual_director': True,
               'director_engine': '35b', 'prompt': brief}
        indices = list(range(1, 15))
        beats = [{'index': i, 'event': f'Performance beat {i}.'} for i in indices]
        clips = [{'index': i, 'handoff': f'Position {i}', 'shots': [
            {'at': 0, 'mode': 'dance', 'visual': f'Handheld shot {i}.'}]} for i in indices]
        failures = (
            ('missing_beats', {'setup': '共同設定及逐段劇情。'}, '頂層 beats 陣列'),
            ('extra_beats', {'beats': beats + [{'index': i, 'event': 'Extra beat.'}
                                             for i in range(15, 25)]}, '實收 24 槽'),
        )
        for label, malformed, validation_error in failures:
            with self.subTest(label=label):
                work = self.work / label
                work.mkdir()
                slots = segments(204.84, 15)
                for seg in slots:
                    seg.update(song_seconds=204.84, segment_count=14)
                runtime = object()
                cfg = dict(self.cfg, _director35_server=runtime)
                replies = [malformed, {'beats': beats}] + [
                    {'clips': clips[start:start + 3]} for start in range(0, 14, 3)]
                rewrite = mock.Mock(side_effect=[json.dumps(reply) for reply in replies])
                plan = whole_song.ensure_whole_song_plan(cfg, req, slots, self.images, work, rewrite)

                first, retry, *batches = rewrite.call_args_list
                self.assertEqual(first.args[1], retry.args[1])
                self.assertIn('本次只交 14 槽', first.args[1])
                first_task = json.loads(first.args[2][0][1])
                retry_task = json.loads(retry.args[2][0][1])
                self.assertEqual(first_task['brief'], brief)
                self.assertEqual(first_task['required_clip_indices'], indices)
                self.assertIn(validation_error, retry_task.pop('previous_validation_error'))
                self.assertEqual(retry_task, first_task)
                self.assertEqual(first.args[2][1:], retry.args[2][1:])
                self.assertTrue(all(call.args[0]['_director35_server'] is runtime
                                    for call in rewrite.call_args_list))
                self.assertEqual([json.loads(call.args[2][-1][1])['required_clip_indices']
                                  for call in batches], [[1, 2, 3], [4, 5, 6], [7, 8, 9],
                                                         [10, 11, 12], [13, 14]])
                self.assertEqual(len(plan['segments']), 14)
                self.assertEqual(len(list(work.glob('whole_song_outline*_raw.txt'))), 2)
                self.assertTrue((work / 'seg_14.json').is_file())

    def test_35b_repeated_invalid_outline_stops_before_any_shot(self):
        req = {'whole_song_director': True, 'dual_director': True, 'director_engine': '35b'}
        slots = segments(30, 15)
        for seg in slots:
            seg.update(song_seconds=30, segment_count=2)
        rewrite = mock.Mock(side_effect=[{'setup': 'Opening.'}, {'beats': []}])

        with self.assertRaisesRegex(whole_song.SceneStateError, '需要 2 個段落槽，實收 0 槽'):
            whole_song.ensure_whole_song_plan(self.cfg, req, slots, self.images, self.work, rewrite)

        self.assertEqual(rewrite.call_count, 2)
        self.assertFalse((self.work / 'outline.json').exists())
        self.assertFalse((self.work / 'whole_song_checkpoint.json').exists())

    def test_bonsai_tool_brief_reaches_outline_and_shot_writer(self):
        req = {'whole_song_director': True, 'director_engine': 'bonsai-27b', 'prompt': '搖滾樂團演出。'}
        slots = segments(30, 15)
        for seg in slots:
            seg.update(song_seconds=30, segment_count=2)
        cfg = dict(self.cfg, _director35_server=object())
        trace = {'trace': [{'tool': 'query_camera_style', 'args': {'style_name': 'live_assault'}}],
                 'director_note': 'LIVE ASSAULT 手持跟拍。'}
        beats = [{'index': i, 'event': f'Performance beat {i}.'} for i in (1, 2)]
        clips = [{'index': i, 'handoff': f'Position {i}', 'shots': [
            {'at': 0, 'mode': 'performance', 'visual': f'Handheld shot {i}.'}]} for i in (1, 2)]
        self.model.side_effect = [{'beats': beats}, {'clips': clips}]
        with mock.patch('banana_mv.director35.gather_agent_brief', return_value=trace) as brief:
            whole_song.ensure_whole_song_plan(cfg, req, slots, self.images, self.work, self.model)
        brief.assert_called_once()
        self.assertTrue(brief.call_args.kwargs['vision'])
        self.assertEqual(json.loads((self.work/'director_agent_log.json').read_text()), trace)
        outline, batch = self.model.call_args_list
        self.assertEqual(json.loads(outline.args[2][0][1])['director_agent_note'], trace['director_note'])
        self.assertEqual(json.loads(batch.args[2][-2][1])['director_agent_note'], trace['director_note'])

    def test_bonsai_retries_python_rejected_outline_three_times_then_accepts(self):
        req = {'whole_song_director': True, 'dual_director': True,
               'single_director_27b': True, 'director_engine': 'bonsai-27b',
               'prompt': 'Two performers exchange the lead.'}
        slots = segments(30, 15)
        for seg in slots:
            seg.update(song_seconds=30, segment_count=2)
        beats = [{'index': i, 'event': f'Beat {i}'} for i in (1, 2)]
        clips = [{'index': i, 'handoff': f'Position {i}', 'shots': [
            {'at': 0, 'mode': 'story', 'visual': f'Shot {i}.'}]} for i in (1, 2)]
        writer = mock.Mock(side_effect=[
            {'setup': 'Stable set.'},  # Missing beats.
            {'beats': [beats[0]]},    # Missing the second clip.
            {'beats': [beats[0], {'index': 1, 'event': 'Duplicate index'}]},
            {'beats': beats},
            {'clips': clips},
        ])
        plan = whole_song.ensure_whole_song_plan(
            self.cfg, req, slots, self.images, self.work, writer)
        self.assertEqual(len(plan['segments']), 2)
        self.assertEqual(writer.call_count, 5)
        outlines = writer.call_args_list[:4]
        for previous, current in zip(outlines, outlines[1:]):
            retry_task = json.loads(current.args[2][0][1])
            self.assertIn('previous_validation_error', retry_task)
            self.assertIn('repair_instruction', retry_task)
            self.assertEqual(retry_task['required_clip_indices'], [1, 2])
            self.assertEqual(current.args[2][1:], previous.args[2][1:])
        retry_log = json.loads((self.work/'whole_song_27b_retry_log.json').read_text())
        self.assertEqual([x['phase'] for x in retry_log['events']],
                         ['outline', 'outline', 'outline'])
        self.assertEqual([x['attempt'] for x in retry_log['events']], [1, 2, 3])
        self.assertTrue((self.work/'outline.json').is_file())
        self.assertTrue((self.work/'seg_02.json').is_file())

    def test_bonsai_python_slot_rejection_retries_only_unaccepted_shot(self):
        req = {'whole_song_director': True, 'dual_director': True,
               'single_director_27b': True, 'director_engine': 'bonsai-27b',
               'prompt': 'Two scenes and a hard cut.'}
        slots = segments(30, 15)
        for seg in slots:
            seg.update(song_seconds=30, segment_count=2)
        beats = [{'index': i, 'event': f'Beat {i}'} for i in (1, 2)]
        first = {'index': 1, 'handoff': 'Lead faces right', 'shots': [
            {'at': 0, 'mode': 'story', 'visual': 'Accepted first scene.'}]}
        bad = {'index': 2, 'handoff': 'Lead exits', 'shots': [
            {'at': 15, 'mode': 'story', 'visual': 'INVALID absolute time.'}]}
        repaired = {'index': 2, 'handoff': 'Lead exits', 'shots': [
            {'at': 0, 'mode': 'story', 'visual': 'Corrected second scene.'}]}
        seen = []

        def writer(cfg, system, parts, _call_id):
            if not seen:
                seen.append('outline')
                return {'beats': beats}
            task = json.loads(parts[-1][1])
            seen.append(task)
            if len(seen) == 2:
                self.assertEqual(task['required_clip_indices'], [1, 2])
                raw = json.dumps({'clips': [first, bad]})
                # Exercise the real streaming callback; Python must defer
                # its rejection until raw output has been persisted.
                cfg['_director35_draft_progress'](raw)
                return raw
            self.assertEqual(task['required_clip_indices'], [2])
            self.assertEqual(task['incoming_handoff'], 'Lead faces right')
            self.assertIn('第 2 槽第 1 鏡起點無效',
                          task['previous_validation_error'])
            self.assertIn('Do not rewrite accepted clips',
                          task['repair_instruction'])
            self.assertTrue((self.work/'seg_01.json').is_file())
            raw = json.dumps({'clips': [repaired]})
            cfg['_director35_draft_progress'](raw)
            return raw

        plan = whole_song.ensure_whole_song_plan(
            self.cfg, req, slots, self.images, self.work, writer)
        self.assertEqual(len(seen), 3)
        self.assertIn('Accepted first scene.', plan['segments'][0]['event'])
        self.assertIn('Corrected second scene.', plan['segments'][1]['event'])
        self.assertNotIn('INVALID', plan['segments'][1]['event'])
        self.assertEqual(json.loads((self.work/'seg_01.json').read_text())['index'], 1)
        logs = json.loads((self.work/'whole_song_27b_retry_log.json').read_text())
        self.assertEqual(len(logs['events']), 1)
        self.assertEqual(logs['events'][0]['next_pending_clip'], 2)
        self.assertEqual(logs['events'][0]['error_type'], 'SceneStateError')

    def test_bonsai_raises_after_three_failed_slot_retries_with_checkpoint(self):
        req = {'whole_song_director': True, 'dual_director': True,
               'single_director_27b': True, 'director_engine': 'bonsai-27b'}
        slots = segments(15, 15)
        for seg in slots:
            seg.update(song_seconds=15, segment_count=1)
        wrong = {'clips': [{'index': 1, 'handoff': 'Wrong time',
                            'shots': [{'at': 15, 'mode': 'story',
                                       'visual': 'Outside clip duration.'}]}]}
        writer = mock.Mock(side_effect=[
            {'beats': [{'index': 1, 'event': 'One event'}]},
            wrong, wrong, wrong, wrong,
        ])
        with self.assertRaisesRegex(whole_song.SceneStateError, '已重試 3 次'):
            whole_song.ensure_whole_song_plan(
                self.cfg, req, slots, self.images, self.work, writer)
        self.assertEqual(writer.call_count, 5)
        self.assertTrue((self.work/'whole_song_checkpoint.json').is_file())
        self.assertFalse((self.work/'seg_01.json').exists())
        self.assertFalse((self.work/'director_plan.json').exists())
        logs = json.loads((self.work/'whole_song_27b_retry_log.json').read_text())
        self.assertEqual(len(logs['events']), 3)
        self.assertEqual([e['attempt'] for e in logs['events']], [1, 2, 3])
        self.assertTrue(all('起點無效' in e['python_feedback']
                            for e in logs['events']))

    def test_bonsai_retries_temporary_transport_failure_and_preserves_outline(self):
        req = {'whole_song_director': True, 'dual_director': True,
               'single_director_27b': True, 'director_engine': 'bonsai-27b'}
        slots = segments(15, 15)
        for seg in slots:
            seg.update(song_seconds=15, segment_count=1)
        beats = [{'index': 1, 'event': 'Actor crosses the stage.'}]
        clips = {'clips': [{'index': 1, 'handoff': 'Facing left',
                            'shots': [{'at': 0, 'mode': 'story',
                                       'visual': 'Actor crosses the stage.'}]}]}
        writer = mock.Mock(side_effect=[
            {'beats': beats}, RuntimeError('SSE interrupted'), clips,
        ])
        plan = whole_song.ensure_whole_song_plan(
            self.cfg, req, slots, self.images, self.work, writer)
        self.assertEqual(len(plan['segments']), 1)
        self.assertEqual(writer.call_count, 3)
        task = json.loads(writer.call_args_list[2].args[2][-1][1])
        self.assertIn('SSE interrupted', task['previous_validation_error'])
        self.assertEqual(task['required_clip_indices'], [1])

    def test_35b_checkpoints_streamed_slots_before_completion_and_resumes(self):
        req = {'whole_song_director': True, 'director_engine': '35b'}
        slots = segments(204.84, 15)
        for seg in slots:
            seg.update(song_seconds=204.84, segment_count=14)
        beats = [{'index': i, 'event': f'Beat {i}'} for i in range(1, 15)]
        clips = [{'index': i, 'handoff': f'Position {i}',
                  'shots': [{'at': 0, 'mode': 'dance', 'visual': f'Handheld shot {i} with "}}],".'}]}
                 for i in range(1, 15)]
        checkpoint = self.work/'whole_song_checkpoint.json'
        prefix = []
        seen = []

        def rewrite(cfg, system, parts, call_id):
            if not seen:
                seen.append('outline')
                return {'beats': beats}
            payload = json.loads(parts[-1][1])
            numbers = [window['index'] for window in payload['clip_windows']]
            start = numbers[0]
            seen.append(numbers)
            saved = json.loads(checkpoint.read_text())
            self.assertEqual(len(saved['state']['beats']), 14)
            self.assertTrue((self.work/'outline.json').is_file())
            self.assertEqual(len(saved['state']['accepted']), start - 1)
            if start == 1:
                prefix.extend((system, parts[:-1]))
            self.assertEqual([system, parts[:-1]], prefix)
            if start > 1:
                self.assertEqual(payload['incoming_handoff'], f'Position {start - 1}')
            self.assertNotIn('Handheld shot', json.dumps(payload))
            draft = '{"clips":['
            for number in numbers:
                if number == 9 and start == 8:
                    cfg['_director35_draft_progress'](draft + ',{"index":9')
                    self.assertFalse((self.work/'seg_09.json').exists())
                    raise whole_song.DraftStreamInterrupted('生成額度已滿')
                if number > start:
                    draft += ', '
                clip = json.dumps(clips[number - 1])
                cfg['_director35_draft_progress'](draft + clip[:-1])
                self.assertFalse((self.work/f'seg_{number:02d}.json').exists())
                draft += clip
                cfg['_director35_draft_progress'](draft)
                self.assertEqual(json.loads((self.work/f'seg_{number:02d}.json').read_text())['index'], number)
                self.assertEqual(len(json.loads(checkpoint.read_text())['state']['accepted']), number)
                self.assertFalse((self.work/'director_plan.json').exists())
            return draft + ']}'

        self.model.side_effect = rewrite
        args = (self.cfg, req, slots, self.images, self.work, self.model)
        plan = whole_song.ensure_whole_song_plan(*args)
        self.assertEqual(len(plan['segments']), 14)
        self.assertEqual(seen, ['outline', list(range(1, 8)), list(range(8, 15)), list(range(9, 15))])
        self.assertIn('Handheld shot 7', plan['segments'][6]['event'])

    def test_35b_resumes_after_clean_eos_with_only_the_first_clip(self):
        req = {'whole_song_director': True, 'director_engine': '35b'}
        slots = segments(204.84, 15)
        for seg in slots:
            seg.update(song_seconds=204.84, segment_count=14)
        clips = [{'index': i, 'handoff': f'Position {i}',
                  'shots': [{'at': 0, 'mode': 'story', 'visual': f'Shot {i}.'}]}
                 for i in range(1, 15)]
        calls = []

        def rewrite(cfg, system, parts, call_id):
            payload = json.loads(parts[-1 if calls else 0][1])
            indices = [window['index'] for window in payload['clip_windows']]
            calls.append(indices)
            if len(calls) == 1:
                return {'beats': [{'index': i, 'event': f'Beat {i}'} for i in indices]}
            self.assertEqual(payload['required_clip_indices'], indices)
            if len(calls) == 2:
                draft = json.dumps({'clips': clips[:1]})
            elif len(calls) == 3:
                self.assertTrue((self.work/'seg_01.json').is_file())
                self.assertEqual(payload['incoming_handoff'], 'Position 1')
                self.assertIn('提早交稿', payload['previous_validation_error'])
                draft = json.dumps({'clips': clips[1:7]})
            else:
                self.assertEqual(payload['incoming_handoff'], 'Position 7')
                self.assertNotIn('previous_validation_error', payload)
                draft = json.dumps({'clips': clips[7:]})
            cfg['_director35_draft_progress'](draft)
            return draft

        plan = whole_song.ensure_whole_song_plan(self.cfg, req, slots, self.images, self.work, rewrite)
        self.assertEqual(len(plan['segments']), 14)
        self.assertEqual(calls, [list(range(1, 15)), list(range(1, 8)), list(range(2, 8)), list(range(8, 15))])

    def test_35b_recovers_last_clip_written_outside_the_array(self):
        clips = [{'index': i, 'handoff': f'Position {i}',
                  'shots': [{'at': 0, 'mode': 'story', 'visual': f'Shot {i}.'}]}
                 for i in (7, 8)]
        broken = json.dumps({'clips': clips[:1], **clips[1]}) + ']}'
        label = 'slots_07_08'
        (self.work/f'whole_song_{label}_12345678_raw.txt').write_text(broken, encoding='utf-8')
        with self.assertRaisesRegex(whole_song.SceneStateError, 'Extra data') as bad:
            whole_song.parse_object(broken)
        self.assertEqual(whole_song._recover_batch(self.work, label, str(bad.exception)), {'clips': clips})
        self.assertIsNone(whole_song._repair_batch_json(broken + ' trailing prose'))
        self.assertIsNone(whole_song._repair_batch_json(broken.replace('"index": 8', '"index": 9')))

    def test_fixed_slot_rejects_cut_at_real_song_end(self):
        shots = [{'at': at, 'mode': 'story', 'visual': 'Follow the actor.'} for at in (0, 2.560)]
        with self.assertRaisesRegex(ValueError, '第 9 槽第 2 鏡起點無效'):
            whole_song._shot_rows(shots, {}, 1, 2.560, '第 9 槽')

    def test_manual_bracketed_common_settings_apply_to_each_workflow_once(self):
        req = self.job['request']
        req.update(
            director_schema=whole_song.DIRECT_SCRIPT, direct_script=True,
            rewrite=False, story_plan=False, dynamic_cuts=False, plan_review=True,
            prompt=("【參考圖】\n@圖片1 是快遞員。\n@圖片2 是機車。\n"
                    "【59秒連續劇情與攝影機運動】\n【00:00–00:04｜最後一單！】\n快遞員開車。\n"
                    "【00:04–00:08.00｜抵達！】\n快遞員抵達。\n"
                    "【最終畫面原則】\nFPV 一鏡到底。"),
        )
        self.job['segments'] = segments(8, 4)
        self.plan()
        self.model.assert_not_called()
        for i, segment in enumerate(self.job['segments']):
            self.assertIn('FPV 一鏡到底。', segment['fixed_reference_settings'])
            self.assertNotIn('FPV 一鏡到底。', segment['director_plan']['event'])
            prompt = server.local_prompt(self.cfg, req, segment, ['actor.png', 'bike.png'], bool(i))
            self.assertEqual(prompt.count('FPV 一鏡到底。'), 1)
            self.assertIn(f'<Picture {i+1}> 是快遞員。', prompt)
            self.assertIn(f'<Picture {i+2}> 是機車。', prompt)
            self.assertNotIn('Singing shots use', prompt)
        self.assertIn('FPV 一鏡到底。', self.job['plan_preview_setup'])

    def test_manual_timeline_clips_crossing_cue_on_local_clock(self):
        req = self.job['request']
        req.update(
            director_schema=whole_song.DIRECT_SCRIPT, direct_script=True,
            rewrite=False, story_plan=False, dynamic_cuts=False, plan_review=True,
            prompt=("【00:00.00–00:06.98】\n攝影機沿車輪往前。\n"
                    "【00:06.98–00:13.00】\n機車繼續沿道路前進。\n"
                    "鏡頭倒飛進入市場。\n"),
        )
        self.job['segments'] = segments(13, 10)
        self.plan()
        first, second = self.job['segments']
        first_prompt = server.local_prompt(self.cfg, req, first, self.images, None)
        second_prompt = server.local_prompt(self.cfg, req, second, self.images, True)
        self.assertEqual(first_prompt.count('[Shot '), 1)
        self.assertIn('每個時間碼是目前鏡頭裡的動作提示', first_prompt)
        self.assertIn('6.980–10.000 秒\n機車繼續沿道路前進。', first_prompt)
        self.assertIn('0.000–3.000 秒\n鏡頭倒飛進入市場。', second_prompt)
        self.assertIn('[Shot 1] <Picture 1> 是上一段交接的起始畫面。', second_prompt)
        self.assertIn('攝影機倒飛時，載具仍照原稿沿自己的路線行駛。', second_prompt)
        self.assertNotIn('Phase inside chapter', first_prompt)
        self.assertNotIn('鏡頭倒飛進入市場。', first_prompt)
        self.model.assert_not_called()

    def test_manual_draft_slices_authored_times_without_9b(self):
        self.job['request'].update(
            director_schema=whole_song.DIRECT_SCRIPT, direct_script=True,
            rewrite=False, story_plan=False, audio_analysis=False, preview_zh=True,
            prompt=("01｜角色設定\n小語是 @圖片1。\n"
                    "CHAPTER 01｜00:00–00:08\n入園與戲水\n"
                    "00:00–00:04\n小語推開園門。\n"
                    "00:04–00:08\n小語滑入水池。\n"
                    "SEGMENT 02｜00:08–00:09\n道別\n"
                    "00:08–00:09\n小語向售票員揮手。\n"
                    "05｜剪輯設定\n維持原曲。\n最後畫面停留在笑容。"),
        )
        self.job['segments'] = segments(9, 4)
        self.plan()
        self.model.assert_not_called()
        opening, middle, ending = self.job['segments']
        prompt = server.local_prompt(self.cfg, self.job['request'], middle, self.images, True)
        self.assertIn('<Picture 2>', prompt)
        self.assertIn('小語滑入水池。', prompt)
        self.assertNotIn('小語向售票員揮手。', prompt)
        self.assertNotIn('小語滑入水池。', opening['director_plan']['event'])
        self.assertIn('小語向售票員揮手。', ending['director_plan']['event'])
        self.assertIn('最後畫面停留在笑容。', ending['director_plan']['event'])
        self.assertNotIn('最後畫面', self.job['plan_preview_setup'])
        self.assertIn('維持原曲。', self.job['plan_preview_setup'])
        self.model.assert_not_called()

    def test_rough_brief_rescues_inline_bindings_and_wires_loras_and_vocal_schedule(self):
        from banana_mv import director35
        req = self.job['request']
        req.update(
            whole_song_director=True, director_engine='35b',
            director_schema=whole_song.VERSION, director='auto',
            shared_setup='',
            prompt=('@圖片1＝S1＝蕉大師：光頭、黑金搖滾服。\n'
                    '@圖片2＝S2＝蕉彌：金色長捲髮。\n'
                    '兩人爭奪舞台主角，最後聯合演出。'),
            action_loras={
                'dance': {'enabled': True, 'strength': 0.7},
                'beat_sync': {'enabled': True, 'strength': 1.0},
                'choreography': {'enabled': True, 'strength': 0.4},
            },
            srt_cues=[{'start': 6.2, 'end': 8.8, 'text': '[S1] 開場第一句'}],
            lyrics_reference_version=2,
        )
        self.cfg['director35'] = director35.options(req)
        self.job.update(duration=10.0, segments=segments(10.0, 10))
        for seg in self.job['segments']:
            seg.update(song_seconds=10.0, segment_count=1)
        self.model.side_effect = [
            {'setup': 'S1 = <Picture 2> 竄改測試',
             'beats': [{'index': 1, 'activity': 'dance', 'style': 'krump shuffle',
                        'scene': '暗場頂光', 'cast': 'S1, S2',
                        'event': '0-6.2s 蓄力，6.2s S1（蕉彌）爆發開唱，S2 滑步切入。'}],
             'notebook': '前景遮擋切鏡。'},
            {'clips': [{'index': 1, 'handoff': 'S1 center, S2 right.',
                        'shots': [{'at': 0, 'mode': 'dance', 'picture_bindings': 'S1',
                                   'visual': '100mm macro on S1 beads, quiet mouth.'},
                                  {'at': 6.2, 'mode': 'dance', 'picture_bindings': 'S1, S2',
                                   'visual': '24mm low wide as S1 drops vocal and S2 shuffles in.'}]}]},
        ]
        with mock.patch.object(server, 'load_analysis', return_value={'pulse': None}), \
                mock.patch.object(server, 'segment_evidence', return_value={'relative_energy': 'high'}):
            # Model's conflicting setup binding attempt is rejected by Python's rescued bindings!
            self.lock.acquire()
            server.worker(self.job, self.cfg, self.images, self.root/'song.wav', self.root/'song.wav')
            self.assertEqual(self.job['status'], 'error')
            self.assertIn('圖片綁定', self.job['error'])
        # Reset status and return valid outline setup (which Python drops in favor of rescued author bindings).
        self.job.update(status='running', error=None)
        (self.work / 'whole_song_checkpoint.json').unlink(missing_ok=True)
        self.model.reset_mock()
        self.model.side_effect = [
            {'setup': '',
             'beats': [{'index': 1, 'activity': 'dance', 'style': 'krump shuffle',
                        'scene': '暗場頂光', 'cast': 'S1, S2',
                        'event': '0-6.2s 蓄力，6.2s 蕉彌（S1）旁觀而 S1 爆發開唱。'}],
             'notebook': '前景遮擋切鏡。'},
            {'clips': [{'index': 1, 'handoff': 'S1 center, S2 right.',
                        'shots': [{'at': 0, 'mode': 'dance', 'picture_bindings': 'S1',
                                   'visual': '100mm macro on S1 beads, quiet mouth.'},
                                  {'at': 6.2, 'mode': 'dance', 'picture_bindings': 'S1, S2',
                                   'visual': '24mm low wide as S1 drops vocal and S2 shuffles in.'}]}]},
        ]
        with mock.patch.object(server, 'load_analysis', return_value={'pulse': None}), \
                mock.patch.object(server, 'segment_evidence', return_value={'relative_energy': 'high'}):
            self.plan()
        outline_call, slot_call = self.model.call_args_list
        outline_payload = json.loads(outline_call.args[2][0][1])
        self.assertIn('active_action_loras', outline_payload)
        self.assertTrue(any('Dance adapter is mounted' in h for h in outline_payload['active_action_loras']))
        self.assertIn('0.00-6.20s: [INSTRUMENTAL / NO LIP-SYNC]', outline_payload['window_vocal_schedule'][0]['schedule'])
        slot_payload = json.loads(slot_call.args[2][-1][1])
        self.assertIn('creative_library', slot_payload)
        self.assertIn('Dance adapter is mounted', slot_payload['creative_library'])
        self.assertIn('0.00-6.20s: [INSTRUMENTAL / NO LIP-SYNC]; 6.20-8.80s: [S1]',
                      slot_payload['clip_windows'][0]['vocal_schedule'])
        compiled = server.local_prompt(self.cfg, req, self.job['segments'][0], self.images, False)
        self.assertIn('<Subject 1> — S1 (蕉大師): <Picture 1>.', compiled)
        self.assertIn('<Subject 2> — S2 (蕉彌): <Picture 2>.', compiled)
