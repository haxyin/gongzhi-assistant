"""接口层 + **真** `KnowledgeBase` 的端到端：上传 → 解析 → 切块 → 向量化 → 检索 → 带引用答疑。

## 为什么 `test_kb_api.py` 那些假服务还不够

假服务是我**照着接口文档**写的。如果真实现的 `allocate_upload` 返回的形状、
`commit_upload` 的参数顺序、`record.note` 的存在与否跟我的理解不一样，
那些测试会**全部通过**，而线上第一次上传就炸。

所以这个文件用真的 `KnowledgeBase` + 真的 `edge/store.py` + 真的 `edge/parse.py`
（txt 分支）+ 真的 `edge/index.py`（numpy 在 dev 里是装的），
只把**模型**换成假的：嵌入器和生成器都注入。

这样整条 M1 链路（除了 BGE-M3 与 OCR 本身）在开发机上就能跑完，
耗时是**秒级**——如果需要几十秒，说明模型没被换掉。
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from contracts.kb import IngestState
from edge.ingest import KnowledgeBase
from interfaces.kb_service import set_kb_service
from web.backend.app import app

DIM = 8

# 讲义正文。**要够长**：`edge/parse.py` 的 `MIN_USEFUL_CHARS` 会挡下抽不出字的文件，
# 太短也切不出块。
LECTURE = (
    "第三章 词法分析\n\n"
    "词法分析把字符流转换为记号流。它负责识别标识符、关键字、常量与运算符，"
    "并把它们在源文件中的位置一并记录下来，供后续阶段报错时定位。\n\n"
    "最长匹配原则：当多条规则都能匹配当前位置时，取匹配长度最大的那条。"
    "这条规则让 a+++b 解析成 a++ + b，而不是 a + ++b。\n"
)


class FixedEmbedder:
    """所有文本都给同一个单位向量。

    ★ 刻意的「傻」实现：这里的目的是验证**流水线接得通**，不是验证语义相关性。
    所有文本向量相同 → 余弦相似度恒为 1.0 → 稳稳越过 `MIN_SIMILARITY` 那道闸门，
    于是「上传后能不能搜到」这个问题的答案只取决于链路，不取决于模型好坏。
    真正的语义检索由 `tests/test_kb_ask.py` 用按关键词出向量的假嵌入器测。
    """

    def encode(self, texts):
        return [[1.0] + [0.0] * (DIM - 1) for _ in texts]

    def encode_one(self, text: str):
        return [1.0] + [0.0] * (DIM - 1)

    def is_available(self) -> bool:
        return True


@pytest.fixture()
def kb(tmp_path: Path):
    """真 KnowledgeBase，假模型。数据目录在 tmp_path 下。"""
    prompts: list[str] = []

    def generator(prompt: str) -> str:
        prompts.append(prompt)
        return "词法分析把字符流转换为记号流。[1]"

    service = KnowledgeBase(
        embedder=FixedEmbedder(), generator=generator, data_dir=tmp_path
    )
    set_kb_service(service)
    yield service, prompts
    # ★ 必须停掉：worker 是 daemon 线程，留着会跨测试继续跑
    service.stop()
    set_kb_service(None)


def wait_for(service: KnowledgeBase, doc_id: str, timeout: float = 30.0):
    """等文档跑完流水线。★ 必须有超时——不然卡住时是整个测试套件挂死。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        doc = service.get_document(doc_id)
        if doc is not None and doc.state in (IngestState.READY, IngestState.FAILED):
            return doc
        time.sleep(0.05)
    raise AssertionError(f"{doc_id} 在 {timeout}s 内没跑完，state 停在中间态")


