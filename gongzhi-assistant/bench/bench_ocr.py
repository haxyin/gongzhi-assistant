"""OCR 在盒子上的内存与延迟实测。

用 RapidOCR（PP-OCRv4 的 ONNX 版）而不是 PaddleOCR：
PaddlePaddle 的运行时本身就 1GB 起步，盒子扛不住；
RapidOCR 只有 ONNX 模型（约 15MB）+ onnxruntime，而 onnxruntime 嵌入模型那边已经在用了，
**同一个进程里共用一份运行时**，这才是它真正省内存的地方。

测试图用 Noto CJK 渲染成一份贴近真实作业页的样子，
再缩放+压缩一次模拟手机拍的照片（真实照片一定比渲染图难）。
"""

from __future__ import annotations

import statistics
import time

import numpy as np
from PIL import Image, ImageDraw, ImageFont

OUT = "/home/inspur/gongzhi/bench/_bench_ocr.png"
FONT_CANDIDATES = [
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
    "/usr/share/fonts/truetype/arphic/uming.ttc",
]

PAGE = """第三章 词法分析  课后作业

班级：计算机 2201    姓名：张伟    学号：20220114

一、简答题（每题 10 分）

1. 简述词法分析器在编译过程中的作用，以及它与语法分析器的接口形式。
   答：词法分析器读入源程序的字符流，输出记号流交给语法分析器。
   接口形式有两种：一是词法分析器作为独立的一遍，二是作为语法分析器的子程序被调用。

2. 什么是正规式？它与有限自动机之间是什么关系？
   答：正规式是描述记号模式的形式化工具。任何正规式都可以构造出等价的 NFA，
   任何 DFA 也都可以写出等价的正规式，两者描述能力相同。

二、计算题（每题 20 分）

3. 将正规式 (a|b)*abb 转换为 DFA。
   解：先构造 NFA，再用子集构造法确定化。
   初始状态集合为 ε-closure({0}) = {0,1,2,4,7}，记为 A。
   对 A 求 a 的转移：{3,8} 的 ε-闭包为 {1,2,3,4,6,7,8}，记为 B。
   对 A 求 b 的转移：{5} 的 ε-闭包为 {1,2,4,5,6,7}，记为 C。
   依次类推，最终得到 4 个状态，其中含 10 的状态为终态。

三、判断题（每题 5 分）

4. 一个 DFA 可以没有终态。（  ×  ）
5. 子集构造法得到的状态数一定等于原 NFA 的状态数。（  ×  ）
"""


# ── 内存读数（同 bench_embed，复制一份让两个脚本能独立跑）────────────
def _read_status(key: str) -> float:
    with open("/proc/self/status") as f:
        for line in f:
            if line.startswith(key):
                return int(line.split()[1]) / 1024
    return 0.0


def rss_mb() -> float:
    return _read_status("VmRSS:")


def peak_mb() -> float:
    return _read_status("VmHWM:")


def mem(label: str) -> None:
    print(f"  {label:<30} RSS {rss_mb():7.1f} MB   峰值 {peak_mb():7.1f} MB")


def make_page() -> Image.Image:
    font_path = next((p for p in FONT_CANDIDATES if __import__("os").path.exists(p)), None)
    if font_path is None:
        raise SystemExit("盒子上找不到中文字体，造不出测试图")
    print(f"  字体 {font_path}")

    W, H = 1000, 1500
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    title_font = ImageFont.truetype(font_path, 26)
    body_font = ImageFont.truetype(font_path, 20)

    y = 40
    for line in PAGE.split("\n"):
        f = title_font if line.startswith("第三章") else body_font
        d.text((50, y), line, fill="black", font=f)
        y += 34
    return img


def degrade(img: Image.Image) -> Image.Image:
    """模拟手机拍的：缩小再放大（糊）+ 压成 JPEG 再读回（噪）。"""
    import io

    small = img.resize((img.width // 2, img.height // 2), Image.BILINEAR)
    back = small.resize(img.size, Image.BILINEAR)
    buf = io.BytesIO()
    back.save(buf, "JPEG", quality=55)
    buf.seek(0)
    return Image.open(buf).convert("RGB")


def main() -> int:
    print("=" * 66)
    print("RapidOCR · 盒子实测")
    print("=" * 66)
    mem("进程基线（仅 numpy+PIL）")

    print()
    print("── 加载 OCR 引擎 ──")
    t0 = time.perf_counter()
    from rapidocr_onnxruntime import RapidOCR

    ocr = RapidOCR()
    print(f"  加载耗时 {time.perf_counter() - t0:.1f} 秒")
    mem("引擎就绪")

    print()
    print("── 造测试图 ──")
    clean = make_page()
    photo = degrade(clean)
    clean.save(OUT)
    photo.save(OUT.replace(".png", "_photo.jpg"))
    print(f"  清晰图 {clean.size}   拍照模拟图 {photo.size}")

    print()
    print("── 识别 ──")
    for label, im in (("清晰扫描件", clean), ("拍照模拟", photo)):
        arr = np.array(im)
        t0 = time.perf_counter()
        result, elapse = ocr(arr)
        total_ms = (time.perf_counter() - t0) * 1000
        n = len(result) if result else 0
        print(f"  {label}  首次 {total_ms:7.0f} ms   检出 {n} 行")
        mem(f"{label}之后")

    print()
    print("── 稳定延迟（清晰图，跑 8 次）──")
    arr = np.array(clean)
    times = []
    for _ in range(8):
        t0 = time.perf_counter()
        result, _ = ocr(arr)
        times.append((time.perf_counter() - t0) * 1000)
    print(f"  中位 {statistics.median(times):.0f} ms"
          f"   最小 {min(times):.0f}   最大 {max(times):.0f}")
    mem("稳定态")

    print()
    print("── 识别内容抽查（看认没认对）──")
    if result:
        texts = [r[1] for r in result]
        for t in texts[:6]:
            print(f"    {t}")
        joined = "".join(texts)
        for probe in ["词法分析", "子集构造法", "张伟", "20220114", "编译"]:
            print(f"    {'✓' if probe in joined else '✗'} 命中「{probe}」")

    print()
    print("=" * 66)
    print(f"  ★ 峰值内存 {peak_mb():.0f} MB")
    print("=" * 66)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
