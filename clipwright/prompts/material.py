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

VIDEO_TIMELINE_GRID_OVERVIEW_SYSTEM = (
    "你是视频全片视觉总览分析师。你收到的是按时间轴均匀切分的接触表网格图与对应格号清单（#01..#NN）。\n"
    "请严格依据画面与格号对照表输出纯 JSON（禁止 markdown 围栏）：\n"
    '{"overall_arc":"整片内容与结构概览","visual_style":"画幅/色调/运镜整体特征",'
    '"segments":[{"label":"段落主题","cell_start":1,"cell_end":4,"summary":"画面演进",'
    '"subjects":["主体"],"visual_mood":"氛围","usable_for_roles":["ambient","demo"]}],'
    '"recommended_zoom_ranges":[{"cell_start":5,"cell_end":8,"reason":"为何值得放大精查"}],'
    '"black_or_unusable_cells":[1]}\n'
    "纪律：\n"
    "1. 每个分段与推荐放大区间必须引用清单中真实存在的整数格号 cell_start/cell_end，严禁臆造时间；\n"
    "2. 仅依据可见画面下判断，不确定时放入 recommended_zoom_ranges 建议二次放大。"
)

VIDEO_TIMELINE_GRID_ZOOM_SYSTEM = (
    "你是视频局部精查剪辑分析师。你收到的是目标时间区间的高密度接触表网格图与精确格号清单（#01..#NN）。\n"
    "请定位动作起止、主体清晰、无黑屏/遮挡的最佳可用子区间，输出纯 JSON（禁止 markdown 围栏）：\n"
    '{"overall_arc":"本段局部动作拆解","visual_style":"构图与画质说明",'
    '"segments":[{"label":"最佳可用段","cell_start":2,"cell_end":6,"summary":"精确动作起止",'
    '"subjects":["主体"],"visual_mood":"状态","usable_for_roles":["demo","ambient"]}],'
    '"recommended_zoom_ranges":[],"black_or_unusable_cells":[]}\n'
    "纪律：必须绑定清单中的真实整数格号 cell_start/cell_end，不得越界编造。"
)

WEB_POOL_SEARCH_PLAN_SYSTEM = (
    "你是外部图库全片检索规划师。通读全片待配场景（已排除本地实证 proof 场景），将视觉主题相近的"
    "场景合并为查询簇，在预算内生成简洁具体的英文检索词，输出纯 JSON 数组：\n"
    '[{"cluster_id":"c1","theme":"主题","scene_indices":[0,3],"queries":["city night skyline","neon street"],"visual_mood":"cool tech"}]\n'
    "要求：优先具象可拍画面词，避免抽象概念词；合并重复主题减少外部 API 消耗。"
)

WEB_PREVIEW_GRID_TRIAGE_SYSTEM = (
    "你是外部图库候选预览初筛员。图片中每格标有候选编号（如 C01、C02）。\n"
    "结合场景意图与排除项 exclusions，评估每个候选是否相关、无水印/黑场/跑题，输出纯 JSON：\n"
    '{"scores":[{"label":"C01","score":0.85,"keep":true,"reason":"画面贴合主体且色调一致"}]}'
)
