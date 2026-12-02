"""Whole-song planning and frame-exact shot assembly for H3."""
import json
import math
import re
import uuid
from pathlib import Path

from banana_mv.commission_guard import role_pictures
from banana_mv.core import FPS, map_image_mentions, normalize_mv_prompt
from banana_mv.director import INTENSITY, MODES, ORIGINAL_CUT_GUIDANCE
from banana_mv.direction_contract import H3_SECTIONS, validate_h3_sections
from banana_mv.director35 import DraftStreamInterrupted
from banana_mv.lyrics_reference import clean_lyric_output, excerpt, vocal_timeline, OUTPUT_POLICY
from banana_mv.mv_scope import clip_ending, ending_contract
from banana_mv.scene_state import SceneStateError, atomic_json, digest, parse_object
from banana_mv.shoot_plan import _apply_source_performance, _pictures
from banana_mv.shooting_rules import MOTION_COVERAGE_EN, PHYSICAL_VISUAL_EN, TRADITIONAL_CHINESE
from banana_mv.timed_slots import TIME_SPAN, parse_timed_source

VERSION = 7
DIRECT_SCRIPT = 8
SYSTEM = """You are directing the entire MV in one pass. Return only one JSON object.
Use this schema:
{"setup":"timeless appearance, visual style and named original picture bindings",
 "shots":[{"at":0,"mode":"story","picture_bindings":"local identity and current
 appearance using <Picture N> for referenced actors","visual":"final camera and
 action instructions for H3","continuation":"how this shot is sustained if bisected"}]}
All at values are absolute seconds from the start of the supplied song. Start at
zero, strictly increase, and keep every start before the actual song end. The next
shot's start ends the preceding shot. Write in the language of the user's brief.
One row is one filmable shot, not one processing interval. Never put timestamped
sub-shots inside a visual. Pick any supported mode per shot. Direct the song as
one continuous timeline. Choose shot starts by story and music. For shots with
ongoing action, include an optional continuation with the pose, props, location
and movement after the action has begun. Do not replay an already completed
action or move a timing cue. No new plot belongs in setup or picture_bindings.

Expand a rough cue into a complete, causal story unless this is an excerpt.
For a supplied developed story, preserve its order, mandatory milestones, roles
and ending. Adapt framing, local reactions and motion under the stated policy.
Respect the supplied ending contract. Use musical peaks and predicted sections
as optional timing evidence, never as a source of plot or character roles.
Only explicitly assigned or story-appropriate vocalists visibly lip-sync, in their
assigned shots, timed to source audio. Lyrics and optional SRT are reference
material, never dialogue, subtitles or words to copy. With no SRT use the source
audio and coarse music evidence without claiming exact lyric times. Do not
invent heard sounds. Use original picture numbers in setup, bindings and shots.
An unused reference must not create a character. Never require a new picture.
Write concrete framing, blocking, action, reaction and outcome, ready to film.
No notes for a downstream writer, no commentary, no extra JSON fields required."""


LEGACY_BATCH_SIZE = 3
SHOT_GROUP_SIZE = 7
BONSAI_RETRY_LIMIT = 3  # Three retries after the first attempt, per outline or pending shot batch.
CAST_CONTINUITY = (
    'Use one physical instance of each established character within a continuous scene. '
    'Multiple references assigned to the same character describe that same person. '
    'A close-up or change of viewpoint follows the existing character from their established '
    'position and ongoing movement. Keep that character\'s appearance on their own body '
    'in both foreground and background. Offscreen characters continue their action offscreen. '
    'Follow the authored cast and any explicitly scripted doubles, reflections or screen images.'
)
# Screenwriter rules adapted from the front-end "copy to AI" brief for the 35B
# outline pass. Python owns the timeline; the outline never writes shots.
OUTLINE_SYSTEM = """你是 BANANAMV 的編劇。你只寫「共同設定」與「逐段事件」，不寫鏡頭、切點、運鏡或英文提示詞；那是下一階段導演的工作。

輸入：Python 已提供歌曲總長、固定的 clip_windows（段落已切好）、參考圖編號、author_setup、音樂段落與能量、SRT（若有）、window_vocal_schedule（若有）與 active_action_loras（若有）。不要更動段落時間，也不要回頭提問。

只回傳一個 JSON 物件。頂層的 beats 必須是陣列，逐項對應 required_clip_indices。
setup 只放共同設定；逐段劇情寫進 beats 各項的 event。
每個 Python 時間窗只交一項，同窗的人聲、歌詞行、動作都放在該項，不另開槽。
格式：
{"setup":"共同設定中缺少的穩定事實或角色綁定",
 "beats":[{"index":<段號>,
   "scene":"地點、天氣、光線、空間層次與看得到的物件（新地點或光影轉換時寫明）",
   "cast":"本段看得到的角色",
   "event":"誰做了什麼具體動作 → 對方怎麼反應 → 造成什麼結果與情緒",
   "formation":"當段角色前後景深、站位幾何與走位關係（選填）",
   "end_state":"段尾的站位、朝向、道具，以及服裝或身上的狀態（濕、髒、破損、受傷）",
   "activity":"本段主要活動，限支援清單",
   "style":"幾個動作、舞種或曲風關鍵字，沒有就留空"}],
 "notebook":"給後面導演階段的筆記：全片視覺母題與光影演進；母題在哪裡埋、哪裡回收；招牌運鏡或剪接大招（局部微距推進、前景物體遮擋換人、第一人稱迎擊、荷蘭角、甩鏡、平行蒙太奇對切等）打算放在哪幾段、各幾次（600 字內）"}

共同設定：只寫整首不變的事實——角色外貌與原始服裝（依原圖，不加配件）、體型比例、非人類角色的身體結構與移動方式、多條故事線時各角色所屬場景。author_setup 具權威，不要重複它。使用原始參考圖編號。不寫大綱、未來劇情、結局或導演意圖。

逐段事件：
- 每個 clip_window 都要填，依序，不跳號。
- 一段 1～3 件事，要具體且有張力：「A 把信摔在桌上，B 停下腳步回頭，兩人僵在原地」，不要「氣氛緊張」；「A 轉身甩開外套掠過前景，B 低重心滑步切入接棒同一組舞步」，不要「熱舞」。
- 拒絕單人乾站與輪流排隊做體操：即使單人主唱，也善用暗場局部細節（飾物、鞋底、樂器、手部蓄力）、前後景深窺視、貼身卡位、高低位差（蹲姿環繞 vs 中軸領唱）或雙線平行敘事鋪陳壓迫感與戲劇因果。
- 嚴格對齊 window_vocal_schedule 與 SRT：前奏或標示 INSTRUMENTAL／無聲部的區間嚴禁寫成角色張嘴唱歌，改用環境光影揭示、肢體蓄力、步伐鋪墊或道具互動建立懸念，並在人聲落點（Vocal Drop）精準爆發或完成主唱權交接。
- 若提供 active_action_loras（已掛載的舞蹈、節拍、編舞或武打模型），事件設計主動發揮該專長（如明確的舞種步伐交錯、攻防距離與受擊反應），不寫空泛標籤。
- 嚴守 H3 物理可拍性：除非使用者劇本明寫，禁止「跳上他人肩膀疊羅漢、無支撐懸空飛天、多人肢體複雜纏繞」等易穿模崩壞動作；改用肩部微撞讓位、前景橫越遮擋、圍圈 Cypher 等紮實物理調度。
- 每個關鍵動作（出手、碰撞、轉身、落地、交換位置）只發生一次，不重演；已發生的事不在下一段重寫。
- 動作可在段尾沒做完（手伸到一半、舞步轉到一半），下一段同方向接著做完，不倒退重來。
- 多人在場時每個人都有反應和視線，不罰站。
- 還沒登場的角色不能出現。非最後一段不謝幕、不淡出；最後一段照使用者指定收尾。
- 使用者寫好的事件、角色、先後順序與結局要保留；粗 CUE 則發展成完整的因果，重複出現的母題在相關段落回收。
- 粗 CUE 裡的剪接點子（例如不完整切鏡、硬切到另一條線、動作呼應、朝鏡頭逼近）保留在落點那一段的事件裡；重複的招式只放在故事的關鍵時刻，一次比一次強。
- 依曲風與能量決定事件密度：快歌、副歌、打鬥或舞蹈段落動作密；抒情或安靜段落事件少而深。
- 用音樂段落和 SRT 對齊事件；不抄歌詞，不編 SRT，沒有 SRT 的區間不判定為間奏或靜音。
- 有 SRT 才知道誰在唱；沒標聲部就不指定，不叫角色停下來站著唱。
- 不用空泛詞：epic、cinematic、壯觀、震撼、充滿能量。
- 人物一律照 cast_bindings 的 S 標籤與原名稱呼，不翻譯成其他譯名，也不互換；setup 不重寫已綁定的角色。
- 欄位內容用使用者劇本的語言。

參考索引：BANANAMV 有一份實拍驗證過的範例索引，列在 REFERENCE INDEX。不要盲猜拍法：段落的活動或曲風符合某一列時，把該列的關鍵字寫進 style（例如詠春對打寫「wing chun push hands」），Python 會在導演階段調出那份範例。沒有相符的就留空，導演會依通則寫。"""

