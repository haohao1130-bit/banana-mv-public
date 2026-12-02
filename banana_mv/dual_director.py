"""Opt-in second director: local 9B adds shot detail without replacing the 35B plan."""
import json
import re
import uuid

from banana_mv.lyrics_reference import clean_lyric_output, excerpt, vocal_timeline
from banana_mv.scene_state import SceneStateError, digest, parse_object
from banana_mv import whole_song
from banana_mv.shooting_rules import PHYSICAL_VISUAL_EN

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
    from banana_mv import services
    if services.PORT == 8193 and (cfg.get('director35') or {}).get('engine') == 'bonsai-27b':
        return cfg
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
        if attempt == 0 and req.get('director_engine') == 'bonsai-27b':
            server = cfg.get('_director35_server')
            lab = getattr(server, 'lab', None) if server is not None else None
            if lab is not None and getattr(lab, 'BASE', None):
                from banana_mv import director_agent
                qc = director_agent.audit_9b_details(lab, task['shots'], details)
                if not qc.get('approved', True) and qc.get('feedback'):
                    error = SceneStateError(f'27B 審片退件：{qc["feedback"]}')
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
    return (req.get('single_director_27b') is True or
            (req.get('dual_director') is True and req.get('dual_director_version') == NATIVE_VERSION))


def native_config(cfg):
    from banana_mv import services
    if services.PORT == 8193 and (cfg.get('director35') or {}).get('engine') == 'bonsai-27b':
        return cfg
    result = dict(cfg)
    result.pop('director35', None)
    result.pop('_director35_server', None)
    # The 35B UI thinking/budget must not leak into the 9B stage. Restore
    # the same saved local rewriter settings as an ordinary non-thinking job.
    result['rewriter'] = dict(services.load_config()['rewriter'], thinking=False)
    result['free_after_rewrite'] = True
    return result


def single_27b_config(cfg):
    """One-model H3 writer: preserve Bonsai transport, use official six-field guide."""
    if cfg.get('director35', {}).get('engine') != 'bonsai-27b':
        raise SceneStateError('27B 當段寫稿缺少 Bonsai 模型設定。')
    result = dict(cfg)
    result.pop('_director35_server', None)  # Whole-song warm session must be gone before H3.
    result['_native_h3_27b'] = True
    result['rewriter'] = dict(cfg['rewriter'], thinking=True)
    return result


def _native_shot_span(prompt, number):
    from banana_mv.director_shoot import CLOCK
    opening = re.search(r'(?m)^detailed_description:', prompt)
    closing = re.search(r'(?m)^overall_soundscape:', prompt)
    if opening and closing:
        marker = re.compile(r'(?m)^\[Shot (\d+)\][ \t]*')
        labels = list(marker.finditer(prompt, opening.end(), closing.start()))
        for i, label in enumerate(labels):
            if int(label[1]) == number:
                end = labels[i + 1].start() if i + 1 < len(labels) else closing.start()
                start = label.end()
                if clock := CLOCK.match(prompt[start:end]):
                    start += clock.end()
                return start, start + len(prompt[start:end].rstrip())
    raise SceneStateError(f'審片找不到第 {number} 鏡的內容。')


def _replace_native_shot(original, revised, number):
    start, stop = _native_shot_span(original, number)
    revised_start, revised_stop = _native_shot_span(revised, number)
    old, new = original[start:stop], revised[revised_start:revised_stop]
    refs = re.compile(r'<(?:Subject|Picture|Video|Audio) \d+>', re.I)
    if not new or old == new or {v.lower() for v in refs.findall(new)} != {v.lower() for v in refs.findall(old)}:
        raise SceneStateError(f'第 {number} 鏡修稿未修改內容或改動了素材綁定。')
    focal_length = re.compile(r'\b(\d+(?:\.\d+)?)\s*mm\b', re.I)
    if set(focal_length.findall(old)) != set(focal_length.findall(new)):
        raise SceneStateError(f'第 {number} 鏡修稿改動了焦段。')
    return original[:start] + new + original[stop:]