def test_the_whole_m1_loop_through_http(kb) -> None:
    """★ 一条测试走完整个 M1：传一份讲义 → 等它 ready → 搜得到 → 问得出带引用的答案。

    `with TestClient(app)` 是必须的：lifespan 在这时才跑，
    而入库 worker 正是由 lifespan 启动的（少了它文档永远停在 pending）。
    """
    service, prompts = kb

    with TestClient(app) as client:
        # ── 1. 上传 ──
        resp = client.post(
            "/api/kb/documents",
            data={"course_name": "编译原理"},
            files=[("files", ("第三章讲义.txt", LECTURE.encode("utf-8"), "text/plain"))],
        )
        assert resp.status_code == 202, resp.text
        body = resp.json()
        doc_id = body["accepted"][0]["doc_id"]
        course_id = body["course_id"]

        # ── 2. 后台跑完流水线 ──
        record = wait_for(service, doc_id)
        assert record.state is IngestState.READY, record.error
        assert record.chunk_count > 0, "解析出来了却没有切块"

        # ── 3. 列表接口能看见它，且块数与库里一致 ──
        listed = client.get("/api/kb/documents").json()["documents"]
        assert [d["doc"]["doc_id"] for d in listed] == [doc_id]
        assert listed[0]["state"] == "ready"
        assert listed[0]["chunk_count"] == record.chunk_count

        # ── 4. 切块预览：老师要能看见「切成了什么样」 ──
        detail = client.get(f"/api/kb/documents/{doc_id}?preview=3").json()
        assert detail["chunks"], "详情接口没给出切块预览"
        assert "词法分析" in detail["chunks"][0]["text"]
        assert detail["chunks"][0]["locator"], "切块没有定位串，引用就指不回原文"

        # ── 5. 检索 ──
        hits = client.post(
            "/api/kb/search", json={"query": "最长匹配", "course_id": course_id}
        ).json()["hits"]
        assert hits, "刚入库的资料搜不到"
        assert hits[0]["doc_title"] == "第三章讲义.txt"
        assert hits[0]["score"] == pytest.approx(1.0, abs=1e-6)
        assert "第三章" in hits[0]["chunk"]["text"] or "词法分析" in hits[0]["chunk"]["text"]

        # ── 6. 答疑：必须有引用，且生成器看到的提示词里带着资料原文 ──
        answer = client.post(
            "/api/kb/ask", json={"question": "词法分析是做什么的", "course_id": course_id}
        ).json()
        assert answer["answered"] is True, answer["refusal_reason"]
        assert answer["citations"], "answered=True 却没有引用——引用闸门失效"
        assert answer["citations"][0]["source_title"] == "第三章讲义.txt"
        assert "词法分析" in answer["citations"][0]["snippet"]
        assert prompts, "生成器一次都没被调用"
        assert "词法分析" in prompts[0], "拼给模型的提示词里没有资料原文"

        # ── 7. 删除：行、块，以及落盘的原件 ──
        stored = Path(record.doc.uri)
        assert stored.exists()
        assert client.delete(f"/api/kb/documents/{doc_id}").json()["deleted"] is True
        assert service.get_document(doc_id) is None
        assert not stored.exists(), "原件没跟着删掉——那是学生的照片或者授权资料"


def test_a_question_the_material_cannot_answer_is_refused(kb) -> None:
    """★ 真链路下的拒答：库里只有一份讲义，问别的东西必须 `answered=False`。

    `FixedEmbedder` 让所有相似度都是 1.0，所以这里考的不是相似度闸门，
    而是**别的东西**：空的查询、以及拼不出提示词的情况都该被挡住，
    绝不能让模型凭空作答。
    """
    service, prompts = kb

    with TestClient(app) as client:
        resp = client.post(
            "/api/kb/documents",
            data={"course_name": "编译原理"},
            files=[("files", ("讲义.txt", LECTURE.encode("utf-8"), "text/plain"))],
        )
        doc_id = resp.json()["accepted"][0]["doc_id"]
        wait_for(service, doc_id)

        blank = client.post("/api/kb/ask", json={"question": "   "}).json()
        assert blank["answered"] is False
        assert blank["refusal_reason"]
        assert prompts == [], "空问题也去调了模型"

        # 空库（换一门没资料的课）也必须拒答并告诉老师下一步
        empty = client.post(
            "/api/kb/ask", json={"question": "什么是词法分析", "course_id": "没这门课"}
        ).json()
        assert empty["answered"] is False
        assert "知识库" in empty["refusal_reason"]
        assert prompts == [], "库里没资料却也去调了模型"
