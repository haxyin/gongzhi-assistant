"""`interfaces/lesson_service.py` —— 降级契约。

（本文件在实施顺序的第 5 步还会长出一批"假 KB + 假生成器"的编排测试。）

这里先钉住**降级**这一半。它错了不报错，只会表现成"页面上一片空白"：

- `get_lesson_service()` 抛出去 → `/api/status` 500，**教案的问题让概览页也打不开**
- 降级时读接口抛异常 → 页面渲染不出来
- 降级时 `missing_weeks` 返回 `[]` → **撒谎说十六周全齐了**

跑法：.venv/Scripts/python.exe -m pytest tests/test_lesson_service.py -q
"""

from __future__ import annotations

import pytest

from contracts import CoverageState, LessonPlan, QACitation
from interfaces.lesson_service import (
    LessonService,
    UnavailableLessonService,
    get_lesson_service,
    set_lesson_service,
)


@pytest.fixture(autouse=True)
def _clean_singleton():
    """每个用例前后都清掉单例——不然一个用例注入的假实现会漏给下一个。"""
    set_lesson_service(None)
    try:
        yield
    finally:
        set_lesson_service(None)


def _plan() -> LessonPlan:
    return LessonPlan(
        lesson_id="C-1:W1", course_id="C-1", week=1, title="第 1 周",
        citations=[QACitation(source_doc_id="D-1", source_title="课件",
                              locator="第 1 页", snippet="…")],
    )


# ── 协议与降级实现 ────────────────────────────────────────────────

def test_unavailable_impl_satisfies_the_protocol() -> None:
    """★ 占位实现必须**真的**满足协议。

    `LessonService` 是 `runtime_checkable` 的，但 `isinstance` 只查方法的
    **有无**、不查签名。所以只要有人加了一个协议方法却忘了在
    `UnavailableLessonService` 上补一个，这里就会红——
    否则症状是路由层在**降级之后**才 `AttributeError`，
    那时错误信息里已经看不出"是因为少了模型栈"。
    """
    assert isinstance(UnavailableLessonService(), LessonService)


def test_get_lesson_service_never_raises_without_the_model_stack() -> None:
    """★ `get_lesson_service()` 必须**总能返回一个对象**，绝不抛异常。

    开发机上没有 onnxruntime / 模型权重，`edge.lesson` 根本 import 不进来。
    它抛出去的后果是 `/api/status` 500——老师连概览页都打不开。
    """
    service = get_lesson_service()
    assert isinstance(service, LessonService)
    assert service.is_available() is False
    assert service.capabilities() == set()


def test_unavailable_reason_relays_the_knowledge_base_problem() -> None:
    """★★ 知识库不可用导致教案不可用时，理由要**原样转述**。

    改写成一句笼统的「教案后端不可用」，老师会以为是教案坏了，
    而真因很可能是「这门课还没传资料」——那两件事的处置完全不同。
    """
    service = get_lesson_service()
    assert isinstance(service, UnavailableLessonService)
    assert "知识库" in service.reason, (
        f"降级理由没有提到知识库这个真正的前置条件：{service.reason!r}"
    )


def test_unavailable_reads_are_quiet() -> None:
    """读接口**安静地返回空**——页面要能正常渲染，不是弹一个红框。"""
    service = UnavailableLessonService()
    assert service.list_lessons("C-1") == []
    assert service.get_lesson("C-1", 1) is None
    assert service.get_course_plan("C-1") is None
    assert service.list_jobs() == []
    assert service.get_job("j-1") is None
    assert service.count_pending("C-1") == 0
    assert service.coverage("C-1").covered_points == set()
    assert service.is_available() is False


def test_build_hands_the_shared_kb_service_to_the_studio(monkeypatch) -> None:
    """★★ 生产装配必须把**共享的**知识库实例交给 `LessonStudio`。

    不交的后果（真实事故，2026-09-28 盒子上实测）：studio 自己 new 一个
    `KnowledgeBase` → 同一个进程里**两份索引缓存** → 失效判据
    `Store.version` 是纯内存计数器，教案那份永远不会被入库 worker bump
    → 那条缓存**这辈子不重载**。表现是「启动后新传的资料教案永远看不见」，
    反过来更糟：**老师删掉的资料仍会被检索到、并被引用进教案**。

    ★ 这里查的是**装配关系**，不是行为：`edge.lesson` 依赖 numpy/onnxruntime，
    在开发机上根本 import 不进来，真行为（缓存失效）没法在这台机器上复现。
    把一个假 `edge.lesson` 塞进 `sys.modules` 就能直接验 `_build` 的装配决定。
    """
    import sys
    import types

    from interfaces import kb_service as kb_mod
    from interfaces.lesson_service import _build

    class AvailableKB:
        name = "fake-kb"

        def is_available(self) -> bool:
            return True

    fake_kb = AvailableKB()
    captured: dict[str, object] = {}

    class FakeStudio:
        def __init__(self, **kwargs) -> None:
            captured.update(kwargs)

    module = types.ModuleType("edge.lesson")
    module.LessonStudio = FakeStudio          # type: ignore[attr-defined]

    kb_mod.set_kb_service(fake_kb)            # type: ignore[arg-type]
    monkeypatch.setitem(sys.modules, "edge.lesson", module)
    try:
        _build()
    finally:
        kb_mod.set_kb_service(None)

    assert captured.get("kb") is fake_kb, (
        "`LessonStudio` 没拿到共享的知识库服务 —— 它会自建一份索引缓存，"
        "而那份缓存永不失效：新传的资料看不见、删掉的资料还在被引用"
    )


def test_unavailable_missing_weeks_is_every_week_not_empty() -> None:
    """★★ 不可用时 `missing_weeks` 要返回**每一周**，不是 `[]`。

    `[]` 的语义是"十六周全齐了"——那是在**撒谎**。
    前端会据此显示一个绿色的"已完成"，而实际上一个字都没生成。
    """
    service = UnavailableLessonService()
    assert service.missing_weeks("C-1", 16) == list(range(1, 17))
    assert service.missing_weeks("C-1", 0) == []


def test_unavailable_writes_raise_with_the_reason() -> None:
    """写/查接口**显式报错**，且错误里带原因。

    调用方本就不该在后端不可用时发起生成——静默成功会让老师以为
    "点了生成、任务排队中"，然后永远等下去。
    """
    service = UnavailableLessonService("数据目录不可写")
    assert "数据目录不可写" in service.reason

    for call in (
        lambda: service.generate_course_plan("C-1"),
        lambda: service.enqueue_weeks("C-1", [1, 2]),
        lambda: service.edit_lesson("C-1", 1, _plan()),
        lambda: service.delete_lesson("C-1", 1),
        lambda: service.update_course_plan("C-1", total_weeks=12),
    ):
        with pytest.raises(NotImplementedError, match="数据目录不可写"):
            call()


def test_default_reason_is_not_empty() -> None:
    """默认理由也得是一句人话——空字符串会让前端弹出一个空提示框。"""
    service = UnavailableLessonService()
    assert service.reason.strip()
    with pytest.raises(NotImplementedError, match="教案"):
        service.generate_course_plan("C-1")


# ── 单例 ──────────────────────────────────────────────────────────

def test_set_lesson_service_overrides_the_singleton() -> None:
    """测试注入假实现靠它。`get_*` 必须拿到**同一个**对象。"""
    fake = UnavailableLessonService("这是注入的")
    set_lesson_service(fake)
    assert get_lesson_service() is fake


def test_singleton_is_stable_across_calls() -> None:
    """没有注入时反复调也只有一个实例——每次都新建会反复起线程、建目录。"""
    assert get_lesson_service() is get_lesson_service()


def test_coverage_default_is_an_empty_state_not_none() -> None:
    """降级时给的是**空的 `CoverageState`**，不是 `None`。

    前端拿 `None` 去取 `.covered_points` 会直接崩在渲染里，
    而"没有覆盖任何东西"这个事实本身是可以用空集合表达的。
    """
    cov = UnavailableLessonService().coverage("C-1")
    assert isinstance(cov, CoverageState)
    assert cov.course_id == "C-1"
    assert cov.last_week == 0


# ══════════════════════════════════════════════════════════════════
# 编排（`edge/lesson.py`）
#
# 假 KB + 假生成器：**没有模型、没有网络**，几秒跑完。
# 这里每一条钉的都是"错了不报错"的事——拒答漏了、覆盖没算、重试用错方向。
# ══════════════════════════════════════════════════════════════════

import json
import time

from contracts import Chunk, PlanEditConflict, SearchHit
from contracts.kb import INSUFFICIENT_MARK
from edge.lesson import (
    COURSE_PLAN_KIND,
    INSUFFICIENT_PLAN_REPLY,
    INSUFFICIENT_REPLY,
    NO_MATERIAL_REPLY,
    NO_PLAN_REPLY,
    NO_TOPIC_REPLY,
    PLAN_EXISTS_REPLY,
    PLAN_HITS,
    PLAN_MAX_PER_DOC,
    SEARCH_FAILED_REPLY,
    WEEK_HITS,
    WEEK_MAX_PER_DOC,
    WEEK_SEARCH_HITS,
    LessonStudio,
    _select_week_hits,
)
from edge.llm import LLMError
from edge.prompt import LESSON_MAX_TOKENS
from edge.store import MAX_ATTEMPTS_JOBS, Store

GOOD_PLAN_JSON = json.dumps({
    "title": "编译原理",
    "outcomes": [
        {"statement": "能写出正规式到 NFA 的转换", "verb_level": "apply"},
        {"statement": "能分析词法错误", "verb_level": "analyze"},
    ],
    "schedule": [
        {"week": 1, "topic": "引论", "knowledge_points": ["编译器结构"]},
        {"week": 2, "topic": "词法分析", "knowledge_points": ["记号", "正规式"]},
        {"week": 3, "topic": "语法分析", "knowledge_points": ["上下文无关文法"]},
        {"week": 4, "topic": "语义分析", "knowledge_points": ["符号表"]},
        {"week": 5, "topic": "中间代码", "knowledge_points": ["三地址码"]},
    ],
    "assessments": [
        {"name": "期中考试", "kind": "exam", "covers": [1, 2], "level": "apply"},
    ],
})


def test_search_error_is_not_reported_as_missing_material(studio) -> None:
    """★★ 检索**报错**和检索**没命中**必须是两条消息。

    第一版把两者都变成空列表，于是「我们这边坏了」被说成
    「你的知识库里没有资料」——把排查方向指向了老师，而真因一个字都没留下。
    真实事故（2026-09-28，盒子上实测）：教案侧压根没去查新传的资料，
    job 却说「知识库里还没有可检索的资料」，而页面上那 3 份资料明明是 `ready`。
    错误信息指错方向，比没有信息更费时间。
    """
    s, cid, kb, gen = studio([GOOD_PLAN_JSON])

    # 签名要和 `KnowledgeBase.search` 一致（含 `max_per_doc`），否则抛的是
    # TypeError 而不是这里想验的 RuntimeError，测的东西就偏了
    def boom(query, top_k=4, course_id=None, *, max_per_doc=None):
        raise RuntimeError("索引没加载出来")

    kb.search = boom                      # 检索这一路挂掉
    s.enqueue_weeks(cid, [4], kind=COURSE_PLAN_KIND)
    job = _run_one(s)

    rec = s.store.get_lesson_job(job.job_id)
    assert rec.state.value == "failed"
    assert NO_MATERIAL_REPLY not in rec.error, (
        "把「我们这边检索挂了」说成了「你没传资料」——指向老师的错误信息"
    )
    # 逐字比对：既要说明是检索出错，也要把**根因**留下（否则只能上盒子猜）
    assert rec.error == SEARCH_FAILED_REPLY.format(
        error="RuntimeError: 索引没加载出来",
    ), f"job.error 应带上检索出错的说明和根因，实际是：{rec.error!r}"
    assert len(gen.calls) == 0, "检索就已经挂了，不该还发出一次云端调用"


def _lesson_json(**over) -> str:
    payload = {
        "title": "第 N 周", "covered_outcome_ids": ["O-1"],
        "knowledge_points": ["本周知识点"], "key_points": ["重点"],
        "difficult_points": [], "activities": ["讲授"],
        "slides_outline": [{"title": "引言", "bullets": ["编译器第一站"]}],
        "homework": "课后习题 1", "duration_min": 90,
    }
    payload.update(over)
    return json.dumps(payload)


