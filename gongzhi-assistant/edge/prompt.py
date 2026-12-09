"""教案模块的**提示词构造**与**模型产出的宽容抽取**。纯函数，不碰网络、不碰数据库。

## 这里定死的三件事

### 1. 模型的产出形状与契约**不能漂移**

`_LessonDraft` / `_CoursePlanDraft` 是模型实际要吐的 JSON 形状，
`LessonPlan` / `CoursePlan` 是我们存库的形状。两者**故意不是同一个模型**：

- 草稿里**没有** `lesson_id` / `course_id` / `citations`——模型不可能知道
  `doc_id`，出处是生成之后由 `edge/lesson.py` 注入的
- 草稿里也**没有** `outcome_id`——id 由我们按位置分配，模型只负责"选哪几条"

所以 `DRAFT_TO_PLAN` 那张映射表是**契约**：`LessonPlan` 加了字段而没人想过
"模型要不要产出它"，`test_lesson_prompt.py` 就会红。**那个红是故意的。**

### 2. 抽取要宽容，但**三种失败必须分开**

模型很爱加寒暄和 ```json 围栏，所以剥围栏、取第一个 `{` 到最后一个 `}`。
但**宽容不等于糊弄**——实测出来有三种完全不同的失败，混在一起会往错的方向查
（细节见 `bench/preflight-lesson.py`）：

| 症状 | 真因 | 这里怎么处理 |
|---|---|---|
| 正文是兜底话术 | 预算被推理烧光 | 在 `edge/llm.py` 的 `generate()` 里就抛 `LLMError` 了，到不了这里 |
| JSON 不闭合 | 截断 | `JsonExtractionError(truncated=True)` |
| 闭合但解析不过 | 模型写坏了 | `JsonExtractionError(truncated=False)` |

⚠️ **「最后一个字符是 `}`」不能用来排除截断。** `rfind("}")` 找的是最后一个
`}`，截断发生在某个字符串中间时，它落在**更早的嵌套对象**的收尾括号上，
抽出来照样以 `}` 结尾、照样非法。唯一可靠的截断信号是 `usage.output_tokens`
顶到上限——那件事只有调用方知道，所以由调用方**带上 `hit_cap` 传进来**。

### 3. 已覆盖清单要**编号**渲染

`covered_points` 是模型的自由文本，字符串去重必然漏（「词法分析」与
「词法分析器（Lexer）」规范化后仍不同）。提示词这一侧的对策是：把已覆盖的
渲染成**编号的「禁止重复」清单**，并要求模型复用原措辞。
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence

from pydantic import BaseModel, Field

from contracts.kb import INSUFFICIENT_MARK, SearchHit
from contracts.lesson import LearningOutcome, SlideOutline, VerbLevel
from .llm import AGENT_FAILURE_MARK

__all__ = [
    "AGENT_FAILURE_MARK",
    "COURSE_PLAN_MAX_TOKENS",
    "DRAFT_TO_PLAN",
    "INSUFFICIENT_MARK",
    "LESSON_MAX_TOKENS",
    "OUTCOME_REWRITE_MAX_TOKENS",
    "OUTCOME_REWRITE_TIMEOUT",
    "SLIDE_DRAFT_MAX_TOKENS",
    "SLIDE_DRAFT_TIMEOUT",
    "JsonExtractionError",
    "REWRITE_SCHEMA",
    "SLIDE_DRAFT_SCHEMA",
    "build_course_plan_prompt",
    "build_lesson_prompt",
    "build_outcome_rewrite_prompt",
    "build_slide_draft_prompt",
    "extract_json",
    "render_hits",
]

# ★ 生成预算。**2026-10-04 重测后上调**，两次测量的差别就是这次改动的全部理由。
#
#   2026-09-27 第一轮（`bench/preflight-lesson.py`）：用的是**合成提示词**
#   （约 600 字，没有知识库资料片段），量出逐周教案下限 3000、整门课规划下限
#   6000，于是取 6000。**这个结论当时就已经是错的**——它量的是"提示词很短的
#   时候够不够"，而生产的提示词带着检索出来的资料片段。
#
#   2026-10-04 第二轮（`bench/repro-real-prompt.py`，真课 + 真检索 + 真提示词）：
#   ┌────────────────────┬──────────┬──────────────────────────────────────┐
#   │ 形状               │ 提示词   │ 实测                                  │
#   ├────────────────────┼──────────┼──────────────────────────────────────┤
#   │ 整门课规划（14 周）│ 6344 字  │ 6000 → output=**6000 顶格**，正文变成 │
#   │                    │ 12 条资料│        兜底话术（105s）              │
#   │                    │          │ 12000 → 通过，只用 2321 token（30s） │
#   │ 逐周教案（第 16 周）│ 6189 字 │ 6000 → 通过，用 3424 token（44s）    │
#   │                    │ 6 条资料 │                                      │
#   └────────────────────┴──────────┴──────────────────────────────────────┘
#
#   ⇒ 两种形状的**提示词一样大**（差 3%），而规划那种**证明过**推理能一个人
#     把 6000 烧光——所以这不是"规划特有"的问题，是**这个量级的提示词**
#     都有可能撞上。取 12000 对两者都留出余量。
#   ⚠️ 提高上限**不会**让花钱变多：实测 12000 那两次分别只用了 2321 / 2539，
#      比同提示词在 6000 下用的还少。上限是天花板，不是配额。
#   ⚠️ 不要用 `edge/llm.py` 的 `DEFAULT_MAX_TOKENS = 800`——那是给答疑的，
#      800 装不下一份教案，症状是**正文变成兜底话术**而不是报错。
LESSON_MAX_TOKENS = 12000
COURSE_PLAN_MAX_TOKENS = 12000


class JsonExtractionError(ValueError):
    """从模型回复里抽不出合法 JSON。

    `truncated` 把两种**处理方式完全不同**的失败分开：

    - `True` —— 多半是被 `max_output_tokens` 截断（调用方会带上
      `hit_cap` 参数告诉我们）。再试一次同样的预算大概率还是失败，
      **要么加预算要么改小 JSON**。
    - `False` —— 闭合了但内容不合法，模型写坏了。
      **带校验错误重试一次**通常就好了（`QualityGateResult.retry_count`）。
    """

    def __init__(self, message: str, *, truncated: bool) -> None:
        super().__init__(message)
        self.truncated = truncated


# ── 宽容抽取 ──────────────────────────────────────────────────────

_FENCE_OPEN = re.compile(r"^\s*```[a-zA-Z]*\s*\n")


def extract_json(text: str, *, hit_cap: bool = False) -> str:
    """从模型回复里取出 JSON 文本。**只取不解析**——解析交给 pydantic。

    `hit_cap`：这次调用的 `usage.output_tokens` 是否正好顶到 `max_output_tokens`。
    调用方从回包里拿得到，这里拿不到，所以必须传进来。
    它**只影响报错里那句判断**，不影响抽取本身。
    """
    if AGENT_FAILURE_MARK in text:
        # 正常情况下 `edge/llm.py` 的 `generate()` 已经拦掉了，
        # 走不到这里。留这一条是为了**直接调 `extract_json` 的场合**
        # （重放历史回复、单测）也能得到正确的归因。
        raise JsonExtractionError(
            f"网关的 agent 层没产出内容（兜底话术：{text[:60]!r}）。"
            "真因几乎总是 max_output_tokens 不够——`output_tokens` 是"
            "**推理 + 正文共享**的预算。",
            truncated=True,
        )

    body = _FENCE_OPEN.sub("", text.strip(), count=1)
    if body.rstrip().endswith("```"):
        body = body.rstrip()[:-3]

    start, end = body.find("{"), body.rfind("}")
    if start < 0 or end <= start:
        raise JsonExtractionError(
            f"回复里找不到 `{{`…`}}`，模型没按 JSON 输出。前 200 字：{text[:200]!r}",
            truncated=hit_cap,
        )

    extracted = body[start : end + 1]
    # ⚠️ 这里**不**用「结尾是不是 `}`」判截断，见模块 docstring 第 2 条。
    #    所以除了"根本没找到括号"，其余一律交给 json.loads 去发现，
    #    再由调用方按 hit_cap 归因。
    try:
        json.loads(extracted)
    except json.JSONDecodeError as exc:
        raise JsonExtractionError(
            f"抽出来的不是合法 JSON（{exc.msg}，位置 {exc.pos}）："
            f"…{extracted[max(0, exc.pos - 60):exc.pos + 60]!r}。"
            + (
                "★ 这次 output_tokens 顶到了上限，**是截断**——加预算或改小 JSON。"
                if hit_cap
                else "★ 这次没顶到上限，**是模型写坏了**——带校验错误重试一次。"
            ),
            truncated=hit_cap,
        ) from exc
    return extracted


# ── 渲染 ──────────────────────────────────────────────────────────

def render_hits(hits: Sequence[SearchHit]) -> list[str]:
    """把检索命中渲染成提示词里的资料片段。

    格式照抄 `edge/ingest.py` 的 `_build_prompt`（编号 + 《标题》 + 定位串），
    两处一致老师才能用同一套编号回查资料。
    """
    return [
        f"[{i}] 《{hit.doc_title}》{hit.chunk.locator}\n{hit.chunk.text}"
        for i, hit in enumerate(hits, start=1)
    ]


def _render_outcomes(outcomes: Sequence[LearningOutcome]) -> list[str]:
    """把课程目标渲染成**带 id 的**编号清单。

    id 必须出现：模型要回报 `covered_outcome_ids`，那是覆盖折算里
    **唯一的硬保证**（id 对 id 可精确去重）。让模型自己编 id 的话，
    同一周重试就会编出不同的 id，去重立刻失效。
    """
    return [
        f"{o.outcome_id}｜{o.statement}（认知层级：{o.verb_level}）"
        for o in outcomes
    ]


def _render_covered(points: Sequence[str]) -> list[str]:
    """已覆盖知识点清单。**编号 + 明确的禁止重复要求**（见模块 docstring 第 3 条）。"""
    return [f"{i}. {p}" for i, p in enumerate(sorted(points), start=1)]


# 两条共用的输出纪律。写成常量是因为**改一处必须两处一起改**——
# 「资料不足」这个标记两边不一致的话，教案侧就会拿一段编出来的东西当教案。
_OUTPUT_RULES = f"""\
输出要求：
- **只输出一个 JSON 对象**，不要解释、不要寒暄、不要 markdown 围栏
- 全部用中文
- 资料里没有的内容，**只回复**「{INSUFFICIENT_MARK}」这五个字。
  **一条都不要编**——教案会被老师直接拿去上课，编出来的比没有更糟。
