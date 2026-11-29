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
        cue = {'clip_windows': [{'source_notes': [{'title': 'ACT 01', 'actions': ['出拳逼近螢幕，硬切']}]}]}
        self.assertIsNone(w.authored_beats(cue))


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
