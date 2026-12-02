"""Batch H3 6-section prompt pre-writing and whole-song 27B Thinking scan."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from banana_mv import director35, dual_director, whole_song
from banana_mv.scene_state import SceneStateError, atomic_json, parse_object

BATCH_SIZE = 3
SCAN_CONTEXT_LIMIT = 32704
SCAN_OUTPUT_RESERVE = 4096
SCAN_REPAIR_VERSION = 2  # Invalidates checkpoints that accepted a rewrite without confirming repair.


def _is_continuation(mode: str) -> bool:
    return mode in {'chain', 'chain5'}


def _chunk_batches(segments: list[dict], batch_size: int = BATCH_SIZE) -> list[list[dict]]:
    return [segments[i:i + batch_size] for i in range(0, len(segments), batch_size)]


def _segment_prompt_path(work: Path, index: int) -> Path:
    return work / f'{index:02d}_prompt_v1.txt'


def _already_prewritten(job: dict, seg: dict, work: Path) -> bool:
    path = _segment_prompt_path(work, seg['index'])
    return path.is_file() and bool(path.read_text(encoding='utf-8').strip())


def prewrite_all_h3_prompts(
    cfg: dict,
    job: dict,
    original: list,
    work: Path,
    rewrite,
    *,
    write_state=None,
    cancelled=None,
    progress=None,
) -> list[dict]:
    """Pre-write all segments' H3 6-section prompts in 3-segment batches using warm 27B.

    Returns a list of segments that failed 27B and need deferred 9B fallback after 27B unloads.
    """
    req = job['request']
    segments = job['segments']
    batches = _chunk_batches(segments, BATCH_SIZE)
    total = len(segments)
    deferred_9b: list[dict] = []
    completed = sum(1 for s in segments if _already_prewritten(job, s, work))

    for batch_idx, batch in enumerate(batches):
        if cancelled and cancelled():
            raise InterruptedError('已停止 27B 批次預寫 H3 提示詞。')
        for seg in batch:
            if cancelled and cancelled():
                raise InterruptedError('已停止 27B 批次預寫 H3 提示詞。')
            i = seg['index']
            if _already_prewritten(job, seg, work):
                seg['prompt'] = _segment_prompt_path(work, i).read_text(encoding='utf-8')
                continue

            has_tail = _is_continuation(req.get('mode', '')) and i > 0
            overlap = 5 if (req.get('mode') == 'chain5' and i > 0) else 0
            if overlap:
                seg['handoff_overlap_frames'] = overlap
            if i > 0:
                seg['previous_end_state'] = segments[i - 1].get('end_state')

            if write_state:
                job['batch_h3_progress'] = {
                    'phase': 'prewriting',
                    'completed': completed,
                    'total': total,
                    'batch': batch_idx + 1,
                    'total_batches': len(batches),
                    'current_clip': i + 1,
                }
                write_state(job)

            try:
                # Pass tail=True/False so native_segment knows whether <Picture 1> is
                # the preceding frame and shifts character pictures by +1.
                prompt = dual_director.native_segment(
                    req, seg, original, has_tail, cfg, rewrite, progress=progress, cancelled=cancelled,
                )
            except InterruptedError:
                raise
            except (ValueError, RuntimeError, OSError, SceneStateError) as err:
                if cancelled and cancelled():
                    raise InterruptedError('已停止 27B 批次預寫 H3 提示詞。') from err
                seg['_deferred_9b_reason'] = str(err)[:400]
                deferred_9b.append(seg)
                continue

            seg['prompt'] = prompt
            _segment_prompt_path(work, i).write_text(prompt, encoding='utf-8')
            seg['prompt_profile'] = {
                'source': 'whole_song_native_27b',
                'batch_index': batch_idx,
            }
            seg.pop('refresh_prompt', None)
            completed += 1
            if write_state:
                job['batch_h3_progress'] = {
                    'phase': 'prewriting',
                    'completed': completed,
                    'total': total,
                    'batch': batch_idx + 1,
                    'total_batches': len(batches),
                    'current_clip': i + 1,
                }
                write_state(job)

    return deferred_9b


def _build_scan_prompt(segments: list[dict]) -> str:
    items = []
    for seg in segments:
        plan = seg.get('director_plan') or {}
        items.append({
            'clip_index': seg['index'],
            'time_window': f"{seg.get('start', 0):.2f}s - {seg.get('start', 0) + seg.get('seconds', 0):.2f}s",
            'planned_shots': whole_song.shot_text(plan.get('shots', []), include_bindings=True)
            if plan.get('shots') else plan.get('event', ''),
            'h3_prompt': seg.get('prompt', ''),
        })
    return (
        'You are the chief MV continuity & binding auditor. '
        'Compare each clip\'s planned_shots against its generated h3_prompt.\n'
        'Flag ONLY objective errors:\n'
        '1. Wrong <Picture N> / <Subject N> / character binding, or treating <Picture 1> (preceding frame) as a character.\n'
        '2. Omitted or duplicated key story events across clip boundaries.\n'
        '3. Broken cross-clip continuity or vocal lip-sync outside the clip time window.\n'
        'Do NOT flag creative camera angles, lens choices, or choreography.\n'
        'Return ONLY a JSON object: {"issues": [{"clip_index": <int>, "reason": "<str>", "fixed_facts": "<str>"}]}.\n'
        'If there are no objective errors, return {"issues": []}.\n\n'
        + json.dumps(items, ensure_ascii=False, indent=2)
    )


def _run_scan_call(cfg: dict, rewrite, job_id: str, prompt: str) -> list[dict]:
    scan_cfg = dict(cfg, rewriter=dict(cfg.get('rewriter', {}), thinking=True))
    raw = rewrite(
        scan_cfg,
        'You are a strict, objective MV continuity auditor. Output valid JSON only.',
        [('text', prompt)],
        job_id,
    )
    parsed = parse_object(raw)
    issues = parsed.get('issues', [])
    if not isinstance(issues, list):
        return []
    return [item for item in issues if isinstance(item, dict) and 'clip_index' in item]


def scan_and_repair_whole_song(
    cfg: dict,
    job: dict,
    original: list,
    work: Path,
    rewrite,
    *,
    write_state=None,
    cancelled=None,
    progress=None,
) -> dict:
    """Scan all pre-written H3 prompts with warm 27B Thinking and repair only flagged clips."""
    req = job['request']
    segments = [s for s in job['segments'] if s.get('prompt')]
    if not segments:
        return {'status': 'skipped', 'issues': [], 'repaired_clips': []}

    checkpoint_path = work / 'whole_song_scan_checkpoint.json'
    try:
        checkpoint = json.loads(checkpoint_path.read_text(encoding='utf-8'))
    except (FileNotFoundError, ValueError):
        checkpoint = {}
    prior_repairs = checkpoint.get('repairs', {})
    scan_segments = []
    for seg in segments:
        repaired = prior_repairs.get(str(seg['index']))
        if repaired and seg['prompt'] == repaired['result']:
            seg = dict(seg, prompt=repaired['original'])
        scan_segments.append(seg)

    scan_prompt = _build_scan_prompt(scan_segments)
    fingerprint = hashlib.sha256(scan_prompt.encode('utf-8')).hexdigest()
    if checkpoint.get('fingerprint') != fingerprint or checkpoint.get('repair_version') != SCAN_REPAIR_VERSION:
        checkpoint = {'fingerprint': fingerprint, 'repair_version': SCAN_REPAIR_VERSION,
                      'batches': [], 'repairs': {}}
    if len(scan_segments) > 3 or (len(scan_segments) > 1 and len(scan_prompt) > 24000):
        # Keep one overlapping clip for boundary checks, omitting a redundant
        # final window when its only clip was already in the previous window.
        windows = [scan_segments[start:start + 3] for start in range(0, len(scan_segments) - 1, 2)]
    else:
        windows = [scan_segments]

    def report_progress(phase, **fields):
        if write_state:
            job['batch_h3_progress'] = {'phase': phase, **fields}
            write_state(job)

    batches = checkpoint['batches']
    for number, chunk in enumerate(windows):
        if cancelled and cancelled():
            raise InterruptedError('已停止 27B 全曲掃描。')
        if number < len(batches):
            continue
        report_progress('scanning', completed=number, total=len(windows),
                        current_clip=chunk[0]['index'] + 1, last_clip=chunk[-1]['index'] + 1)
        indices = {seg['index'] for seg in chunk}
        result = _run_scan_call(cfg, rewrite, job['id'], _build_scan_prompt(chunk))
        batches.append([issue for issue in result
                        if type(issue['clip_index']) is int and issue['clip_index'] in indices])
        atomic_json(checkpoint_path, checkpoint)

    issues_by_clip = {}
    for batch in batches:
        for issue in batch:
            issues_by_clip.setdefault(issue['clip_index'], []).append(issue)
    # Keep independent findings from overlapping scan windows. A segment may
    # violate both its picture binding and an adjacent shot transition.
    issues = [issue for batch in batches for issue in batch]
    repaired_clips: list[int] = []
    seg_by_idx = {s['index']: s for s in segments}
    originals_by_idx = {s['index']: s['prompt'] for s in scan_segments}
    for number, idx in enumerate(issues_by_clip):
        if cancelled and cancelled():
            raise InterruptedError('已停止 27B 全曲修補。')
        seg = seg_by_idx[idx]
        saved = checkpoint['repairs'].get(str(idx))
        if saved and saved.get('verified'):
            seg['prompt'] = saved['result']
            path = _segment_prompt_path(work, idx)
            if not path.is_file() or path.read_text(encoding='utf-8') != saved['result']:
                path.write_text(saved['result'], encoding='utf-8')
            repaired_clips.append(idx)
            continue
        report_progress('repairing', completed=number, total=len(issues_by_clip), current_clip=idx + 1)
        findings = issues_by_clip[idx]
        reason = '\n'.join(f"{number}. {item.get('reason', '')}" for number, item in enumerate(findings, 1))
        fixed_facts = '\n'.join(f"{number}. {item.get('fixed_facts', '')}" for number, item in enumerate(findings, 1))
        has_tail = _is_continuation(req.get('mode', '')) and idx > 0
        repair_seg = dict(
            seg,
            director_plan=dict(
                seg.get('director_plan') or {},
                repair_note=f'GLOBAL SCAN REPAIR: {reason}\nFIXED FACTS: {fixed_facts}',
            ),
        )
        repaired_prompt = dual_director.native_segment(
            req, repair_seg, original, has_tail, cfg, rewrite, progress=progress,
        )
        if repaired_prompt.strip() == originals_by_idx[idx].strip():
            raise SceneStateError(
                f'ACT {idx + 1:02d} 27B 掃描指出問題，但修稿與原稿完全相同；停止標記已修復。'
            )
        # Verify the actual rewritten H3 against neighboring ACTs, not the
        # writer's self-declared success. Preserve the original until approved.
        check_chunk = [dict(other, prompt=repaired_prompt if other['index'] == idx else other['prompt'])
                       for other in segments if abs(other['index'] - idx) <= 1]
        remaining = _run_scan_call(cfg, rewrite, job['id'], _build_scan_prompt(check_chunk))
        unresolved = [item for item in remaining if item.get('clip_index') == idx]
        if unresolved:
            problems = '; '.join(str(item.get('reason', '')) for item in unresolved)
            raise SceneStateError(f'ACT {idx + 1:02d} 修稿後 27B 再掃描仍有問題：{problems[:600]}')
        checkpoint['repairs'][str(idx)] = {'original': originals_by_idx[idx], 'result': repaired_prompt,
                                           'verified': True}
        atomic_json(checkpoint_path, checkpoint)
        seg['prompt'] = repaired_prompt
        _segment_prompt_path(work, idx).write_text(repaired_prompt, encoding='utf-8')
        repaired_clips.append(idx)

    report = {
        'status': 'repaired' if repaired_clips else 'clean',
        'issues': issues,
        'repaired_clips': repaired_clips,
    }
    (work / 'whole_song_scan_report.json').write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8',
    )
    if write_state:
        job['whole_song_scan'] = report
        job['batch_h3_progress'] = {
            'phase': 'done',
            'completed': len(job['segments']),
            'total': len(job['segments']),
            'repaired_clips': repaired_clips,
        }
        write_state(job)
    return report
