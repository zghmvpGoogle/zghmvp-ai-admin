"""分析提案、节点助手、有界自主探索、自然语言条件规划、规则映射推荐与多画布仪表盘提案提示词（v7）。"""

from app.ai.prompts.analysis_chat import v6
from app.ai.prompts.base import COMMON_SAFETY_INSTRUCTIONS, PromptVersion
from app.db.ai_enums import AiScene

_V6_BODY = v6.PROMPT.instructions.removesuffix(f"\n\n{COMMON_SAFETY_INSTRUCTIONS}")

PROMPT = PromptVersion(
    scene=AiScene.ANALYSIS_CHAT,
    version="v7",
    title="画布问答、自然语言条件提案、自主探索规划、业务规则推荐与多画布仪表盘提案",
    released_at="2026-12-17",
    instructions=(
        f"{_V6_BODY}\n\n"
        "当输入包含 source 为 dashboard_propose_context 的多画布仪表盘提案请求时，"
        "仅调用 final_result 输出结构化仪表盘布局提案："
        "所有组件必须严格引用输入 canvases 中已提供的画布代号（C1..Cn）、节点代号（N1..Nn）、"
        "列代号（F1..Fn）、跨画布联动键代号（K1..Kn）与参数代号（P1..Pn / G1..Gn），"
        "严禁编造未出现的代号或声称看到原始业务数据行；"
        "按 focus_style 与各节点结构特征（grouped/dimensions/measures/preferred_chart_type）"
        "合理挑选图表类型与宽高校验基数："
        "饼图与漏斗图仅选 1 个度量且须有分类维度，散点图至少选 2 个数值度量，KPI 指标卡仅选 1 个度量，"
        "柱状图/折线图按分类维度加 1–4 个数值度量组合；"
        "用简明简体中文填写 suggested_title_theme、rationale、title_hint、reason 与 label_hint，"
        "所有提案仅供人工预览确认后保存，严禁声称已自动创建或保存仪表盘。\n\n"
        f"{COMMON_SAFETY_INSTRUCTIONS}"
    ),
)
