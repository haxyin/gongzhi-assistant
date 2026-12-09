"""知识库 API —— 上传 / 检索 / 答疑。

## 这一层只做四件事

1. **背压**：上传是有代价的。一份 200MB 的教材要在**单 worker** 上跑几分钟到
   几十分钟（实测 1000 块约 10.8 分钟）。所以接口层要在收文件**之前**
   就把闸门关上，而不是收完再告诉老师「排队太长了」。
2. **multipart → 暂存文件**：边收边写，不把整个文件读进内存。
3. **形状转换**：`QAAnswer` / `KBDocument` 直接回——契约层已经是正确的 JSON 形状，
   在这一层再拼一遍字典迟早会和契约漂移。
4. **异常 → HTTP 状态码**，并且一律带上 `hint`：老师看到的不该是 「500 Internal
   Server Error」，而是「下一步该做什么」。

## ★ 为什么必须是 `APIRouter` 且注册在 SPA 兜底路由之前

`app.py` 末尾有一条 `@app.get("/{full_path:path}")` 兜底路由，它把**任何**没被
前面匹配到的路径都回成 `index.html`。这个 router 一旦注册晚了，
`/api/kb/documents` 会返回一份 HTML——前端报的错会是「JSON 解析失败」，
跟「路由顺序」看起来毫无关系。`tests/test_kb_api.py` 有一条测试专门盯着它。

## ★ 只经 `get_kb_service()` 拿服务，绝不 import `edge.*`

接口层就是用来挡住「模型在不在」这件事的：以后换检索后端、换嵌入模型、
甚至把知识库挪到另一个进程，都不该改到这里。`tests/test_kb_imports.py`
里有一条静态检查盯着它。
"""

from __future__ import annotations

import shutil
from typing import Annotated, Any

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field

from contracts.kb import (
    DEFAULT_TOP_K,
    MAX_TOP_K,
    INGEST_STATE_CN,
    CourseBusy,
    KBDocument,
    KBStats,
    SearchHit,
    doc_kind_from_filename,
)
# ★ 409 文案要认任务 kind（把「课程教学计划」和「第 N 周」分开报）。
#   那个判断住在 `contracts/lesson.py` 的 `job_where_cn` 里——**只此一份**，
#   这里不再 import `COURSE_PLAN_KIND`、也不再自己写 `if kind == …`：
#   每多一处判断就多一处能漏掉 kind 的地方，而漏掉的症状是念出一个
#   根本不存在的「第 16 周」（`course_plan` 的 `week` 存的是总周数）。
from contracts.lesson import job_where_cn
from interfaces.kb_service import get_kb_service

router = APIRouter(prefix="/api/kb", tags=["kb"])

# 排队上限。★ 这不是性能参数，是**磁盘与耐心**的参数：
# 单 worker 处理一份讲义约 30 秒、一本教材几十分钟，队列一旦长到几十份，
# 老师就再也说不清「我传的那份到底进没进去」。与其让他等，不如当场告诉他等一等。
# 50 份对「一学期的课」是够的。
MAX_OUTSTANDING = 50

# 单份文件上限。教材 PDF 常见 100–300MB，给到 512MB。
# 超了直接 413——不然会先写满磁盘再失败。
MAX_UPLOAD_BYTES = 512 * 1024 * 1024

# 复制暂存文件的块大小。`shutil.copyfileobj` 的默认值也是这个。
_COPY_CHUNK = 64 * 1024


# --------------------------------------------------------------------------
# 请求体。放在路由层而不是 contracts/：它们是**这一个接口的入参形状**，
# 不是跨模块共享的领域契约。领域契约在 `contracts/kb.py`。
# --------------------------------------------------------------------------


class CourseBody(BaseModel):
    """新建课程。**JSON 而不是表单**——上传走 multipart 是被迫的（文件在里面），
    课程没有这个约束，而表单编码要前端手工拼 `FormData`，没必要。"""

    name: str
    code: str = ""
    term_year: int = 0
    term_half: int = 1


class SearchBody(BaseModel):
    query: str
    # 上限在这里就先拦住（422），`KnowledgeBase.search` 里还有一次夹取——
    # 两层都要：前者给前端一个明确的错，后者防的是绕过 HTTP 的调用方。
    top_k: int = Field(default=DEFAULT_TOP_K, ge=1, le=MAX_TOP_K)
    course_id: str | None = None


