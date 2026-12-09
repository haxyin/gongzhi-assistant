"""教案服务接口。

**应用层只能通过 `get_lesson_service()` 拿接口，不允许直接 import `edge.*`。**
形状严格照搬 `kb_service.py`（它自己照搬的 `qa_service.py`）。

---
## ★ 教案服务**复用知识库的检索**，这是刻意的

`edge/lesson.py` 里检索走的是 `get_kb_service().search()`，不是自己去读向量表。
两个理由：

1. **「共用底座」落到实处**——教案的价值就在于它是就着老师自己的资料生成的，
   另起一套索引就等于把这个前提丢了
2. **避免两份索引缓存**——那份矩阵在盒子上是 205MB，两份就是 410MB，
   而盒子只有 8GB 内存

直接后果：**知识库不可用则教案也不可用**。降级时如实转述 `reason`，
不要让老师看到「教案后端不可用」然后自己去猜是不是要重传资料。

---
## ★ 为什么这里必须靠 `ImportError` 兜底

同 `kb_service.py`：`edge/*` 依赖 numpy / onnxruntime / Pillow，开发机上
**刻意不装**，所以内部 try-import 具体实现，`ImportError` 就退回
`UnavailableLessonService`。**任何没有模型栈的机器上应用照常起**。

⚠️ `LessonStudio` 的构造比 `KnowledgeBase` 更容易出岔子——它还要起线程。
所以构造异常的兜底**一层都不能省**，写在 `_build()` 里。
"""

from __future__ import annotations

import threading
from typing import Protocol, Sequence, runtime_checkable

from contracts.lesson import (
    AssessmentWeightsApplied,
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
    VerbLevel,
)


