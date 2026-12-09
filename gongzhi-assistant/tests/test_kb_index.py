"""`edge.index` 的回归测试。

需要 numpy（开发机上有，它不算模型栈）。真正需要的模型——onnxruntime、
tokenizers、权重文件——这里一个都不用：喂的是**手工构造的假向量**。

本文件里最要紧的是缓存失效那几条。它错了不会报错，只会「有时候搜不到」：
一份刚入库的资料在索引里不存在，而它会一直不存在到下一次入库为止。
"""

from __future__ import annotations

import threading

import numpy as np
import pytest

from contracts.kb import Chunk
from edge.index import VectorIndex, pack, unpack
from edge.store import Store

pytest.importorskip("numpy")

DIM = 8


@pytest.fixture()
def store(tmp_path) -> Store:
    s = Store(tmp_path)
    try:
        yield s
    finally:
        s.close()


def _unit(*components: float) -> np.ndarray:
    """造一个 L2 归一化的单位向量。余弦相似度 = 点积，所以两边都得归一化。"""
    v = np.zeros(DIM, dtype="<f4")
    for i, c in enumerate(components):
        v[i] = c
    return v / np.linalg.norm(v)


def _new_doc(store: Store, course_id: str, filename: str = "教材.pdf") -> str:
    """登记一份资料，返回它的 doc_id。块要用 `_ingest` 另外灌。"""
    return store.create_document(course_id, filename, "textbook", b"x").doc.doc_id


def _ingest(store: Store, course_id: str, doc_id: str, vectors: list[np.ndarray],
            filename: str = "教材.pdf") -> None:
    """给**已登记**的文档灌入假向量。

    真实流水线里这一步是「解析 → 切块 → 嵌入」，这里直接跳过模型，
    只留下存储与索引要处理的那部分形状。
    """
    chunks = [
        Chunk(
            chunk_id=f"{doc_id}:{i}", doc_id=doc_id, course_id=course_id,
            ordinal=i, text=f"{filename} 第 {i} 段：把字符流转换为记号流。",
            locator=f"第 {i + 1} 页", page=i + 1,
        )
        for i in range(len(vectors))
    ]
    store.replace_chunks(doc_id, chunks, [pack(v) for v in vectors])


# ── 打包 / 解包 ─────────────────────────────────────────────────────


def test_pack_unpack_round_trips() -> None:
    v = np.array([1.0, 2.0, 3.0], dtype="<f4")
    assert np.allclose(unpack(pack(v)), v)


def test_pack_forces_float32() -> None:
    """float64 传进来也要压成 float32——否则一块的 BLOB 就大一倍。"""
    v = np.array([1.0, 2.0], dtype=np.float64)
    assert len(pack(v)) == 8


def test_pack_accepts_a_plain_list() -> None:
    assert len(pack([1.0, 2.0, 3.0])) == 12


# ── 检索排序 ────────────────────────────────────────────────────────


def test_search_ranks_by_cosine_similarity(store: Store) -> None:
    course = store.upsert_course("编译原理")
    doc = _new_doc(store, course.course_id)
    _ingest(store, course.course_id, doc, [_unit(1, 0), _unit(0, 1), _unit(1, 1)])

    idx = VectorIndex(store)
    hits = idx.search(_unit(1, 0.05), top_k=3)

    assert hits
    assert hits[0].chunk.ordinal == 0, "最像的那块没排第一"
    scores = [h.score for h in hits]
    assert scores == sorted(scores, reverse=True)


def test_search_on_an_empty_index_returns_nothing(store: Store) -> None:
    """★ 空库必须返回空列表，不能抛异常。首屏就是空的，不能因此 500。"""
    assert VectorIndex(store).search(_unit(1, 0), top_k=5) == []


def test_search_returns_at_most_top_k(store: Store) -> None:
    course = store.upsert_course("编译原理")
    doc = _new_doc(store, course.course_id)
    _ingest(store, course.course_id, doc, [_unit(1, i / 100) for i in range(10)])

    assert len(VectorIndex(store).search(_unit(1, 0), top_k=3)) <= 3