"""


def _plan_output_rules(total_weeks: int) -> str:
    """整门课规划专用的输出纪律。和 `_OUTPUT_RULES` 只差**最后两条**。

    ★★ 为什么必须分开写（2026-10-03 真事故，用户点了 9 次云端调用才定位）：

    上面那条「资料里没有的内容只回复【资料不足】」对**逐周教案**是对的——
    那一周该讲什么，材料里有就有、没有就没有。但它对**整门课规划**是错的：
    规划要的是「把整门课排成 N 周」，而材料给的是**章节与学时**，
    **逐周怎么摊开本来就不在材料里、本来就要模型来安排**。

    一句无差别的逃生口把「排布」和「编造」混成了一件事。实测后果：
    「数据结构」那份教案里**明明有完整的九章学时分配表**
    （第1章 4/0/4 …… 第9章 5/0/5，合计 48+16=64 学时）、考核方式、三维教学目标，
    排 16 周的料全在，模型却回了「【资料不足】」——
    因为提示词结尾刚告诉它「资料里没有的就别写」，而"第 5 周讲什么"确实没写。

    ⚠️ 两条边界都要划清楚，缺一条模型还会找别的理由缩回去：
    ① **排布**（章节 → 周次）不是编造；② **改写**（「掌握 X」→「能应用 X」）
    也不是编造——而 `COURSE_PLAN_SCHEMA` 恰恰要求 `verb_level` 是 apply 及以上，
    材料原文全是「掌握/理解」。不说清楚，模型会认为它必须新增材料里没有的目标。
    """
    return f"""\