class AskBody(BaseModel):
    """答疑入参。

    ⚠️ 这里**不校验** `question` 非空：空问题走 `KnowledgeBase.ask` 的
    「问题为空」分支，返回 `answered=False` + `refusal_reason`，是 200。
    把它变成 422 会让「文案各不相同的拒答」分裂成两种前端处理路径，
    而拒答本来就该是一条正常业务结果，不是异常。
    """

    question: str
    course_id: str | None = None


def _fail(status: int, error: str, hint: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"error": error, "hint": hint})


def _service_or_503():
    """拿服务，不可用就 503。

    ★ 不可用时**必须**报错而不是回空列表：回空的话老师看到的是
    「一份资料都没有」，会去重新上传——而他手上的资料完全没问题，
    真正坏的是后端。`reason` 是构造失败的具体原因（缺哪个依赖 / 数据目录建不出来）。
    """
    service = get_kb_service()
    try:
        available = service.is_available()
    except Exception as exc:  # 探测本身出意外也不能 500——那是「不可用」的一种
        raise _fail(
            503,
            f"知识库状态探测失败：{exc.__class__.__name__}: {exc}",
            "看 `systemctl status gongzhi-web` 与 `journalctl -u gongzhi-web`。",
        ) from exc
    if not available:
        # `KnowledgeBase` 没有 `reason` 属性（它正常时不需要理由），
        # 只有降级实现有。所以用 getattr 取，缺省是一句通用说明。
        reason = getattr(service, "reason", "") or "这台机器上的知识库后端没有就绪。"
        raise _fail(
            503,
            reason,
            "知识库需要 BGE-M3 与 RapidOCR 模型文件。"
            '在盒子上装：venv/bin/pip install -e ".[local]"',
        )
    return service


# --------------------------------------------------------------------------
# 状态
# --------------------------------------------------------------------------


@router.get("/status")
def kb_status() -> dict[str, Any]:
    """知识库自身状态。**知识库页面每次进来先调这个。**

    ★ 这个接口即使后端不可用也返回 **200**（`available: false`）——
    和 `status.py` 的云端探测一个道理：我们要回答的是「能不能干活」，
    不是一个错误。前端据此渲染「知识库不可用 + 原因」，
    而不是让整页塌掉剩一个报错框。

    比计划里多了这一条路由：计划列的 8 条里没有它，但少了它，
    「后端不可用」只能靠列表为空来推断——那正是本文件 `_service_or_503`
    要避免的「老师以为自己的资料没了」。
    """
    service = get_kb_service()
    try:
        available = bool(service.is_available())
    except Exception:
        available = False

    payload: dict[str, Any] = {
        "available": available,
        "capabilities": sorted(service.capabilities()),
        "stats": KBStats().model_dump(),
        "outstanding": 0,
        "max_outstanding": MAX_OUTSTANDING,
        "max_upload_bytes": MAX_UPLOAD_BYTES,
    }
    if not available:
        payload["reason"] = (
            getattr(service, "reason", "") or "知识库后端没有就绪。"
        )
        return payload

    try:
        payload["stats"] = service.stats().model_dump()
        payload["outstanding"] = service.count_outstanding()
    except Exception as exc:
        # 读不到统计不该让页面打不开——数字显示为 0，原因记在 note 里
        payload["note"] = f"统计读取失败：{exc.__class__.__name__}"
    return payload


# --------------------------------------------------------------------------
# 课程
# --------------------------------------------------------------------------