@runtime_checkable
class LessonService(Protocol):
    """教案服务协议。整门课规划 / 逐周生成 / 编辑 / 导出都走这里。"""

    name: str

    def capabilities(self) -> set[str]:
        """能力声明，如 {"course_plan", "lesson", "edit", "export"}。"""

    def is_available(self) -> bool:
        """模型栈与数据目录是否就绪。"""

    # ── 整门课规划 ──────────────────────────────────────────

    def get_course_plan(self, course_id: str) -> CoursePlan | None:
        """当前规划。没生成过就是 `None`。

        ⚠️ 返回的对象里 `coverage` 是**读取时算出来的**，`lessons` 同理。
        库里只存规划本身——把折算结果一起持久化就等于请回了
        「第二个真相来源」（见 `contracts/lesson.py` 的 `CoverageState`）。
        """

    def generate_course_plan(self, course_id: str, total_weeks: int = 16) -> str:
        """排一个整门课规划的任务，返回 `job_id`。

        ★ **异步**：一次云端调用实测 16–52 秒，同步接口在浏览器里必然超时。
        """

    def delete_course_plan(self, course_id: str) -> tuple[bool, int, int]:
        """删掉整门课规划，**连同它的逐周教案与任务记录**。

        返回 `(删掉规划了吗, 删掉的教案周数, 删掉的任务条数)`。

        ★ 这是"我要把整门课重排一遍"的唯一正路。规划不删就生成不了新的
        （见 `edge/lesson.py` 的 `PLAN_EXISTS_REPLY`），而在这次改动之前
        **页面上根本没有这个入口**——提示语让老师"先删掉现有规划"，
        而那个动作不存在。

        ⚠️ **没有"只删规划、留着教案"的选项**，理由见 `edge/store.py` 的
        `delete_course_plan`：留着会让逐周提示词里出现新规划里不存在的
        `outcome_id`，且不报错。
        """

    def course_schedule(self, course_id: str) -> dict[int, str]:
        """教学日历本身（`week -> 主题`）。没有规划就是空字典。

        ★ 单独一个口子：接口层算「哪几周需要重新生成」只要日历，
        而 `get_course_plan()` 会顺带折叠全部教案并把 `coverage` 也算出来。
        """
        return {}

    def update_course_plan(
        self, course_id: str, *,
        schedule: dict[int, str] | None = None,
        total_weeks: int | None = None,
        drop_lessons: bool = False,
    ) -> tuple[int, int, int, list[int]] | None:
        """老师改教学日历：改周数、改某些周的主题。

        返回 `(改完的周数, 删掉的教案周数, 删掉的任务条数, 删掉的周次列表)`，
        没有规划时 `None`（路由据此回 404）。

        ★★ **改小周数会牵动已有教案**，所以这里有一条"先问再删"的纪律：

        - 有教案会掉到新课表外面、而 `drop_lessons=False` →
          **抛 `contracts.lesson.PlanEditConflict`**（带周次列表），路由转 409。
          抛之前**一行都不许删**——先删后问的话，老师看到的是
          「报错了，但第 13–16 周已经没了」。
        - `drop_lessons=True` 才真的连教案**和它们的任务**一起删。
          任务不删的话，一条正在跑的「第 14 周」跑完会写进一个
          **已经不存在的周**，而且写入是成功的、不报错。

        ⚠️ `schedule` 是**局部合并**，不是整体替换——一个只带第 5 周的请求
        不该把其余几周的主题抹掉（那种破坏不报错）。
        ⚠️ 老师改的那一版进 `edited_json`，模型原来排的那一版**一个字节不动**。
        """

    # ── 学习目标一键改写 ────────────────────────────────────

    def rewrite_outcome(self, course_id: str, outcome_id: str) -> OutcomeRewrite | None:
        """把**一条**学习目标改写成能出题考的说法。**同步**，不落库。

        没有规划、或没有这个 `outcome_id` → `None`（路由 404）。

        ★ 与上面那些生成接口不同，这条**故意是同步的**：提示词不带资料片段，
        3–10 秒返回，老师就盯着对比框等（理由写在 `edge/lesson.py`）。
        ⚠️ 失败抛 `contracts.lesson.CloudCallError`，`kind` 决定状态码。
        """

    def update_course_plan_outcome(
        self, course_id: str, outcome_id: str, *,
        statement: str, verb_level: VerbLevel, base_statement: str | None = None,
    ) -> OutcomeRewriteApplied | None:
        """把改写后的目标写进计划，**并重算对齐审计**。

        没有规划 / 没有这个 `outcome_id` → `None`（路由 404）。

        - `base_statement` 与库里现在那句不一致 → 抛 `stale`（路由 409）
        - `verb_level` 低于可测量下限 → 抛 `unmeasurable`（路由 422）

        ★ 返回的 `alignment` 是**重算后**的：目标一改，原先存着的那份审计
        就过期了（它记的是旧措辞下的结论）。路由把它一起回给前端，
        面板不用再拉一次。
        ⚠️ `outcome_id` **保持不变**——`covers_outcome_ids` 指着它。
        """

    # ── 老师直接改计划：加/删目标、改考核权重 ────────────────

    def add_course_plan_outcome(
        self, course_id: str, *, statement: str, verb_level: VerbLevel,
    ) -> OutcomeAdded | None:
        """往计划里**加一条**学习目标。没有规划 → `None`（路由 404）。

        ★ 允许加一条**不可测量**的（`verb_level` 低于 `apply`）：
        和提交改写那条路**故意不同**（那里是 422），因为这里是老师自己加的，
        他可能先占个位、回头再改说法。提醒交给橙色标签，不拦。

        ★ 新编号由存储层分配：`max(现存编号) + 1`，且**不低于教案历史上
        用过的号**——捡回一个删掉的号会让新目标被算成"已经讲过"。
        ⚠️ 返回的 `alignment` 是**重算后**的（新目标必然没人考）。
        """

    def delete_course_plan_outcome(
        self, course_id: str, outcome_id: str,
    ) -> OutcomeDeleted | None:
        """删掉一条学习目标。没有规划 / 没有这个 id → `None`（路由 404）。

        ⚠️ 引用过它的考核项**不改**，只在 `orphaned_assessments` 里**报出来**
        （页面上没有编辑那些引用的入口，清了就等于永远删不掉这条目标）。
        ⚠️ 已生成教案里那份 `outcomes` 拷贝也不动——那是历史。
        """

    def update_course_plan_weights(
        self, course_id: str, weights: dict[str, float],
    ) -> AssessmentWeightsApplied | None:
        """改考核项权重（只传要改的那些）。没有规划 → `None`（路由 404）。

        有编号不认识 → 抛 `UnknownAssessmentItems`（路由 409）。
        ★ 不重算审计、不校验合计、**不归一化**——合计不是 1 也照样存。
        """

    # ── 课件大纲：让 AI 给一页补内容 ────────────────────────

    def draft_slide(
        self, course_id: str, week: int, *,
        page: int, title: str,
        bullets: Sequence[str] | None = None, notes: str | None = None,
    ) -> SlideDraft | None:
        """按**这一周的教案**给课件大纲第 `page` 页起草要点与备注。

        没有规划 / 这一周还没有教案 → `None`（路由 404）。
        脱敏闸门拦下 / 模型没产出可用的东西 → 抛 `CloudCallError`（422 / 502）。

        ★ **同步**（房规的第三条书面例外）：不检索、提示词不到一千字、几秒。

        ★★ **草稿不落库**：写进表单字段，老师核对后走现有的整对象 `PUT`。
        所以这条路**不需要**任何新的写入路径，存储层零改动。

        ⚠️ **只读**「这一周 + 计划」：调用方只要拦**计划任务**和**这一周自己的
        教案任务**，别的周在跑不该拦（见 `_refuse_if_busy` 的 `weeks`）。
        """
        ...

    # ── 逐周教案 ────────────────────────────────────────────

    def list_lessons(self, course_id: str) -> list[LessonRecord]:
        """全部教案记录（含生成版与编辑版），按周次排序。"""

    def get_lesson(self, course_id: str, week: int) -> LessonRecord | None:
        """一周的教案记录。"""

    def enqueue_weeks(
        self, course_id: str, weeks: list[int], kind: str = "lesson"
    ) -> list[str]:
        """把若干周**一次**排进队列，返回新建的 `job_id` 列表。

        ★★ **全成或全不成**——见 `edge/store.py` 的 `enqueue_lesson_jobs`：
        半途而入的批量会产生「1–7 周有、8–16 周永远没有」的课程，且哪儿都不报错。
        ⚠️ 已经在排队的周会被**忽略**（不是报错）：老师连点两次不该炸。
        """

    def edit_lesson(self, course_id: str, week: int, plan: LessonPlan) -> bool:
        """记录老师改过的那一版。

        ⚠️ **只写编辑版**，生成版一个字节都不动——「人工修改率」是两者比出来的
        （见 `contracts/lesson.py` 的 `LessonRecord`）。
        """

    def delete_lesson(self, course_id: str, week: int) -> bool:
        """删掉一周。覆盖折算会**自然**少掉它的知识点。"""

    # ── 导出 ────────────────────────────────────────────────

    def export_formats(self) -> list[str]:
        """支持的导出格式。前端的下载下拉用它，**不要在页面里写死**。"""

    def export_lesson(
        self, course_id: str, week: int, fmt: str
    ) -> tuple[bytes, str, str] | None:
        """渲染一周的教案。返回 `(数据, media_type, 文件名)`；没有这一周就是 `None`。

        ★ 返回**字节**而不是写文件（见 `edge/export.py`）：落盘会被
        `store.sweep_orphan_files()` 在重启后静默删掉。

        ★ 导的是**生效版本**（`edited` 优先）——老师改完导出，拿到的必须是他改过的那版。

        三种失败要分得开，路由层据此回不同的状态码：
        - 格式不认识 → `ValueError`
        - 这一周没有教案 → 返回 `None`
        - **渲染库没装** → `ImportError` 往上抛（回 503，不是 500）
        """

    def total_weeks(self, course_id: str, default: int = 16) -> int:
        """这门课规划了几周。没规划过就是 `default`。

        ⚠️ 路由层**必须**经它拿周数，不能自己写死 16：
        规划的周数由老师在生成时定的，写死会让 12 周的课报出 4 个不存在的缺口。
        """

    # ── 质量门与覆盖 ────────────────────────────────────────

    def coverage(self, course_id: str) -> CoverageState:
        """已覆盖集合。**每次都重算**，不读缓存、不采信调用方传的值。

        ⚠️ 权威来源只有 `coverage_from_lessons(所有已存在的教案)`，
        取**生效版本**（编辑版优先）。增量回写在重生成/删除时会留下幽灵。
        """

    def missing_weeks(self, course_id: str, total_weeks: int) -> list[int]:
        """到 `total_weeks` 为止**没有教案**的周。

        ★ 必须报出来：第 4 周永久失败后第 5 周仍会生成（这是对的，
        一个坏周不该卡死 12 周），但老师必须知道第 4 周是空的。
        """

    # ── 任务 ────────────────────────────────────────────────

    def list_jobs(self, course_id: str | None = None) -> list[LessonJob]:
        """任务列表。前端的周次表按它显示状态。"""

    def get_job(self, job_id: str) -> LessonJob | None:
        """单条任务。前端轮询用它。"""

    def count_pending(self, course_id: str | None = None) -> int:
        """还没跑完的任务数（pending + running）。前端的进度条用它。"""

    # ── 生命周期 ────────────────────────────────────────────

    def start(self) -> None:
        """启动后台生成 worker。**幂等**，可以重复调。"""

    def stop(self) -> None:
        """停 worker。给 FastAPI 的 lifespan 用。

        ⚠️ 它有**停止预算**：`app.py` 的注释写明 systemd 的 `TimeoutStopSec`
        必须大于这个预算，否则进程会在写库写一半时被 SIGKILL。
        """


