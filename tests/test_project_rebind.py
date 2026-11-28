"""Reopening a project hands its images and audio back to the studio."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from banana_mv import server as app


class RebindProjectTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.library = self.root / 'library'; self.library.mkdir()
        self.comfy = self.root / 'comfy_input'
        patches = [patch.object(app, 'RUNS', self.root / 'runs'),
                   patch.object(app.backend, 'LIBRARY', self.library),
                   patch.object(app.backend, 'load_config', return_value={'comfy_input_dir': str(self.comfy)})]
        for item in patches:
            item.start(); self.addCleanup(item.stop)
        app.RUNS.mkdir()
        self.job_id = 'abcdef123456'
        work = app.RUNS / self.job_id; (work / 'sources').mkdir(parents=True)
        (work / 'sources' / 'image_0.png').write_bytes(b'img0')
        (work / 'sources' / 'image_1.png').write_bytes(b'img1')
        (work / 'sources' / 'song.mp3').write_bytes(b'song')
        (self.library / 'kept.png').write_bytes(b'img0')
        self.index = [{'id': 'kept00000000', 'name': '主角.png', 'file': 'kept.png',
                       'comfy_name': 'banana_asset_kept.png', 'kind': 'image'}]
        (self.library / 'library.json').write_text(json.dumps(self.index), encoding='utf-8')
        job = {'id': self.job_id, 'title': '危險契約', 'status': 'done',
               'request': {'image_ids': ['kept00000000', 'gone00000000'], 'song_id': 'gone11111111',
                           'shared_setup': '共同設定'},
               'sources': {'images': ['sources/image_0.png', 'sources/image_1.png'],
                           'song': 'sources/song.mp3', 'drive': 'sources/song.mp3'}}
        (work / 'status.json').write_text(json.dumps(job, ensure_ascii=False), encoding='utf-8')

    def test_reuses_library_assets_and_reregisters_missing_ones_from_sources(self):
        added = []

        def add_asset(cfg, name, body):
            row = {'id': f'new{len(added):09d}', 'name': name}
            added.append((name, body)); return row

        with patch.object(app.backend, 'add_asset', side_effect=add_asset):
            bound = app.rebind_project(self.job_id)
        self.assertEqual(bound['images'][0], {'id': 'kept00000000', 'name': '主角.png'})
        self.assertTrue((self.comfy / 'banana_asset_kept.png').is_file())  # ComfyUI copy restored
        self.assertEqual(bound['images'][1]['name'], '危險契約_圖片2.png')
        self.assertEqual(bound['song']['name'], '危險契約_原歌曲.mp3')
        self.assertEqual([body for _, body in added], [b'img1', b'song'])
        self.assertIsNone(bound['vocal'])  # drive is the song itself
        self.assertIsNone(bound['effects'])

    def test_busy_gpu_skips_reregistering_instead_of_blocking(self):
        app.GPU_LOCK.acquire()
        try:
            with patch.object(app.backend, 'add_asset') as add_asset:
                bound = app.rebind_project(self.job_id)
        finally:
            app.GPU_LOCK.release()
        add_asset.assert_not_called()
        self.assertEqual(bound['images'][0]['id'], 'kept00000000')
        self.assertIsNone(bound['images'][1])
        self.assertIsNone(bound['song'])


if __name__ == '__main__':
    unittest.main()