class FakeKB:
    """假知识库。**只有检索和课程表**——教案用到的就这两样。"""

    name = "fake-kb"

    def __init__(self, records, hits=None, available=True, reason=""):
        self._records = list(records)
        self._hits = hits
        self._available = available
        self.reason = reason
        self.queries: list[str] = []
        #: 每次检索的**全部实参**。★ 只记 `query` 不够——「规划取的块比一节课多」
        #: 这条保证体现在 `max_per_doc` 上，不看参数就测不到。
        self.search_args: list[dict] = []

    def is_available(self) -> bool:
        return self._available

    def list_courses(self):
        return list(self._records)

    def search(self, query, top_k=4, course_id=None, *, max_per_doc=None):
        # ⚠️ 签名必须和 `KnowledgeBase.search` 保持一致（含 `max_per_doc`）。
        #    少了它，`_search` 会抛 TypeError，被 `_search_or_fail` 兜成
        #    「检索出错」——于是**每一条**教案测试都红，而红的原因和被测的
        #    东西毫无关系。
        self.queries.append(query)
        self.search_args.append({
            "query": query, "top_k": top_k,
            "course_id": course_id, "max_per_doc": max_per_doc,
        })
        return list(self._hits or [])


class FakeGen:
    """假生成器。★ 签名必须和 `GatewayClient.generate` 一致（收 `max_output_tokens`）。

    最后一条回复会被**反复重放**——测重试和"退回队列再试"时要的就是这个。
    """

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls: list[str] = []
        self.budgets: list[int] = []

    def __call__(self, prompt, *, max_output_tokens=0, timeout=0.0):
        self.calls.append(prompt)
        self.budgets.append(max_output_tokens)
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, BaseException):
            raise reply
        return reply


def _hit(
    text: str = "编译器把源程序翻译成目标代码。",
    *, ordinal: int = 0, chapter: str | None = None, score: float = 0.8,
    doc_title: str = "编译原理课件",
) -> SearchHit:
    """★ 命中文本**故意不包含任何测试用的知识点字符串**。

    否则 `"记号" not in prompt` 这类断言会因为**资料片段本身**里就有那两个字
    而永远失败（或反过来永远通过）——测的就不是覆盖折算了。

    `doc_title` 可换：拒绝上云时要**指名**是哪份资料，那条测试得能造出
    两份标题不同的资料。
    """
    return SearchHit(
        chunk=Chunk(chunk_id=f"D-1:{ordinal}", doc_id="D-1", course_id="C-1",
                    ordinal=ordinal, text=text, locator=f"第 {ordinal + 1} 页",
                    chapter=chapter),
        score=score, doc_title=doc_title,
    )


@pytest.fixture()
def studio(tmp_path):
    """装配好的 `LessonStudio`：真 `Store`（临时库）+ 假 KB + 假生成器。"""
    made: list[LessonStudio] = []

    def build(replies, *, hits=None, available=True, course_name="编译原理"):
        store = Store(tmp_path)
        record = store.upsert_course(course_name)
        kb = FakeKB([record], hits=hits if hits is not None else [_hit()],
                    available=available)
        gen = FakeGen(replies)
        s = LessonStudio(store=store, kb=kb, generator=gen, data_dir=tmp_path)
        made.append(s)
        return s, record.course_id, kb, gen

    try:
        yield build
    finally:
        for s in made:
            s.stop()
            s.store.close()


def _run_one(s: LessonStudio):
    """认领一条任务并**同步**跑完。同步是为了让断言不等线程调度。"""
    job = s.store.claim_next_lesson_job()
    assert job is not None, "队列里没有可认领的任务"
    s._process(job)
    return job


def _seed_plan(s: LessonStudio, cid: str):
    """先把整门课规划跑出来——逐周教案依赖它。"""
    s.enqueue_weeks(cid, [16], kind=COURSE_PLAN_KIND)
    _run_one(s)
    return s.get_course_plan(cid)


# ── 整门课规划 ────────────────────────────────────────────────────

def test_course_plan_is_stored_with_ids_we_assigned(studio) -> None:
    """★★ id 由**我们**按位置分配，不让模型编。

    模型编的话，同一门课重跑一次 id 就全变了，而 `covered_outcome_ids`
    是覆盖折算里唯一的硬保证（id 对 id 可精确去重）——id 一变立刻失效。
    """
    s, cid, _kb, _gen = studio([GOOD_PLAN_JSON])
    s.enqueue_weeks(cid, [16], kind=COURSE_PLAN_KIND)
    _run_one(s)

    plan = s.get_course_plan(cid)
    assert plan is not None
    assert [o.outcome_id for o in plan.outcomes] == ["O-1", "O-2"]
    assert plan.schedule[2] == "词法分析"
    # `covers` 里的**序号**被翻译成了 id
    assert plan.assessments[0].covers_outcome_ids == ["O-1", "O-2"]
    assert plan.assessments[0].item_id == "A-1"


def test_course_plan_runs_the_alignment_audit(studio) -> None:
    """规划一落库就带 `alignment`——它是本模块的质量门。"""
    s, cid, _kb, _gen = studio([GOOD_PLAN_JSON])
    plan = _seed_plan(s, cid)
    assert plan.alignment is not None
    assert plan.alignment.created_at is not None


def test_out_of_range_covers_ordinal_is_dropped_not_clamped(studio) -> None:
    """★ 越界的序号**丢掉**，不静默截断到有效范围。

    截断（`min(7, 2) → 2`）的话会编出一个"覆盖了 O-2"的假象，审计据此判它对齐——
    而它其实谁也没覆盖。丢掉之后 O-2 是真的没人管，审计如实报 `outcome_not_assessed`。

    ⚠️ 这条**不该**报 `assessment_orphan`：`covers` 里还剩合法的 O-1，
    这项考核确实覆盖到了东西。orphan 的定义是"一个都没覆盖到"（见 `edge/audit.py`），
    所以拿它当断言的测试是**空洞**的——只要 `covers` 里有一个合法序号就永远不成立。
    """
    bad = json.dumps({
        "title": "t",
        # 两个目标：序号 1 合法、序号 7 越界。只放一个的话"丢掉"和"截断"
        # 得到的 `covers_outcome_ids` 完全一样，测试分辨不出来。
        "outcomes": [
            {"statement": "能转换", "verb_level": "apply"},
            {"statement": "能化简", "verb_level": "apply"},
        ],
        "schedule": [{"week": 1, "topic": "引论", "knowledge_points": []}],
        "assessments": [{"name": "期中", "kind": "exam", "covers": [1, 7],
                         "level": "apply"}],
    })
    s, cid, _kb, _gen = studio([bad])
    plan = _seed_plan(s, cid)
    assert plan.assessments[0].covers_outcome_ids == ["O-1"], "越界序号被留下了"

    gaps = {g.kind: g for g in plan.alignment.gaps}
    assert "outcome_not_assessed" in gaps
    assert gaps["outcome_not_assessed"].outcome_id == "O-2", (
        "O-2 只在越界序号被**丢掉**而不是**截断**时才会成为缺口"
    )
    assert "O-2" in [g.outcome_id for g in plan.alignment.gaps]


def test_a_second_plan_job_is_refused_before_it_costs_anything(studio) -> None:
    """★★ 规划**不可覆盖**：第二条规划任务必须失败，而且**不许发云端调用**。

    幂等原本只写在路由里（`create_course_plan` 先查后排队），那是**先查后做**
    —— 两个请求同时进来就都查不到、都排队，后跑完的把先写好的**覆盖掉**。

    真实事故正是这一类：一份 6 周的规划被一条误发的任务覆盖成 1 周，
    `total_weeks` 跟着从 6 缩到 1，于是第 2 周**永远不进 `missing_weeks`**
    —— 老师看不出这门课缺了一周，而且哪儿都不报错。

    ⚠️ 这条测试**走服务层、不走路由**：入队的路不止一条（批量入队、重试、
    将来的定时任务），而写规划的路只有一条，闸门必须在那一处。
    """
    s, cid, _kb, gen = studio([GOOD_PLAN_JSON, GOOD_PLAN_JSON])
    first = _seed_plan(s, cid)
    assert [o.outcome_id for o in first.outcomes] == ["O-1", "O-2"]

    s.enqueue_weeks(cid, [4], kind=COURSE_PLAN_KIND)   # 又有人排了一条
    job = _run_one(s)

    assert s.store.get_lesson_job(job.job_id).state.value == "failed"
    assert PLAN_EXISTS_REPLY in s.store.get_lesson_job(job.job_id).error
    assert len(gen.calls) == 1, "第二条规划任务**还发了云端调用**——闸门要挡在花钱之前"

    after = s.get_course_plan(cid)
    assert after.plan_id == first.plan_id
    assert after.schedule == first.schedule, "先写好的规划被覆盖了"


def test_course_plan_without_material_refuses(studio) -> None:
    """★ 没有资料 → 拒答，**不构造 `CoursePlan`**。"""
    s, cid, _kb, gen = studio([GOOD_PLAN_JSON], hits=[])
    s.enqueue_weeks(cid, [16], kind=COURSE_PLAN_KIND)
    job = _run_one(s)

    assert s.store.get_lesson_job(job.job_id).state.value == "failed"
    assert NO_MATERIAL_REPLY in s.store.get_lesson_job(job.job_id).error
    assert gen.calls == [], "没资料还发了云端调用"
    assert s.get_course_plan(cid) is None


def test_both_paths_read_the_same_document_wide(studio) -> None:
    """★★ **两条路的检索池必须一样宽**（都是 `max_per_doc=12`）。

    真实事故（2026-10-03，盒子上）：课程「数据结构」只有**一份**资料
    （一份 27 块的教案 PDF，`ready`）。
    - 整门课规划连失败 **8 次**，因为 `VectorIndex` 默认**同一份资料最多取 2 条**，
      而这是个**乘法因子**——只有一份资料时 `top_k=4` 和 `top_k=12`
      回的是**同样那 2 条**（实测）。模型拿第 1 章的两块去排 16 周。
    - 池子放宽之后规划好了，**第 7 周又失败**：逐周那条路当时还是
      `top_k=4, max_per_doc=4`，而第 5 章的块在相似度排名里是第 5、第 7 名
      （0.7255 / 0.7218，截断线是 0.7342）。**差 0.009 被切掉。**

    两次是同一个病的两个病灶，所以这里盯的是**两条路都宽**，不是「规划比逐周宽」。
    收窄交给 `_select_week_hits` 的章节重排——**收窄是排序问题，不是检索问题**，
    放到检索那一步收就会把当周章节一起收掉。
    """
    s, cid, kb, _gen = studio([GOOD_PLAN_JSON, _lesson_json()])
    s.enqueue_weeks(cid, [16], kind=COURSE_PLAN_KIND)
    _run_one(s)

    plan_args = kb.search_args[-1]
    assert plan_args["max_per_doc"] == PLAN_MAX_PER_DOC
    assert plan_args["top_k"] == PLAN_HITS

    _seed_plan(s, cid)
    s.enqueue_weeks(cid, [1])
    _run_one(s)

    lesson_args = kb.search_args[-1]
    assert lesson_args["max_per_doc"] == WEEK_MAX_PER_DOC
    assert lesson_args["top_k"] == WEEK_SEARCH_HITS
    assert lesson_args["max_per_doc"] == plan_args["max_per_doc"], (
        "只有一份教材的课在两条路上都需要宽池子——一节课的池子窄回去，"
        "当周章节就会像第 7 周那样被切掉"
    )


def test_a_lesson_prompt_carries_fewer_chunks_than_a_plan(studio) -> None:
    """★ 池子一样宽，但**塞进提示词的条数**不同：规划看整学期，一节课不必要。

    这条是上面那条的配套。两条路都放宽池子之后，"规划比一节课看得宽"
    这件事就只剩**提示词大小**这一个落点了，必须有人盯着——
    否则一次「顺手把 `_select_week_hits` 的截断去掉」就会让每周的云端调用
    都带上整学期的材料面（16 倍 token），而**哪儿都不会报错**。
    """
    # ⚠️ 编号补零：`片段-1` 是 `片段-10` 的子串，不补零会把 1 条数成 11 条
    wide = [_hit(text=f"[片段{i:02d}]", ordinal=i) for i in range(20)]
    s, cid, _kb, gen = studio([GOOD_PLAN_JSON, _lesson_json()], hits=wide)
    _seed_plan(s, cid)
    s.enqueue_weeks(cid, [1])
    _run_one(s)

    lesson_prompt = gen.calls[-1]
    carried = [i for i in range(20) if f"[片段{i:02d}]" in lesson_prompt]
    assert len(carried) <= WEEK_HITS, (
        f"一节课的提示词里塞了 {len(carried)} 块资料，上限是 {WEEK_HITS}"
    )
    assert len(carried) > 0, "一块都没塞进去，教案就没有依据了"
    assert WEEK_HITS < PLAN_HITS