def test_search_scores_are_cosine_not_raw_distance(store: Store) -> None:
    """向量都是单位向量，所以分数必须落在 [-1, 1]。"""
    course = store.upsert_course("编译原理")
    doc = _new_doc(store, course.course_id)
    _ingest(store, course.course_id, doc, [_unit(1, 0), _unit(-1, 0)])

    hits = VectorIndex(store).search(_unit(1, 0), top_k=2)
    assert hits[0].score == pytest.approx(1.0, abs=1e-5)
    assert hits[-1].score == pytest.approx(-1.0, abs=1e-5)


def test_search_carries_citations(store: Store) -> None:
    """★ 命中必须能直接变成引用——这是 `QAAnswer` 那道闸门的前提。"""
    course = store.upsert_course("编译原理")
    doc = _new_doc(store, course.course_id, "编译原理教材.pdf")
    _ingest(store, course.course_id, doc, [_unit(1, 0)], filename="编译原理教材.pdf")

    hit = VectorIndex(store).search(_unit(1, 0), top_k=1)[0]
    cite = hit.to_citation()
    assert cite.source_title == "编译原理教材.pdf"
    assert "页" in cite.locator
    assert cite.snippet


# ── 课程过滤 ────────────────────────────────────────────────────────


def test_search_never_crosses_courses(store: Store) -> None:
    """★ 老师问《编译原理》，不能拿到《操作系统》的段落——那看起来像答非所问。"""
    a = store.upsert_course("编译原理")
    b = store.upsert_course("操作系统")
    da = _new_doc(store, a.course_id, "a.pdf")
    db = _new_doc(store, b.course_id, "b.pdf")
    _ingest(store, a.course_id, da, [_unit(0, 1)], filename="a.pdf")
    _ingest(store, b.course_id, db, [_unit(1, 0)], filename="b.pdf")

    idx = VectorIndex(store)
    # 查询向量最像 b 课的块，但只搜 a 课
    hits = idx.search(_unit(1, 0), top_k=5, course_id=a.course_id)
    assert {h.chunk.course_id for h in hits} == {a.course_id}


def test_course_filter_still_finds_matches_beyond_the_first_top_k(store: Store) -> None:
    """★ 候选要按比例多取。

    只取 top_k 个候选的话，目标课程的资料如果全排在后面，
    过滤之后就一条都不剩——表现成「这门课搜不出东西」。
    """
    a = store.upsert_course("编译原理")
    b = store.upsert_course("操作系统")
    db = _new_doc(store, b.course_id, "b.pdf")
    # b 课塞 50 条，全都比 a 课的那条更像
    _ingest(store, b.course_id, db, [_unit(1, 1 / (i + 1)) for i in range(50)], filename="b.pdf")

    da = _new_doc(store, a.course_id, "a.pdf")
    _ingest(store, a.course_id, da, [_unit(0, 1)], filename="a.pdf")

    hits = VectorIndex(store).search(_unit(1, 0), top_k=5, course_id=a.course_id)
    assert hits, "a 课明明有资料，却一条都没搜出来"
    assert hits[0].chunk.course_id == a.course_id


def test_filtering_on_an_empty_course_returns_nothing(store: Store) -> None:
    a = store.upsert_course("编译原理")
    doc = _new_doc(store, a.course_id)
    _ingest(store, a.course_id, doc, [_unit(1, 0)])

    assert VectorIndex(store).search(_unit(1, 0), top_k=5, course_id="不存在") == []


# ── 同文档去重 ──────────────────────────────────────────────────────


def test_adjacent_overlapping_chunks_do_not_flood_the_results(store: Store) -> None:
    """★ 重叠是切块时刻意做的，副作用是相邻块几乎一样。

    不做限制的话 top-3 会是同一段话的三个版本，对老师来说就是「结果重复」。
    """
    course = store.upsert_course("编译原理")
    doc = _new_doc(store, course.course_id)
    # 同一份文档的 10 块，向量几乎一样（模拟重叠块）
    _ingest(store, course.course_id, doc, [_unit(1, i / 1000) for i in range(10)])

    hits = VectorIndex(store, max_per_doc=2).search(_unit(1, 0), top_k=5)
    assert len(hits) <= 2, "同一份资料刷屏了"


