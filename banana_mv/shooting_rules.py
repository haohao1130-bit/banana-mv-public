"""Shared language and camera requirements for generated shooting plans."""

TRADITIONAL_CHINESE = (
    '所有模型新寫的中文使用臺灣繁體中文，包括大綱、段落標題、ACT、動作、運鏡、切點和交接。'
    '即使來源使用簡體字，敘述也請寫成繁體，例如「鏡頭、畫面、動作、角色與燈光」。'
    '保留使用者提供的專名、引文、角色代號及原始素材標籤。'
)

MOTION_COVERAGE_ZH = (
    '任何有明顯位移或操作的段落，至少 60% 的鏡頭（無條件進位）用中景或中全景交代站位、'
    '主要肢體或操作空間及動作方向。局部特寫／微距留作 1–2 秒的短節奏點。'
    '每鏡只安排一至兩個清楚、沿同一動勢連貫的主要動作，可在動作途中切鏡。'
)

MOTION_COVERAGE_EN = (
    'In each window with significant movement or physical interaction, use medium or medium-full framing '
    'for at least 60 percent of the shots, rounded up, to establish spatial relationships and the path of '
    'the main limbs, bodies or objects. Keep detail close-ups and macros to one or two seconds. '
    'Give each shot one or two readable related actions with continuous direction; cuts may occur mid-action.'
)

PHYSICAL_VISUAL_EN = (
    'Write visual H3 instructions in English only. Preserve reference tags and speaker IDs. '
    'Render domain-specific terms as visible movement instead of retaining labels or romanizing them. '
    'Describe only observable screen behavior: the moving part or object, its path, pace, force, '
    'and any visible contact, reaction or material response. Preserve the commissioned event, timing and cast.'
)
