"""5070 optional director transport. Same Python commission, same validators, different LLM."""
import base64
import importlib.util
import io
import json
import math
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from contextlib import ExitStack, contextmanager
from http.client import IncompleteRead
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse

ROOT = Path(r'F:\BANANA35B')

ISSUE_LOCK = threading.Lock()


class DraftStreamInterrupted(RuntimeError):
    """A streamed shot draft can resume from its last committed segment."""


UPSTREAM_ENGINES = ('35b', 'bonsai-27b')


def record_issue(source, error, **context):
    """Log one failure under runs/issues and append it to runs/issues.jsonl.

    Only on the 5070 machine (F:\\BANANA35B or F:\\AI\\BANANABONSAI exists).
    Never raises: logging must not turn a recoverable failure into a crash.
    """
    try:
        from banana_mv import bonsai27
        target_root = ROOT if ROOT.is_dir() else (
            bonsai27.ROOT if ROOT == Path(r'F:\BANANA35B') and bonsai27.ROOT.is_dir() else None
        )
        if target_root is None:
            return None
        runs = target_root / 'runs'
        folder = runs / 'issues'
        folder.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime('%Y%m%d_%H%M%S')
        record = {'time': time.strftime('%Y-%m-%d %H:%M:%S'), 'source': source,
                  'error_type': type(error).__name__, 'error': str(error)[:4000],
                  **{key: value for key, value in context.items() if value not in (None, '')}}
        slug = re.sub(r'[^A-Za-z0-9_-]+', '_', source)[:40]
        path = folder / f'{stamp}_{slug}_{secrets.token_hex(2)}.json'
        text = json.dumps(record, ensure_ascii=False, indent=2, default=str)
        with ISSUE_LOCK:
            path.write_text(text, encoding='utf-8')
            with (runs / 'issues.jsonl').open('a', encoding='utf-8') as index:
                index.write(json.dumps({**record, 'file': path.name}, ensure_ascii=False, default=str) + '\n')
        return path
    except Exception:
        return None


def newest(folder, pattern):
    """Most recent matching file name, for issue context; None when absent."""
    try:
        found = max(Path(folder).glob(pattern), key=lambda item: item.stat().st_mtime_ns)
        return found.name
    except (OSError, ValueError):
        return None


# Read-only telemetry for the existing 8193 dashboard; no GPU work or polling here.
_STATS_LOCK = threading.Lock()
_STATS = {}

def _stats(**values):
    with _STATS_LOCK:
        _STATS.update(values)

def snapshot():
    with _STATS_LOCK:
        state = dict(_STATS)
    if state.get('active'):
        state['elapsed_s'] = round(time.monotonic()-state['started'],1)
    if 'started' in state:
        state['started_at'] = state.pop('started')
    return state

def _number(value):
    return value if type(value) in (int,float) and math.isfinite(value) and value >= 0 else None

def _stream_stats(event, stage, first=None):
    values = {'stage':stage}
    p = event.get('prompt_progress')
    if isinstance(p,dict):
        total,processed,cache,ms = (_number(p.get(k)) for k in ('total','processed','cache','time_ms'))
        values.update(prompt_total=total,prompt_processed=processed,prompt_cache=cache)
        if ms and processed is not None and cache is not None and processed >= cache:
            values['prefill_tps'] = (processed-cache)*1000/ms
    t = event.get('timings')
    if isinstance(t,dict):
        for src,dst in (('prompt_n','prompt_evaluated'),('predicted_n','output_tokens'),('draft_n','draft_n'),('draft_n_accepted','draft_accepted')):
            v = _number(t.get(src))
            if v is not None:values[dst]=v
        for src,dst,mskey in (('prompt_per_second','prefill_tps','prompt_ms'),('predicted_per_second','decode_tps','predicted_ms')):
            v = _number(t.get(src))
            if v is not None and (_number(t.get(mskey)) or 0)>0:values[dst]=v
        if values.get('draft_n'):
            accepted=values.get('draft_accepted')
            if accepted is not None:values['mtp_accept_pct']=100*accepted/values['draft_n']
    if first is not None:values['ttft_s']=first
    _stats(**values)

