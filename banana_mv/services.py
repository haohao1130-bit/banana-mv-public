"""Banana-owned settings, compatible asset storage and local prompt rewriting."""
import copy
import json
import logging
import os
import random
import re
import shutil
import threading
import time
import urllib.request
import uuid
from pathlib import Path

from banana_mv.comfy import comfy, queue_prompt, history_entry, execution_error, comfy_download, wait_prompt
from banana_mv.core import probe

ROOT = Path(__file__).resolve().parents[1]
# Legacy environment is accepted only to keep existing local launchers/data usable.
DATA = Path(os.environ.get('BANANA_DATA') or os.environ.get('H3TOYBOX_DATA') or '/content/banana_mv_data')
LIBRARY = DATA/'library'
PORT = int(os.environ.get('BANANA_PORT', '8190'))
ASSET_LOCK = threading.Lock()
DEFAULTS = {
    'comfy_url': 'http://127.0.0.1:8188',
    'comfy_input_dir': '/content/ComfyUI/input',
    'guides': {'ref': str(ROOT/'guides/VIDEO_PROMPT_WRITING_GUIDE_ref_en.md')},
    'free_after_rewrite': True,
    'rewriter': {'model': 'minimax_h3_rewriter_ref2va_qwen3.5_9b_w4a8.safetensors',
                 'thinking': False, 'mtp': 'auto', 'max_length': 8192,
                 'temperature': 0.7, 'top_p': 0.8, 'top_k': 20},
}


def load_config():
    cfg = copy.deepcopy(DEFAULTS)
    path = DATA/'config.json'
    saved = json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}
    # Import only settings used by Banana. Remote provider credentials are never loaded.
    for key in ('comfy_url', 'comfy_input_dir', 'free_after_rewrite'):
        if key in saved:
            cfg[key] = saved[key]
    for key in cfg['rewriter']:
        if key in saved.get('rewriter', {}):
            cfg['rewriter'][key] = saved['rewriter'][key]
    return cfg


def project_config(request):
    """Apply a project's 9B options to this invocation's local config."""
    cfg = load_config()
    if PORT == 8193 and request.get('director_engine') == '35b':
        request = {**request, 'director_engine': 'bonsai-27b'}
    if request.get('director_engine', '9b') != '9b' and request.get('rewrite',True) and not request.get('direct_script'):
        from banana_mv import director35
        opts = director35.options(request)
        if PORT != 8193 or os.name != 'nt':
            raise ValueError('35B／Bonsai 27B 僅支援 Windows 5070 本機版。')
        engine = request.get('director_engine', '35b')
        director35.preflight(engine) if engine != '35b' else director35.preflight()
        cfg['director35'] = opts
    if 'rewriter_thinking' not in request and 'rewriter_budget' not in request:
        return cfg
    thinking = request.get('rewriter_thinking', False)
    budget = request.get('rewriter_budget', 16384)
    if not isinstance(thinking, bool) or type(budget) is not int or budget not in (16384, 32768):
        raise ValueError('9B 思考模式的生成上限請選 16K 或 32K。')
    cfg['rewriter'] = dict(cfg['rewriter'], thinking=thinking)
    if thinking:
        cfg['rewriter']['max_length'] = budget
    return cfg


def safe_child(root, relative):
    root = Path(root).resolve()
    child = (root/relative).resolve()
    if not child.is_relative_to(root) or child == root:
        raise ValueError('無效的檔案路徑。')
    return child


def library_index():
    path = LIBRARY/'library.json'
    return json.loads(path.read_text(encoding='utf-8')) if path.is_file() else []


def asset(asset_id):
    item = next((row for row in library_index() if row['id'] == asset_id), None)
    if item is None:
        raise ValueError('找不到素材，請重新上傳。')
    safe_child(LIBRARY, item['file'])
    safe_child(Path(load_config()['comfy_input_dir']), item['comfy_name'])
    return item


def restore_inputs(cfg):
    inp = Path(cfg['comfy_input_dir']); inp.mkdir(parents=True, exist_ok=True)
    restored = 0
    for item in library_index():
        source = safe_child(LIBRARY, item['file'])
        dest = safe_child(inp, item['comfy_name'])
        if source.is_file() and not dest.exists():
            shutil.copyfile(source, dest); restored += 1
    return restored


