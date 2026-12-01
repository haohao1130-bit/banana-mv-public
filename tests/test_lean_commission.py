"""精簡通告單：9B 只拿這段需要的事實；END_STATE 交接動作方向；通用換裝點；重寫有上限。"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import test_shoot_plan as fixtures
from test_unified_direction import timeline
from banana_mv import services, shoot_plan
from banana_mv.continuity import handoff_note, split_end_state, wardrobe_note
from banana_mv.scene_state import SceneStateError
from banana_mv.shoot_plan import ensure_shoot_plan, write_shoot_prompt

END = ('\nEND_STATE:\npose: <Subject 1> stands screen-left holding the shield\n'
       'motion: spinning clockwise as seen from the camera, fast, mid-turn\n'
       'camera: orbiting left to right\nmood: defiant')


def draft(i=1):
    return fixtures.native_prompt(i) + END


class ContinuityTests(unittest.TestCase):
    def test_end_state_is_cut_off_before_h3(self):
        body, state = split_end_state(draft())
        self.assertNotIn('END_STATE', body)
        self.assertIn('Detailed native camera prose.', body)
        self.assertIn('clockwise', state)
        self.assertEqual(split_end_state('no state here'), ('no state here', None))

    def test_handoff_locks_direction_unless_cut(self):
        note = handoff_note('motion: spinning clockwise')
        self.assertIn('CONTINUITY LOCK', note)
        self.assertIn('SAME', note)
        self.assertNotIn('CONTINUITY LOCK', handoff_note('motion: x', cut=True))
        self.assertEqual(handoff_note(None), '')

    def test_generic_wardrobe_change_points(self):
        script = '【換裝 0:20】S2 → 純白綁帶比基尼\n【換裝 01:05】S2 → 原本的白色洋裝（濕的）\n【換裝 30】S1 → 夏威夷衫'
        before = wardrobe_note(script, 25, 10)
        self.assertIn('S2: 純白綁帶比基尼', before)
        self.assertIn('OUTFIT CHANGE INSIDE THIS CLIP at 5.00s: S1 → 夏威夷衫', before)
        after = wardrobe_note(script, 70, 10)
        self.assertIn('S2: 原本的白色洋裝（濕的）', after)
        self.assertIn('S1: 夏威夷衫', after)
        self.assertEqual(wardrobe_note('沒有換裝', 0, 10), '')


class LeanWriterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.images, self.cfg, self.req = fixtures.ShootPlanTests().fixture(root)
        self.req['lean_commission'] = True
        plan = ensure_shoot_plan(self.cfg, self.req, timeline(), self.images, root, Mock(return_value=fixtures.allocation()))
        self.seg = dict(timeline()[1], director_plan=plan['segments'][1], fixed_reference_settings=plan['shared_setup'],
                        direction_ending_contract=plan['ending_contract'])

    def tearDown(self):
        self.tmp.cleanup()

    def test_commission_is_short_and_returns_end_state(self):
        writer = Mock(return_value=draft())
        prompt = write_shoot_prompt(self.cfg, self.req, self.seg, self.images, None, writer)
        text = writer.call_args.args[2][0][1]
        self.assertLess(len(text.split()), 450)
        self.assertIn('THIS CLIP', text)
        self.assertIn('CURRENT_COUNTER', text)
        self.assertIn('END_STATE:', text)
        self.assertIn('resolve_start_by=4s', text)
        self.assertIn('PYTHON FILLS IN LATER', text)
        self.assertIn('need no <Subject> entry', text)
        self.assertIn('never tag a silent actor', text)
        self.assertIn('never guess a species', text)   # 原創角色不准被 9B 改物種
        for hidden in ('PRIVATE_FULL_STORY', 'FUTURE_STORY_MARKER', 'Never turn the singer'):
            self.assertNotIn(hidden, text)
        self.assertNotIn('END_STATE', prompt)
        self.assertIn('clockwise', self.seg['end_state'])
        self.assertEqual(writer.call_count, 1)

    def test_role_codes_are_hidden_from_9b(self):
        self.seg['fixed_reference_settings'] = ('<Picture 1> = 男主角 = S1，唯一演唱者。\n<Picture 2> = 小語，不唱歌。\n'
                                                  '只有 S1 男主角依 SRT 自然對嘴。\nS1 = <Picture 1>')
        writer = Mock(return_value=draft())
        write_shoot_prompt(self.cfg, self.req, self.seg, self.images, None, writer)
        text = writer.call_args.args[2][0][1]
        self.assertIn('<Picture 1> = 男主角，唯一演唱者。', text)
        self.assertNotIn('= S1', text)
        self.assertIn('只有 男主角依 SRT', text)
        self.assertIn('S1 = <Picture 1>', text)  # 純對應表給 Python 用，不動

    def test_previous_end_state_reaches_next_clip(self):
        self.seg['previous_end_state'] = 'motion: spinning clockwise as seen from the camera'
        writer = Mock(return_value=draft())
        write_shoot_prompt(self.cfg, self.req, self.seg, self.images, Path(self.images[0]), writer)
        text = writer.call_args.args[2][0][1]
        self.assertIn('spinning clockwise', text)
        self.assertIn('CONTINUITY LOCK', text)
        self.assertIn("<Picture 1> is the previous clip's last frame", text)

    def test_bad_drafts_are_capped_and_retries_skip_thinking(self):
        cfg = dict(self.cfg, rewriter={'thinking': True, 'max_length': 16384})
        writer = Mock(return_value='')
        with self.assertRaises(SceneStateError):
            write_shoot_prompt(cfg, self.req, self.seg, self.images, None, writer)
        self.assertEqual(writer.call_count, 2)
        self.assertTrue(writer.call_args_list[0].args[0]['rewriter']['thinking'])
        self.assertFalse(writer.call_args_list[1].args[0]['rewriter']['thinking'])


class MotionFramesTests(LeanWriterTests):
    def frames(self):
        from PIL import Image
        paths = []
        for n in range(4):
            path = Path(self.tmp.name) / f'last5_{n + 2:02d}.png'
            Image.new('RGB', (64, 36), (n * 60, 0, 0)).save(path)
            paths.append(str(path))
        return paths

    def test_chain5_sends_all_five_frames_without_renumbering_references(self):
        self.req['mode'] = 'chain5'
        self.seg['motion_frames'] = self.frames()
        writer = Mock(return_value=draft())
        write_shoot_prompt(self.cfg, self.req, self.seg, self.images, Path(self.images[0]), writer)
        parts = writer.call_args.args[2]
        labels = [value for kind, value in parts if kind == 'text']
        images = [value for kind, value in parts if kind == 'image']
        self.assertEqual(len(images), 1 + len(self.images) + 4)          # F-4、參考圖、F-3…F-0
        self.assertEqual([l for l in labels if l.startswith('<Picture')], ['<Picture 1>:', '<Picture 2>:', '<Picture 3>:'])
        self.assertEqual([l for l in labels if l.startswith('Motion frame')],
                         ['Motion frame F-3:', 'Motion frame F-2:', 'Motion frame F-1:', 'Motion frame F-0 (final frame):'])
        self.assertTrue(any('MOTION FRAMES' in l for l in labels))
        self.assertIn('frame F-4', parts[0][1])
        self.assertEqual(self.seg['motion_frames_to_9b'], 4)

    def test_single_frame_modes_send_no_motion_frames(self):
        self.req['mode'] = 'chain'
        self.seg['motion_frames'] = self.frames()
        writer = Mock(return_value=draft())
        write_shoot_prompt(self.cfg, self.req, self.seg, self.images, Path(self.images[0]), writer)
        images = [value for kind, value in writer.call_args.args[2] if kind == 'image']
        self.assertEqual(len(images), 1 + len(self.images))
        self.assertEqual(self.seg['motion_frames_to_9b'], 0)


class EndStateNameTests(unittest.TestCase):
    def test_subject_labels_become_names(self):
        from banana_mv.continuity import name_subjects
        prompt = ('subject_definitions:\n<Subject 1> is the singer from <Picture 2>.\n'
                  '<Subject 3> is the mascot boxer from <Picture 4>.\n<Subject 6> is the ring.\nsummary: x')
        fixed = '<Picture 2> = 蕉大師。\n<Picture 4> = 蕉彌。'
        state = 'pose: <Subject 3> (蕉弥) stands in <Subject 6>; <Subject 1> sings on stage'
        self.assertEqual(name_subjects(state, prompt, fixed),
                         'pose: 蕉彌 stands in <Subject 6>; 蕉大師 sings on stage')


class OnScreenCastTests(unittest.TestCase):
    FIXED = '<Picture 2> = 男主角 = S1。\n<Picture 3> = 小語。\n<Picture 4> = 蕉彌，外型依參考圖。'

    def test_scene_pictures_are_never_withheld_as_absent_cast(self):
        from banana_mv.continuity import absent_pictures, cast_note
        fixed = ('■ 角色綁定\n<Picture 1> = 蕉彌，拳擊手。\n<Picture 2> = 猴哥，裁判。\n'
                 '■ 場景\n<Picture 3> = 演唱會舞台。\n<Picture 4> = 拳擊擂台。\n<Picture 5> = 頂樓，夜景。')
        event = '入鏡：蕉彌；猴哥不入鏡\n<Picture 4> 擂台側面中景，蕉彌舉拳。'
        self.assertEqual(absent_pictures(event, fixed), {2})
        self.assertNotIn('舞台', cast_note(event, fixed))
        self.assertNotIn('頂樓', cast_note(event, fixed))

    def test_absent_reference_is_named_and_mentions_count_as_present(self):
        from banana_mv.continuity import cast_note
        note = cast_note('入鏡：小語、男主角\n小語漂流。', self.FIXED)
        self.assertIn('ON-SCREEN IN THIS CLIP: 小語、男主角', note)
        self.assertIn('NOT IN THIS CLIP: 蕉彌 (<Picture 4>)', note)
        self.assertNotIn('NOT IN THIS CLIP', cast_note('入鏡：男主角、小語\n桌上的蕉彌公仔在前景。', self.FIXED))
        self.assertEqual(cast_note('沒有入鏡行', self.FIXED), '')

    def test_python_sliced_format_and_previous_handoff(self):
        from banana_mv.continuity import cast_note, onscreen_cast
        event = ('ALREADY ESTABLISHED; do not restage or repeat: 【交棒】蕉彌公仔還在桌上。\n'
                 'Current interval actions in original order:\n- 入鏡：小語、男主角\n- 小語漂流。')
        self.assertEqual(onscreen_cast(event), ['小語', '男主角'])
        self.assertIn('NOT IN THIS CLIP: 蕉彌 (<Picture 4>)', cast_note(event, self.FIXED))
        self.assertEqual(onscreen_cast('【入鏡】小語'), ['小語'])

    def test_real_four_legs_prompt_is_caught(self):
        from banana_mv.continuity import cast_errors
        bad = (Path(__file__).parent / 'fixtures' / 'four_legs_act02_prompt.txt').read_text(encoding='utf-8')
        errors = cast_errors(bad, '入鏡：小語、男主角', self.FIXED, tail=True)
        self.assertEqual(len(errors), 2)
        self.assertIn('<Picture 1> is the previous clip', errors[0])
        self.assertIn('蕉彌 (<Picture 4>) is not on screen', errors[1])
        good = bad.replace('<Subject 1> is the young man in <Picture 1>', '<Subject 1> is the young man in <Picture 2>')
        good = good.split('<Subject 2> is the small', 1)[0] + good.split('never at life size.\n', 1)[1]
        self.assertEqual(cast_errors(good, '入鏡：小語、男主角', self.FIXED, tail=True), [])

    def test_lean_writer_repairs_cast_errors(self):
        import test_shoot_plan as fixtures
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images, cfg, req = fixtures.ShootPlanTests().fixture(root)
            req['lean_commission'] = True
            plan = ensure_shoot_plan(cfg, req, timeline(), images, root, Mock(return_value=fixtures.allocation()))
            row = dict(plan['segments'][1], event='入鏡：歌手\n' + plan['segments'][1]['event'])
            seg = dict(timeline()[1], director_plan=row, direction_ending_contract=plan['ending_contract'],
                       fixed_reference_settings='<Picture 1> = 歌手。\n<Picture 2> = 英雄。')
            bad = ('subject_definitions:\n<Subject 1> is the hero in <Picture 2>.\nsummary:\nx\n'
                   + fixtures.native_prompt(1))
            writer = Mock(side_effect=[bad, fixtures.native_prompt(1)])
            write_shoot_prompt(cfg, req, seg, images, None, writer)
            text = writer.call_args_list[0].args[2][0][1]
            self.assertIn('NOT IN THIS CLIP: 英雄 (<Picture 2>)', text)
            parts = writer.call_args_list[0].args[2]
            labels = [value for kind, value in parts if kind == 'text']
            self.assertIn('<Picture 2>: not in this clip (image withheld; do not use it).', labels)
            self.assertEqual(sum(kind == 'image' for kind, _ in parts), 1)      # 只給歌手的圖
            self.assertEqual(seg['withheld_pictures'], [2])
            self.assertEqual(writer.call_count, 2)
            self.assertIn('英雄 (<Picture 2>) is not on screen', writer.call_args_list[1].args[2][-1][1])


class DegenerateDraftTests(unittest.TestCase):
    def test_runaway_repetition_and_missing_shots_are_caught(self):
        from banana_mv.shoot_plan import degenerate_draft
        good = 'detailed_description:\n[Shot 1] A punch lands.\n[Shot 2] At 00:03.000, the crowd roars.'
        self.assertIsNone(degenerate_draft(good))
        self.assertIn('ring steps', degenerate_draft('<Subject 7> is the ring with ' + 'ring steps, ' * 40))


class ThinkingSettingsTests(unittest.TestCase):
    def test_no_word_cap_and_qwen_thinking_sampling(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = services.load_config()
            cfg['comfy_input_dir'] = tmp
            cfg['rewriter'] = dict(cfg['rewriter'], thinking=True, max_length=16384)
            graph, _ = services.build_rewrite_graph(cfg, 'GUIDE', [('text', 'clip')], 'job')
            inputs = graph['generate']['inputs']
            self.assertNotIn('150 words', inputs['prompt'])
            self.assertEqual((inputs['sampling_mode.temperature'], inputs['sampling_mode.top_p'],
                              inputs['sampling_mode.presence_penalty']), (1.0, 0.95, 1.5))
            self.assertIn('never reopen a settled decision', inputs['prompt'])
            self.assertNotIn('think>', inputs['prompt'].split('<|im_end|>')[0])  # 9B 會照抄提示
            cfg['rewriter'] = dict(cfg['rewriter'], thinking=False)
            inputs = services.build_rewrite_graph(cfg, 'GUIDE', [('text', 'clip')], 'job')[0]['generate']['inputs']
            self.assertEqual((inputs['sampling_mode.temperature'], inputs['sampling_mode.top_p'],
                              inputs['sampling_mode.presence_penalty']), (0.7, 0.8, 1.5))  # 非思考也防跳針
            cfg['rewriter'] = dict(cfg['rewriter'], thinking=True, presence_penalty=0.5)
            inputs = services.build_rewrite_graph(cfg, 'GUIDE', [('text', 'clip')], 'job')[0]['generate']['inputs']
            self.assertEqual(inputs['sampling_mode.presence_penalty'], 0.5)      # config.json 自訂值優先


    def test_result_keeps_only_text_after_the_last_thinking_tag(self):
        # 實測 cf58d55cc03a：思考照抄「close </think>」，正式稿前面混進思考與兩份草稿。
        self.assertEqual(services._after_thinking('quoted close </think> draft\n</think>\n\nFINAL'), 'FINAL')
        self.assertEqual(services._after_thinking('FINAL'), 'FINAL')
        self.assertEqual(services._after_thinking('only thinking </think>  '), '')


class MultiCastLockAndRepairTests(unittest.TestCase):
    def test_role_first_bindings_and_roles_beyond_s8(self):
        from banana_mv.commission_guard import role_pictures
        from banana_mv.continuity import cast_references, reference_names
        from banana_mv.shoot_plan import fixed_settings_block

        fixed = ('<Picture 2>＝S1＝蕉大師\n'
                 '<Picture 3>＝S2＝小語\n'
                 '<Picture 4>＝S9＝神秘客（支援八人以上）\n'
                 '<Picture 5>＝演唱會舞台\n'
                 '電吉他屬於S1，S9 wears a cloak.')
        self.assertEqual(role_pictures(fixed), {
            'S1': '<Picture 2>', 'S2': '<Picture 3>', 'S9': '<Picture 4>'})
        self.assertEqual(reference_names(fixed), {
            2: '蕉大師', 3: '小語', 4: '神秘客', 5: '演唱會舞台'})
        self.assertEqual(cast_references(fixed), {
            2: '蕉大師', 3: '小語', 4: '神秘客'})
        shown = fixed_settings_block(fixed)
        self.assertIn('<Picture 2>＝蕉大師', shown)
        self.assertNotIn('＝S1', shown)
        self.assertIn('電吉他屬於蕉大師', shown)
        self.assertIn('神秘客 wears a cloak.', shown)

    def test_cross_character_swap_and_duplicate_picture_are_flagged(self):
        from banana_mv.continuity import cast_errors

        fixed = '<Picture 2>＝S1＝蕉大師\n<Picture 3>＝S2＝小語\n<Picture 4>＝S3＝蕉彌'
        swapped = ('subject_definitions:\n'
                   '<Subject 1> is 小語, female vocalist <Picture 2>.\n'
                   '<Subject 2> is 蕉大師, guitarist <Picture 3>.\n'
                   'summary:\nx\n')
        errs = cast_errors(swapped, '', fixed, tail=True)
        self.assertTrue(any('小語 belongs to <Picture 3>' in e for e in errs))
        self.assertTrue(any('蕉大師 belongs to <Picture 2>' in e for e in errs))

        duped = ('subject_definitions:\n'
                 '<Subject 1> is 蕉大師 <Picture 2>.\n'
                 '<Subject 2> is backup guitarist <Picture 2>.\n'
                 'summary:\nx\n')
        errs_dup = cast_errors(duped, '', fixed, tail=True)
        self.assertTrue(any('bound to both <Subject 1> and <Subject 2>' in e for e in errs_dup))

    def test_out_of_range_environment_picture_triggers_surgical_repair(self):
        import test_shoot_plan as fixtures
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images, cfg, req = fixtures.ShootPlanTests().fixture(root)
            req['lean_commission'] = True
            images = images[:4]
            plan = ensure_shoot_plan(cfg, req, timeline(), images, root, Mock(return_value=fixtures.allocation()))
            seg = dict(timeline()[0], director_plan=plan['segments'][0],
                       direction_ending_contract=plan['ending_contract'],
                       fixed_reference_settings='<Picture 1>＝S1＝蕉大師\n<Picture 2>＝S2＝香客')
            bad_pic5 = ('subject_definitions:\n<Subject 5> is the roadside shrine <Picture 5>.\n'
                        'summary:\nx\ndetailed_description:\n' + fixtures.native_prompt(1) + END)
            good = fixtures.native_prompt(1) + END
            writer = Mock(side_effect=[bad_pic5, good])
            out = write_shoot_prompt(cfg, req, seg, images, None, writer)
            self.assertEqual(writer.call_count, 2)
            repair_prompt = writer.call_args_list[1].args[2][-1][1]
            self.assertIn('REPAIR THIS CLIP ONLY.', repair_prompt)
            self.assertIn('<Picture 5> does not exist', repair_prompt)
            self.assertNotIn('<Picture 5>', out)


if __name__ == '__main__':
    unittest.main()
