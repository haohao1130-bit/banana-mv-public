"""CPU-only contract checks for the optional 35B transport."""
import unittest
import io
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from banana_mv import director35

class ImageStub:
    def convert(self,mode):
        assert mode=='RGB'
        return self
    def save(self,buf,format,quality):
        assert format=='JPEG'
        buf.write(b'image bytes')

class Director35Tests(unittest.TestCase):
    def test_old_projects_remain_9b(self):
        self.assertIsNone(director35.options({}))
        self.assertIsNone(director35.options({'director_engine':'9b'}))
    def test_default_mtp_and_experts(self):
        self.assertEqual(director35.options({'director_engine':'35b'}),
                         {'ctx':16384,'moe':30,'kv':'q8_0','mtp':True,'max_tokens':4096,'reasoning_budget':-1})
    def test_thinking_defaults_and_reserve(self):
        opts=director35.options({'director_engine':'35b','rewriter_thinking':True})
        self.assertEqual((opts['ctx'],opts['max_tokens'],opts['reasoning_budget']),(32768,16384,-1))
        base={'director_engine':'35b','rewriter_thinking':True,'director35_reasoning_budget':12288}
        self.assertEqual(director35.options(base)['reasoning_budget'],12288)
        with self.assertRaises(ValueError):
            director35.options({**base,'director35_output':8192})
        with self.assertRaises(ValueError):
            director35.options({**base,'director35_reasoning_budget':True})
        # Legacy saved jobs retain explicit settings.
        opts=director35.options({'director_engine':'35b','rewriter_thinking':True,
            'director35_context':16384,'director35_output':4096})
        self.assertEqual((opts['ctx'],opts['max_tokens']),(16384,4096))
    def test_invalid_options(self):
        for override in ({'director35_mtp':'false'},{'director35_cpu_moe':23},
                         {'director35_context':8192,'director35_output':8192},
                         {'director35_kv':'unsupported'}):
            with self.subTest(override=override),self.assertRaises(ValueError):
                director35.options({'director_engine':'35b',**override})
    def test_whole_song_reuses_process_without_vram_transition_gates(self):
        import threading
        from banana_mv import services

        req = {'director_engine': '35b', 'whole_song_director': True,
               'rewriter_thinking': True}
        cfg = {'director35': director35.options(req), 'rewriter': {'thinking': True},
               'comfy_url': 'http://127.0.0.1:8000'}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            proc = mock.Mock()
            proc.poll.return_value = None
            lab = SimpleNamespace(
                ROOT=root, MM='projector.gguf', STOP=threading.Event(), PROC=None,
                executable=mock.Mock(return_value=root/'llama-server.exe'),
                args_for=mock.Mock(return_value=['llama-server.exe', '--no-mmproj']),
                check_gguf=mock.Mock(), runtime_env=mock.Mock(return_value={}),
                gpu=mock.Mock(return_value={'free_mib': 10000}),
                port_in_use=mock.Mock(return_value=False),
                local_json=mock.Mock(return_value={'status': 'ok'}),
                save=lambda path, data: path.write_text(json.dumps(data, default=str), encoding='utf-8'),
            )

            def terminate():
                proc.poll.return_value = 0
                lab.PROC = None
                lab.gpu.return_value = {'free_mib': 8500}

            lab.stop_process = mock.Mock(side_effect=terminate)
            with mock.patch.object(director35, 'ROOT', root), \
                    mock.patch.object(director35, 'load', return_value=lab) as load, \
                    mock.patch.object(director35.sys, 'platform', 'win32'), \
                    mock.patch.object(services, 'PORT', 8193), \
                    mock.patch.object(services, 'comfy', return_value={'queue_running': [], 'queue_pending': []}), \
                    mock.patch.object(director35.subprocess, 'Popen', return_value=proc) as launch, \
                    mock.patch.object(director35, 'stream_call', return_value=('draft', {})) as stream:
                with director35.song_session(cfg) as scoped:
                    parts = [('image', ImageStub()), ('text', 'Shared')]
                    for label in ('outline', 'batch-a', 'batch-b'):
                        self.assertEqual(services.rewrite_local(scoped, 'System', parts, label), 'draft')
                    self.assertEqual(stream.call_count, 3)
                    self.assertTrue(all(call.args[0] is lab for call in stream.call_args_list))
                    load.assert_called_once()
                    launch.assert_called_once()
                    self.assertIn('--mmproj', launch.call_args.args[0])
                    self.assertNotIn('--cache-reuse', launch.call_args.args[0])
                    lab.stop_process.assert_not_called()
                lab.stop_process.assert_called_once()
                self.assertEqual(len(list((root/'runs').glob('*/formal.txt'))), 3)
                before, = list((root/'runs').glob('*/gpu_before.json'))
                after, = list((root/'runs').glob('*/gpu_after.json'))
                self.assertEqual(json.loads(before.read_text())['free_mib'], 10000)
                self.assertEqual(json.loads(after.read_text())['free_mib'], 8500)

    def test_exit_wait_checks_port_not_vram(self):
        lab = SimpleNamespace(gpu=mock.Mock(side_effect=AssertionError('VRAM not a gate')),
                              port_in_use=mock.Mock(return_value=False))
        director35._wait_for_port_release(lab, timeout=0)
        lab.gpu.assert_not_called()
        lab.port_in_use.return_value = True
        with self.assertRaisesRegex(RuntimeError, '8091'):
            director35._wait_for_port_release(lab, timeout=0)

    def test_transition_gpu_telemetry_is_best_effort(self):
        lab = SimpleNamespace(gpu=mock.Mock(side_effect=RuntimeError('nvidia-smi unavailable')),
                              save=mock.Mock())
        director35._record_gpu(lab, Path('unused.json'))
        lab.save.assert_not_called()

    def test_preserve_interleaved_picture_order(self):
        msg=director35.messages('system',[('text','<Picture 1>:'),('image',ImageStub()),
                                           ('text','<Picture 2>:'),('image',ImageStub()),
                                           ('text','current commission')])
        self.assertEqual(msg[0]['content'],'system')
        parts=msg[1]['content']
        self.assertEqual([p['type'] for p in parts],['text','image_url','text','image_url','text'])
        self.assertEqual(parts[0]['text'],'<Picture 1>:')
        self.assertEqual(parts[2]['text'],'<Picture 2>:')
        self.assertTrue(parts[1]['image_url']['url'].startswith('data:image/jpeg;base64,'))
        self.assertEqual(parts[-1]['text'],'current commission')
    def test_creative_benchmark_preserves_existing_system_contract(self):
        original = 'Existing H3 native contract and cast constraints'
        system = director35.creative_system(original)
        self.assertTrue(system.startswith(original + '\n\n'))
        self.assertIn('DANGEROUS CONTRACT V2', system)
        self.assertIn('120–160', system)
        self.assertIn('not a hard maximum', system)
        self.assertIn('Quiet drama', system)
        self.assertIn('repair scope', system)
        # Transport does not attach the creative guide to unrelated calls.
        self.assertEqual(director35.messages(original, [('text','repair')])[0]['content'], original)

    def test_text_only(self):
        msg=director35.messages('system',[('text','first'),('text','second')])
        self.assertEqual(msg[1]['content'],'first\nsecond')

    def test_truncated_thinking_draft_is_saved_but_not_accepted(self):
        requests=[]
        def open_request(req,timeout):
            requests.append(json.loads(req.data))
            event={'choices':[{'delta':{'reasoning_content':'analysis','content':'partial draft'},
                              'finish_reason':'length'}]}
            return io.BytesIO(('data: '+json.dumps(event)+'\n\ndata: [DONE]\n').encode())
        lab=SimpleNamespace(BASE='http://127.0.0.1:8091',
                            OPENER=SimpleNamespace(open=open_request),
                            STOP=SimpleNamespace(is_set=lambda:False),
                            save=lambda p,v:p.write_text(json.dumps(v),encoding='utf-8'))
        opts={'thinking':True,'vision':True,'max_tokens':16384,'reasoning_budget':12288,'seed':42}
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)
            out,metrics=director35.stream_call(lab,[],opts,path,0,{})
            self.assertEqual(out,'')
            self.assertEqual(metrics['finish_reason'],'length')
            self.assertEqual((path/'attempt1_formal.txt').read_text(encoding='utf-8'),'partial draft')
            self.assertEqual(requests[0]['reasoning_budget_tokens'],12288)
            self.assertIn('out of thinking budget',requests[0]['reasoning_budget_message'])
            self.assertTrue(requests[0]['cache_prompt'])
            with self.assertRaisesRegex(RuntimeError,'未完整交稿'):
                director35.stream_call(lab,[],opts,path,1,{})
            self.assertEqual(requests[1]['reasoning_budget_tokens'],0)
            self.assertNotIn('reasoning_budget_message',requests[1])
            self.assertFalse(requests[1]['chat_template_kwargs']['enable_thinking'])

    def test_stream_observer_receives_formal_text_before_length_exhaustion(self):
        observed = []
        requests = []
        events = [
            {'choices': [{'delta': {'reasoning_content': 'hidden reasoning'}}]},
            {'choices': [{'delta': {'content': '<think>inline'}}]},
            {'choices': [{'delta': {'content': '</think>{"clips":['}}]},
            {'choices': [{'delta': {'content': '{"index":1},'},
                          'finish_reason': 'length'}]},
        ]
        response = ''.join('data: ' + json.dumps(event) + '\n' for event in events)

        def open_request(req, timeout):
            requests.append(json.loads(req.data))
            return io.BytesIO(response.encode())

        lab = SimpleNamespace(BASE='http://127.0.0.1:8091',
                              OPENER=SimpleNamespace(open=open_request),
                              STOP=SimpleNamespace(is_set=lambda: False),
                              save=lambda path, data: path.write_text(json.dumps(data), encoding='utf-8'))
        opts = {'thinking': True, 'vision': True, 'ctx': 32768, 'max_tokens': 16384,
                'seed': 42, 'whole_song': True}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            with self.assertRaisesRegex(director35.DraftStreamInterrupted, '生成額度已滿'):
                director35.stream_call(lab, [], opts, path, 0, {}, on_draft=observed.append)
            self.assertEqual((path/'attempt1_formal.txt').read_text(encoding='utf-8'), observed[-1])
            metrics = json.loads((path/'attempt1_metrics.json').read_text())
        self.assertEqual(observed, ['{"clips":[', '{"clips":[{"index":1},'])
        self.assertEqual(metrics['finish_reason'], 'length')
        self.assertEqual(requests[0]['max_tokens'], 32704)
        self.assertTrue(requests[0]['stream'])

    def test_dashboard_uses_actual_stream_counters(self):
        with director35._STATS_LOCK:
            director35._STATS.clear()
        try:
            director35._stream_stats({'prompt_progress':{'total':1000,'processed':600,'cache':200,'time_ms':4000}},'prefill')
            state=director35.snapshot()
            self.assertEqual(state['prompt_processed'],600)
            self.assertEqual(state['prefill_tps'],100)
            self.assertNotIn('decode_tps',state)
            director35._stream_stats({'timings':{'prompt_n':800,'prompt_ms':8000,'prompt_per_second':100,
                'predicted_n':60,'predicted_ms':1000,'predicted_per_second':60,'draft_n':50,'draft_n_accepted':40}},'writing',8)
            state=director35.snapshot()
            self.assertEqual(state['decode_tps'],60)
            self.assertEqual(state['output_tokens'],60)
            self.assertEqual(state['mtp_accept_pct'],80)
            self.assertEqual(state['ttft_s'],8)
            director35._stream_stats({'timings':{'predicted_per_second':float('inf'),'predicted_ms':1000}},'writing')
            self.assertEqual(director35.snapshot()['decode_tps'],60)
        finally:
            with director35._STATS_LOCK:
                director35._STATS.clear()