输出要求：
- **只输出一个 JSON 对象**，不要解释、不要寒暄、不要 markdown 围栏
- 全部用中文
- 资料里没有的**知识性内容**，只回复「{INSUFFICIENT_MARK}」这五个字。
  **一条都不要编**——教案会被老师直接拿去上课，编出来的比没有更糟。
- ⚠️ 但下面两件事**不是编造，必须做**：
  1. **排布**：材料给的是整门课的章节与学时，**逐周怎么摊开本来就要你来安排**。
     请据此把各章内容分配到 {total_weeks} 周里——按学时的多少决定每章占几周。
  2. **改写**：材料里的教学目标常写成「掌握 X」「理解 Y」，请按下面要求的
     可测量动词改写成「能应用 X」「能分析 Y」。这是**换一种说法**，不是新增内容。
- 只有当材料**连这门课包含哪些章节、要教什么**都看不出来时，
  才回「{INSUFFICIENT_MARK}」。**材料里有章节和学时，就不属于这种情况。**
"""


# ── 课程级规划 ────────────────────────────────────────────────────

COURSE_PLAN_SCHEMA = """\
{
  "title": 字符串,
  "outcomes": [{"statement": 字符串, "verb_level": "remember|understand|apply|analyze|evaluate|create"}],
  "schedule": [{"week": 整数, "topic": 字符串, "knowledge_points": [字符串]}],
  "assessments": [{"name": 字符串, "kind": "quiz|homework|project|exam",
                   "covers": [整数], "level": "remember|understand|apply|analyze|evaluate|create"}]
}
字段说明：
- outcomes：这门课的学习目标，6–10 条。**必须可测量**——动词用 apply 及以上
  （analyze/evaluate/create），不要用"了解""掌握"这类不可考的表述