def test_dedup_still_allows_other_documents_through(store: Store) -> None:
    """去重是按文档算的，不能把别的资料也一起挡掉。"""
    course = store.upsert_course("编译原理")
    for n in range(4):
        doc = _new_doc(store, course.course_id, f"d{n}.pdf")
        _ingest(store, course.course_id, doc, [_unit(1, 0)], filename=f"d{n}.pdf")

    hits = VectorIndex(store, max_per_doc=2).search(_unit(1, 0), top_k=5)
    assert len(hits) == 4


def test_max_per_doc_override_lets_one_document_fill_the_whole_top_k(
    store: Store,
) -> None:
    """★ 单次调用可以放宽同文档上限。整门课规划靠的就是这一条。

    背景（2026-10-03，真事故）：一门课只传了**一份** 27 块的资料时，
    `max_per_doc=2` 是个**乘法因子**——`top_k` 开多大都只能取回 2 条。
    模型拿这 2 块（还都是第 1 章的）去排 16 周，只能如实回「资料不足」，
    于是这门课的整门课规划**连续失败 8 次**，前端每次都显示成「云端抽风」。

    ⚠️ 上一条测试断言的是**上限仍然生效**，这一条断言的是**它能被覆盖**。
    两条一起才说明「答疑和规划用的是同一套索引、只是取值不同」——
    少了任何一条，改坏一处都不会被发现。
    """
    course = store.upsert_course("数据结构")
    doc = _new_doc(store, course.course_id, "数据结构教案.pdf")
    _ingest(store, course.course_id, doc, [_unit(1, i / 1000) for i in range(10)])

    index = VectorIndex(store, max_per_doc=2)
    assert len(index.search(_unit(1, 0), top_k=12)) == 2, "默认上限没生效"

    # 覆盖成 8：同一份文档现在能填满 top_k
    hits = index.search(_unit(1, 0), top_k=12, max_per_doc=8)
    assert len(hits) == 8
    assert len({h.chunk.doc_id for h in hits}) == 1, "放宽的应该只是条数，不是别的文档"

    # 覆盖是**单次**的，不能粘在实例上（答疑下一次还得是 2 条）
    assert len(index.search(_unit(1, 0), top_k=12)) == 2

    # ⚠️ 0 不等于「用实例默认」，它是**下界钳到 1**（`max(1, int(max_per_doc))`）。
    #   所以 0 和负数都是「每个文档只留一条」，而不是「一条都不返回」——
    #   后者会让调用方拿到空结果却以为检索成功。
    #   `None` 才是唯一的「用实例默认」写法，这个区别是刻意的。
    assert len(index.search(_unit(1, 0), top_k=12, max_per_doc=0)) == 1
    assert len(index.search(_unit(1, 0), top_k=12, max_per_doc=-5)) == 1
    assert len(index.search(_unit(1, 0), top_k=12, max_per_doc=None)) == 2


# ── ★ 缓存失效（本文件的核心）─────────────────────────────────────


def test_new_document_becomes_visible_without_manual_invalidation(store: Store) -> None:
    """★ 传完资料立刻就能搜到，不需要重启或手动刷新。

    这是老师实际会做的第一件事：上传 → 搜一下试试。
    """
    course = store.upsert_course("编译原理")
    idx = VectorIndex(store)

    assert idx.search(_unit(1, 0), top_k=5) == []

    doc = _new_doc(store, course.course_id)
    _ingest(store, course.course_id, doc, [_unit(1, 0)])

    hits = idx.search(_unit(1, 0), top_k=5)
    assert len(hits) == 1, "刚入库的资料搜不到——版本号失效逻辑坏了"


