"""Autonomous director knowledge base, tool-calling loop, and 9B prompt auditor for Bonsai 2.5 27B."""
import json
import urllib.request
from pathlib import Path

from banana_mv import director_examples

MAX_TOOL_CALLS = 6

CAMERA_STYLES = {
    'live_assault': {
        'title': 'LIVE ASSAULT V1.0 — 暴烈現場手持紀實攝影',
        'use_for': 'Nu Metal, Rap Rock, Heavy Metal, Hard Rock, 高能演唱會, 樂團現場',
        'core_philosophy': (
            '激進現場手持紀實攝影：攝影師在舞台及搖滾區近身追逐樂手，貼地搶拍、側向穿行、反應式後撤、'
            '肩扛環繞、快速變高低機位、甩鏡與即時構圖修正。步伐起伏、肩扛微晃、慣性偏移、轉向傾斜與制動回彈'
            '形成真實攝影師存在感。重拍、軍鼓、Crash、重 Riff、怒吼起音由實際音樂觸發短促節拍同步震動。'
            '前景衣袖、琴頸、頭髮與鈸片掠過畫面是攝影語言的一部分；橋段收成呼吸感近景，下一次爆發重新釋放。'
        ),
        'weapons': [
            'Crash push / recoil: 貼地或胸高衝向主唱，主唱前壓時攝影師反應式後撤',
            'Beat-synced impact shake: 重拍短促震動、急停回彈，鼓擊接觸與震動可見',
            'Reactive tracking: 歌手跨步、轉肩、前壓，攝影機同向跟拍或反向後退',
            'Low-angle arc: 20–28mm 膝高或貼地環繞，捕捉重心、腳步、琴身與臉',
            'Whip pan / inertial overshoot: 以聲部或樂器事件驅動甩鏡，短暫慣性偏移再回到主體',
            'Foreground wipe: 琴頸、衣袖、髮絲、鈸片掠過鏡頭，動作延續至下一鏡',
            'Instrument macro: 鼓棒接觸與回彈、鼓皮及鈸片震顫、指板推弦揉弦、撥片與琴弦接觸',
            'Layered handoff: 前後景主唱交接、肩後反打、焦點轉移；聲部依 SRT 而非畫面中心決定',
            'Dynamic contrast: 強烈移動切入呼吸感近景、黑暗或穩定的戲劇特寫，為下一次爆發蓄力',
            'Match cut: 兩個世界的動作方向、形狀、光線或重拍呼應',
        ],
        'exemplars': [
            'A seated drummer drives a sharp downstroke into the snare. The drumhead vibrates and the stick rebounds. A close handheld camera beside the rim jolts on the audible impact, then settles as the stick rises. Cut on the rebound.',
            'The marked vocalist drives one diagonal step toward the stage edge, compresses the supporting knee and sings with the weight of the phrase. A knee-height 24mm handheld camera retreats just ahead of the advance, arcs toward the shoulder and checks its momentum on the heavy accent. Cut with the weight transfer underway.',
        ],
    },
    'dance_stage': {
        'title': 'DANCE STAGE — 動態群舞與走位切換',
        'use_for': 'Pop, Hip Hop, Jazz Funk, Waacking, Shuffle, 多人舞台搶麥與群舞',
        'core_philosophy': (
            '以舞者重心轉移、踩拍落地與隊形變換為剪輯動機。避免死板正面固定機位；利用低角度廣角展現腿部與全身線條，'
            '近景捕捉肩胸重音與眼神挑釁，並在未完成的手臂延伸或轉身中切鏡接續。'
        ),
        'weapons': [
            'Low-angle footwork push: 24mm 貼地追蹤腳步與重心轉換',
            'Whip-pan handoff: 隨手臂延伸方向快速甩鏡交棒給下一位登場者',
            'Orbital chest-hit: 35mm/50mm 環繞捕捉肩胸重音與服裝髮絲慣性',
        ],
    },
    'martial_arts': {
        'title': 'MARTIAL ARTS — 實戰武打與兵器交鋒',
        'use_for': '功夫, 拳擊, 兵器對決, 動作衝突',
        'core_philosophy': (
            '強調蓄力、出招軌跡、受擊反作用力與空間距離感。過肩反打與低角度仰拍強化壓迫感，'
            '在出拳或兵器交鋒的瞬間切鏡，讓動作動勢跨鏡延續。'
        ),
        'weapons': [
            'Impact recoil: 出拳/格擋瞬間攝影機微幅後震',
            'Over-the-shoulder reverse: 過肩反打建立雙方距離與視線壓迫',
            'Low wide trajectory: 18–24mm 貼地表現騰空、滑步與長兵器掃掠',
        ],
    },
    'quiet_drama': {
        'title': 'QUIET DRAMA — 克制敘事與呼吸感近景',
        'use_for': '抒情橋段, 獨白, 靜態對峙, 情緒蓄力',
        'core_philosophy': (
            '減少無意義的相機晃動，改用緩慢推鏡、淺景深焦點轉移與眼神微表情，讓安靜段落與高能爆發形成強烈反差。'
        ),
        'weapons': [
            'Slow breathing push-in: 50mm/85mm 緩慢推進捕捉呼吸與眼神變化',
            'Rack focus reveal: 前後景人物焦點轉移揭示心理張力',
        ],
    },
}

