"""Authored cast bindings stay Python-owned; finished scripts skip the 35B outline."""
import unittest
from unittest import mock

from banana_mv import whole_song as w

SETUP = """BANANAMV｜《誰是主角》
<Picture 1>＝西索＝S1。
成年男性，妖艷、優雅。
<Picture 2>＝庫洛洛＝S2。
成年男性，冷靜、高傲。"""


class CastLockTests(unittest.TestCase):
    def test_binding_table_and_label_correction(self):
        names = w.cast_names(SETUP)
        self.assertEqual(names, {'S1': ['西索'], 'S2': ['庫洛洛']})
        self.assertEqual(w.cast_bindings(SETUP), ['<Picture 1> = 西索 = S1', '<Picture 2> = 庫洛洛 = S2'])
        self.assertEqual(w.fix_cast_labels('庫洛洛（S1）冷笑，S1（庫洛洛）轉身，西索 (S2) 回頭。', names),
                         '庫洛洛（S2）冷笑，S2（庫洛洛）轉身，西索 (S1) 回頭。')

    def test_shot_level_script_bypasses_outline_but_rough_cue_does_not(self):
        shot = {'clip_windows': [{'source_notes': [{'title': 'ACT 01', 'actions': [
            '西索登場・妖艷的主角宣言', '━━━━━━', 'Cast: S1, S2.', 'Audio: S1 0.250–14.500s;',
            'otherwise follow Audio 1.', 'SHOT 01｜0.000–3.200s', 'S1 launches from front-left.']}]}]}
        self.assertEqual(w.authored_beats(shot), ['ACT 01；西索登場・妖艷的主角宣言；Cast: S1, S2.'])
        for line in ('SHOT 01 | 0.000-3.200s', 'Shot 1: 0.0–3.2s', 'SHOT 01 (0.000-3.500s): S1 glides.',
                     'SHOT 01 0.000–3.200s'):
            variant = {'clip_windows': [{'source_notes': [{'title': 'ACT 01', 'actions': [line]}]}]}
            self.assertEqual(w.authored_beats(variant), ['ACT 01'], line)
        cue = {'clip_windows': [{'source_notes': [{'title': 'ACT 01', 'actions': ['出拳逼近螢幕，硬切', '第3 shot 要更快']}]}]}
        self.assertIsNone(w.authored_beats(cue))


ENSEMBLE = """<Picture 1>＝蕉大師＝S1。
S2 = <Picture 2> = 小語
<Picture 3>＝蕉彌（拳擊手，不唱歌）
<Picture 4>、<Picture 5>＝拳王＝S3
<Picture 6> = 猴哥 = 裁判
<Picture 7>＝西索＝S4
<Picture 8>＝庫洛洛＝S5
<Picture 9>＝演唱會舞台"""


class EnsembleCastTests(unittest.TestCase):
    def test_five_singers_non_singing_cast_and_locations(self):
        names = w.cast_names(ENSEMBLE)
        self.assertEqual(names, {'S1': ['蕉大師'], 'S2': ['小語'], 'S3': ['拳王'], 'S4': ['西索'], 'S5': ['庫洛洛']})
        pictures = w.cast_pictures(ENSEMBLE)
        self.assertEqual(pictures['蕉彌'], '<Picture 3>')  # non-singer, parenthetical note stripped
        self.assertEqual(pictures['裁判'], '<Picture 6>')
        self.assertNotIn('拳王', pictures)  # two outfits: picture cannot be inferred
        self.assertEqual(len(w.cast_bindings(ENSEMBLE)), 8)  # every authored picture binding
        self.assertEqual(
            w.fix_cast_labels('庫洛洛（S4）踢向西索 (S5)；蕉彌（<Picture 6>）倒地；拳王（S1）大笑', names, pictures),
            '庫洛洛（S5）踢向西索 (S4)；蕉彌（<Picture 3>）倒地；拳王（S3）大笑')


class BindingFormatTests(unittest.TestCase):
    def test_user_formats_with_trailing_notes_and_colons(self):
        from banana_mv.core import map_image_mentions
        boxing = map_image_mentions('@圖片1 = 蕉大師 = S1，演唱會男主唱，外型與服裝依參考圖。\n'
                                    '@圖片3 = 蕉彌，拳擊手，全程不唱歌。\nS1+S2 = 蕉大師與小語合唱。', 9)
        self.assertEqual(w.cast_names(boxing), {'S1': ['蕉大師']})
        self.assertEqual(w.cast_pictures(boxing), {'蕉大師': '<Picture 1>', '蕉彌': '<Picture 3>'})
        colon = map_image_mentions('S1：@圖片1 蕉大師\nS2：@圖片2 小語\nLocation: main runway.', 9)
        self.assertEqual(w.cast_names(colon), {'S1': ['蕉大師'], 'S2': ['小語']})
        self.assertEqual(len(w.cast_bindings(colon)), 2)  # lines without a picture are not cast rows


class DirectorRouteTests(unittest.TestCase):
    def test_thinking_picks_the_engine_for_new_tasks(self):
        from banana_mv import server
        self.assertEqual(server.route_director({'director_engine': '35b'})['director_engine'], '9b')
        with mock.patch('banana_mv.director35.preflight'):
            self.assertEqual(server.route_director(
                {'director_engine': '35b', 'rewriter_thinking': True})['director_engine'], '35b')
        with mock.patch('banana_mv.director35.preflight', side_effect=ValueError('請先安裝 BANANA35B V2 及模型。')):
            routed = server.route_director({'director_engine': '35b', 'rewriter_thinking': True})
        self.assertEqual(routed['director_engine'], '9b')
        self.assertIn('35b_unavailable_9b', routed['director_route'])
        # Manual scripts and draft upgrades keep their own path.
        self.assertEqual(server.route_director({'director_engine': '35b', 'direct_script': True})['director_engine'], '35b')
        self.assertEqual(server.route_director({'director_engine': '35b', 'prompt_source_job': 'abc'})['director_engine'], '35b')


if __name__ == '__main__':
    unittest.main()