def add_asset(cfg, filename, body):
    suffix = Path(filename).suffix.lower()
    image = suffix in ('.png', '.jpg', '.jpeg', '.webp')
    if not image and suffix not in ('.wav', '.mp3', '.flac', '.ogg', '.m4a', '.aac', '.mp4', '.webm'):
        raise ValueError('請上傳 PNG/JPEG/WebP 圖片或支援的音訊檔。')
    LIBRARY.mkdir(parents=True, exist_ok=True)
    aid = uuid.uuid4().hex[:12]
    stored = LIBRARY/(aid+suffix)
    inp = Path(cfg['comfy_input_dir']); inp.mkdir(parents=True, exist_ok=True)
    name = 'banana_asset_' + stored.name
    target = inp/name
    try:
        stored.write_bytes(body)
        row = {'id': aid, 'name': Path(filename).name, 'file': stored.name,
               'comfy_name': name, 'created': time.time(), 'kind': 'image' if image else 'audio'}
        if image:
            from PIL import Image, ImageOps
            with Image.open(stored) as pic:
                pic.load()
                row['width'], row['height'] = ImageOps.exif_transpose(pic).size
        elif not any(s['codec_type']=='audio' for s in probe(stored)['streams']):
            raise ValueError('檔案內沒有音軌。')
        shutil.copyfile(stored, target)
        with ASSET_LOCK:
            index = library_index()
            index.insert(0, row)
            temp = LIBRARY/'library.json.tmp'
            temp.write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding='utf-8')
            temp.replace(LIBRARY/'library.json')
        return row
    except Exception as error:
        stored.unlink(missing_ok=True); target.unlink(missing_ok=True)
        if image and isinstance(error, OSError):
            raise ValueError('無法讀取圖片，請重新匯出 PNG/JPEG/WebP。') from None
        raise


def build_rewrite_graph(cfg, system, parts, job_id):
    """Use ComfyUI's native TextGenerate contract with the existing 9B settings."""
    rw = cfg['rewriter']
    # The bundled Ref2VA guide is installed separately and may use a dash variant.
    system = re.sub(
        r'\b(?:normally\s+)?350\s*[-–—]\s*500\s+(?:English\s+)?words\b',
        'up to 1,500 English words when the scene needs them (shorter is fine)',
        system, flags=re.IGNORECASE,
    )
    shot_checklist = (
        'For each shot, clearly establish the current composition, subject appearance '
        'and position, environment and lighting, actions and state changes, camera '
        'movement, current sound, and the points where referenced content actually '
        'appears or takes effect.'
    )
    system = re.sub(
        r'\s+'.join(map(re.escape, shot_checklist.split())),
        'For each shot, describe the visible action and the framing, movement, or other '
        'details that matter to the beat. Carry established appearance, setting, lighting '
        'and sound forward, mentioning them again when they change or serve the shot.',
        system, flags=re.IGNORECASE,
    )
    if rw['thinking']:
        # 不限制思考字數（模型不會數字，舊的「150 字以內」只會和 16K 預算打架）。
        # 只提醒它把思考用在拍法上，想完一定要交出完整稿。
        # 輕煞車：不限字數，但禁止「想好又推翻」的迴圈（實測 16K 額度被重複糾結用光、交白卷）。
        system += (
            # 不可寫出思考標籤本身：9B 會在思考裡照抄這段話，ComfyUI 遇到第一個結束標籤就切開，
            # 剩下的思考和草稿會被當成正式稿（實測 32K 字、六欄重複三遍）。
            '\n\nUse your private reasoning to decide the shots, staging and continuity. Decide each question once '
            'and move on: never reopen a settled decision, never re-check the guide, and do not deliberate about '
            'details the request says Python fills in. As soon as the shot list is settled, stop reasoning. Never '
            'draft the final text while reasoning, and never quote these instructions. Then always write the complete '
            'requested output exactly once: no second or revised copy.'
        )
    contents = ''.join(value if kind == 'text' else '<|vision_start|><|image_pad|><|vision_end|>'
                       for kind, value in parts)
    chat = (f'<|im_start|>system\n{system}<|im_end|>\n<|im_start|>user\n'
            f'{contents.strip()}<|im_end|>\n<|im_start|>assistant\n')
    chat += '<think>\n' if rw['thinking'] else '<think>\n\n</think>\n\n'
    graph = {'encoder': {'class_type': 'CLIPLoader', 'inputs': {
        'clip_name': rw['model'], 'type': 'stable_diffusion', 'device': 'default'}}}
    names, batch = [], None
    inp = Path(cfg['comfy_input_dir']); inp.mkdir(parents=True, exist_ok=True)
    try:
        for index, (_, pic) in enumerate(part for part in parts if part[0]=='image'):
            name = f'banana_rewrite_{job_id}_{index}.jpg'
            names.append(name); pic.save(inp/name, quality=92)
            key = f'picture_{index}'
            graph[key] = {'class_type': 'LoadImage', 'inputs': {'image': name}}
            if batch is None:
                batch = [key, 0]
            else:
                merged = f'batch_{index}'
                graph[merged] = {'class_type': 'ImageBatch', 'inputs': {'image1': batch, 'image2': [key, 0]}}
                batch = [merged, 0]
        temperature, top_p = float(rw['temperature']), float(rw['top_p'])
        presence = float(rw.get('presence_penalty', 0.0))
        if rw['thinking'] and (temperature, top_p) == (DEFAULTS['rewriter']['temperature'], DEFAULTS['rewriter']['top_p']):
            # Qwen3.5 官方建議的 thinking「一般任務」參數：temperature 1.0、top_p 0.95、
            # presence_penalty 1.5（防止思考時重複繞圈）。之前用的 0.6／presence 0 是「精確寫程式」組，
            # 實測會想好又推翻、把 16K 額度耗光交白卷。config.json 有自訂值時照自訂。
            temperature, top_p = 1.0, 0.95
            if 'presence_penalty' not in rw:
                presence = 1.5
        elif 'presence_penalty' not in rw:
            # 非思考模式也照 Qwen3.5 官方一般任務建議用 presence_penalty 1.5；設 0 時實測會跳針
            # （cdaeba442bda 第 10 段重複 "ring steps" 到字數上限，一個鏡頭都沒寫）。
            presence = 1.5
        inputs = {'clip': ['encoder', 0], 'prompt': chat, 'max_length': int(rw['max_length']),
                  'sampling_mode': 'on', 'sampling_mode.temperature': temperature,
                  'sampling_mode.top_k': int(rw['top_k']), 'sampling_mode.top_p': top_p,
                  'sampling_mode.min_p': 0.0, 'sampling_mode.repetition_penalty': 1.0,
                  'sampling_mode.seed': random.randint(0, 2**31-1), 'sampling_mode.presence_penalty': presence,
                  'thinking': bool(rw['thinking']), 'use_default_template': True, 'mtp': rw['mtp']}
        if batch is not None:
            inputs['image'] = batch
        graph['generate'] = {'class_type': 'TextGenerate', 'inputs': inputs}
        graph['result'] = {'class_type': 'PreviewAny', 'inputs': {'source': ['generate', 0]}}
        if rw['thinking']:
            graph['thinking_preview'] = {'class_type': 'PreviewAny',
                                         'inputs': {'source': ['generate', 1]}}
        return graph, names
    except Exception:
        for name in names:
            (inp/name).unlink(missing_ok=True)
        raise