- schedule：教学日历，**每周一条**，`knowledge_points` 每週 3–5 个
- assessments：考核项。`covers` 是**上面 outcomes 的序号（从 1 开始）**，
  不是 id；`level` 是这项考核实际考到的认知层级
"""


def build_course_plan_prompt(
    course_name: str, total_weeks: int, hits: Sequence[SearchHit],
) -> str:
    """整门课规划。**这是批量生成的第一步**，它的产出决定后面 16 周的一致性。

    输出形状故意让 `covers` 用**序号**而不是 id：id 是我们按位置分配的，
    让模型引用序号就不会出现"编了一个不存在的 id"这类对不上的问题。
    """
    parts = [
        f"你是高校《{course_name}》课程的授课教师，正在做**学期教学规划**。",
        "",
        f"请依据下面的课程材料，规划一整学期共 {total_weeks} 周的教学安排。",
        "",
        "资料片段：",
        *render_hits(hits),
        "",
        _plan_output_rules(total_weeks),
        "JSON 字段与类型：",
        COURSE_PLAN_SCHEMA,
        "",
        f"再次强调：schedule 必须有 {total_weeks} 条，week 从 1 到 {total_weeks}。",
    ]
    return "\n".join(parts)


# ── 学习目标一键改写 ──────────────────────────────────────────────
#
# 老师看到「理解词法分析」被判「没法直接考」，点一下让模型改成能出题考的写法。
# 同步接口（路由见 `web/backend/lesson.py`），提示词很小——**没有资料片段、
# 没有教学日历**，所以下面这个预算和上面两个 12000 不是一回事。

# ★★ 预算 2000，**声明：这个数还没有实测过**。
#
#   为什么敢比 12000 小这么多：上面那张实测表（`LESSON_MAX_TOKENS` 的注释）
#   量出来的风险是"提示词 6000+ 字、12 条资料时，推理能把预算烧光"，
#   而那种提示词的**大头是资料片段**。这条提示词一条资料都不带
#   （改写不该引入新内容，见下面第 ② 条），整份约 400 字，
#   产出是**两个字段**的 JSON。
#   ⚠️ 但"推出来够用"不是"量出来够用"。改这个数之前先跑
#      `bench/repro-real-prompt.py`（用法见 `bench/README.md`）——
#      2026-09-27 就是拿合成提示词量出"6000 够用"写进代码，
#      2026-10-03 生产上连挂 3 次的。
OUTCOME_REWRITE_MAX_TOKENS = 2000

# ★ 30 秒而不是 `LESSON_TIMEOUT` 的 180 秒。
#   这是**同步接口**：老师盯着屏幕等，而且线程池工人被占着。
#   网关真卡住时，30 秒失败让老师重试一次，比让他干等三分钟好。
OUTCOME_REWRITE_TIMEOUT = 30.0

# 改写只允许这四个层级——**枚举本身就把 remember/understand 排除了**，
# 提示词里再说一遍只是双保险。真正拦住的是服务层的 `is_measurable`。
_REWRITE_LEVELS = "apply|analyze|evaluate|create"

# ★★ **不能用 `_OUTPUT_RULES`**，尽管它看起来正好合适。
#
#   它的最后一条是「资料里没有的内容，**只回复**「【资料不足】」这五个字」。
#   而这条提示词**一条资料都不带**——照着那句话，模型会认为"手上什么都没给，
#   那只能回【资料不足】"，于是**每一次改写都失败**，而且失败得像模像样
#   （老师看到的是"模型说资料不够"，指向他去补资料）。
#
#   这和 `_plan_output_rules` 记的是**同一个坑**：一句无差别的逃生口
#   把「改写」和「编造」混成了一件事。规划那边 2026-10-03 为此白烧了 9 次
#   云端调用，这里从一开始就不给它那个口子。
_OUTCOME_REWRITE_OUTPUT_RULES = """\
输出要求：
- **只输出一个 JSON 对象**，不要解释、不要寒暄、不要 markdown 围栏
- 全部用中文
- **没有别的逃生口**：这条目标本身就是全部依据，改写它不需要任何材料，
  所以**任何时候都不要回复**「""" + INSUFFICIENT_MARK + """」。
  你唯一要做的事就是把这句话换一种能出题考的说法。