def test_insufficient_plan_message_is_not_the_weekly_one(studio) -> None:
    """★ 规划被模型拒答时，**不能**甩出「换一个更贴近材料的周次主题」。

    整门课规划里根本没有"这一周"这个开关，老师照着做会去找一个不存在的东西。
    真实事故（2026-10-03）：规划失败 8 次，页面上弹的就是那句逐周的话。
    """
    s, cid, _kb, _gen = studio([INSUFFICIENT_MARK])
    s.enqueue_weeks(cid, [16], kind=COURSE_PLAN_KIND)
    job = _run_one(s)

    err = s.store.get_lesson_job(job.job_id).error
    # ⚠️ 用 `startswith` 不用 `==`：错误里现在**还接着模型的原始回复**（见下）。
    assert err.startswith(INSUFFICIENT_PLAN_REPLY)
    assert "这一周" not in err
    assert "周次主题" not in err
    # ★ 模型的**原话**必须留在 error 里。这是唯一能回答
    #   「它为什么说资料不足」的东西——2026-10-03 排查时它被丢掉了，
    #   只能靠通读提示词去猜真因，代价是用户多点了几次云端调用。
    assert "模型原话" in err
    assert INSUFFICIENT_MARK in err

    # 逐周那条路**不变**（措辞不同，同样带上原话）
    s2, cid2, _kb2, _gen2 = studio([GOOD_PLAN_JSON, INSUFFICIENT_MARK])
    _seed_plan(s2, cid2)
    s2.enqueue_weeks(cid2, [1])
    job2 = _run_one(s2)
    err2 = s2.store.get_lesson_job(job2.job_id).error
    assert err2.startswith(INSUFFICIENT_REPLY)
    assert "模型原话" in err2


def test_the_models_own_words_do_not_change_the_retry_decision(studio) -> None:
    """★ 模型原话是**自由文本**，绝不能影响「这次失败要不要重试」的判定。

    `_retryable` 是**白名单**：它只认我们自己写的那几句话。如果先拼上模型原话
    再去判，模型只要在回复里提到「超时」「重试」之类的词，一次**永久性拒答**
    就会被误判成可重试——于是每次重试都拿到同一句拒答，
    白烧 `MAX_ATTEMPTS_JOBS` 次云端调用，最后仍然失败。
    这正是这一整类 bug 的形状：**不报错，只是白花钱**。
    """
    # 模型一边拒答，一边说着听起来像"可恢复"的话
    talkative = f"{INSUFFICIENT_MARK} 抱歉，刚才云端超时了，请稍后重试。"
    s, cid, _kb, _gen = studio([talkative])
    s.enqueue_weeks(cid, [16], kind=COURSE_PLAN_KIND)
    job = _run_one(s)

    got = s.store.get_lesson_job(job.job_id)
    # 判死，而且**只跑了 1 次**——没被那句"请稍后重试"骗去重试
    assert got.state == "failed"
    assert got.attempts == 1, "模型原话不该让它重试"
    # 原话照样留档（留着是有用的，只是不参与判定）
    assert "云端超时" in got.error


# ── 逐周教案 ──────────────────────────────────────────────────────

# ── 章节重排（`_select_week_hits`）────────────────────────────────
#
# 这一组是**纯函数**测试：不碰库、不碰模型，钉的是重排本身的语义。
# 下面紧跟一条走完整流程的，钉的是"它真的被接上了"。

def test_week_hits_promote_the_chapter_the_week_is_about() -> None:
    """★★ 当周章节的块必须排到前面，**哪怕它的相似度更低**。

    这正是 2026-10-03 第 7 周失败的那个形状：第 5 章的块排在第 5、第 7 名，
    被 `top_k=4` 切掉，模型拿到的是链表和串的料，于是如实回「【资料不足】」。
    """
    hits = [
        _hit("链表的插入", chapter="第 2 章 线性表", ordinal=1, score=0.749),
        _hit("串的模式匹配", chapter="第 4 章 串", ordinal=2, score=0.738),
        _hit("算法分析", chapter="第 1 章 绪论", ordinal=3, score=0.735),
        _hit("参考教材", chapter="第 9 章 排序", ordinal=4, score=0.734),
        # ↓ 这两块是最该被看到的，却排在截断线之后
        _hit("数组的存储映射", chapter="第 5 章 数组与广义表", ordinal=5, score=0.726),
        _hit("广义表的递归特性", chapter="第 5 章 数组与广义表", ordinal=6, score=0.722),
    ]

    got = _select_week_hits(hits, "第5章 数组与广义表")

    assert [h.chunk.text for h in got[:2]] == ["数组的存储映射", "广义表的递归特性"], (
        "当周章节没被排到前面——第 7 周那次失败就是这么发生的"
    )
    # ⚠️ 是**重排**不是**过滤**：匹配不上的块要留着（含全课程表格的块常标着别的章号）
    assert len(got) == len(hits)
    assert {h.chunk.ordinal for h in got} == {1, 2, 3, 4, 5, 6}


def test_week_hits_keep_the_score_order_inside_each_group() -> None:
    """★ 两组**各自**保持分数序（稳定排序）。

    用 `sort(key=score)` 重排会把两组混在一起；用不稳定排序会让同分块乱序——
    两者都不报错，只是悄悄把更相关的块换成了更不相关的。
    """
    hits = [
        _hit("无关1", chapter="第 1 章 绪论", ordinal=1, score=0.90),
        _hit("本周甲", chapter="第 5 章 数组", ordinal=2, score=0.80),
        _hit("无关2", chapter="第 2 章 线性表", ordinal=3, score=0.85),
        _hit("本周乙", chapter="第 5 章 数组", ordinal=4, score=0.70),
    ]

    got = _select_week_hits(hits, "第5章 数组与广义表")

    assert [h.chunk.text for h in got] == ["本周甲", "本周乙", "无关1", "无关2"], (
        "本周组内应保持 0.80 > 0.70，无关组内应保持 0.90 > 0.85"
    )


def test_week_hits_are_capped_at_the_prompt_budget() -> None:
    """截断到 `WEEK_HITS` 条——池子宽是为了**能挑**，不是为了全塞进提示词。"""
    hits = [_hit(f"块{i}", chapter="第 5 章 数组", ordinal=i) for i in range(20)]

    assert len(_select_week_hits(hits, "第5章 数组")) == WEEK_HITS


def test_week_hits_without_a_chapter_number_do_not_guess() -> None:
    """★ 主题里没有章号 → **原样按相似度排**，不猜。

    模型可能把主题写成「绪论与算法分析基础」这种。这时任何重排都是拿一个
    猜出来的章号去改检索结果——比不排更糟，而且看不出来。
    """
    hits = [
        _hit("甲", chapter="第 1 章 绪论", ordinal=1),
        _hit("乙", chapter="第 9 章 排序", ordinal=2),
        _hit("丙", chapter="第 5 章 数组", ordinal=3),
    ]

    got = _select_week_hits(hits, "绪论与算法分析基础")

    assert [h.chunk.text for h in got] == ["甲", "乙", "丙"], "没有章号时不该重排"


def test_week_hits_match_the_chapter_despite_spacing() -> None:
    """★ 章号的**空白不固定**，必须归一化后再比。

    同一门课的资料里实测三种写法都出现过：「第 5 章 数组与广义表（4 学时·理论）」、
    「第1章        绪论（算法分析基础）                4  」、「第 1 章 绪论（4 学时·理论）」。
    直接字符串比对会漏掉大半，而**漏掉是静默的**——看起来只是"重排没生效"。
    """
    hits = [
        _hit("无关", chapter="第 2 章 线性表", ordinal=1),
        _hit("本章", chapter="第 5 章 数组与广义表（4 学时·理论）", ordinal=2),
    ]

    assert _select_week_hits(hits, "第5章 数组与广义表")[0].chunk.text == "本章"
    # 反过来也要认：主题里有空格、章节标签里没有
    assert _select_week_hits(hits, "第 5 章 数组与广义表")[0].chunk.text == "本章"
    # 两位数的章号不能被"第 1 章"这类前缀误配
    two = [_hit("第一章", chapter="第 1 章 绪论", ordinal=1),
           _hit("第十二章", chapter="第 12 章 文件", ordinal=2)]
    got = _select_week_hits(two, "第12章 文件")
    assert [h.chunk.text for h in got] == ["第十二章", "第一章"], (
        "「第12章」不该把「第 1 章」也算成本周章节"
    )


def test_a_week_prompt_shows_its_own_chapter_before_others(studio) -> None:
    """★★ 端到端：重排**真的接在逐周那条路上**。

    上面那组纯函数测试全绿、而 `_generate_lesson` 忘了调用它——是完全可能的，
    而且症状和第 7 周那次一模一样（材料取回了，只是埋在提示词后面）。
    所以这条走完整流程，断言的是**提示词里的先后顺序**。
    """
    plan_json = json.dumps({
        "title": "数据结构",
        "outcomes": [{"statement": "能实现广义表的存储", "verb_level": "apply"}],
        "schedule": [{"week": 7, "topic": "第5章 数组与广义表",
                      "knowledge_points": []}],
        "assessments": [{"name": "期末", "kind": "exam", "covers": [1], "level": "apply"}],
    })
    # ⚠️⚠️ 块文本必须是**只出现在资料块里**的记号，不能是「广义表」这种也出现在
    #   周次主题里的词。第一版写的就是「广义表」，而 `build_lesson_prompt` 里有
    #   一行 `本周主题：第5章 数组与广义表` ——`prompt.index("广义表")` 命中的
    #   是**那一行**，于是这条测试在"重排被完全拿掉"时**照样通过**（突变测试抓到的）。
    hits = [
        _hit("[无关甲]", chapter="第 2 章 线性表", ordinal=1, score=0.749),
        _hit("[无关乙]", chapter="第 4 章 串", ordinal=2, score=0.738),
        _hit("[无关丙]", chapter="第 1 章 绪论", ordinal=3, score=0.735),
        _hit("[本周章节]", chapter="第 5 章 数组与广义表", ordinal=4, score=0.722),
    ]
    s, cid, _kb, gen = studio([plan_json, _lesson_json()], hits=hits)
    s.enqueue_weeks(cid, [16], kind=COURSE_PLAN_KIND)
    _run_one(s)
    s.enqueue_weeks(cid, [7])
    _run_one(s)

    prompt = gen.calls[-1]
    assert "[本周章节]" in prompt, "当周章节的块根本没进提示词"
    assert prompt.index("[本周章节]") < prompt.index("[无关甲]"), (
        "当周章节的块排在无关块后面了——模型会以为这一周没料"
    )


def test_lesson_gets_citations_injected(studio) -> None:
    """★★ 出处是**注入的**：模型不可能知道 `doc_id`。

    没有这一段，`LessonPlan` 的校验器会直接拒绝构造——
    这正是"接地"这条线在类型层的样子。
    """
    s, cid, _kb, _gen = studio([GOOD_PLAN_JSON, _lesson_json()])
    _seed_plan(s, cid)
    s.enqueue_weeks(cid, [1])
    _run_one(s)

    rec = s.get_lesson(cid, 1)
    assert rec is not None
    assert rec.generated.citations, "教案没有出处"
    assert rec.generated.citations[0].source_doc_id == "D-1"
    assert rec.generated.lesson_id == s.store.lesson_id_for(cid, 1)
    assert rec.generated.week == 1


def test_lesson_rejects_hallucinated_outcome_ids(studio) -> None:
    """★ 模型回报了**不存在的**目标 id → 丢掉。

    留着的话，覆盖折算会把一个不存在的目标算成"已覆盖"，
    而教案里会出现一条课程规划里没有的目标，审计对不上且没人知道为什么。
    """
    s, cid, _kb, _gen = studio([
        GOOD_PLAN_JSON, _lesson_json(covered_outcome_ids=["O-1", "O-404"]),
    ])
    _seed_plan(s, cid)
    s.enqueue_weeks(cid, [1])
    _run_one(s)

    got = [o.outcome_id for o in s.get_lesson(cid, 1).generated.outcomes]
    assert got == ["O-1"]


def test_lesson_before_any_plan_refuses(studio) -> None:
    """★ 没有规划就不生成——凭空生成的东西和课程对不上，也没法折算覆盖。"""
    s, cid, _kb, gen = studio([_lesson_json()])
    s.enqueue_weeks(cid, [1])
    job = _run_one(s)

    assert NO_PLAN_REPLY in s.store.get_lesson_job(job.job_id).error
    assert gen.calls == []


