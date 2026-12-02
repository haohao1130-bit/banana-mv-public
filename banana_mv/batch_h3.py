"""Batch H3 6-section prompt pre-writing and whole-song 27B Thinking scan."""
from __future__ import annotations

import json
from pathlib import Path

from banana_mv import director35, dual_director, whole_song
from banana_mv.scene_state import SceneStateError, parse_object

BATCH_SIZE = 3
SCAN_CONTEXT_LIMIT = 32704
SCAN_OUTPUT_RESERVE = 4096


def _is_continuation(mode: str) -> bool:
    return mode in {'chain', 'chain5'}


def _chunk_batches(segments: list[dict], batch_size: int = BATCH_SIZE) -> list[list[dict]]:
    return [segments[i:i + batch_size] for i in range(0, len(segments), batch_size)]


def _segment_prompt_path(work: Path, index: int) -> Path:
    return work / f'{index:02d}_prompt_v1.txt'


def _already_prewritten(job: dict, seg: dict, work: Path) -> bool:
    if seg.get('refresh_prompt'):
        return False
    if seg.get('prompt_profile', {}).get('source') != 'whole_song_native_27b':
        return False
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
                    req, seg, original, has_tail, cfg, rewrite, progress=progress,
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
            'time_window': f"{seg.get('start', 0):.2f}s - {seg.get('end', 0):.2f}s",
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
        prompt,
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

    if write_state:
        job['batch_h3_progress'] = {
            'phase': 'scanning',
            'completed': len(segments),
            'total': len(job['segments']),
        }
        write_state(job)

    scan_prompt = _build_scan_prompt(segments)
    issues: list[dict] = []
    # Chunk into overlapping windows if the song is unusually long for 32K context.
    if len(scan_prompt) // 3 > SCAN_CONTEXT_LIMIT - SCAN_OUTPUT_RESERVE:
        window_size = 8
        step = 6
        seen_clips = set()
        for start in range(0, len(segments), step):
            if cancelled and cancelled():
                raise InterruptedError('已停止 27B 全曲掃描。')
            chunk = segments[start:start + window_size]
            for issue in _run_scan_call(cfg, rewrite, job['id'], _build_scan_prompt(chunk)):
                idx = issue.get('clip_index')
                if idx not in seen_clips:
                    seen_clips.add(idx)
                    issues.append(issue)
    else:
        issues = _run_scan_call(cfg, rewrite, job['id'], scan_prompt)

    repaired_clips: list[int] = []
    seg_by_idx = {s['index']: s for s in job['segments']}
    for issue in issues:
        if cancelled and cancelled():
            raise InterruptedError('已停止 27B 全曲修補。')
        idx = issue.get('clip_index')
        seg = seg_by_idx.get(idx)
        if seg is None:
            continue
        reason = str(issue.get('reason', '')).strip()
        fixed_facts = str(issue.get('fixed_facts', '')).strip()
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