@router.get("/courses")
def list_courses(only_with_documents: bool = False) -> dict[str, Any]:
    """课程列表。上传表单的下拉用它。

    不可用时返回空列表 + `available: false`（200），不是 503——
    下拉框空着不影响页面渲染。

    `?only_with_documents=true` 只回**还有资料在**的课（知识库页面用）。

    ★ 为什么需要这个参数（2026-10-04 用户报的 bug）：删掉一门课的最后一份资料
    只会删文档行，**课程行不跟着资料删**（教案那边的计划/教案按 `course_id`
    引用它，跟着删就把十几周教案变成孤儿）。可下拉是照课程表列的，于是老师
    删光资料之后，「选已有的课」里那门课还在，看着像没删干净。
    ⚠️ **默认仍是不过滤**：教案页面的课程选择器要的是全部课程——一门课资料删光了，
    它的课程教学计划和教案还在，不能因此从教案页面上消失。
    ⚠️ 2026-10-04 补：上面说的是**删资料不连带动课程行**，不等于课程删不掉。
    整门课可以显式删（见下面的 `DELETE /courses/{course_id}`），所以知识库页那块
    「课程」卡片用的是**不过滤**的这份——**空课恰恰是最需要被删掉的那一类**，
    拿过滤后的列表做管理入口就永远删不掉它们。
    """
    service = get_kb_service()
    try:
        courses = service.list_courses(only_with_documents=only_with_documents)
    except Exception:
        courses = []
    return {
        "available": bool(getattr(service, "is_available", lambda: False)()),
        "courses": [c.model_dump(mode="json") for c in courses],
    }


@router.post("/courses", status_code=201)
def create_course(body: CourseBody) -> dict[str, Any]:
    """新建课程。**重名不报错**，返回已有的那门。

    老师每传一份资料都要选一次课程，重名报错会让人没法用
    （见 `KBService.ensure_course`）。
    """
    name = (body.name or "").strip()
    code = (body.code or "").strip()
    term_year, term_half = body.term_year, body.term_half
    if not name:
        raise _fail(400, "课程名不能为空", "填一个课程名，例如「编译原理」。")
    if term_half not in (1, 2):
        raise _fail(400, "学期只能填 1 或 2", "上半年填 1，下半年填 2。")

    service = _service_or_503()
    try:
        course = service.ensure_course(name, code or None, term_year, term_half)
    except Exception as exc:
        raise _fail(
            500,
            f"建课程失败：{exc.__class__.__name__}: {exc}",
            "看 `journalctl -u gongzhi-web -n 50`。",
        ) from exc
    return course.model_dump(mode="json")


#: 入库状态的中文说法。老师看不懂 `embedding`，而 409 的文案要让他
#: 知道去「资料列表」里找哪个词。
#:
#: ★ 2026-10-06：措辞搬到 `contracts/kb.py` 的 `INGEST_STATE_CN` 了，
#:   这里只是个别名。侧边栏的「任务队列」面板（`web/backend/tasks.py`）
#:   要说同一批词，两处各写一份就会在改词时只改到一处。
#: ⚠️ 前端 `Knowledge.tsx` 那份**照旧独立**——跨语言没法共享。
_INGEST_CN = INGEST_STATE_CN

#: 409 文案里最多列几项。列全了是十几份文件名糊一屏，老师反而读不出重点
#: ——剩下的一律折成「等 N 份」。
_BUSY_NAMES = 3
_BUSY_WEEKS = 5


def _busy_text(busy: CourseBusy) -> tuple[str, str]:
    """把 `CourseBusy` 翻成 (给老师看的话, 下一步该做什么)。

    ★★ 清单用的是**异常里带着的那一份**，也就是删课事务里**真实读到的**东西。
    绝不另开一个只读接口重查一遍再拿它当闸门：那等于把 `Store.delete_course`
    的原子性拆成两步，而拆掉之后漏进来的文档会变成**永久可搜的孤儿向量**
    （见 `contracts/kb.py` 的 `CourseBusy`）。

    ★ 文案里不出现任何运维命令——老师不是运维。同教案删计划那条
    （`web/backend/lesson.py`）。
    """
    parts: list[str] = []
    if busy.documents:
        names = "、".join(d.filename for d in busy.documents[:_BUSY_NAMES])
        rest = len(busy.documents) - _BUSY_NAMES
        if rest > 0:
            names += f" 等 {len(busy.documents)} 份"
        states = "、".join(
            sorted({_INGEST_CN.get(d.state, d.state.value) for d in busy.documents})
        )
        parts.append(f"{names}正在入库（{states}）")
    if busy.jobs:
        # 认 kind 的判断在 `job_where_cn` 里（`contracts/lesson.py`，**只此一份**）。
        # ⚠️ 别在这儿自己写 `if j.kind == …`：`course_plan` 那个任务的 `week`
        #    里存的是**总周数**，不认 kind 就会念出「第 16 周」这种不存在的任务。
        where = "、".join(
            job_where_cn(j.kind, j.week) for j in busy.jobs[:_BUSY_WEEKS]
        )
        if len(busy.jobs) > _BUSY_WEEKS:
            where += f" 等 {len(busy.jobs)} 个"
        parts.append(f"{where}的教案任务在跑")
    return "；".join(parts) or "这门课还有任务在跑", (
        "等这些任务跑完再删。它们跑完还要往这门课里写内容，"
        "现在删掉会留下搜得到、点不开的残留。"
        "进度看左下角的「任务队列」。"
    )