SLOT_SYSTEM = """Write shots for every supplied clip window, in order. Return one JSON object:
{"clips":[{"index":<slot index>,"handoff":"concise visible state at the cut out",
 "shots":[{"at":0,"mode":"story",
 "picture_bindings":"identity or current appearance unique to this shot",
 "visual":"finished English H3 camera prose"}]}]}
Follow the whole-song outline and the current window's source notes. Shared
setup applies throughout. Use original picture numbers and the requested
one-based slot index. Put a shot at 0. Other shot starts are clip-local and must
increase strictly below the window's duration.
Never slice a window mechanically into fixed equal intervals (e.g. 0s, 3s, 6s,
9s, 12s); place cuts organically on vocal entries/handoffs, musical accents,
foreground occlusion wipes or mid-action transitions.
Python computes shot ends, overlap, media numbering and H3 fields.
Continue the first supplied window from incoming_handoff. For each later window,
continue from the preceding window's handoff in this response. Capture final
positions, appearance, props and ongoing motion in one or two sentences.
Start the clock at 0 for every slot, regardless of its index.
Treat music cues as action or editing options; a beat does not require a cut.
The window's planned keys are the outline's scene, cast, activity, style,
formation and end state. Follow them unless the window's source notes say otherwise.
Assign mode by actual on-screen activity. Honor authored events, roles,
chronology and ending. Develop recurring visual motifs.
Write finished English H3 camera prose with concrete lens focal lengths (e.g.
20mm/24mm low wide, 35mm/50mm handheld, 85mm portrait, 100mm macro), physical
camera movement (rack focus, shoulder-mounted bob, whip-pan with slight inertial
overshoot, dolly/arc), blocking, physical action and reaction. Give each
viewpoint a new detail to reveal. Vary shot count by action, preserving
deliberate long takes.
Use measured or predicted music features as clues. Honor explicit SRT times,
roles and vocal_schedule: during [INSTRUMENTAL / NO LIP-SYNC] spans keep mouths
closed or breathing naturally without fake lip-sync, and land decisive framing
when a tagged vocal drops. Do not copy lyrics, recite them, or add subtitles.
Untagged time does not imply silence. Do not invent heard sounds or new picture
references.
The supplied images and shared JSON describe fixed production context. Apply the
outline's camera and motif notes and any supplied creative_library ingredients
(including mounted action/dance LoRA capabilities) where relevant. Write one
complete clips entry for each window in the final JSON, following
required_clip_indices exactly.
After each non-final entry, write a comma and continue with the next index.
Close the clips array and end the response only after the last required index.
Optional reference examples illustrate detail only.
Reserve the ending for its assigned slot. cast_bindings is the authoritative
cast table. Name performers by their role label and original name (`S1` traits
stay on `S1`, never swapped onto another S-role). Never translate, swap or
reassign them."""


# Distilled from validated BANANAMV renders (Dangerous Contract, Little Boxing
# King, Max Power, Banana Sect Abbot). Directorial deliverables, not a rigid
# word-count or keyword acceptance gate.
SHOT_CRAFT = """SHOT CRAFT — DIRECTOR'S DELIVERABLE:
You are the executing director, choreographer, cinematographer and editor.
Turn each rough commission into a complete, filmable sequence, not a synopsis.
For each window, design the following together and write the actual decisions
into the finished English visual of each shot, not just into your thinking.

- Blocking: establish each visible performer's position, facing, travel path,
  depth, interaction and ongoing action. Offscreen performers continue their
  established activity; a new viewpoint does not create another performer.
- Physical choreography: build complete action phrases appropriate to the
  character, activity and available time. Specify preparation, supporting foot
  or point of support, weight transfer, limb trajectory, accent or contact,
  reaction and release into the next action as applicable. A dance or fighting
  move name is a starting point, not the finished description.
- Performance: direct gaze, expression, emotional changes, reactions and the
  assigned singer's delivery. Give other visible performers independent,
  purposeful motion appropriate to the scene, not generic background movement.
- Cinematography: choose framing, height, angle and useful lens; specify the
  camera's path, direction, speed and destination. Use foreground, occlusion,
  perspective and parallax to reveal a new detail or reaction. In energetic
  scenes use motivated aggressive tracking, fast pushes, low wide angles,
  short arcs and contrasting close-ups; quiet scenes can hold a deliberate take.
  Camera speed is independent of performer speed.
- Editing: decide shot count, duration and cut points from action, emotion,
  musical structure and vocal handoffs. Use scale, direction and speed contrast.
  Cut on a specific visual or musical event; when cutting mid-action, continue
  the same physical motion in the next view instead of replaying it.
- Physical world: describe relevant contact, momentum, material response
  (fabric, hair, beads, dust, props), light and shadows in the established space.
  Distinguish the main musical pulse from fast melodic subdivisions: complete
  dance phrases follow the groove, while assigned instrument gestures follow
  their own parts. Do not convert every transient into a body hit or a cut.
- Handoff: record the actual ending position, facing, ongoing movement, props
  and vocal state concisely; carry this state into the next window.

Every visual must contain the concrete, applicable decisions needed to film
that shot: who does what, how the action unfolds, what the camera reveals and
how the shot leads into the next. Write executable camera prose, not advice,
abstract intensity labels or a list of move names. Vary staging, framing and
action phrases to serve the event, not to fill a checklist. Keep established
movement vocabulary; avoid unassigned flips, lifts, rolls or spins.

When the author supplies a finished timed SHOT script, preserve its shot count,
start times, visible cast, action, camera, props, vocal assignment and handoff.
Do not redesign, compress into keywords or add new events. Only adapt the
format and role labels for delivery. Reference examples teach craft, not events."""

_MAX_EXAMPLES = 2


def _slot_examples(req, windows, setup):
    """Select up to two references for this batch, outside the fixed prefix."""
    from banana_mv.director_examples import example_prompt, select_example
    fallback = req.get('director', 'auto')
    chosen, examples = set(), []
    for window in windows:
        planned = window.get('planned') or {}
        mode = planned.get('activity') or (fallback if fallback in MODES else None)
        if not mode:
            continue
        style = ' '.join(filter(None, (planned.get('style', ''), setup)))
        item = select_example(mode, style)
        if not item or item['source'] in chosen or len(examples) >= _MAX_EXAMPLES:
            continue
        chosen.add(item['source'])
        examples.append(example_prompt(mode, style))
    return examples


def _slot_system():
    return '\n\n'.join([SLOT_SYSTEM + '\n' + MOTION_COVERAGE_EN + '\n' + PHYSICAL_VISUAL_EN + '\nSupported modes: ' + ', '.join(MODES),
                         CAST_CONTINUITY, SHOT_CRAFT])


def _visual(value, label, req, count, required=True):
    if not isinstance(value, str) or required and not value.strip():
        raise SceneStateError(f'全曲拍攝稿缺少有效的 {label}。')
    value, _ = clean_lyric_output(value, req)
    if not value.strip() and not required:
        return ''
    return normalize_mv_prompt(map_image_mentions(value, count), count)


