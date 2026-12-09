"""生成出口 —— 走本机的 OpenClaw 网关。

## 为什么绕一道网关，而不直接用厂商的 MaaS

盒子上跑不动本地大模型（8GB / x86 无 NPU），生成必须出盒子。
但**我们不碰厂商的 API 密钥**：那个 key（`INSPUR_API_KEY`）在 OpenClaw
进程的环境变量里，由 OpenClaw 自己拿去打 MaaS。我们只用
`gateway.auth.token` 调本机 `127.0.0.1:18789`。

好处是密钥从头到尾不经过我们，也就不可能被我们写进仓库、写进日志、写进记忆。

## ★ 三个实测出来的硬事实（写进代码是防后人踩）

**1. `/v1/chat/completions` 不支持**，返回 `Not Found`。
OpenClaw 只实现了 Responses API。照着 OpenAI 的习惯写 chat/completions
会得到一个跟真实原因完全无关的 404。

**2. 每次调用固定消耗约 14 500 输入 token。** 那是 OpenClaw 的 agent 脚手架
（系统提示词 + 技能 + 工作区上下文），我们自己的资料才占几百。
实测一次 RAG 提问：输入 14588 / 输出 75 / 耗时 2.9 秒。
**这个开销是厂商在付，我们无法通过网关去掉。** 所以 `generate()` 的
调用次数要省着用，而且换出口的口子必须留好（见 `_post`）。

**3. 回包结构是 `output[].content[].text`，且只认 `type == "output_text"`。**
`output` 数组里还可能有 reasoning / tool_call 之类的条目，
瞎取 `output[0]["content"][0]` 会拿到推理过程而不是答案。

## 凭据处理（不可动摇）

`gateway.auth.token` **只在调用时从 `~/.openclaw/openclaw.json` 现读**：
不写进仓库、不写进记忆、**不出现在任何异常信息里**。
`_read_token()` 的报错只说「哪个文件缺了什么字段」，不回显内容。
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_BASE_URL = "http://127.0.0.1:18789"
# ⚠️ `/v1/responses`，不是 `/v1/chat/completions`。见模块 docstring 第 1 条。
RESPONSES_PATH = "/v1/responses"
DEFAULT_MODEL = "openclaw/default"

# 生成一次答疑，75–800 token 足够。
# ⚠️ **教案生成不能用这个默认值。** 一份教案/课程规划的 JSON 实测要
# 1000–2900 token，而且 `output_tokens` 是**推理 + 正文共享**的预算，
# 贴着下限取会撞上下面那个 `AGENT_FAILURE_MARK`。实测值见
# `bench/preflight-lesson.py`，生产取 6000。
DEFAULT_MAX_TOKENS = 800
DEFAULT_TIMEOUT = 120.0

# ★★ 网关的 **agent 层**跑崩时的兜底话术。**这不是模型的输出，是 OpenClaw 自己拼的。**
#
# 为什么必须在这里拦：它出现时 `status` 仍然报 `'completed'`、`usage` 也正常，
# **只有正文这一处说真话**。不拦的话它会被当成正常生成结果一路带下去——
# 在答疑那边就是**把"⚠️ Agent couldn't generate a response"当成答案发给老师**，
# 而且因为文本非空、也不含 `INSUFFICIENT_MARK`，它会 `answered=True` 还挂上引用。
#
# 真因几乎总是**预算不够**（推理把 `max_output_tokens` 烧光了），
# 所以 `retryable=True`：同一段提示词换个时间/加大预算可能就过了。
AGENT_FAILURE_MARK = "Agent couldn't generate a response"


class LLMError(RuntimeError):
    """生成失败。

    `retryable` 的用法和 `edge/parse.py` 一致：网关没起来值得稍后再试，
    模型名配错、令牌不对再试一百次也一样。
    """

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


def config_path() -> Path:
    """OpenClaw 的配置文件。

    默认 `~/.openclaw/openclaw.json`。盒子上的用户名是 `inspur`，
    所以是 `/home/inspur/.openclaw/openclaw.json`——**我们自己的服务
    也跑在 `inspur` 用户下**，`~` 指的就是它，不需要写死路径。
    """
    override = os.environ.get("GONGZHI_OPENCLAW_CONFIG")
    if override:
        return Path(override)
    return Path.home() / ".openclaw" / "openclaw.json"


def base_url() -> str:
    """网关地址。环境变量优先，其次 `gateway.port`，最后默认 18789。"""
    override = os.environ.get("GONGZHI_OPENCLAW_URL")
    if override:
        return override.rstrip("/")

    port = None
    try:
        config = json.loads(config_path().read_text(encoding="utf-8"))
        port = config.get("gateway", {}).get("port")
    except (OSError, ValueError, AttributeError):
        port = None
    return f"http://127.0.0.1:{int(port)}" if port else DEFAULT_BASE_URL


def _read_token() -> str:
    """现读网关令牌。

    ★ **异常信息里绝不带上令牌或文件内容。** 只说到「哪个文件的哪个字段」为止。
    这条不是洁癖：这个函数的报错会被打进服务日志，
    而日志是会在排查问题时被贴到聊天窗口里的东西。
    """
    path = config_path()
    if not path.is_file():
        raise LLMError(
            f"找不到 OpenClaw 配置：{path}。生成功能依赖本机的 OpenClaw 网关。",
            retryable=False,
        )
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LLMError(f"读不了 OpenClaw 配置 {path}：{exc.__class__.__name__}",
                       retryable=False) from exc

    token = ""
    try:
        token = str(config["gateway"]["auth"]["token"] or "")
    except (KeyError, TypeError):
        token = ""
    if not token:
        raise LLMError(
            f"OpenClaw 配置里没有 gateway.auth.token（{path}）。"
            "确认 OpenClaw 已初始化并开了网关。",
            retryable=False,
        )
    return token


def extract_text(payload: dict) -> str:
    """从 Responses API 的回包里取正文。

    ★ 只认 `type == "output_text"` 的条目。`output` 数组里还可能有
    reasoning / tool_call，瞎取第一个会拿到**推理过程**当答案。
    宁可返回空字符串让上层报错，也不能把推理过程当答案给老师。
    """
    parts: list[str] = []
    for item in payload.get("output") or []:
        if not isinstance(item, dict):
            continue
        for piece in item.get("content") or []:
            if not isinstance(piece, dict):
                continue
            if piece.get("type") != "output_text":
                continue
            text = piece.get("text")
            if text:
                parts.append(str(text))
    return "".join(parts).strip()


def _budget_note(payload: dict, budget: int) -> str:
    """把「这一次烧了多少」拼成一句能直接照着做判断的话。

    ★★ 为什么要专门做这个：`status` 在**两种完全不同的失败**上都报
    `completed`（被上限截断、agent 层真没产出），实测确认过。
    唯一能分开它们的数字是 `output_tokens` 有没有**正好顶到预算**。
    不带出来，事后只能拿正文长度猜——而正文是兜底话术时，长度没有意义
    （2026-10-03 数据结构那门课就是这么查了一轮才查清：6000 顶格失败、
    12000 通过，只用了 2321）。
    """
    usage = payload.get("usage") or {}
    out_tokens = usage.get("output_tokens") if isinstance(usage, dict) else None
    if not isinstance(out_tokens, int):
        return f"（这一次的回包里没有 output_tokens，预算 {budget}）"
    if out_tokens == budget:
        return (
            f"（这一次 output_tokens={out_tokens}，**正好顶到预算 {budget}**"
            " ⇒ 被截断，加预算能解）"
        )
    return (
        f"（这一次 output_tokens={out_tokens}，预算 {budget}，**没顶到上限**"
        " ⇒ 不是预算的事，是这条提示词让 agent 层没产出）"
    )


class GatewayClient:
    """OpenClaw 网关客户端。

    `transport` 可注入：签名 `(url, body_bytes, headers, timeout) -> dict`。
    测试用它完全绕开网络——**答疑的两道闸门必须在开发机上能测**，
    见 `tests/test_kb_ask.py`。
    """

    def __init__(
        self,
        url: str | None = None,
        model: str = DEFAULT_MODEL,
        transport=None,
    ) -> None:
        self.url = (url or base_url()).rstrip("/")
        self.model = model
        self._transport = transport or _urllib_transport

    def is_available(self) -> bool:
        """**不发起请求**——状态卡片会调它，不能因此等一次超时。

        判据是「配置和令牌读得出来」。网关本身活没活着要真发一次才知道，
        而那件事不该发生在渲染首页的时候。
        """
        try:
            _read_token()
        except LLMError:
            return False
        return True

    def generate(
        self,
        prompt: str,
        *,
        max_output_tokens: int = DEFAULT_MAX_TOKENS,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> str:
        """一段提示词 → 一段生成文本。

        ⚠️ 调用前请确认 `prompt` 已经过了 `edge/redact.py` 的闸门。
        这个函数**不做脱敏**——脱敏是调用方的责任，而且必须在
        「拼好整份提示词之后、发出去之前」那一刻做，做早了会被后续拼接绕过。
        """
        if not prompt.strip():
            raise LLMError("提示词是空的。", retryable=False)

        body = {
            "model": self.model,
            "input": prompt,
            "max_output_tokens": max_output_tokens,
        }
        headers = {
            "Content-Type": "application/json",
            # ★ 令牌只在这里出现一次，且不进任何异常信息
            "Authorization": f"Bearer {_read_token()}",
        }
        payload = self._post(body, headers, timeout)
        text = extract_text(payload)
        budget_note = _budget_note(payload, max_output_tokens)
        if not text:
            raise LLMError(
                "网关返回了内容，但里面没有 output_text。"
                "可能是模型只产出了推理过程就停了，或 max_output_tokens 太小。"
                + budget_note,
                retryable=True,
            )
        # ★ 见 AGENT_FAILURE_MARK 的注释：这句话不是答案，是兜底话术。
        #   不在这里拦，它会一路被当成正常文本带下去。
        if AGENT_FAILURE_MARK in text:
            raise LLMError(
                f"网关的 agent 层没有产出内容（回的是兜底话术：{text[:60]!r}）。"
                "★ 最常见的原因是 max_output_tokens 太小——"
                "`output_tokens` 是**推理 + 正文共享**的预算，模型把预算烧在思考上"
                "就写不出正文了。⚠️ 这种情况 `status` 仍然报 completed，靠它判断不了。"
                + budget_note,
                retryable=True,
            )
        return text

    def _post(self, body: dict, headers: dict, timeout: float) -> dict:
        """换生成后端时**只改这一个方法**。

        留这个口子是因为 OpenClaw 每次调用固定多花约 14 500 输入 token
        的脚手架（见模块 docstring 第 2 条），那是厂商在付钱，
        但哪天要换成直连 MaaS，改动范围应该只到这里。
        """
        url = f"{self.url}{RESPONSES_PATH}"
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        try:
            return self._transport(url, raw, headers, timeout)
        except urllib.error.HTTPError as exc:
            raise _http_error(exc) from exc
        except urllib.error.URLError as exc:
            raise LLMError(
                f"连不上 OpenClaw 网关（{self.url}）：{exc.reason}。"
                "用 `systemctl status openclaw` 确认它活着。",
                retryable=True,
            ) from exc
        except TimeoutError as exc:
            raise LLMError(
                f"网关超过 {timeout:.0f} 秒没有回应。", retryable=True
            ) from exc


def _http_error(exc: urllib.error.HTTPError) -> LLMError:
    """HTTP 错误 → 能照着做的提示。**不回显请求头**（里面有令牌）。"""
    code = exc.code
    detail = ""
    try:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
    except Exception:  # pragma: no cover - 读不到就算了
        detail = ""

    if code == 404:
        return LLMError(
            f"网关返回 404（{RESPONSES_PATH}）。"
            "★ 确认走的是 Responses API——`/v1/chat/completions` "
            "OpenClaw **不支持**，照 OpenAI 的习惯写会得到这个 404。"
            f"回包：{detail}",
            retryable=False,
        )
    if code in (401, 403):
        return LLMError(
            "网关拒绝了这个令牌。检查 ~/.openclaw/openclaw.json 的 "
            f"gateway.auth.token 与 gateway.auth.mode。回包：{detail}",
            retryable=False,
        )
    return LLMError(
        f"网关返回 {code}。回包：{detail}",
        # 5xx 是网关那边的问题，稍后可能就好了；4xx 是我们发得不对
        retryable=code >= 500,
    )


def _urllib_transport(url: str, body: bytes, headers: dict, timeout: float) -> dict:
    """默认传输：标准库 `urllib`。

    **不引 httpx / requests**：`edge/` 这一层要能在盒子上独立跑，
    而对本机 127.0.0.1 发一个 POST，标准库完全够用。
    """
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read()
    return json.loads(raw.decode("utf-8"))


_client: GatewayClient | None = None


def get_client() -> GatewayClient:
    """进程内唯一的客户端。**不缓存令牌**——令牌只在调用时现读。"""
    global _client
    if _client is None:
        _client = GatewayClient()
    return _client
