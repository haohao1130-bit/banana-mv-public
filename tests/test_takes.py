"""Batch retakes reuse prompts and preserve media/ledgers on failed generation."""
from contextlib import ExitStack
import copy
import json
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from banana_mv import server as app
from banana_mv import takes
from banana_mv import masters


class TakeTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.work=self.root/'abcdef123456';self.work.mkdir()
        (self.root/'input').mkdir();(self.work/'sources').mkdir()
        (self.work/'sources'/'image.png').write_bytes(b'image')
        (self.work/'sources'/'song.wav').write_bytes(b'original song')
        (self.work/'sources'/'vocal.wav').write_bytes(b'isolated vocal')
        self.cfg={'comfy_input_dir':str(self.root/'input')}
        self.job={'id':self.work.name,'status':'done','created':1,'seed':42,'size':[32,32],'output_size':[32,32],
            'duration':4,'images_comfy':['image.png'],'video':'old-video',
            'request':{'mode':'independent','sampling_steps':8,'director':'performance','intensity':'normal','motion_lora':False},
            'sources':{'images':['sources/image.png'],'song':'sources/song.wav','drive':'sources/vocal.wav'},
            'segments':[{'index':i,'start':i,'seconds':1,'frames':24,'model_frames':39,'status':'done','prompt':f'fixed story {i}'} for i in range(4)]}
        for i in range(4):
            (self.work/f'{i:02d}_part.mp4').write_bytes(f'old{i}'.encode())
            (self.work/f'{i:02d}_prompt.txt').write_text(f'fixed story {i}')
            (self.work/f'{i:02d}_scene_state.json').write_bytes(b'original planned scene state')
        (self.work/'final.mp4').write_bytes(b'old master')
        (self.work/'scene_state.json').write_bytes(b'original planned ledger')
        self.stack=ExitStack();self.addCleanup(self.stack.close)
        self.thread=Mock();self.assemble=Mock(side_effect=self.join)
        for owner,name,value in [(app,'RUNS',self.root),(app,'GPU_LOCK',threading.Lock()),(app,'CANCEL',set()),
            (app.backend,'DATA',self.root),(app.backend,'load_config',Mock(return_value=self.cfg)),
            (app.backend,'comfy',Mock(return_value={})),(app,'preflight',Mock()),
            (app,'valid_part',Mock(side_effect=lambda p,*a:p.is_file())),
            (app,'audio_window',Mock(side_effect=lambda s,d,*a:d.write_bytes(b'audio'))),
            (app.backend,'queue_prompt',Mock(side_effect=lambda *a:str(app.backend.queue_prompt.call_count))),
            (app,'wait_generation',Mock(return_value={'outputs':{'x':{'videos':[{'filename':'out.mp4'}]}}})),
            (app.backend,'comfy_download',Mock(side_effect=lambda c,i,d:d.write_bytes(b'new'))),
            (app,'trim_video',Mock(side_effect=lambda src,dst,*a:shutil.copyfile(src,dst))),
            (app,'last_frame',Mock(side_effect=lambda src,dst:dst.write_bytes(b'frame'))),
            (app,'assemble',self.assemble),(takes.threading,'Thread',self.thread),
            (app.backend,'rewrite_local',Mock(side_effect=AssertionError('must not rewrite story')))]:
            self.stack.enter_context(patch.object(owner,name,value))
        app.write_state(self.job)

    def join(self,parts,song,dest,*a):dest.write_bytes(b'|'.join(p.read_bytes() for p in parts))

    def run_background(self):
        call=self.thread.call_args
        call.kwargs['target'](*call.kwargs['args'])
        self.assertFalse(app.GPU_LOCK.locked())
        return app.read_state(self.job['id'])

    def choose_latest(self,job,indices):
        for i in indices:takes.select_take(job['id'],i,job['segments'][i]['takes'][-1]['id'])
        return app.read_state(job['id'])

    def finish(self,job):
        takes.condense(job['id'],job.get('selection_revision'))
        return self.run_background()

    def test_flat_versions_mix_choices_without_overwriting_earlier_media(self):
        (self.work/'00_raw.mp4').write_bytes(b'original raw')
        takes.retake(self.job['id'],[0,2]);job=self.run_background()
        self.assertFalse((self.work/'takes').exists())
        first=job['segments'][0]['takes'][-1]['id']
        self.assertEqual(takes.take_file(job,0,first,'part.mp4').name,'00_part_v2.mp4')
        self.assertEqual((self.work/'00_raw_v1.mp4').read_bytes(),b'original raw')
        self.assertEqual((self.work/'00_raw_v2.mp4').read_bytes(),b'new')
        job=self.choose_latest(job,[0,2])
        app.backend.comfy_download.side_effect=lambda c,i,d:d.write_bytes(b'third')
        takes.retake(job['id'],[0]);job=self.run_background()
        third=job['segments'][0]['takes'][-1]['id']
        self.assertEqual(takes.take_version(job,0,third),3)
        self.assertEqual((self.work/'00_part_v2.mp4').read_bytes(),b'new')
        self.assertEqual((self.work/'00_part_v3.mp4').read_bytes(),b'third')
        job=self.finish(job)
        self.assertEqual((self.work/'final.mp4').read_bytes(),b'new|old1|new|old3')
        job=takes.select_take(job['id'],0,third);job=self.finish(job)
        self.assertEqual((self.work/'final.mp4').read_bytes(),b'third|old1|new|old3')
        self.assertEqual(takes.preview(job,0,first),self.work/'00_raw_v2.mp4')
        self.assertEqual(takes.preview(job,0,'current'),self.work/'00_raw_v3.mp4')
        self.assertEqual(takes.preview_source(job,0,first)[1],'raw')

    def test_legacy_migration_does_not_pair_old_root_raw_with_adopted_retake(self):
        row=self.job['segments'][0]
        row['takes']=[{'id':'original','status':'ready','seed':42},
                      {'id':'abcdefabcdef','status':'ready','seed':43}]
        row['selected_take']='abcdefabcdef'
        for tid,content in [('original',b'old0'),('abcdefabcdef',b'new')]:
            directory=takes.take_dir(self.job,0,tid);directory.mkdir(parents=True)
            (directory/'part.mp4').write_bytes(content)
        (takes.take_dir(self.job,0,'abcdefabcdef')/'raw.mp4').write_bytes(b'new raw')
        (self.work/'00_raw.mp4').write_bytes(b'old raw')
        takes.archive_original(self.job,0)
        self.assertEqual((self.work/'00_raw_v1.mp4').read_bytes(),b'old raw')
        self.assertEqual((self.work/'00_raw_v2.mp4').read_bytes(),b'new raw')
        self.assertEqual(takes.take_source(self.job,0),self.work/'00_part_v2.mp4')
        self.assertEqual(takes.preview(self.job,0),self.work/'00_raw_v2.mp4')
        self.assertEqual(takes.preview(self.job,0,'original'),self.work/'00_raw_v1.mp4')
        self.assertTrue(takes.take_dir(self.job,0,'original').exists())

    def test_retakes_keep_saved_effects_stem_and_gain_on_new_master(self):
        fx=self.work/'sources/effects.wav';fx.write_bytes(b'sparse effects')
        self.job['sources']['effects']='sources/effects.wav'
        self.job['effects_mix']={'gain':.04,'coverage':.1}
        app.write_state(self.job)
        self.assemble.side_effect=lambda parts,song,dest,*args,**kwargs:dest.write_bytes(b'mixed master')
        takes.retake(self.job['id'],[1]);job=self.run_background()
        job=self.choose_latest(job,[1]);self.finish(job)
        self.assertEqual(self.assemble.call_args.kwargs['effects'],{'path':fx,'gain':.04})
        self.assertEqual(fx.read_bytes(),b'sparse effects')
        self.assertEqual((self.work/'sources/song.wav').read_bytes(),b'original song')

    def test_multi_select_only_renders_selected_and_assembles_once(self):
        result=takes.retake(self.job['id'],[2,1,2])
        self.assertEqual(result['retake']['indices'],[1,2])
        job=self.run_background()
        self.assertEqual(job['status'],'done');self.assertEqual(job['retake']['status'],'done')
        self.assertEqual(app.backend.queue_prompt.call_count,2);self.assemble.assert_not_called()
        self.assertEqual((self.work/'final.mp4').read_bytes(),b'old master')
        self.assertEqual(job['segments'][1]['selected_take'],'original')
        job=self.choose_latest(job,[1,2]);self.assemble.assert_not_called()
        job=self.finish(job);self.assemble.assert_called_once()
        self.assertEqual((self.work/'00_part.mp4').read_bytes(),b'old0')
        self.assertEqual((self.work/'03_part.mp4').read_bytes(),b'old3')
        self.assertEqual((self.work/'final.mp4').read_bytes(),b'old0|new|new|old3')
        self.assertEqual((self.work/'scene_state.json').read_bytes(),b'original planned ledger')
        for i in (1,2):
            seg=job['segments'][i];self.assertNotEqual(seg['render_seed'],42+i)
            self.assertEqual((takes.take_file(job,i,'original','part.mp4')).read_bytes(),f'old{i}'.encode())
            self.assertEqual((self.work/f'{i:02d}_scene_state.json').read_bytes(),b'original planned scene state')
        self.assertIn('&v=',job['video'])
        windows=app.audio_window.call_args_list
        self.assertEqual([c.args[0] for c in windows],[self.work/'sources/vocal.wav']*2)
        self.assertEqual([c.args[2] for c in windows],[1,2])
        for call in app.backend.queue_prompt.call_args_list:
            graph=call.args[1]
            self.assertEqual(graph['7']['inputs']['drive_audio'],['6',0])
            self.assertEqual(graph['7']['inputs']['audio_mode'],'lock_source')
            self.assertEqual(graph['7']['inputs']['audio_denoise_strength'],0)

    def test_failed_second_render_keeps_old_master_and_completed_candidate(self):
        app.wait_generation.side_effect=[{'outputs':{'x':{'videos':[{'filename':'out.mp4'}]}}},RuntimeError('GPU failed')]
        takes.retake(self.job['id'],[1,2]);job=self.run_background()
        self.assertEqual(job['retake']['status'],'error');self.assemble.assert_not_called()
        self.assertEqual(job['segments'][1]['takes'][-1]['status'],'ready')
        self.assertEqual(job['segments'][2]['takes'][-1]['status'],'error')
        self.assertEqual((self.work/'01_part.mp4').read_bytes(),b'old1')
        self.assertEqual((self.work/'final.mp4').read_bytes(),b'old master')
        candidate=job['segments'][1]['takes'][-1]['id']
        selected=takes.select_take(job['id'],1,candidate)
        self.assertEqual(selected['pending_takes'],{'1':candidate});self.assemble.assert_not_called()
        selected=self.finish(selected)
        self.assertEqual(selected['segments'][1]['selected_take'],candidate)
        self.assertEqual(app.backend.queue_prompt.call_count,2) # adoption needs no GPU render

    def test_failed_assembly_does_not_replace_current_clips(self):
        self.assemble.side_effect=RuntimeError('ffmpeg failed')
        takes.retake(self.job['id'],[1,2]);job=self.run_background()
        job=self.choose_latest(job,[1,2]);job=self.finish(job)
        self.assertEqual(job['retake']['status'],'error')
        self.assertEqual(len(job['pending_takes']),2)
        for i in range(4):self.assertEqual((self.work/f'{i:02d}_part.mp4').read_bytes(),f'old{i}'.encode())
        self.assertEqual((self.work/'final.mp4').read_bytes(),b'old master')

    def test_stop_discards_current_even_if_comfy_returns_video_and_skips_remaining(self):
        def stop(*a):
            app.CANCEL.add(self.job['id'])
            # The user pressed STOP while rendering: even a just-returned
            # video must not become a ready candidate or replace the old one.
            return {'outputs':{'x':{'videos':[{'filename':'out.mp4'}]}}}
        app.wait_generation.side_effect=stop
        takes.retake(self.job['id'],[1,2]);job=self.run_background()
        self.assertEqual(app.backend.queue_prompt.call_count,1)
        self.assertEqual(job['retake']['status'],'cancelled')
        self.assertEqual(job['segments'][1]['takes'][-1]['status'],'cancelled')
        self.assertEqual(job['segments'][2]['takes'][-1]['status'],'cancelled')
        self.assertEqual((self.work/'01_part.mp4').read_bytes(),b'old1')
        self.assertEqual((self.work/'final.mp4').read_bytes(),b'old master')

    def test_chain_selected_neighbors_use_new_previous_take(self):
        self.job['request']['mode']='chain';app.write_state(self.job)
        takes.retake(self.job['id'],[1,2]);job=self.run_background()
        sources=[c.args[0] for c in app.last_frame.call_args_list]
        self.assertEqual(sources[0],self.work/'00_part.mp4')
        first=job['segments'][1]['takes'][-1]['id']
        self.assertEqual(sources[1],takes.take_file(job,1,first,'part.mp4'))
        self.assertEqual(job['segments'][2]['takes'][-1]['previous_take'],first)
        self.assertEqual((self.work/'03_part.mp4').read_bytes(),b'old3')

    def test_legacy_render_settings_are_recovered_before_retaking(self):
        del self.job['request']['sampling_steps'];app.write_state(self.job)
        (self.work/'00_workflow_api.json').write_text(json.dumps({
            'schedule':{'class_type':'BasicScheduler','inputs':{'steps':6}},
            'attention':{'class_type':'ModelAttentionBackend','inputs':{}}}))
        takes.retake(self.job['id'],[1]);job=self.run_background()
        graph=app.backend.queue_prompt.call_args.args[1]
        self.assertEqual(graph['12']['inputs']['steps'],6)
        self.assertTrue(job['request']['kitchen_attention'])
        self.assertFalse(job['request']['sparse_attention'])

    def test_revert_original_reassembles_without_rewriting_or_sampling(self):
        takes.retake(self.job['id'],[1]);job=self.run_background()
        job=self.finish(self.choose_latest(job,[1]))
        job=takes.select_take(self.job['id'],1,'original')
        self.assertEqual(self.assemble.call_count,1)
        job=self.finish(job)
        self.assertEqual((self.work/'01_part.mp4').read_bytes(),b'old1')
        self.assertEqual(job['segments'][1]['render_seed'],43)
        self.assertEqual(app.backend.queue_prompt.call_count,1)
        self.assertEqual(self.assemble.call_count,2)
        app.backend.rewrite_local.assert_not_called()

    def test_explicit_rebuild_rewrites_current_commission_then_films_candidate(self):
        project=app.read_state(self.job['id'])
        project['request'].update({'director_schema':6,'rewrite':True})
        for seg in project['segments']:
            seg['director_plan']={'handoff_version':1,'mode':'performance','event':'CURRENT'}
        app.write_state(project)
        self.cfg['rewriter']={'model':'local-9b-test'}
        new='subject_definitions:\nS1 kept.\ndetailed_description:\n[Shot 1] Current event.'
        with patch.object(app,'local_prompt',return_value=new) as director:
            takes.retake(self.job['id'],[2],rebuild_prompt=True)
            result=self.run_background()
        director.assert_called_once()
        take=result['segments'][2]['takes'][-1]
        self.assertEqual(take['status'],'ready')
        self.assertEqual(take['prompt_source'],'fresh_9b_from_current_commission')
        self.assertEqual((self.work/'02_prompt_v2.txt').read_text(),new)
        self.assertEqual(result['segments'][2]['prompt'],'fixed story 2')
        self.assertEqual((self.work/'02_part.mp4').read_bytes(),b'old2')
        self.assertEqual((self.work/'final.mp4').read_bytes(),b'old master')
        self.assertEqual(app.backend.queue_prompt.call_count,1)

    def test_manual_text_retake_only_selected_clip_and_never_calls_9b(self):
        custom=('subject_definitions:\n<Subject 1> keeps the reference face.\n'
                'summary:\nA different camera angle.\nretention_analysis:\nKeep identity.\n'
                'detailed_description:\n[Shot 1] Film the current scene from the side.\n'
                'overall_soundscape:\nOriginal song.\nnon_diegetic_music:\nOriginal song.')
        result=takes.retake(self.job['id'],[1],prompts={'1':custom})
        self.assertEqual(result['retake']['indices'],[1])
        job=self.run_background()
        self.assertEqual(job['retake']['status'],'done')
        self.assertEqual(app.backend.queue_prompt.call_count,1)
        app.backend.rewrite_local.assert_not_called()
        self.assertEqual(job['segments'][1]['prompt'],'fixed story 1')
        self.assertEqual((self.work/'01_prompt.txt').read_text(),'fixed story 1')
        self.assertEqual((self.work/'final.mp4').read_bytes(),b'old master')
        take=job['segments'][1]['takes'][-1]
        self.assertEqual(take['prompt_source'],'manual_editor')
        self.assertEqual(takes.take_file(job,1,take['id'],'prompt.txt').read_text(),custom)
        self.assertEqual(app.backend.queue_prompt.call_args.args[1]['7']['inputs']['prompt'],custom)
        self.assertEqual((self.work/'00_part.mp4').read_bytes(),b'old0')
        self.assertEqual((self.work/'02_part.mp4').read_bytes(),b'old2')

    def test_unfinished_clip_manual_prompt_film_first_version_without_original(self):
        index=3
        original=app.read_state(self.job['id'])
        original['status']='error'
        original['segments'][index]['status']='waiting'
        original['segments'][index]['prompt']=''
        (self.work/'03_part.mp4').unlink()
        (self.work/'03_prompt.txt').unlink()
        app.write_state(original)
        prompt='subject_definitions:\nS1 stays on screen.\ndetailed_description:\n[Shot 1] S1 sings.'
        result=takes.retake(self.job['id'],[index],prompts={'3':prompt})
        self.assertEqual(result['retake']['indices'],[index])
        self.assertEqual(result['segments'][index]['status'],'waiting')
        output=self.run_background()
        seg=output['segments'][index]
        self.assertEqual(output['status'],'error','do not accidentally claim a complete movie')
        self.assertEqual(seg['status'],'done')
        self.assertEqual(seg['prompt'],prompt)
        self.assertEqual(len(seg['takes']),1,'no fictional original take')
        take=seg['takes'][0]
        self.assertEqual(take['version'],1)
        self.assertEqual(take['status'],'ready')
        self.assertTrue(take['first_render'])
        self.assertEqual(seg['selected_take'],take['id'])
        self.assertEqual(takes.take_source(output,index).read_bytes(),b'new')
        self.assertEqual((self.work/'03_prompt_v1.txt').read_text(encoding='utf-8'),prompt)
        self.assertEqual((self.work/'00_part.mp4').read_bytes(),b'old0')
        self.assertEqual((self.work/'final.mp4').read_bytes(),b'old master')
        app.backend.rewrite_local.assert_not_called()
        self.assertEqual(app.backend.queue_prompt.call_count,1)

    def test_manual_first_render_auto_continues_without_second_resume_click(self):
        index=2
        project=app.read_state(self.job['id'])
        project['status']='cancelled'
        project['segments'][index]['status']='waiting'
        project['segments'][index]['prompt']='STALE'
        project['segments'][index]['interrupted_render']=True
        (self.work/'02_part.mp4').unlink()
        app.write_state(project)
        fresh='subject_definitions:\nS1 original face.\ndetailed_description:\n[Shot 1] New action.'
        handoffs=[]
        def resume_in_same_worker(job,cfg,originals,song,drive):
            handoffs.append((job,cfg,originals,song,drive))
            self.assertTrue(app.GPU_LOCK.locked())
            self.assertEqual(job['segments'][index]['prompt'],fresh)
            self.assertEqual(job['segments'][index]['status'],'done')
            self.assertEqual(job['status'],'running')
            self.assertTrue(job['resuming'])
            self.assertEqual(job['retake']['status'],'done')
            self.assertEqual(job['retake']['auto_resume_status'],'running')
            self.assertNotIn('interrupted_render',job['segments'][index])
            app.GPU_LOCK.release()
        with patch.object(app,'worker',side_effect=resume_in_same_worker) as follow:
            result=takes.retake(self.job['id'],[index],prompts={str(index):fresh},auto_resume=True)
            self.assertEqual(result['retake']['auto_resume'],True)
            output=self.run_background()
            follow.assert_called_once()
        self.assertEqual(output['segments'][0]['status'],'done')
        self.assertEqual(output['segments'][1]['status'],'done')
        self.assertEqual(output['segments'][index]['selected_take'],output['segments'][index]['takes'][0]['id'])
        self.assertEqual((self.work/'01_part.mp4').read_bytes(),b'old1')
        self.assertEqual((self.work/'final.mp4').read_bytes(),b'old master')
        self.assertEqual(app.backend.queue_prompt.call_count,1,'only the replaced clip was filmed in this step')
        self.assertEqual(len(handoffs),1)

    def test_auto_continue_only_for_unfinished_first_render_with_previous_clips_done(self):
        with self.assertRaisesRegex(ValueError,'自動續跑只適用'):
            takes.retake(self.job['id'],[2],prompts={'2':'valid prompt'},auto_resume=True)
        self.assertFalse(app.GPU_LOCK.locked())
        project=app.read_state(self.job['id']);project['status']='cancelled'
        project['segments'][1]['status']='waiting'
        project['segments'][2]['status']='waiting'
        (self.work/'02_part.mp4').unlink()
        app.write_state(project)
        with self.assertRaisesRegex(ValueError,'自動續跑只適用'):
            takes.retake(self.job['id'],[2],prompts={'2':'valid prompt'},auto_resume=True)
        self.assertFalse(app.GPU_LOCK.locked())

    def test_auto_continue_does_not_start_if_first_render_fails(self):
        idx=3;project=app.read_state(self.job['id']);project['status']='cancelled'
        project['segments'][idx]['status']='waiting'
        (self.work/'03_part.mp4').unlink()
        app.write_state(project)
        app.wait_generation.side_effect=RuntimeError('H3 failed')
        with patch.object(app,'worker') as follow:
            takes.retake(self.job['id'],[idx],prompts={'3':'valid new prompt'},auto_resume=True)
            outcome=self.run_background()
            follow.assert_not_called()
        self.assertEqual(outcome['retake']['status'],'error')
        self.assertEqual(outcome['status'],'cancelled')
        self.assertNotEqual(outcome['segments'][idx]['status'],'done')

    def test_manual_prompt_keys_and_empty_content_are_rejected(self):
        for prompts in ({'2':'full prompt'},{'1':''},{'1':12},{'1':'x'*50001}):
            with self.subTest(prompts=list(prompts)),self.assertRaises(ValueError):
                takes.retake(self.job['id'],[1],prompts=prompts)
            self.assertFalse(app.GPU_LOCK.locked())
        app.backend.rewrite_local.assert_not_called()

    def test_invalid_indices_paths_and_busy_queue_do_not_change_project(self):
        for indices in ([],[True],[-1],[4],['1']):
            with self.subTest(indices=indices),self.assertRaises(ValueError):takes.retake(self.job['id'],indices)
            self.assertFalse(app.GPU_LOCK.locked())
        for index,take_id in ((-1,'original'),(1,'../part.mp4'),(1,'deadbeef0000')):
            with self.assertRaises(ValueError):takes.select_take(self.job['id'],index,take_id)
            self.assertFalse(app.GPU_LOCK.locked())
        app.backend.comfy.return_value={'queue_running':[{}]}
        with self.assertRaisesRegex(ValueError,'佇列'):takes.retake(self.job['id'],[1])
        self.assertEqual(app.read_state(self.job['id']),self.job)

    def test_partial_project_retakes_without_claiming_finished_master(self):
        self.job['status']='error';self.job['segments'][3]['status']='waiting'
        (self.work/'03_part.mp4').unlink();app.write_state(self.job)
        takes.retake(self.job['id'],[1]);job=self.run_background()
        self.assertEqual(job['status'],'error');self.assemble.assert_not_called()
        job=self.choose_latest(job,[1])
        with self.assertRaisesRegex(ValueError,'未完成'):takes.condense(job['id'])
        self.assertFalse(app.GPU_LOCK.locked())
        self.assertEqual((self.work/'final.mp4').read_bytes(),b'old master')

    def test_preview_uses_matching_raw_and_falls_back_for_legacy_silent_part(self):
        # Before RAW exists the old silent part remains viewable.
        source=takes.preview(self.job,1)
        self.assertEqual(source,self.work/'01_part.mp4')
        self.assertEqual(source.read_bytes(),b'old1')
        status=takes.describe(self.job)
        self.assertEqual(status['segments'][1]['preview_kind'],'part')
        self.assertEqual(status['segments'][1]['takes'][0]['preview_kind'],'part')
        raw=self.work/'01_raw.mp4'
        raw.write_bytes(b'original H3 audio and video')
        self.assertEqual(takes.preview(self.job,1),raw)
        status=takes.describe(self.job)
        self.assertEqual(status['segments'][1]['preview_kind'],'raw')
        self.assertEqual(status['segments'][1]['preview_filename'],'01_raw.mp4')
        self.assertEqual(status['segments'][1]['takes'][0]['preview_kind'],'raw')
        self.assertEqual(status['segments'][1]['takes'][0]['preview_filename'],'01_raw.mp4')
        self.assertEqual(takes.take_source(self.job,1),self.work/'01_part.mp4')
        app.audio_window.assert_not_called()
        self.assemble.assert_not_called()

    def configure_repair(self):
        guide=self.root/'guide.md';guide.write_text('NATIVE_GUIDE')
        self.cfg.update(guides={'ref':str(guide)},rewriter={'model':'9b'})

    def test_local_correction_only_changes_selected_prompt_and_revert_restores_it(self):
        self.configure_repair()
        with patch.object(takes,'repair_prompt',return_value='fixed story 1 with closer hands') as repair:
            takes.retake(self.job['id'],[1,2],{'1':'Only add a hand insert.','2':'  '})
            job=self.run_background()
        repair.assert_called_once()
        self.assertEqual(repair.call_args.args[3],'fixed story 1')
        self.assertEqual(job['segments'][1]['prompt'],'fixed story 1')
        self.assertEqual((self.work/'01_prompt.txt').read_text(),'fixed story 1')
        job=self.choose_latest(job,[1])
        takes.retake(self.job['id'],[1]);job=self.run_background()
        self.assertEqual(app.backend.queue_prompt.call_args.args[1]['7']['inputs']['prompt'],'fixed story 1 with closer hands')
        self.assemble.assert_not_called()
        job=self.finish(self.choose_latest(job,[1]))
        self.assertEqual(job['segments'][1]['prompt'],'fixed story 1 with closer hands')
        job=takes.select_take(self.job['id'],1,'original');job=self.finish(job)
        self.assertEqual(job['segments'][1]['prompt'],'fixed story 1')
        self.assertEqual((self.work/'01_prompt.txt').read_text(),'fixed story 1')

    def test_failed_local_rewrite_keeps_current_master_and_prompt(self):
        self.configure_repair()
        with patch.object(takes,'repair_prompt',side_effect=RuntimeError('9B failed')):
            takes.retake(self.job['id'],[1],{'1':'Stronger expression.'});job=self.run_background()
        app.backend.queue_prompt.assert_not_called()
        self.assertEqual(job['retake']['status'],'error')
        self.assertEqual((self.work/'01_prompt.txt').read_text(),'fixed story 1')
        self.assertEqual((self.work/'final.mp4').read_bytes(),b'old master')

    def test_master_versions_keep_first_second_and_reverted_complete_movies(self):
        takes.retake(self.job['id'],[1]);job=self.run_background()
        job=self.finish(self.choose_latest(job,[1]))
        self.assertEqual(job['current_master'],2)
        self.assertEqual((self.work/'final_v001.mp4').read_bytes(),b'old master')
        second=(self.work/'final_v002.mp4').read_bytes()
        self.assertEqual(second,(self.work/'final.mp4').read_bytes())
        job=takes.select_take(self.job['id'],1,'original');job=self.finish(job)
        self.assertEqual(job['current_master'],3)
        self.assertEqual((self.work/'final_v002.mp4').read_bytes(),second)
        self.assertEqual((self.work/'final_v003.mp4').read_bytes(),(self.work/'final.mp4').read_bytes())
        self.assertEqual(masters.source(job,self.work,'1'),self.work/'final_v001.mp4')
        described=takes.describe(job)
        self.assertEqual(described['final_video'],str(self.work/'final.mp4'))
        self.assertIn('version=1',described['final_versions'][0]['download'])
        for value in ('../final.mp4','0','999'):
            with self.assertRaises(ValueError):masters.source(job,self.work,value)

    def test_invalid_correction_payload_does_not_change_project(self):
        for notes in ([],{'2':'unselected'},{'1':123},{'1':'x'*3001}):
            with self.subTest(notes=str(notes)[:40]),self.assertRaises(ValueError):
                takes.retake(self.job['id'],[1],notes)
            self.assertFalse(app.GPU_LOCK.locked())
            self.assertEqual(app.read_state(self.job['id']),self.job)

    def test_repair_model_sees_only_current_prompt_notes_and_local_references(self):
        from PIL import Image
        self.configure_repair()
        image=self.root/'actual.png';Image.new('RGB',(8,8)).save(image)
        self.job['request']['prompt']='WHOLE_STORY_SECRET_FINAL_END'
        self.job['segments'][0]['shoot_setup']='FUTURE_SETUP_SECRET'
        dest=self.root/'repair';dest.mkdir()
        with patch.object(app.backend,'rewrite_local',return_value='<Picture 1> UPDATED_NATIVE <Audio 1>: fully_copy.') as model:
            result=takes.repair_prompt(self.cfg,self.job,self.job['segments'][0],'LOCAL_ORIGINAL','LOCAL_CORRECTION',[image],None,dest)
        text=model.call_args.args[1]+model.call_args.args[2][0][1]
        self.assertIn('LOCAL_ORIGINAL',text);self.assertIn('LOCAL_CORRECTION',text)
        self.assertNotIn('WHOLE_STORY_SECRET_FINAL_END',text);self.assertNotIn('FUTURE_SETUP_SECRET',text)
        self.assertIn('UPDATED_NATIVE',result)
        self.assertTrue((dest/'repair_raw.txt').is_file())

    def test_pending_choices_survive_new_batches_restart_and_cancel_back_to_current(self):
        takes.retake(self.job['id'],[1]);job=self.run_background()
        job=self.choose_latest(job,[1]);first=job['pending_takes']['1']
        takes.retake(self.job['id'],[2]);job=self.run_background()
        self.assertEqual(job['pending_takes'],{'1':first})
        job=self.choose_latest(job,[2]);self.assertEqual(len(job['pending_takes']),2)
        old_revision=job['selection_revision']
        job=takes.select_take(job['id'],1,'original')
        self.assertNotIn('1',job['pending_takes']);self.assertIn('2',job['pending_takes'])
        with self.assertRaisesRegex(ValueError,'更新'):takes.condense(job['id'],old_revision)
        self.assertFalse(app.GPU_LOCK.locked());self.assemble.assert_not_called()
        job=self.finish(app.read_state(job['id']))
        self.assertEqual(job['pending_takes'],{})
        self.assertEqual((self.work/'01_part.mp4').read_bytes(),b'old1')
        self.assertEqual(takes.take_source(job,2).read_bytes(),b'new')
        with self.assertRaisesRegex(ValueError,'先選擇'):takes.condense(job['id'])
        self.assertEqual(self.assemble.call_count,1)

    def test_failed_condense_can_retry_same_pending_choices_without_resampling(self):
        takes.retake(self.job['id'],[1,2]);job=self.run_background()
        job=self.choose_latest(job,[1,2]);pending=copy.deepcopy(job['pending_takes'])
        self.assemble.side_effect=RuntimeError('ffmpeg failed')
        failed=self.finish(job)
        self.assertEqual(failed['pending_takes'],pending)
        self.assertEqual((self.work/'final.mp4').read_bytes(),b'old master')
        self.assemble.side_effect=self.join
        finished=self.finish(failed)
        self.assertEqual(finished['pending_takes'],{})
        self.assertEqual(finished['current_master'],2)
        self.assertEqual(app.backend.queue_prompt.call_count,2)
        self.assertEqual((self.work/'final_v001.mp4').read_bytes(),b'old master')

    def test_chain_uses_saved_pending_previous_take_on_a_later_batch(self):
        self.job['request']['mode']='chain';app.write_state(self.job)
        takes.retake(self.job['id'],[1]);job=self.run_background()
        job=self.choose_latest(job,[1]);previous=job['pending_takes']['1']
        app.last_frame.reset_mock()
        takes.retake(self.job['id'],[2]);job=self.run_background()
        self.assertEqual(app.last_frame.call_args.args[0],takes.take_file(job,1,previous,'part.mp4'))
        self.assertEqual(job['segments'][2]['takes'][-1]['previous_take'],previous)
        self.assemble.assert_not_called()

    def test_condense_rejects_busy_and_missing_pending_candidate_without_touching_master(self):
        takes.retake(self.job['id'],[1]);job=self.run_background();job=self.choose_latest(job,[1])
        app.GPU_LOCK.acquire()
        with self.assertRaises(ValueError):takes.condense(job['id'])
        app.GPU_LOCK.release()
        takes.take_source(job,1,job['pending_takes']['1']).unlink()
        with self.assertRaises(ValueError):takes.condense(job['id'])
        self.assertFalse(app.GPU_LOCK.locked());self.assemble.assert_not_called()
        self.assertEqual((self.work/'final.mp4').read_bytes(),b'old master')



    def test_retake_uses_explicit_9b_previous_take_for_actual_h3_frame(self):
        self.job['request']['mode']='chain'
        app.write_state(self.job)
        takes.retake(self.job['id'],[1])
        job=self.run_background()
        parent=job['segments'][1]['takes'][-1]['id']
        app.last_frame.reset_mock()
        takes.retake(job['id'],[2],prompts={'2':'H3 draft from revised clip 2'},
                     previous_takes={'2':parent})
        job=self.run_background()
        child=job['segments'][2]['takes'][-1]
        self.assertEqual(child['previous_take'],parent)
        self.assertEqual(app.last_frame.call_args.args[0],
                         takes.take_file(job,1,parent,'part.mp4'))
        self.assertEqual(takes.existing_file(job,2,child['id'],'prompt.txt').read_text(),
                         'H3 draft from revised clip 2')
        self.assertEqual(takes.take_source(job,1).read_bytes(),b'old1')

    def test_branch_adopts_parent_lineage_that_was_used_to_generate_child(self):
        self.job['request']['mode']='chain'
        app.write_state(self.job)
        takes.retake(self.job['id'],[1])
        job=self.run_background()
        parent=job['segments'][1]['takes'][-1]['id']
        takes.retake(job['id'],[2],previous_takes={'2':parent})
        job=self.run_background()
        child=job['segments'][2]['takes'][-1]['id']
        takes.continue_from_take(job['id'],2,child,'only')
        job=self.run_background()
        self.assertEqual(job['segments'][1]['selected_take'],parent)
        self.assertEqual(job['segments'][2]['selected_take'],child)
        self.assertEqual((self.work/'final.mp4').read_bytes(),b'old0|new|new|old3')

    def test_condense_rejects_child_without_its_generated_parent_take(self):
        self.job['request']['mode']='chain'
        app.write_state(self.job)
        takes.retake(self.job['id'],[1])
        job=self.run_background()
        parent=job['segments'][1]['takes'][-1]['id']
        takes.retake(job['id'],[2],previous_takes={'2':parent})
        job=self.run_background()
        child=job['segments'][2]['takes'][-1]['id']
        takes.select_take(job['id'],2,child)
        job=app.read_state(job['id'])
        takes.condense(job['id'],job.get('selection_revision'))
        job=self.run_background()
        self.assertEqual(job['retake']['status'],'error')
        self.assertIn('Take',job['retake']['error'])
        self.assertEqual((self.work/'final.mp4').read_bytes(),b'old master')


    def test_emergency_select_v2_is_official_then_restarts_all_downstream_with_new_prompts(self):
        """The displayed clip 14 is index 1; its next index 2 represents 15."""
        self.job['request'].update(mode='chain', director_schema=6, rewrite=True)
        self.job['status']='cancelled'
        self.cfg['rewriter']={'model':'fake'}
        app.write_state(self.job)
        takes.retake(self.job['id'],[1])
        job=self.run_background()
        v2=job['segments'][1]['takes'][-1]['id']
        selected=takes.select_take(job['id'],1,v2)
        self.assertEqual(selected['segments'][1]['selected_take'],v2)
        self.assertEqual(selected['segments'][1]['pending_take'],v2)
        self.assertNotIn('1',selected.get('pending_takes',{}))
        self.assertEqual(selected['continuation_restart'],
                         {'index':1,'take':v2,'from_index':2,'rewrite_next_prompt':True})
        self.assertEqual(takes.take_source(selected,1).read_bytes(),b'new')
        app.last_frame.reset_mock()
        with patch.object(app,'local_prompt',
                          side_effect=lambda cfg,req,seg,originals,tail:
                          'NEW Python commission '+str(seg['index'])) as nine_b:
            takes.continue_from_take(job['id'],1,v2,'cascade')
            job=self.run_background()
        self.assertEqual(nine_b.call_count,2)
        self.assertEqual(job['status'],'done')
        self.assertNotIn('continuation_restart',job)
        self.assertEqual(job['segments'][2]['takes'][-1]['previous_take'],v2)
        self.assertEqual(app.last_frame.call_args_list[0].args[0],
                         takes.take_file(job,1,v2,'part.mp4'))
        self.assertEqual(takes.existing_file(
            job,2,job['segments'][2]['selected_take'],'prompt.txt'
        ).read_text(),'NEW Python commission 2')
        self.assertEqual((self.work/'final.mp4').read_bytes(),b'old0|new|new|new')
        self.assertEqual(takes.take_source(job,2).read_bytes(),b'new')
        self.assertTrue((self.work/'02_part_v1.mp4').is_file(),
                        'obsolete downstream source remains rollback-only')

    def test_stopped_5070_prompt_retake_adopts_and_continues_without_more_clicks(self):
        self.job['request'].update(mode='chain', director_schema=6, rewrite=True)
        self.job['status']='cancelled'
        self.cfg['rewriter']={'model':'fake'}
        app.write_state(self.job)
        takes.retake(self.job['id'],[1],prompts={'1':'edited shot'},adopt_continue=True)
        call=self.thread.call_args
        with patch.object(app,'local_prompt',
                          side_effect=lambda cfg,req,seg,originals,tail:'fresh '+str(seg['index'])):
            call.kwargs['target'](*call.kwargs['args'])
            job=app.read_state(self.job['id'])
            v2=job['segments'][1]['takes'][-1]['id']
            # Retake rendered, adopted, and the cascade from its tail is queued.
            self.assertEqual(job['segments'][1]['selected_take'],v2)
            self.assertEqual(job['status'],'retaking')
            self.assertEqual((job['retake']['branch']['index'],job['retake']['branch']['take'],
                              job['retake']['branch']['mode']),(1,v2,'cascade'))
            self.assertNotEqual(self.thread.call_args,call)
            job=self.run_background()
        self.assertEqual(job['status'],'done')
        self.assertEqual((self.work/'final.mp4').read_bytes(),b'old0|new|new|new')

    def test_adopt_continue_needs_a_stopped_5070_chain(self):
        self.job['request'].update(mode='chain', director_schema=6, rewrite=True)
        app.write_state(self.job)
        with self.assertRaisesRegex(ValueError,'已停爐'):
            takes.retake(self.job['id'],[1],adopt_continue=True)
        self.assertFalse(app.GPU_LOCK.locked())

    def test_failed_adoption_after_retake_is_reported_and_keeps_candidate(self):
        self.job['request'].update(mode='chain', director_schema=6, rewrite=True)
        self.job['status']='cancelled'
        app.write_state(self.job)
        takes.retake(self.job['id'],[1],prompts={'1':'edited shot'},adopt_continue=True)
        with patch.object(takes,'continue_from_take',side_effect=ValueError('ComfyUI 還有工作')):
            job=self.run_background()
        self.assertEqual(job['retake']['adopt_continue_status'],'error')
        self.assertIn('ComfyUI',job['retake']['adopt_continue_error'])
        self.assertEqual(job['segments'][1]['selected_take'],job['segments'][1]['takes'][-1]['id'])

    def upscale_clip_mocks(self, audio):
        from banana_mv import nv_upscale, core
        sizes={}
        def command(args):
            dest=Path(args[-1]);dest.write_bytes(b'2k clip')
            sizes[str(dest)]=sizes.get('encoded',(0,0)) if dest.name!='cropped.mp4' else (32,32)
            commands.append([str(a) for a in args])
        def encode(tool,source,target,size,cancelled):
            target.write_bytes(b'vsr');sizes[str(target)]=sizes['encoded']=size;return True
        commands=[]
        self.stack.enter_context(patch.object(nv_upscale,'executable',Mock(return_value='nvenc')))
        self.stack.enter_context(patch.object(nv_upscale,'encode',Mock(side_effect=encode)))
        self.stack.enter_context(patch.object(nv_upscale,'video_size',
                                              Mock(side_effect=lambda p:sizes.get(str(p),(32,32)))))
        self.stack.enter_context(patch.object(nv_upscale,'has_audio',Mock(return_value=audio)))
        self.stack.enter_context(patch.object(core,'command',Mock(side_effect=command)))
        self.stack.enter_context(patch.object(nv_upscale,'Thread',self.thread))
        self.stack.enter_context(patch.dict('os.environ',{'BANANA_FINISHED_VIDEOS':str(self.root/'videos')}))
        return commands

    def test_single_clip_2k_upscale_pairs_silent_mv_clip_with_its_song_window(self):
        from banana_mv import nv_upscale
        commands=self.upscale_clip_mocks(audio=False)
        started=nv_upscale.start_clip(app,self.job['id'],2,'original')
        self.assertEqual(started['clip_upscale']['status'],'running')
        job=self.run_background()
        self.assertEqual(job['clip_upscale']['status'],'done',job['clip_upscale'])
        row=job['segments'][2]['takes'][0]
        self.assertEqual(row['upscaled_2k']['file'],'02_2k_v1.mp4')
        self.assertEqual((self.work/'02_2k_v1.mp4').read_bytes(),b'2k clip')
        mux=commands[-1]
        self.assertIn(str(self.work/'sources'/'song.wav'),mux)
        self.assertEqual(mux[mux.index('-ss')+1],'2.000000000')
        self.assertTrue(Path(row['upscaled_2k']['output_video']).is_file())
        view=takes.describe(job)
        self.assertIn('/api/mv/clip-2k?',view['segments'][2]['takes'][0]['download_2k'])
        self.assertEqual(job['segments'][2]['selected_take'],'original','upscale never changes the cut')
        self.assertEqual((self.work/'final.mp4').read_bytes(),b'old master')

    def test_single_clip_2k_keeps_native_film_audio_and_refuses_busy_furnace(self):
        from banana_mv import nv_upscale
        commands=self.upscale_clip_mocks(audio=True)
        self.job['status']='running';app.write_state(self.job)
        with self.assertRaisesRegex(ValueError,'完成或停爐'):
            nv_upscale.start_clip(app,self.job['id'],1,'original')
        self.assertFalse(app.GPU_LOCK.locked())
        self.job['status']='done';app.write_state(self.job)
        nv_upscale.start_clip(app,self.job['id'],1,'original')
        job=self.run_background()
        self.assertEqual(job['clip_upscale']['status'],'done')
        self.assertNotIn('-ss',commands[-1])
        self.assertIn('1:a:0',commands[-1])

    def test_single_clip_2k_failure_is_reported_without_touching_takes(self):
        from banana_mv import nv_upscale
        self.upscale_clip_mocks(audio=False)
        nv_upscale.encode.side_effect=RuntimeError('NVEncC 放大失敗：boom')
        nv_upscale.start_clip(app,self.job['id'],0,'original')
        job=self.run_background()
        self.assertEqual(job['clip_upscale']['status'],'error')
        self.assertIn('boom',job['clip_upscale']['error'])
        self.assertFalse((self.work/'00_2k_v1.mp4').exists())

    def test_resume_after_emergency_adoption_uses_same_new_tail_and_forces_9b_rewrite(self):
        self.job['request'].update(mode='chain',director_schema=6,rewrite=True)
        self.job['status']='cancelled'
        self.cfg['rewriter']={'model':'fake'}
        for i in (2,3):
            self.job['segments'][i]['status']='waiting'
            (self.work/f'{i:02d}_part.mp4').unlink()
            # An old prompt may remain even though its film did not complete.
            (self.work/f'{i:02d}_prompt_v1.txt').write_text('UNSAFE OLD 9B PROMPT')
        app.write_state(self.job)
        takes.retake(self.job['id'],[1])
        job=self.run_background()
        v2=job['segments'][1]['takes'][-1]['id']
        adopted=takes.select_take(job['id'],1,v2)
        self.assertEqual(adopted['segments'][1]['selected_take'],v2)
        observed=[]
        def fresh_worker(job,cfg,originals,song,drive):
            self.assertTrue(app.GPU_LOCK.locked())
            observed.append((job['segments'][1]['selected_take'],
                             job['segments'][2]['status'],
                             job['segments'][2].get('refresh_prompt'),
                             job['segments'][3].get('refresh_prompt')))
            self.assertFalse(job['segments'][2].get('prompt_id'))
            app.GPU_LOCK.release()
        with patch.object(app,'worker',side_effect=fresh_worker) as standard:
            started=app.resume(job['id'],rewrite_retries=2)
            self.assertEqual(started['retake']['branch']['mode'],'cascade')
            self.assertEqual(started['retake']['branch']['index'],1)
            job=self.run_background()
        standard.assert_called_once()
        self.assertEqual(observed,[(v2,'waiting',True,True)])
        self.assertEqual(job['request']['rewrite_retries'],2)
        self.assertNotIn('continuation_restart',job)


    def test_resume_migrates_old_pending_v2_from_before_new_adoption_rules(self):
        self.job['request'].update(mode='chain',director_schema=6,rewrite=True)
        self.job['status']='cancelled'
        self.cfg['rewriter']={'model':'fake'}
        for i in (2,3):
            self.job['segments'][i]['status']='waiting'
            (self.work/f'{i:02d}_part.mp4').unlink()
        app.write_state(self.job)
        takes.retake(self.job['id'],[1])
        job=self.run_background()
        v2=job['segments'][1]['takes'][-1]['id']
        # Simulate the persistent state from the older frontend in the photo:
        # V2 is "待凝丹", but selected_take is still original V1.
        job['pending_takes']={'1':v2}
        job['segments'][1]['selected_take']='original'
        job.pop('continuation_restart',None)
        app.write_state(job)
        seen=[]
        def observe_worker(state,cfg,originals,song,drive):
            seen.append((state['segments'][1]['selected_take'],
                         state['segments'][2]['status'],
                         state['segments'][2].get('refresh_prompt'),
                         state.get('pending_takes',{}).get('1')))
            app.GPU_LOCK.release()
        with patch.object(app,'worker',side_effect=observe_worker) as film:
            result=app.resume(job['id'])
            self.assertEqual(result['retake']['branch']['index'],1)
            self.run_background()
        film.assert_called_once()
        self.assertEqual(seen,[(v2,'waiting',True,None)])


    def test_emergency_retake_resets_formerly_finished_successors_before_9b(self):
        """The official V2 is a new timeline, not an invisible background batch."""
        self.job['request'].update(mode='chain',director_schema=6,rewrite=True)
        self.job['status']='cancelled'
        self.cfg['rewriter']={'model':'fake'}
        app.write_state(self.job)
        takes.retake(self.job['id'],[1])
        job=self.run_background()
        v2=job['segments'][1]['takes'][-1]['id']
        takes.select_take(job['id'],1,v2)
        seen=[]
        def fresh_9b(config,request,segment,originals,tail):
            live=app.read_state(job['id'])
            seen.append({'current':live['retake']['current'],
                         'successors':[live['segments'][2]['status'],
                                       live['segments'][3]['status']],
                         'parent':live['segments'][1]['selected_take'],
                         'tail':tail.read_bytes()})
            return 'fresh shot '+str(segment['index'])
        app.last_frame.reset_mock()
        with patch.object(app,'local_prompt',side_effect=fresh_9b) as model:
            kicked=takes.continue_from_take(job['id'],1,v2,'cascade')
            self.assertEqual(kicked['status'],'retaking')
            self.assertEqual([s['status'] for s in kicked['segments']], 
                             ['done','done','waiting','waiting'])
            self.assertEqual(kicked['continuation_generation']['anchor_version'],2)
            self.assertEqual(kicked['continuation_generation']['from_index'],2)
            job=self.run_background()
        self.assertEqual(model.call_count,2)
        self.assertEqual(seen[0]['current'],2)
        self.assertEqual(seen[0]['successors'],['rewriting','waiting'])
        self.assertEqual(seen[0]['parent'],v2)
        self.assertEqual(seen[0]['tail'],b'frame')
        self.assertEqual(seen[1]['successors'],['done','rewriting'])
        self.assertEqual(job['status'],'done')
        self.assertEqual([s['status'] for s in job['segments']],
                         ['done','done','done','done'])
        self.assertEqual([c.args[0] for c in app.last_frame.call_args_list],
                         [takes.take_file(job,1,v2,'part.mp4'),
                          takes.take_file(job,2,job['segments'][2]['selected_take'],'part.mp4')])


    def test_second_stop_resumes_after_last_new_clip_not_obsolete_old_clip(self):
        self.job['request'].update(mode='chain',director_schema=6,rewrite=True)
        self.job['status']='cancelled'
        self.cfg['rewriter']={'model':'fake'}
        app.write_state(self.job)
        takes.retake(self.job['id'],[1])
        job=self.run_background()
        v2=job['segments'][1]['takes'][-1]['id']
        takes.select_take(job['id'],1,v2)
        # Emulate that continuation was explicitly started before the second
        # stop. Editing old future clips while adoption is pending is blocked.
        active=app.read_state(job['id']);active.pop('continuation_restart',None)
        app.write_state(active)
        takes.retake(job['id'],[2],previous_takes={'2':v2})
        job=self.run_background()
        new_15=job['segments'][2]['takes'][-1]['id']
        job['segments'][2]['selected_take']=new_15
        job['segments'][2]['status']='done'
        job['segments'][3]['status']='generating'
        job['continuation_generation']={
            'anchor_index':1,'anchor_take':v2,'anchor_version':2,
            'from_index':2,'total':2,'started_at':123.}
        job.pop('continuation_restart',None)
        job['pending_takes']={}
        app.write_state(job)
        observed=[]
        def resume_worker(state,cfg,originals,song,drive):
            observed.append((state['segments'][2]['selected_take'],
                             state['segments'][3]['status'],
                             state['segments'][3].get('refresh_prompt')))
            app.GPU_LOCK.release()
        with patch.object(app,'worker',side_effect=resume_worker):
            response=app.resume(job['id'])
            self.assertEqual(response['retake']['branch']['index'],2,
                             'continue from new clip 15, not the old 14 V2 anchor')
            self.assertEqual(response['status'],'assembling')
            self.run_background()
        self.assertEqual(observed,[(new_15,'waiting',True)])
        self.assertEqual(takes.take_source(job,2,new_15).read_bytes(),b'new')


    def test_5070_completed_project_uses_single_official_take_not_pending_condense(self):
        self.job['request'].update(mode='chain',director_schema=6,rewrite=True)
        self.cfg['rewriter']={'model':'fake'}
        app.write_state(self.job)
        takes.retake(self.job['id'],[1])
        job=self.run_background()
        candidate=job['segments'][1]['takes'][-1]['id']
        with self.assertRaisesRegex(ValueError,'正式採用'):
            takes.continue_from_take(job['id'],1,candidate,'cascade')
        adopted=takes.select_take(job['id'],1,candidate)
        self.assertEqual(adopted['segments'][1]['selected_take'],candidate)
        self.assertEqual(adopted.get('pending_takes'),{})
        self.assertEqual(adopted['continuation_restart']['from_index'],2)
        self.assertTrue(adopted['final_stale'])
        self.assertNotIn('video',adopted)
        self.assertEqual((self.work/'final.mp4').read_bytes(),b'old master')
        with self.assertRaisesRegex(ValueError,'停用混選凝丹'):
            takes.condense(job['id'])
        with self.assertRaisesRegex(ValueError,'不可只換一段'):
            takes.continue_from_take(job['id'],1,candidate,'only')
        with self.assertRaisesRegex(ValueError,'只能逐段修正'):
            takes.retake(job['id'],[1,2])
        with self.assertRaisesRegex(ValueError,'舊時間線'):
            takes.retake(job['id'],[2])
        self.assertFalse(app.GPU_LOCK.locked())
        self.assertEqual((self.work/'final.mp4').read_bytes(),b'old master')
        with patch.object(app,'local_prompt',side_effect=lambda cfg,req,seg,originals,tail:
                          f'new film prompt {seg["index"]}') as rewrite:
            takes.continue_from_take(job['id'],1,candidate,'cascade')
            result=self.run_background()
        self.assertEqual(rewrite.call_count,2)
        self.assertEqual(result['status'],'done')
        self.assertEqual((self.work/'final.mp4').read_bytes(),b'old0|new|new|new')
        self.assertTrue((self.work/'02_part_v1.mp4').exists())

    def test_5070_middle_take_rebuilds_only_compatible_later_takes_and_master(self):
        """A replacement shot must never silently reuse the old following shot."""
        self.job['request'].update(mode='chain',director_schema=6,rewrite=True)
        self.cfg['rewriter']={'model':'fake'}
        app.write_state(self.job)
        outputs=iter([b'shot-4-v2',b'shot-5-new-tail',b'shot-6-new-tail'])
        with patch.object(app.backend,'comfy_download',
                          side_effect=lambda cfg,entry,dest:dest.write_bytes(next(outputs))):
            takes.retake(self.job['id'],[1])
            job=self.run_background()
            v2=job['segments'][1]['takes'][-1]['id']
            adopted=takes.select_take(job['id'],1,v2)
            self.assertTrue(adopted['final_stale'])
            self.assertEqual(adopted['segments'][1]['selected_take'],v2)
            self.assertEqual((self.work/'final.mp4').read_bytes(),b'old master')
            with self.assertRaisesRegex(ValueError,'舊時間線'):
                takes.select_take(job['id'],2,'original')
            self.assertEqual(app.read_state(job['id'])['segments'][2].get('selected_take','original'),'original')
            with patch.object(app,'local_prompt',side_effect=lambda cfg,req,seg,originals,tail:
                              f'new current-clip prompt {seg["index"]}') as writer:
                takes.continue_from_take(job['id'],1,v2,'cascade')
                done=self.run_background()
        writer.assert_called()
        self.assertEqual(writer.call_count,2)
        self.assertEqual(done['status'],'done')
        self.assertNotIn('final_stale',done)
        self.assertEqual((self.work/'final.mp4').read_bytes(),
                         b'old0|shot-4-v2|shot-5-new-tail|shot-6-new-tail')
        self.assertEqual((self.work/'final_v001.mp4').read_bytes(),b'old master')
        current=done['final_versions'][-1]
        self.assertEqual(current['version'],done['current_master'])
        self.assertEqual(current['takes'],{
            str(i):seg.get('selected_take','original')
            for i,seg in enumerate(done['segments'])})
        self.assertEqual(current['takes']['1'],v2)
        fifth=current['takes']['2'];sixth=current['takes']['3']
        self.assertNotEqual(fifth,'original')
        self.assertNotEqual(sixth,'original')
        self.assertEqual(next(row for row in done['segments'][2]['takes']
                              if row['id']==fifth)['previous_take'],v2)
        self.assertEqual(next(row for row in done['segments'][3]['takes']
                              if row['id']==sixth)['previous_take'],fifth)
        self.assertEqual((self.work/'02_part_v1.mp4').read_bytes(),b'old2')
        self.assertEqual((self.work/'03_part_v1.mp4').read_bytes(),b'old3')

    def test_5070_last_segment_adopt_and_assemble_without_old_condense(self):
        self.job['request'].update(mode='chain',director_schema=6,rewrite=True)
        self.cfg['rewriter']={'model':'fake'}
        app.write_state(self.job)
        takes.retake(self.job['id'],[3])
        job=self.run_background()
        candidate=job['segments'][3]['takes'][-1]['id']
        adopted=takes.select_take(job['id'],3,candidate)
        self.assertEqual(adopted['segments'][3]['selected_take'],candidate)
        self.assertNotIn('continuation_restart',adopted)
        result=takes.continue_from_take(job['id'],3,candidate,'cascade')
        self.assertEqual(result['status'],'assembling')
        completed=self.run_background()
        self.assertEqual(completed['status'],'done')
        self.assertNotIn('final_stale',completed)
        self.assertEqual((self.work/'final.mp4').read_bytes(),b'old0|old1|old2|new')
        self.assertEqual(app.backend.queue_prompt.call_count,1,
                         'final assembly must not reshoot an already adopted final clip')


    def test_condense_runs_auto_1080p_again_for_newly_assembled_master(self):
        from banana_mv import nv_upscale
        self.job['request']['upscale_1080p']=True
        app.write_state(self.job)
        takes.retake(self.job['id'],[1])
        result=self.run_background()
        choice=result['segments'][1]['takes'][-1]['id']
        takes.select_take(result['id'],1,choice)
        observed=[]
        def record_upscale(server,cfg,state):
            observed.append((state['current_master'],
                             (self.work/'final.mp4').read_bytes(),
                             state['final_versions'][-1]['takes']['1']))
        with patch.object(nv_upscale,'render_version',side_effect=record_upscale) as upscale:
            takes.condense(result['id'])
            finished=self.run_background()
        upscale.assert_called_once()
        self.assertEqual(observed,[(2,b'old0|new|old2|old3',choice)])
        self.assertEqual(finished['status'],'done')
        self.assertEqual(finished['current_master'],2)

    def test_5070_last_clip_reassembly_repeats_face_refine_then_nv_1080p(self):
        from banana_mv import face_refine, nv_upscale
        self.job['request'].update(mode='chain',director_schema=6,rewrite=True,
                                   face_refine=True,upscale_1080p=True)
        app.write_state(self.job)
        takes.retake(self.job['id'],[3])
        result=self.run_background()
        choice=result['segments'][3]['takes'][-1]['id']
        takes.select_take(result['id'],3,choice)
        observed=[]
        def record_face(server,cfg,state,parts,originals,song,**options):
            observed.append(('refine',state['current_master'],
                             [p.read_bytes() for p in parts]))
        def record_nv(server,cfg,state):
            observed.append(('upscale',state['current_master'],
                             (self.work/'final.mp4').read_bytes()))
        with patch.object(face_refine,'render_version',side_effect=record_face) as refine, \
             patch.object(nv_upscale,'render_version',side_effect=record_nv) as upscale:
            takes.continue_from_take(result['id'],3,choice,'cascade')
            done=self.run_background()
        refine.assert_called_once()
        upscale.assert_called_once()
        self.assertEqual([r[0] for r in observed],['refine','upscale'])
        self.assertEqual(observed[0][1],2)
        self.assertEqual(observed[0][2], [b'old0',b'old1',b'old2',b'new'])
        self.assertEqual(observed[1],('upscale',2,b'old0|old1|old2|new'))
        self.assertEqual(done['status'],'done')

    def test_5070_manual_rewrite_rejects_old_future_after_adoption(self):
        from banana_mv import manual_prompt
        self.job['request'].update(mode='chain',director_schema=6,rewrite=True)
        app.write_state(self.job)
        takes.retake(self.job['id'],[1]);job=self.run_background()
        candidate=job['segments'][1]['takes'][-1]['id']
        takes.select_take(job['id'],1,candidate)
        with self.assertRaisesRegex(ValueError,'舊時間線'):
            manual_prompt.rewrite_clip(job['id'],2)
        self.assertFalse(app.GPU_LOCK.locked())

    def test_only_branch_adopts_one_retake_without_touching_later_clips(self):
        self.job['request']['mode']='chain'
        app.write_state(self.job)
        takes.retake(self.job['id'],[1])
        job=self.run_background()
        candidate=job['segments'][1]['takes'][-1]['id']
        job=takes.continue_from_take(job['id'],1,candidate,'only')
        self.assertEqual(job['retake']['branch']['mode'],'only')
        job=self.run_background()
        self.assertEqual(job['status'],'done')
        self.assertEqual(takes.take_source(job,1).read_bytes(),b'new')
        self.assertEqual(takes.take_source(job,2).read_bytes(),b'old2')
        self.assertEqual(takes.take_source(job,3).read_bytes(),b'old3')
        self.assertEqual((self.work/'final.mp4').read_bytes(),b'old0|new|old2|old3')
        self.assertTrue((self.work/'01_part_v1.mp4').is_file())

    def test_cascade_branch_rewrites_subsequent_clips_using_new_tails(self):
        self.job['request'].update(mode='chain',director_schema=6,rewrite=True)
        self.cfg['rewriter']={'model':'fake'}
        app.write_state(self.job)
        takes.retake(self.job['id'],[1])
        job=self.run_background()
        candidate=job['segments'][1]['takes'][-1]['id']
        takes.select_take(job['id'],1,candidate)
        app.last_frame.reset_mock()
        with patch.object(app,'local_prompt',side_effect=lambda cfg,req,seg,originals,tail:
                          'fresh clip '+str(seg['index'])) as rewrite:
            job=takes.continue_from_take(job['id'],1,candidate,'cascade')
            self.assertEqual(job['retake']['indices'],[2,3])
            job=self.run_background()
        self.assertEqual(job['status'],'done')
        self.assertEqual(rewrite.call_count,2)
        child2=job['segments'][2]['selected_take']
        child3=job['segments'][3]['selected_take']
        self.assertEqual(job['segments'][2]['takes'][-1]['previous_take'],candidate)
        self.assertEqual(job['segments'][3]['takes'][-1]['previous_take'],child2)
        self.assertEqual(takes.existing_file(job,2,child2,'prompt.txt').read_text(),'fresh clip 2')
        self.assertEqual(takes.existing_file(job,3,child3,'prompt.txt').read_text(),'fresh clip 3')
        self.assertEqual([c.args[0] for c in app.last_frame.call_args_list],
                         [takes.take_file(job,1,candidate,'part.mp4'),
                          takes.take_file(job,2,child2,'part.mp4')])
        self.assertEqual((self.work/'final.mp4').read_bytes(),b'old0|new|new|new')
        self.assertTrue((self.work/'02_part_v1.mp4').is_file())
        self.assertTrue((self.work/'03_part_v1.mp4').is_file())

    def test_27b_cascade_reuses_saved_prompts_with_new_tails(self):
        self.job['request'].update(mode='chain', director_schema=6,
                                   whole_song_director=True, single_director_27b=True)
        app.write_state(self.job)
        takes.retake(self.job['id'], [1])
        job=self.run_background()
        candidate=job['segments'][1]['takes'][-1]['id']
        takes.select_take(job['id'], 1, candidate)
        saved_prompts=[takes.existing_file(job,i,'original','prompt.txt').read_text()
                       for i in (2,3)]
        app.last_frame.reset_mock()
        with patch.object(app, 'local_prompt', side_effect=AssertionError('saved prompt rewritten')) as rewrite:
            takes.continue_from_take(job['id'], 1, candidate, 'cascade')
            job=self.run_background()
        self.assertEqual(job['status'], 'done')
        rewrite.assert_not_called()
        selected=[job['segments'][i]['selected_take'] for i in (2,3)]
        for i, take, prompt in zip((2,3), selected, saved_prompts):
            self.assertEqual(takes.existing_file(job,i,take,'prompt.txt').read_text(), prompt)
        self.assertEqual([call.args[0] for call in app.last_frame.call_args_list],
                         [takes.take_file(job,1,candidate,'part.mp4'),
                          takes.take_file(job,2,selected[0],'part.mp4')])

    def test_cascade_with_unfinished_tail_adopts_new_chain_before_resume(self):
        self.job['request'].update(mode='chain',director_schema=6,rewrite=True)
        self.cfg['rewriter']={'model':'fake'}
        self.job['status']='error'
        self.job['segments'][3]['status']='waiting'
        (self.work/'03_part.mp4').unlink()
        app.write_state(self.job)
        takes.retake(self.job['id'],[1])
        job=self.run_background()
        candidate=job['segments'][1]['takes'][-1]['id']
        takes.select_take(job['id'],1,candidate)
        observed=[]
        def resume_worker(state,cfg,originals,song,drive):
            observed.append({
                'source2':takes.take_source(state,2).read_bytes(),
                'selected1':state['segments'][1]['selected_take'],
                'new2':state['segments'][2]['selected_take'],
                'waiting3':state['segments'][3]['status'],
                'refresh3':state['segments'][3].get('refresh_prompt'),
            })
            app.GPU_LOCK.release()
        with patch.object(app,'local_prompt',return_value='fresh subsequent'),patch.object(
                app,'worker',side_effect=resume_worker) as worker:
            takes.continue_from_take(job['id'],1,candidate,'cascade')
            job=self.run_background()
        self.assertEqual(worker.call_count,1)
        self.assertEqual(observed[0]['selected1'],candidate)
        self.assertEqual(observed[0]['source2'],b'new')
        self.assertEqual(observed[0]['waiting3'],'waiting')
        self.assertTrue(observed[0]['refresh3'])
        self.assertTrue((self.work/'02_part_v1.mp4').is_file())

    def test_branch_refuses_unsupported_mode_without_touching_files(self):
        with self.assertRaisesRegex(ValueError,'選擇'):
            takes.continue_from_take(self.job['id'],1,'original','wrong')
        self.assertEqual((self.work/'final.mp4').read_bytes(),b'old master')