def test_deleted_document_disappears_from_results(store: Store) -> None:
    """★ 删掉之后不能再吐出它的块。

    这是「忘了 bump」最典型的后果：加一个删除接口，
    表现上只是「有时候搜到已经删掉的东西」。
    """
    course = store.upsert_course("编译原理")
    doc = _new_doc(store, course.course_id)
    _ingest(store, course.course_id, doc, [_unit(1, 0)])

    idx = VectorIndex(store)
    assert len(idx.search(_unit(1, 0), top_k=5)) == 1

    store.delete_document(doc)
    assert idx.search(_unit(1, 0), top_k=5) == [], "已删的块还能搜到"


def test_reingesting_updates_the_index(store: Store) -> None:
    """重新入库（换了切块策略、换了模型）之后，索引必须跟着变。"""
    course = store.upsert_course("编译原理")
    doc = _new_doc(store, course.course_id)
    _ingest(store, course.course_id, doc, [_unit(1, 0)])

    # max_per_doc 调大：这条测的是索引新鲜度，不是去重规则，
    # 三块都在同一份文档里，默认去重会只放两条出来。
    idx = VectorIndex(store, max_per_doc=10)
    assert len(idx.search(_unit(1, 0), top_k=10)) == 1

    _ingest(store, course.course_id, doc, [_unit(1, 0), _unit(0, 1), _unit(0, 0, 1)])
    assert len(idx.search(_unit(1, 0), top_k=10)) == 3


def test_write_during_load_is_not_absorbed(store: Store) -> None:
    """★★ 本文件最重要的一条。

    版本号必须在**加载之前**读。反过来写（加载完再读版本号盖章）的话，
    加载期间落地的写入会被缓存「吸收」掉——缓存自称最新，却缺了那份文档，
    而它会一直缺到下一次入库为止。

    这里用假 Store 把这个时序**确定性地**摆出来：加载过程中插入一次写入。
    """
    course = store.upsert_course("编译原理")
    doc = _new_doc(store, course.course_id)
    _ingest(store, course.course_id, doc, [_unit(1, 0)])

    idx = VectorIndex(store)
    assert len(idx.search(_unit(1, 0), top_k=10)) == 1  # 触发首次加载

    real_load = store.load_matrix_rows
    fired = {"done": False}

    def load_with_a_write_landing_midway(*a, **kw):
        if not fired["done"]:
            fired["done"] = True
            # 模拟「加载期间另一条线程入库了一份新文档」
            extra = _new_doc(store, course.course_id, "中途插入.pdf")
            _ingest(store, course.course_id, extra, [_unit(0, 1)], filename="中途插入.pdf")
        return real_load(*a, **kw)

    store.load_matrix_rows = load_with_a_write_landing_midway  # type: ignore[method-assign]
    idx.invalidate()

    # 这一次加载会「看不到」中途插入的那份（它加载的是旧快照）
    first = idx.search(_unit(0, 1), top_k=10)

    # ★ 但下一次搜索必须能看到它。看不到就说明版本号盖晚了。
    store.load_matrix_rows = real_load  # type: ignore[method-assign]
    second = idx.search(_unit(0, 1), top_k=10)

    assert any(h.doc_title == "中途插入.pdf" for h in second), (
        "加载期间的写入被缓存吸收了——版本号盖在了加载之后"
    )
    del first


def test_progress_updates_do_not_trigger_a_reload(store: Store) -> None:
    """★ 进度更新不能触发重建。

    入库一份文档要写上百次进度。每次重建的话，老师刚传完资料、
    正想搜一下的时候，会连着重build上百次全量矩阵。
    """
    course = store.upsert_course("编译原理")
    doc = _new_doc(store, course.course_id)
    _ingest(store, course.course_id, doc, [_unit(1, 0)])

    idx = VectorIndex(store)
    idx.search(_unit(1, 0), top_k=1)  # 建缓存

    loads = {"n": 0}
    real_load = store.load_matrix_rows

    def counting_load(*a, **kw):
        loads["n"] += 1
        return real_load(*a, **kw)

    store.load_matrix_rows = counting_load  # type: ignore[method-assign]

    from contracts.kb import IngestState

    for i in range(50):
        store.set_state(doc, IngestState.EMBEDDING, progress=i / 50)
        idx.search(_unit(1, 0), top_k=1)

    assert loads["n"] == 0, f"进度更新触发了 {loads['n']} 次索引重建"