if __name__=='__main__':
    unittest.main()


class IssueLogTests(unittest.TestCase):
    def test_record_issue_writes_file_and_index_only_on_the_5070_root(self):
        import json as _json
        import tempfile
        from pathlib import Path as _Path
        from unittest import mock as _mock
        from banana_mv import director35
        with tempfile.TemporaryDirectory() as tmp:
            missing = _Path(tmp) / 'absent'
            with _mock.patch.object(director35, 'ROOT', missing):
                self.assertIsNone(director35.record_issue('mv_worker', ValueError('x')))
            self.assertFalse(missing.exists())
            root = _Path(tmp)
            with _mock.patch.object(director35, 'ROOT', root):
                path = director35.record_issue('mv_worker', ValueError('第 2 槽起點無效'),
                                               job='abc123', stage='planning_story', segment=None)
            record = _json.loads(path.read_text(encoding='utf-8'))
            self.assertEqual(path.parent, root / 'runs' / 'issues')
            self.assertEqual(record['error'], '第 2 槽起點無效')
            self.assertEqual(record['error_type'], 'ValueError')
            self.assertNotIn('segment', record)
            line = _json.loads((root / 'runs' / 'issues.jsonl').read_text(encoding='utf-8'))
            self.assertEqual((line['job'], line['file']), ('abc123', path.name))