def _shot_rows(shots, req, count, duration, label):
    if not isinstance(shots, list) or not shots:
        raise SceneStateError(f'{label}拍攝稿缺少 shots。')
    result = []
    previous = -1
    for index, row in enumerate(shots):
        at = row.get('at') if isinstance(row, dict) else None
        if type(at) not in (int, float) or not math.isfinite(at) or not 0 <= at < duration:
            raise SceneStateError(f'{label}第 {index + 1} 鏡起點無效（{at!r}；範圍為 0 至 {duration:g} 秒，終點不含）。')
        frame = math.floor(at * FPS + 1e-7)
        if frame <= previous or index == 0 and at != 0:
            raise SceneStateError(f'{label}鏡頭須從 0 秒開始，且每鏡至少相隔一影格。')
        mode = row.get('mode')
        if not isinstance(mode, str) or mode not in MODES:
            raise SceneStateError(f'{label}第 {index + 1} 鏡的拍攝模式無效。')
        result.append({'frame': frame, 'mode': mode,
                       'bindings': _visual(row.get('picture_bindings', ''), 'picture_bindings', req, count, False),
                       'visual': _visual(row.get('visual'), 'visual', req, count),
                       'continuation': _visual(row.get('continuation', ''), 'continuation', req, count, False)})
        previous = frame
    return result


def _validated(raw, req, count, duration):
    data = parse_object(raw)
    setup = _visual(data.get('setup', ''), 'setup', req, count, False)
    return setup, _shot_rows(data.get('shots'), req, count, duration, '全曲')


def slice_shots(shots, segments):
    """Intersect authored shots with frame-exact source windows."""
    total_frames = segments[-1]['start_frame'] + segments[-1]['frames']
    ends = [shot['frame'] for shot in shots[1:]] + [total_frames]
    result = []
    for segment in segments:
        start = segment['start_frame']
        end = start + segment['frames']
        local = []
        for shot, stop in zip(shots, ends):
            if shot['frame'] >= end or stop <= start:
                continue
            continued = shot['frame'] < start
            visual = shot['visual']
            if continued:
                visual = shot['continuation'] or (
                    'Continue this shot already in progress. Maintain the current scene, pose '
                    'and props, and show only the remaining action. Shot context: ' + visual)
            local.append({
                'frame': max(shot['frame'], start) - start,
                'frames': min(stop, end) - max(shot['frame'], start),
                'mode': shot['mode'],
                'bindings': shot['bindings'],
                'visual': visual,
            })
        primary = max(local, key=lambda shot: shot['frames'])['mode']
        result.append({'index': segment['index'], 'mode': primary, 'shots': local,
                       'event': shot_text(local, include_bindings=True)})
    return result


def shot_text(shots, overlap=0, *, include_bindings=False):
    lines = []
    if overlap:
        lines.append('[Shot 1] Continue through the five supplied overlapping frames in order.')
    for index, shot in enumerate(shots, len(lines) + 1):
        time = round((shot['frame'] + overlap) / FPS * 1000)
        minutes, rest = divmod(time, 60000)
        seconds, milliseconds = divmod(rest, 1000)
        marker = f' At {minutes:02d}:{seconds:02d}.{milliseconds:03d},' if index > 1 else ''
        binding = f'{shot["bindings"]} ' if include_bindings and shot["bindings"] else ''
        lines.append(f'[Shot {index}]{marker} {binding}{shot["visual"]}')
    return '\n'.join(lines)


def flatten_setup_headings(setup):
    """Keep pasted native prompt content without nesting its reserved headings.

    A reused Ref2VA prompt (including a partial envelope ending just before
    the shots) is valid source material. Rename only its header tokens on a
    compilation copy; never change the author setup or checkpoint fingerprint.
    """
    headings = r'(?m)^([ \t]*)(' + '|'.join(H3_SECTIONS) + r')[ \t]*:'
    return re.sub(headings, lambda m: m[1] + '【' + m[2].replace('_', ' ').title() + '】', setup)


def direct_script_prompt(req, segment, picture_count, tail):
    """Package just this authored interval for H3 without invoking 9B."""
    setup = flatten_setup_headings(segment.get('fixed_reference_settings', ''))
    event = segment['director_plan']['event']
    audio = '<Audio 1>: fully_copy. Preserve the supplied source track and its timing.'
    values = [
        'Use the original reference images according to the author’s bindings.',
        setup or 'Follow the author’s instructions for this interval.',
        audio,
        '[Shot 1] ' + (
            '以下秒數皆以本段第一幀為 0 秒。每個時間碼是目前鏡頭裡的動作提示。'
            '依原稿維持攝影機的連續位置與運動。\n\n'
            if segment['director_plan'].get('authored_cues') and not req.get('dynamic_cuts', True) else ''
        ) + event,
        audio,
        'Use the supplied soundtrack.',
    ]
    prompt = '\n\n'.join(f'{key}:\n{value}' for key, value in zip(H3_SECTIONS, values))
    if tail:
        prompt = re.sub(r'<Picture (\d+)>', lambda m: f'<Picture {int(m[1])+1}>', prompt)
        opening = '<Picture 1> 是上一段交接的起始畫面。'
        if segment['director_plan'].get('authored_cues'):
            opening += ('從畫面中的位置與朝向延續。角色、載具與攝影機各自維持原有行進方向和動勢，'
                        '到原稿指定的時間才轉向或變速。攝影機的朝向及移動與載具獨立，'
                        '攝影機倒飛時，載具仍照原稿沿自己的路線行駛。')
        prompt = prompt.replace('detailed_description:\n[Shot 1] ',
                                'detailed_description:\n[Shot 1] ' + opening + '\n\n', 1)
    validate_h3_sections(prompt)
    return normalize_mv_prompt(prompt, picture_count + int(bool(tail)))


def _cast_reference_table(setup):
    # Only explicit role bindings describe characters. A scene or prop image
    # belongs to its own shot instructions.
    pictures_by_role = {}
    names = {}
    for line in setup.splitlines():
        parts = _binding_parts(line) or ()
        roles = [role for part in parts if (role := _role(part))]
        if len(roles) == 1:
            role = roles[0]
            pictures = pictures_by_role.setdefault(role, {})
            pictures.update(dict.fromkeys(_PICTURE_REF.findall(line)))
            aliases = names.setdefault(role, {})
            for part in parts:
                if not _PICTURE_REF.search(part) and (name := _name(part)):
                    aliases[name] = None
    for role, picture in role_pictures(setup).items():
        pictures_by_role.setdefault(role, {picture: None})

    return pictures_by_role, names


# The director writes original-image ordinals, not H3's shifted ordinals.
# Normalize both native tags and the bare English form seen in 35B shot rows.
_PICTURE_TAG = re.compile(
    r'<\s*(?:Picture|Image)\s*(\d+)\s*>|'
    r'(?<![A-Za-z0-9_<])Picture[ \t]+(\d+)(?![A-Za-z0-9_>])', re.I)
_SHOT_PREFIX = re.compile(
    r'^\s*\[Shot\s+\d+\]\s*(?:At\s+\d{1,3}:\d{2}(?:\.\d+)?\s*[,，:：]\s*)?', re.I)
_ROLE_TOKEN = re.compile(r'(?<![A-Za-z0-9_<])S([1-9]\d*)(?![A-Za-z0-9_])', re.I)
_PICTURE_LIST = r'<Picture \d+>(?:\s*(?:[,，、/&]|and\b|與|及)\s*<Picture \d+>)*'


def _original_picture_tags(text, count):
    text = map_image_mentions(text, count)
    return _PICTURE_TAG.sub(lambda m: f'<Picture {int(m[1] or m[2])}>', text)


def _compile_shot_field(text, pictures_by_role, names, count):
    """Canonicalize explicit cast references, not the director's action prose."""
    while match := _SHOT_PREFIX.match(text):
        text = text[match.end():]
    text = _original_picture_tags(text, count)
    # Only unambiguous authored aliases can resolve a contradictory label.
    owners = {}
    for role, aliases in names.items():
        for alias in aliases:
            owners.setdefault(alias, set()).add(role)
    aliases = {name: next(iter(roles)) for name, roles in owners.items() if len(roles) == 1}
    unique_names = {role: [name for name, owner in aliases.items() if owner == role]
                    for role in pictures_by_role}
    text = fix_cast_labels(text, unique_names)
    if aliases:
        alias_pattern = '|'.join(re.escape(name) for name in sorted(aliases, key=len, reverse=True))
        text = re.sub(r'(?<![A-Za-z0-9_<])[Ss][1-9]\d*(\s*)(' + alias_pattern + r')(?![A-Za-z0-9_])',
                      lambda m: aliases[m[2]] + m[1] + m[2], text)

    # Repair only an explicit actor-to-picture association. A separate prop,
    # location, or another character in the same shot keeps its own reference.
    for role, allowed in pictures_by_role.items():
        actor_names = sorted(unique_names.get(role, ()), key=len, reverse=True)
        role_pattern = r'(?<![A-Za-z0-9_<])' + re.escape(role) + r'(?![A-Za-z0-9_])'
        subject_pattern = r'<Subject\s+' + re.escape(role[1:]) + r'>'
        actor = '(?:' + role_pattern + '|' + subject_pattern + ')'
        if actor_names:
            name_pattern = '(?:' + '|'.join(map(re.escape, actor_names)) + ')'
            actor = ('(?:' + actor + r'(?:\s*' + name_pattern + r'|\s*[（(]\s*'
                     + name_pattern + r'\s*[）)])?|' + name_pattern + ')')
        pattern = re.compile(r'(' + actor + r'\s*(?:[（(]\s*|[=＝:：]\s*))('
                             + _PICTURE_LIST + r')(?=\s*(?:[）)]|[，,。；;]|$))')

        def repair(match):
            refs = re.findall(r'<Picture \d+>', match[2])
            return match[1] + (match[2] if all(ref in allowed for ref in refs)
                               else ', '.join(allowed))

        text = pattern.sub(repair, text)
    text = _ROLE_TOKEN.sub(
        lambda m: f'<Subject {m[1]}>' if ('S' + m[1]) in pictures_by_role else m[0],
        text)
    return normalize_mv_prompt(text, count) if text.strip() else text