def test_invalidate_forces_a_reload(store: Store) -> None:
    course = store.upsert_course("编译原理")
    doc = _new_doc(store, course.course_id)
    _ingest(store, course.course_id, doc, [_unit(1, 0)])

    idx = VectorIndex(store)
    idx.search(_unit(1, 0), top_k=1)

    loads = {"n": 0}
    real_load = store.load_matrix_rows

    def counting_load(*a, **kw):
        loads["n"] += 1
        return real_load(*a, **kw)

    store.load_matrix_rows = counting_load  # type: ignore[method-assign]
    idx.invalidate()
    idx.search(_unit(1, 0), top_k=1)
    assert loads["n"] == 1


# ── 维度 ────────────────────────────────────────────────────────────


def test_mismatched_vector_dims_raise_a_clear_error(store: Store) -> None:
    """★ 混了不同维度的向量必须**当场炸**。

    静默取交集的话，一部分资料会**永远搜不到**，而表现上只是
    「检索质量差」——这是最难查的一类 bug。
    """
    course = store.upsert_course("编译原理")
    d1 = _new_doc(store, course.course_id, "a.pdf")
    d2 = _new_doc(store, course.course_id, "b.pdf")
    _ingest(store, course.course_id, d1, [np.ones(8, dtype="<f4")], filename="a.pdf")
    _ingest(store, course.course_id, d2, [np.ones(4, dtype="<f4")], filename="b.pdf")

    with pytest.raises(RuntimeError, match="维度不一致"):
        VectorIndex(store).search(_unit(1, 0), top_k=1)


def test_query_with_wrong_dim_raises(store: Store) -> None:
    course = store.upsert_course("编译原理")
    doc = _new_doc(store, course.course_id)
    _ingest(store, course.course_id, doc, [_unit(1, 0)])

    with pytest.raises(ValueError, match="维"):
        VectorIndex(store).search(np.ones(99, dtype="<f4"), top_k=1)


# ── top_score（门控用）────────────────────────────────────────────


def test_top_score_returns_none_on_empty_index(store: Store) -> None:
    """★ 空索引返回 None，不是 0.0。

    0.0 会被拿去和阈值比，而「库里什么都没有」和「相似度很低」
    是两回事，界面上给的拒答理由也不一样。
    """
    assert VectorIndex(store).top_score(_unit(1, 0)) is None


def test_top_score_is_the_best_anywhere_in_the_library(store: Store) -> None:
    """★ 门控要的是库里**真实**的最高分，不能被同文档去重规则影响。

    `search()` 会因为去重跳过某条高分块；门控不能因此把分数看低，
    否则会出现「明明有依据却拒答」。
    """
    course = store.upsert_course("编译原理")
    doc = _new_doc(store, course.course_id)
    _ingest(store, course.course_id, doc, [_unit(1, 0), _unit(1, 0.001)])

    idx = VectorIndex(store, max_per_doc=1)
    hits = idx.search(_unit(1, 0), top_k=5)
    assert len(hits) == 1  # 去重只放一条出来

    assert idx.top_score(_unit(1, 0)) == pytest.approx(1.0, abs=1e-5)


def test_top_score_respects_course_filter(store: Store) -> None:
    a = store.upsert_course("编译原理")
    b = store.upsert_course("操作系统")
    da = _new_doc(store, a.course_id, "a.pdf")
    db = _new_doc(store, b.course_id, "b.pdf")
    _ingest(store, a.course_id, da, [_unit(0, 1)], filename="a.pdf")
    _ingest(store, b.course_id, db, [_unit(1, 0)], filename="b.pdf")

    idx = VectorIndex(store)
    assert idx.top_score(_unit(1, 0), course_id=b.course_id) == pytest.approx(1.0, abs=1e-5)
    assert idx.top_score(_unit(1, 0), course_id=a.course_id) < 0.5


