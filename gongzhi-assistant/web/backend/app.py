"""FastAPI 应用 —— 同源部署（一个进程提供 API + 前端静态文件）。

见 `实施计划-v3.md` §2c。同源的好处：**没有 CORS、一个 systemd 服务、一个端口**，
在 8GB 的盒子上不必再起一个 nginx。

本地开发：后端跑在 :8000，前端用 Vite dev server 并 proxy 到 :8000。
生产    ：`npm run build` 产出 `frontend/dist/`，本应用直接 serve。
"""

from __future__ import annotations

import socket
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from interfaces.kb_service import get_kb_service
from interfaces.lesson_service import get_lesson_service
from interfaces.quiz_service import get_quiz_service
from interfaces.rating_service import get_rating_service

from .kb import router as kb_router
from .lesson import router as lesson_router
from .quiz import router as quiz_router
from .rating import router as rating_router
from .status import collect_status
from .tasks import router as tasks_router

DIST = Path(__file__).resolve().parent.parent / "frontend" / "dist"

# 应用标识。`/api/box` 拿它当「你是不是工智助手」的指纹，
# `tools/find-box.ps1` 认的就是这个字符串。**改它等于改探测协议**，两边一起改。
BOX_APP_ID = "gongzhi-assistant"
APP_VERSION = "0.1.0"


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """启停两个后台 worker：知识库入库、教案生成。

    ★ **没有它，排进去的任务会永远停在 `pending`。** worker 都是后台线程，
    只有 `start()` 会把它们拉起来。少了这一步，接口一切正常
    （202 + doc_id / job_id）、行也真的落到了盘上，但它永远不会变成
    `ready`——老师看到的是「一直排队中」，而日志里一条错误都没有。

    ⚠️ 这里**不因为某个后端起不来就让应用起不来**：没有模型栈的机器上
    `get_kb_service()` 返回降级实现，`start()` 是空实现。一个知识库的问题
    不该让老师的概览页也打不开（同 `interfaces/kb_service.py` 的约定）。
    教案那边同理——它的降级实现还能把**为什么**不可用说清楚。
    """
    kb = get_kb_service()
    try:
        kb.start()
    except Exception:  # pragma: no cover - 降级实现的 start 不会抛
        pass

    # 教案 worker。**它是个独立的线程**（`edge/lesson.py`），
    # 不复用知识库那条队列——那边的注释记录了它修过的每个 bug
    # （数据库即队列、attempts 在认领时 +1、崩溃循环），动它的风险
    # 大于多起一个线程。
    # ⚠️ 少了这一步，排进去的教案任务**永远不会被认领**：接口回 202、
    #    行也真的写进了库，但状态永远停在 pending，而日志里一条错误都没有。
    lesson = get_lesson_service()
    try:
        lesson.start()
    except Exception:  # pragma: no cover - 降级实现的 start 不会抛
        pass

    # 评级。★ **空实现**——rating 没有后台 worker（见 `edge/rating.py`：
    # 解析是纯本地、亚秒、班级量级，两条「走队列」的判据都不成立）。
    #
    # 为什么还是调一次：让 `lifespan` 对三个服务一视同仁。省掉这一句的话，
    # 将来给 rating 加钩子的人得回来在 `app.py` 里补一处 `hasattr` 判断，
    # 而漏掉它的症状是「钩子写了但从来不跑」，日志里一条错误都没有。
    rating = get_rating_service()
    try:
        rating.start()
    except Exception:  # pragma: no cover - 降级实现的 start 不会抛
        pass

    # 课中私聊作答。★ **空实现**——判分是纯规则字符串匹配、落库是 SQLite，
    # 没有后台 worker，也没有任何模型调用。
    #
    # ★ 这一条比 rating 那条更要紧：课堂问答是**上课铃响着的时候**用的，
    #   它的可用性不该跟着模型栈走（见 `interfaces/quiz_service.py`）。
    quiz = get_quiz_service()
    try:
        quiz.start()
    except Exception:  # pragma: no cover - 降级实现的 start 不会抛
        pass

    yield

    # 停 worker。**等它们自己收尾**——正在跑的 OCR 是 5.2 秒级、
    # 一次教案生成最多 180 秒。
    #
    # ⚠️⚠️ 两个 worker **串行**停就是 30 + 30 = 60 秒，systemd 的
    # `TimeoutStopSec` 必须大于**这个和**（unit 里设的是 70），
    # 否则 SIGKILL 会在收尾到一半时落下来。
    # 教案那边被丢下的任务由**下次启动的 `reconcile_lesson_jobs()` 退回 pending**，
    # 所以强行打断不会丢数据——但会让「重启一次就重跑一遍教案」，白花钱。
    for svc in (rating, lesson, kb):
        try:
            svc.stop()
        except Exception:  # pragma: no cover
            pass


app = FastAPI(
    title="工智助手",
    version=APP_VERSION,
    description="高校教师 AI 助教 · 教师 Web 控制台",
    lifespan=lifespan,
)


@app.get("/api/health")
def health() -> dict[str, str]:
    """存活探针。供 systemd / 反代使用，不碰模型。"""
    return {"status": "ok"}