def _subject_definitions(setup, table=None):
    pictures_by_role, names = table if table is not None else _cast_reference_table(setup)
    lines = [CAST_CONTINUITY]
    if pictures_by_role:
        lines.append('Apply these authored character references in every shot. Shot directions determine visibility and current appearance.')
    for role, pictures in pictures_by_role.items():
        aliases = ', '.join(names.get(role, ()))
        label = f'{role} ({aliases})' if aliases else role
        lines.append(f'<Subject {role[1:]}> — {label}: {", ".join(pictures)}.')
    return '\n'.join(lines)


def h3_prompt(req, segment, picture_count, tail):
    row = segment['director_plan']
    overlap = segment.get('handoff_overlap_frames', 0) if tail else 0
    setup = flatten_setup_headings(segment.get('fixed_reference_settings', ''))
    audio = '<Audio 1>: fully_copy. Preserve the supplied source track and its timing.'
    definitions = 'Apply the original-picture bindings and current appearance stated in each shot.'
    shots = row['shots']
    if req.get('whole_song_director'):
        # Compile a copy, leaving the saved director plan and its digest intact.
        setup = _original_picture_tags(setup, picture_count)
        if setup.strip():
            setup = normalize_mv_prompt(setup, picture_count)
        table = _cast_reference_table(setup)
        definitions = _subject_definitions(setup, table)
        shots = [dict(shot, **{
            key: _compile_shot_field(shot.get(key, ''), *table, picture_count)
            for key in ('bindings', 'visual')
        }) for shot in shots]
    body = shot_text(shots, overlap, include_bindings=True)
    values = [definitions, setup or 'Follow the assigned shots in order.',
              ('Preserve assigned reference facial identity. ' if req.get('face_identity', True) else '') + audio,
              body, audio + ' ' + OUTPUT_POLICY,
              'Use only the music in <Audio 1>.']
    prompt = '\n\n'.join(f'{key}:\n{value}' for key, value in zip(H3_SECTIONS, values))
    if req.get('whole_song_director'):
        vocals = vocal_timeline(excerpt(req, segment))
        if vocals:
            for cue in vocals:
                cue['clip_start'] += overlap / FPS
                cue['clip_end'] += overlap / FPS
            prompt = _apply_source_performance(prompt, vocals, setup)
    if tail:
        prompt = re.sub(r'<Picture (\d+)>', lambda m: f'<Picture {int(m[1])+1}>', prompt)
        if req.get('whole_song_director'):
            prompt = prompt.replace('subject_definitions:\n', 'subject_definitions:\n'
                                    '<Picture 1> is the supplied opening continuity frame.\n', 1)
        else:
            prompt += '\n<Picture 1> is the supplied opening continuity frame.'
    validate_h3_sections(prompt)
    return normalize_mv_prompt(prompt, picture_count + int(bool(tail)))


def _repair_batch_json(raw, limit=LEGACY_BATCH_SIZE):
    """Repair known wrapper mistakes at parser-confirmed clip boundaries."""
    source = re.sub(r'^\x60\x60\x60(?:json)?\s*|\s*\x60\x60\x60$', '', raw.strip(), flags=re.I)
    repairs = 0
    while True:
        try:
            parsed = json.loads(source)
        except json.JSONDecodeError as error:
            pos = error.pos
            if error.msg == 'Extra data' and re.fullmatch(r'\]\s*\}', source[pos:]):
                prefix = parse_object(source[:pos])
                if set(prefix) == {'clips', 'index', 'handoff', 'shots'}:
                    clips = prefix.pop('clips')
                    if (isinstance(clips, list) and 0 < len(clips) < limit
                            and isinstance(clips[-1], dict)
                            and type(clips[-1].get('index')) is int
                            and type(prefix['index']) is int
                            and prefix['index'] == clips[-1]['index'] + 1):
                        return {'clips': [*clips, prefix]}
                return None
            if (repairs >= limit - 1 or error.msg != "Expecting ',' delimiter"
                    or not re.search(r'\]\s*\}\s*$', source[:pos])
                    or not re.match(r'\}\s*,\s*\{\s*"index"\s*:', source[pos:])):
                return None
            source = source[:pos] + source[pos + 1:]
            repairs += 1
        else:
            if repairs and isinstance(parsed, dict) and list(parsed) == ['clips']:
                return parse_object(source)
            return None


class _ClipStream:
    """Commit each complete, ordered clip object as it arrives."""

    _prefix = re.compile(r'^\s*(?:\x60\x60\x60(?:json)?\s*)?\{\s*"clips"\s*:\s*\[\s*(?=\{)')
    _separator = re.compile(r'\s*,\s*(?=\{)')

    def __init__(self, accept, limit, *, defer_validation=False):
        self.accept = accept
        self.limit = limit
        self.saved = 0
        self.cursor = None
        self.decoder = json.JSONDecoder()
        self.defer_validation = defer_validation
        self.validation_error = None

    def feed(self, text):
        # Keep the SSE transport alive long enough to save the raw response;
        # report a rejected complete slot to Python once the call returns.
        if self.validation_error is not None or '}' not in text:
            return
        while self.saved < self.limit:
            if self.cursor is None:
                match = self._prefix.match(text)
            else:
                match = self._separator.match(text, self.cursor)
            if not match:
                return
            try:
                slot, end = self.decoder.raw_decode(text, match.end())
            except json.JSONDecodeError:
                return
            try:
                self.accept(slot)
            except ValueError as error:
                if not self.defer_validation:
                    raise
                self.validation_error = error
                return
            self.cursor = end
            self.saved += 1


def _recover_batch(work, label, previous_error):
    if not previous_error.startswith('狀態回傳不是有效 JSON：'):
        return None
    candidates = list(work.glob(f'whole_song_{label}_????????_raw.txt'))
    if not candidates:
        return None
    path = max(candidates, key=lambda candidate: candidate.stat().st_mtime_ns)
    raw = path.read_text(encoding='utf-8')
    try:
        parse_object(raw)
    except SceneStateError as error:
        if str(error) == previous_error:
            return _repair_batch_json(raw)
    return None


# Shot-level timing arrays are for the shot-writing passes only. The outline
# leaves timing to them, so it receives coarse sections and energy instead.
_OUTLINE_DROP = ('transient_candidates_s', 'predicted_downbeats_s')
_KEY_LIMIT = 400


def _outline_task(task):
    """Remove duplicate timed prose and shot-only timing from the outline input."""
    music = {key: value for key, value in task['music'].items() if key not in _OUTLINE_DROP}
    music['time_basis'] = ('Window boundaries, source notes, SRT, and global music cues are song-relative. '
                           'Section times within each window are clip-relative.')
    windows = [{key: value for key, value in window.items() if key not in _OUTLINE_DROP}
               for window in task['clip_windows']]
    brief = task['brief']
    assigned = [chapter for window in windows for chapter in window.get('source_notes', [])]
    if assigned:
        timed = parse_timed_source(brief)
        # The parser's first result is the unscoped text. Only replace the full
        # brief if every parsed chapter is represented in the mapped windows.
        # For an unusual incomplete mapping, preserve the authoritative source.
        if timed is not None and all(chapter in assigned for chapter in timed[1]):
            brief = timed[0]
    return {**task, 'brief': brief, 'music': music, 'clip_windows': windows}