class WarmSessionTests(unittest.TestCase):
    def tearDown(self):
        director35.unload_warm()

    def test_warm_session_reuses_process_and_unloads_before_comfy_prompt(self):
        import threading
        from banana_mv import comfy as comfy_client, services

        req = {'director_engine': '35b', 'whole_song_director': True, 'rewriter_thinking': True}
        cfg = {'director35': director35.options(req), 'rewriter': {'thinking': True},
               'comfy_url': 'http://127.0.0.1:8000'}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            proc = mock.Mock()
            proc.poll.return_value = None
            lab = SimpleNamespace(
                ROOT=root, MM='projector.gguf', STOP=threading.Event(), PROC=None,
                executable=mock.Mock(return_value=root/'llama-server.exe'),
                args_for=mock.Mock(side_effect=lambda opts, exe: ['llama-server.exe', f"--moe={opts['moe']}", '--no-mmproj']),
                check_gguf=mock.Mock(), runtime_env=mock.Mock(return_value={}),
                gpu=mock.Mock(return_value={'free_mib': 10000}),
                port_in_use=mock.Mock(return_value=False),
                local_json=mock.Mock(return_value={'status': 'ok'}),
                save=lambda path, data: path.write_text(json.dumps(data, default=str), encoding='utf-8'),
            )

            def terminate():
                proc.poll.return_value = 0
                lab.PROC = None

            lab.stop_process = mock.Mock(side_effect=terminate)
            with mock.patch.object(director35, 'ROOT', root), \
                    mock.patch.object(director35, 'load', return_value=lab), \
                    mock.patch.object(director35.sys, 'platform', 'win32'), \
                    mock.patch.object(services, 'PORT', 8193), \
                    mock.patch.object(services, 'comfy', return_value={'queue_running': [], 'queue_pending': []}), \
                    mock.patch.object(director35.subprocess, 'Popen', return_value=proc) as launch, \
                    mock.patch.object(director35, 'stream_call', return_value=('draft', {})):
                # First review session stays warm after exit.
                with director35.warm_session(cfg, unload_on_success=False) as scoped:
                    self.assertEqual(services.rewrite_local(scoped, 'Sys', [('text', 'A')], 'job1'), 'draft')
                self.assertTrue(director35.warm_active())
                launch.assert_called_once()
                lab.stop_process.assert_not_called()

                # Second session reuses the warm server with 0 reloads.
                with director35.warm_session(cfg, unload_on_success=False) as scoped2:
                    self.assertEqual(services.rewrite_local(scoped2, 'Sys', [('text', 'B')], 'job2'), 'draft')
                launch.assert_called_once()
                lab.stop_process.assert_not_called()

                # Submitting any ComfyUI prompt automatically unloads the warm 35B server first.
                with mock.patch.object(comfy_client, 'comfy', return_value={'prompt_id': 'p-1'}):
                    self.assertEqual(comfy_client.queue_prompt(cfg, {'node': {}}), 'p-1')
                self.assertFalse(director35.warm_active())
                lab.stop_process.assert_called_once()

    def test_warm_session_restarts_cleanly_when_moe_changes(self):
        import threading
        from banana_mv import services

        cfg30 = {'director35': director35.options({'director_engine': '35b', 'rewriter_thinking': True, 'director35_cpu_moe': 30}),
                 'rewriter': {'thinking': True}, 'comfy_url': 'http://127.0.0.1:8000'}
        cfg32 = {'director35': director35.options({'director_engine': '35b', 'rewriter_thinking': True, 'director35_cpu_moe': 32}),
                 'rewriter': {'thinking': True}, 'comfy_url': 'http://127.0.0.1:8000'}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            procs = [mock.Mock(), mock.Mock()]
            for p in procs:
                p.poll.return_value = None
            idx = {'i': 0}

            def spawn(*args, **kwargs):
                p = procs[idx['i']]
                idx['i'] += 1
                return p

            lab = SimpleNamespace(
                ROOT=root, MM='projector.gguf', STOP=threading.Event(), PROC=None,
                executable=mock.Mock(return_value=root/'llama-server.exe'),
                args_for=mock.Mock(side_effect=lambda opts, exe: ['llama-server.exe', f"--moe={opts['moe']}", '--no-mmproj']),
                check_gguf=mock.Mock(), runtime_env=mock.Mock(return_value={}),
                gpu=mock.Mock(return_value={'free_mib': 10000}),
                port_in_use=mock.Mock(return_value=False),
                local_json=mock.Mock(return_value={'status': 'ok'}),
                save=lambda path, data: path.write_text(json.dumps(data, default=str), encoding='utf-8'),
            )

            def terminate():
                if lab.PROC is not None:
                    lab.PROC.poll.return_value = 0
                    lab.PROC = None

            lab.stop_process = mock.Mock(side_effect=terminate)
            with mock.patch.object(director35, 'ROOT', root), \
                    mock.patch.object(director35, 'load', return_value=lab), \
                    mock.patch.object(director35.sys, 'platform', 'win32'), \
                    mock.patch.object(services, 'PORT', 8193), \
                    mock.patch.object(services, 'comfy', return_value={'queue_running': [], 'queue_pending': []}), \
                    mock.patch.object(director35.subprocess, 'Popen', side_effect=spawn) as launch, \
                    mock.patch.object(director35, 'stream_call', return_value=('draft', {})):
                with director35.warm_session(cfg30, unload_on_success=False) as s1:
                    services.rewrite_local(s1, 'Sys', [('text', 'A')], 'j1')
                with director35.warm_session(cfg32, unload_on_success=True) as s2:
                    services.rewrite_local(s2, 'Sys', [('text', 'B')], 'j2')
                self.assertEqual(launch.call_count, 2)
                self.assertEqual(lab.stop_process.call_count, 2)
