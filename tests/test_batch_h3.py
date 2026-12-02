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
                }]
            })
            with mock.patch.object(batch_h3.dual_director, 'native_segment', return_value='repaired 2') as mock_nat:
                report = batch_h3.scan_and_repair_whole_song({}, job, ['a.png'], work, lambda *_: scan_json)

            self.assertEqual(report['status'], 'repaired')
            self.assertEqual(report['repaired_clips'], [2])
            self.assertEqual(mock_nat.call_count, 1)
            self.assertEqual((work / '02_prompt_v1.txt').read_text(encoding='utf-8'), 'repaired 2')
            self.assertTrue((work / 'whole_song_scan_report.json').is_file())


if __name__ == '__main__':
    unittest.main()