# ★ 自报身份。**给「找盒子」用的**，不是给老师看的。
#
# 为什么需要它：盒子换了网络，IP 就变；而按名字找（`gongzhi.local` / `gongzhi`）
# 靠 mDNS / LLMNR，**两者都要组播**，很多路由器（含小米的默认设置）会拦掉。
# 2026-09-27 实测：网线直连时 `gongzhi.local` 通，换了 Wi-Fi 路由器就不通，
# 而单播完全正常 —— 所以**不能把名字解析当成交付形态的登录方式**。
#
# 于是留一个能被扫描确认的指纹：客户端拿不到名字时，就扫自己所在的网段，
# 逐个问一句「你是不是工智助手」。`tools/find-box.ps1` 就是干这个的。
#
# ⚠️ 刻意**不返回**序列号和网卡地址：这个接口没有鉴权，
# 序列号是设备标识，没必要在局域网上广播。`app` 这一个字段就够做指纹了。
# 也刻意不列本机 IP：调用方**就是**用某个 IP 连过来的，它比我更清楚。
@app.get("/api/box")
def box_identity() -> dict[str, str]:
    return {
        "app": BOX_APP_ID,
        "name": "工智助手",
        "hostname": socket.gethostname(),
        "version": APP_VERSION,
    }


@app.get("/api/status")
def status() -> dict:
    """运行时状态。首页轮询这个接口。"""
    return collect_status()


# ── 422 响应：**去掉 `input`** ──────────────────────────────────


@app.exception_handler(RequestValidationError)
async def _validation_error_without_input(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """★★ 校验失败的响应里**不许带 `input`**。

    FastAPI 的默认实现会把出错的输入**原样回吐**：

        {"type": "...", "loc": ["body", "raw_answer"], "msg": "...",
         "input": "我叫张三，学号2023001"}

    而这个应用里有好几条路径的入参**就是个人信息**：
    学生私聊作答的原文、导入时的姓名学号、教案里老师写的学生例子……

    它出去的后果是双份的：**① 回到浏览器/机器人 ② 进 `journalctl`**。
    仓里已有的纪律是「姓名/学号不得写日志」，而默认的 422 正好**绕过了那条**。

    这里只留 `loc`（字段名）与 `msg`（说明文字），两者都不含输入值。
    各路由自己 catch 到 `ValidationError` 时走的是 `_field_problems`，
    和这里同一条纪律、同一个取舍。

    ⚠️ 没有一条测试依赖默认形状（它们只断言 422 这个码），所以这一改
    不影响既有行为——只是**少回吐了一段不该出去的文本**。
    """
    return JSONResponse(
        status_code=422,
        content={
            "detail": [
                {
                    "loc": list(err.get("loc", ())),
                    "msg": err.get("msg", "格式不对"),
                    "type": err.get("type", ""),
                }
                for err in exc.errors()
            ]
        },
    )


# 知识库：上传 / 检索 / 答疑。路由在 `kb.py`，9 条，全在 `/api/kb` 下。
#
# ★ 必须放在下面的 SPA 兜底路由**之前**。顺序错了的话 `/api/kb/documents`
#   会回一份 index.html，前端的报错是「JSON 解析失败」——跟路由顺序
#   看起来毫无关系，排查会绕很久。`tests/test_kb_api.py` 盯着这条。
app.include_router(kb_router)

# 教案：整门课规划 / 逐周生成 / 编辑 / 导出。路由在 `lesson.py`，全在 `/api/lesson` 下。
# ★ 同样必须在下面的 SPA 兜底路由**之前**。
app.include_router(lesson_router)

# 任务队列：侧边栏那个面板的只读聚合视图（入库 + 教案两条泳道）。
# 路由在 `tasks.py`，全在 `/api/tasks` 下。
# ★ 同上，必须在 SPA 兜底路由**之前**——否则 `/api/tasks` 会回一份 index.html，
#   前端的报错是「JSON 解析失败」，跟路由顺序看起来毫无关系。
app.include_router(tasks_router)

# 学生库与评级：名册 / 四维记录 / 评级 / 申诉 / 配置 / 导入。路由在 `rating.py`，
# 全在 `/api/rating` 下（**名册是它的子资源**，不是另一个 `/api/students`
# ——那样 SPA 兜底顺序这条纪律就要管两处）。
# ★ 同上，必须在 SPA 兜底路由**之前**。`tests/test_rating_api.py` 盯着这条。
app.include_router(rating_router)

# 课中私聊作答：出题 / 作答 / 绑定 / 统计。路由在 `quiz.py`，全在 `/api/quiz` 下。
# ★ 同上，必须在 SPA 兜底路由**之前**。`tests/test_quiz_api.py` 盯着这条。
app.include_router(quiz_router)


# ── 前端静态文件 ────────────────────────────────────────────────
# 注意：必须在所有 /api 路由**之后**注册，否则兜底路由会吞掉 API 请求。

if DIST.is_dir():
    app.mount("/assets", StaticFiles(directory=DIST / "assets"), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    def spa(full_path: str) -> FileResponse:
        """SPA 兜底：非 /api 路径一律回 index.html，交给前端路由。"""
        return FileResponse(DIST / "index.html")

else:  # 还没 build 过——给个能看懂的提示，而不是 404

    @app.get("/{full_path:path}", include_in_schema=False)
    def not_built(full_path: str) -> JSONResponse:
        return JSONResponse(
            status_code=503,
            content={
                "error": "前端尚未构建",
                "hint": "在 web/frontend 下执行：npm install && npm run build",
                "api": "后端已在运行，可直接访问 /api/status 与 /docs",
            },
        )