def test_a_week_without_a_topic_never_reaches_the_model(studio) -> None:
    """★★ 教学日历上没主题的周 → **一次云端调用都不发**，job 直接 FAILED。

    这条盯的是钱和「名不副实」两件事。原先这行是
    `topic = plan.schedule.get(week) or f"第 {week} 周"`——占位主题看着无害，
    实际会让新增的周带着「第 13 周」这种**不是主题的主题**去花一次云端调用
    （16–52 秒 + 约 14 500 输入 token），生成一份和标题对不上的教案，
    而且**全程不报错**。老师只会奇怪这一周讲的东西怎么和标题没关系。

    ⚠️ 断言的是 `gen.calls == []`（**没发出去**），不是"失败了"——
    失败得太晚（比如拼完提示词才失败）也满足后者，但钱已经花了。
    """
    s, cid, _kb, gen = studio([GOOD_PLAN_JSON, _lesson_json()])
    _seed_plan(s, cid)              # 日历只排到第 5 周
    # ⚠️ 基线要取在**排规划之后**：`_seed_plan` 自己就花了一次调用，
    #    拿 `gen.calls == []` 去判会把那次算成"没主题的周花的"。
    before = len(gen.calls)
    s.enqueue_weeks(cid, [6])
    job = _run_one(s)

    assert NO_TOPIC_REPLY.format(week=6) in s.store.get_lesson_job(job.job_id).error
    assert len(gen.calls) == before, "没主题的周照样发了云端调用——钱白花了"
    assert s.get_lesson(cid, 6) is None, "不该落一份没有依据的教案"


def test_a_whitespace_only_topic_counts_as_missing(studio) -> None:
    """★ 主题填了一串空格也**等于没填**。

    `.get(week) or ...` 只挡得住空串，挡不住 `"   "`，而空白主题会让检索
    query 变成「编译原理   」，照样发云端调用、照样花钱。
    """
    s, cid, _kb, gen = studio([GOOD_PLAN_JSON, _lesson_json()])
    _seed_plan(s, cid)
    before = len(gen.calls)
    s.update_course_plan(cid, schedule={6: "   "})
    s.enqueue_weeks(cid, [6])
    job = _run_one(s)

    assert NO_TOPIC_REPLY.format(week=6) in s.store.get_lesson_job(job.job_id).error
    assert len(gen.calls) == before


def test_lesson_records_the_topic_it_was_generated_from(studio) -> None:
    """★ 生成时把**当时的主题**落库——事后判"这一周过没过期"全靠它。"""
    s, cid, _kb, _gen = studio([GOOD_PLAN_JSON, _lesson_json()])
    _seed_plan(s, cid)
    s.enqueue_weeks(cid, [2])
    _run_one(s)

    assert s.get_lesson(cid, 2).source_topic == "词法分析"


def test_changing_the_topic_and_regenerating_moves_the_recorded_topic(studio) -> None:
    """★★ 老师改了主题再重生成 → 记录跟着变。

    不变的话，那一周会**永远显示「需重新生成」**，老师点多少次都没用——
    而页面上没有任何东西能解释为什么。
    """
    s, cid, _kb, _gen = studio([GOOD_PLAN_JSON, _lesson_json(), _lesson_json()])
    _seed_plan(s, cid)
    s.enqueue_weeks(cid, [2])
    _run_one(s)
    assert s.get_lesson(cid, 2).source_topic == "词法分析"

    assert s.update_course_plan(cid, schedule={2: "词法分析器与手工扫描"}) is not None
    s.enqueue_weeks(cid, [2])       # 重新生成这一周
    _run_one(s)

    assert s.get_lesson(cid, 2).source_topic == "词法分析器与手工扫描"


def test_the_service_exposes_the_calendar_the_route_compares_against(studio) -> None:
    """`course_schedule` 读的必须是**生效版本**（老师改过就用改过的）。"""
    s, cid, _kb, _gen = studio([GOOD_PLAN_JSON])
    _seed_plan(s, cid)
    assert s.course_schedule(cid)[2] == "词法分析"

    s.update_course_plan(cid, schedule={2: "词法分析器"})
    assert s.course_schedule(cid)[2] == "词法分析器"
    assert s.course_schedule(cid)[1] == "引论", "只改了第 2 周，其余不该被动"


def test_update_course_plan_refuses_before_deleting(studio) -> None:
    """★★ 服务层原样透出 `PlanEditConflict`（路由据此回 409），**且没删东西**。

    服务层要是把它吞成"失败返回"，路由就只能看到一个 `None` 或空元组，
    而那个形状和"这门课没有规划"**分不开**——老师会收到 404 而不是
    「第 13 周会被删掉，确认吗」。
    """
    s, cid, _kb, _gen = studio([GOOD_PLAN_JSON, _lesson_json(), _lesson_json()])
    _seed_plan(s, cid)
    for w in (1, 2):
        s.enqueue_weeks(cid, [w])
        _run_one(s)

    with pytest.raises(PlanEditConflict) as caught:
        s.update_course_plan(cid, total_weeks=1)

    assert caught.value.weeks == [2]
    assert s.get_lesson(cid, 2) is not None, "被拒绝的请求不该删掉任何教案"
    assert s.total_weeks(cid) == 16, "被拒绝的请求不该改到周数"


def test_covered_points_are_carried_into_the_next_week(studio) -> None:
    """★★ 第 2 周的提示词里必须出现第 1 周的知识点，且**编号**。

    这是「16 周不重复」在提示词这一侧的全部落地。没带过去的话，
    第 2 周会重讲第 1 周的内容，而**哪儿都不报错**。
    """
    s, cid, _kb, gen = studio([
        GOOD_PLAN_JSON,
        _lesson_json(knowledge_points=["甲知识点", "乙知识点"]),
        _lesson_json(knowledge_points=["丙知识点"]),
    ])
    _seed_plan(s, cid)
    s.enqueue_weeks(cid, [1, 2])
    _run_one(s)
    _run_one(s)

    second_prompt = gen.calls[-1]
    assert "甲知识点" in second_prompt and "乙知识点" in second_prompt
    assert "禁止重复" in second_prompt
    assert "1. " in second_prompt


def test_deleting_a_week_frees_its_points_again(studio) -> None:
    """★★ 删掉第 1 周后，第 2 周的提示词里**不该**再有它的知识点。

    这正是"折算"而不是"增量回写"的意义：增量 append 会让被删/被重生成的
    那一周永远留在集合里，「不遗漏」保证悄悄失效，且不报错。
    """
    s, cid, _kb, gen = studio([
        GOOD_PLAN_JSON,
        _lesson_json(knowledge_points=["甲知识点", "乙知识点"]),
        _lesson_json(knowledge_points=["丙知识点"]),
    ])
    _seed_plan(s, cid)
    s.enqueue_weeks(cid, [1])
    _run_one(s)
    assert s.delete_lesson(cid, 1) is True

    s.enqueue_weeks(cid, [2])
    _run_one(s)
    assert "甲知识点" not in gen.calls[-1], "被删的那一周的知识点还挡着第 2 周"


def test_edited_version_wins_over_generated_for_coverage(studio) -> None:
    """★ 折算取**生效版本**：老师删掉一个知识点后，后面不该再回避它。"""
    s, cid, _kb, gen = studio([
        GOOD_PLAN_JSON,
        _lesson_json(knowledge_points=["甲知识点", "乙知识点"]),
        _lesson_json(knowledge_points=["丙知识点"]),
    ])
    _seed_plan(s, cid)
    s.enqueue_weeks(cid, [1])
    _run_one(s)

    edited = s.get_lesson(cid, 1).generated.model_copy(
        update={"knowledge_points": ["只剩这个"]}
    )
    assert s.edit_lesson(cid, 1, edited) is True

    s.enqueue_weeks(cid, [2])
    _run_one(s)
    assert "甲知识点" not in gen.calls[-1]
    assert "只剩这个" in gen.calls[-1]


def test_coverage_reflects_only_stored_lessons(studio) -> None:
    """★★ 覆盖**只由库里现有的教案决定**，没有任何外部入口能影响它。

    `LessonGenRequest.coverage` 那个字段传什么都不被采信（契约里写明了）。
    采信的话，一个 HTTP 请求就能注入空集合（强制重复已讲过的内容）
    或满集合（压制本该讲的内容），而且**不报错**。
    """
    s, cid, _kb, _gen = studio([GOOD_PLAN_JSON, _lesson_json(knowledge_points=["甲知识点"])])
    _seed_plan(s, cid)
    assert s.coverage(cid).covered_points == set()

    s.enqueue_weeks(cid, [1])
    _run_one(s)
    assert s.coverage(cid).covered_points == {"甲知识点"}

    s.delete_lesson(cid, 1)
    assert s.coverage(cid).covered_points == set()


def test_missing_weeks_is_reported_after_a_permanent_failure(studio) -> None:
    """★ 第 4 周永久失败后，第 5 周照样能生成，但**缺口要报出来**。

    一个坏周不该卡死后面 12 周；可老师必须知道第 4 周是空的。
    """
    s, cid, _kb, gen = studio([
        GOOD_PLAN_JSON,
        INSUFFICIENT_MARK,                          # 第 4 周：模型拒答 → 判死
        _lesson_json(knowledge_points=["丁知识点"]),   # 第 5 周：正常
    ])
    _seed_plan(s, cid)
    s.enqueue_weeks(cid, [4, 5])

    job4 = _run_one(s)
    assert s.get_lesson(cid, 4) is None
    assert INSUFFICIENT_REPLY in s.store.get_lesson_job(job4.job_id).error

    job5 = _run_one(s)
    assert job5 is not None, "第 4 周失败了，第 5 周应该能继续"
    assert s.get_lesson(cid, 5) is not None

    assert s.missing_weeks(cid, 5) == [1, 2, 3, 4]
    # ★ 而且第 5 周的提示词里要**显式说明**这些周是空的——
    #   不说的话模型会默默重讲上一周的内容来"补"
    assert "没有教案" in gen.calls[-1]


# ── 三种失败的归因（★ 处置是反的）────────────────────────────────

def test_malformed_json_is_retried_once_with_the_error(studio) -> None:
    """★★ 闭合但写坏了 → **带解析错误重试一次**（唯一值得重试的情形）。

    第一次回的是"收尾括号齐全但中间少个逗号"的 JSON——实测过的真实故障。
    """
    broken = '{"title": "第 1 周", "knowledge_points": ["记号" "正规式"]}'
    s, cid, _kb, gen = studio([GOOD_PLAN_JSON, broken, _lesson_json()])
    _seed_plan(s, cid)
    s.enqueue_weeks(cid, [1])
    job = _run_one(s)

    assert s.get_lesson(cid, 1) is not None, "重试之后应该成功"
    assert "不是合法的 JSON" in gen.calls[-1], "重试时没把解析错误带回去"
    assert gen.budgets[-1] == gen.budgets[-2], "重试不该改预算"
    assert s.store.get_lesson_job(job.job_id).state.value == "succeeded"


def test_truncation_is_not_retried(studio) -> None:
    """★★ 截断**不重试**——只报"要加预算"。

    同样的提示词、同样的预算重试一次大概率还是截断，白烧约 14 500 输入 token。
    这一条和"写坏了要重试"是**反的**，所以两条都要钉住。
    """
    # ⚠️ 这段假回复的长度**必须跟着预算走**，不能写死。
    #    `edge/lesson.py` 的 `_near_cap()` 是**按正文字符数猜**截断的
    #    （阈值 = 预算 × 1.2），所以回复要比当前预算还长才会被判成截断。
    #    2026-10-04 预算 6000 → 12000 时，写死的 9000 字**不再算截断**，
    #    于是走了"写坏了"那条路多请求一次——这条测试当场就红了，
    #    红了才对（它本来就是这么设计的），但改成跟着常量算就不会再漂。
    #    ⚠️ 顺带记一笔：`_near_cap` 是**近似不是判据**，真信号是回包里的
    #    `usage.output_tokens`（`edge/llm.py` 现在只把正文交出来，见那边的
    #    `_budget_note`）。这一条是**已知缺口**，不是这里的正确做法。
    s, cid, _kb, gen = studio([GOOD_PLAN_JSON, "x" * int(LESSON_MAX_TOKENS * 1.5)])
    _seed_plan(s, cid)
    s.enqueue_weeks(cid, [1])
    job = _run_one(s)

    # 规划 1 次 + 第 1 周 1 次 = 2 次。截断若被重试就会变成 3 次。
    assert len(gen.calls) == 2, "截断被重试了，白烧一次约 14 500 输入 token"
    err = s.store.get_lesson_job(job.job_id).error
    assert "截断" in err and "加预算" in err
    assert s.get_lesson(cid, 1) is None