"""

REWRITE_SCHEMA = """\
{
  "statement": 字符串,
  "verb_level": "apply|analyze|evaluate|create"
}
字段说明：
- statement：改写后的学习目标，一句中文，**动词必须是可测量的**
  （能应用/能分析/能评价/能设计这一类的说法）
- verb_level：这条改写后的目标对应的认知层级
"""


def build_outcome_rewrite_prompt(course_name: str, outcome: LearningOutcome) -> str:
    """把**一条**学习目标改写成可测量的说法。

    ★ 这里最容易出的两种错都不是"格式不对"，而是**内容跑偏**：
    ① 模型把目标换了一个（「理解词法分析」→「理解语法分析」）；
    ② 模型认为改写是编造，回一句「资料不足」。
    提示词里 ①② 都各有一整条正面写清楚。
    """
    parts = [
        f"你是高校《{course_name}》课程的授课教师。",
        "",
        "下面这一条学习目标写得**没法直接出题考**（动词太虚），请把它改写成"
        "能出题考的说法：",
        "",
        *_render_outcomes([outcome]),
        "",
        "改写要求：",
        "① **只改措辞，不许改变含义。** 不新增或删掉知识点、不换主题、"
        "不扩大也不缩小范围。「理解词法分析」只能改成「能分析词法分析」这类"
        "说法，**绝不能**改成「理解语法分析」——那是另一个目标。",
        f"② **动词必须落在 {_REWRITE_LEVELS} 这四个里**，对应中文说法：",
        "   - apply：能应用 / 能计算 / 能推导 / 能写出",
        "   - analyze：能分析 / 能比较 / 能定位 / 能区分",
        "   - evaluate：能评估 / 能论证 / 能判断",
        "   - create：能设计 / 能构建 / 能提出",
        "③ **这不是编造，** 是换一种说法。原来的目标就是这门课要教的东西，"
        f"所以**不要**回复「{INSUFFICIENT_MARK}」——"
        "手上这条目标本身就是全部依据，不需要材料。",
        "",
        _OUTCOME_REWRITE_OUTPUT_RULES,
        "JSON 字段与类型：",
        REWRITE_SCHEMA,
    ]
    return "\n".join(parts)


# ── 给一页课件补内容 ──────────────────────────────────────────────
#
# 老师在课件大纲里加了一页，只写得出一行标题；这一页的要点要他一条条敲。
# 点「让 AI 写这一页」→ 按**这一周已有的教案**起草要点与备注 → 落进表单当草稿。
#
# ★★ 这条路和上面两条最不一样的地方：**一条资料都不带，也不检索**。
#    依据**只有这一周的教案**（课题、知识点、重点、难点）。
#    用户 2026-10-04 定的口径是「先依据教案，之后可以根据网络上相关知识扩充，
#    但必须注明出处」——本次只做前半句，后半句见交付说明：模型拿不出真 URL，
#    让它"注明出处"只会给出看着像样、实际不存在或对不上的文献。

# ★★ 预算 2500，**声明：这个数还没有实测过**（同 `OUTCOME_REWRITE_MAX_TOKENS`）。
#   量级依据：这一周的教案进了提示词（几百字），加上这页标题与已有内容，
#   整份仍是**一千字上下**，产出一页的要点（3–6 条）+ 一段备注。
#   ⚠️ 但"推出来够用"不是"量出来够用"。改这个数之前先跑
#      `bench/repro-real-prompt.py`（用法见 `bench/README.md`）。
SLIDE_DRAFT_MAX_TOKENS = 2500

# ★ 30 秒（同 `OUTCOME_REWRITE_TIMEOUT`，理由也一样：同步接口，老师盯着等）。
#
# ★★ 2026-10-04 在盒子上量到了（这是**延迟**的实测，token 预算那条仍然没有实测）：
#    10 次调用 = 7 / 11 / 10 / 8 / 7 / 8 / 10.0 / 12.4 秒，以及**一次真的撞了 30 秒**
#    （那一发按设计翻了 502，不是 500）。中位数约 9 秒，30 秒 ≈ 3 倍余量。
#    ⚠️ 那一次超时紧跟在一条跑了 2 分钟的教案生成后面，怀疑是模型网关争用，
#       不是稳定现象——但**它确实发生过**，所以别把这个数往下调。
#    撞线的后果是老师看到一句"重试一次通常就好"（前端**不自动重试**，重试就是再花钱）。
SLIDE_DRAFT_TIMEOUT = 30.0

# ★★ **不能用 `_OUTPUT_RULES`**——和改写那边是**同一个坑**（见上面那段 ★★）。
#
#   它的最后一条是「资料里没有的内容，只回复【资料不足】」。
#   而这条路**一条资料片段都不带**（不检索、不给 hits），依据是这一周的教案。
#   照着那句话，模型会认为"手上没给资料，只能回【资料不足】"——
#   **每一页都失败，而且失败得像模像样**（老师看到"资料不够"，跑去补资料，
#   而这一页要的内容本来就该从他已经备好的那一周里写出来）。
#
#   ⚠️ 而且这条路比改写更容易踩：这页标题往往是个新说法（「案例分析」），
#      "资料里没有"看起来**更成立**。所以正面写清：依据就是这一周的教案。
_SLIDE_DRAFT_OUTPUT_RULES = """\
输出要求：
- **只输出一个 JSON 对象**，不要解释、不要寒暄、不要 markdown 围栏
- 全部用中文
- **没有别的逃生口**：这一周的教案就是全部依据，写这一页不需要任何资料，
  所以**任何时候都不要回复**「""" + INSUFFICIENT_MARK + """」。
