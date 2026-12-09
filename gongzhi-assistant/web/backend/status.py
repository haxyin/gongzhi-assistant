"""盒子运行时状态采集。

只做一件事：**让老师一眼看出「现在能不能干活」。**

为什么这件事必须做：R2 已定案（2026-09-24）——生成走盒子自带的**云端** MaaS。
校园网一断、认证过期、网线被拔，教案/判分/答疑就全部不可用，只剩检索与 OCR。
若不显式告知，老师会对着转圈猜，最后归因成「这盒子质量不行」。

全部用标准库实现，**不引入 psutil 等依赖**——
盒子上的 Python 环境越干净越好维护。
"""

from __future__ import annotations

import concurrent.futures
import json
import shutil
import socket
import threading
import time
import urllib.error
import urllib.request
from typing import Any

# ── R2 定案：生成走盒子自带的云端 MaaS ──────────────────────────────
# 实测（2026-09-24）：maas.mdt4sme.cn:3000 可达，解析到 222.173.32.2
# （与厂商云管理通道同 IP）。备用通道 39.105.144.70 连接超时，已死。
CLOUD_MODEL_HOST = "maas.mdt4sme.cn"
CLOUD_MODEL_PORT = 3000
CLOUD_MODEL_NAME = "MiniMax-M2.1"

# 探活总预算（秒），**含 DNS 解析**。
#
# ★ 这里有个必须记住的坑（2026-09-24 实测踩到）：
#   `socket.create_connection(timeout=)` 和 `urlopen(timeout=)` 的 timeout
#   **都不管 DNS**。DNS 是阻塞调用，没有超时参数。盒子在没有外网的教室里
#   （或校园网认证过期时），DNS 服务器不可达，`getaddrinfo` 会一直等到解析器
#   放弃——默认 5 秒 × 名称服务器数 × 重试次数，**实测卡了 10 秒以上**。
#   首页每 15 秒轮询一次，请求直接堆起来，老师看到的就是一个转圈的页面。
#   所以：整块探测丢进线程池，用 `future.result(timeout=)` 兜总账。
PROBE_TIMEOUT_S = 3.0

# 探测结果缓存。前端 15 秒轮询一次，缓存至少要覆盖一个轮询周期，
# 否则每次都真去打网络。**失败的结果缓存短一些**——网络恢复了要能很快反映出来。
_CACHE_TTL_OK_S = 20.0
_CACHE_TTL_FAIL_S = 5.0


def _meminfo() -> dict[str, Any]:
    """从 /proc/meminfo 读内存。返回字节数。"""
    want = {"MemTotal": "total", "MemAvailable": "available", "SwapTotal": "swap_total",
            "SwapFree": "swap_free"}
    out: dict[str, Any] = {}
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                key, _, rest = line.partition(":")
                if key in want:
                    out[want[key]] = int(rest.strip().split()[0]) * 1024
    except OSError:
        return {}
    total, avail = out.get("total"), out.get("available")
    if total and avail:
        out["used"] = total - avail
        out["used_pct"] = round((total - avail) / total * 100, 1)
    return out


def _disk(path: str = "/") -> dict[str, Any]:
    """磁盘占用。

    用 `shutil.disk_usage` 而非 `os.statvfs`——后者在 Windows 上不存在，
    而开发机是 Windows、目标是 Linux，**同一份代码要两边都能跑**。
    """
    try:
        total, used, free = shutil.disk_usage(path)
    except OSError:
        return {}
    return {
        "total": total,
        "used": used,
        "free": free,
        "used_pct": round(used / total * 100, 1) if total else None,
    }


# 探测专用线程池。**单线程**是刻意的：
# 若某次探测卡在 DNS 上，后续探测会排在它后面并各自超时返回，
# 线程数不会无限增长；卡住的那次一旦返回，后面立刻恢复正常。
_probe_pool = concurrent.futures.ThreadPoolExecutor(
    max_workers=1, thread_name_prefix="cloud-probe"
)

_probe_cache: dict[str, Any] | None = None
_probe_cache_at: float = 0.0
_cache_lock = threading.Lock()