def test_malformed_json_twice_is_requeued_not_killed(studio) -> None:
    """★★ 两次都写坏 JSON → **退回队列**，不是判死。

    这条是 2026-09-28 盒子上实测之后才加的，有原始数据：同一个提示词，
    网关那边可能回一段坏 JSON（实测是少了个冒号），换一次就正常了——
    当天的整门课规划就是**前两次失败、第三次成功**；而第 1 周被写成
    「两次都坏 → 永久失败」之后，那一周在页面上就一直缺着，要老师手动重点。
    证据既然是「换个时刻就能成」，它就该和「网关/超时」一样按可恢复处理。

    ⚠️ 代价也要说清楚：可恢复 = 最多 `MAX_ATTEMPTS_JOBS` 轮，
    每轮内含一次带校验错误的重试 → 最坏 6 次云端调用。
    """
    broken = '{"title": "第 1 周", "knowledge_points": ["记号" "正规式"]}'
    s, cid, _kb, gen = studio([GOOD_PLAN_JSON, broken])   # 之后一直回坏 JSON
    _seed_plan(s, cid)
    s.enqueue_weeks(cid, [1])
    job = _run_one(s)

    rec = s.store.get_lesson_job(job.job_id)
    assert rec.state.value == "pending", (
        "两次写坏就被判死了——那一周会一直缺着，只能靠老师手动重新生成"
    )
    assert rec.attempts == 1, "退回去重试时不该把 attempts 抹掉"
    assert s.get_lesson(cid, 1) is None, "坏了就是坏了，不能构造出一份假教案"
    assert "合法 JSON" in rec.error


def test_refusal_names_the_offending_document(studio) -> None:
    """★★ 被拒绝上云时**要指名是哪份资料**，而不是只说"资料里有内部标记"。

    老师看到这条报错之后唯一要做的事就是**找到那份资料**（移出这门课／换成
    不带那行字的版本）。不指名的话他得自己去资料列表里一份份翻——而这条拒绝
    是**确定性**的，点「再试一次」一百次都是同一句。

    ⚠️ 反面也要钉住：**没撞的资料不能一起点名**，否则老师会去翻错的文件，
      比不指名更坏（他会以为自己找到了）。
    """
    s, cid, _kb, gen = studio(
        [GOOD_PLAN_JSON],
        hits=[
            _hit("编译器把源程序翻译成目标代码。"),
            _hit("内部资料，请勿外传。期末考试命题计划（草稿）。",
                 ordinal=1, doc_title="保密资料.txt"),
        ],
    )
    s.enqueue_weeks(cid, [16], kind=COURSE_PLAN_KIND)
    job = _run_one(s)

    rec = s.store.get_lesson_job(job.job_id)
    assert rec.state.value == "failed"
    assert gen.calls == [], "标着内部资料的课程被发出去了——脱敏闸门失效"
    assert "《保密资料.txt》" in rec.error, rec.error
    assert "《编译原理课件》" not in rec.error, (
        f"把没撞的资料也点名了，老师会去翻错的文件：{rec.error!r}"
    )
    assert "unpublished_mark" not in rec.error, (
        f"内部字段名漏给老师看了：{rec.error!r}"
    )


def test_refusal_admits_when_it_cannot_pin_it_on_a_document(studio) -> None:
    """★ 定位不到具体哪份资料时**如实说**，不把整份清单讲成"就是这些撞的"。

    闸门拦的是**整份提示词**，而提示词里除了资料片段还有课程名、教学日历、
    已覆盖清单——标记完全可能来自那些地方。
    """
    # 让**课程名**带标记：资料片段里一个触发词都没有（`_hit()` 的默认文本
    # 是干净的），但拼出来的提示词里有——课程名是要写进提示词的。
    s, cid, _kb, gen = studio(
        [GOOD_PLAN_JSON], course_name="编译原理（内部资料）",
    )
    s.enqueue_weeks(cid, [16], kind=COURSE_PLAN_KIND)
    job = _run_one(s)

    rec = s.store.get_lesson_job(job.job_id)
    assert rec.state.value == "failed"
    assert gen.calls == []
    assert "标记在其中一份里" in rec.error, (
        f"定位不到就该如实说，不能装作定位到了：{rec.error!r}"
    )


def test_a_retry_gets_a_bigger_budget(studio) -> None:
    """★★ 重试必须**换一个预算**，否则三次重试是三次一模一样的事。

    2026-10-03 的真实事故：数据结构 14 周规划连挂 3 次，老师看到的是
    「等了几次都失败」。第二天量出来——预算 6000 时 `output_tokens` **正好
    6000 顶格**，12000 才过（只用 2321）。也就是说那 3 次重试**根本没有
    成功的可能**：同一份提示词、同一个预算，`_fail()` 一退回队列
    `self._wake.set()` 就**立刻**重新认领，连间隔都没有。

    ⚠️ 只在**跨次重试**（`attempts` 变大）时翻倍。`_parse()` 里那次
    「带上解析错误再问一遍」**不该**改预算——那是"写坏了"，跟预算无关，
    见 `test_malformed_json_is_retried_once_with_the_error`。
    """
    failed = LLMError(
        "生成服务没能产出内容：网关的 agent 层没有产出内容（回的是兜底话术）。"
        "（这一次 output_tokens=12000，正好顶到预算 12000 ⇒ 被截断，加预算能解）",
        retryable=True,
    )
    s, cid, _kb, gen = studio([GOOD_PLAN_JSON, failed, _lesson_json()])
    _seed_plan(s, cid)                  # 第 1 次调用：规划
    s.enqueue_weeks(cid, [1])
    _run_one(s)                         # 第 2 次调用：第 1 周，失败 → 退回队列
    job = _run_one(s)                   # 第 3 次调用：重新认领，attempts 已经是 2

    assert s.get_lesson(cid, 1) is not None, "第 2 次尝试该成功"
    assert gen.budgets[-1] == gen.budgets[-2] * 2, (
        f"重试没有加预算：{gen.budgets}——同一份提示词同一个预算重发，"
        "跟不重试是一样的"
    )
    assert s.store.get_lesson_job(job.job_id).attempts == 2


def test_export_checks_the_format_before_looking_up_the_week(studio) -> None:
    """★★ 「格式不认识」和「这一周没有」是两件事，回码不能随周次变。

    第一版 `export_lesson` **先查周次、再验格式**，于是：
    「第 2 周存在 + `fmt=xlsx`」→ 400，而「第 1 周不存在 + `fmt=xlsx`」→ 404。
    同一个错误两种处置，调用方没法照着办（去改参数 vs 去生成那一周）。
    `preview` 那条路由本来就是最前面验格式的，导出这边对齐。
    """
    s, cid, _kb, _gen = studio([GOOD_PLAN_JSON])

    with pytest.raises(ValueError, match="不支持的导出格式"):
        s.export_lesson(cid, 999, "xlsx")      # 既没有这一周、格式也不认识

    assert s.export_lesson(cid, 999, "pptx") is None, (
        "周次不存在仍然返回 None（路由层翻成 404）——别在这里抛异常"
    )


def test_insufficient_mark_refuses_without_building_a_lesson(studio) -> None:
    """★ 模型说「资料不足」→ job FAILED，**绝不构造 `LessonPlan`**。"""
    s, cid, _kb, _gen = studio([GOOD_PLAN_JSON, INSUFFICIENT_MARK])
    _seed_plan(s, cid)
    s.enqueue_weeks(cid, [1])
    job = _run_one(s)

    assert s.get_lesson(cid, 1) is None
    assert INSUFFICIENT_REPLY in s.store.get_lesson_job(job.job_id).error


def test_redaction_gate_blocks_the_upload(studio) -> None:
    """★★ 脱敏闸门拦下 → **整条不上云**。

    判据是资料里带「内部资料」（`LESSON_POLICY.refuse_on`）。关键断言是
    `gen.calls == []`——**一次都没发出去**。只看 job 状态的话，
    「拦下了」和「发出去了但失败了」长得一模一样。
    """
    s, cid, _kb, gen = studio(
        [GOOD_PLAN_JSON], hits=[_hit("内部资料：编译器课程组内部讲义，请勿外传。")],
    )
    s.enqueue_weeks(cid, [16], kind=COURSE_PLAN_KIND)
    job = _run_one(s)

    assert gen.calls == [], "脱敏没拦住，提示词上云了"
    assert s.get_course_plan(cid) is None
    assert s.store.get_lesson_job(job.job_id).state.value == "failed"


# ── 可恢复 vs 永久 ───────────────────────────────────────────────

def test_retryable_failure_goes_back_to_pending(studio) -> None:
    """★ 网关没起来是**可恢复**的：退回 pending 再试，不判死。

    判成永久失败的话，老师得手动把 16 周重新点一遍，
    而其中大部分本来是能成的。
    """
    # 先正常产出规划，之后每一次生成都撞网关错误（FakeGen 会重放最后一条）
    s, cid, _kb, _gen = studio([
        GOOD_PLAN_JSON, LLMError("连不上 OpenClaw 网关", retryable=True),
    ])
    _seed_plan(s, cid)
    s.enqueue_weeks(cid, [1])
    job = _run_one(s)

    after = s.store.get_lesson_job(job.job_id)
    assert after.state.value == "pending", "可恢复的失败被判死了"
    assert after.attempts == 1
    assert after.error


def test_retryable_failure_gives_up_at_max_attempts(studio) -> None:
    """★ 但**是有上限的**：退回 N 次之后必须判死。

    没有上限就是死循环——一条必定失败的任务会把 worker 永久占住。
    """
    s, cid, _kb, _gen = studio([
        GOOD_PLAN_JSON, LLMError("连不上 OpenClaw 网关", retryable=True),
    ])
    _seed_plan(s, cid)
    s.enqueue_weeks(cid, [1])

    job = None
    for _ in range(MAX_ATTEMPTS_JOBS):
        job = _run_one(s)
    assert s.store.get_lesson_job(job.job_id).state.value == "failed"
    assert job.attempts == MAX_ATTEMPTS_JOBS


def test_unexpected_exception_does_not_kill_the_worker(studio) -> None:
    """★ 没预料到的异常**不许掀掉 worker 线程**。

    掀掉的话剩下的周永远停在 pending，而且进程还活着、看起来一切正常——
    老师只会发现"生成到一半就不动了"。
    """
    s, cid, _kb, _gen = studio([GOOD_PLAN_JSON, RuntimeError("假生成器炸了")])
    _seed_plan(s, cid)
    s.enqueue_weeks(cid, [1])
    job = s.list_jobs(cid)[0]

    # ⚠️ 必须**真起线程**：兜底写在 `_run_worker` 的循环里（`_process` 自己不兜），
    #    直接调 `_process` 的话异常会一路抛到测试里——测的是 pytest 而不是 worker。
    s.start()
    alive_after_crash = False
    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            # ⚠️ 等到**终态**为止。判 `!= "running"` 的话，`start()` 刚返回、
            #    worker 还没认领时状态是 `pending`，第一轮就假性退出了。
            if s.get_job(job.job_id).state.value in ("succeeded", "failed"):
                break
            time.sleep(0.05)
        alive_after_crash = s.running
    finally:
        s.stop()

    done = s.get_job(job.job_id)
    assert done.state.value == "failed"
    assert "未预期的错误" in (done.error or "")
    assert alive_after_crash, "异常把 worker 线程掀掉了"


# ── worker 生命周期 ───────────────────────────────────────────────

def test_start_is_idempotent_and_stop_joins(studio) -> None:
    """`start()` 幂等（lifespan 可能调两次），`stop()` 之后线程真的没了。"""
    s, _cid, _kb, _gen = studio([GOOD_PLAN_JSON])
    s.start()
    s.start()
    assert s.running is True
    s.stop()
    assert s.running is False


def test_reconcile_gives_a_stuck_job_another_go(studio) -> None:
    """★ 卡在 `running` 的任务要能被重新认领，且**不重置 attempts**。

    上一次进程被杀时正跑到一半的任务没有任何人会推进它，
    不接上流水线就会永久停在那儿。
    """
    s, cid, _kb, _gen = studio([GOOD_PLAN_JSON])
    s.enqueue_weeks(cid, [1])
    claimed = s.store.claim_next_lesson_job()
    assert claimed.state.value == "running"

    s.store.reconcile_lesson_jobs()
    again = s.store.claim_next_lesson_job()
    assert again is not None and again.job_id == claimed.job_id
    assert again.attempts == 2, "对账不该重置 attempts"