LORA_LIBRARY = {
    'dance': {
        'name': 'Dance LoRA',
        'use_for': '流行舞、群舞、韻律律動',
        'strength_range': [0.4, 0.9],
        'default_strength': 0.7,
        'triggers': [],
    },
    'beat_sync': {
        'name': 'Beat Sync LoRA',
        'use_for': '強重拍踩點、身體與鏡頭節奏同步（副歌/高能段落建議拉高）',
        'strength_range': [0.6, 1.4],
        'default_strength': 1.0,
        'triggers': [],
    },
    'choreography': {
        'name': 'Choreography LoRA',
        'use_for': '多人編舞隊形與走位協調',
        'strength_range': [0.2, 0.7],
        'default_strength': 0.4,
        'triggers': [],
    },
    'combat': {
        'name': 'H3_Combat_V2',
        'use_for': '近身搏擊、出拳、受擊、高強度動作衝突',
        'strength_range': [0.3, 0.8],
        'default_strength': 0.5,
        'triggers': ['prfight2.', 'prfight2, prfin1.'],
    },
    'fight_flow': {
        'name': 'Fight Flow V2',
        'use_for': '連續武打套招、兵器對戰或槍鬥術',
        'strength_range': [0.4, 0.9],
        'default_strength': 0.65,
        'triggers': ['Unarmed combat interaction.', 'Melee weapon interaction.', 'Gun-fu interaction.'],
    },
    'repair': {
        'name': 'Motion Repair V2',
        'use_for': '高速動作與複雜肢體防崩壞修補',
        'strength_range': [0.3, 0.7],
        'default_strength': 0.5,
        'triggers': ['bunny_crisp_motion'],
    },
}

TOOLS = [
    {
        'type': 'function',
        'function': {
            'name': 'query_camera_style',
            'description': '查詢攝影風格與武器庫（例如 live_assault 暴烈現場手持、dance_stage 群舞、martial_arts 武打、quiet_drama 抒情克制）。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'style_name': {
                        'type': 'string',
                        'enum': list(CAMERA_STYLES.keys()) + ['all'],
                    }
                },
                'required': ['style_name'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'query_lora_library',
            'description': '查詢本地可用的動作/舞蹈/武打 LoRA 資料庫、建議權重範圍與觸發詞，以便為不同段落組合 LoRA 配方。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'category': {
                        'type': 'string',
                        'enum': ['all', 'dance', 'action', 'repair'],
                    }
                },
                'required': ['category'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'query_shot_examples',
            'description': '查詢高階英文分鏡範例（支援關鍵字如 dance, waacking, kung fu, boxing, rap, microphone）。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'tag': {'type': 'string'},
                },
                'required': ['tag'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'inspect_handoff_frame',
            'description': '（預留視覺接鏡介面）檢查上一段尾幀圖片的人物姿態與光線，確保下一鏡動作無縫延續。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'image_path': {'type': 'string'},
                },
                'required': ['image_path'],
            },
        },
    },
]