def _outline_beats(outline, required_indices):
    beats = outline.get('beats')
    required = len(required_indices)
    if not isinstance(beats, list):
        raise SceneStateError(f'全曲大綱需要頂層 beats 陣列，內含 {required} 個段落槽。')
    if len(beats) != required:
        raise SceneStateError(f'全曲大綱需要 {required} 個段落槽，實收 {len(beats)} 槽。')
    for number, beat in zip(required_indices, beats):
        if not isinstance(beat, dict) or type(beat.get('index')) is not int or beat['index'] != number:
            raise SceneStateError(f'全曲大綱第 {number} 槽的 index 不符；請依 required_clip_indices 順序交稿。')
        if not isinstance(beat.get('event'), str) or not beat['event'].strip():
            raise SceneStateError(f'全曲大綱第 {number} 槽缺少 event 文字。')
    return beats


def _beat_keys(beat, req, count):
    """Optional outline index keys. A malformed key is dropped, never fatal."""
    keys = {}
    activity = beat.get('activity')
    if isinstance(activity, str) and activity.strip().lower() in MODES:
        keys['activity'] = activity.strip().lower()
    for name in ('scene', 'cast', 'style', 'formation', 'end_state'):
        value = beat.get(name)
        if isinstance(value, str) and value.strip():
            value = _visual(value, name, req, count, False).strip()
            if value:
                keys[name] = value[:_KEY_LIMIT]
    return keys


_ROLE = re.compile(r'\bS\d+\b', re.I)
_PICTURE_REF = re.compile(r'<Picture \d+>|@圖片\d+|圖片\d+')
# 'SHOT 01｜0.000–3.200s', 'SHOT 01 | …', 'Shot 1: …', 'SHOT 01 (0.0-3.5s)', 'SHOT 01 0.0–3.2s'
_SHOT_LINE = re.compile(r'\bSHOT\s*\d+\s*(?:[｜|:：(（]|\d+(?:\.\d+)?\s*s?\s*[–~-])', re.I)
_NOTE_SKIP = re.compile(r'^\s*(?:[━─=＝-]{3,}|Audio:|Shot\b|SHOT\b|otherwise\b|\d+(?:\.\d+)?\s*[–-]\s*\d)', re.I)


_ROLE_HEAD = re.compile(r'\s*(S\d+)(?![\w+])', re.I)


def _binding_parts(line):
    """Split a binding line; None when it binds no picture.

    Accepts '<Picture 1>＝西索＝S1', 'S2 = <Picture 2> = 小語',
    '<Picture 1> = 蕉大師 = S1，演唱會男主唱…' and 'S1：<Picture 1> 蕉大師'.
    """
    if not _PICTURE_REF.search(line):
        return None
    parts = re.split(r'[＝=]', line)
    if len(parts) < 2:
        parts = re.split(r'[：:]', line, maxsplit=1)
    parts = [part.strip(' \t。．.，,；;') for part in parts]
    return [part for part in parts if part] if len(parts) >= 2 else None


def _role(part):
    match = _ROLE_HEAD.match(part)
    return match[1].upper() if match else None


def _name(part):
    """The bare name in a binding part ('蕉彌，拳擊手…' / '<Picture 1> 蕉大師' -> name), else None."""
    if _role(part):
        return None
    text = _PICTURE_REF.sub(' ', part).strip(' \t、,，')
    head = re.split(r'[（(，,。、；;：:]', text)[0].strip()
    if not head or len(head) > 24 or re.search(r'\s{2,}', head):
        return None
    return head


def cast_names(author_setup):
    """{role: [names]} from authored binding lines (any number of roles)."""
    names = {}
    for line in str(author_setup or '').splitlines():
        parts = _binding_parts(line)
        if not parts:
            continue
        roles = [role for role in map(_role, parts) if role]
        if len(roles) == 1:
            names.setdefault(roles[0], []).extend(name for name in map(_name, parts) if name)
    return names


def cast_pictures(author_setup):
    """{name: picture} for names bound to exactly one picture, singers or not."""
    found = {}
    for line in str(author_setup or '').splitlines():
        parts = _binding_parts(line)
        if not parts:
            continue
        pictures = [ref for part in parts for ref in re.findall(r'<Picture \d+>', part)]
        for name in filter(None, map(_name, parts)):
            found[name] = pictures[0] if len(pictures) == 1 else None
    return {name: picture for name, picture in found.items() if picture}


def cast_bindings(author_setup):
    """Python-owned cast table sent to every 35B call: every picture binding the
    author wrote (singers, non-singing cast and locations); never model-written."""
    rows = []
    for line in str(author_setup or '').splitlines():
        parts = _binding_parts(line)
        if parts:
            rows.append(' = '.join(parts))
    return rows


def fix_cast_labels(text, names, pictures=None):
    """Correct 'name (S2)' / 'S2 (name)' and 'name (<Picture N>)' that contradict the table."""
    for role, aliases in names.items():
        for name in aliases:
            escaped = re.escape(name)
            text = re.sub(escaped + r'(\s*[（(]\s*)S\d+(\s*[）)])', lambda m: name + m.group(1) + role + m.group(2), text)
            text = re.sub(r'S\d+(\s*[（(]\s*)' + escaped + r'(\s*[）)])', lambda m: role + m.group(1) + name + m.group(2), text)
    for name, picture in (pictures or {}).items():
        text = re.sub(re.escape(name) + r'(\s*[（(]\s*)<Picture \d+>(\s*[）)])',
                      lambda m: name + m.group(1) + picture + m.group(2), text)
    return text


def authored_beats(task):
    """When every window already carries a SHOT-level script, use it as the outline.

    Summarizing a finished script only loses detail and risks swapping cast,
    so these commissions skip the 35B outline call entirely.
    """
    beats = []
    for window in task['clip_windows']:
        notes = window.get('source_notes') or []
        lines = [line for chapter in notes for line in chapter.get('actions', [])]
        if not notes or not any(_SHOT_LINE.search(line) for line in lines):
            return None
        head = []
        for chapter in notes:
            head.append(chapter.get('title', ''))
            for line in chapter.get('actions', []):
                if _SHOT_LINE.search(line):
                    break
                if line.strip() and not _NOTE_SKIP.match(line):
                    head.append(line.strip())
        beats.append('；'.join(filter(None, head))[:400])
    return beats


# Python's factual camera ledger: what the accepted shots actually filmed.
def _note(value):
    return re.sub(r'\s+', ' ', value).strip()[:600] if isinstance(value, str) else ''


_SRT_TAG = re.compile(r'^\s*(\[\s*S[1-9]\d*(?:\s*\+\s*S[1-9]\d*)*\s*\])', re.I)


def _window_vocal_schedule(local_cues, duration):
    """Summarize clip-local instrumental gaps and tagged vocal windows for 35B."""
    if not local_cues:
        return f'0.00-{duration:.2f}s: [INSTRUMENTAL / NO TAGGED VOCALS]'
    rows = []
    first_start = max(0.0, float(local_cues[0]['clip_start']))
    if first_start >= 1.0:
        rows.append(f'0.00-{first_start:.2f}s: [INSTRUMENTAL / NO LIP-SYNC]')
    for cue in local_cues:
        cs = max(0.0, float(cue['clip_start']))
        ce = min(float(duration), float(cue['clip_end']))
        match = _SRT_TAG.match(cue.get('text', ''))
        label = match[1].upper().replace(' ', '') if match else 'VOCAL'
        rows.append(f'{cs:.2f}-{ce:.2f}s: {label}')
    return '; '.join(rows)


def _active_lora_hints(req, segment=None):
    """Return enabled Action/Dance LoRA capability descriptions when present."""
    from banana_mv.core import action_loras_for_segment
    from banana_mv.director_library import LORA_HINTS
    loras = action_loras_for_segment(req, segment) or {}
    return [LORA_HINTS[key] for key in LORA_HINTS if loras.get(key, {}).get('enabled')]