# 探测失败时的兜底结果。老师看到的是「用不了」，不是「页面坏了」。
_PROBE_FAILED_DETAIL = "探测超时：当前网络无法解析或连接模型服务"


def _probe_cloud_model_blocking() -> dict[str, Any]:
    """真正去打网络的那一半。**可能卡住**，只在 `_probe_cloud_model` 里被调用。"""
    result: dict[str, Any] = {
        "endpoint": f"http://{CLOUD_MODEL_HOST}:{CLOUD_MODEL_PORT}/v1",
        "model": CLOUD_MODEL_NAME,
        "available": False,
        "latency_ms": None,
        "detail": "",
    }

    t0 = time.monotonic()
    try:
        with socket.create_connection((CLOUD_MODEL_HOST, CLOUD_MODEL_PORT),
                                      timeout=PROBE_TIMEOUT_S):
            pass
    except OSError as exc:
        result["detail"] = f"连不上模型服务：{type(exc).__name__}"
        result["latency_ms"] = round((time.monotonic() - t0) * 1000)
        return result

    result["latency_ms"] = round((time.monotonic() - t0) * 1000)

    # TCP 通了，再看 HTTP 层有没有响应（401/200 都算服务在）
    url = result["endpoint"] + "/models"
    try:
        with urllib.request.urlopen(url, timeout=PROBE_TIMEOUT_S) as resp:
            payload = json.loads(resp.read())
        ids = [m.get("id") for m in (payload.get("data") or [])]
        result["available"] = True
        result["detail"] = f"服务正常，模型：{', '.join(filter(None, ids)) or '未列出'}"
    except urllib.error.HTTPError as exc:
        # 401/403 = 服务活着但凭据不对 → 对外仍是「生成可用」，但记下实情
        if exc.code in (401, 403):
            result["available"] = True
            result["detail"] = f"服务可达（HTTP {exc.code}，凭据需部署时配置）"
        else:
            result["detail"] = f"服务返回 HTTP {exc.code}"
    except (urllib.error.URLError, OSError, json.JSONDecodeError, ValueError) as exc:
        result["detail"] = f"服务无响应：{type(exc).__name__}"

    return result


def _probe_cloud_model(now: float | None = None) -> dict[str, Any]:
    """探云端生成能力。**保证在 PROBE_TIMEOUT_S 内返回**，绝不卡住首页。

    两层保险：
      1. 整块探测丢进单线程池，`future.result(timeout=)` 兜住**含 DNS 在内**的总耗时
         （`_probe_cloud_model_blocking` 里的 timeout 管不到 DNS，见文件头的说明）
      2. 结果缓存——前端 15 秒轮询，缓存挡掉绝大部分真实网络调用

    注意：401 也算「服务在」。我们要回答的是「能不能干活」，
    不是「凭据对不对」——后者是部署时的问题，不是老师该操心的。
    """
    global _probe_cache, _probe_cache_at

    now = time.monotonic() if now is None else now

    with _cache_lock:
        if _probe_cache is not None:
            ttl = _CACHE_TTL_OK_S if _probe_cache["available"] else _CACHE_TTL_FAIL_S
            if now - _probe_cache_at < ttl:
                return _probe_cache

    try:
        result = _probe_pool.submit(_probe_cloud_model_blocking).result(
            timeout=PROBE_TIMEOUT_S
        )
    except concurrent.futures.TimeoutError:
        result = {
            "endpoint": f"http://{CLOUD_MODEL_HOST}:{CLOUD_MODEL_PORT}/v1",
            "model": CLOUD_MODEL_NAME,
            "available": False,
            "latency_ms": None,
            "detail": _PROBE_FAILED_DETAIL,
        }
    except Exception as exc:  # 兜底：探测本身出任何意外，也不能让首页 500
        result = {
            "endpoint": f"http://{CLOUD_MODEL_HOST}:{CLOUD_MODEL_PORT}/v1",
            "model": CLOUD_MODEL_NAME,
            "available": False,
            "latency_ms": None,
            "detail": f"探测异常：{type(exc).__name__}",
        }

    with _cache_lock:
        _probe_cache, _probe_cache_at = result, now
    return result