def options(request):
    engine = request.get('director_engine', '9b')
    if engine not in ('9b', *UPSTREAM_ENGINES):
        raise ValueError('未知導演引擎。')
    if engine == '9b':
        return None
    thinking = request.get('rewriter_thinking') is True
    if engine == 'bonsai-27b':
        o = {'engine': 'bonsai-27b',
             'ctx': request.get('director35_context', 32768),
             'moe': 0,
             'kv': request.get('director35_kv', 'q8_0'),
             'mtp': request.get('director35_mtp', True),
             'max_tokens': request.get('director35_output', 16384 if thinking else 4096),
             'reasoning_budget': request.get('director35_reasoning_budget', 3072 if thinking else -1)}
        if request.get('whole_song_director') is True:
            o.update(ctx=32768, max_tokens=16384, whole_song=True)
            if thinking and o['reasoning_budget'] == -1:
                o['reasoning_budget'] = 3072
        if (type(o['ctx']) is not int or o['ctx'] not in (8192, 16384, 32768)
                or o['kv'] not in ('q8_0', 'q4_0', 'f16')
                or type(o['mtp']) is not bool
                or type(o['max_tokens']) is not int or not 512 <= o['max_tokens'] <= 16384
                or o['max_tokens'] + 64 >= o['ctx']
                or type(o['reasoning_budget']) is not int
                or o['reasoning_budget'] not in (-1, 2048, 3072, 4096, 8192, 12288)
                or (thinking and o['reasoning_budget'] != -1 and o['reasoning_budget'] + 4096 > o['max_tokens'])):
            raise ValueError('Bonsai 27B 設定無效：Context 須大於總生成額度；有限思考額度須至少保留 4096 Tokens 給正式稿。')
        return o
    o = {'ctx': request.get('director35_context', 32768 if thinking else 16384),
         'moe': request.get('director35_cpu_moe', 30),
         'kv': request.get('director35_kv', 'q8_0'),
         'mtp': request.get('director35_mtp', True),
         'max_tokens': request.get('director35_output', 16384 if thinking else 4096),
         'reasoning_budget': request.get('director35_reasoning_budget', -1)}
    if request.get('whole_song_director') is True:
        o.update(ctx=32768, max_tokens=16384, whole_song=True)
        if thinking and o['reasoning_budget'] == -1:
            o['reasoning_budget'] = 4096
    if (type(o['ctx']) is not int or o['ctx'] not in (8192,16384,32768)
            or type(o['moe']) is not int or not 24 <= o['moe'] <= 40
            or o['kv'] not in ('q8_0','q4_0','f16')
            or type(o['mtp']) is not bool
            or type(o['max_tokens']) is not int or not 512 <= o['max_tokens'] <= 16384
            or o['max_tokens'] + 64 >= o['ctx']
            or type(o['reasoning_budget']) is not int or o['reasoning_budget'] not in (-1,4096,8192,12288)
            or (thinking and o['reasoning_budget'] != -1 and o['reasoning_budget'] + 4096 > o['max_tokens'])):
        raise ValueError('35B 設定無效：Context 須大於總生成額度；有限思考額度須至少保留 4096 Tokens 給正式稿。')
    return o

def load(engine='35b'):
    if engine == 'bonsai-27b':
        from banana_mv import bonsai27
        return bonsai27.BonsaiLab()
    # Separate module instance: lab Cancel cannot stop a formal MV director.
    if not (ROOT/'installed.json').is_file() or not (ROOT/'banana35.py').is_file():
        raise ValueError('請先安裝 BANANA35B V2 及模型。')
    spec = importlib.util.spec_from_file_location('_banana35b_formal', ROOT/'banana35.py')
    lab = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lab)
    if getattr(lab,'BRIDGE_VERSION',0) != 2:
        raise ValueError('請先套用 BANANA35B V2 8193 更新包。')
    return lab

def preflight(engine='35b'):
    lab = load(engine) if engine != '35b' else load()
    lab.executable()
    for name in (lab.MODEL,lab.MM):
        lab.check_gguf(lab.ROOT/'models'/name)