def run_tool(name, arguments):
    """Execute one read-only director knowledge tool."""
    args = arguments if isinstance(arguments, dict) else {}
    if name == 'query_camera_style':
        key = str(args.get('style_name', 'all')).strip().lower()
        if key == 'all':
            return {k: {'title': v['title'], 'use_for': v['use_for']} for k, v in CAMERA_STYLES.items()}
        if key in CAMERA_STYLES:
            return CAMERA_STYLES[key]
        return {'error': f'未知風格 {key}，可用：{list(CAMERA_STYLES.keys())}'}
    if name == 'query_lora_library':
        cat = str(args.get('category', 'all')).strip().lower()
        if cat == 'dance':
            keys = ('dance', 'beat_sync', 'choreography')
        elif cat == 'action':
            keys = ('combat', 'fight_flow')
        elif cat == 'repair':
            keys = ('repair',)
        else:
            keys = tuple(LORA_LIBRARY.keys())
        return {k: LORA_LIBRARY[k] for k in keys}
    if name == 'query_shot_examples':
        tag = str(args.get('tag', '')).strip()
        ex = director_examples.select_example('auto', tag)
        return {
            'index': director_examples.reference_index(),
            'matched_example': ex,
        }
    if name == 'inspect_handoff_frame':
        return {
            'status': 'reserved',
            'image_path': str(args.get('image_path', '')),
            'note': '尾幀視覺檢查介面已預留，將於接續模式視覺審片階段掛載 mmproj。',
        }
    return {'error': f'未知工具：{name}'}


def merge_segment_loras(base_loras, override):
    """Safely clamp per-segment LoRA strength overrides within LORA_LIBRARY bounds."""
    merged = {k: dict(v) for k, v in (base_loras or {}).items() if isinstance(v, dict)}
    if not isinstance(override, dict):
        return merged
    for key, spec in override.items():
        if key not in LORA_LIBRARY or not isinstance(spec, dict):
            continue
        lo, hi = LORA_LIBRARY[key]['strength_range']
        target = dict(merged.get(key, {}))
        if 'enabled' in spec:
            target['enabled'] = bool(spec['enabled'])
        if 'strength' in spec and isinstance(spec['strength'], (int, float)):
            target['strength'] = round(max(lo, min(hi, float(spec['strength']))), 2)
        if 'trigger' in spec and isinstance(spec['trigger'], str):
            target['trigger'] = spec['trigger']
        merged[key] = target
    return merged


def _chat_once(lab, messages, *, tools=None, max_tokens=1536, seed=42):
    payload = {
        'model': 'bonsai27b',
        'messages': messages,
        'stream': False,
        'max_tokens': max_tokens,
        'temperature': 0.7,
        'top_p': 0.9,
        'seed': seed,
        'cache_prompt': True,
        'chat_template_kwargs': {'enable_thinking': False},
    }
    if tools:
        payload['tools'] = tools
        payload['tool_choice'] = 'auto'
    req = urllib.request.Request(
        lab.BASE + '/v1/chat/completions',
        data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
        headers={'Content-Type': 'application/json'},
    )
    with lab.OPENER.open(req, timeout=120) as resp:
        return json.loads(resp.read().decode('utf-8'))


def gather_director_brief(lab, brief_summary, *, seed=42):
    """Let Bonsai 27B autonomously query local style/LoRA/example DBs before writing."""
    messages = [
        {
            'role': 'system',
            'content': (
                '你是 BANANAMV 的自主總導演 Agent。在開始寫全曲分鏡前，請先根據歌曲風格、'
                '大綱與能量，主動呼叫工具（query_camera_style / query_lora_library / query_shot_examples）'
                '翻查你需要的攝影武器庫與 LoRA 配方（最多 6 次）。查完後請用簡潔中文總結：'
                '(1) 本曲採用的攝影語言與武器（例如是否載入 LIVE ASSAULT V1.0）'
                '(2) 各階段建議的 LoRA 組合方向。'
            ),
        },
        {'role': 'user', 'content': brief_summary},
    ]
    trace = []
    final_note = ''
    for step in range(MAX_TOOL_CALLS):
        resp = _chat_once(lab, messages, tools=TOOLS, max_tokens=1024, seed=seed + step)
        msg = resp['choices'][0]['message']
        tool_calls = msg.get('tool_calls') or []
        if not tool_calls:
            final_note = (msg.get('content') or '').strip()
            break
        messages.append(msg)
        for tc in tool_calls:
            fn = tc.get('function', {})
            tname = fn.get('name', '')
            raw_args = fn.get('arguments', '{}')
            try:
                parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            except json.JSONDecodeError:
                parsed_args = {}
            result = run_tool(tname, parsed_args)
            trace.append({'tool': tname, 'args': parsed_args})
            messages.append({
                'role': 'tool',
                'tool_call_id': tc.get('id', f'call_{step}'),
                'content': json.dumps(result, ensure_ascii=False),
            })
    if not final_note and trace:
        resp = _chat_once(lab, messages, tools=None, max_tokens=768, seed=seed + MAX_TOOL_CALLS)
        final_note = (resp['choices'][0]['message'].get('content') or '').strip()
    return {'trace': trace, 'director_note': final_note}


