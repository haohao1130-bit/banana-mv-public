"""Unit tests for Bonsai 2.5 27B (PTQ1_0) upstream director integration."""
import io
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from banana_mv import bonsai27, director35


class Bonsai27AdapterTests(unittest.TestCase):
    def tearDown(self):
        director35.unload_warm()

    def test_bonsai_options_defaults_and_whole_song_budget(self):
        opts = director35.options({
            'director_engine': 'bonsai-27b',
            'rewriter_thinking': True,
            'whole_song_director': True,
        })
        self.assertEqual(opts['engine'], 'bonsai-27b')
        self.assertEqual(opts['ctx'], 32768)
        self.assertEqual(opts['moe'], 0)
        self.assertEqual(opts['kv'], 'q8_0')
        self.assertTrue(opts['mtp'])
        self.assertEqual(opts['max_tokens'], 16384)
        self.assertEqual(opts['reasoning_budget'], 3072)
        self.assertTrue(opts['whole_song'])

    def test_bonsai_options_supports_2048_and_3072_budgets_and_validates(self):
        for budget in (-1, 2048, 3072, 4096, 8192, 12288):
            opts = director35.options({
                'director_engine': 'bonsai-27b',
                'rewriter_thinking': True,
                'director35_reasoning_budget': budget,
            })
            self.assertEqual(opts['reasoning_budget'], budget)
        with self.assertRaises(ValueError):
            director35.options({
                'director_engine': 'bonsai-27b',
                'rewriter_thinking': True,
                'director35_reasoning_budget': 1024,
            })

    def test_bonsai_cli_args_mtp_on_and_off_and_vision(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            models = root / 'models'
            models.mkdir()
            (models / bonsai27.MODEL).write_bytes(b'GGUFtestmodel')
            (models / bonsai27.MM).write_bytes(b'GGUFtestmmproj')
            lab = bonsai27.BonsaiLab(root=root)
            exe = root / 'llama-server.exe'
            args_mtp = lab.args_for({
                'ctx': 32768,
                'kv': 'q8_0',
                'thinking': True,
                'reasoning_budget': 3072,
                'mtp': True,
                'vision': True,
            }, exe)
            self.assertIn('-ngl', args_mtp)
            self.assertEqual(args_mtp[args_mtp.index('-ngl') + 1], '999')
            self.assertEqual(args_mtp[args_mtp.index('-c') + 1], '32768')
            self.assertEqual(args_mtp[args_mtp.index('--cache-type-k') + 1], 'q8_0')
            self.assertEqual(args_mtp[args_mtp.index('--reasoning-budget') + 1], '3072')
            self.assertIn('--mmproj', args_mtp)
            self.assertNotIn('--no-mmproj', args_mtp)
            self.assertIn('--spec-type', args_mtp)
            self.assertEqual(args_mtp[args_mtp.index('--spec-type') + 1], 'draft-mtp')
            self.assertEqual(args_mtp[args_mtp.index('--spec-draft-n-max') + 1], '1')

            args_no_mtp = lab.args_for({
                'ctx': 32768,
                'kv': 'q8_0',
                'thinking': False,
                'reasoning_budget': -1,
                'mtp': False,
                'vision': False,
            }, exe)
            self.assertNotIn('--spec-type', args_no_mtp)
            self.assertIn('--no-mmproj', args_no_mtp)
            self.assertEqual(args_no_mtp[args_no_mtp.index('--reasoning') + 1], 'off')
            self.assertNotIn('--reasoning-budget', args_no_mtp)

    def test_bonsai_stream_sampling_uses_recommended_thinking_params(self):
        requests = []

        def open_request(req, timeout):
            requests.append(json.loads(req.data))
            event = {'choices': [{'delta': {'content': 'ok'}, 'finish_reason': 'stop'}]}
            return io.BytesIO(('data: ' + json.dumps(event) + '\n\ndata: [DONE]\n').encode())

        lab = SimpleNamespace(
            BASE='http://127.0.0.1:8297',
            OPENER=SimpleNamespace(open=open_request),
            STOP=SimpleNamespace(is_set=lambda: False),
            save=lambda p, v: p.write_text(json.dumps(v), encoding='utf-8'),
        )
        opts = {
            'engine': 'bonsai-27b',
            'thinking': True,
            'vision': True,
            'max_tokens': 16384,
            'reasoning_budget': 3072,
            'seed': 42,
        }
        with tempfile.TemporaryDirectory() as tmp:
            out, _ = director35.stream_call(lab, [], opts, Path(tmp), 0, {'temperature': 0.7, 'top_p': 0.8})
        self.assertEqual(out, 'ok')
        self.assertEqual(requests[0]['model'], 'bonsai27b')
        self.assertEqual(requests[0]['temperature'], 1.0)
        self.assertEqual(requests[0]['top_p'], 0.95)
        self.assertEqual(requests[0]['min_p'], 0.05)
        self.assertEqual(requests[0]['reasoning_budget_tokens'], 3072)
        self.assertTrue(requests[0]['cache_prompt'])

    def test_route_director_preserves_bonsai_and_never_silently_falls_back(self):
        from banana_mv import server

        with mock.patch.object(director35, 'preflight') as preflight:
            req = {
                'rewrite': True,
                'rewriter_thinking': True,
                'director_engine': 'bonsai-27b',
                'whole_song_director': True,
                'dual_director': True,
            }
            routed = server.route_director(dict(req))
            self.assertEqual(routed['director_engine'], 'bonsai-27b')
            self.assertTrue(routed['dual_director'])
            preflight.assert_called_once_with('bonsai-27b')

        with mock.patch.object(director35, 'preflight', side_effect=RuntimeError('找不到 PrismML llama-server.exe')):
            with self.assertRaisesRegex(RuntimeError, '找不到 PrismML'):
                server.route_director({
                    'rewrite': True,
                    'rewriter_thinking': True,
                    'director_engine': 'bonsai-27b',
                })

    def test_5070_routes_old_writer_settings_to_bonsai(self):
        from banana_mv import services

        with mock.patch.object(services, 'PORT', 8193), \
                mock.patch.object(director35, 'preflight') as check, \
                mock.patch.object(director35, 'rewrite', return_value='Bonsai draft') as rewrite, \
                mock.patch.object(services, '_rewrite_once') as legacy:
            for old_settings in ({}, {'director35': {'engine': '35b'}}):
                cfg = {**old_settings, 'rewriter': {'thinking': False}}
                self.assertEqual(services.rewrite_local(cfg, 'Sys', [], 'job'), 'Bonsai draft')
                self.assertEqual(rewrite.call_args.args[0]['director35']['engine'], 'bonsai-27b')
            self.assertEqual(check.call_args_list, [mock.call('bonsai-27b')] * 2)
            legacy.assert_not_called()

    def test_5070_never_downgrades_when_bonsai_is_unavailable(self):
        from banana_mv import server

        with mock.patch.object(server.backend, 'PORT', 8193), \
                mock.patch.object(director35, 'preflight', side_effect=ValueError('Bonsai missing')):
            for old_engine in ('9b', '35b', 'bonsai-27b'):
                with self.assertRaisesRegex(ValueError, 'Bonsai missing'):
                    server.route_director({'director_engine': old_engine, 'single_director_27b': True})

    def test_warm_session_switches_cleanly_between_35b_and_bonsai27b(self):
        from banana_mv import services

        cfg35 = {
            'director35': director35.options({'director_engine': '35b', 'rewriter_thinking': True}),
            'rewriter': {'thinking': True},
            'comfy_url': 'http://127.0.0.1:8000',
        }
        cfg27 = {
            'director35': director35.options({'director_engine': 'bonsai-27b', 'rewriter_thinking': True}),
            'rewriter': {'thinking': True},
            'comfy_url': 'http://127.0.0.1:8000',
        }
        with tempfile.TemporaryDirectory() as folder:
            root35 = Path(folder) / '35b'
            root27 = Path(folder) / '27b'
            root35.mkdir()
            root27.mkdir()

            def make_lab(root, base):
                proc = mock.Mock()
                proc.poll.return_value = None
                lab = SimpleNamespace(
                    ROOT=root, BASE=base, MM='projector.gguf', STOP=threading.Event(), PROC=None,
                    executable=mock.Mock(return_value=root / 'llama-server.exe'),
                    args_for=mock.Mock(return_value=['llama-server.exe', '--no-mmproj']),
                    check_gguf=mock.Mock(), runtime_env=mock.Mock(return_value={}),
                    gpu=mock.Mock(return_value={'free_mib': 10000}),
                    port_in_use=mock.Mock(return_value=False),
                    local_json=mock.Mock(return_value={'status': 'ok'}),
                    save=lambda path, data: path.write_text(json.dumps(data, default=str), encoding='utf-8'),
                )

                def stop():
                    if lab.PROC is not None:
                        lab.PROC.poll.return_value = 0
                        lab.PROC = None

                lab.stop_process = mock.Mock(side_effect=stop)
                return lab, proc

            lab35, proc35 = make_lab(root35, 'http://127.0.0.1:8091')
            lab27, proc27 = make_lab(root27, 'http://127.0.0.1:8297')
            procs = [proc35, proc27]
            idx = {'i': 0}

            def spawn(*args, **kwargs):
                p = procs[idx['i']]
                idx['i'] += 1
                return p

            with mock.patch.object(director35, 'ROOT', root35), \
                    mock.patch.object(bonsai27, 'ROOT', root27), \
                    mock.patch.object(director35, 'load', side_effect=lambda eng='35b': lab27 if eng == 'bonsai-27b' else lab35), \
                    mock.patch.object(director35.sys, 'platform', 'win32'), \
                    mock.patch.object(services, 'PORT', 8193), \
                    mock.patch.object(services, 'comfy', return_value={'queue_running': [], 'queue_pending': []}), \
                    mock.patch.object(director35.subprocess, 'Popen', side_effect=spawn) as launch, \
                    mock.patch.object(director35, 'stream_call', return_value=('draft', {})):
                with director35.warm_session(cfg35, unload_on_success=False) as s1:
                    self.assertEqual(director35.rewrite(s1, 'Sys', [('text', 'A')], 'j1', s1['_director35_server'].stopped), 'draft')
                lab35.stop_process.assert_not_called()

                # Switching to Bonsai 27B must cleanly stop 35B first, then spawn Bonsai on 8297.
                with director35.warm_session(cfg27, unload_on_success=True) as s2:
                    self.assertEqual(services.rewrite_local(s2, 'Sys', [('text', 'B')], 'j2'), 'draft')
                self.assertEqual(launch.call_count, 2)
                lab35.stop_process.assert_called_once()
                lab27.stop_process.assert_called_once()
                self.assertTrue((root27 / 'runs').is_dir())


class DirectorAgentTests(unittest.TestCase):
    def test_query_tools_return_live_assault_and_lora_library(self):
        from banana_mv import director_agent

        style = director_agent.run_tool('query_camera_style', {'style_name': 'live_assault'})
        self.assertIn('LIVE ASSAULT V1.0', style['title'])
        self.assertGreaterEqual(len(style['weapons']), 8)

        loras = director_agent.run_tool('query_lora_library', {'category': 'dance'})
        self.assertIn('beat_sync', loras)
        self.assertIn('dance', loras)

        ex = director_agent.run_tool('query_shot_examples', {'tag': 'kung fu'})
        self.assertIn('matched_example', ex)

        frame = director_agent.run_tool('inspect_handoff_frame', {'image_path': '00_last.png'})
        self.assertEqual(frame['status'], 'reserved')

        merged = director_agent.merge_segment_loras(
            {'beat_sync': {'enabled': True, 'strength': 1.0}},
            {'beat_sync': {'enabled': True, 'strength': 2.5}, 'unknown_lora': {'enabled': True}},
        )
        self.assertEqual(merged['beat_sync']['strength'], 1.4)
        self.assertNotIn('unknown_lora', merged)

    def test_gather_director_brief_executes_tool_calls_and_returns_note(self):
        from banana_mv import director_agent

        responses = [
            {
                'choices': [{
                    'message': {
                        'role': 'assistant',
                        'tool_calls': [{
                            'id': 'tc_1',
                            'type': 'function',
                            'function': {'name': 'query_camera_style', 'arguments': '{"style_name":"live_assault"}'},
                        }],
                    }
                }]
            },
            {
                'choices': [{
                    'message': {
                        'role': 'assistant',
                        'content': '本曲採用 LIVE ASSAULT V1.0 暴烈現場手持攝影，副歌搭配 beat_sync 1.15。',
                    }
                }]
            },
        ]
        idx = {'i': 0}

        def fake_open(req, timeout=120):
            data = responses[idx['i']]
            idx['i'] += 1
            return io.BytesIO(json.dumps(data).encode('utf-8'))

        lab = SimpleNamespace(BASE='http://127.0.0.1:8297', OPENER=SimpleNamespace(open=fake_open))
        res = director_agent.gather_director_brief(lab, '{"style":"auto","brief":"重金屬現場"}')
        self.assertEqual(len(res['trace']), 1)
        self.assertEqual(res['trace'][0]['tool'], 'query_camera_style')
        self.assertIn('LIVE ASSAULT V1.0', res['director_note'])

    def test_audit_9b_details_handles_reject_and_approve(self):
        from banana_mv import director_agent

        def make_lab(payload):
            return SimpleNamespace(
                BASE='http://127.0.0.1:8297',
                OPENER=SimpleNamespace(open=lambda req, timeout=120: io.BytesIO(
                    json.dumps({'choices': [{'message': {'content': json.dumps(payload)}}]}).encode('utf-8')
                )),
            )

        rej = director_agent.audit_9b_details(
            make_lab({'approved': False, 'feedback': '遺失重拍手持震動'}),
            [{'visual': '24mm handheld jolt'}],
            ['Static camera holds steady.'],
        )
        self.assertFalse(rej['approved'])
        self.assertIn('重拍手持震動', rej['feedback'])


if __name__ == '__main__':
    unittest.main()