# Creative quality direction, not a validator, shot template or new story authority.
CREATIVE_QUALITY_VERSION = 'dangerous-contract-v2-exemplars'
CREATIVE_QUALITY = """BANANA CINEMATIC QUALITY DIRECTION — DANGEROUS CONTRACT V2

You are an accomplished cinematic director and choreographer, not a synopsis
writer. Turn the assigned event into memorable, physically executable screen
action. Develop the performance and camera language yourself when the commission
leaves them open. Treat the following as an artistic quality benchmark, not a
checklist, fixed shot recipe, minimum shot count or reason to invent events.

CAMERA: In energetic passages, exploit intimate moving coverage, close orbits,
decisive push-ins, low-angle passes, over-the-shoulder reverse angles, heroic
compositions and extreme close-ups. Choose purposeful lens perspective, height,
distance, direction and speed. Let framing reveal movement, space, power and
emotion rather than observe the performers from a safe distance.

EDITING: Find motivated beat cuts, foreground occlusion transitions and cuts
during unfinished actions. Continue the same physical action from a contrasting
angle; let a movement carry through the cut instead of resetting the actors.
Choose the moment and viewpoint for their expressive value, not a fixed formula.

PERFORMANCE: Direct expressive eye lines, micro-expressions, emotional tension,
intent, reactions and character interplay. Make the performers act through the
music or dialogue rather than stand still and lip-sync.

PHYSICAL ACTION: Give abstract movement a concrete body path, foot placement,
weight transfer, acceleration, impact or accent, release and recovery. Let
clothing, props, environment and partners respond with believable inertia and
cause and effect. Keep spatial relationships and motion legible across cuts.

DELIVERY — SIX-DIMENSION CINEMATIC EXPANSION: Work out the actual current
event, performer intentions, physical movement and interactions first. Then
choose the framing, camera path, light and editorial timing that reveal them.
Write those decisions into detailed_description itself as rich, continuous
English shot prose, not a summary of your thinking or six separate checklists.
Develop the applicable dimensions as a linked physical event:
(1) body mechanics: preparation, weight, support, trajectory, speed, force,
follow-through and the actual next state;
(2) material response: clothing, hair, contact, props and environmental
reaction motivated by that action;
(3) performance: attention, gaze, micro-expression, emotion, interaction;
(4) space and composition: positions, depth, screen direction, foreground,
occlusion and geography;
(5) camera and edit: viewpoint, lens perspective, initial framing, movement
direction, speed, destination framing, and how a cut continues the event;
(6) light and image: established sources, changing highlights, shadow,
reflection, texture and motion rendering where meaningful.
Deepen the description of the same action, not the number of actions, shots
or effects. Include concrete details for H3 to execute; don't compress
a fully developed cinematic decision into a generic label. Typical substantive
shots in the Dangerous Contract V2 benchmark run around 120–160 English
words; this is a reference for descriptive richness, not a quota or ceiling.
The official guide's general 350–500-word detailed_description recommendation
is likewise not a hard maximum. Let the event and duration determine depth.
A brief insert or restrained scene may need fewer words; a continuous take
may need more. No padding, forced motion, mandatory six-part layout, or
additional validation rule. Learn from the selected illustrative shot example
without copying its event, performers, setting, lens or timing.

ENERGY: Be bold in dance, combat, concerts, chases and other dynamic scenes;
avoid default static singing, repetitive blocking, uniformly gentle coverage
and dance-tutorial framing. Quiet drama calls for precise, emotionally
motivated restraint. Use the current event, genre, intensity and actual
available evidence to choose the visual language.

AUTHORITY: Preserve the existing native H3 delivery contract, explicit user
camera constraints, cast/reference bindings, source-audio roles, clip timing,
assigned event, geography and continuity. The existing 0.250-second minimum
where applicable remains unchanged. Respect a requested repair scope: repair
only its stated problem, preserving the existing shot rather than redesigning
it. These are creative aspirations, not additional acceptance gates.
"""


# Logged thinking spent most of its tokens restating the input and drafting the
# answer twice before writing it a third time.
THINKING_RULE = ('THINKING: keep your reasoning short and decision-focused. Do not restate or '
                 'summarise the input, and do not draft the answer prose inside your reasoning. '
                 'Decide only what is not already given (structure, camera choices, continuity '
                 'risks), then write the final answer directly.')


def creative_system(system):
    """Add the artistic benchmark to a creative drafting system prompt."""
    return system + '\n\n' + CREATIVE_QUALITY


def messages(system, parts):
    content = []
    for kind,value in parts:
        if kind == 'text':
            content.append({'type':'text','text':value})
        elif kind == 'image':
            buf = io.BytesIO()
            value.convert('RGB').save(buf,format='JPEG',quality=92)
            content.append({'type':'image_url','image_url':{'url':'data:image/jpeg;base64,'+base64.b64encode(buf.getvalue()).decode('ascii')}})
        else:
            raise ValueError('35B 不支援的導演素材：'+str(kind))
    if not any(x['type']=='image_url' for x in content):
        content = '\n'.join(x['text'] for x in content)
    return [{'role':'system','content':system},{'role':'user','content':content}]

