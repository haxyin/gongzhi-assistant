"""BGE-M3 (ONNX int8) 在盒子上的内存与延迟实测。

为什么单独写这个：盒子可用内存只有 5.2GB，知识库要同时装下
嵌入模型 + OCR + 文档解析 + Web 应用，**能不能装得下决定了架构**。
先把数字量出来，再决定是常驻还是按需加载。

跑法（盒子上的 venv）：
    venv/bin/python bench/bench_embed.py
"""

from __future__ import annotations

import statistics
import sys
import time

import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer

MODEL_DIR = "/home/inspur/gongzhi/models/bge-m3"
ONNX_PATH = f"{MODEL_DIR}/onnx/model_int8.onnx"
TOKENIZER_PATH = f"{MODEL_DIR}/tokenizer.json"

MAX_LEN = 512


# ── 内存读数 ───────────────────────────────────────────────────────────
def rss_mb() -> float:
    """当前常驻内存。"""
    with open("/proc/self/status") as f:
        for line in f:
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) / 1024
    return 0.0


def peak_mb() -> float:
    """进程历史峰值常驻内存。**这才是决定会不会 OOM 的数字**，
    因为 ONNX 推理过程中会有临时张量，用完后 RSS 会回落。"""
    with open("/proc/self/status") as f:
        for line in f:
            if line.startswith("VmHWM:"):
                return int(line.split()[1]) / 1024
    return 0.0


def mem(label: str) -> None:
    print(f"  {label:<34} RSS {rss_mb():7.1f} MB   峰值 {peak_mb():7.1f} MB")


# ── 编码 ───────────────────────────────────────────────────────────────
def embed_batch(
    sess: ort.InferenceSession,
    tok: Tokenizer,
    texts: list[str],
) -> np.ndarray:
    """BGE-M3 的 dense 向量 = 最后一层隐状态做**带掩码的平均池化**，再 L2 归一化。

    池化必须按 attention_mask 加权：pad 出来的位置隐状态是有值的，
    直接全局平均会把它们算进去，向量就偏了。
    """
    tok.enable_truncation(max_length=MAX_LEN)
    tok.enable_padding()  # 按 batch 内最长对齐

    encs = tok.encode_batch(texts)
    input_ids = np.array([e.ids for e in encs], dtype=np.int64)
    attention_mask = np.array([e.attention_mask for e in encs], dtype=np.int64)

    last_hidden = sess.run(
        ["last_hidden_state"],
        {"input_ids": input_ids, "attention_mask": attention_mask},
    )[0]

    mask = attention_mask[:, :, None].astype(np.float32)  # (B, L, 1)
    summed = (last_hidden * mask).sum(axis=1)
    counts = np.clip(mask.sum(axis=1), 1e-9, None)
    pooled = summed / counts

    norms = np.linalg.norm(pooled, axis=1, keepdims=True)
    return pooled / np.clip(norms, 1e-12, None)


def timed(fn, *a, **kw):
    t0 = time.perf_counter()
    out = fn(*a, **kw)
    return out, (time.perf_counter() - t0) * 1000


# ── 语料：贴近真实场景 ─────────────────────────────────────────────────
QUERY = "《编译原理》第三章词法分析的教学目标是什么？"

CHUNK = (
    "第三章 词法分析。教学目标：一、掌握词法分析器的功能与在编译器中的位置，"
    "理解它如何把字符流转换为记号流；二、掌握正规式与有限自动机的等价关系，"
    "能够根据正规式手工构造 NFA，再用子集构造法转换为 DFA，最后做 DFA 最小化；"
    "三、了解 Lex 等词法分析器生成工具的使用方法。教学重点：正规式到 DFA 的转换过程。"
    "教学难点：子集构造法中 ε-闭包的计算，学生容易漏掉 ε 边导致状态集合不完整。"
    "课堂互动设计：给出正规式 (a|b)*abb，让学生在纸上逐步构造 NFA 与 DFA，"
    "请两位同学上台写出状态转换表，教师现场点评易错点。"
    "时间分配：导入 5 分钟，正规式与 NFA 20 分钟，子集构造法 15 分钟，小结 5 分钟。"
)


def main() -> int:
    print("=" * 66)
    print("BGE-M3 int8 · 盒子实测")
    print("=" * 66)
    print(f"  CPU 核数 {len(ort.get_available_providers())} 个 provider 可用")
    mem("进程基线")

    print()
    print("── 加载模型 ──")
    t0 = time.perf_counter()
    so = ort.SessionOptions()
    so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    sess = ort.InferenceSession(ONNX_PATH, so, providers=["CPUExecutionProvider"])
    load_s = time.perf_counter() - t0
    print(f"  加载耗时 {load_s:.1f} 秒")
    mem("加载后")

    tok = Tokenizer.from_file(TOKENIZER_PATH)

    print()
    print("── 预热（第一次推理含内存分配与算子选择，必须排除）──")
    _, warm_ms = timed(embed_batch, sess, tok, [QUERY])
    print(f"  首次推理 {warm_ms:.0f} ms")
    mem("预热后")

    print()
    print("── 查询向量（短文本，老师提问走这条路）──")
    q_times = []
    for _ in range(20):
        vec, ms = timed(embed_batch, sess, tok, [QUERY])
        q_times.append(ms)
    print(f"  维度 {vec.shape}")
    print(f"  延迟 中位 {statistics.median(q_times):.0f} ms"
          f"  最小 {min(q_times):.0f}  最大 {max(q_times):.0f}")
    mem("查询之后")

    print()
    print("── 文档切块（约 450 字，入库时走这条路）──")
    d_times = []
    for _ in range(10):
        _, ms = timed(embed_batch, sess, tok, [CHUNK])
        d_times.append(ms)
    print(f"  延迟 中位 {statistics.median(d_times):.0f} ms"
          f"  最小 {min(d_times):.0f}  最大 {max(d_times):.0f}")
    print(f"  → 入 1000 个切块约需 {statistics.median(d_times) * 1000 / 1000 / 60:.1f} 分钟")
    mem("文档切块之后")

    print()
    print("── 批处理（入库时按批走）──")
    for bs in (4, 8):
        batch = [CHUNK] * bs
        _, ms = timed(embed_batch, sess, tok, batch)
        print(f"  batch={bs}  {ms:7.0f} ms   单条 {ms / bs:6.1f} ms")
    mem("批处理之后")

    print()
    print("── 检索质量自检（同一句话必须自相似最高）──")
    corpus = [QUERY, CHUNK, "今天的天气很好，适合去操场跑步。", "数据库的第三范式是什么？"]
    vecs = embed_batch(sess, tok, corpus)
    sims = vecs @ vecs[0]
    for text, s in zip(corpus, sims):
        print(f"  相似度 {s:6.3f}  {text[:28]}")

    print()
    print("=" * 66)
    print(f"  ★ 常驻内存峰值 {peak_mb():.0f} MB")
    print("=" * 66)
    return 0


if __name__ == "__main__":
    sys.exit(main())