# ══════════════════════════════════════════════════════════════════
# 学习目标一键改写（**同步**，不走 job）
#
# 这一节盯的是它跟异步那条路的**三处必须不同**：
# 失败不落 `job.error` 而是抛 `CloudCallError`；
# 提示词**不碰脱敏闸门的第二出口**；模型改不好**不算失败**（要摆给老师看）。
# ══════════════════════════════════════════════════════════════════

from contracts import VerbLevel
from contracts.lesson import CloudCallError
from edge.audit import GAP_OUTCOME_NOT_MEASURABLE
from edge.prompt import OUTCOME_REWRITE_MAX_TOKENS, OUTCOME_REWRITE_TIMEOUT

#: 一条目标**不可测量**（`understand`），另一条正常。
#: 改写要修的就是第一条——它也是审计里那条 `outcome_not_measurable`。
PLAN_WITH_UNMEASURABLE = json.dumps({
    "title": "编译原理",
    "outcomes": [
        {"statement": "理解词法分析", "verb_level": "understand"},
        {"statement": "能分析词法错误", "verb_level": "analyze"},
    ],
    "schedule": [
        {"week": 1, "topic": "引论", "knowledge_points": ["编译器结构"]},
        {"week": 2, "topic": "词法分析", "knowledge_points": ["记号", "正规式"]},
    ],
    "assessments": [
        {"name": "期中考试", "kind": "exam", "covers": [1, 2], "level": "analyze"},
    ],
})


def _rewrite_json(statement: str, level: str) -> str:
    """模型那侧的回包。**只有两个字段**——`_OutcomeRewriteDraft` 就这两个。"""
    return json.dumps({"statement": statement, "verb_level": level})


def _seeded(studio, plan_json: str = PLAN_WITH_UNMEASURABLE, **kw):
    s, cid, kb, gen = studio([plan_json], **kw)
    s.enqueue_weeks(cid, [16], kind=COURSE_PLAN_KIND)
    _run_one(s)
    gen.replies = []          # 规划那一轮的回包清掉，后面只数改写的调用
    gen.calls.clear()
    gen.budgets.clear()
    return s, cid, kb, gen


def test_capabilities_advertise_rewrite(studio) -> None:
    """★ 前端靠这一项决定要不要显示「重新改写」按钮。

    不报的话按钮根本不出现——**而不是出现了点了才报错**，
    这是降级实现那条路的设计（`UnavailableLessonService` 不报它）。
    """
    s, _cid, _kb, _gen = studio([GOOD_PLAN_JSON])
    assert "rewrite" in s.capabilities()


def test_rewriting_calls_the_cloud_once_and_writes_nothing(studio) -> None:
    """★★ 预览：**只调一次云端、一个字节都不落库**。

    落库的话老师每点一次「重新改写」就改掉一次他的课程计划，
    而他还没确认——对比框在这一步的意义就是"看清了再写"。
    """
    s, cid, _kb, gen = _seeded(studio)
    gen.replies = [_rewrite_json("能分析词法错误", "analyze")]
    before = s.get_course_plan(cid)

    result = s.rewrite_outcome(cid, "O-1")

    assert result is not None
    assert result.original.statement == "理解词法分析"
    assert result.proposed.statement == "能分析词法错误"
    assert result.proposed.outcome_id == "O-1", "改写不许换 id——覆盖关系都指着它"
    assert result.proposed.measurable is True
    assert result.warning is None
    assert len(gen.calls) == 1, "预览重复调用云端 = 重复花钱"
    assert gen.budgets == [OUTCOME_REWRITE_MAX_TOKENS]

    after = s.get_course_plan(cid)
    assert [o.statement for o in after.outcomes] == [
        o.statement for o in before.outcomes
    ], "预览把目标写进库了——老师还没点保存"
    assert after.alignment.created_at == before.alignment.created_at, (
        "预览连审计都重算了——这时候一个字都还没改"
    )


def test_a_still_unmeasurable_rewrite_is_a_warning_not_an_error(studio) -> None:
    """★★ 模型改完**仍然不可测量**：200 + `warning`，**不抛**。

    抛异常的话：① 老师看不到模型给的那个（可能已经接近可用的）写法，
    ② 他会再点一次「重新改写」——**又是一次云端调用**。
    摆出来让他自己在框里改一句，比藏起来便宜也更有用。
    """
    s, cid, _kb, gen = _seeded(studio)
    gen.replies = [_rewrite_json("了解词法分析", "understand")]

    result = s.rewrite_outcome(cid, "O-1")

    assert result is not None, "改了但没改好，不该整个失败"
    assert result.proposed.measurable is False
    assert result.warning, "仍然不可测量却不提示——老师会以为改好了"
    # ★ 提示语里不许出现 `understand` 这种枚举值：老师看不懂（本次术语改造的正题）
    assert "understand" not in result.warning
    assert "理解" in result.warning, "要指名现在这个层级的中文名"
    assert result.note == "", "都警告了就别再说「确认后保存」那句"


def test_rewriting_without_a_plan_or_outcome_never_calls_the_cloud(studio) -> None:
    """没有规划 / 没有这个 id → `None`（路由 404），**而且不许花钱**。

    先调云端再找目标的话，一笔注定被丢掉的回包也要钱。
    """
    s, cid, _kb, gen = studio([GOOD_PLAN_JSON])
    gen.replies = [_rewrite_json("能分析词法错误", "analyze")]
    assert s.rewrite_outcome(cid, "O-1") is None, "还没有规划就改写？"
    assert gen.calls == [], "还没有规划就把提示词发出去了"

    s, cid, _kb, gen = _seeded(studio)
    gen.replies = [_rewrite_json("能分析词法错误", "analyze")]
    assert s.rewrite_outcome(cid, "O-9") is None
    assert gen.calls == [], "目标根本不存在，还是发出去了"


def test_a_redaction_trigger_stops_the_rewrite_before_it_leaves(studio) -> None:
    """★★ 闸门拦下时**一个字都不许发出去**（`gen.calls == []`）。

    ★ 这条是 `_complete_json` 的**突变守卫**：哪天有人图省事把它改成直接
    `self._get_generator()(…)`，闸门就被无声绕过了，而这里会立刻红。

    ★ 归因也一起钉住：改写这条路**没有检索**，所以不许拿
    `report.refusal_reason` 那句「把那份**资料**移出这门课」——
    那会把老师指去知识库里翻一份并不存在的资料，而真正踩到触发词的
    那句话就在他眼前。
    """
    trigger = "内部资料"          # `edge/redact.py` 的 `_UNPUBLISHED` 命中它
    plan_json = json.loads(PLAN_WITH_UNMEASURABLE)
    plan_json["outcomes"][0]["statement"] = f"了解{trigger}的分类"
    s, cid, _kb, gen = _seeded(studio, json.dumps(plan_json))
    gen.replies = [_rewrite_json("能分析内部资料的分类", "analyze")]

    with pytest.raises(CloudCallError) as caught:
        s.rewrite_outcome(cid, "O-1")

    assert caught.value.kind == "redaction"
    assert gen.calls == [], "闸门已经拦下了，提示词还是发出去了"
    message = str(caught.value)
    assert "学习目标" in message, "要指名是**这句话**踩到了触发词"
    assert "移出这门课" not in message, "照搬了检索那条路的归因——指错方向"
    assert "unpublished_mark" not in message, "内部标识符漏给老师了"


def test_a_broken_json_reply_is_retried_exactly_once(studio) -> None:
    """闭合但非法 → **带错误重试一次**（和 `_parse` 同一纪律），然后如实报。

    不重试的话，模型偶发写坏一次 JSON 就要老师手动再点一次；
    重试超过一次则每回多烧一次云端调用。
    """
    s, cid, _kb, gen = _seeded(studio)
    gen.replies = ["这不是 JSON", "这也不是 JSON"]

    with pytest.raises(CloudCallError) as caught:
        s.rewrite_outcome(cid, "O-1")

    assert caught.value.kind == "model"
    assert len(gen.calls) == 2, "重试次数不是恰好一次"


def test_a_truncated_reply_is_not_retried(studio) -> None:
    """★ 被截断**不重试**：同样的提示词、同样的预算，再发一次大概率还是截断。

    猜错的代价是反的——重试一次注定失败的调用要白烧一整轮输入 token。
    """
    s, cid, _kb, gen = _seeded(studio)
    gen.replies = ["字" * 2500]           # 超过 `_near_cap` 的界（2000 × 1.5 × 0.8）

    with pytest.raises(CloudCallError) as caught:
        s.rewrite_outcome(cid, "O-1")

    assert caught.value.kind == "model"
    assert len(gen.calls) == 1, "截断了还重试"


def test_an_insufficient_mark_reply_is_reported_as_the_models_fault(studio) -> None:
    """★ 改写这条路**没有"资料不足"这种可能**——提示词说了手上这句就是全部依据。

    模型回了 `INSUFFICIENT_MARK` 说明它没照做（提示词里专门写了
    「这不是编造、不要回资料不足」，见 `_OUTCOME_REWRITE_OUTPUT_RULES`）。
    如实报成模型的错，**不要**翻成「这门课资料不够」去让老师白传资料。
    """
    s, cid, _kb, gen = _seeded(studio)
    gen.replies = [f"{INSUFFICIENT_MARK} 我没有足够的信息来改写。"]

    with pytest.raises(CloudCallError) as caught:
        s.rewrite_outcome(cid, "O-1")

    assert caught.value.kind == "model"
    assert INSUFFICIENT_MARK in str(caught.value), "要带上原始回复，便于排查"
    assert len(gen.calls) == 1, "模型说资料不足时不该再花一次钱"


def test_committing_a_rewrite_updates_the_plan_and_recomputes_the_audit(studio) -> None:
    """★★ 提交：目标改掉、**审计当场重算**、覆盖关系一个不动。

    不重算的话，老师改好了保存、页面上「这个说法没法直接出题考」还挂着——
    他会以为没保存成功，然后再点一次。
    """
    s, cid, _kb, _gen = _seeded(studio)
    before = s.get_course_plan(cid)
    assert GAP_OUTCOME_NOT_MEASURABLE in [g.kind for g in before.alignment.gaps], (
        "前提：改之前这条目标是不可考的"
    )

    applied = s.update_course_plan_outcome(
        cid, "O-1", statement="能分析词法错误", verb_level=VerbLevel.ANALYZE,
        base_statement="理解词法分析",
    )

    assert applied is not None
    assert applied.outcome.statement == "能分析词法错误"
    assert applied.outcome.measurable is True
    assert applied.outcome.outcome_id == "O-1"
    assert [o.outcome_id for o in s.get_course_plan(cid).outcomes] == ["O-1", "O-2"]
    assert GAP_OUTCOME_NOT_MEASURABLE not in [g.kind for g in applied.alignment.gaps], (
        "改完了审计还挂着旧结论——页面会一直劝老师改一句已经改好的话"
    )
    # ★ 已知局限必须说出来：已经生成的教案里还是旧措辞（本次不做同步改写）
    assert "教案" in applied.note


def test_committing_an_unmeasurable_level_is_refused(studio) -> None:
    """★ 提交 `verb_level < apply` → 抛 `unmeasurable`（路由 422）。

    这是**功能契约**：改写的全部目的就是变成能出题考的。放它进来，
    老师费一次云端调用换回一句照样考不了的话，而且他会以为成功了。

    ★ 尺子必须是 `edge.audit.is_measurable`——审计和写入**同一个判据**，
    不然会出现"页面说这条不可考、保存却成功了"。
    """
    s, cid, _kb, _gen = _seeded(studio)
    before = s.get_course_plan(cid)

    with pytest.raises(CloudCallError) as caught:
        s.update_course_plan_outcome(
            cid, "O-1", statement="了解词法分析", verb_level=VerbLevel.UNDERSTAND,
        )

    assert caught.value.kind == "unmeasurable"
    assert "理解" in str(caught.value), "要说清现在这个层级叫什么"
    assert "understand" not in str(caught.value)
    after = s.get_course_plan(cid)
    assert after.outcomes[0].statement == before.outcomes[0].statement, (
        "拒绝了却已经写进去了"
    )