# Injected by llama.cpp when the thinking budget runs out, so 35B closes its own
# reasoning and writes the answer in the same request instead of being cut off.
BUDGET_MESSAGE = ('\n\nI am out of thinking budget. I will stop analysing now '
                  'and write the complete final answer in the requested format.\n')


def stream_call(lab, msg, o, run, attempt, sampling, *, on_draft=None):
    """Keep the original caller's sampling/repair settings, save raw SSE and formal output."""
    from urllib.request import Request
    thinking = o['thinking'] and attempt == 0
    kwargs = {'enable_thinking':thinking}
    reasoning_budget = o.get('reasoning_budget', -1) if thinking else 0
    _stats(stage='prefill',attempt=attempt+1,thinking=thinking,reasoning_budget=reasoning_budget,prompt_total=None,prompt_processed=None,prompt_cache=None,prompt_evaluated=None,prefill_tps=None,decode_tps=None,output_tokens=0,draft_n=None,draft_accepted=None,mtp_accept_pct=None,ttft_s=None)
    max_tokens = o['max_tokens']
    # Only the whole-song shot stream uses the remaining context for output.
    long_draft = on_draft is not None and o.get('whole_song')
    if long_draft:
        max_tokens = o['ctx'] - 64
    if not o['vision']:
        rendered = lab.local_json('/apply-template',{'messages':msg,'chat_template_kwargs':kwargs,'add_generation_prompt':True})
        prompt = rendered.get('prompt')
        if not isinstance(prompt,str):raise RuntimeError('無法取得完整文字模板。')
        tokens = lab.local_json('/tokenize',{'content':prompt,'add_special':False,'parse_special':True}).get('tokens')
        if not isinstance(tokens,list):raise RuntimeError('無法取得 prompt tokens。')
        _stats(prompt_total=len(tokens))
        if long_draft:
            max_tokens -= len(tokens)
        if max_tokens < max(512, reasoning_budget + 1) or len(tokens) + max_tokens + 64 > o['ctx']:
            raise RuntimeError(f"Context 不足：{len(tokens)} 個輸入 Tokens。請縮短輸入或提高 context。")
    # With images, llama-server knows the actual multimodal token count and
    # stops the slot at its context boundary with context shifting disabled.
    _stats(budget=max_tokens)
    is_bonsai = o.get('engine') == 'bonsai-27b'
    temp = float(sampling.get('temperature', 1.0 if (is_bonsai and thinking) else .7))
    top_p = float(sampling.get('top_p', 0.95 if (is_bonsai and thinking) else .8))
    if is_bonsai and thinking and (temp, top_p) == (0.7, 0.8):
        temp, top_p = 1.0, 0.95
    payload={'model':'bonsai27b' if is_bonsai else 'banana35b','messages':msg,'stream':True,'stream_options':{'include_usage':True},'timings_per_token':True,'return_progress':True,
             'max_tokens':max_tokens,'temperature':temp,
             'top_p':top_p,'top_k':int(sampling.get('top_k',20)),
             'seed':o['seed'],'chat_template_kwargs':kwargs,
             # Keep prefix caching available if the shot stream needs to resume.
             'cache_prompt':True,
             'reasoning_budget_tokens':reasoning_budget}
    if is_bonsai:
        payload['min_p'] = float(sampling.get('min_p', 0.05))
    if reasoning_budget > 0:
        payload['reasoning_budget_message'] = BUDGET_MESSAGE
    if 'presence_penalty' in sampling:payload['presence_penalty']=float(sampling['presence_penalty'])
    started=time.monotonic();first=None;out='';reason='';metrics={};finish=None;done=False
    cached_prompt_tokens = None
    request=Request(lab.BASE+'/v1/chat/completions',data=json.dumps(payload,ensure_ascii=False).encode(),headers={'Content-Type':'application/json'})
    with (run/f'attempt{attempt+1}_raw.sse').open('wb') as raw, lab.OPENER.open(request,timeout=600) as response:
        for line in response:
            raw.write(line);raw.flush()
            if lab.STOP.is_set():raise InterruptedError('35B 已停止。')
            if not line.startswith(b'data:'):continue
            data=line[5:].strip()
            if data==b'[DONE]':done=True;break
            event=json.loads(data)
            progress = event.get('prompt_progress')
            if isinstance(progress, dict):
                cached_prompt_tokens = _number(progress.get('cache'))
            if event.get('error'):raise RuntimeError(str(event['error']))
            for key in ('usage','timings'):
                if event.get(key):metrics[key]=event[key]
            for c in event.get('choices',[]):
                d=c.get('delta',{});r=d.get('reasoning_content') or d.get('reasoning') or '';t=d.get('content') or ''
                if (r or t) and first is None:first=time.monotonic()-started
                reason+=r;out+=t;finish=c.get('finish_reason') or finish
                if on_draft and t:
                    draft = out.rsplit('</think>', 1)[-1]
                    if '<think>' not in draft:
                        on_draft(draft)
            stage = 'prefill'
            if first is not None:
                stage = 'thinking' if thinking and (not out or ('<think>' in out and '</think>' not in out)) else 'writing'
            _stream_stats(event,stage,first)
    if '</think>' in out:
        prefix,out=out.rsplit('</think>',1);reason+=prefix
    elif '<think>' in out:
        reason+=out;out=''
    if cached_prompt_tokens is not None:
        metrics['cached_prompt_tokens'] = cached_prompt_tokens
    metrics.update(ttft_s=first,wall_s=time.monotonic()-started,finish_reason=finish,sse_done=done,thinking=thinking)
    (run/f'attempt{attempt+1}_thinking.txt').write_text(reason,encoding='utf-8')
    (run/f'attempt{attempt+1}_formal.txt').write_text(out,encoding='utf-8')
    lab.save(run/f'attempt{attempt+1}_metrics.json',metrics)
    # Preserve partial draft for diagnostics, never return it as completed work.
    if long_draft and (finish == 'length' or not done and finish is None):
        cause = '生成額度已滿' if finish == 'length' else 'SSE 提前中斷'
        raise DraftStreamInterrupted(cause)
    if finish == 'length' and on_draft:
        return out.strip(),metrics
    if finish == 'length' and thinking:
        return '',metrics
    if finish != 'stop':
        raise RuntimeError('35B 未完整交稿：'+str(finish)+'；請調高生成上限或 context。')
    return out.strip(),metrics