"""

SLIDE_DRAFT_SCHEMA = """\
{
  "bullets": [字符串],
  "notes": 字符串
}
字段说明：
- bullets：这一页要讲的**分点**，3–6 条，一条一句，落在给定的知识点/重点/难点上
- notes：讲这一页时的**备注**（老师试讲时看），一段话，可以说说怎么讲、举什么例子
"""


def build_slide_draft_prompt(
    *, course_name: str, week: int, topic: str, page: int, title: str,
    knowledge_points: Sequence[str] = (),
    key_points: Sequence[str] = (),
    difficult_points: Sequence[str] = (),
    existing_titles: Sequence[str] = (),
    bullets: Sequence[str] = (),
    notes: str | None = None,
) -> str:
    """按**这一周的教案**给一页课件起草要点与备注。

    ## 三条写死的依据纪律（这是它和别的提示词最不一样的地方）

    ① **这一周的教案就是全部依据**，不许引入新的知识点、新的章节、新的术语；
    ② **不许回「资料不足」**（见 `_SLIDE_DRAFT_OUTPUT_RULES` 的 ★★）；
    ③ 输出只有一个 JSON 对象（复用 `_OUTPUT_RULES` 的写法，但**不带**那个逃生口）。

    `existing_titles` 是这一周**已有的**其他页标题：给模型是为了让它别把
    同一页的内容重复一遍，**不是**让它去改那些页（它产出不了那些页的内容）。

    ⚠️ **不传 `hits`**：这条路**不检索**（不碰知识库、不花钱在向量上）。
    哪天要加「网络/资料扩充」，那是**另一条路**——得先把"出处从哪来"定下来，
    不能在这一条里蒙混过去（见交付说明）。
    """
    parts = [
        f"你是高校《{course_name}》课程的授课教师，正在准备第 {week} 周的课件"
        f"（本周课题：{topic}）。",
        "",
        f"这一周的教案里，第 {page} 页的标题是「{title}」。"
        "请把这一页的**要点**和**讲课时看的备注**写出来。",
        "",
        "★ 依据**只有**下面这一周的教案内容，**不许**引入它以外的新知识点、"
        "新章节、新术语：",
    ]
    if knowledge_points:
        parts += ["本周知识点：", *_render_covered(knowledge_points)]
    if key_points:
        parts += ["本周重点：", *_render_covered(key_points)]
    if difficult_points:
        parts += ["本周难点：", *_render_covered(difficult_points)]
    if not (knowledge_points or key_points or difficult_points):
        # ★ 空白也要说清楚，不能让模型自己猜（猜出来的就是编的）。
        parts += ["（这一周的教案里没有单列知识点，请只依据上面的课题来写。）"]
    if existing_titles:
        parts += [
            "",
            "这一周的课件里**已经有**这些页（本条只是让你别把同一页的内容重复一遍，"
            "**不要去改它们**）：",
            *_render_covered(existing_titles),
        ]
    if bullets:
        parts += ["", "这一页现在已填的要点（可以在它的基础上补全/改写）：",
                  *_render_covered(bullets)]
    if notes:
        parts += ["", f"这一页现在已填的备注：{notes}"]
    parts += [
        "",
        "写作要求：",
        "① **只讲这一页**。这一页的标题决定了它的范围，不要把整周的内容都塞进来。",
        "② 要点落在上面的知识点/重点/难点上，**不要引入没有提到的术语**。",
        "③ **不要写这一页的标题**（标题老师已经填了）——只写要点和备注。",
        "④ **这不是编造**：把这一周要教的东西**拆成这一页的几个点**，"
        f"所以**不要**回复「{INSUFFICIENT_MARK}」——手上这些就是全部依据。",
        "",
        _SLIDE_DRAFT_OUTPUT_RULES,
        "JSON 字段与类型：",
        SLIDE_DRAFT_SCHEMA,
    ]
    return "\n".join(parts)


# ── 逐周教案 ──────────────────────────────────────────────────────

LESSON_SCHEMA = """\
{
  "title": 字符串,
  "covered_outcome_ids": [字符串],
  "knowledge_points": [字符串],
  "key_points": [字符串],
  "difficult_points": [字符串],
  "activities": [字符串],
  "slides_outline": [{"title": 字符串, "bullets": [字符串], "notes": 字符串}],
  "homework": 字符串,
  "duration_min": 整数
}
字段说明：
- covered_outcome_ids：**这一周**覆盖到上面哪几条课程目标，填 id，至少一条
- knowledge_points：这一周**新教**的知识点，3–6 个。**这是判"重没重复"的依据**
- key_points / difficult_points：重点 / 难点。⚠️ 它们**不是**知识点，
  是教学上的取舍，别把知识点抄一遍
