"""知识库的数据契约 —— 上传、切块、检索、引用。

这是三个模块共用的一块底座：教案要引教材、批改要对答案、评级要核平时分，
**都从这里取资料**。所以契约先定死，实现可以换。

设计上有三件事是刻意的：

1. **`Chunk` 自带 `doc_id` / `page` / `locator`。** 不是冗余——`QACitation`
   要求答案能指回教材的具体位置，检索层如果拿不到这些字段，两道闸门里的
   引用这一道就永远填不满。往后再加列意味着全部重新入库。
2. **`chapter` / `term` 挂在 `Chunk` 上，不挂在 `SourceDoc` 上。**
   `SourceDoc` 没有这两个字段（见 `contracts/common.py`），而 PRD 6.5 要求
   课程元数据可检索。文档级填不了的东西，切块级可以（按页/按章节推断），
   而且粒度更细反而更有用。
3. **`SearchHit.doc_title` 是搜索层 join 出来的**，不是 `Chunk` 的属性。
   但引用必须有标题，所以它必须随命中一起带出来，不能让调用方自己再去查。
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import PurePosixPath

from pydantic import BaseModel, Field

from ._compat import StrEnum
from .common import CourseRef, SourceDoc, Term
from .homework import QACitation


class DocKind(StrEnum):
    """资料类型。取值与 `SourceDoc.kind` 的自由形式约定对齐。

    `SourceDoc.kind` 是 `str` 而不是枚举，所以这里的每个值都必须能直接
    塞进那个字段。`OTHER` 是兜底——老师上传什么都有，不能因为扩展名不认识就拒收。
    """

    TEXTBOOK = "textbook"
    LECTURE_NOTE = "lecture_note"
    SYLLABUS = "syllabus"
    PAST_LESSON_PLAN = "past_lesson_plan"
    SLIDE = "slide"
    PAST_EXAM = "past_exam"
    IMAGE = "image"
    OTHER = "other"


class IngestState(StrEnum):
    """入库流水线的状态。

    比 `JobState` 细：老师要看的是「卡在哪一步」，
    只给一个 `running` 无法回答「是不是 OCR 卡住了」。
    """

    PENDING = "pending"        # 已落盘，排队等 worker
    PARSING = "parsing"        # 抽文本 / OCR 中
    EMBEDDING = "embedding"    # 切块 + 向量化中
    READY = "ready"            # 可检索
    FAILED = "failed"          # 永久失败，重试也不会好（解析失败等）


#: 入库状态的中文说法。老师看不懂 `embedding`，而 409 文案和侧边栏的
#: 「任务队列」面板都要让他知道去找哪个词。
#:
#: ★ 只列**在飞的三种**（`ready`/`failed` 不会出现在这两处：409 只报在跑的，
#:   面板也只显示在跑的）。取值方一律用 `.get(state, state.value)` 兜底，
#:   将来加了状态会退化成英文原文，而不是 KeyError。
#:
#: ⚠️ 前端 `Knowledge.tsx` 里有一份**同义但独立**的文案（`STATE` 表）。
#:    那份**照旧不共享**——跨语言没法共享，而说错了只是措辞难看，不会算错。
#:    这里共享的是 **Python 侧**：`web/backend/kb.py` 与 `web/backend/tasks.py`
#:    过去各写一份，2026-10-06 收拢到这一处（同 `COURSE_PLAN_KIND` 的理由）。
INGEST_STATE_CN: dict[IngestState, str] = {
    IngestState.PENDING: "排队中",
    IngestState.PARSING: "解析中",
    IngestState.EMBEDDING: "向量化中",
}


class CourseRecord(BaseModel):
    """课程注册表的一行。

    ★ 这是本项目**第一份持久化数据**。在此之前 `course_id` 只出现在契约定义里，
    没有任何地方能查到一门课——而上传资料、答疑、备课都需要它。
    """

    course_id: str
    name: str
    code: str | None = None         # 教务系统课程号
    term_year: int
    term_half: int = Field(ge=1, le=2)
    created_at: datetime

    def to_ref(self) -> CourseRef:
        """转成 `CourseRef`——答疑、备课那边认的就是这个形状。"""
        return CourseRef(
            course_id=self.course_id,
            name=self.name,
            code=self.code,
            term=Term(year=self.term_year, half=self.term_half),
        )


class KBDocument(BaseModel):
    """知识库里的一份资料 = 原始文档 + 入库进度。

    包住 `SourceDoc` 而不是复制它的字段：`SourceDoc` 是三个模块共用的契约，
    在这里再抄一遍迟早会出现两份定义打架。
    """

    doc: SourceDoc
    state: IngestState = IngestState.PENDING
    progress: float = Field(default=0.0, ge=0.0, le=1.0)
    error: str | None = None
    # ★ 解析阶段要如实告诉老师的事，**不是错误**：
    # 「这份是扫描件，走了 OCR 识别」「共 380 页，本版只解析了前 60 页」。
    # 静默截断比解析失败更糟——老师会以为整本书都能搜到，
    # 然后发现检索永远只覆盖前三章。和 `error` 分开是刻意的：
    # 状态是 READY 的文档带着一个非空的 `error` 会让界面前后矛盾。
    note: str | None = None
    chunk_count: int = 0
    # 重试次数。★ 没有它就是一个崩溃循环：
    # 一份让解析器段错误的文档会让进程被 systemd 重启、重新排队、再次段错误，
    # 无限循环。`attempts` 到上限就判 failed，这是打破循环的唯一手段。
    attempts: int = 0


class Chunk(BaseModel):
    """一个可检索的文本块。

    `chunk_id` 取 `{doc_id}:{ordinal}` 这种**确定性**构造，而不是随机 uuid——
    同一份文档重新入库时 id 不变，重跑就是幂等的（见 `edge/store.py`）。
    """

    chunk_id: str
    doc_id: str
    course_id: str
    ordinal: int = Field(ge=0)          # 在文档内的序号，从 0 开始
    text: str
    locator: str                        # 人看的定位串，如「第 3 章 · 第 12 页」
    page: int | None = None             # PDF/图片有意义；纯文本文档为 None
    char_len: int = 0
    chapter: str | None = None          # ★ SourceDoc 上没有，PRD 6.5 要求
    term: str | None = None             # 同上

    def model_post_init(self, _ctx: object) -> None:
        if not self.char_len:
            self.char_len = len(self.text)


class SearchHit(BaseModel):
    """一条检索命中。

    `doc_title` 由搜索层 join `documents` 表带出来——引用必须有标题，
    而标题不在 `Chunk` 上（见模块 docstring）。
    """

    chunk: Chunk
    score: float = Field(ge=-1.0, le=1.0)   # 余弦相似度，向量已 L2 归一化
    doc_title: str = ""

    def to_citation(self) -> QACitation:
        """转成 `QACitation`——答疑引用溯源要求的形状。

        没有这一步，`QAAnswer` 的 `answered=True 必须有 citations` 那道闸门
        就只能靠调用方手工拼，迟早有人拼漏。
        """
        return QACitation(
            source_doc_id=self.chunk.doc_id,
            source_title=self.doc_title or self.chunk.doc_id,
            locator=self.chunk.locator,
            snippet=self.chunk.text[:300],
        )


class KBStats(BaseModel):
    """知识库概览。前端首页/知识库页顶部那一排数字。"""

    course_count: int = 0
    doc_count: int = 0
    chunk_count: int = 0
    ready_count: int = 0
    pending_count: int = 0
    failed_count: int = 0
    db_bytes: int = 0


# --------------------------------------------------------------------------
# 删课程 —— 一门课连同它拥有的一切（2026-10-04）
# --------------------------------------------------------------------------
#
# ★ 在此之前**没有任何地方能删掉一门课**。这不是漏做：课程行是计划和教案的
#   锚（两者都按 `course_id` 引用它），所以删资料时刻意不动课程行
#   （见 `edge/store.py` 的 `list_courses`）。后果是误建的课程永远去不掉，
#   只能删光资料让它在知识库页面消失——而教案页的课程选择器**刻意列全部课程**，
#   于是它照样挂在下拉里。
#
# ★★ 这一组里最要紧的一件不是"删得干净"，是"**不该删的时候一个字节都不删**"。
#    理由见 `CourseBusy`。


class BusyDocument(BaseModel):
    """这门课里**还在入库**的一份资料。

    老师看得懂的是 `filename`——`doc_id` 是给日志和测试用的，
    `state` 用来告诉他去「资料列表」里找哪个词（排队中 / 解析中 / 向量化中）。
    """

    doc_id: str
    filename: str
    state: IngestState


class BusyJob(BaseModel):
    """这门课里**还在跑**的一个教案任务。

    `kind` 只有两个来源：`course_plan`（整份计划，`week` 无意义）和
    `lesson`（某一周）。★ 认它要用的那个字面量在 `contracts/lesson.py`
    的 `COURSE_PLAN_KIND`，**别再抄第三份**。
    """

    kind: str
    week: int


class CourseBusy(Exception):
    """删课时这门课还有在飞的活。→ 路由 **409**，**什么都不删**。

    ## 为什么这个闸门必须存在（不是体面问题，是会留下永久垃圾）

    `KnowledgeBase._process` 在解析 → 切块 → 向量化跑完之后**从不复查
    文档还在不在**，直接 `replace_chunks`。而 `chunks.course_id` **没有外键**，
    所以一条在飞的入库任务会给一门**已经删掉**的课重新插回块和向量，
    还顺手 bump 一次索引版本。那批向量从此**永远搜得到、点不开**——
    正是 `Store.delete_document` 的 docstring 自己警告过的那种状态，
    只不过这次没有任何一行文档行能把它指出来。

    教案侧对称：在跑的教案任务会给一门不存在的课写教案。

    ## ⚠️ 为什么是异常，而不是返回值里的一种结果

    同 `contracts/lesson.py` 的 `PlanEditConflict` / `UnknownAssessmentItems`，
    但这里的理由更硬：把「拒绝」塞进返回值，调用方换个写法
    （`if result:`、`result is not None`）就会把拒绝当成成功，
    **而后果是永久损坏**，不是一句提示没看见。窄一点好。

    ## ⚠️ 为什么它必须住在 `contracts/`

    `edge/store.py` 抛它、`web/backend/kb.py` 接住它转 409，而 `web/` **不许**
    import `edge.*`（`tests/test_kb_imports.py` 有静态检查钉着）。
    `contracts/` 是两边都能 import 的唯一地方——同 `PlanEditConflict`。

    ★ **要用「事务里那一刻真实读到的东西」写 409 文案**，所以两份清单
    随异常一起带出去。另开一个只读的"在飞报告"再拿它当闸门，
    就是把原子性拆回两步（见 `Store.delete_course` 的 docstring）。
    """

    def __init__(
        self,
        course_id: str,
        documents: list[BusyDocument],
        jobs: list[BusyJob],
    ) -> None:
        self.course_id = course_id
        self.documents = list(documents)
        self.jobs = list(jobs)
        super().__init__(
            f"课程 {course_id} 还有 {len(self.documents)} 份资料在入库、"
            f"{len(self.jobs)} 个教案任务在跑"
        )


class CourseDeleteResult(BaseModel):
    """删成功了，回执。**每一项都要报回去。**

    只说一句「已删除」，老师没法确认删掉的是不是他以为的那些——
    同 `DELETE /courses/{id}/plan` 报 `deleted_lessons`/`deleted_jobs` 的规矩。

    ⚠️ 没有 `embeddings` 这一格：它恒等于 `chunks`（每个块一个向量），
    多报一个数只会让人以为两者可能不等。
    """

    course_id: str
    course_name: str
    documents: int = 0
    chunks: int = 0
    lessons: int = 0
    jobs: int = 0
    plans: int = 0


class CourseDeletionPreview(BaseModel):
    """删课确认框要的**事前**数字。**只读、只作参考，它不是闸门。**

    ★★ 真正的拦截在 `Store.delete_course` 的**事务里**。这份快照和老师
    点下确认之间隔着几秒，中间完全可能有人上传、有人点生成。
    所以：确认框用它把话说准（「会删掉 3 周教案」），
    而删成没删成由 `DELETE` 那一发说了算——它要是发现状态变了就回 409。
    ⚠️ 谁要是为了"消除竞态"把闸门挪到这儿来，等于把原子性拆掉了，
       而拆掉之后漏进来的文档会变成**永久可搜索的孤儿向量**。
    """

    course_id: str
    course_name: str
    documents: int = 0
    chunks: int = 0
    lessons: int = 0
    #: 其中**老师自己改过**的周数（`lessons.edited_json IS NOT NULL`）。
    #: 单独报一格，是因为删计划那个确认框早就发现：老师最怕失去的不是
    #: 系统生成的部分，是他熬时间改过的那几处。
    edited_lessons: int = 0
    jobs: int = 0
    has_plan: bool = False
    #: 现在就有活在跑的话，**在确认框里先提醒一句**——省得他点下去才被 409 挡回来。
    busy_documents: list[BusyDocument] = Field(default_factory=list)
    busy_jobs: list[BusyJob] = Field(default_factory=list)


# --------------------------------------------------------------------------
# 检索门控
# --------------------------------------------------------------------------

# ★ 相似度下限。低于它必须拒答（`QAAnswer.answered=False` + `refusal_reason`），
# **不允许硬编一个看起来像答案的东西**——教育场景教错比不答严重得多。
#
# ⚠️⚠️ **2026-09-24 在盒子上用真资料标定过一次，结论是：这个阈值分不开。**
#   相关（资料里有的问题） top-1：0.709  0.725  0.728  0.766  0.780  0.852
#   无关（资料里没有的）   top-1：0.566  0.597  0.617  0.633  0.638  0.657  0.689  0.704
#   两组**重叠**（无关最高 0.704 > 相关最低 0.709，差 0.005）。
#   稠密检索对中文本来就有一个约 0.55–0.60 的地板——「期末考试在哪个教室」
#   和一份《编译原理》讲义在向量空间里天然就有点像，因为都在「课程」这个词域里。
#   所以取任何单一绝对阈值都会两头错：0.45 永不触发（形同虚设），
#   0.70 则会把「无关里最高的那条」放过去、又把「相关里最低的那条」拦掉。
#
#   **真正的拒答判据在 `edge/ingest.py`**：让模型读过资料后自己说
#   「资料不足」（`INSUFFICIENT_MARK`）。实测它每次都如实说，不硬编。
#   这个常数保留为**它前面的便宜预筛**——能挡掉的明显不相关问题就别花那次云端调用了。
#
# 重新标定方法：拿 20 个「资料里有的」问题和 20 个「资料里没有的」问题各跑一遍，
# 看两组分布**是否重叠**。若不重叠，这里的阈值才有意义。
MIN_SIMILARITY = 0.45

# 模型读过资料后判定「资料里没有」时**只回这五个字**的标记，锚定在回答开头。
#
# ★ 这是**权威的**拒答判据（上面那个相似度阈值只是它前面的便宜预筛）。
# 实测模型每次都如实说，不硬编——所以外层拿它当判据是可靠的，
# 比任何分数都可靠。
#
# ⚠️ 2026-09-27 从 `edge/ingest.py` 挪到这里：教案的生成提示词同样要求
# 模型说不出内容时只回这五个字（教案**没有依据就不该生成**），
# 两个提示词构造器共用一个标记，放 `edge/` 任一侧都会让另一侧产生
# 无谓的模块依赖。
INSUFFICIENT_MARK = "【资料不足】"

# 检索默认返回条数。给生成用时取 3–5 条足够——再多只会挤占上下文，
# 而 OpenAI 那边每次调用**固定要多花约 14500 输入 token** 的脚手架（见 llm.py），
# 我们自己塞的资料相比之下微不足道，但也没必要浪费。
DEFAULT_TOP_K = 5
MAX_TOP_K = 20


# --------------------------------------------------------------------------
# 按扩展名判类型
# --------------------------------------------------------------------------

_KIND_BY_SUFFIX: dict[str, DocKind] = {
    ".pdf": DocKind.TEXTBOOK,
    ".doc": DocKind.LECTURE_NOTE,
    ".docx": DocKind.LECTURE_NOTE,
    ".odt": DocKind.LECTURE_NOTE,
    ".rtf": DocKind.LECTURE_NOTE,
    ".ppt": DocKind.SLIDE,
    ".pptx": DocKind.SLIDE,
    ".txt": DocKind.LECTURE_NOTE,
    ".md": DocKind.LECTURE_NOTE,
    ".png": DocKind.IMAGE,
    ".jpg": DocKind.IMAGE,
    ".jpeg": DocKind.IMAGE,
    ".bmp": DocKind.IMAGE,
    ".webp": DocKind.IMAGE,
}


def doc_kind_from_filename(filename: str) -> DocKind:
    """按扩展名猜资料类型。猜不准就 `OTHER`，**不拒收**。

    老师上传的东西什么都有，因为扩展名不认识就报错是最招人烦的行为。
    真正的解析分发在 `edge/parse.py`，那边的未知类型会退回「当纯文本读一次」。
    """
    suffix = PurePosixPath(filename.replace("\\", "/")).suffix.lower()
    return _KIND_BY_SUFFIX.get(suffix, DocKind.OTHER)


def utcnow() -> datetime:
    """带时区的当前时间。

    ⚠️ 不用 `datetime.UTC` —— 那是 3.11+ 的常量，盒子跑 3.10.12。
    """
    return datetime.now(timezone.utc)