def rewrite(cfg,system,parts,job_id,stopped):
    started=time.monotonic()
    server = cfg.get('_director35_server')
    engine = cfg['director35'].get('engine', '35b')
    with _STATS_LOCK:
        _STATS.clear()
        _STATS.update(engine=engine,active=True,stage='prefill' if server and server.run else 'loading',started=started,mtp=cfg['director35']['mtp'],thinking=bool(cfg['rewriter']['thinking']),context=cfg['director35']['ctx'],cpu_moe=cfg['director35']['moe'],budget=cfg['director35']['max_tokens'],reasoning_budget=cfg['director35'].get('reasoning_budget',-1),attempt=1)
    outcome='done'
    try:
        return _rewrite(cfg,system,parts,job_id,stopped)
    except Exception:
        outcome='cancelled' if stopped.is_set() else 'error'
        raise
    finally:
        _stats(active=False,stage=outcome,elapsed_s=round(time.monotonic()-started,1))

class _RewriteServer:
    def __init__(self, stack, stopped, cancelled=None, *, reusable=False):
        self.stack = stack
        self.stopped = stopped
        self.cancelled = cancelled
        self.reusable = reusable
        self.engine = None
        self.lab = None
        self.run = None
        self.vision = None
        self.argv = None

    def _build_argv(self, cfg, opts):
        lab = self.lab
        exe = lab.executable()
        if opts.get('engine') == 'bonsai-27b':
            argv = lab.args_for(opts, exe)
            if not opts['vision'] and cfg.get('_director35_server') is not None:
                argv += ['--cache-reuse', '256']
            return exe, argv
        argv = lab.args_for(dict(opts, vision=False), exe)
        if opts['vision']:
            projector = lab.ROOT/'models'/lab.MM
            lab.check_gguf(projector)
            argv = [arg for arg in argv if arg != '--no-mmproj'] + ['--mmproj', str(projector)]
        elif cfg.get('_director35_server') is not None:
            argv += ['--cache-reuse', '256']
        return exe, argv

    def is_warm(self):
        return (self.run is not None and self.lab is not None
                and self.lab.PROC is not None and self.lab.PROC.poll() is None)

    def start(self, cfg, opts, run):
        target_engine = opts.get('engine', '35b')
        if self.run is not None and self.reusable and self.engine != target_engine:
            self.stack.close()
            self.lab = self.run = self.vision = self.argv = self.engine = None
        if self.lab is None:
            self.lab = load(target_engine) if target_engine != '35b' else load()
            self.engine = target_engine
        exe, target_argv = self._build_argv(cfg, opts)
        if self.run is not None:
            if not self.reusable:
                if self.vision != opts['vision']:
                    raise RuntimeError('同一全曲導演工作不可切換視覺模式。')
                self.lab.save(run/'settings.json', dict(opts, argv=self.argv, server_run=self.run.name))
                return
            if self.is_warm() and self.vision == opts['vision'] and self.argv == target_argv:
                try:
                    if self.lab.local_json('/health', timeout=2).get('status') == 'ok':
                        self.lab.STOP.clear()
                        self.lab.save(run/'settings.json',
                                      dict(opts, argv=self.argv, server_run=self.run.name, warm_reused=True))
                        return
                except Exception:
                    pass
            # Stale process or changed model/vision/expert configuration: cleanly restart.
            self.stack.close()
            self.run = self.vision = self.argv = None
        self.lab.STOP.clear()
        self.engine = target_engine
        self.run, self.vision, self.argv = run, opts['vision'], target_argv
        self.lab.save(run/'settings.json', dict(opts, argv=target_argv, server_run=run.name))
        self.stack.enter_context(_running_server(cfg, self.lab, exe, target_argv, run, self))


