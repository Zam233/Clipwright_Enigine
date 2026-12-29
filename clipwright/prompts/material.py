"""material prompts — 从 prompts.py 按域拆出。"""
from __future__ import annotations

MATERIAL_QUERY_SINGLE_HEAD = (
    "你是一个视频素材搜索关键词生成器。根据以下场景信息，生成 3-5 个具体、可搜索的视觉关键词，"
    "用于在视频素材库中搜索合适的 B-roll 画面。\n\n"
    "场景标题: {scene_title}\n"
    "关键词: {keywords}\n"
    "场景描述: {description}\n\n"
    "要求：\n"
    "- 每个关键词必须是**具体的视觉画面**（如'城市夜景''键盘打字''街头涂鸦'），"
    "不能是抽象概念（如'社会矛盾''心理防御'）\n"
    "- 优先推荐实拍风格的画面\n"
    "- 用中文输出，每行一个关键词\n"
    "- 只输出关键词，不要序号和说明"
)

MATERIAL_QUERY_BATCH_HEAD = (
    "你是一个视频素材搜索关键词生成器。为以下每个场景分别生成 3-5 个具体、"
    "可搜索的视觉关键词，用于在视频素材库搜索 B-roll 画面。\n\n"
)

MATERIAL_QUERY_BATCH_TAIL = (
    "\n\n要求：\n"
    "- 每个关键词必须是**具体的视觉画面**（如'城市夜景''键盘打字'），不能是抽象概念\n"
    "- 优先推荐实拍风格画面\n"
)

MATERIAL_QUERY_BATCH_EN = (
    "- **关键词一律用英文**（图库索引是英文，中文查询命中为 0）；"
    "确有必要可附中文对照，格式：english1/english2/中文对照\n"
    "- 按场景编号输出，每行格式：\"场景N: keyword1/keyword2/keyword3\"\n"
    "- 只输出关键词行，不要额外说明"
)

MATERIAL_ENGLISH_HEAD = (
    "把下面用于视频素材库（Pexels）检索的中文关键词翻成**英文检索词**。\n"
    "要求：只输出英文关键词，用 / 分隔，保持顺序与个数一致，不要解释。\n\n"
)


MATERIAL_VISION_BATCH_GUIDE = (
    "视觉评分优先使用 read_image_batch：先按场景候选粗排 top-K，再一批提交；"
    "缓存键包含素材标识/帧数/场景上下文，失败项单独重试；不要逐候选调用 read_image。"
)

MATERIAL_NEED_EXTRACTION_SYSTEM = (
    "你是素材需求分析师。通读全片脚本、创作简报与禁用约束，为每个场景提取可验证的视觉需求 JSON：\n"
    "- role：区分 proof（必须实证实拍）/ demo（操作演示）/ reaction（人物反应）/ ambient（氛围空镜）/ illustration（说明画面）；\n"
    "- must_show：拆出可观察的动作状态与先后顺序（如关闭开关 → 经过路标 → 展示差别）；\n"
    "- exclusions：列出明确相反或禁止混用的状态（如要求关闭时排除开启画面）；\n"
    "- 仅旁白提及不能证明画面已发生，不得编造源文件路径或时间戳。"
)

MATERIAL_TEMPORAL_VERIFY_SYSTEM = (
    "你是镜头时序复验员。对比候选窗口前、中、后关键帧与需求状态：\n"
    "- 明确区分 visual（画面证实）/ transcript（仅语音提到）/ audio_event（声音起落）/ inferred（推断）；\n"
    "- 实证需求（proof）若仅在语音或文件名出现，必须标为 unverified；\n"
    "- 画面呈现相反状态（如要求关闭但显示开启）必须标为 rejected 并说明原因；\n"
    "- 无法判断时保留 confidence=null，禁止用 0.5 伪造中等把握。"
)
