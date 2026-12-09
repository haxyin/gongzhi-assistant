"""`edge/textio.py` + `edge/normalize.py` —— 纯函数，无 I/O、无依赖。

跑法：
    .venv/Scripts/python.exe -m pytest tests/test_normalize.py -q

这两条是导入管线的地基。它们错了不会报错，只会让老师看见一屏
「名册外」——所以这里把每一种写法都钉一遍。
"""

from __future__ import annotations

import pytest

from edge.normalize import norm_name, norm_student_id
from edge.textio import REPLACEMENT_CHAR, decode_text, decode_text_with_encoding


# --------------------------------------------------------------------------
# 编码
# --------------------------------------------------------------------------


def test_bom_is_stripped_not_kept_as_a_character() -> None:
    """★★ 这是 `utf-8-sig` 排在 `utf-8` 前面的**全部理由**。

    Excel 的「另存为 CSV UTF-8」必带 BOM。不剥掉，第一列表头读出来是
    `"﻿学号"`——列名对不上，整张表被判成「找不到学号列」，
    而文件本身完全正确。这条一红，导入功能当场不可用。
    """
    raw = "﻿学号,姓名\n2023001,张三\n".encode("utf-8")
    got = decode_text_with_encoding(raw)
    assert got.text.startswith("学号")
    assert "﻿" not in got.text
    assert got.encoding == "utf-8-sig"
    assert got.trustworthy


def test_gb18030_is_tried_last_so_utf8_wins() -> None:
    """★ gb18030 几乎什么字节都能解，放前面会把 UTF-8 中文解成乱码**而不报错**。

    这里断言的是**没有落到 gb18030**；`utf-8-sig` 与 `utf-8` 对不带 BOM 的
    正文解出来一模一样（前者就是后者加一步剥 BOM），所以两者都算对。
    """
    raw = "姓名,学号\n张三,2023001\n".encode("utf-8")
    got = decode_text_with_encoding(raw)
    assert got.encoding in {"utf-8-sig", "utf-8"}
    assert "张三" in got.text


def test_gb18030_still_gets_a_chance() -> None:
    """教务系统导出的 GBK 文件——UTF-8 解它会抛，落到 gb18030 才对。"""
    raw = "姓名\n张三\n".encode("gb18030")
    got = decode_text_with_encoding(raw)
    assert got.encoding == "gb18030"
    assert "张三" in got.text


def test_a_broken_file_is_reported_as_untrustworthy_not_silently_accepted() -> None:
    """★★ 宽容解码**必须留下物证**。

    同一份字节，课件（`parse.py`）宽容、名册（导入）不宽容——所以这里
    只如实报告，不替调用方决定。没有这个标志，老师的四十个学生会在
    库里静默变成四十个「�」。
    """
    raw = b"\xff\xfe\x00\x00\x81\x81 broken"
    got = decode_text_with_encoding(raw)
    assert got.replaced is True
    assert got.trustworthy is False
    # 宽容那条老规矩原样保留：不抛异常
    assert isinstance(decode_text(raw), str)


def test_a_stray_replacement_character_is_caught_even_without_the_fallback() -> None:
    """正文里本来就有一个 `�`（合法 UTF-8）也要判不可信。

    只认 `replaced` 标志是不够的：文件可能是 UTF-8 解码成功的，
    但内容早就在上游被搞坏过。
    """
    got = decode_text_with_encoding(f"姓名\n{REPLACEMENT_CHAR}三\n".encode("utf-8"))
    assert got.replaced is False
    assert got.trustworthy is False


# --------------------------------------------------------------------------
# 学号
# --------------------------------------------------------------------------


def test_excel_float_tail_is_removed() -> None:
    """★★ xlsx / CSV 里学号被当数字存，读出来是 `2023001.0`。

    不处理，**整个班全部匹配不上**，而界面上只显示「名册外」——
    老师看不出是格式问题，只会觉得这功能坏了。
    """
    assert norm_student_id("2023001.0") == "2023001"
    assert norm_student_id("2023001.000") == "2023001"
    assert norm_student_id("2023001.5") == "2023001.5"  # 真带小数的不动它


def test_a_dotted_fractional_id_must_not_be_squashed_into_a_real_one() -> None:
    """★★ `.` **不做普通分隔符**，这条钉的就是那个决定。

    把 `.` 一并抹掉，`2023001.5`（本来就写错了的学号）会变成
    `20230015`——**一个真实存在的别人的学号**，然后那份成绩就静默算到
    他头上，而且看起来完全正常。留着一个点，这行会落到 `unmatched`
    等老师处置。

    `2023.001` 同理：宁可老师点一下，不要我们猜。
    """
    assert norm_student_id("2023001.5") != "20230015"
    assert norm_student_id("2023.001") != "2023001"
    assert norm_student_id("2023.001") == "2023.001"


