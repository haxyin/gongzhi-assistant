"""RapidOCR 封装。**跑在盒子上**，开发机上不装 rapidocr（见 `edge/__init__.py`）。

## 为什么是 RapidOCR 而不是 PaddleOCR

`edge/bench_ocr.py` 的结论：PaddleOCR 运行时 1GB 起步，盒子只有 8GB 还要留
给 BGE-M3（830MB）和系统本身。RapidOCR 走 onnxruntime，同一套 PP-OCRv4 权重，
常驻内存小一个量级。**这不是「快一点」，是「能不能同时活着」的区别。**

## 延迟构成（实测，4 核 8 线程，`intra_op_num_threads=6`）

| 阶段 | 耗时 |
|---|---|
| det（检测框） | 0.9 s |
| cls（方向分类） | 42 ms |
| rec（识别文字） | **4.5 s** |
| 合计 | **5.2 s / 页** |

`rec` 占 87%，所以优化只能打在 `rec_batch_num` 上；`cls` 只有 42ms，
**不值得为省这点时间去掉它**——去掉之后倒置的扫描页会整页认成乱码。

## 会话唯一 + 全局锁

RapidOCR 内部自己建 det / cls / rec 三个 onnxruntime 会话，
**它们不经过 `edge/embedder.py` 的锁**。所以必须共用 `edge/_runtime.py`
里那一把全局锁，否则搜索查询会和 OCR 真并发跑起来，内存顶到 8GB 的边。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from pathlib import Path

from ._runtime import INFERENCE_LOCK

# ★ 同 embedder：默认值按逻辑核数（8）开线程，在 4C/8T 的 Zen+ 上实测慢 1.55 倍
THREADS = 6

# 单张图最长边超过这个值就先缩。老师用手机拍的作业照动辄 4000px 宽，
# 不缩的话 det 阶段会慢到十几秒，而识别精度几乎不变
# （PP-OCRv4 的训练分辨率在 960 附近）。
MAX_SIDE = 1600


class OcrError(RuntimeError):
    """OCR 不可用。带上能照着做的修复提示。"""


@dataclass
class OcrLine:
    """一行识别结果。`box` 是四点多边形，用于将来做版面还原。"""

    text: str
    score: float
    box: list[list[float]] = field(default_factory=list)


@dataclass
class OcrResult:
    lines: list[OcrLine] = field(default_factory=list)
    elapsed: float = 0.0

    @property
    def text(self) -> str:
        """按行拼成纯文本。**用换行而不是空格连**——
        下游 `edge/chunk.py` 靠换行判断段落边界，拿空格连会把段落拍平。"""
        return "\n".join(line.text for line in self.lines)

    @property
    def char_count(self) -> int:
        return sum(len(line.text) for line in self.lines)

    def mean_score(self) -> float:
        if not self.lines:
            return 0.0
        return sum(line.score for line in self.lines) / len(self.lines)


class Ocr:
    """RapidOCR 封装。**懒加载 + 全局唯一会话 + 全局推理锁。"""

    def __init__(self, threads: int = THREADS, max_side: int = MAX_SIDE) -> None:
        self.threads = threads
        self.max_side = max_side
        self._engine = None
        self._load_lock = threading.Lock()

    # ── 加载 ────────────────────────────────────────────────────

    def _ensure_loaded(self) -> None:
        if self._engine is not None:
            return
        with self._load_lock:
            if self._engine is not None:
                return
            try:
                from rapidocr_onnxruntime import RapidOCR
            except ImportError as exc:
                raise OcrError(
                    f"缺依赖：{exc.name}。在盒子上装本项目的 local extra："
                    'venv/bin/pip install -e ".[local]"'
                ) from exc

            # 三个内部会话都在这一步建好，之后 __call__ 不再建会话
            self._engine = RapidOCR(intra_op_num_threads=self.threads)

    def is_available(self) -> bool:
        """**不加载模型**——状态接口会调它，不能因此花几百毫秒。"""
        try:
            import rapidocr_onnxruntime  # noqa: F401
        except ImportError:
            return False
        return True

    # ── 推理 ────────────────────────────────────────────────────

    def read(self, image: Path | str | bytes) -> OcrResult:
        """识别一张图。返回**永远不为 None**，无文字时是空结果。

        ⚠️ 不要直接 `return self._engine(img)`——RapidOCR 在没有检测到任何
        文字框时返回 `(None, elapse)`，调用方拿到 `None` 再去 `[0]` 就是
        一个 TypeError。空结果要在这里吃掉。
        """
        self._ensure_loaded()
        with INFERENCE_LOCK:  # ★ 全进程串行，见 edge/_runtime.py
            return self._read_locked(image)

    def read_many(self, images: list[Path]) -> list[OcrResult]:
        """多页。**整批持锁**，不是每页各自取一次——
        每页都去抢一次锁的话，中间会被搜索插进来，等于放弃了串行。
        调用方负责在页数上设上限（见 `edge/parse.py` 的 `pdfinfo` 查询）。
        """
        if not images:
            return []
        self._ensure_loaded()
        with INFERENCE_LOCK:
            return [self._read_locked(p) for p in images]

    def _read_locked(self, image: Path | str | bytes) -> OcrResult:
        assert self._engine is not None
        prepared = self._prepare(image)
        raw, elapsed = self._engine(prepared)
        # elapsed 在 1.4.x 里是每阶段的秒数列表；版本间形状不稳，取总和但容错
        seconds = float(sum(elapsed)) if elapsed else 0.0
        if not raw:
            return OcrResult(lines=[], elapsed=seconds)
        return OcrResult(
            lines=[
                OcrLine(text=str(item[1]), score=float(item[2]), box=_as_box(item[0]))
                for item in raw
                if len(item) >= 3 and str(item[1]).strip()
            ],
            elapsed=seconds,
        )

    def _prepare(self, image: Path | str | bytes):
        """传路径就给路径（省一次解码），只有确实过大才解码缩放。

        ⚠️ 缩放需要 PIL。**只在真的要缩的时候才 import**——
        大多数输入（`pdftoppm` 出来的页图，我们已经按 200 DPI 控好尺寸）
        走不到这一支，也就不需要 Pillow 在场。
        """
        if isinstance(image, bytes):
            return image
        path = Path(image)
        if not path.is_file():
            raise OcrError(f"图片不存在：{path}")
        if not self._too_big(path):
            return str(path)

        try:
            import numpy as np
            from PIL import Image
        except ImportError as exc:  # pragma: no cover - 盒子上必然装齐
            raise OcrError(
                f"图片超过 {self.max_side}px 需要缩图，但缺依赖：{exc.name}。"
                'venv/bin/pip install -e ".[local]"'
            ) from exc

        with Image.open(path) as im:
            im = im.convert("RGB")
            scale = self.max_side / max(im.size)
            size = (max(1, int(im.width * scale)), max(1, int(im.height * scale)))
            resized = im.resize(size, Image.LANCZOS)
            return np.asarray(resized)

    def _too_big(self, path: Path) -> bool:
        """只读文件头拿尺寸，**不解码整张图**。"""
        try:
            from PIL import Image
        except ImportError:
            return False  # 没 PIL 就没法判断，交给 RapidOCR 自己处理
        try:
            with Image.open(path) as im:
                return max(im.size) > self.max_side
        except Exception:
            return False


def _as_box(raw) -> list[list[float]]:
    """把 RapidOCR 的检测框规整成 `[[x, y], ...]`。

    它返回的是 ndarray，直接塞进 Pydantic 模型会因为不是原生 list 而报错；
    而且我们**不把 OCR 结果存库**（`Chunk` 里没有 box 字段），
    这个值只用于调试和版面还原，格式不稳不影响主链路。
    """
    try:
        return [[float(p[0]), float(p[1])] for p in raw]
    except Exception:
        return []


_ocr: Ocr | None = None
_ocr_lock = threading.Lock()


def get_ocr() -> Ocr:
    """进程内唯一的 OCR。

    ★ 单例是**内存约束**：RapidOCR 内部三个会话，每次新建都重新加载权重，
    几个并发上传就能把 8GB 的盒子顶爆。
    """
    global _ocr
    if _ocr is None:
        with _ocr_lock:
            if _ocr is None:
                _ocr = Ocr()
    return _ocr