# ── size ────────────────────────────────────────────────────────────


def test_size_counts_chunks_without_a_prior_query(store: Store) -> None:
    """★ `size` 必须**自己触发加载**，不能因为「还没查过」就报 0。

    以前它写的是「缓存没建就返回 0」。缓存是懒加载的，所以一个装着资料的
    索引在任何查询发生之前都自称是空的 —— 而 `if index.size == 0` 这种
    调用方会因此静默不干活，错还错得像「资料没入库」。
    2026-09-27 `bench/bench_recall.py` 被它坑了一次（库里 8 份资料全 ready，
    脚本报「索引是空的」）。
    """
    course = store.upsert_course("编译原理")
    doc = _new_doc(store, course.course_id)
    _ingest(store, course.course_id, doc, [_unit(1, 0), _unit(0, 1)])

    idx = VectorIndex(store)
    assert idx.size == 2          # 一次都没查过，也得报 2


def test_size_is_zero_on_an_empty_library(store: Store) -> None:
    assert VectorIndex(store).size == 0


# ── score_profile（测量用，**不参与门控**）──────────────────────────
#
# ★ 这一组的存在理由：绝对分数分不开「资料里有」和「资料里没有」
#   （相关 0.709–0.852 vs 无关 0.566–0.704，重叠）。但「最高分高出全库均值多少」
#   也许分得开。**先量分布、再决定改哪一层**——这些测试只保证这个量算得对，
#   不保证它有用；有没有用要靠 `bench/bench_recall.py` 在真资料上量。


def test_score_profile_is_none_on_empty_index(store: Store) -> None:
    """空库返回 None，不是一堆 0——理由和 `top_score` 那条一样：
    「库里什么都没有」和「相似度很低」是两回事。"""
    assert VectorIndex(store).score_profile(_unit(1, 0)) is None


def test_score_profile_counts_the_whole_library_not_the_top_k(store: Store) -> None:
    """★ 统计量必须建在**整条**分数向量上。

    这是这个方法唯一比 `search()` 多出来的东西：`search()` 取完 top-k 就把
    剩下的分数扔了，而 top-k 的末尾取决于库里有几份文档（还有同文档去重），
    **跨库不可比**。整条分布才跨库可比。
    """
    course = store.upsert_course("编译原理")
    doc = _new_doc(store, course.course_id)
    _ingest(store, course.course_id, doc,
            [_unit(1, 0), _unit(0, 1), _unit(0, 1), _unit(0, 1), _unit(0, 1)])

    idx = VectorIndex(store)
    profile = idx.score_profile(_unit(1, 0))

    assert profile is not None
    # 全库 5 块。对照：search() 因为同文档去重只放 2 条出来。
    assert profile["n"] == 5
    assert len(idx.search(_unit(1, 0), top_k=5)) == 2

    # 分数是 [1, 0, 0, 0, 0]：top=1、均值=0.2、标准差=0.4、z=2
    assert profile["top"] == pytest.approx(1.0, abs=1e-5)
    assert profile["mean"] == pytest.approx(0.2, abs=1e-5)
    assert profile["std"] == pytest.approx(0.4, abs=1e-4)
    assert profile["lift"] == pytest.approx(0.8, abs=1e-5)
    assert profile["z"] == pytest.approx(2.0, abs=1e-3)


