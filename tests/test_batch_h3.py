import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from banana_mv import batch_h3


def _make_segments(count: int) -> list[dict]:
    return [
        {
            'index': i,
            'start': i * 10.0,
            'end': (i + 1) * 10.0,
            'seconds': 10.0,
            'director_plan': {'shots': [{'frame': 0, 'bindings': '', 'start': 0.0, 'end': 10.0, 'visual': f'Shot {i}'}]},
        }
        for i in range(count)
    ]


class BatchH3Tests(unittest.TestCase):
    def test_17_segments_6_batches_and_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            segments = _make_segments(17)
            job = {
                'id': 'job17',
                'request': {'mode': 'chain5', 'single_director_27b': True},
                'segments': segments,
            }
            calls = []

            def fake_native(req, seg, original, tail, cfg, rewrite, progress=None, cancelled=None):
                calls.append((seg['index'], tail))
                return f'H3 prompt {seg["index"]}'

            with mock.patch.object(batch_h3.dual_director, 'native_segment', side_effect=fake_native):
                deferred = batch_h3.prewrite_all_h3_prompts({}, job, ['a.png'], work, None)

            self.assertEqual(deferred, [])
            self.assertEqual(len(calls), 17)
            self.assertFalse(calls[0][1])
            self.assertTrue(all(tail for _, tail in calls[1:]))
            self.assertEqual(segments[0]['prompt_profile']['batch_index'], 0)
            self.assertEqual(segments[16]['prompt_profile']['batch_index'], 5)
            self.assertTrue((work / '16_prompt_v1.txt').is_file())

            # An older continuation may flag a saved prompt for refresh.
            job['resuming'] = True
            segments[16]['refresh_prompt'] = True
            calls.clear()
            with mock.patch.object(batch_h3.dual_director, 'native_segment', side_effect=fake_native):
                batch_h3.prewrite_all_h3_prompts({}, job, ['a.png'], work, None)
            self.assertEqual(calls, [])
            self.assertEqual(segments[16]['prompt'], 'H3 prompt 16')

            (work / '16_prompt_v1.txt').unlink()
            segments[16].pop('prompt')
            with mock.patch.object(batch_h3.dual_director, 'native_segment', side_effect=fake_native):
                batch_h3.prewrite_all_h3_prompts({}, job, ['a.png'], work, None)
            self.assertEqual([idx for idx, _ in calls], [16])

    def test_deferred_9b_fallback_on_27b_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            segments = _make_segments(3)
            job = {'id': 'job_fb', 'request': {'mode': 'chain5'}, 'segments': segments}

            def fake_native(req, seg, original, tail, cfg, rewrite, progress=None, cancelled=None):
                if seg['index'] == 1:
                    raise RuntimeError('27B timeout')
                return f'ok {seg["index"]}'

            with mock.patch.object(batch_h3.dual_director, 'native_segment', side_effect=fake_native):
                deferred = batch_h3.prewrite_all_h3_prompts({}, job, ['a.png'], work, None)

            self.assertEqual([s['index'] for s in deferred], [1])
            self.assertIn('27B timeout', segments[1]['_deferred_9b_reason'])

    def test_whole_song_scan_clean_and_targeted_repair(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            segments = _make_segments(4)
            for s in segments:
                s['prompt'] = f'original {s["index"]}'
                (work / f'{s["index"]:02d}_prompt_v1.txt').write_text(s['prompt'], encoding='utf-8')
            job = {'id': 'job_scan', 'request': {'mode': 'chain5'}, 'segments': segments}

            # Clean scan preserves creative prompts
            report = batch_h3.scan_and_repair_whole_song({}, job, ['a.png'], work, lambda *_: '{"issues": []}')
            self.assertEqual(report['status'], 'clean')
            self.assertEqual(report['repaired_clips'], [])
            self.assertEqual(segments[2]['prompt'], 'original 2')

            # Run a new scan so it does not resume the clean checkpoint.
            (work / "whole_song_scan_checkpoint.json").unlink()
            # Targeted repair fixes only flagged clip 2
            scan_json = json.dumps({
                'issues': [{
                    'clip_index': 2,
                    'reason': '<Picture 1> used as actor',
                    'fixed_facts': 'Use <Picture 2> for S1.',
                }, {
                    'clip_index': 2,
                    'reason': 'Subject 3 duplicated on second camera angle',
                    'fixed_facts': 'Camera follows the same existing Subject 3 in the right-front lane.',
                }]
            })
            scan_calls = iter([scan_json, scan_json, '{"issues": []}'])
            with mock.patch.object(batch_h3.dual_director, 'native_segment', return_value='repaired 2') as mock_nat:
                report = batch_h3.scan_and_repair_whole_song(
                    {}, job, ['a.png'], work, lambda *_: next(scan_calls))
                repair_seg = mock_nat.call_args.args[1]
                self.assertIn('Use <Picture 2>', repair_seg['director_plan']['repair_note'])
                self.assertIn('Subject 3 duplicated', repair_seg['director_plan']['repair_note'])
                self.assertEqual(repair_seg['prompt'], 'original 2')

            self.assertEqual(report['status'], 'repaired')
            self.assertEqual(report['repaired_clips'], [2])
            self.assertEqual(mock_nat.call_count, 1)
            self.assertEqual((work / '02_prompt_v1.txt').read_text(encoding='utf-8'), 'repaired 2')
            self.assertTrue((work / 'whole_song_scan_report.json').is_file())
            checkpoint = json.loads((work / 'whole_song_scan_checkpoint.json').read_text(encoding='utf-8'))
            self.assertTrue(checkpoint['repairs']['2']['verified'])

    def test_repair_does_not_adopt_unmodified_or_unverified_prompt(self):
        from banana_mv.scene_state import SceneStateError
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            segments = _make_segments(2)
            for seg in segments:
                seg['prompt'] = f'original {seg["index"]}'
                (work / f'{seg["index"]:02d}_prompt_v1.txt').write_text(
                    seg['prompt'], encoding='utf-8')
            job = {'id': 'repair_guard', 'request': {'mode': 'chain5'}, 'segments': segments}
            issue = json.dumps({'issues': [{
                'clip_index': 1, 'reason': 'Duplicated performer',
                'fixed_facts': 'One continuous Subject 3',
            }]})

            with mock.patch.object(batch_h3.dual_director, 'native_segment', return_value='original 1'):
                with self.assertRaisesRegex(SceneStateError, '完全相同'):
                    batch_h3.scan_and_repair_whole_song(
                        {}, job, ['a.png'], work, lambda *_: issue)
            self.assertEqual(segments[1]['prompt'], 'original 1')
            self.assertEqual((work / '01_prompt_v1.txt').read_text(encoding='utf-8'), 'original 1')

            (work / 'whole_song_scan_checkpoint.json').unlink()
            calls = iter([issue, issue, issue])
            with mock.patch.object(batch_h3.dual_director, 'native_segment', return_value='changed 1'):
                with self.assertRaisesRegex(SceneStateError, '仍有問題'):
                    batch_h3.scan_and_repair_whole_song(
                        {}, job, ['a.png'], work, lambda *_: next(calls))
            self.assertEqual(segments[1]['prompt'], 'original 1')
            self.assertEqual((work / '01_prompt_v1.txt').read_text(encoding='utf-8'), 'original 1')

    def test_scan_window_uses_actual_segment_duration(self):
        segments = _make_segments(1)
        segments[0].pop('end')
        segments[0]['prompt'] = 'test'
        scan = batch_h3._build_scan_prompt(segments)
        self.assertIn('0.00s - 10.00s', scan)


if __name__ == '__main__':
    unittest.main()