@router.get("/courses/{course_id}/deletion")
def preview_course_deletion(course_id: str) -> dict[str, Any]:
    """删这门课**会连带删掉什么**。确认框点开时现取。

    ★★ 这是一份**事前快照，不是闸门。** 它和老师点下确认之间隔着几秒，
    中间完全可能有人上传、有人点生成——它只用来把确认框的话说准
    （「会删掉 3 周教案」）。**删成没删成由 `DELETE` 那一发说了算**：
    它发现状态变了就回 409。
    ⚠️ 谁要是为了"消除这个竞态"把它改成删除前的检查，就等于把
    `Store.delete_course` 的原子性拆掉了（见 `contracts/kb.py` 的
    `CourseDeletionPreview`）。
    """
    service = _service_or_503()
    preview = service.deletion_preview(course_id)
    if preview is None:
        raise _fail(
            404, f"没有这门课：{course_id}", "刷新课程列表，它可能已经被删掉了。"
        )
    return preview.model_dump(mode="json")


@router.delete("/courses/{course_id}")
def delete_course(course_id: str) -> dict[str, Any]:
    """删掉整门课：资料、块、向量、规划、教案、任务记录。**不可撤销。**

    ★ 计数全部报回去（同删计划报 `deleted_lessons`/`deleted_jobs` 的规矩）：
    只说一句「已删除」，老师没法确认删掉的是不是他以为的那些。

    ★ 这条是**整个 KB 路由的第一条 409**，语义和教案侧一致
    （「你说的这个状态已经过期 / 有活在跑」）：这门课还有资料在入库、或者
    还有教案任务在跑，就**一个字节都不删**。理由不是体面，是会留下
    永久垃圾——见 `Store.delete_course` 的 docstring。
    """
    service = _service_or_503()
    try:
        result = service.delete_course(course_id)
    except CourseBusy as busy:
        error, hint = _busy_text(busy)
        raise _fail(409, error, hint) from busy
    if result is None:
        raise _fail(
            404, f"没有这门课：{course_id}", "刷新课程列表，它可能已经被删掉了。"
        )
    return {"deleted": True, **result.model_dump(mode="json")}


# --------------------------------------------------------------------------
# 上传
# --------------------------------------------------------------------------


