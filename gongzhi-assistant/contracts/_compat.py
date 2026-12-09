"""Python 3.10 兼容垫片。

**为什么需要它**：目标盒子（浪潮云洲 iWSA0201）跑的是 Ubuntu 22.04，
自带 **Python 3.10.12**，而 `enum.StrEnum` 是 **3.11+** 才有的。
契约层大量使用 `StrEnum`，不垫这一层，代码在盒子上根本 import 不了。

语义与 3.11 的 `enum.StrEnum` 保持一致：

- 是 `str` 的子类，可以直接当字符串用（比较、拼接、做 dict 键）
- `str(member)` 返回**值**，而不是 `"类名.成员名"`
  —— 这一条是和 `class X(str, Enum)` 的关键区别，直接影响 JSON 序列化
- 未显式赋值时，成员值自动取名字的小写形式

在 3.11+ 上直接透传标准库实现，不做任何包装。
"""

from __future__ import annotations

import enum

try:  # Python 3.11+ —— 直接用标准库
    from enum import StrEnum
except ImportError:  # Python 3.10 —— 提供等价实现

    class StrEnum(str, enum.Enum):  # type: ignore[no-redef]
        """`enum.StrEnum` 的 3.10 等价实现。"""

        def __str__(self) -> str:
            return str(self.value)

        @staticmethod
        def _generate_next_value_(  # type: ignore[override]
            name: str, start: int, count: int, last_values: list[object]
        ) -> str:
            return name.lower()


__all__ = ["StrEnum"]
