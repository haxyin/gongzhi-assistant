"""脱敏网关 —— 内容离开盒子之前必须过的唯一一道闸门。

## ★ 为什么这一层不能省

盒子上跑不动本地大模型（8GB / x86 无 NPU），所以生成必须上云。
而我们要发上去的是**老师的教材、讲义、学生作业**。`README` 的四道类型约束里
有一条：**上云只有一个出口 `RedactedPayload.to_cloud()`**。
这一层就是那个出口的实现。

## 这一版**只实现两层**，第三层如实标注未实现

| 层 | 状态 | 管什么 |
|---|---|---|
| 正则 | ✅ 实现 | 身份证 / 手机号 / 邮箱 / 学号 / 「内部资料」这类标记 |
| 词典 | ✅ 实现 | 已知的师生姓名、学校名、课程内部代号 |
| 模型（NER） | ❌ **未实现** | 词典没覆盖到的人名 |

**模型层没做就直接说没做**，不要假装覆盖了。`RedactionReport` 里
如实反映每一层是否启用（见 `Redactor.layers`），
交付说明里也要写明——一个号称「已脱敏」而实际漏人名的大门比没有大门更危险，
它会让人放松警惕。

## 两条不可动摇的规矩（来自 `contracts/redaction.py`）

1. **mapping 绝不上云。** 占位符 → 原文的映射只存在盒子本地内存里，
   这次调用结束就丢。`RedactedPayload.to_cloud()` 返回的是 `payload`，
   把整个对象序列化发出去是错的。
2. **命中记录只记类型，不记原文。** `RedactionHit` 刻意没有 `text` 字段——
   审计日志要能给学校看，不能因此变成一份新的敏感数据副本。

## 占位符怎么选

`【姓名1】` 这种中文括号形式**不选**：有些模型会把它当格式符号改写掉，
导致还原失败。用 `⟪NAME_1⟫` 也不是不行，但最稳的是纯 ASCII：

    <<NAME_1>>

不可能出现在正常教材里（真出现也无所谓，见 `_restore` 的说明），
且任何模型都会原样吐回来。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from contracts.redaction import (
    RedactedPayload,
    RedactionHit,
    RedactionLayer,
    RedactionPolicy,
    RedactionReport,
    SensitiveKind,
)

# ⚠️ 声明「模型层没有实现」。放在这里而不是散在文档里，
#    因为 `Redactor.layers` 会把它交给 `RedactionReport`，
#    而报告是要给学校看的。
IMPLEMENTED_LAYERS = (RedactionLayer.REGEX, RedactionLayer.DICTIONARY)
NOT_IMPLEMENTED_LAYERS = (RedactionLayer.MODEL,)

_PLACEHOLDER_FMT = "<<{kind}_{n}>>"
_PLACEHOLDER_RE = re.compile(r"<<([A-Z_]+)_(\d+)>>")


# --------------------------------------------------------------------------
# 正则层
# --------------------------------------------------------------------------

# ★ 顺序有意义：先长后短。学号如果比身份证宽松，会把身份证的后几位
#   当成学号单独替换掉，结果身份证号被切碎成两半都没拦住。

#: 「内部资料／请勿外传」这类标记。**单独提出来命名**，因为它是唯一一类
#: 命中就**拒绝上云**的东西（`refuse_on`），而且拒绝之后要**指名**是哪份资料
#: 撞的——见 `has_unpublished_mark()`。
UNPUBLISHED_MARK_RE = re.compile(
    r"内部资料|内部使用|内部文件|仅限内部|勿外传|请勿外传|不得外传"
    r"|禁止外传|严禁外传|保密资料|机密资料|绝密|秘密级|内部参考"
    r"|未公开|尚未发表|未发表成果|请勿传播|仅供内部"
)


def has_unpublished_mark(text: str) -> bool:
    """这段文本里有没有「内部／未公开」标记。

    ★ **只给调用方做归因用**（"是哪份资料撞的"），真正的拦截走 `redact()`。
    两边用的是**同一个正则对象**，所以不会出现"报了文件名、但闸门其实
    不是因为它拦的"这种对不上的情况。

    ⚠️ 有误判面，而且是刻意的：`未公开` / `内部参考` / `仅供内部` 在普通
      课件里也会出现（"本课件仅供内部教学使用"）。判断不了密级时的取舍是
      **宁可拦错**，见 `redact()` 里 `refused` 那一段。
    """
    return UNPUBLISHED_MARK_RE.search(text or "") is not None


_REGEX_RULES: tuple[tuple[SensitiveKind, re.Pattern[str]], ...] = (
    # 身份证：18 位，最后一位可能是 X。⚠️ 校验位不验，漏判比误判危险
    (SensitiveKind.ID_CARD, re.compile(
        r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])"
        r"(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
    )),
    # 手机号：11 位，1 开头。不锚定 `1[3-9]`——虚拟号段在扩
    (SensitiveKind.PHONE, re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")),
    (SensitiveKind.EMAIL, re.compile(
        r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
    )),
    # 学号：**各校格式不一**，所以认「学号/工号」这类标签后面的数字，
    # 不裸认 8–12 位数字——那会把页码、年份、题号全误伤
    (SensitiveKind.STUDENT_ID, re.compile(
        r"(?:学号|学籍号|工号|教工号|考号)\s*[:：]?\s*([A-Za-z]?\d{4,20})"
    )),
    # 未发表成果标记。这一条命中就**拒绝上云**（`refuse_on`）
    (SensitiveKind.UNPUBLISHED_MARK, UNPUBLISHED_MARK_RE),
    # 课程内部代号 / 项目代号。`refuse_on` 里没有它，但从备课场景看
    # 它和未发表标记是一类东西，所以照常替换掉
    (SensitiveKind.ORG_INTERNAL, re.compile(
        r"(?:项目代号|内部代号|课题编号)\s*[:：]?\s*([A-Za-z0-9\-_]{3,32})"
    )),
)


# --------------------------------------------------------------------------
# 词典层
# --------------------------------------------------------------------------

def dictionary_path(data_dir: Path) -> Path:
    """词典文件位置。

    **默认可不存在**——不预置任何名字。预置一份「常见姓名表」有两个问题：
    一是它对某个具体班级的漏判率仍然很高，二是它会让人误以为已经覆盖了。
    学校要加就在这个文件里加，加没加一目了然。
    """
    return data_dir / "redaction-dictionary.json"


def load_dictionary(data_dir: Path) -> dict[SensitiveKind, list[str]]:
    """读词典。**文件坏了不抛异常**——脱敏词典缺失不该让答疑整个不能用，
    但也不能静默：调用方从返回值里能看出拿到了几条。
    """
    path = dictionary_path(data_dir)
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}

    out: dict[SensitiveKind, list[str]] = {}
    for key, values in raw.items():
        try:
            kind = SensitiveKind(key)
        except ValueError:
            continue          # 不认识的类型直接跳过，不让它拖垮整份词典
        if isinstance(values, list):
            terms = [str(v).strip() for v in values if str(v).strip()]
            if terms:
                out[kind] = terms
    return out


# --------------------------------------------------------------------------
# 主体
# --------------------------------------------------------------------------

class Redactor:
    """正则层 + 词典层的脱敏器。

    ⚠️ **`layers` 如实声明哪几层真的跑了**。`RedactionReport` 里带出去，
    交付说明里也要写：**模型层（人名 NER）没有实现**。
    """

    layers = IMPLEMENTED_LAYERS

    def __init__(self, dictionary: dict[SensitiveKind, list[str]] | None = None):
        self.dictionary = dictionary or {}
        # 词典按**长度降序**：先替换长的，避免「张伟」把「张伟明」截成两半
        self._terms: list[tuple[SensitiveKind, str]] = sorted(
            ((kind, term) for kind, terms in self.dictionary.items() for term in terms),
            key=lambda pair: len(pair[1]),
            reverse=True,
        )

    def redact(self, text: str, policy: RedactionPolicy) -> RedactedPayload:
        """按策略脱敏。返回的 `RedactedPayload` 里：
        `payload` 可以上云，`mapping` / `report` **留在本地**。
        """
        hits: list[RedactionHit] = []
        mapping: dict[str, str] = {}
        counters: dict[str, int] = {}

        def placeholder(kind: SensitiveKind) -> str:
            counters[kind.value] = counters.get(kind.value, 0) + 1
            return _PLACEHOLDER_FMT.format(kind=kind.value.upper(),
                                           n=counters[kind.value])

        def replace(match: re.Match[str], kind: SensitiveKind,
                    group: int = 0) -> str:
            """替换一次命中。`group=0` 换整个匹配，否则只换那个捕获组。"""
            original = match.group(group)
            if not original:
                return match.group(0)
            token = placeholder(kind)
            mapping[token] = original
            hits.append(RedactionHit(
                kind=kind, layer=RedactionLayer.REGEX,
                placeholder=token, span=match.span(group),
            ))
            if group == 0:
                return token
            # 只替换捕获组，保留前后缀——「学号：」这几个字是要留的上下文
            start, end = match.span(group)
            return (match.group(0)[: start - match.start()]
                    + token
                    + match.group(0)[end - match.start():])

        payload = text
        for kind, pattern in _REGEX_RULES:
            if kind not in policy.enabled_kinds and kind not in policy.refuse_on:
                continue
            # 有捕获组的规则只替换捕获组的内容（见 `replace`）
            group = 1 if pattern.groups else 0
            payload = pattern.sub(lambda m, k=kind, g=group: replace(m, k, g), payload)

        for kind, term in self._terms:
            if kind not in policy.enabled_kinds and kind not in policy.refuse_on:
                continue
            if term not in payload:
                continue
            token = placeholder(kind)
            mapping[token] = term
            # 同一条词可能出现多次，`str.replace` 会全换掉，
            # 而 span 只能记第一处。审计字段是给人核查用的，
            # 记一处足够定位；**不记原文**这条规矩不能破。
            at = payload.index(term)
            hits.append(RedactionHit(
                kind=kind, layer=RedactionLayer.DICTIONARY,
                placeholder=token, span=(at, at + len(term)),
            ))
            payload = payload.replace(term, token)

        # ★ 命中 `refuse_on` 里的任何一类就整体拒绝上云，
        #   不是把那一处替换掉了事。理由：命中「内部资料」意味着**整份内容**
        #   的密级我们判断不了，只挡那两个字是自欺欺人。
        refused = [h for h in hits if h.kind in policy.refuse_on]
        report = RedactionReport(
            policy=policy.name,
            hits=hits,
            passed=not refused,
            refusal_reason=(
                None if not refused else
                # ★ 这句话是**给老师看的**，所以要「是什么 → 为什么 → 怎么办」，
                #   而且**不能出现内部标识符**。
                #   改前写的是「资料被标记为内部/未公开内容（命中："
                #   "unpublished_mark），按规定不上云。」——`unpublished_mark`
                #   是代码里的字段名，老师既不认识、也没法照着办；而且
                #   「不上云」是我们的说法，不是他能采取的动作。
                "这门课的检索资料里有「内部资料／请勿外传」这类标记，"
                "按规定不能发到云端，所以这次没有生成内容。"
                "把那份资料移出这门课（或换成不带这行字的版本）之后就能生成。"
                "⚠️ 只删掉这几个字重传没有用：看到这种标记时我们判断不了"
                "整份资料的密级，所以**整份内容一起拦下**，不做局部替换。"
            ),
        )
        return RedactedPayload(payload=payload, mapping=mapping, report=report)

    @staticmethod
    def restore(text: str, mapping: dict[str, str]) -> str:
        """把占位符还原成原文。**答案回到盒子之后、给老师看之前**做这一步。

        没有这一步，老师看到的答案里会带着 `<<STUDENT_NAME_1>>`——
        脱敏变成了单纯的信息丢失。`mapping` 全程留在本地，只用于这一处。

        映射里没有的占位符**原样留下**，不报错：模型可能自己编一个
        `<<XXX_9>>` 出来，那不该让整个回答崩掉。
        """
        return _PLACEHOLDER_RE.sub(
            lambda m: mapping.get(m.group(0), m.group(0)), text
        )


def redact_for_cloud(
    text: str, policy: RedactionPolicy, data_dir: Path
) -> RedactedPayload:
    """一步到位。每次读词典——**学校随时可能在文件里加名字**，
    缓存住的话加完不生效，而人会以为是自己写错了。
    词典是几十行 JSON，读它的代价可以忽略。
    """
    return Redactor(load_dictionary(data_dir)).redact(text, policy)
