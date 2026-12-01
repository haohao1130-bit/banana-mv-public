"""Read-only dual-engine telemetry; tests need no model or GPU."""
import tempfile
import threading
import unittest
from unittest.mock import patch

from banana_mv import director_meter as meter, services
from banana_mv.live_progress import LiveProgress


class DirectorMeterTests(unittest.TestCase):
    def setUp(self):
        with meter._LOCK:
            meter._STATE.clear()
        self.addCleanup(self.reset)

    def reset(self):
        with meter._LOCK:
            meter._STATE.clear()

    def test_scoped_actual_call_and_live_progress(self):
        live = LiveProgress(clock=lambda: 1)
        live._set_connection('connected')
        req = {'dual_director': True, 'dual_director_version': 2}
        seg = {'index': 1, 'segment_count': 17, 'handoff_overlap_frames': 5,
               'director_plan': {'shots': [{}, {}]}}
        with tempfile.TemporaryDirectory() as tmp:
            cfg = dict(services.DEFAULTS, comfy_input_dir=tmp, free_after_rewrite=False)
            cfg = meter.clip_config(cfg, req, seg, ['a', 'b'], True)
            cfg = meter.with_context(cfg, guide_loaded=True, srt_cues=3, continuity_frames=5)
            cfg['_director9b_progress'] = lambda prompt: live.rewrite_snapshot(prompt, completed=True)
            def queue(config, graph):
                live.queued('movie', 'actual', graph)
                return 'actual'
            def wait(config, prompt):
                live.receive({'type': 'progress', 'data': {'prompt_id': 'actual', 'node': 'generate', 'value': 12, 'max': 8192}})
                status = meter.snapshot(live)
                self.assertEqual(status['stage'], 'writing')
                self.assertEqual(status['generated'], 12)
                self.assertEqual(status['continuity_frames'], 5)
                self.assertTrue(status['guide_loaded'])
                self.assertEqual(status['clip_index'], 1)
                self.assertEqual(status['image_count'], 0)
                live.receive({'type': 'executing', 'data': {'prompt_id': 'actual', 'node': None}})
                return {'outputs': {'result': {'text': ['raw']}}}
            with patch.object(services, 'queue_prompt', side_effect=queue), patch.object(services, 'wait_prompt', side_effect=wait):
                self.assertEqual(services.rewrite_local(cfg, 'guide', [('text', 'shot')], 'call'), 'raw')
            self.assertEqual(meter.snapshot()['stage'], 'checking')
            seg['writer_rejections'] = [{'kind': 'format'}]
            seg['lyric_reference_cleanup'] = {'removed_spans': 2}
            final = '[Shot 1] overlap\n[Shot 2] A\n[Shot 3] B'
            meter.finish_clip(cfg, seg, 'done', final)
            status = meter.snapshot(live)
            self.assertFalse(status['active'])
            self.assertEqual(status['written_shots'], 2)
            self.assertEqual(status['expected_shots'], 2)
            self.assertEqual(status['raw_chars'], 3)
            self.assertEqual(status['final_chars'], len(final))
            self.assertEqual(status['rejections'], 1)
            self.assertEqual(status['lyric_spans_removed'], 2)
            self.assertEqual(status['generated'], 12)
            self.assertEqual(status['generation_max'], 8192)
            self.assertNotIn('prompt_id', seg['director9b_telemetry'])
            self.assertEqual(seg['director9b_telemetry']['stage'], 'done')
            other = meter.clip_config(cfg, req, {'index': 2}, ['a'], None)
            meter.finish_clip(other, {'index': 2}, 'done', 'cached')
            self.assertEqual(meter.snapshot()['clip_index'], 1)

    def test_retries_errors_and_switching(self):
        cfg = meter.clip_config(services.DEFAULTS, {}, {'index': 0}, [], None)
        first = meter.begin(cfg, 'guide', [('text', 'x')], 'one')
        meter.finish_call(first, 'error')
        second = meter.begin(cfg, 'guide', [('text', 'x')], 'two')
        self.assertEqual(meter.snapshot()['attempt'], 2)
        meter.finish_call(first, 'done', 'stale')
        self.assertTrue(meter.snapshot()['active'])
        self.assertEqual(meter.current({'stage': 'done', 'started_at': 0}, meter.snapshot())['engine'], '9b')
        meter.finish_call(second, 'cancelled')
        meter.finish_clip(cfg, {}, 'cancelled')
        self.assertEqual(meter.snapshot()['stage'], 'cancelled')
        self.assertEqual(meter.current({'stage': 'prefill', 'active': True, 'started_at': 0}, meter.snapshot())['engine'], '35b')
        self.assertEqual(meter.current({}, {}) , {})

    def test_live_progress_never_leaks_other_prompt_or_sampler(self):
        live = LiveProgress()
        live._set_connection('connected')
        live.queued('movie', 'actual', {'gen': {'class_type': 'TextGenerate'}, 'h3': {'class_type': 'KSampler'}})
        live.receive({'type': 'progress', 'data': {'prompt_id': 'actual', 'node': 'gen', 'value': 10, 'max': 100}})
        self.assertEqual(live.rewrite_snapshot('actual')['value'], 10)
        self.assertIsNone(live.rewrite_snapshot('other'))
        live.receive({'type': 'progress', 'data': {'prompt_id': 'actual', 'node': 'h3', 'value': 2, 'max': 12}})
        self.assertIsNone(live.rewrite_snapshot('actual'))
        self.assertEqual(live.snapshot('movie')['node'], 'KSampler')
        self.assertEqual(live.rewrite_snapshot('actual', completed=True)['value'], 10)
        live.queued('movie', 'next', {'h3': {'class_type': 'KSampler'}})
        self.assertIsNone(live.rewrite_snapshot('actual', completed=True))

    def test_optional_legacy_metadata(self):
        cfg = meter.clip_config({}, {}, {}, [], None)
        call = meter.begin(cfg, 'guide', [], 'legacy')
        self.assertIsNone(meter.snapshot()['clip_index'])
        self.assertIsNone(meter.snapshot()['model'])
        meter.finish_call(call, 'done', 'raw')
        seg = {}
        meter.finish_clip(cfg, seg, 'done', 'final')
        self.assertEqual(seg['director9b_telemetry']['final_chars'], 5)

    def test_actual_rewriter_failure_keeps_error_visible(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = dict(services.DEFAULTS, comfy_input_dir=tmp)
            with patch.object(services, 'queue_prompt', side_effect=RuntimeError('rejected')):
                with self.assertRaisesRegex(RuntimeError, 'rejected'):
                    services.rewrite_local(cfg, 'guide', [('text', 'shot')], 'failure')
            self.assertEqual(meter.snapshot()['stage'], 'error')
            self.assertFalse(meter.snapshot()['active'])