def test_committing_a_full_rewrite_does_not_need_a_passing_audit(studio) -> None:
    """★ 提交**不因为 `alignment.passed == false` 就被拒**。

    这门课本来就可能还有别的缺口（别的目标没安排考核……），
    那不该拦住这一条的改写——老师会看到一个跟眼前这件事无关的红框。
    """
    s, cid, _kb, _gen = _seeded(studio)
    # ★ 造一个"改完仍然不通过"的场面：另一条目标从考核里摘出去
    plan = s.get_course_plan(cid)
    s.store.update_course_plan_outcome(
        cid, "O-2", statement="能推导正规式", verb_level=VerbLevel.APPLY,
    )
    assert s.get_course_plan(cid).alignment.passed is False, "前提：这门课还有别的缺口"

    applied = s.update_course_plan_outcome(
        cid, "O-1", statement="能分析词法错误", verb_level=VerbLevel.ANALYZE,
    )
    assert applied is not None and applied.outcome.measurable is True


def test_committing_without_a_plan_or_outcome_returns_none(studio) -> None:
    """没有规划 / 没有这个 id → `None`（路由 404），**不顺手建一份**。"""
    s, cid, _kb, _gen = studio([GOOD_PLAN_JSON])
    assert s.update_course_plan_outcome(
        cid, "O-1", statement="能分析词法错误", verb_level=VerbLevel.ANALYZE,
    ) is None

    s, cid, _kb, _gen = _seeded(studio)
    assert s.update_course_plan_outcome(
        cid, "O-9", statement="能分析词法错误", verb_level=VerbLevel.ANALYZE,
    ) is None


def test_committing_does_not_bump_the_index_version(studio) -> None:
    """★ 改一条目标的措辞跟向量索引毫无关系——顺手 `_bump()` 就是白等一次重建。"""
    s, cid, _kb, _gen = _seeded(studio)
    before = s.store.version
    s.update_course_plan_outcome(
        cid, "O-1", statement="能分析词法错误", verb_level=VerbLevel.ANALYZE,
    )
    assert s.store.version == before


# ══════════════════════════════════════════════════════════════════
# 读取时算出来的审计
# ══════════════════════════════════════════════════════════════════
#
# `LessonStudio.get_course_plan()` 和它旁边的 `coverage` / `lessons` 一个规矩：
# **绝不持久化**。库里那一份 `alignment` 只是"生成那一刻的结论"，
# 而它把**当时的措辞**也一起存下来了——改代码不会回头改已经存下来的字符串。

from datetime import datetime, timezone

from contracts.lesson import AlignmentGap
from edge.audit import audit_alignment