def test_scientific_notation_is_expanded_exactly() -> None:
    """★ 位数多了之后导出系统会切科学计数法。

    用 `Decimal` 而不是 `float`：12 位学号还凑合，15 位以上 float 就开始丢位，
    而「丢的那一位」会变成另一个真实存在的学号。
    """
    assert norm_student_id("2.023001E+06") == "2023001"
    assert norm_student_id("1.23456789012E+11") == "123456789012"
    # 展开后必须精确——不能是 float 那种 123456789012.00002
    assert norm_student_id("1.2345678901234567E+17").startswith("12345678901234567")


def test_fullwidth_and_whitespace_and_separators_fold_together() -> None:
    """`２０２３－００１`、`2023-001`、`2023_001`、`2023 001` 都是同一个学号。"""
    assert norm_student_id("２０２３－００１") == "2023001"
    assert norm_student_id("2023-001") == "2023001"
    assert norm_student_id("2023_001") == "2023001"
    assert norm_student_id(" 2023 001 ") == "2023001"


def test_invisible_characters_are_removed() -> None:
    """★ 从网页/微信复制粘贴带来的零宽字符**肉眼完全看不见**，
    但会让 `"2023001" != "202​3001"`。"""
    assert norm_student_id("2023​001") == "2023001"
    assert norm_student_id("﻿2023001") == "2023001"
    assert norm_student_id("2023­001") == "2023001"


def test_empty_student_id_stays_empty() -> None:
    """空输入返回空串，调用方据此判「这行根本没有学号」。"""
    assert norm_student_id("") == ""
    assert norm_student_id("   ") == ""


# --------------------------------------------------------------------------
# 姓名
# --------------------------------------------------------------------------


def test_middle_dot_dialects_fold_to_one_form() -> None:
    """★★ 少数民族姓名是这里的常客。

    同一个点，不同输入法打出 `·` / `•` / `‧` / `・`，教务系统导出的可能
    是 ASCII `.`。不收敛，**每一次都是 `name_mismatch`**，老师得手工点。
    """
    for dot in "·•‧∙・･.":
        assert norm_name(f"阿依古丽{dot}买买提") == "阿依古丽·买买提", dot


def test_names_lose_whitespace_but_keep_hyphens() -> None:
    """★ 姓名**不去分隔符**：`-` 是护照名的一部分，去掉会把两个人变成一个人。"""
    assert norm_name("张 三") == "张三"
    assert norm_name("　张三　") == "张三"       # U+3000 全角空格
    assert norm_name("Zhang San") == "ZhangSan"
    assert norm_name("Anne-Marie") == "Anne-Marie"


def test_fullwidth_latin_folds_to_halfwidth() -> None:
    assert norm_name("ＡＮＮＥ") == "ANNE"


def test_empty_name_stays_empty() -> None:
    assert norm_name("") == ""
    assert norm_name(" ​ ") == ""


# --------------------------------------------------------------------------
# 两条纪律
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    ["2023001.0", "２０２３－００１", "2.023001E+06", "2023-001", "", " 2023 001 "],
)
def test_student_id_normalization_is_idempotent(raw: str) -> None:
    """★ 不幂等 = 「同一份文件导两次结果不同」，那种 bug 极难查。"""
    once = norm_student_id(raw)
    assert norm_student_id(once) == once


@pytest.mark.parametrize(
    "raw", ["阿依古丽•买买提", "张 三", "ＡＮＮＥ", "Anne-Marie", "", "阿依古丽.买买提"]
)
def test_name_normalization_is_idempotent(raw: str) -> None:
    once = norm_name(raw)
    assert norm_name(once) == once


def test_normalization_does_not_do_traditional_simplified_conversion() -> None:
    """★ 刻意的**非功能**：全仓没有 opencc/pypinyin，主依赖只有 pydantic。

    繁简不一致的行会自然落到 `name_mismatch` 等老师确认——**那是安全
    路径，不是缺口**。这条测试的作用是：哪天有人悄悄引入了 opencc，
    它会红，逼那个人回来读上面这句话。
    """
    assert norm_name("張三") == "張三"
    assert norm_name("張三") != norm_name("张三")