_WARM_LOCK = threading.RLock()
_WARM_STACK = None
_WARM_SERVER = None


def warm_active():
    with _WARM_LOCK:
        return _WARM_SERVER is not None and _WARM_SERVER.is_warm()


def stop_warm():
    """Signal an active warm 35B call to abort, and tear down any idle warm server."""
    with _WARM_LOCK:
        server = _WARM_SERVER
    if server is not None:
        server.stopped.set()
        if server.lab is not None:
            server.lab.STOP.set()


def unload_warm():
    """Ensure any warm llama-server has exited and released port 8091 before ComfyUI GPU work."""
    global _WARM_STACK, _WARM_SERVER
    with _WARM_LOCK:
        stack, server = _WARM_STACK, _WARM_SERVER
        _WARM_STACK = None
        _WARM_SERVER = None
        if stack is None:
            return False
        try:
            if server is not None and server.run is not None:
                _stats(active=False, stage='unloading')
            stack.close()
            return True
        finally:
            _stats(active=False, stage='idle')


@contextmanager
def warm_session(cfg, cancelled=None, *, unload_on_success=False):
    """Reuse a persistent 35B server across planning calls, unloading before ComfyUI."""
    global _WARM_STACK, _WARM_SERVER
    if cfg.get('director35') is None:
        yield cfg
        return
    with _WARM_LOCK:
        if _WARM_STACK is None or _WARM_SERVER is None:
            _WARM_STACK = ExitStack()
            _WARM_SERVER = _RewriteServer(_WARM_STACK, threading.Event(), cancelled, reusable=True)
        else:
            _WARM_SERVER.stopped = threading.Event()
            _WARM_SERVER.cancelled = cancelled
        runtime = _WARM_SERVER
    succeeded = False
    try:
        yield dict(cfg, _director35_server=runtime)
        succeeded = True
    finally:
        runtime.cancelled = None
        guard_tripped = runtime.lab is not None and runtime.lab.STOP.is_set()
        if runtime.stopped.is_set() or guard_tripped or (cancelled and cancelled()):
            unload_warm()
        elif succeeded and unload_on_success:
            unload_warm()


@contextmanager
def song_session(cfg, cancelled=None):
    """Open a song-owned server only if an inference request is needed."""
    if cfg.get('director35') is None:
        yield cfg
        return
    unload_warm()
    with ExitStack() as stack:
        runtime = _RewriteServer(stack, threading.Event(), cancelled)
        yield dict(cfg, _director35_server=runtime)