def test_a_stored_audit_is_recomputed_on_read_not_trusted(studio) -> None:
    """★★ 库里那份 `alignment` 只是**缓存**，读取时按当前代码重算。

    这是 2026-10-04 在盒上验收时抓出来的真实缺陷：审计的 `detail` 句子会
    **原样存进计划 JSON**，所以 `edge/audit.py` 改了措辞之后，**已经生成过的
    计划读出来还是旧句子**。盒上三门课当时都在页面上显示
    「考核项层级是 apply，低于它覆盖的目标要求的 create——考不到那个层次」
    ——英文枚举就这么漏到了老师眼前，正是那次术语改造要清掉的东西。

    ⚠️ 断言必须**同时**证明三件事，少一条这个测试就是空的：

      ① 存进去的旧句子不再出现在返回里（重算确实发生了）
      ② 分数是**现算的**，不是照抄存进去的那个（否则"重算"可以是假的）
      ③ `created_at` **沿用**库里那一份（读取不改变"输入是什么时候定的"）

    只断言 ① 的话，把 `alignment` 整个换成 `AlignmentReport(score=…)` 也照样绿。
    """
    s, cid, _kb, _gen = studio([GOOD_PLAN_JSON])
    plan = _seed_plan(s, cid)
    assert plan.alignment is not None, "前提：规划一落库就该带审计"

    stale_at = datetime(2020, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    # ② 用一个真审计**算不出来**的分数。真分数是"达标目标数 ÷ 目标总数"，
    #    一定是 1/2、3/4 这种；写成 0.123456 就不可能撞上。
    stale = plan.alignment.model_copy(update={
        "score": 0.123456,
        "created_at": stale_at,
        "gaps": [AlignmentGap(
            kind="level_mismatch", item_id="A-1", outcome_id="O-1",
            detail="考核项层级是 understand，低于它覆盖的目标要求的 apply"
                   "——考不到那个层次",
        )],
    })
    s.store.save_course_plan(cid, plan.model_copy(update={"alignment": stale}))

    fresh = s.get_course_plan(cid)
    assert fresh is not None and fresh.alignment is not None

    blob = " ".join(g.detail for g in fresh.alignment.gaps)
    assert "考核项层级是 understand" not in blob, "存下来的旧措辞被原样返回了"
    assert "understand" not in blob and "apply" not in blob, (
        f"英文枚举漏到了老师眼前：{blob!r}"
    )

    # ② 现算的分数和存进去的 0.123456 不同——不写成两步的话，
    #    `_seed_plan` 恰好算出 0.123456 也会绿（不可能，但断言得自己站得住）。
    assert fresh.alignment.score == audit_alignment(
        fresh.outcomes, fresh.assessments,
    ).score, "分数不是现算的"
    assert fresh.alignment.score != 0.123456, "分数还是库里存的那个"

    # ③ 输入没变，时间戳就不该变。
    assert fresh.alignment.created_at == stale_at, (
        "`created_at` 说的是这份审计的输入什么时候定的，读取不该刷新它"
    )


def test_a_plan_without_a_stored_audit_still_has_none(studio) -> None:
    """★ 库里**没有**审计就保持没有——不要顺手补一份。

    `alignment=None` 和"有一份空审计"在页面上是两回事
    （`plan.alignment && <AlignmentPanel/>`）。凭空补一份会改变老计划的
    面板显示，而且会把「这份计划到底有没有审计过」这个信息抹掉。
    """
    s, cid, _kb, _gen = studio([GOOD_PLAN_JSON])
    plan = _seed_plan(s, cid)
    assert plan.alignment is not None
    s.store.save_course_plan(cid, plan.model_copy(update={"alignment": None}))

    assert s.get_course_plan(cid).alignment is None


# ══════════════════════════════════════════════════════════════════
# 老师直接改规划：加目标 / 删目标 / 改权重
# ══════════════════════════════════════════════════════════════════
#
# 三条都**不花钱**（没有云端调用），所以这里的断言重点是：
#   - 加目标照旧把 `measurable` 从层级推出来（不信字段）
#   - 删目标把**重算后**的审计还回去，并点名挂空的考核项
#   - 改权重的 note 把那句"合计不是 100%"说给老师听

from contracts.lesson import UnknownAssessmentItems
from edge.audit import GAP_ASSESSMENT_ORPHAN, GAP_OUTCOME_NOT_ASSESSED


def test_capabilities_advertise_plan_edit(studio) -> None:
    """★ 前端靠这一项决定要不要显示加/删目标、改权重那几块。

    不报的话那些 UI 根本不出现——而不是出现了点了才报错
    （`UnavailableLessonService` 不报它，三个新 UI 自动全隐藏）。
    """
    s, _cid, _kb, _gen = studio([GOOD_PLAN_JSON])
    assert "plan_edit" in s.capabilities()


def test_adding_an_outcome_derives_measurable_and_allows_a_bad_verb(
    studio,
) -> None:
    """★★ 加目标：`measurable` 由层级**推**出来，而且**不可测量的也收**。

    ★ 和 `update_course_plan_outcome` 相反的那一半尤其重要：那条路是
    "模型被要求写出一个能考的句子却没做到"，所以拒收；而这里是老师自己
    新加的一条，他可能先占个位、回头再改说法。挡他的话页面上**没有任何
    地方**能让他先把这条加进去。提醒交给那一行的橙色标签。
    """
    s, cid, _kb, _gen = _seeded(studio)

    bad = s.add_course_plan_outcome(
        cid, statement="了解词法分析的历史", verb_level=VerbLevel.UNDERSTAND,
    )
    assert bad is not None, "不可测量的说法被拦了——老师无处安放这一条"
    assert bad.outcome.measurable is False, "字段和层级对不上：推错了"
    assert "理解" in bad.note, "要告诉老师现在这个层级叫什么"

    good = s.add_course_plan_outcome(
        cid, statement="能设计词法分析器", verb_level=VerbLevel.CREATE,
    )
    assert good is not None and good.outcome.measurable is True


def test_adding_an_outcome_gets_a_fresh_id_and_shows_up_as_unassessed(
    studio,
) -> None:
    """★★ 新编号不和现存的撞，且**当场在审计里变成一条缺口**。

    ★ 重算审计这件事不能省：`alignment` 存的是"生成那一刻的结论"，
    加完一条新目标它必然过期。不重算的话页面上看不到"这条还没安排考核"，
    老师会以为加完就完了。
    """
    s, cid, _kb, _gen = _seeded(studio)
    before = s.get_course_plan(cid)
    taken = {o.outcome_id for o in before.outcomes}

    added = s.add_course_plan_outcome(
        cid, statement="能分析词法错误的新变体", verb_level=VerbLevel.ANALYZE,
    )

    assert added is not None
    new_id = added.outcome.outcome_id
    assert new_id not in taken, f"编号 {new_id} 和现存的撞了"
    plan = s.get_course_plan(cid)
    ids = [o.outcome_id for o in plan.outcomes]
    assert ids[:-1] == [o.outcome_id for o in before.outcomes], "老目标的编号被动了"
    assert ids[-1] == new_id, "新目标没按顺序排在最后"
    assert GAP_OUTCOME_NOT_ASSESSED in [g.kind for g in added.alignment.gaps], (
        "新加的这条还没有考核，审计却没报出来"
    )
    gap_ids = [g.outcome_id for g in added.alignment.gaps
               if g.kind == GAP_OUTCOME_NOT_ASSESSED]
    assert new_id in gap_ids, "报的不是新加的那一条"


def test_deleting_an_outcome_returns_the_recomputed_alignment_and_names_the_orphans(
    studio,
) -> None:
    """★★ 删目标：回报**重算后**的审计，并把挂空的考核项**点名**。

    ★ 页面上唯一会报警的对齐面板是关着的（`SHOW_ALIGNMENT_PANEL = false`），
    而「覆盖目标」那栏把失效的 id 渲染得和有效的一样。不点名的话，
    这次删除**没有任何提示**。
    ★ 引用**不清**（页面上没有编辑那些引用的入口，清了就等于永远删不掉），
    所以审计必须把它当成一类正式缺口报出来 —— `GAP_ASSESSMENT_ORPHAN`。
    """
    s, cid, _kb, _gen = _seeded(studio)
    before = s.get_course_plan(cid)
    coverers = [a.item_id for a in before.assessments
                if "O-2" in a.covers_outcome_ids]
    assert coverers, "前提：有一条考核挂在 O-2 上"

    result = s.delete_course_plan_outcome(cid, "O-2")

    assert result is not None
    assert result.outcome_id == "O-2"
    assert set(result.orphaned_assessments) == set(coverers)
    for item_id in coverers:
        assert item_id in result.note, "挂空的考核项没在给老师看的那句话里点名"
    assert GAP_ASSESSMENT_ORPHAN in [g.kind for g in result.alignment.gaps], (
        "引用留着不报，等于悄悄坏掉"
    )
    plan = s.get_course_plan(cid)
    assert "O-2" not in [o.outcome_id for o in plan.outcomes]
    assert [o.outcome_id for o in plan.outcomes] == ["O-1"], "别的 id 被重排了"


def test_plan_edits_without_a_plan_return_none(studio) -> None:
    """没有规划 → 三条都回 `None`（路由 404），**不顺手建一份**。"""
    s, cid, _kb, _gen = studio([GOOD_PLAN_JSON])
    assert s.add_course_plan_outcome(
        cid, statement="能分析词法错误", verb_level=VerbLevel.ANALYZE,
    ) is None
    assert s.delete_course_plan_outcome(cid, "O-1") is None
    assert s.update_course_plan_weights(cid, {"A-1": 0.5}) is None

    s, cid, _kb, _gen = _seeded(studio)
    assert s.delete_course_plan_outcome(cid, "O-9") is None


def test_the_weight_note_tells_the_teacher_the_total_is_not_100_percent(
    studio,
) -> None:
    """★ 合计 95% 存得进去，而且**这句话要说出来**。

    不提醒的话：老师按学校大纲填了 95%，页面上哪都没说他少填了 5 个点，
    他也不会去核对——到期末算总评才发现缺一块。
    """
    s, cid, _kb, _gen = _seeded(studio)

    applied = s.update_course_plan_weights(cid, {"A-1": 0.95})

    assert applied is not None
    assert applied.total_weight == pytest.approx(0.95), "被归一化了"
    assert "95%" in applied.note, "合计不是 100% 却一个字都不说"
    assert [a.weight for a in s.get_course_plan(cid).assessments] == [0.95], (
        "存进去的不是老师填的数"
    )


def test_the_weight_note_is_quiet_when_the_total_is_exactly_100_percent(
    studio,
) -> None:
    """合计正好 100% 时**不许**念叨那句提醒——狼来了喊多了就没人听了。"""
    s, cid, _kb, _gen = _seeded(studio)

    applied = s.update_course_plan_weights(cid, {"A-1": 1.0})

    assert applied is not None
    assert "不是 100%" not in applied.note


def test_an_unknown_item_id_raises_the_stale_list_error(studio) -> None:
    """★★ 编号不认识 → 抛 `UnknownAssessmentItems`（路由 409），**不写库**。

    ★ 这就是这一路的乐观锁：计划被重新生成过的话 `A-1…` 全变。
    ⚠️ 静默成功更糟：老师填的三个权重里有两个还停在旧数上，
    **页面却已经显示成他填的数**。所以这里连"部分成功"都不给。
    """
    s, cid, _kb, _gen = _seeded(studio)
    before = s.get_course_plan(cid)

    with pytest.raises(UnknownAssessmentItems) as caught:
        s.update_course_plan_weights(cid, {"A-1": 0.4, "A-9": 0.6})

    assert "A-9" in caught.value.item_ids
    after = s.get_course_plan(cid)
    assert [a.weight for a in after.assessments] == [
        a.weight for a in before.assessments
    ], "拒收了却已经写进去了一半"


# ══════════════════════════════════════════════════════════════════
# 课件大纲补内容（**同步**，不检索、不落库）
#
# 这一节盯的是它跟异步那条路、以及跟改写那条路的**两处必须不同**：
# ① 它**不检索**——提示词里一条资料片段都没有，依据是这一周已生成的教案；
# ② 它的产出**不落库**——写进表单字段，老师核对后走现有的整对象 `PUT`。
# 两条都是"悄悄坏掉也看不出来"的类型，所以都要钉住。
# ══════════════════════════════════════════════════════════════════

from edge.prompt import SLIDE_DRAFT_MAX_TOKENS  # noqa: E402


def _slide_json(bullets=None, notes="这块讲慢一点，先让学生自己推一遍。") -> str:
    """模型那侧的回包。**只有两个字段**——`_SlideDraftDraft` 就这两个。"""
    return json.dumps({
        "bullets": bullets if bullets is not None else ["先划出两个概念", "再看一个最小例子"],
        "notes": notes,
    })


def _seeded_with_a_lesson(studio, plan_json: str = PLAN_WITH_UNMEASURABLE, **kw):
    """规划 + **第 1 周教案**都生成好，再清掉生成那一轮的回包与计数。"""
    s, cid, kb, gen = _seeded(studio, plan_json, **kw)
    # ★ 知识点/重点/难点**故意填成好认的字符串**：下面那条测试要在补内容的
    #   提示词里认出它们（默认的「本周知识点」也是能认的，但不方便断言）。
    gen.replies = [_lesson_json(
        title="第 1 周", knowledge_points=["编译器结构"],
        key_points=["重点甲"], difficult_points=["难点乙"],
    )]
    s.enqueue_weeks(cid, [1])
    _run_one(s)
    gen.replies = []
    gen.calls.clear()
    gen.budgets.clear()
    # ★ 连**检索**的记录也清掉：规划和教案那两轮各自检索过一次，
    #   留着的话「这条路不碰知识库」那条测试会读到它们而**空洞地失败**。
    kb.queries.clear()
    kb.search_args.clear()
    return s, cid, kb, gen


def test_capabilities_advertise_slide_draft(studio) -> None:
    """★ 前端靠这一项决定要不要显示「让 AI 写这一页」按钮。

    不报的话按钮根本不出现——**而不是出现了点了才报错**。
    """
    s, _cid, _kb, _gen = studio([GOOD_PLAN_JSON])
    assert "slide_draft" in s.capabilities()


def test_drafting_a_slide_calls_the_cloud_once_and_writes_nothing(studio) -> None:
    """★★ **只调一次云端、一个字节都不落库**。

    落库的话，老师每点一次「让 AI 写这一页」就改掉一次他已经备好的教案——
    而草稿的意义就是"看过了再决定要不要"。
    """
    s, cid, _kb, gen = _seeded_with_a_lesson(studio)
    gen.replies = [_slide_json()]
    before = s.get_lesson(cid, 1)

    result = s.draft_slide(cid, 1, page=2, title="正规式到 NFA")

    assert result is not None
    assert result.course_id == cid and result.week == 1 and result.page == 2
    assert result.bullets == ["先划出两个概念", "再看一个最小例子"]
    assert result.notes
    assert "还没保存" in result.note, "没告诉老师这只是草稿"
    assert "**" not in result.note, "星号会原样显示给老师看"
    assert len(gen.calls) == 1, "补一页重复调用云端 = 重复花钱"
    assert gen.budgets == [SLIDE_DRAFT_MAX_TOKENS]

    after = s.get_lesson(cid, 1)
    assert after.model_dump(mode="json") == before.model_dump(mode="json"), (
        "草稿写进库了——老师还没点保存"
    )


def test_the_slide_prompt_is_built_from_this_week_and_never_touches_the_kb(
    studio,
) -> None:
    """★★ 提示词带上这一周与这一页，**没有 hits、没有引用标记、没有检索**。

    ★ 这一条同时是**突变守卫 5**：哪天有人图省事让这条路也去检索
    （或直接 `self._get_generator()(…)` 绕过闸门），`kb.search_args` 会立刻非空。
    ⚠️ 别断言「提示词里没有 `INSUFFICIENT_MARK`」——**它有**，是写在
    「任何时候都不要回复【资料不足】」那句禁令里的（见下一条测试）。
    这里要钉的是**没有那个逃生口的反面写法**（「资料里没有的内容，只回复…」）。
    """
    s, cid, kb, gen = _seeded_with_a_lesson(studio)
    gen.replies = [_slide_json()]

    s.draft_slide(cid, 1, page=2, title="正规式到 NFA",
                  bullets=["先划出两个概念"])

    prompt = gen.calls[0]
    assert "编译原理" in prompt, "课程名没进去"
    assert "第 1 周" in prompt and "引论" in prompt, "周次/课题没进去"
    assert "正规式到 NFA" in prompt, "这一页的标题没进去"
    assert "编译器结构" in prompt, "这一周的知识点没进去"
    assert "先划出两个概念" in prompt, "老师已经敲的要点没带进去"

    # ★ 不检索：一条资料片段都没有，也没有 `[N]` 引用标记。
    assert kb.queries == [] and kb.search_args == [], "这条路去检索了——不该"
    assert "[1]" not in prompt and "[2]" not in prompt, "提示词里出现了引用标记"
    assert "编译原理课件" not in prompt, "资料片段漏进提示词了"

    # ★ 逃生口：只有禁令，没有 `_OUTPUT_RULES` 里那句反面写法。
    assert "资料里没有的内容" not in prompt, "照抄了检索类的输出纪律"
    assert "任何时候都不要回复" in prompt, "没写死'不许回资料不足'"


def test_a_redaction_trigger_stops_the_slide_draft_before_it_leaves(studio) -> None:
    """★★ 闸门拦下时**一个字都不许发出去**（`gen.calls == []`）。

    ★ 归因要**指名是哪一页**，而且**不许**说「把那份资料移出这门课」——
    这条路根本没有检索，触发词只可能来自老师敲的那几句。
    """
    trigger = "内部资料"          # `edge/redact.py` 的 `_UNPUBLISHED` 命中它
    s, cid, _kb, gen = _seeded_with_a_lesson(studio)
    gen.replies = [_slide_json()]

    with pytest.raises(CloudCallError) as caught:
        s.draft_slide(cid, 1, page=2, title=f"{trigger}的分类")

    assert caught.value.kind == "redaction"
    assert gen.calls == [], "闸门已经拦下了，提示词还是发出去了"
    message = str(caught.value)
    assert "第 1 周" in message and "第 2 页" in message, "要指名是哪一页"
    assert "移出这门课" not in message, "照搬了检索那条路的归因——指错方向"
    assert "改写" not in message, "收尾说的是'没有改写'，可老师是在补一页内容"


def test_a_broken_json_reply_on_a_slide_is_retried_exactly_once(studio) -> None:
    """闭合但非法 → 带错误**重试一次**，然后如实报成模型的错（路由 502）。"""
    s, cid, _kb, gen = _seeded_with_a_lesson(studio)
    gen.replies = ["这不是 JSON", "这也不是 JSON"]

    with pytest.raises(CloudCallError) as caught:
        s.draft_slide(cid, 1, page=2, title="正规式到 NFA")

    assert caught.value.kind == "model"
    assert len(gen.calls) == 2, "重试次数不是恰好一次"


def test_a_truncated_slide_reply_is_not_retried(studio) -> None:
    """★ 被截断**不重试**：同样的提示词、同样的预算，再发一次大概率还是截断。"""
    s, cid, _kb, gen = _seeded_with_a_lesson(studio)
    gen.replies = ["字" * 3500]           # 超过 `_near_cap` 的界（2500 × 1.5 × 0.8 = 3000）

    with pytest.raises(CloudCallError) as caught:
        s.draft_slide(cid, 1, page=2, title="正规式到 NFA")

    assert caught.value.kind == "model"
    assert len(gen.calls) == 1, "截断了还重试"


def test_drafting_without_a_plan_or_a_lesson_never_calls_the_cloud(studio) -> None:
    """没有规划 / 这一周没有教案 → `None`（路由 404），**而且不许花钱**。

    先调云端再确认这一周有没有教案的话，一笔注定被丢掉的回包也要钱。
    """
    s, cid, _kb, gen = studio([GOOD_PLAN_JSON])
    gen.replies = [_slide_json()]
    assert s.draft_slide(cid, 1, page=1, title="引论") is None, "还没有规划就补内容？"
    assert gen.calls == [], "还没有规划就把提示词发出去了"

    s, cid, _kb, gen = _seeded_with_a_lesson(studio)
    gen.replies = [_slide_json()]
    # 第 2 周在日历里有主题，但**教案还没生成**——没有可以依据的内容。
    assert s.draft_slide(cid, 2, page=1, title="词法分析") is None
    assert gen.calls == [], "这一周没有教案，还是发出去了"


# ══════════════════════════════════════════════════════════════════
# 删掉的目标不许从已生成的教案里漏回提示词
#
# 已生成的 `LessonPlan.outcomes` 是**生成那一刻的整份拷贝**，删计划里的目标
# 动不了它们，于是 `coverage_from_lessons` 折出来的已覆盖编号里还留着那个
# 死编号。提示词里出现一个**已经不存在的编号**，模型会去回避一个不存在的目标，
# 而哪儿都不报错。修法只有一行：拼提示词时求一次交集（计划说了算）。
# ══════════════════════════════════════════════════════════════════


def test_a_deleted_outcome_does_not_reappear_in_the_next_prompt(studio) -> None:
    """★★ 这是**突变守卫 10**：去掉那个交集，这条立刻红。

    ⚠️ **不去改已生成的教案**：`generated_json` 不可变（改了等于伪造历史），
    写 `edited_json` 又会把每一周都误标成"老师改过"。所以只在提示词这一处收窄。
    ⚠️ 覆盖进度那个数**照旧不动**：那几周确实考过它——删掉计划里那条目标，
    不等于那几周没教。
    """
    s, cid, _kb, gen = _seeded_with_a_lesson(studio)
    # 前提：第 1 周确实覆盖了 O-1（覆盖是**从已生成的教案折出来的**，
    # `LessonPlan` 本身不带这个字段——它只在草稿与折算结果上）。
    assert "O-1" in s.coverage(cid).covered_outcome_ids, "前提没成立"

    assert s.delete_course_plan_outcome(cid, "O-1") is not None

    gen.replies = [_lesson_json(title="第 2 周")]
    s.enqueue_weeks(cid, [2])
    _run_one(s)

    prompt = gen.calls[-1]
    assert "O-1" not in prompt, (
        "已经删掉的编号还是进了提示词——模型会去回避一个不存在的目标"
    )
    assert "O-2" in prompt, "还在计划里的目标没列出来"

    # ★ 覆盖进度**照旧**把那一周算进去：那一周真的考过它。
    assert "O-1" in s.coverage(cid).covered_outcome_ids, (
        "把覆盖折出来的数也一起清掉了——那几周确实教了它"
    )