# 模块就绪状态。**如实标注**，不粉饰——
# 挂起的模块写挂起，老师看到的是实情，不是愿望。
_MODULES = [
    # 2026-09-24 翻成 ready：上传 → 解析 → 切块 → 向量化 → 检索 → 带引用答疑
    # 已经在 `/api/kb` 上线。★ 这里刻意**不去探**知识库的真实可用性
    # （那要构造 Store、碰 SQLite），概览页的探针必须永远是纯读的——
    # 这个接口上一版就是因为多做了一件事（DNS 探测）卡了 10 秒。
    # 「后端不可用」由知识库页面自己的 `/api/kb/status` 如实告知。
    {"id": "knowledge", "name": "知识库", "status": "ready",
     "note": "已上线：上传资料、按课程检索、带引用的答疑"},
    # 2026-09-28 翻成 ready：整门课规划 → 逐周教案 → 对齐审计 → 覆盖回写 →
    # 导出 pptx/docx 已在 `/api/lesson` 上线。同知识库那条，这里**刻意不去探**
    # 教案的真实可用性（那要构造 Store、起线程），概览页的探针必须永远是纯读的。
    # 「后端不可用 + 原因」由教案页面自己的 `/api/lesson/status` 如实告知。
    {"id": "lesson", "name": "课前教案", "status": "ready",
     "note": "已上线：整门课规划、逐周教案、对齐审计、导出 pptx/docx"},
    {"id": "grading", "name": "作业批改", "status": "planned",
     "note": "本期范围。"},
    # 2026-10-07 翻成 ready：名册 / 四维记录 / 综合评级 / 申诉 / 版本化配置 /
    # 名册与成绩导入已在 `/api/rating` 上线。★ 同上面两条，这里**刻意不去探**
    # 评级的真实可用性——那要构造 `RatingStudio`（**会跑数据库迁移**）、
    # 读 SQLite。概览页的探针必须永远是纯读的。
    # 「后端不可用 + 原因」由评级页面自己的 `/api/rating/status` 如实告知。
    #
    # ⚠️ 评级**不依赖知识库也不依赖模型栈**（见 `interfaces/rating_service.py`），
    # 所以这里的 ready 与上面两条不是一回事：知识库/教案的 ready 意思是
    # 「代码上线了，盒子上还得有模型」，而评级的 ready 是**开箱就能算分**。
    # note 里刻意把「需校方标定」留着——那不是没做完，是**必须由人拍板**
    # 的一步（赋分与权重是价值判断，代码裁定不了）。
    {"id": "rating", "name": "学生评级", "status": "ready",
     "note": "已上线：名册与成绩导入、四维记录、综合评级、申诉留痕。"
             "赋分与权重可配置，**启用前需校方标定**"},
    # 课中问答 2026-10-13 从 suspended 翻 ready。
    # ★ 挂起理由是「飞书企业资质未就绪」——那个理由**已经不成立了**：
    #   部署形态改成"每所学校在自己的飞书组织里建一个自建应用"，
    #   资质由学校的组织提供，回调走长连接、盒子不需要公网 IP
    #   （见 `评审材料-课堂语音问答链路.md` §1.3 / §1.4）。
    # 而且这一条**不依赖模型栈**（判分是纯规则字符串匹配），
    # 所以它的 ready 和评级一样是**开箱就能用**。
    {"id": "classroom", "name": "课中问答", "status": "ready",
     "note": "已上线：老师出题、学生飞书私聊作答、规则判分、参与度统计。"
             "**一次只出一道活跃题**。主观题、语音作答与评级联动未开"},
    {"id": "quiz_gen", "name": "课后命题", "status": "suspended",
     "note": "已挂起：课堂音视频来源未定"},
]


def collect_status() -> dict[str, Any]:
    """汇总一次运行时状态。"""
    return {
        "hostname": socket.gethostname(),
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "memory": _meminfo(),
        "disk": _disk("/"),
        "generation": _probe_cloud_model(),
        "modules": _MODULES,
    }