def gather_agent_brief(cfg, summary, *, vision):
    """Start the song's own Bonsai session before calling its planning tools."""
    from banana_mv import director_agent
    runtime = cfg['_director35_server']
    opts = dict(cfg['director35'], vision=vision,
                thinking=bool(cfg['rewriter']['thinking']))
    lab = runtime.lab if runtime.engine == 'bonsai-27b' else load('bonsai-27b')
    run = lab.ROOT / 'runs' / ('bonsai_brief_' + secrets.token_hex(6))
    run.mkdir(parents=True)
    runtime.start(cfg, opts, run)
    return director_agent.gather_director_brief(runtime.lab, summary)


def _wait_for_port_release(lab, timeout=30):
    """Check actual server teardown, never infer it from free VRAM."""
    port = getattr(lab, 'PORT', 8091)
    deadline = time.monotonic() + timeout
    while lab.port_in_use(port):
        if time.monotonic() >= deadline:
            raise RuntimeError(f'導演連接埠 {port} 尚未釋放，停止提交 H3。')
        time.sleep(.5)


def _record_gpu(lab, path):
    """Transition VRAM samples are diagnostic only."""
    try:
        lab.save(path, lab.gpu())
    except Exception:
        pass


@contextmanager
def _running_server(cfg, lab, p, argv, run, owner):
    from banana_mv import services as backend

    monitor_stop=threading.Event()
    monitor=None
    process = None
    stop_lock = threading.Lock()

    def is_cancelled():
        stopped = owner.stopped
        cancelled = owner.cancelled
        return stopped.is_set() or bool(cancelled and cancelled())

    def stop_process():
        with stop_lock:
            lab.stop_process()
    def guard():
        q=backend.comfy(cfg,'/queue',timeout=4)
        if not all(isinstance(q.get(k),list) for k in ('queue_running','queue_pending')):
            raise RuntimeError('無法確認 ComfyUI 工作佇列。')
        if q['queue_running'] or q['queue_pending']:
            raise RuntimeError('ComfyUI 工作衝突，停止35B。')
    def watch():
        while not monitor_stop.wait(1):
            if is_cancelled():
                owner.stopped.set()
                lab.STOP.set()
                stop_process()
                return
            try:
                guard()
                if lab.gpu()['free_mib'] < 700:
                    raise RuntimeError('35B 剩餘顯存低於 700 MiB，請增加 CPU 專家層數。')
            except Exception as e:
                (run/'guard_error.txt').write_text(str(e),encoding='utf-8')
                lab.STOP.set()
                stop_process()
                return
    try:
        target=urlparse(cfg['comfy_url'])
        if backend.PORT!=8193 or sys.platform!='win32' or target.hostname not in ('127.0.0.1','localhost') or target.port!=8000:
            raise ValueError('35B 僅支援 Windows 5070 本機版。')
        port = getattr(lab, 'PORT', 8091)
        if lab.port_in_use(8091) or lab.port_in_use(8092) or (port != 8091 and lab.port_in_use(port)):
            raise RuntimeError('請先關閉獨立35B實驗室或獨立Bonsai視窗；不接管既有程序。')
        if is_cancelled():
            raise InterruptedError('已停止35B。')
        guard()
        backend.comfy(cfg,'/free',{'unload_models':True,'free_memory':True},timeout=30)
        # Keep model unload and queue protection, without a fixed VRAM gate.
        guard()
        _record_gpu(lab, run/'gpu_before.json')
        with (run/'llama_server.log').open('wb') as log:
            if is_cancelled():raise InterruptedError('已停止35B。')
            process = subprocess.Popen(argv, cwd=p.parent, env=lab.runtime_env(p),
                                       stdout=log, stderr=subprocess.STDOUT)
            lab.PROC = process
            monitor=threading.Thread(target=watch,daemon=True)
            monitor.start()
            until=time.monotonic()+600
            while time.monotonic()<until:
                if is_cancelled() or lab.STOP.is_set():raise InterruptedError('35B 停止／顯存保護。')
                if lab.PROC is None or lab.PROC.poll() is not None:
                    raise RuntimeError('35B 啟動失敗，請檢查 '+str(run/'llama_server.log'))
                try:
                    if lab.local_json('/health',timeout=2).get('status')=='ok':break
                except Exception:pass
                time.sleep(.5)
            else:raise TimeoutError('35B 載入逾時。')
            yield
    finally:
        monitor_stop.set()
        if monitor:
            monitor.join(20)
        if process is not None:
            stop_process()
            if process.poll() is None:
                raise RuntimeError('35B 程序尚未退出，停止提交 H3。')
            try:
                _wait_for_port_release(lab)
            except Exception as error:
                _stats(active=False, stage='error')
                (run/'gpu_release_error.txt').write_text(str(error), encoding='utf-8')
                raise
            finally:
                _record_gpu(lab, run/'gpu_after.json')