def test_score_profile_course_filter_selects_instead_of_masking_with_minus_inf(store: Store) -> None:
    """★ 课程过滤必须是**选取**，不能照抄 `top_score()` 的 `where(mask, scores, -inf)`。

    取最大值时 -inf 无所谓，算均值标准差时它会把统计量彻底带偏（变成 -inf
    或者一个没有意义的大负数）。`bench/bench_recall.py --course` 走的就是这条路。
    """
    a = store.upsert_course("编译原理")
    b = store.upsert_course("操作系统")
    da = _new_doc(store, a.course_id, "a.pdf")
    db = _new_doc(store, b.course_id, "b.pdf")
    _ingest(store, a.course_id, da, [_unit(1, 0), _unit(0, 1)], filename="a.pdf")
    _ingest(store, b.course_id, db, [_unit(0, 1), _unit(0, 1), _unit(0, 1)],
            filename="b.pdf")

    idx = VectorIndex(store)
    only_a = idx.score_profile(_unit(1, 0), course_id=a.course_id)
    whole = idx.score_profile(_unit(1, 0))

    assert only_a is not None and whole is not None
    assert only_a["n"] == 2          # 只剩 a 课程那两块
    assert only_a["mean"] > -1       # -inf 会在这里露馅
    # b 课程那三块和查询毫不相关（分数 0），把全库均值往下拽
    assert whole["mean"] < only_a["mean"]


def test_score_profile_on_a_flat_distribution_does_not_divide_by_zero(store: Store) -> None:
    """全库分数一模一样时标准差是 0，z 不能除爆。

    这不是假想：资料只有一份、或者查询和库里所有块的相关性完全相同
    （比如库里就一块），都会走到这里。`z` 此时没有意义，取 0。
    """
    course = store.upsert_course("编译原理")
    doc = _new_doc(store, course.course_id)
    _ingest(store, course.course_id, doc, [_unit(1, 0), _unit(1, 0), _unit(1, 0)])

    profile = VectorIndex(store).score_profile(_unit(0, 1))

    assert profile is not None
    assert profile["std"] == pytest.approx(0.0, abs=1e-9)
    assert profile["lift"] == pytest.approx(0.0, abs=1e-6)
    assert profile["z"] == 0.0


# ── 并发 ────────────────────────────────────────────────────────────


def test_concurrent_searches_share_one_reload(store: Store) -> None:
    """★ 两个并发搜索不能各自 materialize 一份矩阵。

    5 万块 × 1024 维 × float32 = 205MB，两份就吃掉整个内存预算。
    """
    course = store.upsert_course("编译原理")
    doc = _new_doc(store, course.course_id)
    _ingest(store, course.course_id, doc, [_unit(1, i / 100) for i in range(30)])

    idx = VectorIndex(store)
    loads = {"n": 0}
    real_load = store.load_matrix_rows
    barrier = threading.Barrier(6)

    def counting_load(*a, **kw):
        loads["n"] += 1
        return real_load(*a, **kw)

    store.load_matrix_rows = counting_load  # type: ignore[method-assign]

    errors: list[BaseException] = []

    def worker() -> None:
        try:
            barrier.wait(timeout=10)
            idx.search(_unit(1, 0), top_k=5)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            store.close()

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)

    assert not errors, f"并发搜索出错了：{errors!r}"
    assert loads["n"] == 1, f"矩阵被重复加载了 {loads['n']} 次"


def test_search_is_safe_while_ingesting(store: Store) -> None:
    """入库的同时搜索不能炸——这正是老师上传完立刻搜的真实场景。"""
    course = store.upsert_course("编译原理")
    doc = _new_doc(store, course.course_id)
    _ingest(store, course.course_id, doc, [_unit(1, 0)])

    idx = VectorIndex(store)
    stop = threading.Event()
    errors: list[BaseException] = []

    def searcher() -> None:
        try:
            while not stop.is_set():
                idx.search(_unit(1, 0), top_k=3)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            store.close()

    def ingester() -> None:
        try:
            for n in range(15):
                d = _new_doc(store, course.course_id, f"w{n}.pdf")
                _ingest(store, course.course_id, d, [_unit(1, 0)], filename=f"w{n}.pdf")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            store.close()

    s = threading.Thread(target=searcher)
    w = threading.Thread(target=ingester)
    s.start()
    w.start()
    w.join(timeout=30)
    stop.set()
    s.join(timeout=10)

    assert not errors, f"边入库边搜索炸了：{errors!r}"
    assert len(idx.search(_unit(1, 0), top_k=20)) > 1