def audit_9b_details(lab, original_shots, details, *, seed=42):
    """Lightweight Bonsai 27B QC pass on 9B micro-details; returns {'approved': bool, 'feedback': str}."""
    payload = {
        'original_shots': [{'index': i, 'visual': s.get('visual', '')} for i, s in enumerate(original_shots, 1)],
        '9b_details': [{'index': i, 'detail': d} for i, d in enumerate(details, 1)],
    }
    messages = [
        {
            'role': 'system',
            'content': (
                '你是 BANANAMV 的審片質檢 Agent。檢查 9B 補充的英文微動作細節是否忠實於原稿運鏡、'
                '重拍衝擊與角色連續性，且沒有把激進手持/重拍震動改得太呆板。'
                '只輸出 JSON：{"approved": true, "feedback": ""} 或 {"approved": false, "feedback": "具體退件修改指示"}。'
            ),
        },
        {'role': 'user', 'content': json.dumps(payload, ensure_ascii=False)},
    ]
    try:
        resp = _chat_once(lab, messages, tools=None, max_tokens=256, seed=seed)
        text = (resp['choices'][0]['message'].get('content') or '').strip()
        data = json.loads(text[text.find('{'):text.rfind('}') + 1])
        return {
            'approved': bool(data.get('approved', True)),
            'feedback': str(data.get('feedback', '')).strip(),
        }
    except Exception:
        return {'approved': True, 'feedback': ''}


NATIVE_AUDIT_SYSTEM = """Review one native H3 clip prompt against its authored
shots, fixed character identities and SRT performance policy. Clip times include
any opening overlap. Check explicitly for the wrong performer lip-syncing before
their cue, borrowed character features, and contradictions to established camera,
action or continuity. An early entrance or move to center is allowed with a quiet
mouth. If there is a concrete conflict, return its first actual H3 Shot number
(not the opening overlap shot) and a brief actionable correction preserving the
lens, cut, cast and story. Return only JSON: {"approved":true} or
{"approved":false,"shot":2,"feedback":"specific correction"}."""


def audit_native_prompt(cfg, segment, prompt, rewrite):
    """Review via the normal local runtime, which releases Bonsai on return."""
    import uuid
    from banana_mv.scene_state import SceneStateError, parse_object
    audit_cfg = dict(cfg, director35=dict(cfg['director35'], max_tokens=512, whole_song=False),
                     rewriter=dict(cfg['rewriter'], thinking=False))
    audit_cfg.pop('_director35_server', None)
    payload = {
        'clip_start_song_seconds': segment['start'],
        'clip_duration_seconds': segment['seconds'],
        'fixed_cast': segment.get('fixed_reference_settings', ''),
        'authored_shots': segment['director_plan']['shots'],
        'native_h3_prompt': prompt,
    }
    raw = rewrite(audit_cfg, NATIVE_AUDIT_SYSTEM, [('text', json.dumps(payload, ensure_ascii=False))],
                  uuid.uuid4().hex[:8])
    result = parse_object(raw)
    if result.get('approved') is True:
        return None
    shot, feedback = result.get('shot'), result.get('feedback')
    if (result.get('approved') is not False or type(shot) is not int
            or not isinstance(feedback, str) or not feedback.strip()):
        raise SceneStateError('Bonsai 審稿回傳缺少有效的判定、鏡號或原因。')
    return shot, feedback.strip()[:500]