@router.post("/documents", status_code=202)
def upload_documents(
    files: Annotated[list[UploadFile], File()],
    course_name: Annotated[str, Form()],
    kind: Annotated[str, Form()] = "",
) -> dict[str, Any]:
    """上传资料 → 落盘 → 排队 → 立刻返回 `doc_id`。

    **202 而不是 200**：这时文档还只是 `pending`，解析、OCR、向量化都在后台。
    回 200 会让前端以为「传完了就能搜了」，老师搜不到会以为检索坏了。

    ## ★ 为什么是同步 `def` 而不是 `async def`

    Starlette 在调用处理函数**之前**就已经把整个 multipart 收完了
    （大于 1MB 的部分 spool 到 `TMPDIR` 下的临时文件）。所以这里没有
    「边收边写」可言，`await file.read()` 只是从临时文件读第二遍。

    写成 `async def` 反而是错的：拷一个 300MB 的文件到磁盘是纯阻塞 IO，
    放在事件循环线程里会把 `/api/status` 一起卡住——首页每 15 秒轮询一次
    （见 `status.py` 里那段 DNS 的教训，同一个坑）。同步 `def` 由 FastAPI
    丢进线程池，事件循环不受影响。

    ⚠️ **`TMPDIR` 必须指到数据目录**（systemd unit 里设）：
    `PrivateTmp=true` 时 `/tmp` 是 tmpfs，也就是内存。一份 300MB 的教材
    先落 300MB 内存再写盘，8GB 的盒子会被打爆。单位文件里已设。

    批量上传**逐个报告结果**：五份里坏了一份，不该把另外四份一起退掉。
    """
    course_name = (course_name or "").strip()
    if not course_name:
        raise _fail(400, "请先选择或新建课程", "资料必须挂在某门课下，检索才能按课过滤。")
    if not files:
        raise _fail(400, "没有收到文件", "拖一个 PDF / PPT / Word / 图片进来。")

    service = _service_or_503()

    # ★ 背压：在收文件**之前**判。先收完再拒等于白写一遍磁盘。
    try:
        outstanding = service.count_outstanding()
    except Exception:
        outstanding = 0
    if outstanding >= MAX_OUTSTANDING:
        raise _fail(
            503,
            f"还有 {outstanding} 份资料在排队处理，先等一等",
            "解析与向量化是单线程跑的（盒子上要串行用 CPU）。"
            "等前面的处理完再传，或稍后刷新看进度。",
        )

    course = service.ensure_course(course_name)
    course_id = course.course_id

    accepted: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []

    for upload in files:
        name = (upload.filename or "").strip()
        if not name:
            # 防御性：`filename` 为空的 part 会被 Starlette 当成普通表单字段，
            # 根本进不到这里（FastAPI 先回 422）。留着是为了万一以后
            # 换了 multipart 解析实现，也不会拿空名字去落盘。
            rejected.append({"filename": "", "error": "文件名为空"})
            continue

        # `allocate_upload` 只分配路径，真正的接收由我们拷贝——
        # 见 `KBService.allocate_upload` 的 docstring（不要改成「收一个文件对象」）
        doc_id, part = service.allocate_upload(name)
        try:
            with part.open("wb") as out:
                size = _copy_limited(upload.file, out, MAX_UPLOAD_BYTES)
        except _TooBig:
            _discard(part)
            rejected.append({
                "filename": name,
                "error": f"超过 {MAX_UPLOAD_BYTES // 1048576}MB 上限",
            })
            continue
        except OSError as exc:
            _discard(part)
            rejected.append({
                "filename": name,
                "error": f"写入失败：{exc.__class__.__name__}",
            })
            continue
        finally:
            upload.file.close()

        if size == 0:
            _discard(part)
            rejected.append({"filename": name, "error": "文件是空的"})
            continue

        try:
            record = service.commit_upload(
                doc_id, course_id, name,
                kind or doc_kind_from_filename(name).value,
            )
        except Exception as exc:
            # 转正或登记失败：**必须**把暂存文件删掉。
            # 留着的话它会一直躺到下次 `sweep_orphan_files()`，
            # 而在那之前老师看到的磁盘占用和文档列表对不上。
            _discard(part)
            rejected.append({
                "filename": name,
                "error": f"登记失败：{exc.__class__.__name__}: {exc}",
            })
            continue

        accepted.append({
            "doc_id": record.doc.doc_id,
            "filename": name,
            "state": record.state.value,
            "note": record.note,
        })

    if not accepted:
        raise _fail(
            400,
            "这些文件都没能收下",
            "；".join(f"{r['filename'] or '(无名)'}: {r['error']}" for r in rejected),
        )

    return {
        "accepted": accepted,
        "rejected": rejected,
        "course_id": course_id,
        "course_name": course.name,
        # 重新读一次真实队列长度，别自己数：期间 worker 可能已经处理掉几份。
        # 读不到就退回「进来时的长度 + 这次收下的」，只是显示用的估计值。
        "outstanding": _quiet(
            lambda: service.count_outstanding(), outstanding + len(accepted)
        ),
    }


class _TooBig(Exception):
    """超过单份文件上限。内部信号，不往外抛。"""


def _copy_limited(src, dst, limit: int) -> int:
    """把 `src` 拷到 `dst`，超过 `limit` 立刻中断。返回写入字节数。

    ★ **边拷边判**，不能先写完再 `stat()` 比大小：先写完的话，一个 8GB 的
    文件会先把磁盘写满、再被拒绝——那台盒子上还跑着别的服务，
    写满磁盘的后果比拒绝一次上传严重得多。
    """
    total = 0
    while True:
        chunk = src.read(_COPY_CHUNK)
        if not chunk:
            return total
        total += len(chunk)
        if total > limit:
            raise _TooBig
        dst.write(chunk)


