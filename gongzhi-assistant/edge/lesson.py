"""教案生成 —— 编排 + 后台 worker。

实现 `interfaces.lesson_service.LessonService`。

## 检索复用知识库，不另起一套

`__init__` 收一个 `kb`（默认 `edge.ingest.KnowledgeBase`），检索走它的 `search()`。
理由见 `interfaces/lesson_service.py` 的模块 docstring：教案的价值就在于
「就着老师自己的资料生成」，另起一套索引等于把这个前提丢了；
而且那份矩阵在盒子上是 205MB，两份就是 410MB，而盒子只有 8GB。

## ★★ 三条拒答纪律：**任一触发就 job FAILED，绝不构造 `LessonPlan`**

| 触发 | 判据 |
|---|---|
| 知识库里没有可检索资料 | `search()` 返回空 |
| 脱敏闸门拦下 | `report.passed is False`（`LESSON_POLICY.refuse_on`） |
| 模型自己说资料不足 | 回复里出现 `INSUFFICIENT_MARK` |

理由和 `QAAnswer` 的两道闸门是同一个：**没依据就不该有一份看起来像教案的东西**。
`LessonPlan.citations` 那条校验器（必填非空）在类型层兜住了"忘了注入"，
但它兜不住"明明没资料却硬编一份"——那件事只能在这里拦。

## ★ 三种失败必须分开归因（实测，见 `bench/preflight-lesson.py`）

| 症状 | 真因 | 处置 |
|---|---|---|
| 正文是兜底话术 | 预算被推理烧光 | `edge/llm.py` 已抛 `LLMError(retryable)` → 退回队列 |
| JSON 不闭合 | 截断 | 同上（`hit_cap` 为真） |
| **闭合但解析不过** | **模型写坏了** | ★ **带校验错误重试一次**，不是加预算 |

第三种的处置和前两种是反的。归因错的话会去加预算——而加预算对"写坏了"**一点用都没有**，
只会多烧一次约 14 500 输入 token。

## 覆盖状态：每次重算，绝不采信调用方

`LessonGenRequest.coverage` 那个字段**传什么都不被采信**（契约里写明了）。
权威来源只有 `coverage_from_lessons(所有已存在的教案)`，取**生效版本**。
采信请求的话，一个 HTTP 请求就能注入空集合（强制重复已讲过的内容）
或满集合（压制本该讲的内容），而且不报错。
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from contracts.common import JobState
from contracts.kb import INSUFFICIENT_MARK, SearchHit
from contracts.lesson import (
    COURSE_PLAN_KIND,
    LESSON_KIND,
    AssessmentItem,
    AssessmentWeightsApplied,
    CloudCallError,
    CoursePlan,
    CoverageState,
    LearningOutcome,
    LessonJob,
    LessonPlan,
    LessonRecord,
    OutcomeAdded,
    OutcomeDeleted,
    OutcomeRewrite,
    OutcomeRewriteApplied,
    SlideDraft,
    UnknownAssessmentItems,
    VerbLevel,
    level_cn,
)
from contracts.redaction import LESSON_POLICY, RedactionPolicy

from .audit import (
    audit_alignment,
    coverage_from_lessons,
    is_measurable,
    missing_weeks as _missing_weeks,
    with_derived_measurability,
)
from .llm import LLMError, get_client
from .prompt import (
    COURSE_PLAN_MAX_TOKENS,
    DRAFT_TO_PLAN,
    INJECTED_FIELDS,          # noqa: F401  —— 由测试断言它在草稿里不出现
    LESSON_MAX_TOKENS,
    OUTCOME_REWRITE_MAX_TOKENS,
    OUTCOME_REWRITE_TIMEOUT,
    SLIDE_DRAFT_MAX_TOKENS,
    SLIDE_DRAFT_TIMEOUT,
    JsonExtractionError,
    _CoursePlanDraft,
    _LessonDraft,
    _OutcomeRewriteDraft,
    _SlideDraftDraft,
    build_course_plan_prompt,
    build_lesson_prompt,
    build_outcome_rewrite_prompt,
    build_slide_draft_prompt,
    extract_json,
)
from .redact import Redactor, has_unpublished_mark, redact_for_cloud
from .store import MAX_ATTEMPTS_JOBS, Store, default_data_dir

# ★ 一次生成要多久：盒子上实测单次云端调用 16–52 秒（见 `bench/preflight-lesson.py`）。
#   取 180 秒是 3.5× 余量。**不要用 `edge/llm.py` 的 `DEFAULT_TIMEOUT = 120`**——
#   那是给答疑的，答疑的输出只有 75 token，而一份教案是 1300–2900。
LESSON_TIMEOUT = 180.0

# worker 空闲轮询间隔。有活干时走 Event 立刻唤醒，这个值只在完全没待办时起作用。
IDLE_POLL_SECONDS = 5.0

# 停止预算。**必须和 `app.py` 的 `TimeoutStopSec` 对齐**：
# 两个 worker（入库 + 教案）串行停，超时就写一半被 SIGKILL。
STOP_TIMEOUT = 30.0

# 一次规划要看的资料面比一节课宽得多：它排出的是整学期的周次与目标，
# 而不是某一天的内容。所以条数和**同文档上限**都放大（见 `_search`）。
#
# ★ `PLAN_MAX_PER_DOC` 为什么是 12 而不是更小：**量出来的，不是拍的**。
#   2026-10-03 在盒子上对「数据结构」跑 `tools/probe-plan-recall.py`（只读、不调云端），
#   这门课只有一份 27 块的教案，查询词是课程名。取回条数与内容：
#     上限 2（修复前）→ 2 条，一条封面 + 一条第 1 章
#     上限 8        → 8 条，覆盖第 1/2/7/9 章 + 总学时/学分
#     上限 12       → 12 条，**多出「三、教学内容与学时分配 本课程共 64 学时」**
#   最后那块是排周次的**直接依据**，而它排在第 12 名——上限 8 时刚好被切掉。
#   规划一次调用只跑一次、16 周全押在它上面，多这 4 块的 token 远比再失败一次便宜。
#
#   ⚠️ 这个数是**在一门课上标定的**，不是普适常数。换个资料构成（多份教材、
#   大纲另存一份）最优点会变。要改就先跑那个探针，别凭感觉调。
PLAN_HITS = 12
PLAN_MAX_PER_DOC = 12

# ── 逐周教案的检索 ───────────────────────────────────────────────
#
# ★★ 这里曾经是 `top_k=4, max_per_doc=4`，理由是"4 条够写一节课"。
#   **2026-10-03 被证伪**：课程「数据结构」第 7 周生成失败，
#   job.error 是 `INSUFFICIENT_REPLY`、模型原话「【资料不足】」。
#   而这份资料里**明确有第 5 章**（两周主题就是「第5章 数组与广义表」）。
#
#   探针实测（`tools/probe-week-recall.py`，只读、不调云端）：
#     逐周实际查询「数据结构 第5章 数组与广义表」，取 4 条 →
#       0.7490 第2章 线性表 / 0.7382 第4章 串 / 0.7346 第1章 / 0.7342 第9章
#     第 5 章的两块在 0.7255 和 0.7218 —— **排第 5、第 7，差 0.009 被切掉**。
#   模型被要求讲「数组与广义表」，手上却是链表和串的料，
#   回「资料不足」是**如实回答**。真正的错在检索，不在资料。
#
#   ⚠️ 为什么是「取太少」而不是「排序坏了」：这份资料前 12 名的相似度全挤在
#   0.70–0.75，几乎没有区分度。这种分布下 **`top_k` 这个数字直接决定
#   当周章节在不在上下文里**，没有缓冲。实测 16 周里有 5 周只命中 1 块当周章节
#   （第 4/6/12/14/15 周）——它们只是还没撞上而已。
#
# ★ 所以检索池**和规划一样宽**（一门课一份教材时，窄池子必然漏），
#   收窄交给 `_select_week_hits` 的**章节重排**去做：
#   周次主题里写着「第5章」，而每块都带 `chapter` 字段——章号是现成的、
#   确定性可比的，比稠密相似度可靠得多，而且不花一次云端调用。
WEEK_SEARCH_HITS = 12     # 检索池：重排的原料
WEEK_MAX_PER_DOC = 12     # 池子的同文档上限。同 `PLAN_MAX_PER_DOC`，理由同上
WEEK_HITS = 6             # 重排后**真正交给模型**的条数
#   为什么是 6 而不是 12：一节课用不到整学期的材料面，而每条命中都进提示词、
#   都花 token。6 足够装下当周章节的 2–3 块 + 几块上下文（学时分配表、
#   参考教材这类块常常标着别的章号，但里面含全课程的表格）。

# ★★ 下面这几条常量是**老师会在失败面板上读到的**，用词必须和页面一致。
#
#   页面上这个动作叫「**课程教学计划**」（不叫「整门课规划」）：
#   高校里老师认这个词，而「整门课规划」不是他们的说法。
#   ⚠️ 代码里、类型名里仍然叫 `course_plan` / 整门课规划——那是**内部名**，
#   不改。所以读代码时会看到两个词指同一件事，这是有意的：
#   改老师看的字，不动内部标识符。
#   ⚠️ 纪律：**文案里提到的入口必须真的存在**。按钮叫「生成课程教学计划」，
#   下面这句就得说「课程教学计划」；哪天按钮改名，这几条要跟着改。
NO_PLAN_REPLY = (
    "这门课还没有课程教学计划。请先在「教案」页面上点「生成课程教学计划」，"
    "逐周教案要依据计划里的周次与目标来生成。"
)
NO_MATERIAL_REPLY = (
    "这门课程的知识库里还没有可检索的资料，无法生成有依据的教案。"
    "请先在「知识库」页面上传教材或讲义。"
)
# ★ 教学日历上这一周**没有主题**。周数改大之后新增的周就是这样。
#
# `{week}` 由调用点 `format()` 填。做成模板而不是一句话：老师手上可能
# 刚把 16 周改成 20 周，失败面板上「第 13 周」比「这一周」有用得多——
# 他要能直接对上页面里的行号。
NO_TOPIC_REPLY = (
    "第 {week} 周在教学日历上还没有主题，所以没有生成。"
    "教案是**按主题**去检索资料、拼提示词的，没有主题就没有依据。"
    "请回到教案页面，打开「编辑教学日历」给这一周填上主题，再点生成。"
)
# ⚠️ 这条**不能**退回成 `plan.schedule.get(week) or f"第 {week} 周"`。
#   那个占位主题看着无害，实际上会带着它去花一次云端调用
#   （16–52 秒 + 约 14 500 输入 token），生成一份**名不副实**的教案，
#   而且全程不报错——老师只会奇怪这一周讲的东西和标题对不上。
#   ⚠️ 路由层另有一道同样的闸门（`POST /courses/{id}/lessons` 的 409）。
#   两道都要：入队的路不止一条，而这道是最后一道。
# ★ 检索**报错**必须和检索**没命中**分开报。
#
# `_search` 第一版把「检索抛异常」和「检索返回空」都变成空列表，于是
# 两种截然不同的情况在页面上是同一句话：上面的 `NO_MATERIAL_REPLY`。
# 真实事故（2026-09-28，盒子上）：教案侧**根本没去查新传的资料**（见
# `_get_kb` 的说明），job.error 却说「知识库里还没有可检索的资料」——
# 把排查方向指向了老师（「我明明传了，页面上也显示 ready」），
# 而真正的原因一个字都没留下。**错误信息指错方向比没有信息更费时间。**
SEARCH_FAILED_REPLY = (
    "检索这门课的资料时出错了，这次没能生成。"
    "★ 这**不是**「资料不够」——是我们这边的问题，重试一次通常就好了。"
    "一直这样的话请把下面这句给管理员：{error}"
)
INSUFFICIENT_REPLY = (
    "这一周要讲的内容，模型在检索到的资料片段里没有找到。"
    "**重试没有用**——同样的资料、同样的这一周，重复生成只会重复失败。"
    "两条路，任选一条："
    "① 到「知识库」给这门课补一份覆盖这部分内容的材料"
    "（教材相应章节、讲义或课件都行）；"
    "② 到教案页面打开「编辑教学日历」，把这一周的主题改成资料里真正有的内容。"
    "改完再重新生成这一周。"
)
# ⚠️ 上面那句一度只留了「补资料」——因为**教学日历当时在页面上不可编辑**，
#   建议老师"换一个周次主题"等于让他去找一个不存在的开关
#   （同 10-03 修掉的那条毛病）。2026-10-03 编辑教学日历做出来之后，
#   「改周次主题」这条建议才真的可执行，所以在这里补回来。
#   ⚠️ 纪律不变：**文案里提到的入口必须真的存在**。哪天编辑入口没了，这句要跟着改。
#
# ★ 规划**不能**复用上面那句。它说的是「这一周」，而课程教学计划里
#   **没有"这一周"**，老师照着做会去找一个不存在的开关。
#   真实事故（2026-10-03）：课程「数据结构」的规划失败 8 次，页面上弹的是
#   逐周教案的处置办法。
INSUFFICIENT_PLAN_REPLY = (
    "这门课的资料还不足以排出课程教学计划。模型读完检索到的片段后说资料不够，"
    "所以这次没有生成——**不是重试能解决的**，重复生成只会重复失败。"
    "请先在「知识库」里给这门课再传一份覆盖整学期的材料"
    "（教学大纲、教材目录或课程标准的完整版），然后再生成课程教学计划。"
)
PLAN_EXISTS_REPLY = (
    "这门课已经有课程教学计划了，本次不重新生成。"
    "重生成会把学习目标重新编号（O-1/O-2… 是按顺序编的），"
    "已经生成的教案就全部对不上了。"
    "确实要重排这门课，请点「删除规划」——"
    "它会连已经生成的教案一起删掉，然后你就能重新生成一份新的。"
)

# 任务种类（`LESSON_KIND` / `COURSE_PLAN_KIND`）已上移到 `contracts/lesson.py`，
# 上面那个 import 块里取。★ 2026-10-04 上移的理由：加「删课程」时
# `web/backend/kb.py` 也要认这个值（409 文案得把「课程教学计划」和「第 N 周」
# 分开报），而 `web/` 不许 import `edge`——不上移就得抄第三份字面量。
# ⚠️ 它们仍然必须在 `LessonStudio` **之前**绑定：`enqueue_weeks` 拿它当默认参数值，
#    而默认参数是在**类体执行时**求值的，放后面就是 `NameError`（import 块在顶部，满足）。

# 注入给生成的 callable 形状。**必须收 `max_output_tokens` 关键字**——
# 教案要 6000，而 `edge/llm.py` 的默认值是 800（那是给答疑的），
# 用小预算的症状是**正文变成兜底话术**，而不是报错。
Generator = Callable[..., str]


# 「第 5 章」「第5章」「第 12 章」都认。其余（「本章实验」这类）不算章号。
_CHAPTER_NUM = re.compile(r"第\s*(\d+)\s*章")


def chapter_numbers(text: str | None) -> set[str]:
    """文本里出现的章号，如 `{"5"}`。**归一化空白**后取数字。

    ⚠️ 不能拿整串去比：同一份资料里章节标签的空格不固定，实测同一门课里
    三种写法都出现过——「第 5 章 数组与广义表（4 学时·理论）」、
    「第1章        绪论（算法分析基础）                4  」、「第 1 章 绪论（4 学时·理论）」。
    直接字符串比对会漏掉大半，而**漏掉是静默的**（重排没生效，看起来像没改）。
    """
    return set(_CHAPTER_NUM.findall(text or ""))


def _select_week_hits(hits: Sequence[SearchHit], topic: str | None) -> list[SearchHit]:
    """**把当周章节的块排到前面**，再截到 `WEEK_HITS` 条。

    ★★ 为什么需要这一步：逐周的查询是「{课程名} {周次主题}」，而这份资料的
    稠密相似度**几乎没有区分度**（实测前 12 名全在 0.70–0.75）。
    那种分布下取第几名等于掷骰子——第 7 周就是这么丢掉第 5 章的（见 `WEEK_SEARCH_HITS`
    上面那段实测数据）。

    而「这周讲第几章」这件事**是确定的**：周次主题里写着「第5章」，
    每块也带着 `chapter` 字段。用它重排比相似度可靠，而且**不花一次云端调用**。

    ⚠️ 是**重排**不是**过滤**。匹配不上的块照样留着——因为含全课程表格的那些块
    （学时分配、参考教材）常常标着别的章号，却正是排课时的依据。
    过滤会把它们一起扔掉，反而更糟。

    ⚠️ 主题里没有章号（模型写成「绪论与算法分析」这种）→ **原样返回**，
    不猜。宁可按相似度排，也不要拿一个猜出来的章号去重排。

    ★ 用 `sorted`（稳定排序）而不是 `sort(key=score)` 重排：`hits` 本来就是
    按分数降序来的，稳定排序让**两组内部各自保持分数序**，正是想要的。
    """
    wanted = chapter_numbers(topic)
    if not wanted:
        return list(hits)[:WEEK_HITS]

    def _same_chapter(hit: SearchHit) -> bool:
        return bool(wanted & chapter_numbers(hit.chunk.chapter))

    ranked = sorted(hits, key=lambda h: 0 if _same_chapter(h) else 1)
    return ranked[:WEEK_HITS]


def _insufficient_reply(job: "LessonJob") -> str:
    """模型说「资料不足」时给老师看的那句话。**按任务种类分**。

    规划与逐周要老师做的事完全不同（补整学期材料 vs 换本周主题），
    而 `_parse` 是两条路共用的——不分的话，规划失败会弹出一句
    「换一个更贴近材料的周次主题」，而课程教学计划里根本没有"这一周"。
    """
    return (
        INSUFFICIENT_PLAN_REPLY
        if getattr(job, "kind", None) == COURSE_PLAN_KIND
        else INSUFFICIENT_REPLY
    )

_JSON_RETRY_NOTE = """