_REWRITE_PROMPT_LOCK = threading.Lock()
_REWRITE_PROMPT_ID = None
_REWRITE_STOP = None


def active_rewrite_prompt_id():
    """The 9B prompt currently owned by this BANANAMV process."""
    with _REWRITE_PROMPT_LOCK:
        return _REWRITE_PROMPT_ID


def request_rewrite_stop():
    with _REWRITE_PROMPT_LOCK:
        if _REWRITE_STOP is not None:
            _REWRITE_STOP.set()
    from banana_mv import director35
    director35.stop_warm()
    director35.unload_warm()


class _EmptyRewrite(ValueError):
    def __init__(self, message, *, thinking_only=False):
        super().__init__(message)
        self.thinking_only = thinking_only


def _preview_text(outputs, node):
    preview = outputs.get(node)
    values = preview.get('text') if isinstance(preview, dict) else None
    if isinstance(values, str):
        return values.strip()
    if isinstance(values, (list, tuple)) and all(isinstance(value, str) for value in values):
        return ''.join(values).strip()
    return None


def _after_thinking(text):
    """思考裡若出現結束標籤（例如照抄提示），ComfyUI 會切錯位置，正式稿前面混進思考和草稿。
    只保留最後一個結束標籤之後的內容。"""
    if text and '</think>' in text:
        return text.rsplit('</think>', 1)[1].strip()
    return text