class PreviewHTTPTests(unittest.TestCase):
    def test_condense_http_route_is_explicit_and_passes_selection_revision(self):
        handler=object.__new__(app.Handler)
        handler.path='/api/mv/condense';handler.body_json=Mock(return_value={'id':'abc','revision':'selected'})
        handler.send_json=Mock()
        with patch.object(takes,'condense',return_value={'id':'abc','status':'assembling'}) as confirm:
            handler.do_POST();confirm.assert_called_once_with('abc','selected')
        self.assertEqual(handler.send_json.call_args.args[0]['status'],'assembling')

    def test_script_launcher_and_take_routes_share_the_same_server_locks(self):
        import os
        import subprocess
        import sys
        script='''import runpy, sys
from unittest.mock import patch
def check():
    from banana_mv import takes
    server=sys.modules['banana_mv.server']
    assert takes.app is server
    assert takes.app.GPU_LOCK is server.GPU_LOCK
with patch('http.server.ThreadingHTTPServer') as http:
    http.return_value.serve_forever.side_effect=check
    runpy.run_path(SERVER_PATH,run_name='__main__')
'''.replace('SERVER_PATH',repr(app.__file__))
        with tempfile.TemporaryDirectory() as tmp:
            result=subprocess.run([sys.executable,'-c',script],env={**os.environ,'BANANA_DATA':tmp},capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stderr)


    def test_raw_audio_preview_real_ffmpeg_range_head_and_safe_routes(self):
        import urllib.request
        import urllib.error
        from banana_mv.core import command, probe
        with tempfile.TemporaryDirectory() as tmp,patch.object(app,'RUNS',Path(tmp)):
            work=Path(tmp)/'abcdef123456';work.mkdir()
            command(['ffmpeg','-y','-v','error','-f','lavfi','-i','color=c=navy:s=32x32:r=24:d=1',
                     '-f','lavfi','-i','sine=frequency=440:duration=1','-c:v','libx264','-threads','1',
                     '-c:a','aac','-shortest',work/'00_raw.mp4'])
            app.trim_video(work/'00_raw.mp4',work/'00_part.mp4',24)
            self.assertIn('audio',[s['codec_type'] for s in probe(work/'00_raw.mp4')['streams']])
            streams=probe(work/'00_part.mp4')['streams']
            self.assertEqual([s['codec_type'] for s in streams],['video'])
            job={'id':work.name,'status':'done','seed':42,'request':{},'segments':[
                {'index':0,'start':0,'seconds':1,'status':'done'}]}
            app.write_state(job)
            shutil.copyfile(work/'00_part.mp4',work/'final.mp4')
            shutil.copyfile(work/'00_part.mp4',work/'final_v001.mp4')
            job['final_versions']=[{'version':1,'file':'final_v001.mp4'}];app.write_state(job)
            http=app.ThreadingHTTPServer(('127.0.0.1',0),app.Handler)
            thread=threading.Thread(target=http.serve_forever,daemon=True);thread.start()
            base=f'http://127.0.0.1:{http.server_port}'
            try:
                url=base+f'/api/mv/clip?id={job["id"]}&index=0'
                with urllib.request.urlopen(url) as r:
                    self.assertEqual(r.read(),(work/'00_raw.mp4').read_bytes())
                    self.assertEqual(r.headers['Content-Type'],'video/mp4')
                with urllib.request.urlopen(base+f'/api/mv/status?id={job["id"]}') as r:
                    status=json.load(r)
                    self.assertEqual(status['segments'][0]['preview_kind'],'raw')
                with urllib.request.urlopen(urllib.request.Request(url,headers={'Range':'bytes=0-15'})) as r:
                    self.assertEqual(r.status,206);self.assertEqual(len(r.read()),16)
                with urllib.request.urlopen(urllib.request.Request(url,method='HEAD')) as r:
                    self.assertEqual(r.status,200);self.assertEqual(r.read(),b'')
                for suffix in ('&take=../raw.mp4','&take=deadbeef0000'):
                    with self.assertRaises(urllib.error.HTTPError) as error:urllib.request.urlopen(url+suffix)
                    self.assertEqual(error.exception.code,400)
                (work/'00_raw.mp4').unlink()  # Legacy project without RAW.
                with urllib.request.urlopen(url) as r:
                    self.assertEqual(r.read(),(work/'00_part.mp4').read_bytes())
                with urllib.request.urlopen(base+f'/api/mv/status?id={job["id"]}') as r:
                    status=json.load(r)
                    self.assertIn('preview',status['segments'][0])
                    self.assertEqual(status['segments'][0]['preview_kind'],'part')
                with urllib.request.urlopen(base+'/clip_review.js') as r:self.assertIn(b'renderClipPreviews',r.read())
                master=base+f'/api/mv/file?id={job["id"]}&version=1'
                with urllib.request.urlopen(master) as r:self.assertEqual(r.read(),(work/'final_v001.mp4').read_bytes())
                with self.assertRaises(urllib.error.HTTPError):urllib.request.urlopen(master.replace('version=1','version=../raw.mp4'))
            finally:http.shutdown();http.server_close();thread.join()


if __name__=='__main__':unittest.main()