---
★ 上一次的回复**不是合法的 JSON**，解析器报了：

{error}

请**只重新输出那个 JSON 对象**，注意：
- 每个数组元素之间要有逗号
- 字符串必须用双引号，且内部的双引号要转义
- 不要输出 markdown 围栏，不要输出任何解释
"""


class LessonStudio:
    """教案生成服务。实现 `interfaces.lesson_service.LessonService`。

    ★ 依赖可注入，这是**可测性的硬要求**：`kb` / `generator` / `store`
    都换掉之后，整个编排能在**没有模型、没有网络**的开发机上跑完
    （见 `tests/test_lesson_service.py`）。不注入的话，
    「三条拒答纪律」和「覆盖折算」的回归测试就必须在盒子上跑，等于不测。
    """

    name = "edge-lesson"

    def __init__(
        self,
        store: Store | None = None,
        kb: Any | None = None,
        generator: Generator | None = None,
        data_dir: Path | str | None = None,
        policy: RedactionPolicy | None = None,
    ) -> None:
        self._data_dir = Path(data_dir) if data_dir else default_data_dir()
        self._store = store if store is not None else Store(self._data_dir)
        # ★ 一律懒加载：`KnowledgeBase()` 会读配置、`get_embedder()` 要 1.5 秒
        #   且吃 830MB。在 `__init__` 里建的话，「不可用」的机器上根本起不来。
        self._kb = kb
        self._generator = generator
        self._policy = policy or LESSON_POLICY

        self._thread: threading.Thread | None = None
        self._wake = threading.Event()
        self._stopping = threading.Event()
        self._start_lock = threading.Lock()

    # ── 依赖 ────────────────────────────────────────────────────

    @property
    def store(self) -> Store:
        return self._store

    def _get_kb(self) -> Any:
        """检索用的知识库。**生产路径必须注入**（见下），自建只为兜底。

        ★★ 为什么这里绝不能自己 `KnowledgeBase()` 了事 —— 真实事故：
        两个实例 = **两份索引缓存**，而失效判据是 `Store.version`，
        一个**纯内存计数器**（`store.py` 注释明写「不是 `MAX(rowid)`」）。

        - 入库 worker 往**它那个** `Store` 里写块 → bump 的是**它那个**计数器
        - 教案这边自建的那个实例，计数器**永远不动** → 它的快照被判定为
          「还是新的」，**这辈子不会重载**

        后果有两条，都很坏，而且哪儿都不报错：

        1. **服务启动后新传的资料，教案永远检索不到** —— 页面显示 `ready`、
           块数也对，可教案这边就是「没资料」。2026-09-28 在盒子上实测：
           上传 3 份资料（13 块）后马上生成规划，job 在 **83 毫秒**内失败，
           连云端调用都没发出去。
        2. **删掉的资料仍然会被检索到、并被引用进教案** —— 老师删了一份
           内部资料，教案生成却还在拿它当依据。这条比第 1 条严重得多。

        `interfaces/lesson_service.py` 的 `_build()` 因此**必须**把
        `get_kb_service()` 的实例传进来（教案与知识库共用同一个底座，
        见计划里那条「复用知识库的检索，顺带避免两份索引缓存」）。
        这里保留自建分支只是为了 `bench/preflight-*.py` 这类**单进程脚本**
        能自己跑起来，不是给应用用的。
        """
        if self._kb is None:
            from .ingest import KnowledgeBase

            self._kb = KnowledgeBase(data_dir=self._data_dir)
        return self._kb

    def _get_generator(self) -> Generator:
        if self._generator is None:
            self._generator = get_client().generate
        return self._generator

    def capabilities(self) -> set[str]:
        # ★ `rewrite` = 学习目标一键改写；`plan_edit` = 加/删学习目标、改考核权重；
        #   `slide_draft` = 让 AI 给一页课件补内容。
        #   前端据此决定要不要显示那些按钮——降级实现（`UnavailableLessonService`）
        #   不报这几项，按钮就不出现，而不是出现了点了才报错。
        return {
            "course_plan", "lesson", "edit", "coverage", "align", "export",
            "rewrite", "plan_edit", "slide_draft",
        }

    def is_available(self) -> bool:
        """★ 教案可用 ⟺ 知识库可用（见模块 docstring）。**不加载模型**。"""
        try:
            return bool(self._get_kb().is_available())
        except Exception:
            return False

    @property
    def reason(self) -> str:
        """不可用时的**具体**原因；可用时是空串。

        ★ 这个属性不在 `LessonService` 协议里——正常的实现不需要解释自己为什么正常。
        但路由层用 `getattr(service, "reason", "")` 取它，而教案最常见的"不可用"
        恰恰是**知识库里还没有这门课的资料**，一句笼统的「不可用」会让人
        以为是教案模块坏了，跑去查错方向。
        """
        if self.is_available():
            return ""
        try:
            return f"教案依赖知识库，而{self._get_kb().reason}"
        except Exception as exc:
            return f"知识库后端不可用：{exc.__class__.__name__}: {exc}"

    # ── 整门课规划 ──────────────────────────────────────────────

    def get_course_plan(self, course_id: str) -> CoursePlan | None:
        """当前规划 + **读取时算出来的** `coverage`、`lessons` 与 `alignment`。

        ★ `coverage` / `lessons` 绝不持久化：持久化就等于把
        「第二个真相来源」请回来了（见 `contracts/lesson.py` 的 `CoverageState`）。
        `alignment` 同理——它是 `outcomes × assessments` 的**纯函数**（不调模型），
        库里那一份只是"生成那一刻的结论"。

        ⚠️ **2026-10-04 在盒上实测抓到的**：库里那份审计把**当时的措辞**一起存下来了，
        所以 `edge/audit.py` 改掉 `detail` 的文案之后，**已经生成过的计划读出来
        还是旧句子**。盒上三门课当时都在页面上显示
        「考核项层级是 apply，低于它覆盖的目标要求的 create——考不到那个层次」——
        `apply` / `create` 这些英文枚举就这么漏到了老师眼前，
        正是这次术语改造要清掉的东西。改代码不会回头改已经存下来的字符串。

        所以这里**现算**：同一份输入永远同一份审计，措辞永远跟着当前代码走。
        别把它挪回"只在写入时算"——那正是这个 bug。

        ★ `created_at` **沿用库里那一份**，不改成"此刻"：它说的是
        「这份审计针对的输入是什么时候定下来的」，而读取并不改变输入。
        每次读都刷新时间戳的话，这个字段就没有信息了（前台也不显示它，
        但测试和排障要看）。
        """
        plan = self._store.get_course_plan(course_id)
        if plan is None:
            return None
        lessons = self._store.effective_lessons(course_id)
        update: dict[str, Any] = {
            "lessons": lessons,
            "coverage": coverage_from_lessons(course_id, lessons),
        }
        # ★ 库里**没有**审计就保持没有：`alignment=None` 和"有一份空审计"
        #   在页面上是两回事（`plan.alignment && <AlignmentPanel/>`）。
        #   凭空补一份会改变老计划的面板显示——那不是这次要做的事，
        #   而且会让"这份计划到底有没有审计过"这个信息消失。
        if plan.alignment is not None:
            update["alignment"] = audit_alignment(
                plan.outcomes, plan.assessments,
            ).model_copy(update={"created_at": plan.alignment.created_at})
        return plan.model_copy(update=update)

    def rewrite_outcome(self, course_id: str, outcome_id: str) -> OutcomeRewrite | None:
        """把**一条**学习目标改写成能出题考的说法。**同步**，不落库。

        没有规划、或那门课里没有这个 `outcome_id` → `None`（路由回 404）。

        ★ 为什么这条可以是同步的（房规是"生成类接口一律 202 + job_id"）：
        提示词里**没有资料片段、没有教学日历**（见 `build_outcome_rewrite_prompt`），
        整份不到 1000 字，产出是两个字段的 JSON，实测量级 3–10 秒。
        那条房规针对的是 16–52 秒的教案/规划调用，不是这个。
        """
        plan = self._store.get_course_plan(course_id)
        if plan is None:
            return None
        outcome = next(
            (o for o in plan.outcomes if o.outcome_id == outcome_id), None,
        )
        if outcome is None:
            return None

        course = self._course_ref(course_id)
        prompt = build_outcome_rewrite_prompt(
            course.name if course else course_id, outcome,
        )
        draft = self._complete_json(
            _OutcomeRewriteDraft, prompt, OUTCOME_REWRITE_MAX_TOKENS,
            timeout=OUTCOME_REWRITE_TIMEOUT,
            # 闸门拦下时用它归因。写的就是**老师看得见的那句话**，
            # 不说"资料"（这条路没有资料）。
            what=f"学习目标「{outcome.statement}」",
        )
        # ⚠️ `measurable` **从 `verb_level` 推**，不采信模型的任何自我声明——
        #    同 `_assemble_plan`。模型说"这条可考"而动词还是 understand 的话，
        #    推出来的才是真的。
        proposed = with_derived_measurability(LearningOutcome(
            outcome_id=outcome_id,
            statement=draft.statement,
            verb_level=draft.verb_level,
        ))
        # ★ 模型没解决问题**不算失败**：它是一个可以摆进对比框给老师看的答案。
        #   报错的话反而藏起它，还诱使老师再点一次（再花一次云端调用）。
        warning = (
            None if proposed.measurable
            else f"模型这次给的写法**仍然没法直接出题考**（动词还是「"
                 f"{level_cn(proposed.verb_level)}」这种）。你可以在框里自己"
                 "改一句，或者把动词换成「能分析…」「能应用…」这样的说法。"
        )
        return OutcomeRewrite(
            course_id=course_id, outcome_id=outcome_id,
            original=outcome, proposed=proposed, warning=warning,
            note="" if warning else "改写只改措辞，不改要教的内容。确认后保存。",
        )

    def update_course_plan_outcome(
        self, course_id: str, outcome_id: str, *,
        statement: str, verb_level: VerbLevel, base_statement: str | None = None,
    ) -> OutcomeRewriteApplied | None:
        """把改写后的目标**写进计划**，并**重算对齐审计**。

        没有规划 / 没有这个 `outcome_id` → `None`（路由 404）。
        `base_statement` 与库里现在那句不一致 → 抛 `stale`（路由 409）。
        `verb_level` 低于可测量下限 → 抛 `unmeasurable`（路由 422）。

        ★ 用 `is_measurable` 而不是自己比大小：审计和写入必须**同一把尺子**，
        否则会出现"页面上说这条不可考、但保存成功了"这种自相矛盾的状态。
        """
        if not is_measurable(verb_level):
            raise CloudCallError(
                "unmeasurable",
                f"「{level_cn(verb_level)}」这种动词还是没法直接出题考。"
                "请换成「能分析…」「能应用…」这样的说法再保存。",
            )
        result = self._store.update_course_plan_outcome(
            course_id, outcome_id,
            statement=statement, verb_level=verb_level,
            base_statement=base_statement,
        )
        if result is None:
            return None
        outcome, alignment = result
        return OutcomeRewriteApplied(
            course_id=course_id, outcome_id=outcome_id,
            outcome=outcome, alignment=alignment,
            note="已保存。已经生成的教案里还是旧的写法，用到那几周时再看一眼。",
        )

    def add_course_plan_outcome(
        self, course_id: str, *, statement: str, verb_level: VerbLevel,
    ) -> OutcomeAdded | None:
        """往计划里**加一条**学习目标。没有规划 → `None`（路由 404）。

        ★ 这条路**不**用 `is_measurable` 挡（和 `update_course_plan_outcome` 相反）。
        理由：那条路的契约是"模型被要求写出一个能考的句子却没做到"，所以拒收；
        而这里是老师自己新加的一条，他可能先占个位、回头再改说法。
        挡他的话页面上没有任何地方能让他先加进去。
        提醒交给那一行的橙色标签（`measurable=false`），不拦。

        ⚠️ 新编号由存储层分配（`max + 1`，且**不低于教案历史上用过的号**）——
        服务层不许自己拼 `O-{n}`：那会把编号规则变成两处。
        """
        result = self._store.add_course_plan_outcome(
            course_id, statement=statement, verb_level=verb_level,
        )
        if result is None:
            return None
        outcome, alignment = result
        note = "已加进计划。它还没有对应的考核，所以对齐那一栏会多出一条缺口——"
        note += "要给这条目标安排考核的话，得重新生成课程教学计划。"
        if not outcome.measurable:
            note = (
                f"已加进计划，但「{level_cn(verb_level)}」这种说法没法直接出题考，"
                "那一行会有橙色提醒。可以用「重新改写」把它改成能考的说法。"
            )
        return OutcomeAdded(
            course_id=course_id, outcome=outcome, alignment=alignment, note=note,
        )

    def delete_course_plan_outcome(
        self, course_id: str, outcome_id: str,
    ) -> OutcomeDeleted | None:
        """删掉一条学习目标。没有规划 / 没有这个 id → `None`（路由 404）。

        ⚠️ 引用过它的考核项**不会被改动**，只会被**报出来**
        （`orphaned_assessments`）。理由见存储层 `delete_course_plan_outcome`
        的 docstring：页面上没有编辑那些引用的入口。

        ⚠️ 已经生成的教案里那份 `outcomes` 拷贝也不动——它们记的是
        "当时讲过什么"，那是历史。所以删完之后**别的周不用重新生成**
        （这一点和改日历不同：改日历会让受影响的周真的过期）。
        """
        result = self._store.delete_course_plan_outcome(course_id, outcome_id)
        if result is None:
            return None
        alignment, orphaned = result
        if orphaned:
            note = (
                f"已删除。有 {len(orphaned)} 项考核（{'、'.join(orphaned)}）"
                "原来挂在它上面，现在挂空了——这些考核现在没在考任何目标，"
                "要重新安排的话得重新生成课程教学计划。"
            )
        else:
            note = "已删除。没有考核项挂在它上面，不用再改别的。"
        return OutcomeDeleted(
            course_id=course_id, outcome_id=outcome_id,
            alignment=alignment, orphaned_assessments=orphaned, note=note,
        )

    def update_course_plan_weights(
        self, course_id: str, weights: dict[str, float],
    ) -> AssessmentWeightsApplied | None:
        """改考核项权重，**整体一次写入**。没有规划 → `None`（路由 404）。

        `weights` 只放**要改的那些**（`{"A-2": 0.3}`）。里面有一个这门课
        现在没有的编号 → 抛 `UnknownAssessmentItems`（路由 409）。

        ★ **不重算审计、不校验合计、不归一化**——三条都是故意的：

        * 审计压根不读 `weight`（`edge/audit.py`），重算只会往库里写一份
          **内容相同**的新审计，白白让"审计什么时候会变"更难讲清；
        * 合计不等于 100% 是**真实现状**（实验分常常单列、不在试卷里），
          系统凭什么替老师把数改了？页面上提醒一句就够了。

        ⚠️ 编号不认识的判据在**存储层**（它才拿着写锁、看得到真实的那份计划）。
        服务层只负责把"哪些不认识"翻成一条能给老师看的话。
        """
        result = self._store.update_course_plan_weights(course_id, weights)
        if result is None:
            return None
        items, total, alignment, unknown = result
        if unknown:
            raise UnknownAssessmentItems(unknown)
        return AssessmentWeightsApplied(
            course_id=course_id, assessments=items, total_weight=total,
            alignment=alignment,
            note=(
                "已保存。" if total == 1.0
                else f"已保存。合计是 {round(total * 100)}%，不是 100%——"
                     "这是按你填的数存的，系统不会替你改。"
            ),
        )

    def draft_slide(
        self, course_id: str, week: int, *,
        page: int, title: str,
        bullets: Sequence[str] | None = None, notes: str | None = None,
    ) -> SlideDraft | None:
        """按**这一周的教案**给课件大纲里第 `page` 页起草要点与备注。**同步，不落库。**

        没有规划、或这一周还没有教案 → `None`（路由 404）。

        ★ 为什么可以是同步的（房规是"生成类一律 202 + job_id"）：这是
        **第三条书面例外**。提示词里**没有检索片段**，依据只是这一周已经
        生成好的教案（几百字），产出是两个字段的 JSON，量级几秒——
        老师加完一页标题、点一下就等着看结果，没有"关掉页面回头再看"的需求。

        ★ **只读**「这一周 + 计划」，所以调用方只要挡住**计划任务**和
        **这一周自己的教案任务**（见 `_refuse_if_busy` 的 `weeks` 参数）——
        别的周在跑不该拦，生成一整个计划那几分钟里这个按钮不该全程不可用。

        ★★★ **不检索、不碰知识库**。用户的口径是「先依据教案，之后可以根据
        网络上相关知识进行扩充，但必须注明出处」——本次只做前半句。
        加上「网络扩充」的难点不在检索本身，在**出处**：模型肚子里的世界知识
        是参数记忆，拿不出真 URL，让它"注明出处"只会给出看着像样、实际不存在
        或对不上的文献。对一份要发给学生的教案，那比"没有出处"更糟。
        真要做出处，得有一个**真的**检索源，见交付说明。
        """
        plan = self._store.get_course_plan(course_id)
        if plan is None:
            return None
        record = self._store.get_lesson_record(course_id, week)
        if record is None:
            return None
        lesson = record.effective

        prompt = build_slide_draft_prompt(
            course_name=plan.course.name,
            week=week,
            # ★ 课题取**日历上的**（和生成这一周时同一个来源），不是教案标题：
            #   老师的标题可能被改过，而"这一周该讲什么"是日历定的。
            topic=(plan.schedule.get(week) or "").strip() or lesson.title,
            page=page,
            title=title,
            knowledge_points=lesson.knowledge_points,
            key_points=lesson.key_points,
            difficult_points=lesson.difficult_points,
            # ★ 已有的其它页标题：只为让它别把同一页写两遍。
            existing_titles=[
                s.title for i, s in enumerate(lesson.slides_outline, start=1)
                if i != page
            ],
            bullets=bullets or [],
            notes=notes,
        )
        draft = self._complete_json(
            _SlideDraftDraft, prompt, SLIDE_DRAFT_MAX_TOKENS,
            timeout=SLIDE_DRAFT_TIMEOUT,
            # 闸门拦下时用它归因。写的就是**老师看得见的那句话**。
            what=f"第 {week} 周课件的第 {page} 页「{title}」",
        )
        return SlideDraft(
            course_id=course_id, week=week, page=page,
            bullets=list(draft.bullets), notes=draft.notes,
            # ★ 草稿**不落库**：老师核对后走现有的整对象 `PUT` 保存。
            #   ⚠️ 这句话里**不许**出现 markdown 的 `**`——它直接进 toast，
            #   星号会原样显示给老师看。
            note="这是 AI 起草的草稿，还没保存。改完点「保存修改」才会写进去；"
                 "关掉这个抽屉就丢了。",
        )

    def generate_course_plan(self, course_id: str, total_weeks: int = 16) -> str:
        """排一个整门课规划的任务，返回 `job_id`。

        ★ **异步**：一次云端调用实测 16–52 秒，同步接口在浏览器里必然超时。
        `total_weeks` 记在任务行上（`week` 字段对这个 kind 没有意义，
        规划本身不分周，但契约要求 `week >= 1`）。
        """
        total_weeks = max(1, int(total_weeks))
        job_ids = self._store.enqueue_lesson_jobs(
            course_id, [total_weeks], kind=COURSE_PLAN_KIND,
        )
        if not job_ids:
            # 已经在排队/正在跑。返回已有的那条——**不是错误**：
            # 老师连点两次「生成规划」不该看到一个红框。
            for job in self._store.list_lesson_jobs(course_id):
                if job.kind == COURSE_PLAN_KIND and job.state in (
                    JobState.PENDING, JobState.RUNNING
                ):
                    return job.job_id
        self._wake.set()
        return job_ids[0] if job_ids else ""

    def delete_course_plan(self, course_id: str) -> tuple[bool, int, int]:
        """删掉整门课规划，**连同逐周教案与任务记录**。

        返回 `(删掉规划了吗, 删掉的教案周数, 删掉的任务条数)`。

        ★ 这是"整门课重排一遍"的唯一正路：规划不删就生成不了新的
        （worker 侧有 `PLAN_EXISTS_REPLY` 挡着）。2026-10-03 之前
        **页面上没有这个入口**，而提示语却在教老师这么做。

        ⚠️ 没有"只删规划"的选项——理由见 `edge/store.py` 的同名方法。
        ⚠️ **不在跑的时候删**：调用方（路由层）必须先确认 `count_pending == 0`。
        这里不自己挡，是因为「还有任务在跑，等它跑完」这句话该怎么措辞
        属于接口层的事，而 worker 那侧即使撞上也会以 `NO_PLAN_REPLY`
        安静失败，不会写出半个状态。
        """
        return self._store.delete_course_plan(course_id)

    def course_schedule(self, course_id: str) -> dict[int, str]:
        """教学日历本身（`week -> 主题`）。没有规划就是空字典。

        ★ 单独一个口子，是因为接口层算「哪几周需要重新生成」只要日历，
        而 `get_course_plan()` 会**顺带折叠全部教案**（16 份 JSON 各解析一遍）
        并把 `coverage` 也算出来——在 `GET /lessons` 里那是白白多做的工。
        """
        return self._store.course_schedule(course_id)

    def update_course_plan(
        self, course_id: str, *,
        schedule: dict[int, str] | None = None,
        total_weeks: int | None = None,
        drop_lessons: bool = False,
    ) -> tuple[int, int, int, list[int]] | None:
        """老师改教学日历：改周数、改某些周的主题。

        返回 `(改完的周数, 删掉的教案周数, 删掉的任务条数, 删掉的周次列表)`，
        没有规划时 `None`。**抛 `PlanEditConflict`** 表示有教案会掉到新课表
        外面而调用方没说要连它们一起删——路由层据此回 409。

        ⚠️ **不在这里挡"有任务在飞"**：那是路由层的事（同 `DELETE /plan`），
        因为「还有 N 个任务在跑，等它跑完」这句该怎么措辞属于接口层。
        这里只做转发——真正的纪律全在 `edge/store.py` 的同名方法里。
        """
        return self._store.update_course_plan(
            course_id, schedule=schedule, total_weeks=total_weeks,
            drop_lessons=drop_lessons,
        )

    # ── 逐周教案 ────────────────────────────────────────────────

    def list_lessons(self, course_id: str) -> list[LessonRecord]:
        return self._store.lesson_records(course_id)

    def get_lesson(self, course_id: str, week: int) -> LessonRecord | None:
        return self._store.get_lesson_record(course_id, week)

    def enqueue_weeks(
        self, course_id: str, weeks: Sequence[int], kind: str = LESSON_KIND,
    ) -> list[str]:
        """把若干周**一次**排进队列。全成或全不成——见 `store.enqueue_lesson_jobs`。"""
        weeks = [max(1, int(w)) for w in weeks]
        job_ids = self._store.enqueue_lesson_jobs(course_id, weeks, kind=kind)
        self._wake.set()
        return job_ids

    def edit_lesson(self, course_id: str, week: int, plan: LessonPlan) -> bool:
        return self._store.edit_lesson(course_id, week, plan)

    def delete_lesson(self, course_id: str, week: int) -> bool:
        return self._store.delete_lesson(course_id, week)

    # ── 导出 ────────────────────────────────────────────────────

    def export_formats(self) -> list[str]:
        # ⚠️ 从 `edge.export.EXPORTS` 现取，**不要在这里再抄一份**：
        #    抄一份就有两个真相来源，加一种格式时漏改哪边都不报错。
        #    `EXPORTS` 的构造不 import 渲染库（那是函数级 import），所以这里安全。
        from edge.export import EXPORTS

        return sorted(EXPORTS)

    def export_lesson(
        self, course_id: str, week: int, fmt: str,
    ) -> tuple[bytes, str, str] | None:
        """渲染一周的教案。没有这一周就返回 `None`。

        ★ 导**生效版本**（`record.effective`）：老师改完导出，
        拿到的必须是他改过的那版，而不是模型最初生成的那版。
        """
        # ⚠️ 顺序：**先验格式、再查周次**（见 `normalize_format` 的说明）。
        #    反过来写的话，「不认识的格式」在存在的周上回 400、在不存在的
        #    周上回 404 —— 同一件事两种处置，调用方没法照着办。
        from edge.export import normalize_format

        normalize_format(fmt)

        record = self._store.get_lesson_record(course_id, week)
        if record is None:
            return None
        # ⚠️ 函数内 import：顶层 import 会把 pptx 拖进 import 阶段，
        #    违背「没有模型栈的机器上应用照常起」（见 `edge/export.py` 的 docstring）。
        #    `ImportError` 由它自己往上抛，路由层据此回 503。
        from edge.export import render

        out = render(record.effective, fmt)
        return out.data, out.media_type, out.filename

    # ── 质量门与覆盖 ────────────────────────────────────────────

    def coverage(self, course_id: str) -> CoverageState:
        """★ **每次重算**，取生效版本（编辑版优先）。

        老师删掉第 7 周的一个重点后，第 8 周就不该再回避一个**没人教**的知识点。
        增量回写在重生成/删除时会留下幽灵，而且不报错。
        """
        return coverage_from_lessons(course_id, self._store.effective_lessons(course_id))

    def missing_weeks(self, course_id: str, total_weeks: int) -> list[int]:
        return _missing_weeks(self._store.effective_lessons(course_id), total_weeks)

    def total_weeks(self, course_id: str, default: int = 16) -> int:
        """这门课规划了几周。没规划过就返回 `default`。"""
        row = self._store.get_course_plan_row(course_id)
        if row is None:
            return default
        try:
            return max(1, int(row["total_weeks"]))
        except (TypeError, ValueError):        # pragma: no cover - 列是 NOT NULL
            return default

    # ── 任务 ────────────────────────────────────────────────────

    def list_jobs(self, course_id: str | None = None) -> list[LessonJob]:
        return self._store.list_lesson_jobs(course_id)

    def get_job(self, job_id: str) -> LessonJob | None:
        return self._store.get_lesson_job(job_id)

    def count_pending(self, course_id: str | None = None) -> int:
        return self._store.count_pending_lesson_jobs(course_id)

    # ── worker 生命周期 ─────────────────────────────────────────

    def start(self) -> None:
        """启动后台 worker。**幂等**，FastAPI 的 lifespan 会调它。"""
        with self._start_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stopping.clear()
            self._thread = threading.Thread(
                target=self._run_worker, name="lesson-gen", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        """停 worker。**等它自己收尾**，不硬杀。

        一次生成最多 `LESSON_TIMEOUT`（180 秒），但停止只等 `STOP_TIMEOUT`——
        ⚠️ 这是有意的取舍：等满 180 秒会让 `systemctl restart` 看起来像卡死，
        而**已经提交的事务是安全的**（`finish_lesson_job` 是原子的），
        被丢下的那条任务由下次启动的 `reconcile_lesson_jobs()` 退回 pending 重跑。
        """
        self._stopping.set()
        self._wake.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=STOP_TIMEOUT)
        self._thread = None

    @property
    def running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def _run_worker(self) -> None:
        try:
            # ★ 启动对账：进程上次被杀时留在 running 的行没人会推进它。
            #   ⚠️ 这里**不跑** `sweep_orphan_files()`——那是知识库的事，
            #   重复跑只会多一次全目录扫描，而且两个 worker 同时删文件更难排查。
            self._store.reconcile_lesson_jobs()
        except Exception:
            pass

        while not self._stopping.is_set():
            try:
                job = self._store.claim_next_lesson_job()
            except Exception:
                job = None
            if job is None:
                self._wake.wait(timeout=IDLE_POLL_SECONDS)
                self._wake.clear()
                continue
            try:
                self._process(job)
            except Exception as exc:            # pragma: no cover - 兜底，不该走到
                # 编排里的每一步都已经各自兜住了。走到这里说明有没预料到的异常，
                # **绝不能让它掀掉 worker 线程**——那样剩下的周永远停在 pending。
                self._fail(job, f"未预期的错误：{exc.__class__.__name__}: {exc}")

    # ── 一条任务的完整编排 ──────────────────────────────────────

    def _process(self, job: LessonJob) -> None:
        if job.kind == COURSE_PLAN_KIND:
            self._generate_course_plan(job)
        else:
            self._generate_lesson(job)

    # ── 整门课规划 ──────────────────────────────────────────────

    def _generate_course_plan(self, job: LessonJob) -> None:
        # ★★ 规划**不可覆盖**，而且这道闸门必须在**花钱之前**。
        #
        # 幂等原本只写在路由里（`create_course_plan` 先查后排队），那是
        # **先查后做**——两个请求同时进来就都查不到、都排队，后跑完的那个
        # 把先写好的规划**覆盖掉**。真实事故：一次误发的入队请求（`kind`
        # 传成了 `course_plan`，走的是没有幂等检查的批量入队路由）把一份
        # 6 周的规划覆盖成了 1 周，于是 `total_weeks` 从 6 缩到 1 ——
        # 第 2 周此后**永远不进 `missing_weeks`**，老师看不出这门课缺了一周。
        #
        # 放在这里而不是只堵路由，是因为「入队」的路不止一条（批量入队、
        # 重试、将来的定时任务），而**写规划的路只有这一条**。
        # 代价是这类任务一定会 FAILED —— 这正是要的：它比静默覆盖好。
        if self._store.get_course_plan(job.course_id) is not None:
            self._fail(job, PLAN_EXISTS_REPLY)
            return

        total_weeks = job.week            # 见 `generate_course_plan` 的说明
        course = self._course_ref(job.course_id)
        course_name = course.name if course else job.course_id

        hits = self._search_or_fail(
            job, course_name, job.course_id,
            top_k=PLAN_HITS, max_per_doc=PLAN_MAX_PER_DOC,
        )
        if hits is None:            # 检索**出错**（≠ 没资料），原因已在 job.error 里
            return
        if not hits:
            self._fail(job, NO_MATERIAL_REPLY)
            return

        prompt = build_course_plan_prompt(course_name, total_weeks, hits)
        budget = _budget_for(job, COURSE_PLAN_MAX_TOKENS)
        text, report = self._call(job, prompt, budget, hits=hits)
        if text is None:
            return

        draft, err = self._parse(_CoursePlanDraft, text, job, prompt, budget, report)
        if draft is None:
            return

        plan = self._assemble_plan(job, draft, course, total_weeks)
        self._store.finish_course_plan_job(
            job.job_id, plan, total_weeks=total_weeks, redaction=report,
        )

    def _assemble_plan(
        self, job: LessonJob, draft: _CoursePlanDraft, course: Any, total_weeks: int,
    ) -> CoursePlan:
        """草稿 → `CoursePlan`。

        ★ **id 由我们按位置分配**（`O-1`… / `A-1`…），不让模型编。
        模型编的话，同一门课重跑一次 id 就全变了，而 `covered_outcome_ids`
        是覆盖折算里唯一的硬保证（id 对 id 可精确去重）——id 一变就失效。
        `_DraftAssessment.covers` 用序号而不是 id，正是因为这个。
        """
        outcomes: list[LearningOutcome] = [
            # ⚠️ `measurable` **从 `verb_level` 推**，不采信草稿里的字段
            #    （草稿压根没有这个字段，而契约上的默认值是 True——
            #    采信的话模型省略它就白过质量门）
            with_derived_measurability(LearningOutcome(
                outcome_id=f"O-{i}", statement=o.statement, verb_level=o.verb_level,
            ))
            for i, o in enumerate(draft.outcomes, start=1)
        ]
        by_index = {i: f"O-{i}" for i in range(1, len(outcomes) + 1)}
        assessments = self._assemble_assessments(draft, by_index)

        plan = CoursePlan(
            plan_id=self._store.plan_id_for(job.course_id),
            course=course,
            outcomes=outcomes,
            assessments=assessments,
            # 教学日历。`dict[int, str]`：重复周次时后写的赢——模型的日程表
            # 出现重复周次是个真实故障，但**不值得为它整份作废**，
            # `missing_weeks()` 会如实报出缺的周，老师看得见。
            schedule={e.week: e.topic for e in draft.schedule},
        )
        return plan.model_copy(update={"alignment": audit_alignment(
            plan.outcomes, plan.assessments,
        )})

    @staticmethod
    def _assemble_assessments(
        draft: _CoursePlanDraft, by_index: dict[int, str],
    ) -> list[AssessmentItem]:
        """考核项。`covers` 的**序号 → id** 在这里翻译。

        ⚠️ **越界的序号直接丢掉**，不要静默截断到有效范围——那会编出一个
        "覆盖了 O-3"的假象，而审计会据此判它对齐。

        丢掉之后的后果**取决于还剩下什么**，两种都要认：
        - 还剩合法序号 → 这项考核确实覆盖到了东西，**不是** orphan；
          真实的后果是"被越界序号冒充覆盖"的目标没人管，审计报 `outcome_not_assessed`
        - 一个合法的都不剩 → `covers_outcome_ids` 为空，审计报 `assessment_orphan`

        所以拿 `assessment_orphan` 当"越界序号被丢掉了"的证据是**不成立**的：
        只要模型除了越界序号之外还写对了一个，它就永远不出现。
        """
        items: list[AssessmentItem] = []
        n = max(1, len(draft.assessments))
        for i, a in enumerate(draft.assessments, start=1):
            covers = [by_index[k] for k in a.covers if k in by_index]
            items.append(AssessmentItem(
                item_id=f"A-{i}", kind=a.kind, description=a.name,
                # ⚠️ 权重是**我们**分的：PRD 只给了"考核项要有权重"，
                #    没给算法，而草稿里也没问模型要（问了他会编）。
                #    先平均分，老师在页面上改。这是**我们的定义**。
                weight=round(1.0 / n, 4),
                covers_outcome_ids=covers,
                level=a.level,
            ))
        return items

    # ── 逐周教案 ────────────────────────────────────────────────

    def _generate_lesson(self, job: LessonJob) -> None:
        plan = self._store.get_course_plan(job.course_id)
        if plan is None:
            # ★ 没有规划就**不生成**：逐周教案要依据规划里的周次与目标，
            #   凭空生成出来的东西和课程对不上，而且没法做覆盖折算。
            self._fail(job, NO_PLAN_REPLY)
            return

        course = plan.course
        week = job.week

        # ★★ 主题取不到就**不生成**（见 `NO_TOPIC_REPLY`）。
        #   `.strip()`：日历上填了一串空格也算没填——`or` 只挡得住空串，
        #   挡不住空白，而空白会让检索 query 变成「编译原理   」，照样花钱。
        topic = (plan.schedule.get(week) or "").strip()
        if not topic:
            self._fail(job, NO_TOPIC_REPLY.format(week=week))
            return

        total_weeks = self.total_weeks(job.course_id)

        # ★★ 覆盖**当场重算**——`LessonGenRequest.coverage` 那个字段传什么都不被采信。
        lessons = self._store.effective_lessons(job.course_id)
        cov = coverage_from_lessons(job.course_id, lessons)
        missing = _missing_weeks(lessons, total_weeks)

        # ★★ 池子取宽（和规划一样宽），再用**章节重排**收窄。
        #   反过来做——池子取 4 条、指望那 4 条里正好有当周章节——就是
        #   2026-10-03 第 7 周失败的原因（实测第 5 章的块排在第 5、第 7 名，
        #   差 0.009 被切掉）。见 `WEEK_SEARCH_HITS` 上面那段。
        hits = self._search_or_fail(
            job, f"{course.name} {topic}", job.course_id,
            top_k=WEEK_SEARCH_HITS, max_per_doc=WEEK_MAX_PER_DOC,
        )
        if hits is None:            # 检索**出错**（≠ 没资料），原因已在 job.error 里
            return
        if not hits:
            self._fail(job, NO_MATERIAL_REPLY)
            return
        # ⚠️ 判「没资料」必须在**重排之前**：重排只改顺序和条数，
        #    `hits` 非空就代表这门课有可检索的料。放到后面判的话，
        #    空列表经过重排还是空列表，结论一样但读起来像是重排造成的。
        hits = _select_week_hits(hits, topic)

        # ★★ 覆盖的**目标编号**要求一次交集：`cov.covered_outcome_ids` 是从
        #    **已生成的教案**里折出来的，而老师可能刚把某条目标从计划里删掉
        #    （本次新加的能力）——那些教案里还留着它的编号。
        #
        #    ⚠️ 不去改那些教案：`generated_json` 是不可变的（改了等于伪造历史），
        #    写 `edited_json` 又会把每一周都误标成"老师改过"。
        #    **计划是"哪些编号还有效"的唯一权威**，所以就在这一行求交集。
        #    不求的话，提示词里会列出一个**已经不存在的编号**，模型照着它
        #    去回避——回避一个不存在的目标。
        #    ⚠️ 覆盖进度条那个数**照旧不动**：那几周确实考过它，
        #    删掉计划里那条目标不等于那几周没教（见文档 §2.5）。
        live_outcome_ids = {o.outcome_id for o in plan.outcomes}
        prompt = build_lesson_prompt(
            course_name=course.name, week=week, topic=topic,
            outcomes=plan.outcomes,
            covered_points=sorted(cov.covered_points),
            covered_outcome_ids=sorted(
                i for i in cov.covered_outcome_ids if i in live_outcome_ids
            ),
            missing_weeks=missing, hits=hits,
        )
        budget = _budget_for(job, LESSON_MAX_TOKENS)
        # ★ 传的是**重排之后**的 `hits`——那才是真正进了提示词的那几条。
        #   传重排之前的池子的话，会指到一份提示词里根本没有的资料上。
        text, report = self._call(job, prompt, budget, hits=hits)
        if text is None:
            return

        draft, err = self._parse(_LessonDraft, text, job, prompt, budget, report)
        if draft is None:
            return

        self._store.finish_lesson_job(
            job.job_id, self._assemble_lesson(job, draft, plan, hits),
            redaction=report,
            # ★ 记下**这一次用的主题**，事后判"这一周过没过期"全靠它
            #   （见 `LessonRecord.source_topic`）。和教案行**同一个事务**——
            #   分开写的话会出现"教案是新的、主题记录是空的"，
            #   而那一周此后**永远判不出过期**，且不报错。
            source_topic=topic,
        )

    def _assemble_lesson(
        self, job: LessonJob, draft: _LessonDraft, plan: CoursePlan,
        hits: Sequence[SearchHit],
    ) -> LessonPlan:
        """草稿 → `LessonPlan`。**注入身份与出处**（草稿里没有这两样）。"""
        by_id = {o.outcome_id: o for o in plan.outcomes}
        # ⚠️ 模型回报了不存在的 id 就**丢掉**。保留的话，覆盖折算会把一个
        #    不存在的目标算成"已覆盖"，而 `LessonPlan.outcomes` 里会出现
        #    一条课程规划里没有的目标——审计对不上，且没人知道为什么。
        chosen = [by_id[oid] for oid in draft.covered_outcome_ids if oid in by_id]

        fields = {target: getattr(draft, source) for source, target in DRAFT_TO_PLAN.items()}
        fields["outcomes"] = chosen
        return LessonPlan(
            lesson_id=self._store.lesson_id_for(job.course_id, job.week),
            course_id=job.course_id,
            week=job.week,
            # ★★ 出处**在这里注入**——模型不可能知道 `doc_id`。
            #    没有这一段，`LessonPlan` 的校验器会直接拒绝构造，
            #    而那正是"接地"这条线在类型层的样子。
            citations=[h.to_citation() for h in hits],
            **fields,
        )

    # ── 检索 / 生成 / 解析 ──────────────────────────────────────

    def _search(
        self, query: str, course_id: str, *, top_k: int, max_per_doc: int,
    ) -> list[SearchHit]:
        """检索。**复用知识库的服务**，不直接碰 `VectorIndex`。

        ★★ `max_per_doc` **必须显式传**，不能用索引的默认值 2。
        真实事故（2026-10-03，盒子上）：课程「数据结构」只有**一份**资料
        （27 块），整门课规划连试 **8 次全失败**，每次都是一个云端调用，
        每次的错都是「资料里没有能支撑这一周教案的内容」。原因不在资料——
        在检索：`VectorIndex` 默认**同一份资料最多取 2 条**，而这是个
        **乘法因子**——只有一份资料时，**任何查询、任何 `top_k` 都只回 2 条**。
        模型于是拿着第 1 章的两块去排 16 周，如实说了「资料不足」。
        实测证据：`top_k=4` 与 `top_k=12` 回的是**同样那 2 条**。

        「同文档最多 2 条」对答疑是对的（不要同一段话的三个版本），
        对教案是错的：老师常常整门课只传一份教材，而那正是要读的那一份。
        """
        return list(self._get_kb().search(
            query, top_k=top_k, course_id=course_id, max_per_doc=max_per_doc,
        ))

    def _search_or_fail(
        self, job: LessonJob, query: str, course_id: str, *,
        top_k: int = WEEK_SEARCH_HITS, max_per_doc: int = WEEK_MAX_PER_DOC,
    ) -> list[SearchHit] | None:
        """检索；**出错**就把原因写进 `job.error` 并返回 `None`。

        返回 `None`（检索挂了）与返回 `[]`（检索没命中）是**两件事**，
        调用方都必须分别处理 —— 混成一句话的真实代价见 `SEARCH_FAILED_REPLY`。
        调用方拿到 `None` 时直接 `return`：`_fail` 已经把 job 了结了。

        ⚠️ 默认值是**逐周**那一档。两条路都在调用点显式传参，默认值只是
        防止将来有人加第三条路时不小心拿了个最窄的值。
        """
        try:
            return self._search(query, course_id, top_k=top_k, max_per_doc=max_per_doc)
        except Exception as exc:
            self._fail(
                job,
                SEARCH_FAILED_REPLY.format(
                    error=f"{exc.__class__.__name__}: {exc}",
                ),
            )
            return None

    def _call(
        self, job: LessonJob, prompt: str, budget: int, *,
        hits: Sequence[SearchHit] = (),
    ) -> tuple[str | None, Any]:
        """脱敏 → 生成。返回 `(文本, 脱敏报告)`；失败时**已经把 job 处理掉了**，
        返回 `(None, ...)` 让调用方直接 return。

        ★ 顺序不能反：**先拼好整份提示词，再脱敏**。早于拼接的话，
        后面加进去的资料片段就绕过了闸门（同 `edge/ingest.py` 的 `ask()`）。

        `hits` 只用来在**被拒绝上云**时指名是哪份资料（见 `_source_note`），
        不参与脱敏本身——闸门判的是拼好的整份提示词。
        """
        redacted = self._redact_prompt(prompt)
        if not redacted.report.passed:
            self._fail(
                job,
                # ⚠️ 这里原先是「（资料已被标记为不可外发，本次未上云）」——
                #   和 `refusal_reason` 里的「按规定不能发到云端」是同一句话
                #   说了两遍，而**该说的那句（是哪份资料）没说**。
                f"{redacted.report.refusal_reason}{_source_note(hits)}",
                redaction=redacted.report,
            )
            return None, redacted.report

        try:
            text = self._send(redacted, budget, timeout=LESSON_TIMEOUT)
        except LLMError as exc:
            self._fail(job, f"生成服务没能产出内容：{exc}", redaction=redacted.report)
            return None, redacted.report
        except TypeError as exc:
            # 注入的生成器签名不对（少了 `max_output_tokens`）。这条**不是
            # 老师的错**，但也不能吞掉——吞掉的话表现成"每次都生成失败"，
            # 而真因在测试替身上，根本查不到。
            self._fail(job, f"生成器调用失败：{exc}", redaction=redacted.report)
            return None, redacted.report

        return text, redacted.report

    # ── 闸门 / 上云 / 解码：三个与 job 无关的原语 ──────────────────
    #
    # ★★ 为什么单独抽出来：一键改写（`rewrite_outcome`）是**同步**的，
    #    手上没有 `LessonJob`，而 `_call` / `_parse` 每一条失败路径都要
    #    `self._fail(job, …)`（它写 `lesson_jobs` 并**按 `job.kind` 挑劝告语**）。
    #    造一个假 job 是行不通的——它只是"碰巧不报错"（`UPDATE … WHERE
    #    job_id = ?` 打 0 行是静默的）。
    #
    # ⚠️ 也**不能**让同步那条路自己调 `redact_for_cloud` / `to_cloud`：
    #    那等于在云端出口上开**第二个调用点**。本项目的规矩是"只有一个出口"，
    #    而第二个文本调用点正是闸门漂移的起点——以后有人在 `_call` 里加一道
    #    检查，不会想到同步那条路也要加。
    #
    # 所以：闸门、上云、解码各只有一个实现，两条路都走它。

    def _redact_prompt(self, prompt: str) -> Any:
        """过脱敏闸门的**唯一入口**。返回 `RedactedPayload`（含 `.report` 与 `.mapping`）。

        ★ 调用方**必须**先看 `payload.report.passed`：不通过就一个字都不许发出去。
        """
        return redact_for_cloud(str(prompt), self._policy, self._data_dir)

    def _send(self, redacted: Any, budget: int, *, timeout: float) -> str:
        """上云的**唯一出口**。返回**已还原占位符**的文本。

        ⚠️ `LLMError` 与 `TypeError` 都**原样抛出**，由调用方决定怎么归因——
        异步那条路要落 `job.error`，同步那条路要挑 HTTP 状态码。
        （`TypeError` 是注入的生成器签名不对，**不是老师的错**，
        所以同步那条路故意不接它，让它落成 500。）
        """
        # ★ 只发 `to_cloud()` 的返回值，不是整个对象——
        #   整个对象带着 mapping（占位符 → 原文），发出去就等于没脱敏。
        text = self._get_generator()(
            redacted.to_cloud(), max_output_tokens=budget, timeout=timeout,
        )
        # 答案回到盒子之后、给老师看之前**还原占位符**。
        # 没有这一步，教案里会带着 `<<SCHOOL_NAME_1>>`，脱敏就变成了信息丢失。
        # mapping 全程没有离开过本机。
        return Redactor.restore(text, redacted.mapping)

    def _decode(self, model: type, text: str, budget: int) -> Any:
        """单次抽取 + 校验。**不做重试**——重试是调用方的事。

        抛 `JsonExtractionError`（抽不出）或 pydantic 的 `ValidationError`（形状不对），
        两者都原样上抛，由调用方按自己的失败路径处理。
        """
        raw = extract_json(text, hit_cap=_near_cap(text, budget))
        return model.model_validate_json(raw)

    def _complete_json(
        self, model: type, prompt: str, budget: int, *, timeout: float, what: str,
    ) -> Any:
        """**同步、不带 job** 的一次「过闸门 → 上云 → 解码」，带一次重试。

        与 `_parse` 的差别只有失败路径：这里抛 `CloudCallError`（路由翻成
        HTTP 状态码），而 `_parse` 落 `job.error`。

        `what` = **这次发出去的是什么**（一句人话，只用于闸门拦下时的归因）。
        见 `_checked_redact`——这条不能省，省了归因就会指错方向。

        ⚠️ **三条纪律必须和 `_call`/`_parse` 保持一致**，不然两条路会漂开：
        ① 先过闸门再上云，闸门不过就**一个字都不发**；
        ② 重试也要**重新过一遍闸门**（不靠"追加的那段恰好干净"）；
        ③ 截断**不重试**——同样的提示词、同样的预算，再发一次大概率还是截断。
        """
        redacted = self._checked_redact(prompt, what=what)
        text = self._send_or_502(redacted, budget, timeout=timeout)
        # ⚠️ `_send` 里的 `TypeError`（注入的生成器签名不对）**故意不接**：
        #    那是我们自己的 bug，该落成 500，不该伪装成"这次改写失败了，重试吧"。

        err = ""
        for attempt in (1, 2):
            # ★ 模型回「资料不足」在这两条同步路上**都没有意义**——两条提示词
            #   都明确写了"手上这些就是全部依据"。真出现说明它没照做，如实报出来。
            #   ⚠️ 归因**不许**说成"这门课资料不够"：那会让老师跑去补一份
            #   本来不需要的资料，而真正的问题（模型没照提示词做）还在。
            #   这两条路**都没有检索**，压根就没有"资料"这个变量。
            if INSUFFICIENT_MARK in text:
                raise CloudCallError(
                    "model",
                    "模型回了「资料不足」，但这条提示词明确说了手上这些就是"
                    "全部依据。这是模型没照提示词做，不是资料真的不够——"
                    "重试一次通常就好。"
                    f"原始回复片段：{text[:200]!r}",
                )
            try:
                return self._decode(model, text, budget)
            except JsonExtractionError as exc:
                if exc.truncated:
                    raise CloudCallError(
                        "model",
                        f"模型回复被截断（预算 {budget} 不够）。原始错误：{exc}",
                    ) from exc
                err = str(exc)
            except ValidationError as exc:
                err = _brief(exc)

            if attempt == 2:
                raise CloudCallError(
                    "model",
                    f"模型两次都没有产出合法 JSON。最后一条原始回复片段："
                    f"{text[:300]!r}。校验错误：{err}",
                )
            text = self._send_or_502(
                self._checked_redact(
                    prompt + _JSON_RETRY_NOTE.format(error=err), what=what,
                ),
                budget, timeout=timeout,
            )

        raise AssertionError("循环内必返回")      # pragma: no cover

    def _checked_redact(self, prompt: str, *, what: str) -> Any:
        """过闸门，不通过就抛 `redaction`。**返回的 payload 才可以上云。**

        ## ★ 为什么不用 `report.refusal_reason`

        那句是给**检索类**调用写的：「这门课的检索资料里有『内部资料／请勿外传』
        这类标记……**把那份资料移出这门课**」。而**同步那两条路都没有检索**——
        提示词里只有课程名、一条目标（或这一周的教案 + 一页标题），触发词
        只可能来自老师自己填进去的那几句。照搬那句话会把老师指向一个不存在的
        动作（去知识库里翻一份并不存在的资料），而真正要改的那一句就在他眼前。

        ★ 这正是本模块一路在防的事：**归因指错方向比没有归因更费时间**
        （`SEARCH_FAILED_REPLY` 上面那段事故注释说的是同一件事）。
        所以这里自己拼，并让调用方把"发出去的是什么"传进来。
        """
        redacted = self._redact_prompt(prompt)
        if not redacted.report.passed:
            raise CloudCallError(
                "redaction",
                f"{what}里出现了「内部资料／请勿外传」这类标记，按规定不能发到"
                # ⚠️ 收尾**不说"改写"**：这条路现在也服务课件补内容，
                #    而"这次没有改写"在那条路上是句错话（老师是在补一页内容）。
                "云端，所以这一次没有发出去。⚠️ 这跟知识库里的资料**没关系**——"
                "是这句话本身踩到了触发词。把明显敏感的那几个字去掉再试一次，"
                "或者直接在框里自己写一句。",
            )
        return redacted

    def _send_or_502(self, redacted: Any, budget: int, *, timeout: float) -> str:
        """`_send` 的同步版：把 `LLMError` 翻成 `model`（路由 502）。"""
        try:
            return self._send(redacted, budget, timeout=timeout)
        except LLMError as exc:
            raise CloudCallError(
                "model", f"生成服务没能产出内容：{exc}",
            ) from exc

    def _parse(
        self, model: type, text: str, job: LessonJob, prompt: str, budget: int,
        report: Any,
    ) -> tuple[Any | None, str | None]:
        """抽取 + 校验。**闭合但非法时带校验错误重试一次**（见模块 docstring）。

        两种失败要分开处置：

        - `JsonExtractionError(truncated=True)` —— 被截断。**不重试**，
          只报"要加预算"：同样的提示词、同样的预算，重试一次大概率还是截断，
          白烧约 14 500 输入 token。
        - 其余（闭合但写坏了）—— **带上错误重试一次**。这是唯一值得多花一次
          调用的情形，也是实测里出现过的（模型少个逗号）。

        返回 `(草稿, 错误)`；失败时已经 `_fail` 过，调用方直接 return。
        """
        # ★ 拒答的话**按任务种类分开**：规划和逐周要老师做的事完全不同
        #   （一个去补整学期的材料，一个换本周主题）。见两个常数的注释。
        insufficient = _insufficient_reply(job)

        if INSUFFICIENT_MARK in text:
            # ★ 拒答判据：模型说了「资料不足」。教案的回复本该是 JSON，
            #   所以这里用 `in` 全文判就够了——出现这个标记就说明它在拒答。
            #   （答疑那边必须锚定开头，因为答案中间提到"资料里没写"
            #    是合理的局部说明，全文判会误伤。）
            self._fail(job, insufficient, redaction=report, raw=text)
            return None, insufficient

        err = ""
        for attempt in (1, 2):
            try:
                return self._decode(model, text, budget), None
            except JsonExtractionError as exc:
                if exc.truncated:
                    self._fail(
                        job,
                        f"模型回复被截断（预算 {budget} 不够）。"
                        f"★ 这一条要**加预算**，重试没有用。原始错误：{exc}",
                        redaction=report,
                    )
                    return None, str(exc)
                err = str(exc)
            except ValidationError as exc:
                err = _brief(exc)

            if attempt == 2:
                self._fail(
                    job,
                    f"模型两次都没有产出合法 JSON。最后一条原始回复片段："
                    f"{text[:300]!r}。校验错误：{err}",
                    redaction=report,
                )
                return None, err

            # ★ 唯一值得多花一次云端调用的重试：**带上解析错误**再问一遍。
            #   不带错误的话，模型只会把同样的东西再写一遍。
            # ⚠️ 这里**不传 `hits`**（拒绝上云时就报不出是哪份资料）。可以：
            #   能走到这一步说明**同一份提示词刚刚过过闸门**（不然第一次
            #   `_call` 就拒了），而重试只在我们自己的 `_JSON_RETRY_NOTE`
            #   后面追加一段——那段里没有任何触发词，所以这条拒绝走不到。
            text2, report = self._call(
                job, prompt + _JSON_RETRY_NOTE.format(error=err), budget,
            )
            if text2 is None:
                return None, None
            text = text2
            if INSUFFICIENT_MARK in text:
                self._fail(job, insufficient, redaction=report, raw=text)
                return None, insufficient
        return None, err                       # pragma: no cover - 循环内必返回

    # ── 失败 ────────────────────────────────────────────────────

    def _fail(
        self, job: LessonJob, error: str, *,
        redaction: Any = None, raw: str | None = None,
    ) -> None:
        """失败落库。**绝不构造 `LessonPlan`**（见模块 docstring）。

        ⚠️ **可恢复与永久要分开**：`attempts` 已经到顶就判死，
        否则退回队列再试——网关没起来、预算被推理烧光，判成永久失败的话
        老师得把 16 周重新点一遍。

        ★ 但"退回队列"本身不构成一次**有意义**的重试：`_wake.set()` 后 worker
        立刻重新认领，同一份提示词原样再发。所以**预算那类失败还得配上
        `_budget_for()` 把下一次的预算翻倍**——没有它，"可恢复"是假的。

        `raw` = **模型的原始回复**。凡是「模型主动拒答」的路径都要传它，见下。
        """
        # ★ 判可恢复**只看我们自己的话**，必须在拼进模型原话**之前**判。
        #   模型原话是自由文本，它万一提到「超时」「重试」这类词，
        #   `_retryable` 就会把一次**永久性拒答**误判成可重试——
        #   于是每次重试都拿到同一句拒答，白烧 `MAX_ATTEMPTS_JOBS` 次调用。
        retryable = _retryable(error)
        if raw:
            # ★★ 留着模型的原话，是**唯一**能回答「它为什么说资料不足」的东西。
            #   2026-10-03 事故：规划连失败 9 次，我们只看到自己拼的那句
            #   「模型说资料不够」，**模型自己的解释被丢掉了**——
            #   于是排查只能靠猜，最后靠通读提示词才找到真因（见
            #   `edge/prompt.py::_plan_output_rules`）。一行的事，别再丢。
            #   顺带满足用户的要求：失败面板要「看得到失败原因」。
            error = f"{error}\n\n模型原话：{raw.strip()[:300]}"

        if retryable and job.attempts < MAX_ATTEMPTS_JOBS:
            self._store.requeue_lesson_job(job.job_id, error)
            self._wake.set()
        else:
            self._store.fail_lesson_job(job.job_id, error, redaction=redaction)

    # ── 杂项 ────────────────────────────────────────────────────

    def _course_ref(self, course_id: str) -> Any:
        """从知识库的课程表里取 `CourseRef`。取不到就返回 `None`。

        ⚠️ `CourseRef` 和 `CourseRecord` **不是同一个模型**：前者带 `term`
        与学分学时，后者只有 `term_year/term_half`。`CourseRecord.to_ref()`
        负责这次换算——手抄字段的话，将来哪个字段改了名会**静默少一个值**。
        """
        try:
            for record in self._get_kb().list_courses():
                if record.course_id == course_id:
                    return record.to_ref()
        except Exception:
            pass
        return None



def _brief(exc: BaseException, limit: int = 400) -> str:
    """异常摘要。⚠️ **不带 traceback**——它会连同整个调用栈写进库和日志。"""
    return f"{exc.__class__.__name__}: {exc}"[:limit]


def _near_cap(text: str, budget: int) -> bool:
    """**猜**这次生成是不是顶到了 `max_output_tokens`。

    ⚠️ 这是个近似，不是判据。真正的信号是回包里的 `usage.output_tokens`，
    而 `edge/llm.py` 的 `generate()` 只返回正文、不返回 usage——所以这里
    只能按**正文字符数**推：中文大致 1 token ≈ 1.5 字符，取 0.8 倍做界。

    ★ 为什么宁可猜错：两种失败（截断 / 写坏了）的处置**是反的**，
    猜错的代价不对称。
    - 猜成"截断"（实际是写坏了）→ 少重试一次，只多一句"加预算"的提示
    - 猜成"写坏了"（实际是截断）→ **重试一次注定失败的云端调用**，
      白烧约 14 500 输入 token，而且第二次大概率还是截断

    所以这里**故意偏保守**（阈值取低），宁可少重试。
    """
    return len(str(text)) >= budget * 1.5 * 0.8


# 可恢复的失败特征。表里没有的**一律按永久失败处理**——
# 反过来（不可恢复的也重试）会让一条必定失败的任务把 worker 占住三轮，
# 而每一轮都是 16–52 秒的云端调用。
_RETRYABLE_MARKS = (
    # ★ 2026-09-28 盒子上实测后加的：模型的 JSON **不是每次都写得对**。
    #   同一个提示词，网关那边可能回一段坏 JSON（实测是少了个冒号，
    #   `Expecting ':' delimiter，位置 1151`），下一次就正常了。
    #   当天的原始数据：整门课规划前两次失败、**第三次成功**；
    #   第 1 周两次都写坏 → 判成永久失败 → 那一周在页面上就永远缺着，
    #   要老师手动重点一次。既然证据是「同一提示词换个时刻就能成」，
    #   它就该和「网关/超时」一样按可恢复处理（上限仍是
    #   `MAX_ATTEMPTS_JOBS=3` 轮，每轮内含一次带校验错误的重试）。
    #   代价要说清楚：最坏情况一周花 6 次云端调用。
    "两次都没有产出合法 JSON",
    "生成服务没能产出内容",
    "网关",
    "超时",
    "没有产出内容",
    "连不上",
)


def _retryable(error: str) -> bool:
    return any(mark in error for mark in _RETRYABLE_MARKS)


def _source_note(hits: Sequence[SearchHit]) -> str:
    """拒绝上云时告诉老师**是哪份资料**撞的。

    ★ 为什么非得指名：老师看到这条报错之后唯一要做的事就是**找到那份资料**
      （移出这门课／换成不带那行字的版本）。只说「资料里有内部标记」的话，
      他得自己去这门课的资料列表里一份份翻。
    ★ 说法和答疑那边对齐（`edge/ingest.py` 写的是 `（资料：《…》）`）——
      同一个闸门在两处说两种话，老师会以为是两个毛病。

    ⚠️ **两种说法是有意的**：定位到具体某几份就直说；定位不到就如实说
      "在其中一份里"，不能把整份清单讲成"就是这些撞的"。
      闸门拦的是**整份提示词**，而提示词里除了资料片段还有课程名、教学日历、
      已覆盖清单——标记有可能是从那些地方来的。
    """
    offenders = [h.doc_title for h in hits if has_unpublished_mark(h.chunk.text or "")]
    titles = list(dict.fromkeys(offenders or [h.doc_title for h in hits]))
    if not titles:
        return ""
    lead = "撞的是这些资料" if offenders else "这次用到的资料（标记在其中一份里）"
    return "（" + lead + "：" + "、".join(f"《{t}》" for t in titles) + "）"


def _budget_for(job: LessonJob, base: int) -> int:
    """这一**次**尝试给多少生成预算。★ 重试时**翻倍**。

    ★★ 不翻的话，三次重试是**三次一模一样的事**：`_fail()` 把任务退回队列、
    `self._wake.set()` 让 worker **立刻**重新认领（没有退避、没有间隔），
    接着同一份提示词、**同一个预算**再发一次。于是只要失败原因跟预算有关，
    重试就**永远不可能**成功——不是概率低，是没有那条路。

    这不是假设。2026-10-03 数据结构（14 周）在盒子上连挂 3 次，老师看到的
    原话是「等了几次都失败」；第二天用真提示词量出来：预算 6000 → `output_tokens`
    **正好 6000 顶格**、正文变成 agent 兜底话术；预算 12000 → 通过，只用了 2321。
    也就是说那 3 次重试是纯粹白烧的（每次还多带约 14 500 输入 token）。

    ⚠️ 只翻**一倍**，不随尝试次数继续涨。实测 12000 已经是很宽的余量
      （同提示词只用了 2321）；而 `max_output_tokens` 要得太大（几万）
      有被网关侧直接拒掉的风险，那会**变成另一种失败**，反而更难查。

    `attempts` 在**认领时**就 +1（见 `Store.claim_next_lesson_job` 的注释，
    这样进程被 SIGKILL 也不会永远重试），所以第一次跑时它是 1。
    """
    return base if job.attempts <= 1 else base * 2
