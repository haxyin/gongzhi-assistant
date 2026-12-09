"""向量索引与暴力检索。**整个项目里唯一 import numpy 的地方**（而且是延迟 import）。

## 为什么是暴力检索

一位老师的全部资料约 5000 块 × 1024 维 float32 = **20 MB**，
一次全量点积约 **5 ms**。这比任何 ANN 都准——**精确检索，不是近似**。
课程/章节过滤就是 SQL `WHERE`，不需要 ANN 那种「带过滤的检索会掉召回」的坑。

天花板写在 `store.py` 的模块 docstring 里：约 5 万–10 万块。

## ★ 缓存失效：版本号必须在**加载之前**读

这是本文件最容易写错、也最难发现的一处。失效逻辑长这样：

    v = store.version        # ① 先读版本号
    m, chunks = load()       # ② 再加载（这里可能很慢，几十毫秒到几百毫秒）
    cache |= {m, chunks, version=v}   # ③ 用**①读到的** v 盖章

如果反过来——加载完再读版本号盖章——那么在 ② 期间落地的写入会被
「吸收」掉：缓存自称是最新的，却缺了那份新文档，而它会**一直缺到下一次
入库为止**，可能是几天。老师刚传完资料搜不到，只会认为功能坏了。

按上面的顺序写，② 期间有写入时 `cache.version < store.version`，
下一次搜索自然会重新加载。方向是「多加载一次」，不是「少看见一份」——
错了只会浪费几十毫秒，不会丢数据。
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Sequence

from contracts.kb import DEFAULT_TOP_K, Chunk, SearchHit

if TYPE_CHECKING:  # 只给类型检查用，运行时不 import
    from .store import Store


def pack(vector: object) -> bytes:
    """numpy 向量 → 落库的 BLOB。统一小端 float32。

    ⚠️ 盒子是 x86_64（小端），开发机也是。真换到大端平台的话
    这里要显式指定字节序，但那是换硬件时才会遇到的事。
    """
    import numpy as np

    return np.asarray(vector, dtype="<f4").tobytes()


def unpack(blob: bytes) -> object:
    """BLOB → numpy 向量。返回的是**只读视图**，不复制。"""
    import numpy as np

    return np.frombuffer(blob, dtype="<f4")


def is_available() -> bool:
    """这台机器有没有向量检索需要的依赖。

    `interfaces/kb_service.py` 用它判定要不要退回 `UnavailableKBService`。
    """
    try:
        import numpy  # noqa: F401
    except ImportError:
        return False
    return True


class _Cache:
    """一次加载出来的检索快照。"""

    __slots__ = ("matrix", "chunks", "titles", "courses", "version")

    def __init__(self, matrix: object, chunks: list[Chunk],
                 titles: list[str], version: int) -> None:
        self.matrix = matrix
        self.chunks = chunks
        self.titles = titles
        self.version = version
        # 课程过滤用的向量化掩码。在**加载时**建一次，
        # 而不是每次搜索都过一遍 Python 循环。
        import numpy as np

        self.courses = np.array([c.course_id for c in chunks], dtype=object)


class VectorIndex:
    """暴力检索索引。**线程安全**：两把锁各管一件事。

    - `_cache_lock` 只在读/换引用时持有，微秒级
    - `_reload_lock` 跨整个加载过程，保证并发搜索不会各自materialize 一份矩阵
      （5 万块 × 1024 维 × float32 = 205MB，两份就吃掉整个内存预算）
    """

    def __init__(self, store: "Store", max_per_doc: int = 2) -> None:
        self._store = store
        self._max_per_doc = max_per_doc
        self._cache: _Cache | None = None
        self._cache_lock = threading.Lock()
        self._reload_lock = threading.Lock()

    # ── 加载 ────────────────────────────────────────────────────

    def _load(self) -> _Cache:
        import numpy as np

        chunks, blobs, titles = self._store.load_matrix_rows()
        if not chunks:
            return _Cache(np.zeros((0, 0), dtype="<f4"), [], [], 0)

        dims = {len(b) // 4 for b in blobs}
        if len(dims) != 1:
            # 混了不同维度的向量说明换过嵌入模型而没重新入库。
            # 这个必须炸，不能静默取交集——那会让一部分资料**永远搜不到**，
            # 而表现上只是「检索质量差」，查起来极痛苦。
            raise RuntimeError(
                f"向量维度不一致：{sorted(dims)}。"
                "换过嵌入模型就必须重新入库全部资料（DELETE 后重传）"
            )

        # vstack 之后矩阵是 C 连续的，点积最快。
        # unpack 返回的是只读视图，vstack 会复制——正是我们要的。
        matrix = np.vstack([unpack(b) for b in blobs]).astype("<f4", copy=False)
        return _Cache(matrix, list(chunks), list(titles), 0)

    def _snapshot(self) -> _Cache:
        """取当前该用的快照，必要时重新加载。见模块 docstring 的顺序说明。

        ★ **只缓存「全部课程」这一份矩阵**，按课程过滤在 `_to_hits` 里做。
        不按课程各缓存一份，是为了让失效逻辑只有一条路径：
        每多一个缓存键，就多一处「有人忘了 bump」的机会（删文档之后
        某个课程的缓存还在吐已删的块）。过滤本身是免费的行扫描，
        而全量点积本来就只有 5ms。
        """
        # ① 先读版本号
        version = self._store.version

        cache = self._cache
        if cache is not None and cache.version == version:
            return cache

        with self._reload_lock:
            # 双重检查：等锁的这段时间别人可能已经加载好了
            cache = self._cache
            if cache is not None and cache.version == version:
                return cache
            fresh = self._load()
            # ③ 用 ① 读到的版本号盖章，**不是**加载完成后的
            fresh.version = version
            with self._cache_lock:
                self._cache = fresh
            return fresh

    def invalidate(self) -> None:
        """手动作废缓存。删文档之后调用，让下一次搜索重新加载。"""
        with self._cache_lock:
            self._cache = None

    # ── 检索 ────────────────────────────────────────────────────

    @property
    def size(self) -> int:
        """可检索的块数。**会触发一次加载**（缓存还没建的时候）。

        ⚠️ 这里以前写的是「缓存没建就返回 0」——那是在**撒谎**：库里明明有资料，
        而任何 `if index.size == 0: 跳过` 的调用方都会静默地什么也不干，
        还会打出一句「索引是空的」把排查引到「资料没入库」上去。
        2026-09-27 `bench/bench_recall.py` 就被它坑了一次：库里 8 份资料
        全是 `ready`，脚本却报「索引是空的」。

        代价和一次检索一样（就是 `search()` 第一步要做的加载），
        所以在热路径上别反复读它。
        """
        return len(self._snapshot().chunks)

    def search(
        self,
        query: object,
        top_k: int = DEFAULT_TOP_K,
        course_id: str | None = None,
        *,
        max_per_doc: int | None = None,
    ) -> list[SearchHit]:
        """按余弦相似度取 top-k。

        `query` 必须是**已经 L2 归一化**的向量（`edge/embedder.py` 的产出就是）。
        两边都归一化之后，余弦相似度 = 点积，一次矩阵乘就够。

        `max_per_doc` 覆盖实例上的同文档上限（默认 `None` = 用实例的）。
        ★ 为什么这个参数必须存在：上限是 **2**，而它是个**乘法因子**——
        一门课只有一份资料时（老师只传了一本教材／一份教案，很常见），
        这门课**任何查询、任何 `top_k` 都只能取回 2 条**。
        对答疑这是对的（不要同一段话的三个版本）；对**整门课规划**是致命的：
        模型拿 27 块里的 2 块去排 16 周，只能如实说「资料不足」。
        """
        import numpy as np

        cache = self._snapshot()
        if not cache.chunks:
            return []

        q = np.asarray(query, dtype="<f4").reshape(-1)
        if q.shape[0] != cache.matrix.shape[1]:
            raise ValueError(
                f"查询向量 {q.shape[0]} 维，索引是 {cache.matrix.shape[1]} 维——"
                "多半是用了和入库时不同的嵌入模型"
            )

        scores = cache.matrix @ q
        want = max(1, min(top_k, len(scores)))

        # ★ 课程过滤必须在**取候选之前**，用掩码把它压成 -inf。
        #
        # 反过来做（先取 top_k 个候选、再按课程筛掉）有个隐蔽的坏结果：
        # 目标课程的资料如果排得靠后，候选里可能**一条都不剩**，
        # 表现成「这门课明明有资料，就是搜不出东西」。
        # 想靠「多取几倍候选」绕过去也不行——倍数该多大取决于库里
        # 别的课程有多少资料，永远不够。
        if course_id is not None:
            mask = cache.courses == course_id
            if not mask.any():
                return []
            scores = np.where(mask, scores, -np.inf)

        # 候选池只从**有限**的分数里取：掩码留下的 -inf 是「不属于这门课」，
        # 不能让它进入结果（`SearchHit` 的取值下限是 -1，会直接校验失败）。
        pool = int(np.isfinite(scores).sum()) if course_id is not None else len(scores)
        per_doc = self._max_per_doc if max_per_doc is None else max(1, int(max_per_doc))
        # 池子取 `want × per_doc`：最坏情况下每个文档只放
        # `per_doc` 条出来，池子不够大就填不满 want 条。
        take = min(pool, want * per_doc)
        # argpartition 是 O(n)，比全排序快得多；取出来的再排一次
        top = np.argpartition(-scores, take - 1)[:take]
        top = top[np.argsort(-scores[top])]

        return self._to_hits(cache, scores, top, want, per_doc)

    def _to_hits(
        self,
        cache: _Cache,
        scores: object,
        order: Sequence[int],
        want: int,
        max_per_doc: int,
    ) -> list[SearchHit]:
        """候选下标 → 最终命中。课程已经在上游掩掉了，这里只做同文档去重。

        **为什么要去重**：重叠是切块时刻意做的（见 `edge/chunk.py`），
        副作用是相邻两块文本高度重合、分数也接近，于是 top-3 可能是
        同一段话的三个版本。对老师来说这就是「检索结果重复」。
        同文档最多留 `max_per_doc` 条，既能补上下文，又不会刷屏。
        """
        hits: list[SearchHit] = []
        per_doc: dict[str, int] = {}
        for i in order:
            i = int(i)
            chunk = cache.chunks[i]
            if per_doc.get(chunk.doc_id, 0) >= max_per_doc:
                continue
            per_doc[chunk.doc_id] = per_doc.get(chunk.doc_id, 0) + 1
            hits.append(
                SearchHit(
                    chunk=chunk,
                    score=round(float(scores[i]), 6),
                    doc_title=cache.titles[i],
                )
            )
            if len(hits) >= want:
                break
        return hits

    def top_score(self, query: object, course_id: str | None = None) -> float | None:
        """最高相似度。**门控判定用它**——低于 `MIN_SIMILARITY` 就必须拒答。

        ⚠️ 注意它和 `search()` 的差别：`search()` 会做同文档去重、
        可能跳过最高分那条（如果那份资料已经占了名额）。但门控要的是
        **库里真实存在的最高相似度**，不能被去重规则影响。
        索引为空时返回 None（调用方据此拒答，而不是拿 0.0 去比）。
        """
        import numpy as np

        cache = self._snapshot()
        if not cache.chunks:
            return None
        q = np.asarray(query, dtype="<f4").reshape(-1)
        if q.shape[0] != cache.matrix.shape[1]:
            raise ValueError(
                f"查询向量 {q.shape[0]} 维，索引是 {cache.matrix.shape[1]} 维"
            )
        scores = cache.matrix @ q
        if course_id is not None:
            mask = cache.courses == course_id
            if not mask.any():
                return None
            scores = np.where(mask, scores, -np.inf)
        return round(float(scores.max()), 6)

    def score_profile(
        self, query: object, course_id: str | None = None,
    ) -> dict[str, float | int] | None:
        """这次查询在**全库**上的分数分布：最高分、均值、标准差、块数。

        ★ **为什么会有这个方法**：绝对分数分不开「资料里有」和「资料里没有」——
        实测过，相关 0.709–0.852、无关 0.566–0.704，**两组重叠**
        （见 `contracts/kb.py` 的 `MIN_SIMILARITY`）。但**最高分比全库均值
        高多少**也许分得开：相关资料会有一个尖峰，无关资料整条分布是平的。

        这个量是**免费**的——`search()` 和 `top_score()` 每次都已经把整条
        分数向量算出来了，只是取完 top-k 就扔掉，这里只是把它留下来。

        返回里的两个「突出度」都刻意用了**整条分布**，而不是「top-k 末尾的分数」：
        后者的取值取决于库里有几份文档（`search()` 有同文档去重，
        文档少的时候 top-k 根本没取满），**跨库不可比**，做不了通用阈值。

        ⚠️ **它现在只用于测量**（`bench/bench_recall.py`），**没有接进任何门控**。
        要不要拿它当判据，得先量出两组到底分不分得开——先量分布，再决定改哪一层。
        """
        import numpy as np

        cache = self._snapshot()
        if not cache.chunks:
            return None
        q = np.asarray(query, dtype="<f4").reshape(-1)
        if q.shape[0] != cache.matrix.shape[1]:
            raise ValueError(
                f"查询向量 {q.shape[0]} 维，索引是 {cache.matrix.shape[1]} 维"
            )
        scores = cache.matrix @ q
        if course_id is not None:
            # 注意这里是**选取**不是 `where(..., -inf)`：算均值标准差时
            # 那些 -inf 会把统计量彻底带偏。
            mask = cache.courses == course_id
            if not mask.any():
                return None
            scores = scores[mask]

        n = int(scores.size)
        if n == 0:
            return None
        top = float(scores.max())
        mean = float(scores.mean())
        std = float(scores.std())
        return {
            "n": n,
            "top": round(top, 6),
            "mean": round(mean, 6),
            "std": round(std, 6),
            # 尖峰高度：最高分高出全库均值多少。
            "lift": round(top - mean, 6),
            # 标准分。均值和标准差取自同一批分数，等于自我标准化，
            # 所以它既跨库可比、也不受「这批问题的整体难度」影响。
            "z": round((top - mean) / std, 6) if std > 1e-9 else 0.0,
        }
