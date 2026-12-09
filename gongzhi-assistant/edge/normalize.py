"""把「学号」「姓名」的写法差异抹平到可以比较 —— 纯函数，无 I/O，无依赖。

## 它存在的唯一理由

导入靠「学号 + 姓名」双匹配。可这两样东西在老师手里有无数种写法，而
**任何一处没抹平，落到界面上的症状都是「这个学生名册外」**——老师得手工
处置几十行，然后不再用这个功能。

`edge/normalize.py` 就是把这些写法收敛到同一个值上。

## ★ 归一化是**有痕迹**的

`raw` 与 `norm` 都要存进 `import_rows`，`normalized = (norm != raw)` 存成一个
布尔列。界面上这类行打灰标、raw→norm 并排显示。

为什么非要留这个痕：如果哪天老师看见「张三」被匹配到了别人的学号，他需要
能一眼看出**是我们改了什么东西**，还是**文件里本来就写错了**。删掉这个
标志，那两种情况在库里长得一模一样。

## 两条纪律

1. **这两个函数必须是幂等的**：`norm(norm(x)) == norm(x)`。不幂等意味着
   「同一份文件导两次结果不同」，那种 bug 极难查。
2. **不做繁简转换。** 真做需要 MB 级映射表（全仓连 `opencc` / `pypinyin`
   都没有，主依赖只有 pydantic）。繁简不一致的行会自然落到
   `name_mismatch` 等老师确认——**那是安全路径，不是缺口**。
"""

from __future__ import annotations

import re
import unicodedata
from decimal import Decimal, InvalidOperation

#: 零宽与格式化字符。从网页、微信、WPS 复制粘贴时最常带的一类脏东西——
#: 它们**肉眼完全看不见**，但会让 `"张三" != "张​三"`。
#:
#: U+FEFF 是 BOM，`utf-8-sig` 只会去掉正文**开头**那一个；粘贴到中间的那个
#: 留在这儿清掉。
_INVISIBLE = dict.fromkeys(
    map(ord, "​‌‍⁠﻿­"),
)

#: 学号里可能出现的分隔符——去掉它们再比较。
#: 全角版本由 NFKC 先转成半角，所以这里只列半角。
#:
#: ★ **里面没有 `.`，这是刻意的。** 小数点归 `_undo_excel_number` 管：
#:   它只认「整数 + 全零小数」和科学计数法这两种确有实据的形状。
#:   如果把 `.` 当普通分隔符抹掉，`2023001.5`（本来就写错了的学号）
#:   会变成 `20230015`——**一个真实存在的别人的学号**，然后静默算到他头上。
#:   留着点，这种行会落到 `unmatched` 等老师处置，那是安全的一条路。
_ID_SEPARATORS = dict.fromkeys(map(ord, "-_/\\ "))

#: 姓名中间那个点的各种写法，统一成 `·`（U+00B7）。
#:
#: ★ 少数民族姓名（阿依古丽·买买提）是这里的常客：同一个点，老师用不同的
#:   输入法会打出 `·`(U+00B7) / `•`(U+2022) / `‧`(U+2027) / `・`(U+30FB)，
#:   而教务系统导出的又可能是 ASCII 的 `.`。不收敛，每一次都是
#:   `name_mismatch`。**只对姓名做，学号不含名字**。
_NAME_DOTS = dict.fromkeys(map(ord, "•‧∙・･"), "·")

#: Excel / 导出系统把学号当数字存的两副面孔。
#:
#: ① `2023001.0` —— 单元格是数值型，落进 XML 或 CSV 时带上小数尾巴。
#: ② `2.023001E+06` —— 位数多了之后自动切科学计数法。
#:
#: ★ 这两条不是洁癖：xlsx 单元格确实会以**字符串**存 `2023001`，但 CSV 是
#:   导出系统自己序列化的，它按数值格式化。不处理，整个班全部匹配不上，
#:   而界面上只会显示「名册外」——老师看不出是格式问题。
_ID_PLAIN_TAIL = re.compile(r"^(\d+)\.0+$")
_ID_EXPONENT = re.compile(r"^\d+(?:\.\d+)?[eE]\+?\d+$")

_WHITESPACE = re.compile(r"\s+")


def norm_student_id(raw: str) -> str:
    """抹平学号的写法差异。空输入返回空串（调用方据此判「这行没有学号」）。

    顺序：去零宽 → NFKC → 去空白 → **收拾数字尾巴** → 去分隔符。

    ★ 「收拾数字尾巴」必须排在「去分隔符」**前面**：`2023001.0` 得先被
    `_undo_excel_number` 认出来，晚了那个点就被抹掉，变成 `20230010`。
    """
    text = raw.translate(_INVISIBLE)
    # NFKC：全角数字/字母 → 半角，全角空格 → 普通空格。
    # `２ ０ ２ ３` 和 `2023` 在老师眼里是同一个东西。
    text = unicodedata.normalize("NFKC", text)
    text = _WHITESPACE.sub("", text)
    return _undo_excel_number(text).translate(_ID_SEPARATORS)


def norm_name(raw: str) -> str:
    """抹平姓名的写法差异。空输入返回空串。

    **不去分隔符**：姓名里的 `-`（如护照名）是名字的一部分，
    去掉反而会把两个人变成一个人。
    """
    text = raw.translate(_INVISIBLE)
    text = unicodedata.normalize("NFKC", text)
    text = _WHITESPACE.sub("", text)
    text = text.translate(_NAME_DOTS)
    # `.` 在中文姓名里不会是别的意思，只可能是那个分隔点写成了 ASCII。
    # 放在 NFKC 之后——全角 `．` 已经被转成 `.` 了。
    return text.replace(".", "·")


def _undo_excel_number(text: str) -> str:
    """把「学号被当数字存」的两种形态还原成整数串。"""
    match = _ID_PLAIN_TAIL.match(text)
    if match:
        return match.group(1)
    if _ID_EXPONENT.match(text):
        try:
            # 用 Decimal 而不是 float：`Decimal("1.23456789012E11")` 是精确的，
            # `float(...)` 对 12 位学号还能凑合，15 位以上就开始丢位。
            value = Decimal(text)
        except InvalidOperation:            # pragma: no cover - 正则已挡住
            return text
        if value == value.to_integral_value():
            return str(value.quantize(Decimal(1)))
    return text