def native_segment(req, segment, originals, tail, cfg, rewrite, progress=None, cancelled=None):
    """Adapt a saved 35B slot to the existing native clip-writer contract."""
    from banana_mv.shoot_plan import write_shoot_prompt
    source = segment['director_plan']
    # Keep the authoritative plan immutable for review, resume and retakes.
    # The local event explicitly retains its camera plan and clip-local cuts.
    from banana_mv.commission_guard import role_pictures
    from banana_mv.continuity import reference_names
    event = ('35B SHOOTING PLAN FOR THIS CLIP ONLY. Preserve the planned '
             'shot count, order, cut times, visible cast, scene, action and vocal handoffs. '
             'Implement these directions as one concise native H3 prompt; do not '
             'append a paraphrase or replay an action. Only add useful physical '
             'detail within the planned shot. Times are source-clip local; Python '
             'adds any overlapping opening frames later. Do not add a separate '
             'continuity shot. If the planned opening cuts to a new location, '
             'honor that hard cut instead of carrying motion into a different scene.\n')
    event += PHYSICAL_VISUAL_EN + '\n'
    # Canonicalize role-first explicit bindings for the ordinary writer's
    # name-based reference handling without modifying the saved shared setup.
    fixed = whole_song._original_picture_tags(
        whole_song.flatten_setup_headings(segment.get('fixed_reference_settings', '')), len(originals))
    fixed = re.sub(r'(?m)^([ \t]*<Picture \d+>[ \t]*)[=＝][ \t]*(S[1-9]\d*)[ \t]*[=＝][ \t]*([^：:\n=＝]+)(?=[:：]|$)',
                   lambda m: m[1] + ' = ' + m[3].strip() + ' = ' + m[2], fixed)
    names = reference_names(fixed)
    roles = role_pictures(fixed)
    if roles:
        event += ('Role labels in the plan identify performers, not speech tags: ' +
                  '; '.join(role + ' = ' + picture + ' (' +
                            names.get(int(re.search(r'\d+', picture)[0]), role) + ')'
                            for role, picture in roles.items()) + '.\n')
    table = whole_song._cast_reference_table(fixed)
    local_shots = [dict(shot, **{
        key: re.sub(r'<Subject (\d+)>', r'S\1',
                    whole_song._compile_shot_field(shot.get(key, ''), *table, len(originals)))
        for key in ('bindings', 'visual')
    }) for shot in source['shots']]
    event += whole_song.shot_text(local_shots, include_bindings=True)
    candidate = dict(segment, fixed_reference_settings=fixed,
                     director_plan=dict(source, event=event, handoff_version=1))
    # Whole-song Thinking findings must reach the actual H3 writer. The planned
    # shots remain authoritative; the previous H3 draft is repair context only.
    if source.get('repair_note'):
        candidate['scan_repair_note'] = source['repair_note']
        candidate['scan_repair_previous_h3'] = segment.get('prompt', '')
    single_27b = req.get('single_director_27b') is True
    local_req = dict(req, director_engine='bonsai-27b' if single_27b else '9b',
                     rewriter_thinking=single_27b, lean_commission=True, story_plan=False,
                     shared_setup=fixed or req.get('shared_setup', ''))
    writer_cfg = single_27b_config(cfg) if single_27b else native_config(cfg)
    try:
        prompt = write_shoot_prompt(writer_cfg, local_req, candidate, originals, tail, rewrite, progress)
    except (ValueError, RuntimeError, OSError) as original_error:
        from banana_mv import services
        if (cancelled and cancelled()) or (getattr(services, '_REWRITE_STOP', None) and services._REWRITE_STOP.is_set()):
            raise InterruptedError('已停止 27B 寫稿。') from original_error
        if not single_27b or services.PORT == 8193:
            raise
        # 9B is a bounded backup, never an additional successful-path director.
        backup_req = dict(local_req, director_engine='9b', rewriter_thinking=False)
        try:
            prompt = write_shoot_prompt(native_config(cfg), backup_req, candidate,
                                        originals, tail, rewrite, progress)
        except (ValueError, RuntimeError, OSError) as backup_error:
            raise SceneStateError(
                f'Bonsai 27B 與 9B 備援都未能交稿：27B={original_error}; 9B={backup_error}'
            ) from backup_error
        segment['writer_fallback'] = {'engine': '9b', 'reason': str(original_error)[:400]}
    if not single_27b and req.get('director_engine') == 'bonsai-27b' and cfg.get('director35'):
        from banana_mv.director_agent import audit_native_prompt

        def report(status, **detail):
            entry = {'clip_index': segment['index'], 'status': status, **detail}
            segment['director_agent_audit'] = entry
            if progress:
                progress({'director_agent_review': entry})

        report('reviewing')
        try:
            rejection = audit_native_prompt(cfg, segment, prompt, rewrite)
            if rejection:
                shot, feedback = rejection
                first = 2 if tail and segment.get('handoff_overlap_frames') else 1
                if not first <= shot < first + len(local_shots):
                    raise SceneStateError('Bonsai 審稿回傳了不存在或屬於接續影格的鏡號。')
        except SceneStateError as error:
            report('unavailable', feedback=str(error)[:500])
        except (OSError, RuntimeError) as error:
            report('unavailable', feedback=str(error)[:500])
            raise
        else:
            if rejection:
                report('rejected', shot=shot, feedback=feedback)
                # The native writer numbers only authored shots before Python adds overlap.
                authored_number = shot - first + 1
                corrections = (f'\nBonsai review rejected native [Shot {authored_number}] only. '
                               'Preserve its lens, camera position, cut, cast, bindings and blocking. '
                               'Correct only the conflict below, and return the normal complete draft.\n'
                               + feedback)
                repair = dict(candidate, director_plan=dict(candidate['director_plan'],
                                                             event=event + corrections))
                try:
                    revised = write_shoot_prompt(writer_cfg, local_req, repair,
                                                 originals, tail, rewrite, progress)
                    prompt = _replace_native_shot(prompt, revised, shot)
                except (ValueError, RuntimeError) as error:
                    report('repair_failed', shot=shot, feedback=str(error)[:500])
                    raise
                report('revised', shot=shot, feedback=feedback)
            else:
                report('approved')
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
                                     source=('whole_song_fallback_9b' if segment.get('writer_fallback')
                                             else 'whole_song_native_27b') if single_27b
                                             else 'dual_director_native_9b',
                                     upstream_engine=req.get('director_engine', '35b'))
    return prompt


