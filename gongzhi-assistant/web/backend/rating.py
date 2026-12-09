"""学生库与评级 API —— 名册 / 四维记录 / 评级 / 申诉 / 配置 / 导入。

形状照 `lesson.py`：`_fail` 带 `hint`、`_service_or_503` 显式降级、
只经 `get_rating_service()` 拿服务（**不许 import `edge.*`**，
`tests/test_kb_imports.py` 有静态检查盯着）。

## ★ 路由必须注册在 SPA 兜底路由之前

同 `kb.py` / `lesson.py`：`app.py` 末尾那条 `@app.get("/{full_path:path}")`
会把任何漏网的路径回成 `index.html`，前端报的错是「JSON 解析失败」。
`tests/test_rating_api.py` 有一条测试专门盯着它。

## ★ 为什么是 `/api/rating` 而不是 `/api/students`

与 `status.py` 的 `id="rating"`、前端 `NAV` 的 `/rating`、模块名「学生评级」
一致。名册作为**子资源**挂在 `/api/rating/students` 下，于是
「只注册一个 router」——SPA 兜底顺序那条纪律只需要管一处。

⚠️ `contracts/common.py` 的 `ModuleId.ANALYTICS = "analytics"` **一个字都不改**。
它和 `status.py` 里 `id="rating"` 是**两条互不相干的命名线**
（`status.py` 的 `_MODULES` 根本不用 `ModuleId`）。新代码全线用 `rating`。

## ★ 六个 HTTP 状态码，各有各的意思，不许都揉成 500

| 情况 | 状态码 | 谁的问题 |
|---|---|---|
| 评级后端整个没就绪 | 503 + `reason` | 部署 |
| 不认识的文件格式 / 表头对不上 / 某一格不能用 | 400 | 老师手上的文件 |
| 还没确认的批次、还有没处置的行 | 409 + 计数 | 老师的下一步动作 |
| 冻结期间改记录 / 删有记录的学生 | 409 | 老师（先裁决申诉） |
| 这条记录 / 这个学生 / 这批导入不存在 | 404 | 调用方 |
| 零样本 | **200**，`rating: null` + `reason` | 没有 |

⚠️ 另有一个 **422**，不在 `_translate()` 的管辖范围内：请求体本身的形状不对
（少一个必填字段、类型不对）时，FastAPI 在**进我们的函数之前**就回了 422，
那个响应带着 `input`。这不是本模块选择的，是 FastAPI 的默认行为，
全项目一致（kb / lesson 也一样），所以**不去改它**。
`_translate()` 里那条 `ValidationError` 分支管的是**函数体内**抛出来的校验
错误（比如 `build_record` 构造模型时），那才是会把姓名/学号带出去的那条路。

最后一条尤其重要：**「这个学生还没有任何记录」是 200，不是错误**，
更**不是 0 分**。见 `edge/rating.py` 的模块 docstring。

## ★★ PIPL：姓名与学号绝不进日志

这个模块比 `lesson.py` 多一条纪律。异常消息经 `_fail` 的 `hint` 一路回到
浏览器、也会出现在 `journalctl` 里，所以：

- **绝不 `str(exc)` 一个 pydantic `ValidationError`** —— 它带着 `input_value`，
  而这里的入参里坐着姓名和学号。走 `_field_problems()`，只用 `loc` 与 `msg`。
- **`KeyError` 的 key 就是学号或记录 id**，它的 `str()` 是 `"'2023001'"`。
  所以下面 `_wrap` 里那条 404 **不带** `str(exc)`。
- `ImportMappingError` / `ImportRowError` 自己已经只带列名/行号（写契约时就定了），
  透传即可。
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field, ValidationError, field_validator

from contracts.common import Term
from contracts.student import (
    IMPORT_SUFFIX_HINT,
    IMPORT_SUFFIXES,
    MAX_IMPORT_BYTES,
    MAX_IMPORT_ROWS,
    RECORD_FIELDS,
    AppealState,
    AwardLevel,
    ImportKind,
    ImportMappingError,
    ImportRowError,
    ImportUnresolved,
    PositionLevel,
    RatingConfig,
    RatingDisputed,
    RatingWeights,
    Resolution,
    RowDecision,
    StudentHasRecords,
    StudentProfile,
)
from interfaces.rating_service import get_rating_service

router = APIRouter(prefix="/api/rating", tags=["rating"])

#: 一次最多处置多少行。老师的复核台面是**逐行**的，一次几百行说明
#: 前端把整批塞进了同一个请求——那要么是「全部接受」的按钮（我们不提供，
#: 见 `edge/rating.py` 里为什么双中的行直接算处置完毕），要么是出了 bug。
MAX_ROW_DECISIONS = 500

#: 复制上传流的分块大小。同 `kb.py`：边收边写，不把整个文件读进内存。
_COPY_CHUNK = 64 * 1024

#: `kind` 的字面量 → `ImportKind`。★ 只认得这两个，**别的都不行**——
#: 职务/活动/奖励没有自然键，重导会重复计分，那三维只做逐条录入。
_KINDS = {k.value: k for k in ImportKind}

_RECORD_KINDS = tuple(RECORD_FIELDS)


# --------------------------------------------------------------------------
# 错误：领域异常 → HTTP
# --------------------------------------------------------------------------


def _fail(status: int, error: str, hint: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"error": error, "hint": hint})


def _field_problems(exc: ValidationError) -> str:
    """pydantic 的校验错误 → **只有字段名**的一句话。

    ★★ 绝不 `str(exc)`：pydantic v2 的报错里带着 `input_value`，
    而这里的入参可能是**姓名或学号**——那会经这条 HTTP 响应一路回到浏览器，
    也会进 `journalctl`。`errors()` 里的 `loc` 与 `msg` 都不含输入值
    （输入值单独放在 `input` 键里，**这里刻意不取**）。

    `msg` 是我们自己或 pydantic 写的**说明文字**（「四项权重之和必须为 1.0」
    /「Input should be a valid number」），可以放心给老师看。
    """
    parts: list[str] = []
    for err in exc.errors()[:5]:
        where = ".".join(str(p) for p in err.get("loc", ())) or "(整体)"
        parts.append(f"{where}：{err.get('msg', '格式不对')}")
    if len(exc.errors()) > 5:
        parts.append(f"还有 {len(exc.errors()) - 5} 处")
    return "；".join(parts)


def _translate(exc: Exception, hint: str) -> HTTPException:
    """领域异常 → 带 `hint` 的 HTTP 错误。

    ★ **一处收口**：状态码映射只此一份。分开写的话，将来加一种异常时
    总有一两个调用点会漏掉，而漏掉的症状是 500「内部错误」——
    老师看不出那是「先裁决申诉」还是真的坏了。

    单独抽出来（而不只藏在 `_wrap` 里）是因为上传那条路要在**抛之前**
    先把落下的原件删掉，不能用 `_wrap` 的"调一次、包一层"写法。
    """
    if isinstance(exc, HTTPException):  # pragma: no cover - 调用方已经先挡了
        return exc
    if isinstance(exc, NotImplementedError):
        # 降级实现的标志：后端没就绪，不是这一步写错了。
        return _fail(503, str(exc), "评级后端没有就绪，先解决降级原因。")
    if isinstance(exc, ImportUnresolved):
        return _fail(
            409, str(exc),
            "在「导入」页把剩下的行逐行处置掉（接受 / 忽略 / 新建 / 改派），"
            "再点确认。**一行没处置，整批一个字都不会写。**",
        )
    if isinstance(exc, ImportMappingError):
        return _fail(
            400, str(exc),
            "改完表头重新上传，或在导入详情里手工指定列映射（原件留着，"
            "不用重传）。",
        )
    if isinstance(exc, ImportRowError):
        return _fail(
            400, str(exc),
            "把那一格改对再重新上传。缺考/缓考请留空，复核时选「忽略」。",
        )
    if isinstance(exc, StudentHasRecords):
        return _fail(
            409, str(exc),
            "先在学生详情里删掉这些记录（或整批丢弃那次导入），再删学生。",
        )
    if isinstance(exc, RatingDisputed):
        return _fail(
            409, str(exc),
            "先裁决那条申诉。冻结期间改记录会让快照和重算结果对不上，"
            "而那张快照是要给学生看的。",
        )
    if isinstance(exc, KeyError):
        # ⚠️ **不带 `str(exc)`**：KeyError 的 key 就是学号/记录 id，
        #    而这条消息会进 journalctl（PIPL，见模块 docstring）。
        return _fail(404, "没有这条记录", hint)
    if isinstance(exc, ValidationError):
        # ⚠️ 必须排在 `ValueError` **前面**：pydantic 的 `ValidationError`
        #    是 `ValueError` 的子类，顺序反了就永远轮不到这一条，
        #    于是姓名/学号会被 `str(exc)` 带出去。
        return _fail(400, _field_problems(exc), hint)
    if isinstance(exc, ValueError):
        return _fail(400, str(exc), hint)
    return _fail(500, f"{exc.__class__.__name__}: {exc}", hint)


def _wrap(fn, hint: str):
    """跑一次服务调用，把异常翻成带 `hint` 的 HTTP 错误。"""
    try:
        return fn()
    except HTTPException:
        raise
    except Exception as exc:
        raise _translate(exc, hint) from exc


def _service_or_503():
    """拿服务，不可用就 503 + **具体原因**。

    ★ 评级**不依赖知识库、不依赖模型栈**（见 `interfaces/rating_service.py`），
    所以这里的 `reason` 一般是「数据目录建不出来」或「没装 `edge`」这类
    部署问题——正因为它罕见，才更要把原话说出来。
    """
    service = get_rating_service()
    try:
        available = service.is_available()
    except Exception as exc:  # 探测本身出意外也是「不可用」的一种，不能 500
        raise _fail(
            503,
            f"评级状态探测失败：{exc.__class__.__name__}: {exc}",
            "看 `systemctl status gongzhi-web` 与 `journalctl -u gongzhi-web`。",
        ) from exc
    if not available:
        reason = getattr(service, "reason", "") or "这台机器上的评级后端没有就绪。"
        raise _fail(
            503,
            reason,
            "评级只依赖本地数据库（不需要模型），所以这一条多半是"
            "数据目录不可写、或 `edge/` 没部署。",
        )
    return service


def _quiet(fn, default):
    """调一个不该让接口倒下的读接口。失败就给默认值。"""
    try:
        return fn()
    except Exception:
        return default


def _json(model) -> Any:
    """契约模型 → JSON 可序列化的字典。

    ★ 一律走 `model_dump(mode="json")`，**不手工拼字典**：手工拼的迟早
    会和契约漂移，而漂移的症状是前端少了一个字段、页面上静悄悄地空白。
    """
    return model.model_dump(mode="json") if model is not None else None


def _term(year: int, half: int) -> Term:
    return Term(year=year, half=half)


# --------------------------------------------------------------------------
# 请求体
#
# ★ 这些**不进 `contracts/`**：它们是「这一个接口的入参形状」，
#   不是领域契约。契约里的是 `RatingConfig` / `StudentProfile` 那些。
# --------------------------------------------------------------------------


class TermFields(BaseModel):
    """学期。★ `half` 只能是 1 / 2（上下学期）。"""

    year: int = Field(ge=2000, le=2100)
    half: int = Field(ge=1, le=2)


class ConfigBody(BaseModel):
    """保存评级配置。**version 不在里面**，故意的。

    版本号由存储层分配（`prd-v1.0-default`、`#2`、`#3`…）。让客户端指定
    等于让两次并发保存可能撞同一个版本号，而**旧的那一版必须逐字节不动**
    ——历史申诉指向的就是它（见 `RatingService.save_config` 的 ★★）。
    客户端就算硬塞一个 `version` 进来，也被 pydantic 忽略，到不了服务层。
    """

    weights: RatingWeights = Field(default_factory=RatingWeights)
    position_scores: dict[PositionLevel, float] = Field(default_factory=dict)
    award_scores: dict[AwardLevel, float] = Field(default_factory=dict)
    activity_points_per: float = Field(default=15.0, ge=0, le=1000)
    activity_cap: float = Field(default=100.0, ge=0, le=1000)
    verified_only: bool = False
    note: str | None = Field(default=None, max_length=200)

    def to_config(self) -> RatingConfig:
        """拼一份 `RatingConfig`。

        ★ 两个赋分表**缺的档位用默认值补齐**，不做"整体替换"：
        页面上只改了「干事」一档、请求里只带这一个键时，整体替换会把
        其余三档**悄悄删掉**（`config.position_scores.get(...)` 取不到值就是 0 分），
        而老师什么都没做错。缺省取契约里的默认档位，见 `RatingConfig`。
        """
        base = RatingConfig()
        return RatingConfig(
            weights=self.weights,
            position_scores={**base.position_scores, **self.position_scores},
            award_scores={**base.award_scores, **self.award_scores},
            activity_points_per=self.activity_points_per,
            activity_cap=self.activity_cap,
            verified_only=self.verified_only,
        )


class StudentBody(BaseModel):
    """新增 / 更新一个学生。

    ⚠️ `student_id` 是**学号**，不是内部 id——名册导入靠它当自然键
    （学号 + 姓名双匹配），逐条录入也用同一个键，两条路才不会各认各的。
    """

    student_id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=64)
    class_name: str | None = Field(default=None, max_length=64)
    major: str | None = Field(default=None, max_length=64)
    enrolled_year: int | None = Field(default=None, ge=1900, le=2100)

    @field_validator("student_id", "name")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        text = (v or "").strip()
        if not text:
            raise ValueError("不能是空白")
        return text

    def to_profile(self) -> StudentProfile:
        return StudentProfile(
            student_id=self.student_id, name=self.name,
            class_name=self.class_name, major=self.major,
            enrolled_year=self.enrolled_year,
        )


class RecordBody(BaseModel):
    """逐条补录一条四维记录。

    ★ 字段名不写死在这里（四个维度各有各的），而是从契约的
    `RECORD_FIELDS` 取——**同一份定义**也管着存储层的列/JSON 拆分。
    各写一份的话，加一个字段时总有一边会忘，而症状是
    「路由放行的字段存进去就丢」。
    """

    kind: str
    term: TermFields
    fields: dict[str, Any] = Field(default_factory=dict)
    #: 记录来源。默认 `teacher`（老师自己录的）——教务对接、学生自报
    #: 将来是别的取值（`RecordSource`），**这里给默认值不等于弱化它**：
    #: 老师逐条补录进的就是教师口径的数据。
    source: str = "teacher"
    evidence_uri: str | None = Field(default=None, max_length=500)
    note: str | None = Field(default=None, max_length=500)

    @field_validator("kind")
    @classmethod
    def _known_kind(cls, v: str) -> str:
        if v not in RECORD_FIELDS:
            raise ValueError(f"认不出的记录类型，只能是 {'、'.join(_RECORD_KINDS)}")
        return v


class MappingBody(BaseModel):
    """改列映射（`{"score": "期末分"}`），用留存的原件整批重解析。

    ⚠️ 空字典**不算**「清空映射」——它会重解析出一堆对不上的列。
    要换列就带上新的一整套。
    """

    column_map: dict[str, str] = Field(min_length=1)


class RowsBody(BaseModel):
    """逐行处置。`resolution` 的四取值见 `Resolution`。

    ⚠️ `remap` 必须带 `student_id`（要改派给谁）；其余三种带了也没用。
    这条约束在服务层（`resolve_rows`）判，那里才知道这一行原来匹配到了谁。
    """

    decisions: list[RowDecision] = Field(min_length=1, max_length=MAX_ROW_DECISIONS)


class AppealBody(BaseModel):
    """教师**代学生**发起一条申诉。

    ★ 代录是刻意的（本项目只做教师侧）：老师是唯一有界面的人，
    而「可申诉」是 PIPL 三条法律义务之一，不能因为没做学生端就没有。
    """

    student_id: str = Field(min_length=1, max_length=64)
    term: TermFields
    reason: str = Field(min_length=1, max_length=1000)
    filed_by: str | None = Field(default=None, max_length=64)
    #: 有异议的维度（`成绩` / `职务` / `活动` / `活动奖励` 这类）。
    #: 空 = 整体有异议。★ 它只是**记录**，不参与计算——冻结是整个学期的。
    disputed_dimensions: list[str] = Field(default_factory=list, max_length=8)

    @field_validator("reason")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        text = (v or "").strip()
        if not text:
            raise ValueError("申诉理由不能是空的——裁决的人要有依据可看")
        return text


class ResolveBody(BaseModel):
    """裁决。

    ⚠️ `state` **只能是终态**（`upheld` / `adjusted` / `rejected`），
    服务层有一道闸门挡着不让设回冻结态——那会让申诉永远解不了冻。

    ★ `under_review`（受理中）走 `PUT` 也是可以的：它不是冻结态之外的
    新状态，需要的话从这边传；但本版界面上没有这个动作。
    """

    state: AppealState
    resolved_by: str | None = Field(default=None, max_length=64)
    resolution_note: str | None = Field(default=None, max_length=1000)


# --------------------------------------------------------------------------
# 状态
# --------------------------------------------------------------------------


@router.get("/status")
def rating_status() -> dict[str, Any]:
    """评级能力与就绪状态。**评级页面每次进来先调这个。**

    ★ 后端不可用也返回 **200**（`available: false`），同 `/api/kb/status`：
    我们要回答的是「能不能干活」，不是一个错误。前端据此渲染
    「不可用 + 原因」，而不是让整页塌掉剩一个报错框。

    ⚠️ 这里**不做**任何写操作、也不构造 `Store()`——读的都是现成的
    列表接口，其中每一个都 `_quiet` 兜着。概览上的探针必须永远是纯读的
    （`status.py` 上一版因为多做了一件事卡了 10 秒，那条教训就在那边）。
    """
    service = get_rating_service()
    try:
        available = bool(service.is_available())
    except Exception:
        available = False

    payload: dict[str, Any] = {
        "available": available,
        "capabilities": sorted(_quiet(service.capabilities, set())),
        "max_import_bytes": MAX_IMPORT_BYTES,
        "max_import_rows": MAX_IMPORT_ROWS,
        "max_row_decisions": MAX_ROW_DECISIONS,
        "stats": {
            "students": len(_quiet(service.list_students, []) or []),
            "imports": len(_quiet(service.list_imports, []) or []),
            "config_versions": len(_quiet(service.config_versions, []) or []),
            # ★ 只数**冻结中**的那些：已裁决的不再影响任何人的分数，
            #   把它们算进来会让这个数字永远只增不减。
            "appeals_open": len(
                _quiet(
                    lambda: [
                        a for a in service.list_appeals()
                        if a.state in (AppealState.OPEN, AppealState.UNDER_REVIEW)
                    ],
                    [],
                ) or []
            ),
        },
    }
    if not available:
        payload["reason"] = (
            getattr(service, "reason", "") or "评级后端没有就绪。"
        )
    return payload


# --------------------------------------------------------------------------
# 配置
# --------------------------------------------------------------------------


@router.get("/config")
def get_config() -> dict[str, Any]:
    """当前生效的评级配置 + 标定说明。

    ★ `calibration_notes` 一律由服务端产出（`RatingConfig.calibration_notes()`），
    前端**原样渲染**——那些话是给校方核对赋分合理性的，
    在前端重算一遍就会跟着界面改动漂移。
    """
    service = _service_or_503()
    config = _wrap(service.get_config, "看 `journalctl -u gongzhi-web -n 50`。")
    return {
        "available": True,
        "config": _json(config),
        "version": _quiet(service.config_version, config.version),
        "calibration_notes": list(config.calibration_notes()),
    }


@router.put("/config")
def save_config(body: ConfigBody) -> dict[str, Any]:
    """保存配置 = **新增一版**，旧的逐字节不动。

    ★ 返回里带上**新版本号**与**全新的标定说明**：老师改完权重最该看到的
    就是「这么配的话每个维度最多贡献多少分」，当场给他，省一次刷新。
    """
    service = _service_or_503()
    record = _wrap(
        lambda: service.save_config(body.to_config(), note=body.note),
        "看 `journalctl -u gongzhi-web -n 50`。",
    )
    active = _wrap(service.get_config, "看 `journalctl -u gongzhi-web -n 50`。")
    return {
        "saved": _json(record),
        "config": _json(active),
        "calibration_notes": list(active.calibration_notes()),
    }


@router.get("/config/versions")
def list_config_versions() -> dict[str, Any]:
    """版本历史，新的在前。⚠️ 只回**元数据**，不回每一版的完整配置。

    ★ 纯列表，**不先问 `_service_or_503()`**（同 `/students`）。
    """
    service = get_rating_service()
    versions = _wrap(service.config_versions, "看 `journalctl -u gongzhi-web`。")
    return {"versions": [_json(v) for v in versions]}


@router.get("/config/versions/{version}")
def get_config_version(version: str) -> dict[str, Any]:
    """某一版的**完整配置**。

    ★ 没有这一条，「改版后仍可回溯」就只是句口号：历史申诉里存的是
    版本号（`rating_config_version`），而版本号本身说明不了当时的权重与赋分
    是多少。老师打开一条去年的申诉，得答得出「那时候是这么算的」。
    """
    service = _service_or_503()
    config = _wrap(
        lambda: service.get_config_version(version),
        f"看 `/api/rating/config/versions` 里有没有这一版（{version}）。",
    )
    if config is None:
        raise _fail(
            404, "没有这一版配置",
            "在「配置」页的版本历史里挑一版——版本号可以从申诉详情里看到。",
        )
    return {"config": _json(config), "calibration_notes": list(config.calibration_notes())}


# --------------------------------------------------------------------------
# 名册
# --------------------------------------------------------------------------


@router.get("/students")
def list_students(
    class_name: str | None = None,
    query: str | None = None,
) -> dict[str, Any]:
    """名册。`query` 同时匹配姓名与学号（通配符已在存储层转义）。

    ★ 这一条**不先问 `_service_or_503()`**：它是纯列表，降级实现安静地
    返空，于是后端没起来的时候老师看到的是一张空表 + 页面顶部那条
    「后端不可用 + 原因」，而不是一屏红色报错。理由与
    `UnavailableRatingService` 里那段读写划分相同。

    ⚠️ 反过来，「问某一个」（`/students/{id}`）**必须**先问：返 `None`
    到路由里就是 404「没这个人」，那是在告诉老师这个人不存在。
    """
    service = get_rating_service()
    students = _wrap(
        lambda: service.list_students(class_name=class_name, query=query),
        "看 `journalctl -u gongzhi-web -n 50`。",
    )
    return {
        "students": [_json(s) for s in students],
        "classes": list(_quiet(service.list_classes, []) or []),
    }


@router.post("/students", status_code=201)
def upsert_student(body: StudentBody) -> dict[str, Any]:
    """新增或更新一个学生（同一学号就是更新）。"""
    service = _service_or_503()
    profile = _wrap(
        lambda: service.upsert_student(body.to_profile()),
        "看 `journalctl -u gongzhi-web -n 50`。",
    )
    return {"student": _json(profile)}


@router.get("/students/{student_id}")
def get_student(
    student_id: str,
    year: Annotated[int | None, Query(ge=2000, le=2100)] = None,
    half: Annotated[int | None, Query(ge=1, le=2)] = None,
) -> dict[str, Any]:
    """学生详情：档案 + **四个维度的记录**（+ 给了 `year`/`half` 时的评级）。

    ★ 四个维度**一次全给**，不按 kind 分四次请求：详情抽屉里就是四张表，
    分四次的话老师会看到页面里一块块地长出来，而每一次都可能失败。

    ⚠️ 没给 `year`/`half` 时 `rating` 是 `null` —— **不是 0 分**，
    也**不是**「这个人不存在」（人就在上面那个 `student` 里）。
    前端看到 `rating: null` 且 `student` 有值，就该显示「选个学期看评级」。
    """
    service = _service_or_503()
    student = _wrap(
        lambda: service.get_student(student_id),
        "看 `/api/rating/students` 里有没有这个学号。",
    )
    if student is None:
        raise _fail(
            404, "名册里没有这个学号",
            "先在「学生与记录」页导入名册，或手工新增一个。",
        )

    records: dict[str, list[Any]] = {}
    for kind in _RECORD_KINDS:
        pairs = _wrap(
            lambda k=kind: service.records_for(student_id, kind=k),
            "看 `journalctl -u gongzhi-web -n 50`。",
        )
        records[kind] = [_json(model) for _, model in pairs]

    payload: dict[str, Any] = {
        "student": _json(student),
        "records": records,
        "record_fields": {k: list(v) for k, v in RECORD_FIELDS.items()},
        "rating": None,
    }
    if year is not None and half is not None:
        payload["rating"] = _json(
            _wrap(
                lambda: service.compute_one(student_id, _term(year, half)),
                "看 `journalctl -u gongzhi-web -n 50`。",
            )
        )
    return payload


@router.delete("/students/{student_id}")
def delete_student(student_id: str) -> dict[str, Any]:
    """删学生。**有记录或有申诉时 409**，不静默连坐删掉。"""
    service = _service_or_503()
    _wrap(
        lambda: service.delete_student(student_id),
        "看 `/api/rating/students` 里还有没有这个学号。",
    )
    return {"deleted": student_id}


@router.post("/students/{student_id}/records", status_code=201)
def add_record(student_id: str, body: RecordBody) -> dict[str, Any]:
    """逐条补录一条记录。**职务 / 活动 / 奖励唯一的入口。**

    ★ 白名单校验在**路由层**先做一遍（`RECORD_FIELDS`），服务层再构造模型
    校验类型。两道的分工：路由层挡住「这个字段根本不属于这个维度」
    （比如给职务记一条 `score_100`），服务层挡住「类型不对」。
    少了路由层这道，多出来的字段会被 pydantic 静默忽略——
    老师填的分数就那么没了，且哪儿都不报错。
    """
    service = _service_or_503()
    allowed = RECORD_FIELDS[body.kind]
    unknown = sorted(set(body.fields) - set(allowed))
    if unknown:
        raise _fail(
            400,
            f"「{body.kind}」没有这些字段：{'、'.join(unknown)}",
            f"这个维度能填的是：{'、'.join(allowed)}。",
        )

    record = _wrap(
        lambda: service.add_record(
            service.build_record(
                body.kind,
                student_id=student_id,
                term=_term(body.term.year, body.term.half),
                source=body.source,
                evidence_uri=body.evidence_uri,
                note=body.note,
                **body.fields,
            )
        ),
        "看 `journalctl -u gongzhi-web -n 50`。",
    )
    return {"record": _json(record), "kind": body.kind}


@router.delete("/records/{record_id}")
def delete_record(record_id: str) -> dict[str, Any]:
    """删一条记录。**冻结期间 409**（先裁决申诉）。"""
    service = _service_or_503()
    _wrap(
        lambda: service.delete_record(record_id),
        "刷新学生详情看这条记录还在不在。",
    )
    return {"deleted": record_id}


# --------------------------------------------------------------------------
# 评级
# --------------------------------------------------------------------------


@router.get("/ratings")
def list_ratings(
    year: Annotated[int, Query(ge=2000, le=2100)],
    half: Annotated[int, Query(ge=1, le=2)],
    class_name: str | None = None,
) -> dict[str, Any]:
    """一个班的评级表。

    ★★ 每一项里的 `rating` **可以是 `null`**（零样本 / 全部被排除）。
    前端那一列必须渲染成「暂无记录——无法评级」的灰字，
    **绝不许 `total ?? 0`** —— 那是把「没数据」显示成「考了 0 分」，
    而 D 等是要影响评优的。这条有前端漂移守卫盯着。

    ★ 同 `/students`：这是纯列表，**不先问 `_service_or_503()`**。
    """
    service = get_rating_service()
    term = _term(year, half)
    ratings = _wrap(
        lambda: service.compute_all(term, class_name=class_name),
        "看 `journalctl -u gongzhi-web -n 50`。",
    )
    config = _quiet(service.get_config, None)
    return {
        "ratings": [_json(r) for r in ratings],
        "term": _json(term),
        # 标定说明是**这一版配置**的性质，不是某个学生的——列表页顶上
        # 挂一条横幅提醒「评分口径未经校方确认」就靠它。
        "calibration_notes": list(config.calibration_notes()) if config else [],
        "config_version": getattr(config, "version", "") if config else "",
    }


@router.get("/ratings/{student_id}")
def get_rating(
    student_id: str,
    year: Annotated[int, Query(ge=2000, le=2100)],
    half: Annotated[int, Query(ge=1, le=2)],
) -> dict[str, Any]:
    """一个人的评级 + **人话解释**。

    ★★ `explanation` 一律由服务端产出（`RatingService.explain`），
    前端**原样渲染**，不许自己拿 `raw_score × weight` 重算——
    那是两个地方在算同一个数，迟早分叉，而它是要给老师和申诉学生
    当依据看的（PIPL 的「可解释」那一项就落在这里）。
    """
    service = _service_or_503()
    term = _term(year, half)
    rating = _wrap(
        lambda: service.compute_one(student_id, term),
        "先在名册里确认这个学号。",
    )
    explanation = _wrap(
        lambda: service.explain(student_id, term),
        "看 `journalctl -u gongzhi-web -n 50`。",
    )
    return {
        "rating": _json(rating),
        "explanation": list(explanation),
        "term": _json(term),
    }


# --------------------------------------------------------------------------
# 申诉（教师侧代录）
# --------------------------------------------------------------------------


@router.get("/appeals")
def list_appeals(
    state: AppealState | None = None,
    student_id: str | None = None,
    year: Annotated[int | None, Query(ge=2000, le=2100)] = None,
    half: Annotated[int | None, Query(ge=1, le=2)] = None,
) -> dict[str, Any]:
    """申诉列表。`?state=open` 只看没裁决的。

    ★ 纯列表，**不先问 `_service_or_503()`**（同 `/students`）。
    """
    service = get_rating_service()
    term = _term(year, half) if (year is not None and half is not None) else None
    appeals = _wrap(
        lambda: service.list_appeals(
            state=state, student_id=student_id, term=term,
        ),
        "看 `journalctl -u gongzhi-web -n 50`。",
    )
    return {"appeals": [_json(a) for a in appeals]}


@router.post("/appeals", status_code=201)
def file_appeal(body: AppealBody) -> dict[str, Any]:
    """代录一条申诉。**发起即冻结**该生该学期的评级。"""
    service = _service_or_503()
    appeal = _wrap(
        lambda: service.file_appeal(
            body.student_id, _term(body.term.year, body.term.half),
            reason=body.reason, filed_by=body.filed_by,
            disputed_dimensions=body.disputed_dimensions,
        ),
        "确认这个学号在名册里，且这一学期有记录可依据。",
    )
    return {"appeal": _json(appeal)}


@router.get("/appeals/{appeal_id}")
def get_appeal(
    appeal_id: str,
    year: Annotated[int | None, Query(ge=2000, le=2100)] = None,
    half: Annotated[int | None, Query(ge=1, le=2)] = None,
) -> dict[str, Any]:
    """申诉详情：**冻结快照**与**当前评级**并排。

    ★★ 两者必须**分开显示**，绝不混成一个数（同教案的「两版留痕」）。
    快照回答「学生提出异议的那一刻是多少」（不可变，PIPL 要求可回溯）；
    当前值是「现在重算出来是多少」（申诉期间老师核验了一条记录就会变）。
    只显示其中一个，老师都会误判。
    """
    service = _service_or_503()
    appeal = _wrap(
        lambda: service.get_appeal(appeal_id),
        "看 `/api/rating/appeals` 里有没有这一条。",
    )
    if appeal is None:
        raise _fail(404, "没有这条申诉", "刷新申诉列表看它还在不在。")

    payload: dict[str, Any] = {
        "appeal": _json(appeal),
        "current": None,
        "explanation": [],
        "disputed_config": None,
    }
    # 当前值默认按**申诉自己的学期**算，不必让调用方再传一遍。
    current_term = (
        _term(year, half)
        if (year is not None and half is not None)
        else appeal.term
    )
    payload["current"] = _json(
        _wrap(
            lambda: service.compute_one(appeal.student_id, current_term),
            "看 `journalctl -u gongzhi-web -n 50`。",
        )
    )
    payload["explanation"] = list(
        _quiet(
            lambda: service.explain(appeal.student_id, current_term), [],
        ) or []
    )
    # ★ 「那时候是这么算的」：按**快照里记的版本号**取回那一版配置。
    #   这就是配置必须版本化且不可变（`save_config` 从不覆盖旧行）的用处。
    if appeal.rating_config_version:
        payload["disputed_config"] = _json(
            _quiet(
                lambda: service.get_config_version(appeal.rating_config_version),
                None,
            )
        )
    return payload


@router.post("/appeals/{appeal_id}/resolve")
def resolve_appeal(appeal_id: str, body: ResolveBody) -> dict[str, Any]:
    """裁决。★ 裁决后冻结**自动解除**——冻结是算出来的，不是存出来的。

    ⚠️ 这里**只动申诉行**。要"调整评级"是老师去改记录（核验、删错录），
    然后读接口重算；在这里写一个调整后的分数等于造出第三个真相来源。
    """
    service = _service_or_503()
    _wrap(
        lambda: service.resolve_appeal(
            appeal_id, state=body.state,
            resolved_by=body.resolved_by, resolution_note=body.resolution_note,
        ),
        "看 `/api/rating/appeals` 里有没有这一条。",
    )
    return {"appeal": _json(_wrap(
        lambda: service.get_appeal(appeal_id),
        "看 `/api/rating/appeals`。",
    ))}


# --------------------------------------------------------------------------
# 批量导入
# --------------------------------------------------------------------------


def _batch_payload(service, batch, *, with_rows: bool = False) -> dict[str, Any]:
    """批次的统一形状：批次 + 计数（+ 逐行）。

    ★ 计数**每次现算**（`import_counts`），不缓存到批次行里——
    两者一旦不同步，「确认本批」按钮的 `disabled` 就会和真实情况对不上，
    而它的唯一作用就是挡住"还有行没处置就确认"。
    """
    counts = _quiet(lambda: service.import_counts(batch.import_id), None)
    payload: dict[str, Any] = {
        "batch": _json(batch),
        "counts": _json(counts) if counts is not None else None,
    }
    if with_rows:
        rows = _quiet(lambda: service.import_rows(batch.import_id), None)
        payload["rows"] = [_json(r) for r in (rows or [])]
    return payload


@router.post("/imports", status_code=201)
def create_import(
    file: Annotated[UploadFile, File()],
    kind: Annotated[str, Form()],
    course_id: Annotated[str, Form()] = "",
    year: Annotated[int, Form()] = 0,
    half: Annotated[int, Form()] = 0,
    created_by: Annotated[str, Form()] = "",
) -> dict[str, Any]:
    """上传一张名册 / 成绩表 → 解析 → 回**复核台面**。

    **201 而不是 202**：这里没有后台任务。解析是纯本地、无云端、无模型、
    班级量级、亚秒完成（见 `edge/rating.py` 的「为什么不走任务队列」），
    回来的时候行已经在 `import_rows` 里了。回 202 会让前端以为
    「过一会儿再来拿」——而那个"一会儿"永远不会到。

    ## 收文件的顺序是**刻意**的

    先校验格式与 `kind`/学期（不要钱的判断都放前面），**再**分配路径、
    **再**落盘、**最后**才解析。任何一步失败都要把落下的文件删掉——
    那是一份带姓名和学号的表格，留在盘上就是「以为删干净了」的状态
    （同 `discard_import` 的理由，PIPL）。

    ## ★ 只有两类

    `roster`（名册）与 `scores`（成绩）。职务/活动/奖励**没有自然键**，
    重导会重复计分——那三维只做逐条录入。
    """
    name = (file.filename or "").strip()
    if not name:
        raise _fail(400, "没有收到文件", "拖一张 .csv 或 .xlsx 进来。")

    if kind not in _KINDS:
        raise _fail(
            400, f"kind 只能是 {'、'.join(_KINDS)}",
            "名册与成绩是仅有的两类；职务/活动/奖励请逐条录入。",
        )

    suffix = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
    if suffix not in IMPORT_SUFFIXES:
        # ★ 在**收文件之前**拒：先收完 20MB 再回 400 等于白写一遍磁盘。
        raise _fail(
            400, f"不支持的文件类型「{suffix or name}」",
            "只能导入 " + "、".join(sorted(IMPORT_SUFFIXES)) + "。" + IMPORT_SUFFIX_HINT,
        )

    import_kind = _KINDS[kind]
    term: Term | None = None
    if year or half:
        if not (1 <= half <= 2) or not (2000 <= year <= 2100):
            raise _fail(
                400, "学期不对",
                "成绩批次必须绑定学期：year 是四位年份，half 只能是 1 或 2。",
            )
        term = _term(year, half)
    if import_kind is ImportKind.SCORES and term is None:
        # ★ 成绩记录**必须**落在某个学期上：`AcademicRecord.term` 是必填，
        #   而"这学期"没有别的来源。漏了的话重算会把它算进空学期，
        #   老师会发现分数"不见了"而哪儿都不报错。
        raise _fail(
            400, "成绩表要先选学期",
            "成绩记录必须绑定学期——页面右上角选学年与上/下学期。",
        )

    service = _service_or_503()
    import_id, path = _wrap(
        lambda: service.allocate_import(name),
        "看 `journalctl -u gongzhi-web -n 50`。",
    )

    try:
        with path.open("wb") as out:
            size = _copy_limited(file.file, out, MAX_IMPORT_BYTES)
    except _TooBig:
        path.unlink(missing_ok=True)
        raise _fail(
            400,
            f"超过 {MAX_IMPORT_BYTES // 1048576}MB 上限",
            "整班成绩表远用不到这么大，请确认选对了文件。",
        ) from None
    except OSError as exc:
        path.unlink(missing_ok=True)
        raise _fail(
            500, f"写入失败：{exc.__class__.__name__}",
            "看盒子上的磁盘空间与 `data/imports/` 的权限。",
        ) from exc
    finally:
        file.file.close()

    if size == 0:
        path.unlink(missing_ok=True)
        raise _fail(400, "文件是空的", "重新导出一份再上传。")

    try:
        batch = service.stage_import(
            import_id, filename=name, kind=import_kind,
            course_id=course_id or None, term=term,
            created_by=created_by or None,
        )
    except Exception as exc:
        # ★ 解析失败也要把原件删掉。留着的话它是一份**没人认得**的
        #   带姓名学号的表格：没有批次指向它，界面上也删不掉
        #   （老师只会看到一条"格式不对"的报错，然后盘上多一个文件）。
        #
        # ⚠️ 先删再翻译成 HTTP 错误：走 `_wrap` 的话，异常先被翻成
        #    `HTTPException` 抛出来，就轮不到这里 `unlink` 了。
        path.unlink(missing_ok=True)
        raise _translate(
            exc, "确认文件表头是「学号 / 姓名 / 成绩」，或换一条批次重传。",
        ) from exc

    return _batch_payload(service, batch, with_rows=True)


@router.get("/imports")
def list_imports() -> dict[str, Any]:
    """历史批次，新的在前。

    ★ 纯列表，**不先问 `_service_or_503()`**（同 `/students`）。
    """
    service = get_rating_service()
    batches = _wrap(service.list_imports, "看 `journalctl -u gongzhi-web`。")
    return {"imports": [_json(b) for b in batches]}


@router.get("/imports/{import_id}")
def get_import(import_id: str) -> dict[str, Any]:
    """批次详情：批次 + 计数 + **逐行复核台面**。

    ★ 确认**之前**，`rows` 这里是全部的数据——`student_records` 一个字节
    都还没写（见 `edge/rating.py`）。
    """
    service = _service_or_503()
    batch = _wrap(
        lambda: service.get_import(import_id),
        "看 `/api/rating/imports` 里有没有这一批。",
    )
    if batch is None:
        raise _fail(404, "没有这批导入", "刷新导入列表看它还在不在。")
    return _batch_payload(service, batch, with_rows=True)


@router.put("/imports/{import_id}/mapping")
def reparse_import(import_id: str, body: MappingBody) -> dict[str, Any]:
    """改列映射 → 用**留存的原件**整批重解析。

    ★ 原件必须留着就是为了这一步：不重读原件的话，「改映射」就得让老师
    重新上传一次文件——而他刚刚才上传过，只是有一列选错了。
    """
    service = _service_or_503()
    batch = _wrap(
        lambda: service.reparse_import(import_id, column_map=body.column_map),
        "确认包里的列名和文件表头对得上。",
    )
    return _batch_payload(service, batch, with_rows=True)


@router.post("/imports/{import_id}/rows")
def resolve_rows(import_id: str, body: RowsBody) -> dict[str, Any]:
    """逐行处置。

    ★ 返回**最新的计数**，前端据此更新「确认本批」按钮的 `disabled`。
    不回计数的话，前端要么自己数（那就有了第二份计数逻辑），
    要么得再拉一次详情。
    """
    service = _service_or_503()
    counts = _wrap(
        lambda: service.resolve_rows(import_id, body.decisions),
        "确认行 id 来自本批次的复核列表。",
    )
    return {"counts": _json(counts)}


@router.post("/imports/{import_id}/confirm")
def confirm_import(
    import_id: str,
    confirmed_by: Annotated[str | None, Query(max_length=64)] = None,
) -> dict[str, Any]:
    """确认整批。★★ **导入唯一会写 `student_records` 的地方。**

    还有没处置的行 → 409 + 计数（`ImportUnresolved`），**一个字节都不写**。

    ★ `confirmed_by` 走查询参数而不是请求体：这条路由没有别的入参，
    为它单独定义一个 body 模型只会让「要不要传 body」变成一个问题
    （有些客户端对无 body 的 POST 处理不一致）。
    """
    service = _service_or_503()
    counts = _wrap(
        lambda: service.confirm_import(import_id, confirmed_by=confirmed_by),
        "看 `/api/rating/imports/{id}` 里还剩哪几行没处置。",
    )
    batch = _quiet(lambda: service.get_import(import_id), None)
    return {
        "counts": _json(counts),
        "batch": _json(batch) if batch is not None else None,
    }


@router.delete("/imports/{import_id}")
def discard_import(import_id: str) -> dict[str, Any]:
    """丢弃批次，**连同盘上的原件**。已确认的不许丢（404）。

    ★ 原件必须跟着走：那是一份没被确认的、带姓名和学号的表格。
    """
    service = _service_or_503()
    _wrap(
        lambda: service.discard_import(import_id),
        "已经确认过的批次不能丢——它已经是那批记录的来历了。",
    )
    return {"discarded": import_id}


# --------------------------------------------------------------------------
# 上传辅助
# --------------------------------------------------------------------------


class _TooBig(Exception):
    """超过单文件上限。内部信号，不往外抛。"""


def _copy_limited(src, dst, limit: int) -> int:
    """把 `src` 拷到 `dst`，超过 `limit` 立刻中断。返回写入字节数。

    ★ **边拷边判**，不能先写完再 `stat()` 比大小：先写完的话，一个 8GB 的
    文件会先把磁盘写满、再被拒绝——那台盒子上还跑着别的服务。
    （同 `kb.py` 的 `_copy_limited`，两份都短，不值得为它建一个公共模块。）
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
