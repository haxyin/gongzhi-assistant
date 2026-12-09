"""字节 → 文本 —— 全仓**唯一**一处猜编码的地方。

## 为什么单独一个模块

原来这段逻辑是 `edge/parse.py` 里的 `_decode()`。名册/成绩导入也要解同样
的谜（老师从教务系统导出 CSV，编码看运气），但**不能让导入去 import
`edge.parse`**：`parse.py` 顶层带着 `pdftotext` / `soffice` 那一整套子进程
纪律和常量，其中「soffice 必须全局串行」是靠「入库只有一个 worker 线程」
这个拓扑保证的。导入发生在 Web 进程里，另一个线程——它一旦把 `parse`
拉进来，就等于把那份纪律也拉了进来，而它并不遵守。

所以把「猜编码」抽出来放这儿：纯标准库，谁都能用，不牵连任何外部工具。

## ★ 一个文件用哪种编码，是**猜**的，所以要把猜的结果说出来

`utf-8-sig` / `utf-8` / `gb18030` 依次试，三个都失败才宽容解码。宽容解码
（`errors="replace"`）会产出满屏 `�`——对课件 PDF 来说「读出大半总比
整份失败强」，对**名册**来说却是灾难：老师的四十个学生会静默变成四十个
名叫「�」的人。

同一份字节，两个调用方的容忍度不同，所以这里不做判断，**只如实报告**：
`decode_text_with_encoding()` 返回 `replaced` 标志，要不要因此报错由调用
方决定。`parse.py` 忽略它（照旧宽容），导入管线必须拒绝它。
"""

from __future__ import annotations

from typing import NamedTuple

#: 依次尝试的编码。
#:
#: ★ 顺序是有理由的，别调：
#:   - `utf-8-sig` 必须在 `utf-8` **之前**：它俩对 UTF-8 正文解出来一模一样，
#:     差别只在 BOM。反过来先试 `utf-8`，BOM 会作为 `﻿` 留在正文开头，
#:     于是 CSV 第一列表头读出来是 `"﻿学号"`——列名对不上，整张表
#:     被判成「找不到学号列」。这正是老师用 Excel「另存为 CSV UTF-8」
#:     导出的文件的固定形状。
#:   - `gb18030` 必须在**最后**：它几乎什么字节序列都能解，放前面会把
#:     UTF-8 的中文解成乱码而不是报错，我们就没有任何机会发现猜错了。
TEXT_ENCODINGS: tuple[str, ...] = ("utf-8-sig", "utf-8", "gb18030")

#: 替换字符。宽容解码的产物，也是「这份文件其实没解对」的物证。
REPLACEMENT_CHAR = "�"


class DecodedText(NamedTuple):
    """一次解码的**完整**结果——不只是文本，还有「怎么解出来的」。"""

    text: str
    encoding: str
    replaced: bool
    """用了 `errors="replace"` 这个下策。**为真意味着文本可能已经坏了。**"""

    @property
    def trustworthy(self) -> bool:
        """解出来的文本能不能当成事实用。

        `parse.py` 不看这个（课件宽容），导入管线**必须**看。
        """
        return not self.replaced and REPLACEMENT_CHAR not in self.text


def decode_text_with_encoding(raw: bytes) -> DecodedText:
    """解开字节，并说清用的哪种编码、有没有走宽容解码那一步。"""
    for encoding in TEXT_ENCODINGS:
        try:
            return DecodedText(raw.decode(encoding), encoding, replaced=False)
        except UnicodeDecodeError:
            continue
    # 都不行就宽容解码，**不抛异常**：能读出大半总比整份文档失败强。
    # 但 `replaced=True` 会被如实带出去，让调用方自己决定要不要认账。
    return DecodedText(
        raw.decode("utf-8", errors="replace"), "utf-8", replaced=True
    )


def decode_text(raw: bytes) -> str:
    """只要文本的简写——`edge/parse.py` 用的就是这一条。

    宽容的那条老规矩原样保留：解不出来也不抛，宁可给出带 `�` 的文本。
    """
    return decode_text_with_encoding(raw).text
