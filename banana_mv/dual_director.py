"""Opt-in second director: local 9B adds shot detail without replacing the 35B plan."""
import json
import re
import uuid

from banana_mv.lyrics_reference import clean_lyric_output, excerpt, vocal_timeline
from banana_mv.scene_state import SceneStateError, digest, parse_object
from banana_mv import whole_song

VERSION = 1
SYSTEM = """You are BANANAMV's H3 local shot-detail director. The supplied 35B
shot plan is final. You see exactly one clip, not the whole story. Output one
JSON object only: {"details":[{"index":1,"detail":"one or two concrete English
sentences"}, ...]}. Return one row for every supplied shot in the same order.
Python retains the original shot text and appends your detail; never translate
or rewrite the entire shot. Add only useful, physically visible micro-details
that implement the existing choreography, staging, camera and emotion:
weight transfer, anticipation and follow-through, gaze, reactions, fabric and
hair inertia, camera parallax, focus or light on existing surfaces. Keep motion
at the authored tempo. Do not invent movement, new dance steps, new cuts,
new framing, lens, camera route, events, cast, wardrobe, props, new dialogue,
singing or sound. Preserve existing direction, timing and end-state. Do not
repeat existing prose. Use only roles already explicitly named in that shot;
do not output picture references, subject tags, shot labels, timecodes,
lyrics, headings or notes. If no useful compatible detail remains, return
an empty detail for that shot. The source audio/vocal schedule is fixed."""

ROLE = re.compile(r'(?<![A-Za-z0-9_])S([1-9]\d*)(?![A-Za-z0-9_])', re.I)
FORBIDDEN = re.compile(
    r'<|>|\[|\]|(?:picture|image|subject|圖片|圖像)\s*\d+|'
    r'\bshot\s*\d+|\b\d{1,2}:\d{2}(?:[.,]\d+)?|'
    r'(?m:^|\n)\s*(?:summary|dialogue|soundscape|detailed_description)\s*:',
    re.I,
)


def nine_config(cfg):
    """Never let a saved 35B config select 35B for the second director."""
    result = dict(cfg)
    result.pop('director35', None)
    result.pop('_director35_server', None)
    result['rewriter'] = dict(cfg['rewriter'], thinking=False, max_length=4096,
                              temperature=0.4, top_p=0.8)
    # Use the established 9B unload path on every completed request.
    result['free_after_rewrite'] = True
    return result


def commission(req, segment):
    row = segment['director_plan']
    return {
        'version': VERSION,
        'duration': segment['seconds'],
        'shared_setup': segment.get('fixed_reference_settings', ''),
        'vocal_timeline': vocal_timeline(excerpt(req, segment)),
        'shots': [{'index': i, **{k: shot[k] for k in
                   ('frame', 'frames', 'mode', 'bindings', 'visual')}}
                  for i, shot in enumerate(row['shots'], 1)],
    }


def validate_details(raw, task, req):
    data = parse_object(raw)
    details = data.get('details')
    if not isinstance(details, list) or len(details) != len(task['shots']):
        raise SceneStateError('9B 細節稿鏡數不符。')
    result = []
    for i, (entry, shot) in enumerate(zip(details, task['shots']), 1):
        if (not isinstance(entry, dict) or set(entry) != {'index', 'detail'}
                or type(entry['index']) is not int or entry['index'] != i
                or not isinstance(entry['detail'], str)):
            raise SceneStateError(f'9B 細節稿第 {i} 鏡格式不符。')
        detail = entry['detail'].strip()
        allowed_roles = set(ROLE.findall(shot['bindings'] + ' ' + shot['visual']))
        if (len(detail) > 600 or '\n' in detail or FORBIDDEN.search(detail)
                or set(ROLE.findall(detail)) - allowed_roles):
            raise SceneStateError(f'9B 細節稿第 {i} 鏡新增非法標記或角色，或超過長度。')
        _, removed = clean_lyric_output(detail, req)
        if removed:
            raise SceneStateError(f'9B 細節稿第 {i} 鏡包含歌詞。')
        result.append(detail)
    return result


def with_details(row, details):
    if len(row['shots']) != len(details):
        raise SceneStateError('9B 細節稿與定稿鏡數不符。')
    shots = [dict(shot, visual=shot['visual'] + (' ' + detail if detail else ''))
             for shot, detail in zip(row['shots'], details)]
    return dict(row, shots=shots, event=whole_song.shot_text(shots, include_bindings=True))


def cached_row(req, segment):
    """Use only a cache matching the immutable, clip-local source commission."""
    cache = segment.get('dual_director_cache')
    task = commission(req, segment)
    if not isinstance(cache, dict) or cache.get('input_sha256') != digest(task):
        raise SceneStateError('9B 當段細節稿缺失或與35B定稿不符。')
    details = cache.get('details')
    if not isinstance(details, list):
        raise SceneStateError('9B 當段細節稿不完整。')
    details = validate_details({'details': [{'index': i, 'detail': detail}
                                for i, detail in enumerate(details, 1)]}, task, req)
    row = with_details(segment['director_plan'], details)
    if cache.get('event') != row['event'] or cache.get('content_sha256') != digest(details):
        raise SceneStateError('9B 當段細節稿保存內容不一致。')
    return row


