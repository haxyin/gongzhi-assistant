"""BGE-M3 嵌入。**跑在盒子上**，开发机上不装 onnxruntime（见 `edge/__init__.py`）。

## 两个实测出来的硬约束

**1. `intra_op_num_threads=6`，不是默认值。**
ONNX Runtime 默认按**逻辑核数**开线程。盒子的 CPU 是 AMD Ryzen 5 3501U，
4 物理核 / 8 线程的 Zen+。超线程在这类工作负载上互相抢资源，
实测显式设 6 比默认的 8 **快 1.7 倍**（切块 1104ms → 650ms）。
这是纯配置、零依赖的 1.7 倍，没有理由不用。

⚠️ 而且必须在 `InferenceSession(...)` **之前**设到 `SessionOptions` 上，
建完会话再改是无效的（`_final-bench.py` 的注释记着这个坑）。

**2. 会话全局唯一，且所有推理串行。**
一个 BGE-M3 会话约占 830MB。同时开 5 个 = 4GB+，直接把盒子打到 OOM、
SSH 被重置。见 `edge/_runtime.py`。

## 池化方式不能随手写

BGE-M3 的 dense 向量 = 最后一层隐状态做**带掩码的平均池化**，再 L2 归一化。
掩码是关键：`tokenizers` 的 padding 会给短句补到批内最长，
**补出来的位置隐状态是有值的**，直接全局平均会把它们算进去，向量就偏了。
"""

from __future__ import annotations

import os
import threading
from pathlib import Path

from ._runtime import INFERENCE_LOCK

# 模型目录。盒子上是 /home/inspur/gongzhi/models/bge-m3
def _default_model_dir() -> Path:
    env = os.environ.get("GONGZHI_BGE_M3")
    if env:
        return Path(env)
    return Path(__file__).resolve().parent.parent / "models" / "bge-m3"


DEFAULT_MODEL_DIR = _default_model_dir()

# 量化版优先：568MB → 约 140MB，质量损失在这个用途上测不出来。
_MODEL_CANDIDATES = ("onnx/model_int8.onnx", "onnx/model.onnx")
_TOKENIZER_CANDIDATES = ("tokenizer.json",)

MAX_LEN = 512          # BGE-M3 支持 8194，但 400 字的块只有 230–290 token
THREADS = 6            # ★ 见模块 docstring


class EmbedderError(RuntimeError):
    """模型不可用。带上**能直接照着做**的修复提示。"""


class Embedder:
    """BGE-M3 嵌入器。**懒加载 + 全局唯一会话 + 全局推理锁。"""

    def __init__(
        self,
        model_dir: Path | str | None = None,
        threads: int = THREADS,
        max_len: int = MAX_LEN,
    ) -> None:
        self.model_dir = Path(model_dir) if model_dir else DEFAULT_MODEL_DIR
        self.threads = threads
        self.max_len = max_len
        self._session = None
        self._tokenizer = None
        self._dim: int | None = None
        self._load_lock = threading.Lock()

    # ── 加载 ────────────────────────────────────────────────────

    def _resolve(self, candidates: tuple[str, ...], what: str) -> Path:
        for rel in candidates:
            path = self.model_dir / rel
            if path.is_file():
                return path
        tried = ", ".join(str(self.model_dir / c) for c in candidates)
        raise EmbedderError(
            f"找不到{what}。找过：{tried}\n"
            f"部署方法见 web/deploy.sh 的「模型供给」一节，"
            f"或用 GONGZHI_BGE_M3 环境变量指定目录。"
        )

    def _ensure_loaded(self) -> None:
        if self._session is not None:
            return
        with self._load_lock:
            if self._session is not None:
                return
            try:
                import onnxruntime as ort
                from tokenizers import Tokenizer
            except ImportError as exc:
                raise EmbedderError(
                    f"缺依赖：{exc.name}。在盒子上装本项目的 local extra："
                    'venv/bin/pip install -e ".[local]"'
                ) from exc

            model_path = self._resolve(_MODEL_CANDIDATES, "BGE-M3 模型")
            tok_path = self._resolve(_TOKENIZER_CANDIDATES, "BGE-M3 分词器")

            opts = ort.SessionOptions()
            # ★ 必须在建会话之前设，建完再改无效
            opts.intra_op_num_threads = self.threads
            opts.inter_op_num_threads = 1
            session = ort.InferenceSession(
                str(model_path), opts, providers=["CPUExecutionProvider"]
            )
            tokenizer = Tokenizer.from_file(str(tok_path))
            tokenizer.enable_truncation(max_length=self.max_len)
            tokenizer.enable_padding()

            self._dim = int(session.get_outputs()[0].shape[-1])
            self._tokenizer = tokenizer
            self._session = session  # 最后赋值，别的线程看到它时依赖已经齐了

    @property
    def dim(self) -> int:
        self._ensure_loaded()
        assert self._dim is not None
        return self._dim

    def is_available(self) -> bool:
        """模型文件在不在。**不加载模型**——首页状态卡片会调它，不能因此花 1.5 秒。"""
        try:
            self._resolve(_MODEL_CANDIDATES, "BGE-M3 模型")
            self._resolve(_TOKENIZER_CANDIDATES, "BGE-M3 分词器")
        except EmbedderError:
            return False
        return True

    # ── 推理 ────────────────────────────────────────────────────

    def encode(self, texts: list[str]) -> list[list[float]]:
        """一批文本 → 一批 L2 归一化的向量（list 而不是 ndarray）。

        返回 list 是刻意的：**调用方（存储层）不需要 import numpy**，
        直接 `pack()` 一下就能落库。numpy 只活在 `edge/index.py` 和这里。
        """
        if not texts:
            return []
        self._ensure_loaded()
        with INFERENCE_LOCK:  # ★ 全进程串行，见 edge/_runtime.py
            return self._encode_locked(texts)

    def encode_one(self, text: str) -> list[float]:
        """单条。检索路径用它——查询只有 86ms，不值得为它攒批。"""
        out = self.encode([text])
        return out[0]

    def _encode_locked(self, texts: list[str]) -> list[list[float]]:
        import numpy as np

        assert self._session is not None and self._tokenizer is not None

        encodings = self._tokenizer.encode_batch(texts)
        input_ids = np.array([e.ids for e in encodings], dtype=np.int64)
        attention_mask = np.array([e.attention_mask for e in encodings], dtype=np.int64)

        hidden = self._session.run(
            ["last_hidden_state"],
            {"input_ids": input_ids, "attention_mask": attention_mask},
        )[0]

        # ★ 带掩码的平均池化：pad 出来的位置隐状态是有值的，
        #   直接全局平均会把它们算进去，向量就偏了。
        mask = attention_mask[:, :, None].astype(np.float32)
        summed = (hidden * mask).sum(axis=1)
        counts = np.clip(mask.sum(axis=1), 1e-9, None)
        pooled = summed / counts

        # L2 归一化之后，余弦相似度 = 点积，检索那边一次矩阵乘就够
        norms = np.linalg.norm(pooled, axis=1, keepdims=True)
        normalized = pooled / np.clip(norms, 1e-12, None)
        return [[float(x) for x in row] for row in normalized]


_embedder: Embedder | None = None
_embedder_lock = threading.Lock()


def get_embedder() -> Embedder:
    """进程内唯一的嵌入器。

    ★ 单例是**内存约束**，不是省事：一个会话 830MB，
    每次调用新建一个的话，几个并发的上传就能把盒子打到 OOM。
    """
    global _embedder
    if _embedder is None:
        with _embedder_lock:
            if _embedder is None:
                _embedder = Embedder()
    return _embedder