def _slot_library(req, segments_slice, windows):
    """Attach active LoRA guidance and specialty movement/camera ingredients per batch."""
    from banana_mv.dance_library import dance_prompt
    from banana_mv.director_library import (ACTING_LIBRARY, CAMERA_LIBRARY,
                                            EDIT_LIBRARY, MODE_LIBRARY, _format, _rank)
    sections = []
    lora_hints = _active_lora_hints(req, segments_slice[0] if segments_slice else None)
    if lora_hints:
        sections.append('ACTIVE DOWNSTREAM ADAPTERS:\n' + '\n'.join('- ' + h for h in lora_hints))
    modes = []
    fallback = req.get('director', 'auto')
    for window in windows:
        mode = (window.get('planned') or {}).get('activity') or (fallback if fallback in MODES else None)
        if mode in MODES and mode not in modes:
            modes.append(mode)
    if not modes and lora_hints:
        if any('Dance' in h or 'Beat-sync' in h or 'Choreography' in h for h in lora_hints):
            modes.append('dance')
        if any('Combat' in h or 'Fight Flow' in h for h in lora_hints):
            modes.append('action')
    event_text = ' '.join(
        ' '.join(filter(None, ((w.get('planned') or {}).get('style', ''),
                               (w.get('planned') or {}).get('scene', ''))))
        for w in windows
    )
    offset = windows[0]['index'] if windows else 0
    for mode in modes[:2]:
        if mode == 'dance' and segments_slice:
            sections.append(dance_prompt(segments_slice[0], include_music=False))
        elif mode in MODE_LIBRARY:
            sections.append(_format(f'MOVEMENT INGREDIENTS ({mode})',
                                    _rank(MODE_LIBRARY[mode], mode, event_text, offset, 5)))
    primary = modes[0] if modes else 'performance'
    if lora_hints or modes:
        sections.append(_format('CAMERA INGREDIENTS', _rank(CAMERA_LIBRARY, primary, event_text, offset, 4, True)))
        sections.append(_format('EDITING INGREDIENTS', _rank(EDIT_LIBRARY, primary, event_text, offset, 3, True)))
        sections.append(_format('PERFORMANCE INGREDIENTS', _rank(ACTING_LIBRARY, primary, event_text, offset, 3, True)))
    return '\n\n'.join(sections)


def _effective_author_setup(task, count):
    """Include authored @圖片N binding lines placed inside brief when shared_setup omitted them."""
    author_setup = task.get('author_setup', '')
    if cast_bindings(author_setup):
        return author_setup
    extra = [line for line in str(task.get('brief', '')).splitlines() if _binding_parts(line)]
    if not extra:
        return author_setup
    rescued = normalize_mv_prompt('\n'.join(extra), count)
    return '\n\n'.join(filter(None, (author_setup, rescued)))


def _shot_window(req, segment, window, ending):
    """Project authored windows onto the same clock as music cues and shot starts."""
    start = window['start']
    end = window['end']
    duration = window['duration']
    local = {key: value for key, value in window.items() if key not in ('start', 'end', 'source_notes')}
    local['source_notes'] = [
        {'title': TIME_SPAN.sub('', chapter['title']).strip(' ｜|:：'),
         'start_s': round(max(chapter['start'], start) - start, 6),
         'end_s': round(min(chapter['end'], end) - start, 6),
         'actions': chapter['actions'], 'constraints': chapter['constraints']}
        for chapter in window['source_notes']
    ]
    local_segment = {**segment, 'seconds': duration, 'direction_ending_contract': ending}
    local['srt'] = [
        {key: cue[key] for key in ('clip_start', 'clip_end', 'text')}
        for cue in excerpt(req, local_segment)
    ]
    if req.get('srt_cues'):
        local['vocal_schedule'] = _window_vocal_schedule(local['srt'], duration)
    for key in ('transient_candidates_s', 'predicted_downbeats_s'):
        local[key] = [at for at in local[key] if 0 <= at < duration]

    policy = clip_ending(req, local_segment)
    local['ending'] = {key: policy[key] for key in ('finish_work', 'phase', 'instruction') if key in policy}
    # Carry only deadlines this slot can act on. A passed deadline maps to the opening.
    local['ending'].update({
        key: round(max(0, policy[key] - start), 6)
        for key in ('resolve_start_by', 'settle_by', 'end_time')
        if key in policy and policy[key] <= end + 1e-6
    })
    return local