def prepare(cfg, req, segment, work, rewrite, cancelled=None):
    """One bounded 9B request per clip; save raw responses and retry bad format once."""
    if 'dual_director_cache' in segment:
        cached_row(req, segment)
        return False
    task = commission(req, segment)
    error = None
    for attempt in range(2):
        if cancelled and cancelled():
            raise InterruptedError('已停止雙導演細節稿。')
        payload = dict(task)
        if error:
            payload['validation_error'] = str(error)
        raw = rewrite(nine_config(cfg), SYSTEM,
                      [('text', json.dumps(payload, ensure_ascii=False))], uuid.uuid4().hex[:8])
        (work / f"dual_9b_{segment['index'] + 1:02d}_attempt_{attempt + 1}.txt").write_text(
            str(raw), encoding='utf-8')
        if cancelled and cancelled():
            raise InterruptedError('已停止雙導演細節稿。')
        try:
            details = validate_details(raw, task, req)
        except (ValueError, SceneStateError) as failure:
            error = failure
            continue
        row = with_details(segment['director_plan'], details)
        segment['dual_director_cache'] = {
            'input_sha256': digest(task), 'content_sha256': digest(details),
            'details': details, 'event': row['event'], 'attempts': attempt + 1,
        }
        return True
    raise SceneStateError(f'第 {segment["index"] + 1} 段 9B 細節稿失敗（已重試一次）：{error}')


# V1 remains readable for previously approved and promoted projects. New
# projects use the native Ref2VA writer, after the actual previous clip exists.
NATIVE_VERSION = 2


def native_mode(req):
    return req.get('dual_director') is True and req.get('dual_director_version') == NATIVE_VERSION


def native_config(cfg):
    from banana_mv import services
    result = dict(cfg)
    result.pop('director35', None)
    result.pop('_director35_server', None)
    # The 35B UI thinking/budget must not leak into the 9B stage. Restore
    # the same saved local rewriter settings as an ordinary non-thinking job.
    result['rewriter'] = dict(services.load_config()['rewriter'], thinking=False)
    result['free_after_rewrite'] = True
    return result


def native_segment(req, segment, originals, tail, cfg, rewrite, progress=None):
    """Adapt a saved 35B slot to the existing native clip-writer contract."""
    from banana_mv.shoot_plan import write_shoot_prompt
    source = segment['director_plan']
    # Keep the authoritative plan immutable for review, resume and retakes.
    # The local event explicitly retains its camera plan and clip-local cuts.
    event = ('35B APPROVED SHOOTING PLAN FOR THIS CLIP ONLY. Preserve the planned '
             'shot order, cut times, visible cast, scene, action and vocal handoffs. '
             'Implement these directions as one concise native H3 prompt; do not '
             'append a paraphrase or replay an action. Only add useful physical '
             'detail within the planned shot.\\n' +
             whole_song.shot_text(source['shots'], include_bindings=True))
    # Canonicalize role-first explicit bindings for the ordinary writer's
    # name-based reference handling without modifying the saved shared setup.
    fixed = re.sub(r'(?m)^(\\s*<Picture \\d+>\\s*)[=＝]\\s*(S[1-9]\\d*)\\s*[=＝]\\s*([^：:\\n=＝]+)(?=[:：]|$)',
                   lambda m: m[1] + ' = ' + m[3].strip() + ' = ' + m[2],
                   segment.get('fixed_reference_settings', ''))
    candidate = dict(segment, fixed_reference_settings=fixed,
                     director_plan=dict(source, event=event, handoff_version=1))
    local_req = dict(req, director_engine='9b', rewriter_thinking=False,
                     lean_commission=True, story_plan=False,
                     shared_setup=fixed or req.get('shared_setup', ''))
    prompt = write_shoot_prompt(native_config(cfg), local_req, candidate,
                                originals, tail, rewrite, progress)
    # Copy only writer diagnostics/state, never the temporary adapter plan.
    for key in ('director_mode', 'body_form', 'motion_frames_to_9b',
                'withheld_pictures', 'commission_words', 'writer_rejections',
                'commission_guard_warnings', 'commission_guard_errors',
                'lyric_reference_cleanup', 'end_state', 'prompt_profile'):
        if key in candidate:
            segment[key] = candidate[key]
        else:
            segment.pop(key, None)
    segment['prompt_profile'] = dict(segment.get('prompt_profile', {}),
                                     source='dual_director_native_9b')
    return prompt


def upgrade_unapproved(job):
    """Resume unfinished V1 work with V2; never mutate an approved recipe."""
    req = job['request']
    if (not req.get('dual_director') or native_mode(req) or
            req.get('prompt_source_job') or req.get('plan_review') or
            job.get('plan_approved')):
        return False
    req.update(dual_director_version=NATIVE_VERSION, lean_commission=True)
    job.pop('dual_director_progress', None)
    for seg in job['segments']:
        if 'dual_director_cache' in seg:
            seg['legacy_dual_director_cache'] = seg.pop('dual_director_cache')
        if seg.get('status') != 'done':
            seg['refresh_prompt'] = True
    return True