def rewrite_local(cfg, system, parts, job_id):
    global _REWRITE_STOP
    if PORT == 8193 and (cfg.get('director35') or {}).get('engine') != 'bonsai-27b':
        from banana_mv import director35
        director35.preflight('bonsai-27b')
        options = director35.options({'director_engine': 'bonsai-27b', 'rewriter_thinking': True})
        cfg = dict(cfg, director35=options, rewriter=dict(cfg['rewriter'], thinking=True))
    runtime = cfg.get('_director35_server')
    stopped = runtime.stopped if runtime else threading.Event()
    with _REWRITE_PROMPT_LOCK:
        _REWRITE_STOP = stopped
    try:
        if cfg.get('director35') is not None:
            from banana_mv import director35
            return director35.rewrite(cfg, system, parts, job_id, stopped)
        try:
            return _rewrite_once(cfg, system, parts, job_id, stopped)
        except _EmptyRewrite as error:
            if not error.thinking_only:
                raise
            if stopped.is_set():
                raise InterruptedError('已停止 9B 改寫。')
            logging.getLogger(__name__).warning('%s 將關閉思考重試一次。', error)
            retry_cfg = dict(cfg, rewriter=dict(cfg['rewriter'], thinking=False, max_length=8192))
            try:
                return _rewrite_once(retry_cfg, system, parts, job_id, stopped)
            except _EmptyRewrite as retry_error:
                raise ValueError(f'{error} 關閉思考重試後仍無法取得正式稿。{retry_error}') from retry_error
    finally:
        with _REWRITE_PROMPT_LOCK:
            if _REWRITE_STOP is stopped:
                _REWRITE_STOP = None


def _rewrite_once(cfg, system, parts, job_id, stopped):
    from banana_mv import director_meter
    call = director_meter.begin(cfg, system, parts, job_id)
    try:
        result = _execute_rewrite(cfg, system, parts, job_id, stopped, call)
    except Exception as error:
        director_meter.finish_call(call, 'cancelled' if stopped.is_set() or isinstance(error, InterruptedError) else 'error')
        raise
    director_meter.finish_call(call, 'done', result)
    return result


def _execute_rewrite(cfg, system, parts, job_id, stopped, meter_call):
    from banana_mv import director_meter
    graph, names = build_rewrite_graph(cfg, system, parts, job_id)
    entry = None
    prompt_id = None
    global _REWRITE_PROMPT_ID
    try:
        if stopped.is_set():
            raise InterruptedError('已停止 9B 改寫。')
        prompt_id = queue_prompt(cfg, graph)
        director_meter.mark(meter_call, stage='queued', prompt_id=prompt_id)
        with _REWRITE_PROMPT_LOCK:
            _REWRITE_PROMPT_ID = prompt_id
        if stopped.is_set():
            from banana_mv.comfy import cancel_prompt
            cancel_prompt(cfg, prompt_id)
            raise InterruptedError('已停止 9B 改寫。')
        entry = wait_prompt(cfg, prompt_id)
        if stopped.is_set():
            raise InterruptedError('已停止 9B 改寫。')
        outputs = entry.get('outputs', {})
        text = _after_thinking(_preview_text(outputs, 'result'))
        if text:
            return text
        if 'thinking_preview' in graph:
            thinking = _preview_text(outputs, 'thinking_preview')
            final_status = '空白' if text is not None else '讀不到預覽欄位'
            thinking_status = f'{len(thinking)} 字' if thinking is not None else '讀不到預覽欄位'
            raise _EmptyRewrite(f'本地 9B 改寫回傳空白。正式稿端：{final_status}；'
                                f'思考端：{thinking_status}。ComfyUI 任務 ID：{prompt_id}',
                                thinking_only=text == '' and bool(thinking))
        raise _EmptyRewrite(f'本地 9B 改寫回傳空白。ComfyUI 任務 ID：{prompt_id}')
    finally:
        if prompt_id is not None and (observe := cfg.get('_director9b_progress')):
            # Monitoring must not break cleanup or turn a valid draft into an error.
            try:
                director_meter.record_progress(meter_call, observe(prompt_id))
            except Exception:
                pass
        with _REWRITE_PROMPT_LOCK:
            if prompt_id is not None and _REWRITE_PROMPT_ID == prompt_id:
                _REWRITE_PROMPT_ID = None
        for name in names:
            (Path(cfg['comfy_input_dir'])/name).unlink(missing_ok=True)
        if entry is not None and cfg.get('free_after_rewrite', True):
            director_meter.mark(meter_call, stage='unloading')
            comfy(cfg, '/free', {'unload_models': True, 'free_memory': True})


def upload_comfy_image(cfg, name, data, content_type):
    boundary = uuid.uuid4().hex
    header = (f'--{boundary}\r\nContent-Disposition: form-data; name="image"; '
              f'filename="{name}"\r\nContent-Type: {content_type}\r\n\r\n')
    body = header.encode() + data + f'\r\n--{boundary}--\r\n'.encode()
    request = urllib.request.Request(cfg['comfy_url'].rstrip('/') + '/upload/image',
        data=body, headers={'Content-Type': f'multipart/form-data; boundary={boundary}'})
    with urllib.request.urlopen(request, timeout=30) as response:
        uploaded = json.load(response)
    return '/'.join(filter(None, (uploaded.get('subfolder'), uploaded['name'])))