class UnavailableLessonService:
    """没有模型栈（或知识库不可用）时的占位实现。

    沿用 `UnavailableKBService` 的模式：**读接口安静地返回空**
    （页面要能正常渲染），**写/查接口显式报错**。

    `reason` 是**给老师看的**，而且这里尤其重要：教案依赖知识库，
    常见的原因是「这门课还没传资料」而不是「教案后端坏了」。
    只说「不可用」，排查的人只能上盒子猜。
    """

    name = "unavailable"

    def __init__(self, reason: str = "") -> None:
        self.reason = reason or "这台机器上没有可用的教案后端。"

    def capabilities(self) -> set[str]:
        return set()

    def is_available(self) -> bool:
        return False

    def get_course_plan(self, course_id: str) -> CoursePlan | None:
        return None

    def course_schedule(self, course_id: str) -> dict[int, str]:
        # 读接口安静地返回空（同 `get_course_plan`）：页面要能渲染出来，
        # 只是日历是空的。抛异常的话周次表整个白屏，而「后端不可用」
        # 在 `/status` 上已经说过了。
        return {}

    def list_lessons(self, course_id: str) -> list[LessonRecord]:
        return []

    def get_lesson(self, course_id: str, week: int) -> LessonRecord | None:
        return None

    def list_jobs(self, course_id: str | None = None) -> list[LessonJob]:
        return []

    def get_job(self, job_id: str) -> LessonJob | None:
        return None

    def count_pending(self, course_id: str | None = None) -> int:
        # 0 而不是抛异常：不可用时「排了 0 个」是**真的**（同 `count_outstanding`）。
        # 抛出去会让前端在「后端不可用」之外多出一条看起来像排队满了的提示。
        return 0

    def coverage(self, course_id: str) -> CoverageState:
        return CoverageState(course_id=course_id)

    def missing_weeks(self, course_id: str, total_weeks: int) -> list[int]:
        # 没生成过 → **每一周都缺**。返回 `[]` 会撒谎说"都齐了"。
        return list(range(1, total_weeks + 1))

    def total_weeks(self, course_id: str, default: int = 16) -> int:
        return default

    # ★ 可用的格式照列——导出本身失败（渲染库没装）由 `export_lesson` 抛
    #   `ImportError` 如实报出来。这里回空列表的话，前端连下拉框都渲染不出来，
    #   老师只会以为是页面坏了。
    def export_formats(self) -> list[str]:
        return ["markdown", "docx", "pptx"]

    def export_lesson(self, course_id, week, fmt):
        self._unavailable()

    def start(self) -> None:
        return None

    def stop(self) -> None:
        return None

    def _unavailable(self) -> None:
        # 带上 `reason`——构造失败的原因（缺依赖 / 知识库没起 / 数据目录建不出来）
        # 比一句笼统的「尚未就绪」有用得多
        raise NotImplementedError(f"教案功能尚未就绪：{self.reason}")

    # 下面这些改状态，不可用时必须显式报错
    def generate_course_plan(self, course_id: str, total_weeks: int = 16) -> str:
        self._unavailable()

    def delete_course_plan(self, course_id: str) -> tuple[bool, int, int]:
        self._unavailable()

    def update_course_plan(
        self, course_id: str, *,
        schedule: dict[int, str] | None = None,
        total_weeks: int | None = None,
        drop_lessons: bool = False,
    ) -> tuple[int, int, int, list[int]] | None:
        self._unavailable()

    # ── 学习目标一键改写 ────────────────────────────────────
    #
    # ★ 两个都走 `_unavailable()`，**不返回保底值**：
    #   预览要花一次云端调用，降级状态下根本没有模型可控；
    #   提交要写库，而"回了个成功、其实没写"是最坏的一种谎。
    #   前端靠 `capabilities()` 里没有 `rewrite` 提前把按钮藏掉——
    #   所以这里的 `capabilities()` 也**不该**报 `rewrite`（见上）。

    def rewrite_outcome(self, course_id: str, outcome_id: str) -> OutcomeRewrite | None:
        self._unavailable()

    def update_course_plan_outcome(
        self, course_id: str, outcome_id: str, *,
        statement: str, verb_level: VerbLevel, base_statement: str | None = None,
    ) -> OutcomeRewriteApplied | None:
        self._unavailable()

    # ── 加/删学习目标、改考核权重 ───────────────────────────
    #
    # ★ 三个都是**写库**，所以照上面的规矩走 `_unavailable()`，
    #   **绝不返回保底值**：一个"回了个成功、其实没写"的 200 是最坏的一种谎
    #   （老师以为目标加上了，刷新一看没有）。
    #   前端靠 `capabilities()` 里没有 `plan_edit` 提前把这些按钮藏掉——
    #   所以这里的 `capabilities()` 也**不该**报 `plan_edit`（见上）。

    def add_course_plan_outcome(
        self, course_id: str, *, statement: str, verb_level: VerbLevel,
    ) -> OutcomeAdded | None:
        self._unavailable()

    def delete_course_plan_outcome(
        self, course_id: str, outcome_id: str,
    ) -> OutcomeDeleted | None:
        self._unavailable()

    def update_course_plan_weights(
        self, course_id: str, weights: dict[str, float],
    ) -> AssessmentWeightsApplied | None:
        self._unavailable()

    # ── 给一页课件补内容 ────────────────────────────────────
    #
    # ★ 它**不写库**（草稿只回给前端），但它要花一次云端调用，
    #   降级状态下没有模型可控 → 照上面的规矩走 `_unavailable()`，
    #   **绝不返回保底值**：凭空造一份要点回给老师，比直接报错糟得多。
    #   前端靠 `capabilities()` 里没有 `slide_draft` 把按钮藏掉——
    #   所以这里的 `capabilities()` 也**不该**报 `slide_draft`（见上）。

    def draft_slide(
        self, course_id: str, week: int, *,
        page: int, title: str,
        bullets: Sequence[str] | None = None, notes: str | None = None,
    ) -> SlideDraft | None:
        self._unavailable()

    def enqueue_weeks(self, course_id, weeks, kind="lesson") -> list[str]:
        self._unavailable()

    def edit_lesson(self, course_id: str, week: int, plan: LessonPlan) -> bool:
        self._unavailable()

    def delete_lesson(self, course_id: str, week: int) -> bool:
        self._unavailable()


