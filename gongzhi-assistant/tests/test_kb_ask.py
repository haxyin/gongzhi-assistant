"""`KnowledgeBase.ask()` 的**闸门**回归测试。

## 为什么这个文件比别的测试要紧

教育场景里**教错比不答严重得多**。闸门就是为此存在的：

1. 检索相似度不足 → 必须 `answered=False` + `refusal_reason`，
   **不允许硬编一个看起来像答案的东西**
1b. 模型读了资料之后说「资料不足」→ 同样拒答，**且不能挂引用**
2. 正常作答 → `citations` 必须非空，且能指回原文档的具体位置

1b 是 2026-09-24 在盒子上补的，原因见 `tests/test_kb_ask.py` 里
`test_model_says_insufficient_is_refused_without_citations` 的 docstring：
相似度阈值在真资料上**分不开**相关与不相关，它拦不住的那一类问题
只能靠模型自己的接地拒答来拦。

这几条在 `QAAnswer` 的校验器里是**类型级强制**的，但校验器只能保证
「非空」，保证不了「不是因为偷懒才非空」。所以这里要真跑一遍。

## ★ 全程不需要模型、不需要网络

嵌入器和生成器都是注入的假实现，向量是手写的。
假 embedder 是关键——不注入的话这个文件就得在盒子上跑，等于不测。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from contracts.homework import QAAnswer
from contracts.kb import MAX_TOP_K, MIN_SIMILARITY, Chunk
from contracts.redaction import LESSON_POLICY
from edge.index import pack
from edge.ingest import KnowledgeBase
from edge.llm import LLMError
from edge.store import Store

DIM = 8


class FakeEmbedder:
    """按**关键词**出向量的假嵌入器。

    ★ 刻意不做「哈希文本算出向量」那种通用实现：那样测试就只成了
    「同样的文本得到同样的向量」，跟真正的语义相似度毫无关系，
    也测不出「问一个资料里没有的问题」该拒答。

    这里让每个词对应一个固定的正交方向，于是「问题里有没有那个词」
    就精确地决定了相似度——**这正是门控要判的东西**。
    """

    def __init__(self, axis: dict[str, int] | None = None) -> None:
        self.axis = axis or {}

    def _vector(self, text: str) -> list[float]:
        vec = [0.0] * DIM
        for word, index in self.axis.items():
            if word in text:
                vec[index] = 1.0
        norm = sum(x * x for x in vec) ** 0.5
        # 一个词都没命中 → 零向量。真实现会做 L2 归一化，
        # 这里直接给零向量，于是所有分数都是 0，正好落进拒答区
        return [x / norm for x in vec] if norm else vec

    def encode(self, texts):
        return [self._vector(t) for t in texts]

    def encode_one(self, text: str) -> list[float]:
        return self._vector(text)

    def is_available(self) -> bool:
        return True


def seed(
    store: Store, course_id: str, filename: str, text: str,
    embedder: FakeEmbedder, *, page: int = 1, locator: str | None = None,
) -> Chunk:
    """建一份文档并入库。

    ⚠️ **必须先建成文档行**：`chunks.doc_id` 上有外键约束，
    直接往 `chunks` 里插一条指向不存在文档的记录会
    `FOREIGN KEY constraint failed`（踩过一次）。
    `create_document` 会自己生成 `doc_id`，所以块要用它返回的那个。
    """
    doc = store.create_document(course_id, filename, "lecture_note", b"x")
    doc_id = doc.doc.doc_id
    chunk = Chunk(
        chunk_id=f"{doc_id}:0", doc_id=doc_id, course_id=course_id, ordinal=0,
        text=text, locator=locator or f"第 {page} 页", page=page,
    )
    # `replace_chunks` 顺带把文档标成 ready，不用再调 set_state
    store.replace_chunks(doc_id, [chunk], [pack(embedder.encode_one(text))])
    return chunk


def write_dictionary(data_dir, mapping: dict) -> None:
    (Path(data_dir) / "redaction-dictionary.json").write_text(
        json.dumps(mapping, ensure_ascii=False), encoding="utf-8"
    )


@pytest.fixture()
def env(tmp_path):
    """一个装着两段资料的 KB，外加可注入的假生成器。"""
    store = Store(tmp_path)
    embedder = FakeEmbedder({"词法": 0, "语法": 1, "期末": 2})
    course = store.upsert_course("编译原理")

    lex = seed(
        store, course.course_id, "讲义-词法.txt",
        "词法分析把字符流转换为记号流，是编译器的第一阶段。",
        embedder, page=12, locator="第 3 章 · 第 12 页",
    )
    syntax = seed(
        store, course.course_id, "讲义-语法.txt",
        "语法分析依据文法规则构造语法树，检查记号序列是否合法。",
        embedder, page=20, locator="第 4 章 · 第 20 页",
    )

    calls: list[str] = []

    def generator(prompt: str) -> str:
        calls.append(prompt)
        return "词法分析是编译器的第一阶段。[1]"

    kb = KnowledgeBase(store=store, embedder=embedder, generator=generator,
                       data_dir=tmp_path)
    return SimpleNamespace(
        kb=kb, store=store, embedder=embedder, calls=calls,
        course=course, lex=lex, syntax=syntax, tmp_path=tmp_path,
    )


def set_reply(env, text: str) -> None:
    """换掉生成器要返回的文本（提示词仍会被记录进 `env.calls`）。"""
    def generator(prompt: str) -> str:
        env.calls.append(prompt)
        return text

    env.kb._generator = generator


# --------------------------------------------------------------------------
# 闸门一：检索门控
# --------------------------------------------------------------------------

def test_answerable_question_gets_citations(env):
    """★ 正常作答时 `citations` 必须非空，而且要能指回页码。"""
    answer = env.kb.ask("什么是词法分析", course_id=env.course.course_id)

    assert isinstance(answer, QAAnswer)
    assert answer.answered is True
    assert answer.answer
    assert answer.citations, "answered=True 却没有引用——引用闸门失效了"

    citation = answer.citations[0]
    assert citation.source_doc_id == env.lex.doc_id
    assert "第 12 页" in citation.locator
    assert "词法分析" in citation.snippet


def test_question_outside_the_material_is_refused(env):
    """★ 这一条是整个模块的核心承诺。

    问一个资料里完全没有的问题 → **必须拒答**，而不是让模型编一段。
    """
    answer = env.kb.ask("量子纠缠的贝尔不等式怎么推导", course_id=env.course.course_id)

    assert answer.answered is False
    assert answer.refusal_reason, "answered=False 必须说明理由"
    assert answer.answer is None
    assert answer.citations == []
    # ★ 拒答发生在生成**之前**——生成器一次都不该被调用
    assert env.calls == []


def test_refusal_reports_the_similarity_so_the_teacher_can_act(env):
    """拒答要带上真实的最高相似度。

    老师看到的应该是「最高 0.00，低于 0.45」——他才知道是资料没传全，
    还是问法不对。只说「无依据」等于把问题原样丢回给他。
    """
    answer = env.kb.ask("量子纠缠的贝尔不等式怎么推导", course_id=env.course.course_id)

    assert answer.top_similarity is not None
    assert answer.top_similarity < MIN_SIMILARITY
    assert f"{MIN_SIMILARITY:.2f}" in (answer.refusal_reason or "")


def test_empty_knowledge_base_refuses_and_says_what_to_do(tmp_path):
    """空库时 `top_score` 返回 **None**（不是 0.0）。拒答理由要告诉老师下一步。"""
    kb = KnowledgeBase(store=Store(tmp_path), embedder=FakeEmbedder(),
                       generator=lambda p: "不该被调用", data_dir=tmp_path)
    answer = kb.ask("什么是词法分析")

    assert answer.answered is False
    assert "知识库" in (answer.refusal_reason or "")


def test_blank_question_is_refused_not_crashed(env):
    answer = env.kb.ask("   ")
    assert answer.answered is False
    assert answer.refusal_reason
    assert env.calls == []


def test_course_filter_keeps_other_courses_out(tmp_path):
    """★ 课程过滤必须在取候选**之前**。

    否则另一门课的高分块会把目标课程整个挤出候选池，
    表现成「这门课明明有资料，就是搜不出东西」。
    """
    store = Store(tmp_path)
    embedder = FakeEmbedder({"词法": 0})
    a = store.upsert_course("编译原理")
    b = store.upsert_course("操作系统")
    seed(store, a.course_id, "a.txt", "词法分析把字符流转换为记号流。", embedder)
    seed(store, b.course_id, "b.txt", "词法分析把字符流转换为记号流。", embedder)

    kb = KnowledgeBase(store=store, embedder=embedder, generator=lambda p: "x",
                       data_dir=tmp_path)
    hits = kb.search("词法", course_id=b.course_id)

    assert hits
    assert all(h.chunk.course_id == b.course_id for h in hits)


def test_search_clamps_top_k(env):
    """`top_k` 是客户端传的。不夹住的话一个 `top_k=1000000` 会让
    `argpartition` 去取上百万个候选——在盒子上就是一次拒绝服务。"""
    hits = env.kb.search("词法", top_k=10 ** 6, course_id=env.course.course_id)
    assert len(hits) <= MAX_TOP_K


def test_blank_query_returns_nothing(env):
    assert env.kb.search("   ") == []


# --------------------------------------------------------------------------
# 闸门二：脱敏（上云只有一个出口）
# --------------------------------------------------------------------------

def test_material_marked_internal_never_leaves_the_box(env):
    """★ 命中「内部资料」→ **拒绝上云**，生成器一次都不该被调用。

    宁可答不上来，也不能把标着内部资料的内容发出去。
    """
    seed(
        env.store, env.course.course_id, "内部讲义.txt",
        "词法分析讲义（内部资料，请勿外传）：正则表达式到 NFA 的构造。",
        env.embedder,
    )
    answer = env.kb.ask("词法分析讲义讲了什么", course_id=env.course.course_id)

    assert answer.answered is False
    assert answer.redaction is not None
    assert answer.redaction.passed is False
    assert "内部" in (answer.refusal_reason or "")
    assert env.calls == [], "内部资料被发出去了——脱敏闸门失效"


def test_redaction_restores_placeholders_before_showing_the_teacher(env):
    """★ 脱敏 → 生成 → **还原**。

    没有还原这一步，老师看到的答案里会带着 `<<TEACHER_NAME_1>>`——
    脱敏就变成了单纯的信息丢失，老师会以为系统坏了。
    """
    write_dictionary(env.tmp_path, {"teacher_name": ["张伟明"]})
    seed(
        env.store, env.course.course_id, "名师讲义.txt",
        "张伟明老师指出：词法分析要先处理最长匹配。", env.embedder, page=5,
    )
    set_reply(env, "根据资料，<<TEACHER_NAME_1>>老师强调最长匹配。[1]")

    answer = env.kb.ask("张伟明老师讲的词法分析要注意什么",
                        course_id=env.course.course_id)

    assert answer.answered is True
    # 发给模型的提示词里**不能有真名**
    assert env.calls
    assert "张伟明" not in env.calls[0]
    assert "<<TEACHER_NAME_1>>" in env.calls[0]
    # 给老师看的答案里**必须有真名**
    assert "张伟明" in (answer.answer or "")
    assert "<<TEACHER_NAME_1>>" not in (answer.answer or "")


def test_the_cloud_payload_never_carries_the_mapping(env):
    """★ 发出去的是 `to_cloud()` 的返回值，不是整个 `RedactedPayload`。

    整个对象里带着 `mapping`（占位符 → 原文），序列化发出去就等于没脱敏。
    """
    write_dictionary(env.tmp_path, {"teacher_name": ["李国庆"]})
    seed(
        env.store, env.course.course_id, "主编教材.txt",
        "李国庆老师主编的教材里，词法分析一章讲得最细。", env.embedder,
    )
    set_reply(env, "好")

    env.kb.ask("教材里词法分析讲得怎么样", course_id=env.course.course_id)

    assert env.calls
    assert "李国庆" not in env.calls[0]
    assert "TEACHER_NAME_1" in env.calls[0]


def test_redaction_report_never_carries_the_original_text(env):
    """★ 审计记录只记「拦了什么类型」，不记原文。

    不然这份要交给学校看的审计日志**本身**就成了一份新的敏感数据副本。
    """
    from edge.redact import redact_for_cloud

    payload = redact_for_cloud(
        "联系人：张老师，手机 13800138000，邮箱 zhang@example.edu.cn。",
        LESSON_POLICY, Path(env.tmp_path),
    )
    dumped = payload.report.model_dump_json()

    assert "13800138000" not in dumped
    assert "zhang@example.edu.cn" not in dumped
    assert payload.report.summary()          # 但类型统计要在
    # mapping 里有原文——它是本地的，永远不上云
    assert "13800138000" in payload.mapping.values()


def test_to_cloud_raises_when_the_report_failed(env):
    """★ `to_cloud()` 是被拒绝时唯一的出口，它必须真的拦得住。

    这是「上云只有一个出口」那条类型约束的运行时保障——
    只要有一个调用方绕开它直接读 `.payload`，约束就形同虚设。
    """
    from edge.redact import redact_for_cloud

    payload = redact_for_cloud(
        "内部资料：第三章习题答案。", LESSON_POLICY, Path(env.tmp_path)
    )
    assert payload.report.passed is False
    with pytest.raises(PermissionError):
        payload.to_cloud()


# --------------------------------------------------------------------------
# 生成失败不该伪装成「资料里没有」
# --------------------------------------------------------------------------

def test_generator_failure_is_refused_with_a_distinct_reason(env):
    """「模型挂了」和「资料里没有」是两回事，`refusal_reason` 要说清楚。

    混在一起的话老师会去重新上传资料——而他手上的资料完全没问题。
    """
    def boom(prompt: str) -> str:
        raise LLMError("连不上 OpenClaw 网关", retryable=True)

    env.kb._generator = boom
    answer = env.kb.ask("什么是词法分析", course_id=env.course.course_id)

    assert answer.answered is False
    assert "生成服务" in (answer.refusal_reason or "")
    # ★ 相似度是够的——这个数字证明拒答不是门控判的，而是生成挂了
    assert answer.top_similarity is not None
    assert answer.top_similarity >= MIN_SIMILARITY


def test_empty_model_output_is_refused_not_returned_blank(env):
    set_reply(env, "   ")
    answer = env.kb.ask("什么是词法分析", course_id=env.course.course_id)

    assert answer.answered is False
    assert answer.refusal_reason


# --------------------------------------------------------------------------
# ★ 闸门一（续）：模型自己的接地拒答
#
# 这一组是 2026-09-24 在盒子上量完真资料之后补的。当时的实测：
#
#   相关问题的 top-1：0.709  0.725  0.728  0.766  0.780  0.852
#   无关问题的 top-1：0.566  0.597  0.617  0.633  0.638  0.657  0.689  0.704
#
# 两组**重叠**。也就是说 `MIN_SIMILARITY` 取任何单一值都两头错——而它取
# 0.45 时，像「这门课期末考试在哪个教室」这种问题的 top-1 是 **0.70**，
# 稳稳高于阈值，第一道闸门**根本不会触发**。
#
# 但模型是诚实的：它读了资料之后答的是「资料中没有提到」。问题纯粹出在外层——
# 那句拒答被当成了一条正常答案，**还挂着 3 条引用**，
# 于是违反了本项目自己的约束：有答案必须有出处，没答案不能有出处。
#
# 所以修法不是抬阈值（0.70 由这组数据两边都支持不了），而是让模型自己的
# 接地拒答成为**权威判据**。
# --------------------------------------------------------------------------

def test_model_says_insufficient_is_refused_without_citations(env):
    """★ 相似度够、但模型说资料不足 → 必须拒答，**且一条引用都不能挂**。

    构造方式很关键：问题里带着「词法」，所以相似度闸门**必然放行**，
    拒答只可能来自新的那道判据。这也顺便证明了这条路确实是在生成**之后**判的。
    """
    set_reply(env, "【资料不足】")
    answer = env.kb.ask("词法分析在第几节课讲", course_id=env.course.course_id)

    assert answer.answered is False
    assert answer.refusal_reason
    assert answer.answer is None
    # ★ 这条是本组的核心：没答案就**不能有出处**
    assert answer.citations == []
    # ★ 相似度是够的——证明拦它的是模型判据，不是第一道闸门
    assert answer.top_similarity is not None
    assert answer.top_similarity >= MIN_SIMILARITY
    # 而且生成器**确实被调用了**：这道判据只能在生成之后
    assert env.calls


def test_insufficient_mark_with_trailing_text_still_refuses(env):
    """模型偶尔会在标记后面多写一句解释。只要它在**开头**，就还是拒答。"""
    set_reply(env, "【资料不足】\n资料里只讲了词法分析的定义，没有讲课时安排。")
    answer = env.kb.ask("词法分析在第几节课讲", course_id=env.course.course_id)

    assert answer.answered is False
    assert answer.citations == []


def test_the_fallback_wording_also_refuses(env):
    """兜底：模型忽略标记、直接用它自己习惯的措辞，整条只有这一句也算拒答。"""
    set_reply(env, "资料中没有提到。")
    answer = env.kb.ask("词法分析在第几节课讲", course_id=env.course.course_id)

    assert answer.answered is False
    assert answer.citations == []


def test_a_mid_answer_mention_is_not_a_whole_answer_refusal(env):
    """★ 判据锚定在**开头**，不做全文搜索。

    「第 3 点资料里没写，但前两点写了」是**局部**说明，整条判成拒答会把
    前面有用的内容一起丢掉——老师看到的会是一句「资料不足」，
    而实际上资料答上了三分之二。
    """
    set_reply(env, "词法分析是编译器的第一阶段。关于课时安排，资料中没有提到。")
    answer = env.kb.ask("词法分析在第几节课讲", course_id=env.course.course_id)

    assert answer.answered is True
    assert "词法分析是编译器的第一阶段" in (answer.answer or "")
    assert answer.citations


def test_insufficient_mark_is_restored_like_any_other_answer(env):
    """拒答路径也要在**脱敏还原之后**判。

    顺序反了的话，一个把真名占位符还原成「【资料不足】」的答案会被误判。
    这里用真名做一次实跑，确认还原正常、且正常答案不会被误拒。
    """
    write_dictionary(env.tmp_path, {"teacher_name": ["张伟明"]})
    seed(
        env.store, env.course.course_id, "名师讲义.txt",
        "张伟明老师指出：词法分析要先处理最长匹配。", env.embedder, page=5,
    )
    set_reply(env, "资料中没有提到课时安排，但 <<TEACHER_NAME_1>> 老师强调最长匹配。")

    answer = env.kb.ask("张伟明老师讲的词法分析要注意什么",
                        course_id=env.course.course_id)

    assert answer.answered is True
    assert "张伟明" in (answer.answer or "")