def _discard(part) -> None:
    """删掉暂存文件。删不掉也不抛——不能因为清理失败而把主流程的错误盖掉。"""
    try:
        part.unlink(missing_ok=True)
    except OSError:
        pass


# --------------------------------------------------------------------------
# 文档
# --------------------------------------------------------------------------


@router.get("/documents")
def list_documents(course_id: str | None = None) -> dict[str, Any]:
    """文档列表，含 `state` / `progress`。

    前端靠 `state` 决定显示进度条还是「失败 + 原因」。
    """
    service = get_kb_service()
    try:
        documents = service.list_documents(course_id)
    except Exception as exc:
        raise _fail(
            500,
            f"读取文档列表失败：{exc.__class__.__name__}: {exc}",
            "看 `journalctl -u gongzhi-web -n 50`。",
        ) from exc
    return {
        "available": bool(getattr(service, "is_available", lambda: False)()),
        "outstanding": _quiet(lambda: service.count_outstanding(), 0),
        "documents": [d.model_dump(mode="json") for d in documents],
    }


@router.get("/documents/{doc_id}")
def get_document(doc_id: str, preview: int = 5) -> dict[str, Any]:
    """文档详情 + 切块预览。

    ★ 切块预览是**必须**给的：老师要能看见「切成了什么样」才敢信检索结果。
    只显示「已入库 42 块」，他没有任何办法判断切得好不好。
    """
    service = _service_or_503()
    record = service.get_document(doc_id)
    if record is None:
        raise _fail(404, f"没有这份文档：{doc_id}", "刷新列表，它可能已经被删掉了。")

    limit = max(0, min(int(preview), 20))
    return {
        "document": record.model_dump(mode="json"),
        "chunks": [c.model_dump(mode="json") for c in service.preview_chunks(doc_id, limit)],
    }


@router.delete("/documents/{doc_id}")
def delete_document(doc_id: str) -> dict[str, Any]:
    """删除文档、它的块与向量，以及**落盘的原件**。

    原件必须一起删：里面可能是学生作业的照片，也可能是只授权给这门课的教材。
    """
    service = _service_or_503()
    if not service.delete_document(doc_id):
        raise _fail(404, f"没有这份文档：{doc_id}", "刷新列表。")
    return {"deleted": True, "doc_id": doc_id}


# --------------------------------------------------------------------------
# 检索与答疑
# --------------------------------------------------------------------------


@router.post("/search")
def search(body: SearchBody) -> dict[str, Any]:
    """纯检索。**不经过生成**，所以断网也能用，且返回的是原文片段。"""
    service = _service_or_503()
    hits: list[SearchHit] = service.search(body.query, body.top_k, body.course_id)
    return {
        "query": body.query,
        "hits": [h.model_dump(mode="json") for h in hits],
    }


@router.post("/ask")
def ask(body: AskBody) -> dict[str, Any]:
    """就着自己的资料提问，返回**带引用**的答案。

    ★ `answered=False` 是 200，不是错误。那是检索门控正常工作
    （相似度不足 → 拒答，见 `contracts/kb.py` 的 `MIN_SIMILARITY`）。
    把它当异常处理，前端就会把「这道题资料里没有」显示成系统故障。
    """
    service = _service_or_503()
    answer = service.ask(body.question, body.course_id)
    return answer.model_dump(mode="json")


@router.get("/stats")
def stats() -> dict[str, Any]:
    """概览数字。知识库页顶部那一排。"""
    service = _service_or_503()
    payload = service.stats().model_dump()
    payload["outstanding"] = _quiet(lambda: service.count_outstanding(), 0)
    payload["max_outstanding"] = MAX_OUTSTANDING
    return payload


def _quiet(fn, default):
    """调一个不该让接口倒下的读接口。失败就给默认值。

    统计数字读不到没什么大不了；为此回 500 会让整个页面打不开，
    而老师其实只是看不到「共 42 块」这个数字。
    """
    try:
        return fn()
    except Exception:
        return default