def _stream_shots(cfg, req, segments, originals, work, rewrite, task, fingerprint, progress, cancelled):
    count = len(originals)
    work = Path(work)
    checkpoint = work / 'whole_song_checkpoint.json'
    if checkpoint.is_file():
        stored = json.loads(checkpoint.read_text(encoding='utf-8'))
        state = stored['state']
        if (stored.get('version') != 1 or stored.get('input_sha256') != fingerprint
                or stored.get('content_sha256') != digest(state)):
            raise SceneStateError('保存的 35B 分批稿與本次專案資料不一致。')
    else:
        state = {'setup': '', 'beats': [], 'beat_keys': [], 'accepted': [], 'last_error': ''}
    # Checkpoints written before outline index keys simply have none.
    state.setdefault('beat_keys', [])
    state.setdefault('notebook', [])
    accepted = state['accepted']
    pictures = _pictures(originals)
    bonsai_retry = bool(req.get('single_director_27b') and
                        req.get('director_engine') == 'bonsai-27b')
    retry_limit = BONSAI_RETRY_LIMIT if bonsai_retry else 1
    retry_path = work / 'whole_song_27b_retry_log.json'
    retry_events = (json.loads(retry_path.read_text(encoding='utf-8')).get('events', [])
                    if bonsai_retry and retry_path.is_file() else [])

    def record_retry(phase, attempt, error):
        if not bonsai_retry:
            return
        retry_events.append({
            'phase': phase, 'attempt': attempt,
            'next_pending_clip': len(accepted) + 1,
            'error_type': type(error).__name__,
            'python_feedback': str(error)[:1500],
        })
        atomic_json(retry_path, {'version': 1, 'events': retry_events})

    def save_outline():
        atomic_json(work / 'outline.json', {
            'input_sha256': fingerprint, 'setup': state['setup'],
            'beats': state['beats'], 'beat_keys': state['beat_keys'],
            'notes': [entry['text'] for entry in state['notebook'] if entry['after'] == 'outline'],
        })

    def save():
        atomic_json(checkpoint, {'version': 1, 'input_sha256': fingerprint,
                                 'content_sha256': digest(state), 'state': state})
        if progress:
            progress(len(accepted), len(segments), bool(state['beats']))

    def direct(system, payload, label, *, shared=None, stream=None):
        if cancelled and cancelled():
            raise InterruptedError('已停止 35B 全曲導演。')
        call_id = uuid.uuid4().hex[:8]
        batch_part = ('text', json.dumps(payload, ensure_ascii=False, separators=(',', ':')))
        parts = [*pictures, shared, batch_part] if shared else [batch_part, *pictures]
        active_cfg = dict(cfg, _director35_draft_progress=stream.feed) if stream else cfg
        raw = rewrite(active_cfg, system, parts, call_id)
        (work / f'whole_song_{label}_{call_id}_raw.txt').write_text(str(raw), encoding='utf-8')
        if stream is not None and stream.validation_error is not None:
            raise stream.validation_error
        if not shared or not isinstance(raw, str):
            return parse_object(raw)
        # A streamed slot counts only after its object has actually closed.
        # The generic parser repairs missing EOF braces, which could turn a
        # mid-slot truncation into an apparently complete shot list.
        source = re.sub(r'^\x60\x60\x60(?:json)?\s*|\s*\x60\x60\x60$',
                        '', raw.strip(), flags=re.I)
        try:
            return parse_object(json.loads(source))
        except json.JSONDecodeError as error:
            repaired = _repair_batch_json(raw, len(payload['clip_windows']))
            if repaired is not None:
                return repaired
            if stream and stream.saved:
                return {}
            raise SceneStateError(
                f'全曲拍攝稿未完整交付，可從第 {len(accepted) + 1} 槽續跑。{error}'
            ) from error

    if progress:
        progress(len(accepted), len(segments), bool(state['beats']))
    effective_setup = _effective_author_setup(task, count)
    names = cast_names(effective_setup)
    pictures_by_name = cast_pictures(effective_setup)
    bindings = cast_bindings(effective_setup)
    if not state['beats'] and (authored := authored_beats(task)):
        state['beats'] = authored
        state['beat_keys'] = [{} for _ in authored]
        state['setup'] = effective_setup
        state['outline_source'] = 'authored_shots'
        # Visible proof in the run folder that the full script skipped the outline.
        (work / 'whole_song_outline_skipped.txt').write_text(
            'Full SHOT-level script detected in every clip window: 35B outline skipped; '
            'your script is used as the outline.\n', encoding='utf-8')
        save()
        save_outline()
    if not state['beats']:
        from banana_mv.director_examples import reference_index
        outline_payload = {**_outline_task(task), 'cast_bindings': bindings}
        if req.get('director_engine') == 'bonsai-27b' and cfg.get('_director35_server'):
            if 'agent_brief' not in state:
                from banana_mv.director35 import gather_agent_brief
                brief_summary = json.dumps({
                    'style': task.get('style'),
                    'duration': task.get('duration'),
                    'brief': task.get('brief', '')[:1200],
                    'author_setup': effective_setup[:800],
                    'active_action_loras': _active_lora_hints(req),
                }, ensure_ascii=False)
                try:
                    state['agent_brief'] = gather_agent_brief(cfg, brief_summary, vision=bool(pictures))
                except InterruptedError:
                    raise
                except (OSError, ValueError, RuntimeError, KeyError, TypeError, IndexError) as error:
                    state['agent_brief'] = {'error': str(error)[:500]}
                atomic_json(work / 'director_agent_log.json', state['agent_brief'])
                save()
            if brief := state['agent_brief'].get('director_note'):
                outline_payload['director_agent_note'] = brief
        required_indices = [window['index'] for window in outline_payload['clip_windows']]
        outline_payload['required_clip_indices'] = required_indices
        if task.get('srt'):
            outline_payload['window_vocal_schedule'] = [
                {'index': w['index'],
                 'schedule': _window_vocal_schedule(
                     [{'clip_start': max(0.0, c['start'] - w['start']),
                       'clip_end': min(w['duration'], c['end'] - w['start']),
                       'text': c.get('text', '')}
                      for c in task['srt'] if c['start'] < w['end'] and c['end'] > w['start']],
                     w['duration'])}
                for w in task['clip_windows']
            ]
        if lora_hints := _active_lora_hints(req):
            outline_payload['active_action_loras'] = lora_hints
        outline_system = (OUTLINE_SYSTEM + '\n' + TRADITIONAL_CHINESE + '\nSupported activities: ' + ', '.join(MODES)
                          + '\nREFERENCE INDEX (activity: keys):\n' + reference_index()
                          + f'\n本次只交 {len(required_indices)} 槽，順序固定為 {required_indices}。'
                          + '\n若有 previous_validation_error，按該錯誤重交完整 JSON。')
        previous_error = ''
        for attempt in range(retry_limit + 1):
            payload = (dict(outline_payload, previous_validation_error=previous_error,
                            repair_instruction=(
                                'Python rejected the previous outline. Correct the precise '
                                'validation error; keep unchanged user facts and clip windows. '
                                'Return the full JSON with every required index.'
                            )) if previous_error and bonsai_retry else
                       dict(outline_payload, previous_validation_error=previous_error)
                       if previous_error else outline_payload)
            label = ('outline' if attempt == 0 else
                     f'outline_retry_{attempt}' if bonsai_retry else 'outline_retry')
            try:
                outline = direct(outline_system, payload, label)
                beats = _outline_beats(outline, required_indices)
                setup = _visual(outline.get('setup', ''), 'setup', req, count, False)
                authored_roles = role_pictures(effective_setup)
                for role, picture in role_pictures(setup).items():
                    if role in authored_roles and authored_roles[role] != picture:
                        raise SceneStateError(f'全曲大綱改動了共同設定的 {role} 圖片綁定。')
                # Validate every event and cast key BEFORE persisting the outline.
                planned_beats = [
                    fix_cast_labels(_visual(beat.get('event'), 'event', req, count),
                                    names, pictures_by_name) for beat in beats
                ]
                planned_keys = [_beat_keys(beat, req, count) for beat in beats]
                for keys in planned_keys:
                    if keys.get('cast'):
                        keys['cast'] = fix_cast_labels(keys['cast'], names, pictures_by_name)
                # User-authored role bindings outrank any model restatement.
                if authored_roles or bindings:
                    setup = ''
                break
            except (ValueError, RuntimeError) as error:
                if not bonsai_retry and not isinstance(error, SceneStateError):
                    raise
                if cancelled and cancelled():
                    raise InterruptedError('已停止全曲導演。') from error
                if attempt >= retry_limit:
                    if bonsai_retry:
                        raise SceneStateError(
                            f'Bonsai 27B 全曲大綱已重試 {BONSAI_RETRY_LIMIT} 次，'
                            f'Python 仍退稿：{error}'
                        ) from error
                    raise
                previous_error = str(error)[:1500]
                record_retry('outline', attempt + 1, error)
        state['beats'] = planned_beats
        state['beat_keys'] = planned_keys
        state['setup'] = '\n\n'.join(filter(None, (effective_setup, setup)))
        if _note(outline.get('notebook')):
            state['notebook'].append({'after': 'outline', 'text': _note(outline.get('notebook'))})
        save()
        save_outline()

    if not (work / 'outline.json').is_file():
        save_outline()
    for number, clip in enumerate(accepted, 1):
        path = work / f'seg_{number:02d}.json'
        if not path.is_file():
            atomic_json(path, {'index': number, **clip})

    shared_payload = {
        'shared_setup': state['setup'],
        'cast_bindings': bindings,
        'whole_song_outline': state['beats'],
        'outline_notes': [entry['text'] for entry in state['notebook'] if entry['after'] == 'outline'],
        'style': task['style'],
        'intensity': task['intensity'],
        'editing': task['editing'],
        'predicted_bpm': task['music']['predicted_bpm'],
    }
    if note := state.get('agent_brief', {}).get('director_note'):
        shared_payload['director_agent_note'] = note
    shared = ('text', json.dumps(shared_payload, ensure_ascii=False, separators=(',', ':')))
    def accept(clip):
        if cancelled and cancelled():
            raise InterruptedError('已停止 35B 全曲導演。')
        number = len(accepted) + 1
        if (number > len(segments) or not isinstance(clip, dict)
                or type(clip.get('index')) is not int or clip['index'] != number):
            raise SceneStateError(f'全曲拍攝稿第 {number} 槽的編號缺漏、重複或順序錯誤。')
        seg = segments[number - 1]
        seconds = task['clip_windows'][number - 1]['duration']
        local = _shot_rows(clip.get('shots'), req, count, seconds, f'第 {number} 槽')
        for shot in local:
            for key in ('visual', 'bindings', 'continuation'):
                if isinstance(shot.get(key), str):
                    shot[key] = fix_cast_labels(shot[key], names, pictures_by_name)
        handoff = _visual(clip.get('handoff'), 'handoff', req, count)
        if len(handoff) > 1000:
            raise SceneStateError(f'第 {number} 槽的交接摘要超過 1000 字元。')
        shots = [dict(shot, frame=shot['frame'] + seg['start_frame']) for shot in local]
        row, = slice_shots(shots, [seg])
        h3_prompt(req, {**seg, 'director_plan': row,
                        'fixed_reference_settings': state['setup']}, count, None)
        saved = {'shots': shots, 'handoff': handoff}
        accepted.append(saved)
        state['last_error'] = ''
        save()
        atomic_json(work / f'seg_{number:02d}.json', {'index': number, **saved})

    try:
        if len(accepted) < len(segments):
            # An interrupted project from the fixed three-slot writer can still
            # recover its saved malformed wrapper without another model call.
            start = len(accepted)
            legacy_stop = min(start + LEGACY_BATCH_SIZE, len(segments))
            recovered = _recover_batch(work, f'slots_{start + 1:02d}_{legacy_stop:02d}',
                                       state['last_error'])
            if recovered:
                for clip in recovered['clips']:
                    accept(clip)

        # Keep the same segment boundaries when resuming partway through a group.
        group_size = (LEGACY_BATCH_SIZE if req.get('dual_director')
                      and not req.get('single_director_27b') else SHOT_GROUP_SIZE)
        group_start = (len(accepted) // group_size) * group_size
        for group_start in range(group_start, len(segments), group_size):
            stop = min(group_start + group_size, len(segments))
            for attempt in range(retry_limit + 1):
                start = len(accepted)
                if start == stop:
                    break
                windows = []
                for index in range(start, stop):
                    window = _shot_window(req, segments[index], task['clip_windows'][index], task['ending'])
                    if index < len(state['beat_keys']) and state['beat_keys'][index]:
                        window['planned'] = state['beat_keys'][index]
                    windows.append(window)
                local_task = {
                    'incoming_handoff': accepted[-1]['handoff'] if accepted else '',
                    'required_clip_indices': [window['index'] for window in windows],
                    'clip_windows': windows,
                }
                if examples := _slot_examples(req, windows, state['setup']):
                    local_task['reference_examples'] = examples
                if library := _slot_library(req, segments[start:stop], windows):
                    local_task['creative_library'] = library
                if state['last_error']:
                    local_task['previous_validation_error'] = state['last_error']
                    if bonsai_retry:
                        local_task['repair_instruction'] = (
                            'Python rejected or interrupted the preceding delivery. '
                            'Read previous_validation_error. Write ONLY required_clip_indices '
                            'from this payload, with local shot times starting at zero. '
                            'Do not rewrite accepted clips; incoming_handoff is authoritative.'
                        )
                stream = _ClipStream(accept, len(windows), defer_validation=bonsai_retry)
                try:
                    delivery = direct(_slot_system(), local_task,
                                      f'slots_{start + 1:02d}_{stop:02d}',
                                      shared=shared, stream=stream)
                    clips = delivery.get('clips')
                    if clips is not None:
                        if not isinstance(clips, list) or len(clips) > len(windows):
                            raise SceneStateError(f'全曲拍攝稿第 {start + 1} 槽起交付格式不符。')
                        for clip in clips[stream.saved:]:
                            accept(clip)
                    if len(accepted) < stop:
                        if clips is None and not stream.saved:
                            raise SceneStateError(f'35B 未交付分鏡，可從第 {start + 1} 槽續跑。')
                        raise DraftStreamInterrupted(
                            f'35B 提早交稿，已存 {len(accepted)}/{len(segments)} 槽'
                        )
                    break
                except (DraftStreamInterrupted, ValueError, RuntimeError) as error:
                    if not bonsai_retry and not isinstance(error, DraftStreamInterrupted):
                        raise
                    if cancelled and cancelled():
                        raise InterruptedError('已停止全曲導演。') from error
                    if len(accepted) == stop:
                        break
                    number = len(accepted) + 1
                    if attempt >= retry_limit:
                        if bonsai_retry:
                            raise SceneStateError(
                                f'Bonsai 27B 全曲分鏡已重試 {BONSAI_RETRY_LIMIT} 次，'
                                f'第 {number} 槽仍未通過 Python 驗稿：{error}。'
                                f'已驗收前 {number - 1} 槽保留，可從此槽續跑。'
                            ) from error
                        raise SceneStateError(f'{error}。可從第 {number} 槽續跑。') from error
                    state['last_error'] = str(error)[:1500 if bonsai_retry else 1000]
                    record_retry('shots', attempt + 1, error)
                    save()
    except (ValueError, RuntimeError) as error:
        state['last_error'] = str(error)[:1000]
        save()
        raise

    return state['setup'], [shot for clip in accepted for shot in clip['shots']]


def ensure_whole_song_plan(cfg, req, segments, originals, work, rewrite, *, progress=None, cancelled=None):
    count = len(originals)
    duration = segments[-1]['song_seconds']
    contract = ending_contract(req, duration, segments)
    task = {
        'brief': map_image_mentions(req.get('prompt', ''), count),
        'duration': duration,
        'style': req.get('director', 'auto'),
        'intensity': INTENSITY[req.get('intensity', 'high')],
        'adaptation': 'FREE' if req.get('story_plan', True) else 'FAITHFUL',
        'editing': ORIGINAL_CUT_GUIDANCE if req.get('dynamic_cuts', True) else 'Prefer motivated longer takes.',
        'ending': contract,
        'lyrics': req.get('lyrics', ''),
        'srt': [cue for cue in req.get('srt_cues', []) if cue['start'] < duration],
        'reference_count': count,
        'clip_windows': [{'start': seg['start'], 'end': min(duration, seg['start'] + seg['seconds']),
                          'music': seg.get('audio_evidence', {})} for seg in segments],
    }
    fixed_slots = req.get('whole_song_director') is True
    if fixed_slots:
        author_setup = map_image_mentions(req.get('shared_setup', ''), count)
        task['author_setup'] = normalize_mv_prompt(author_setup, count) if author_setup else ''
        task['director'] = req.get('director_engine', '9b')
        task['delivery'] = 'fixed_slots'
        if req.get('dual_director'):
            task['dual_director'] = True
    fingerprint = digest(task)
    path = Path(work) / 'director_plan.json'
    if path.is_file():
        saved = json.loads(path.read_text(encoding='utf-8'))
        if (saved.get('version') != VERSION or saved.get('input_sha256') != fingerprint or
                saved.get('content_sha256') != digest({k: v for k, v in saved.items()
                                                       if k not in ('input_sha256', 'content_sha256')})):
            raise SceneStateError('保存的全曲拍攝稿與專案資料不一致。')
        return saved
    if fixed_slots and req.get('director_engine', '9b') not in ('35b', 'bonsai-27b'):
        raise SceneStateError('新的全曲拍攝稿只使用 35B 或 Bonsai 27B。')
    director_task = {key: value for key, value in task.items() if key not in ('clip_windows', 'ending')}
    director_task['ending'] = ending_contract({**req, 'segment_seconds': duration}, duration)
    peaks = set()
    downbeats = set()
    for seg in segments:
        evidence = seg.get('audio_evidence', {})
        start = seg['start']
        peaks.update(round(start + t, 3) for t in evidence.get('transient_candidates_s', []))
        downbeats.update(round(start + t, 3) for t in evidence.get('music_structure', {}).get('downbeats_s', []))
    director_task['music'] = {
        'transient_candidates_s': sorted(t for t in peaks if t < duration),
        'predicted_downbeats_s': sorted(t for t in downbeats if t < duration),
        'pulse_estimate': next((seg['audio_evidence']['pulse_estimate'] for seg in segments
                                if seg.get('audio_evidence', {}).get('pulse_estimate')), None),
    }
    try:
        if fixed_slots:
            director_task['ending'] = contract
            timed = parse_timed_source(task['brief'])
            chapters = timed[1] if timed is not None else []
            director_task['clip_windows'] = [
                {'index': seg['index'] + 1, 'start': window['start'], 'end': window['end'],
                 'duration': round(min(seg['seconds'], duration - seg['start']), 9),
                 'energy': window['music'].get('relative_energy'),
                 'quiet_intervals_s': window['music'].get('quiet_intervals_s', []),
                 'sections': window['music'].get('music_structure', {}).get('sections', []),
                 'transient_candidates_s': window['music'].get('transient_candidates_s', []),
                 'predicted_downbeats_s': window['music'].get('music_structure', {}).get('downbeats_s', []),
                 'source_notes': [chapter for chapter in chapters
                                  if chapter['start'] < window['end'] and chapter['end'] > window['start']]}
                for seg, window in zip(segments, task['clip_windows'])]
            director_task['music']['predicted_bpm'] = next(
                (structure['bpm'] for window in task['clip_windows']
                 if 'bpm' in (structure := window['music'].get('music_structure', {}))), None)
            director_task['music']['time_basis'] = (
                'Window boundaries, source notes, SRT, and global music cues are song-relative. '
                'Music offsets within each window are clip-relative.')
            setup, shots = _stream_shots(cfg, req, segments, originals, work, rewrite, director_task,
                                        fingerprint, progress, cancelled)
        else:
            parts = [('text', json.dumps(director_task, ensure_ascii=False, separators=(',', ':')))] + _pictures(originals)
            raw = rewrite(cfg, SYSTEM + '\n' + TRADITIONAL_CHINESE + '\n' + MOTION_COVERAGE_EN + '\nSupported modes: ' + ', '.join(MODES), parts, uuid.uuid4().hex[:8])
            (Path(work) / 'whole_song_director_raw.txt').write_text(str(raw), encoding='utf-8')
            setup, shots = _validated(raw, req, count, duration)
        rows = slice_shots(shots, segments)
        for row in rows:
            h3_prompt(req, {**segments[row['index']], 'director_plan': row,
                            'fixed_reference_settings': setup}, count, None)
    except ValueError as error:
        engine = req.get('director_engine', '9b').upper() if fixed_slots else '9B'
        raise SceneStateError(f'{engine} 全曲拍攝稿交稿失敗：' + str(error)) from error
    plan = {'version': VERSION, 'shared_setup': setup, 'shots': shots,
            'segments': rows, 'ending_contract': contract}
    plan['content_sha256'] = digest(plan)
    plan['input_sha256'] = fingerprint
    atomic_json(path, plan)
    return plan