def finalize_native_shots(prompt, shots, overlap):
    """Keep native 9B prose, but Python owns the saved 35B cut clock."""
    from banana_mv.direction_contract import validate_h3_sections
    from banana_mv.director_shoot import CLOCK
    validate_h3_sections(prompt)
    start = re.search(r'(?m)^\s*detailed_description\s*:', prompt).end()
    stop = re.search(r'(?m)^\s*overall_soundscape\s*:', prompt[start:]).start() + start
    body = prompt[start:stop].strip()
    labels = list(re.finditer(r'\[Shot\s+(\d+)\]', body, re.I))
    if not labels and len(shots) == 1 and body:
        style, visuals = '', [body]
    else:
        if len(labels) != len(shots) or [int(m[1]) for m in labels] != list(range(1, len(shots)+1)):
            raise SceneStateError(f'9B must keep all {len(shots)} planned shots in order, without additional cuts.')
        style = body[:labels[0].start()].strip()
        visuals = []
        for i, mark in enumerate(labels):
            text = body[mark.end():labels[i+1].start() if i+1 < len(labels) else len(body)].strip()
            if clock := CLOCK.match(text):
                text = text[clock.end():].strip()
            if not text or re.match(r'^At\s+\d', text, re.I):
                raise SceneStateError(f'9B shot {i+1} has empty prose or an invalid cut clock.')
            visuals.append(text)
    # Only the native writer's visual prose survives; no copy of 35B or V1
    # detail prose is appended. Exact planned frames and overlap are mechanical.
    rows = [dict(shot, visual=visual, bindings='') for shot, visual in zip(shots, visuals)]
    compiled = whole_song.shot_text(rows, overlap)
    return prompt[:start] + '\n' + (style + '\n' if style else '') + compiled + '\n\n' + prompt[stop:].lstrip()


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