_service: LessonService | None = None
_service_lock = threading.Lock()


def _build() -> LessonService:
    """构造真实实现。**这里是全项目唯一允许知道 `edge.lesson` 存在的地方**（之一）。

    延迟到第一次调用才构造，不在 import 时构造——构造会起线程、建目录，
    那是 import 的副作用，不该发生在一个「只是被 import 到」的模块上。

    ⚠️ **两件事都必须先做，顺序不能反：**

    1. **先问知识库**。教案复用知识库的检索（见模块 docstring），
       知识库不可用的话，教案服务构造出来也是个空壳——不如直接降级，
       并把**知识库那边的 `reason` 原样转述**给老师。
    2. **再 try-import `edge.lesson`**。

    ⚠️ **两层兜底，都不能省**（同 `kb_service._build`）：

    - `ImportError` —— `edge/` 整个没部署，或它依赖的某个模块不在
    - 构造抛异常 —— 数据目录建不出来、端口/线程起不来、库文件权限不对

    第二层尤其重要：`LessonStudio()` 会起线程。如果它抛出去，**整个应用都起不来**——
    教案的问题让老师的概览页也打不开。宁可降级成「不可用 + 原因」，也不能让首页 500。
    """
    from .kb_service import get_kb_service

    kb = get_kb_service()
    if not kb.is_available():
        # ★ 原样转述知识库的理由。改写成「教案后端不可用」的话，
        #   老师会以为是教案坏了，而真因可能是这门课还没传资料。
        reason = getattr(kb, "reason", "") or "知识库不可用。"
        return UnavailableLessonService(f"教案依赖知识库，而{reason}")

    try:
        from edge.lesson import LessonStudio
    except ImportError as exc:
        # ⚠️ 把**缺的是哪个模块**写进 reason：不然 `edge/lesson.py` 里
        # 一个拼错的 import 会被当成「没装依赖」，变成一条查不出来的暗病。
        return UnavailableLessonService(
            f"教案后端不可用：导入 edge.lesson 失败（缺 {exc.name or '未知模块'}）。"
            '在盒子上装：venv/bin/pip install -e ".[local]"'
        )
    try:
        # ★★ `kb=kb` **不能省**：不传的话 `LessonStudio` 会自己 new 一个
        #    `KnowledgeBase`，于是同一个进程里有**两份索引缓存**，而缓存的
        #    失效判据 `Store.version` 是个**纯内存计数器**——教案那份永远
        #    不会被入库 worker bump，于是它**这辈子不重载**。真实事故
        #    （2026-09-28，盒子上实测）：上传 3 份资料后生成规划，教案侧
        #    检索不到任何块，job 在 83 毫秒内失败、连云端调用都没发出去，
        #    而错误信息还说「知识库里还没有可检索的资料」——把排查方向
        #    指向了老师。反过来看更糟：**老师删掉的资料仍会被检索到并
        #    引用进教案**。详见 `edge/lesson.py` 的 `_get_kb`。
        return LessonStudio(kb=kb)
    except Exception as exc:
        return UnavailableLessonService(
            f"教案初始化失败：{exc.__class__.__name__}: {exc}"
        )


def get_lesson_service() -> LessonService:
    """应用层获取教案服务的唯一入口。

    构造失败时返回 `UnavailableLessonService`，**不抛异常**——
    应用要能起来，只是教案显示为不可用。
    """
    global _service
    if _service is None:
        with _service_lock:
            if _service is None:
                _service = _build()
    return _service


def set_lesson_service(service: LessonService | None) -> None:
    """替换服务实例。测试注入假实现、以及将来手工装配时用。

    传 `None` 会把单例清掉，下次 `get_lesson_service()` 重新构造。
    """
    global _service
    with _service_lock:
        _service = service
