"""Read-only 9B call telemetry. No model calls, prompt changes or GPU queries."""
import re
import threading
import time
import uuid

_LOCK = threading.Lock()
_STATE = {}


def with_context(cfg, **fields):
    """Enrich only a scoped clip call, without changing the model config."""
    if '_director9b_context' not in cfg:
        return cfg
    return dict(cfg, _director9b_context=dict(cfg['_director9b_context'], **fields))


def clip_config(cfg, req, segment, originals, tail):
    from banana_mv.dual_director import native_mode
    dual = native_mode(req)
    return dict(cfg, _director9b_context={
        'scope': uuid.uuid4().hex,
        'clip_index': segment.get('index'),
        'clip_total': segment.get('segment_count'),
        'source': 'dual_native' if dual else 'clip',
        'reference_images': len(originals) if isinstance(originals, list) else 1,
        'continuity_frames': int(bool(tail)),
        'expected_shots': len(segment.get('director_plan', {}).get('shots', [])) if dual else None,
        'overlap_shot': bool(dual and tail and segment.get('handoff_overlap_frames')),
    })


def begin(cfg, system, parts, job_id):
    context = cfg.get('_director9b_context', {})
    group = context.get('scope') or job_id
    rw = cfg.get('rewriter', {})
    now = time.monotonic()
    call = uuid.uuid4().hex
    with _LOCK:
        same = _STATE.get('_group') == group
        calls = _STATE.get('attempt', 0) + 1 if same else 1
        clip_started = _STATE.get('_clip_started', now) if same else now
        _STATE.clear()
        _STATE.update({k: v for k, v in context.items() if k not in ('scope', 'overlap_shot')})
        _STATE.update(_group=group, _call=call, _started=now, _clip_started=clip_started,
                      engine='9b', active=True, stage='loading', started_at=now,
                      source=context.get('source', 'rewrite'), model=rw.get('model'),
                      thinking=rw.get('thinking'), mtp=rw.get('mtp'), budget=rw.get('max_length'),
                      attempt=calls, image_count=sum(kind == 'image' for kind, _ in parts),
                      input_chars=len(system) + sum(len(value) for kind, value in parts if kind == 'text'))
    return call


def mark(call, **fields):
    with _LOCK:
        if _STATE.get('_call') == call:
            _STATE.update(fields)


def record_progress(call, progress):
    if progress:
        mark(call, **_progress_fields(progress))


def _progress_fields(progress):
    fields = {'generated': progress['value'], 'generation_max': progress['max']}
    if progress.get('done', 0) > 0 and progress.get('elapsed', 0) > 0:
        fields['generation_rate'] = progress['done'] / progress['elapsed']
    return fields


def finish_call(call, stage, raw=None):
    with _LOCK:
        if _STATE.get('_call') != call:
            return
        now = time.monotonic()
        scoped = 'clip_index' in _STATE
        _STATE.update(stage='checking' if stage == 'done' and scoped else stage,
                      active=stage == 'done' and scoped,
                      elapsed_s=round(now - _STATE['_started'], 1),
                      clip_elapsed_s=round(now - _STATE['_clip_started'], 1))
        if isinstance(raw, str):
            _STATE['raw_chars'] = len(raw)


def finish_clip(cfg, segment, stage, prompt=None):
    context = cfg.get('_director9b_context', {})
    with _LOCK:
        if not context.get('scope') or _STATE.get('_group') != context['scope']:
            return
        _STATE.update(active=False, stage=stage,
                      clip_elapsed_s=round(time.monotonic() - _STATE['_clip_started'], 1))
        if stage == 'done' and isinstance(prompt, str):
            repair = segment.get('prompt_reference_repair') or {}
            if repair.get('status') == 'fallback':
                _STATE['stage'] = 'fallback'
            _STATE['final_chars'] = len(prompt)
            count = len(re.findall(r'\[Shot\s+\d+\]', prompt, re.I))
            if count:
                _STATE['written_shots'] = count - int(context.get('overlap_shot', False))
            if isinstance(segment.get('writer_rejections'), list):
                _STATE['rejections'] = len(segment['writer_rejections'])
            if isinstance(segment.get('commission_guard_warnings'), list):
                _STATE['warnings'] = len(segment['commission_guard_warnings'])
            if 'removed_spans' in (segment.get('lyric_reference_cleanup') or {}):
                _STATE['lyric_spans_removed'] = segment['lyric_reference_cleanup']['removed_spans']
        segment['director9b_telemetry'] = _public(_STATE)


def _public(state):
    return {key: value for key, value in state.items()
            if not key.startswith('_') and key not in ('prompt_id', 'started_at')}


def snapshot(live=None):
    with _LOCK:
        state = dict(_STATE)
    if not state:
        return {}
    if state.get('active'):
        now = time.monotonic()
        if state['stage'] != 'checking':
            state['elapsed_s'] = round(now - state['_started'], 1)
        state['clip_elapsed_s'] = round(now - state['_clip_started'], 1)
        if state['stage'] == 'queued' and live is not None and state.get('prompt_id'):
            progress = live.rewrite_snapshot(state['prompt_id'])
            if progress:
                state['stage'] = 'writing'
                state.update(_progress_fields(progress))
    return dict(_public(state), started_at=state['started_at'])


def current(large, small):
    """Active engine first; otherwise keep the latest real call visible."""
    upstream = (large or {}).get('engine') or '35b'
    candidates = [dict(info, engine=engine) for info, engine in ((large, upstream), (small, '9b'))
                  if info.get('stage')]
    if not candidates:
        return {}
    result = max(candidates, key=lambda info: (bool(info.get('active')), info.get('started_at', 0)))
    result.pop('started_at', None)
    return result