- slides_outline：课件大纲，8–12 页，每页给标题和分点（老师主要用课件）
"""


def build_lesson_prompt(
    *,
    course_name: str,
    week: int,
    topic: str,
    outcomes: Sequence[LearningOutcome],
    covered_points: Sequence[str],
    covered_outcome_ids: Sequence[str],
    missing_weeks: Sequence[int] = (),
    hits: Sequence[SearchHit],
    duration_min: int = 90,
) -> str:
    """单次课教案。

    三处**课程级约束**，少一处生成出来的东西就会前后矛盾：

    1. `outcomes` —— 只能从课程已定的目标里选，模型不自己编目标
    2. `covered_points` —— 已讲过的知识点清单，**禁止重复**
    3. `missing_weeks` —— ⚠️ **没有教案的周要显式告诉模型**。
       不说的话它会**默默重讲**上一周的内容来"补"，而在一个
       1..N 的批量里，缺的周恰恰是失败过或还没跑的，重讲毫无意义。
    """
    parts = [
        f"你是高校《{course_name}》课程的授课教师，正在备**第 {week} 周**的课。",
        "",
        f"本周主题：{topic}",
        f"课时：{duration_min} 分钟",
        "",
        "本课程的学习目标（**只能从这里选**，不要新增目标）：",
        *_render_outcomes(outcomes),
        "",
    ]

    if covered_points:
        parts += [
            "★ 前面几周**已经讲过**的知识点（**禁止重复**，确有必要时请换角度深化，"
            "并在 key_points 里说明是复习）：",
            *_render_covered(covered_points),
            "",
        ]
    if covered_outcome_ids:
        parts += [
            f"已覆盖过的目标 id：{'、'.join(sorted(covered_outcome_ids))}"
            "（可以再覆盖，但要往深里讲）",
            "",
        ]
    if missing_weeks:
        # ⚠️ 这一条**必须说**：不说模型会默默重讲，而那对老师毫无价值
        parts += [
            f"⚠️ 以下周次目前**没有教案**：{'、'.join(str(w) for w in missing_weeks)}"
            "。请不要把它们的主题挪到本周来讲——本周就讲本周的主题。",
            "",
        ]

    parts += [
        "资料片段：",
        *render_hits(hits),
        "",
        _OUTPUT_RULES,
        "JSON 字段与类型：",
        LESSON_SCHEMA,
        "",
        f"再次强调：第 {week} 周，主题「{topic}」，不要写成别周的内容。",
    ]
    return "\n".join(parts)


# ── 草稿形状（= 模型要吐的 JSON） ─────────────────────────────────

class _LessonDraft(BaseModel):
    """逐周教案的草稿。**不含** `lesson_id` / `course_id` / `citations`。

    前两个是调用方给的（模型不可能知道），`citations` 是检索结果注入的
    （模型不知道 `doc_id`）。这正对应 `LessonPlan` 那条
    "没有出处不许构造"的约束——**生成路径拿不到 citations 是设计，不是遗漏**。
    """

    title: str
    # ★ 填的是课程目标 id，**不是重新表述的目标文本**。
    #   让模型复述目标会引入措辞漂移，`covered_outcome_ids` 就没法精确去重了。
    covered_outcome_ids: list[str] = Field(default_factory=list)
    knowledge_points: list[str] = Field(default_factory=list)
    key_points: list[str] = Field(default_factory=list)
    difficult_points: list[str] = Field(default_factory=list)
    activities: list[str] = Field(default_factory=list)
    slides_outline: list[SlideOutline] = Field(default_factory=list)
    homework: str | None = None
    duration_min: int = 90


class _ScheduleEntry(BaseModel):
    week: int = Field(ge=1)
    topic: str
    knowledge_points: list[str] = Field(default_factory=list)


class _DraftOutcome(BaseModel):
    """课程目标的草稿。**没有 `outcome_id`**——id 由我们按位置分配（`O-1`…）。

    理由同 `_LessonDraft.covered_outcome_ids`：id 必须是**稳定的**，
    让模型编 id 的话同一门课重跑一次就全变了，覆盖折算立刻失效。
    """

    statement: str
    verb_level: VerbLevel


class _OutcomeRewriteDraft(BaseModel):
    """一键改写的草稿。字段与 `_DraftOutcome` **恰好相同**，但**故意不复用**。

    ⚠️ 复用 `_DraftOutcome` 的话，将来给规划草稿加字段（比如让模型同时报
    知识点）会**顺手改到改写这条路上**——而改写只该产出这两个字段，
    多出来的字段没有对应的落库位置，会被静默丢掉。
    而 `tests/test_lesson_prompt.py` 钉住这个字段集，就是为了让那种改动
    **在测试上显形**。
    """

    statement: str
    verb_level: VerbLevel


class _SlideDraftDraft(BaseModel):
    """一页课件的草稿：要点 + 备注。
    ★ **没有 `title`**——标题是老师自己敲的那个，模型只有权填内容。
    产出 `title` 的话，会出现"老师改完标题又被模型覆盖回去"这种事。
    ⚠️ **不复用** `_LessonDraft` / `DRAFT_TO_PLAN`：那是整份课程计划的草稿形状，
    混用之后改一边会动到另一边（同 `_OutcomeRewriteDraft` 的理由）。"""

    bullets: list[str] = Field(default_factory=list)
    notes: str = ""


class _DraftAssessment(BaseModel):
    """考核项草稿。`covers` 是 outcomes 的**序号（从 1 开始）**。

    用序号而不是 id，是因为 id 在模型回答时**还不存在**（要等我们分配完）。
    实测模型对"第几号"的引用比"自己编一个 id 再引用"可靠得多。
    """

    name: str
    kind: str
    covers: list[int] = Field(default_factory=list)
    # ⚠️ 允许缺省（模型会漏），但审计必须如实报 `level_undeclared`，
    #    **不许因为取不到值就跳过检查**——那是空洞地通过。
    level: VerbLevel | None = None


class _CoursePlanDraft(BaseModel):
    """整门课规划的草稿。不含 `plan_id` / `course` / `coverage`。"""

    title: str
    outcomes: list[_DraftOutcome] = Field(default_factory=list)
    schedule: list[_ScheduleEntry] = Field(default_factory=list)
    assessments: list[_DraftAssessment] = Field(default_factory=list)


# ★ 草稿字段 → 契约字段的映射。**这张表是契约**：
#   `LessonPlan` 加了字段而没人想过"模型要不要产出它"，测试就会红。
#
# 只有一处改名（`covered_outcome_ids` → `outcomes`），语义是：
#   模型报 id → 我们拿 id 去课程目标表里查出完整的 `LearningOutcome`。
#   **模型不产出目标本身**，这正是"只能从课程已定的目标里选"的落地。
DRAFT_TO_PLAN: dict[str, str] = {
    "title": "title",
    "covered_outcome_ids": "outcomes",
    "knowledge_points": "knowledge_points",
    "key_points": "key_points",
    "difficult_points": "difficult_points",
    "activities": "activities",
    "slides_outline": "slides_outline",
    "homework": "homework",
    "duration_min": "duration_min",
}

# 草稿**不该有**、由我们注入的字段。测试会断言这些确实不在草稿里——
# 哪天有人图省事把它们加进 `_LessonDraft`，就等于让模型能控制出处与身份。
INJECTED_FIELDS: tuple[str, ...] = ("lesson_id", "course_id", "week", "citations")