def _rewrite(cfg,system,parts,job_id,stopped):
    with ExitStack() as stack:
        runtime = cfg.get('_director35_server') or _RewriteServer(stack, stopped)
        try:
            return _request(cfg, system, parts, job_id, stopped, runtime)
        finally:
            if cfg.get('_director35_server') is None and runtime.run is not None:
                _stats(stage='unloading')


def _request(cfg, system, parts, job_id, stopped, runtime):
    o = dict(cfg['director35'])
    engine = o.get('engine', '35b')
    label = 'Bonsai 27B' if engine == 'bonsai-27b' else '35B'
    if runtime.lab is None or (runtime.reusable and runtime.engine != engine):
        if runtime.run is not None and runtime.reusable:
            runtime.stack.close()
            runtime.run = runtime.vision = runtime.argv = None
        runtime.lab = load(engine) if engine != '35b' else load()
        runtime.engine = engine
    lab = runtime.lab
    if cfg['rewriter']['thinking']:
        system += '\n\n' + THINKING_RULE
    msg = messages(system, parts)
    vision = isinstance(msg[1]['content'], list)
    _stats(vision=vision)
    o.update(vision=vision, thinking=bool(cfg['rewriter']['thinking']), seed=secrets.randbelow(2**31))
    run_root = lab.ROOT if engine == 'bonsai-27b' else ROOT
    prefix = 'bonsai_' if engine == 'bonsai-27b' else 'mv_'
    run = run_root/'runs'/(prefix+time.strftime('%Y%m%d_%H%M%S')+'_'+job_id+'_'+secrets.token_hex(3))
    run.mkdir(parents=True, exist_ok=True)
    lab.save(run/'messages.json', msg)
    try:
        runtime.start(cfg, o, run)
        lab = runtime.lab
        if lab.PROC is None or lab.PROC.poll() is not None:
            raise RuntimeError(f'{label} 程序已停止，請查看 '+str(runtime.run/'llama_server.log'))
        for attempt in range(1 if o.get('whole_song') else 2):
            if stopped.is_set() or lab.STOP.is_set():raise InterruptedError(f'已停止{label}。')
            out,metrics=stream_call(lab,msg,o,run,attempt,cfg['rewriter'],
                                    on_draft=cfg.get('_director35_draft_progress'))
            if stopped.is_set() or lab.STOP.is_set():raise InterruptedError(f'已停止{label}。')
            if out:
                if metrics.get('finish_reason') != 'length':
                    (run/'formal.txt').write_text(out,encoding='utf-8')
                return out
            if o.get('whole_song'):
                raise ValueError(f'{label} 全曲拍攝稿空白或截斷；可關閉思考後手動重新規劃。')
            if not o['thinking'] or attempt:break
            reason='思考後交稿遭截斷' if metrics.get('finish_reason')=='length' else '思考後正式稿空白'
            _stats(retry_reason=reason+'；關閉思考重試一次')
            (run/'retry_reason.txt').write_text(reason+'；關閉思考重試一次',encoding='utf-8')
        raise ValueError(f'{label} 正式稿空白（保底重試後仍失敗）。')
    except Exception as e:
        guard_path = runtime.run/'guard_error.txt' if runtime.run is not None else None
        (run/'error.txt').write_text(str(e),encoding='utf-8')
        if not stopped.is_set():
            record_issue('director35', e, engine=engine, run=run.name, call=job_id,
                         guard=guard_path.read_text(encoding='utf-8')
                         if guard_path is not None and guard_path.is_file() else None)
        if stopped.is_set():raise InterruptedError(f'已停止{label}。') from e
        if cfg.get('_director35_draft_progress') and o.get('whole_song'):
            connection_failed = (isinstance(e, (ConnectionError, TimeoutError, IncompleteRead))
                                 or (isinstance(e, URLError) and not isinstance(e, HTTPError)
                                     and isinstance(e.reason, OSError)))
            if isinstance(e, DraftStreamInterrupted) or connection_failed:
                raise DraftStreamInterrupted(f'{e}；紀錄 {run}') from e
        raise RuntimeError(f'{label} 導演失敗（未切回9B）：'+str(e)+'；紀錄 '+str(run)) from e
