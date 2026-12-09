"""学生库与评级服务接口。

**应用层只能通过 `get_rating_service()` 拿接口，不允许直接 import `edge.*`。**
形状严格照搬 `kb_service.py` / `lesson_service.py`。

---

## ★★ 与教案服务最大的不同：评级**不依赖知识库，也不依赖模型栈**

`lesson_service._build()` 第一件事是问知识库（教案复用检索），知识库不可用
就直接降级。**这里没有那一步，一个字都不许加。**

理由：评级要的东西全在库里——名册、四维记录、配置。算分数是 `contracts/student.py`
里的纯函数（四维加权），导入是 `csv` + `zipfile` + `xml.etree`（`edge/tabular.py`，
纯 stdlib）。**整条链上一行 numpy / onnxruntime / 云端调用都没有。**

直接后果，而且这是**真实部署才能验证的好处**：盒子上的评级功能**不挑机器**。
模型栈坏了、嵌入模型没下完、后厂云断了——教案和批改全趴下，评级照常出分，
只是分是老师自己录/导的。老师期末要看的那个数字，不该跟着模型一起死。

所以 `_build()` 的 `ImportError` 兜底**只可能被一种情况触发**：
`edge/` 整个没部署，或者 `edge/rating.py` 顶层多了一句模型相关的 import。
**后者是这层最该防的退化**——有人为了方便在 `edge/rating.py` 顶上写一句
`import numpy`，盒子上没事，开发机上评级就直接降级了，而症状是
「评级页面全空」而不是报错。`tests/test_kb_imports.py` 里那条
`test_rating_service_is_available_without_the_model_stack` 就是钉这个的。

（`edge/rating.py` 里确实 import 了 `edge/normalize.py` 与
`edge/tabular.py`——两者都是纯 stdlib，见它们各自的 docstring。）

---

## ★ `UnavailableRatingService` 的读写划分

照 `kb_service.py` 的规矩：**读接口安静地返回空，写/查接口显式报错。**

「查某一个」为什么也归到报错那一侧——返回 `None` 到了路由里就是
**404「没这个学生」**，那是在**告诉老师这个人不存在**。
人明明在名册里，只是后端没起来，这不是一个可以含糊过去的差别。
`compute` 返回一个 0 分更糟：那是**凭空编一个要影响评优的数字**出来。
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Protocol, Sequence, runtime_checkable

from contracts.common import Term
from contracts.student import (
    AppealState,
    ConfigVersion,
    ImportBatch,
    ImportCounts,
    ImportKind,
    ImportRow,
    RatingAppeal,
    RatingConfig,
    RowDecision,
    StudentProfile,
    StudentRating,
)


@runtime_checkable
class RatingService(Protocol):
    """学生库与评级服务协议。名册 / 记录 / 评级 / 申诉 / 配置 / 导入都走这里。"""

    name: str

    def capabilities(self) -> set[str]:
        """能力声明：`{"roster", "records", "rating", "explain", "appeal", "config", "import"}`。

        粒度照 `edge/ingest.py` 的 `{"ingest", "search", ...}`——**每条对应一组
        前端门控 UI**，不是按方法数铺开。多报一条的代价是前端渲染出一个
        点了就报 503 的按钮，所以不可用时这里返回空集。
        """

    def is_available(self) -> bool:
        """数据目录与库文件是否就绪。**不加载任何模型**（见模块 docstring）。"""

    def start(self) -> None:
        """生命周期钩子。**空实现**——rating 没有后台 worker（见 `edge/rating.py`）。

        ★ 留着是为了让 `lifespan` 能一视同仁地调 `start()`/`stop()`，
        否则将来加钩子的人得在 `app.py` 里写一堆 `hasattr`。
        """

    def stop(self) -> None:
        """见 `start()`。"""

    # ── 配置 ────────────────────────────────────────────────

    def get_config(self) -> RatingConfig:
        """当前生效的评级配置（四维权重 + 职务/奖励赋分表）。"""

    def config_version(self) -> str:
        """当前生效配置的版本号。`StudentRating.config_version` 记的是它。"""

    def save_config(
        self, config: RatingConfig, *,
        created_by: str | None = None, note: str | None = None,
    ) -> ConfigVersion:
        """保存配置 = **新增一版**，旧的逐字节不动。

        ★★ 这是「改版之后仍可回溯」的全部答案，不是实现细节：
        申诉表里存着 `rating_config_version`，重算要得到与当初一致的结果，
        **那一版就必须还在**。就地覆盖的话，历史申诉指向的版本已经不存在了，
        老师打开看到的是一份跟当初无关的数字，而且哪儿都不报错。
        """

    def config_versions(self) -> list[ConfigVersion]:
        """配置版本历史，新的在前。"""

    def get_config_version(self, version: str) -> RatingConfig | None:
        """按版本号取回某一版配置。**不存在就是 `None`**（路由回 404）。"""

    # ── 名册 ────────────────────────────────────────────────

    def list_students(
        self, *, class_name: str | None = None, query: str | None = None,
    ) -> list[StudentProfile]:
        """名册。`query` 同时匹配姓名与学号，大小写不敏感，通配符已转义。"""

    def list_classes(self) -> list[str]:
        """出现过的班级名，给筛选下拉用。"""

    def get_student(self, student_id: str) -> StudentProfile | None:
        """单个学生。**没有就是 `None`**，不是空档案。"""

    def upsert_student(self, profile: StudentProfile) -> StudentProfile:
        """新增或更新一个学生。"""

    def delete_student(self, student_id: str) -> None:
        """删除学生**连同他的全部记录**。

        ⚠️ 有记录时抛 `contracts.student.StudentHasRecords`（路由转 409）。
        "删了人、记录还在"会让评级列表里多出一个查不到名字的行。
        """

    # ── 四维记录 ────────────────────────────────────────────

    def records_for(
        self, student_id: str, *,
        term: Term | None = None, kind: str | None = None,
    ) -> list[tuple[str, Any]]:
        """某人的记录，**`(kind, 具体模型)` 的列表**。

        ★ 返回 `kind` 是因为四个模型没有一个共同的基类实例类型——
        路由要按 kind 分发序列化，界面上也要分组。契约里 `RECORD_MODELS`
        是同一份映射。
        """

    def build_record(self, kind: str, **fields: Any) -> Any:
        """按 `kind` 构造对应的记录模型。**不落库。**

        ★ `kind` 的合法取值与字段白名单来自契约的 `RECORD_MODELS` /
        `RECORD_FIELDS`，**不在这里另写一份**——两份就会漂移，
        而漂移的症状是「路由放行的字段存进去就丢」。
        """

    def add_record(self, record: Any) -> Any:
        """落一条记录。教师逐条补录与将来批改回写是同一个入口。"""

    def delete_record(self, record_id: str) -> None:
        """删一条记录。

        ⚠️ 该生该学期有 `open`/`under_review` 的申诉时抛
        `contracts.student.RatingDisputed`（路由转 409）。
        冻结期间删记录会重算出另一个数字，而**快照 `disputed_rating`
        还停在发起那一刻**——两边对不上，申诉就说不清了。
        """

    def unreadable_rows(self) -> list[tuple[str, str]]:
        """读不出来的行：`(record_id, 原因)` 的列表。

        ★ 坏载荷不许让整个列表 500（同 `_decode_payload` 的纪律），
        但**也不许静默跳过**——静默的症状是"少了几条记录"而没人报错。
        所以单独开一个口子把问题报出来。
        """

    # ── 评级 ────────────────────────────────────────────────

    def compute(
        self, student: StudentProfile, term: Term, *,
        config: RatingConfig | None = None,
        frozen: dict[tuple[str, int, int], str] | None = None,
    ) -> StudentRating:
        """算一个人的评级。

        ★★ **零样本时 `rating is None`，绝不是 0 分**（见 `edge/rating.py` 的
        模块 docstring）。「分母为零」有两种：一条记录都没有，和
        有记录但**一条都没被计入**（全被驳回 / `verified_only=True` 下的未核验）。

        ⚠️ `frozen is None` 走查询、`frozen={}` 表示「我知道没有冻结，
        别再查了」。批量算的时候传 `{}` 是有意的——`compute_all` 查一次，
        或者在批量算完之前先发起申诉时不该把自己冻上。
        """

    def compute_all(
        self, term: Term, *, class_name: str | None = None,
    ) -> list[StudentRating]:
        """一批人的评级。**冻结状态一次查完**，不在循环里逐人查库。"""

    def compute_one(self, student_id: str, term: Term) -> StudentRating:
        """按学号算一个人的评级。

        ⚠️ 人不在名册里时抛 `KeyError`（路由转 404）——**不是**返回一个
        空档案算出来的 0 分。
        """

    def explain(self, student_id: str, term: Term) -> list[str]:
        """评级的人话解释（四维各一行 + 总计）。

        ★★ **这是「可解释」那一条法律义务的落点，必须由服务端产出。**
        前端把它**原样渲染**，绝不许自己拿 `raw × weight` 重算一遍——
        重算出来的文字会跟着前端改动漂移，而它是要给老师（和申诉的学生）
        当依据看的。
        """

    # ── 申诉（教师侧代录）────────────────────────────────────

    def file_appeal(
        self, student_id: str, term: Term, *,
        reason: str, filed_by: str | None = None,
        disputed_dimensions: Sequence[str] | None = None,
    ) -> RatingAppeal:
        """代学生发起申诉。

        ★ 发起即冻结：`compute()` 从此把该生该学期的结果标成 `disputed`。
        冻结是**算出来的**（查有没有未裁决的申诉），不往记录里写标志位。
        """

    def list_appeals(
        self, *, state: AppealState | None = None,
        student_id: str | None = None, term: Term | None = None,
    ) -> list[RatingAppeal]:
        """申诉列表。"""

    def get_appeal(self, appeal_id: str) -> RatingAppeal | None:
        """单条申诉，含发起那一刻的 `disputed_rating` 快照。"""

    def resolve_appeal(
        self, appeal_id: str, *, state: AppealState,
        resolved_by: str | None = None, resolution_note: str | None = None,
    ) -> None:
        """裁决。裁决后冻结自动解除（因为冻结是算出来的）。

        ⚠️ 不许把状态裁决**回**冻结态，见 `edge/store.py` 里那道闸门。
        """

    # ── 批量导入 ────────────────────────────────────────────

    def allocate_import(self, filename: str) -> tuple[str, Path]:
        """分配一个 `import_id` 与落盘路径（`data/imports/<id>.<后缀>`）。

        ★ 先拿 id 再存文件，是为了**文件名不参与身份**——
        老师上传「成绩.xlsx」两次不会互相覆盖，也不用拿用户提供的文件名
        去拼路径（那是在拼一个目录穿越的口子）。
        """

    def stage_import(
        self, import_id: str, *, filename: str, kind: ImportKind,
        course_id: str | None = None, term: Term | None = None,
        created_by: str | None = None,
        column_map: dict[str, str] | None = None,
    ) -> ImportBatch:
        """解析原件、建批次与逐行记录。**同步**（见 `edge/rating.py`）。

        ⚠️ 表头对不上时抛 `contracts.student.ImportMappingError`——
        消息里**只有列名**，不含任何单元格内容（PIPL）。
        """

    def reparse_import(
        self, import_id: str, *, column_map: dict[str, str],
    ) -> ImportBatch:
        """换一套列名映射，**用留存的原件整批重解析**。

        ★ 原件必须留在 `data/imports/`，就是为了这一步：改映射不该要求
        老师重传。重解析**换掉整批行**，不是往上叠。
        """

    def list_imports(self) -> list[ImportBatch]:
        """历史批次，新的在前。"""

    def get_import(self, import_id: str) -> ImportBatch | None:
        """单个批次。**没有就是 `None`**（路由回 404）。"""

    def import_rows(self, import_id: str) -> list[ImportRow]:
        """批次的逐行复核台面。确认**之前**，这里是全部的数据。"""

    def import_counts(self, import_id: str) -> ImportCounts:
        """批次的计数（总行数 / 待决 / 各匹配结局 / 已落库）。

        ★ 前端「确认本批」按钮的 `disabled` 就挂在这个 `pending` 上。
        """

    def resolve_rows(
        self, import_id: str, decisions: Sequence[RowDecision],
    ) -> ImportCounts:
        """老师对若干行的处置。返回处置后的最新计数。"""

    def confirm_import(
        self, import_id: str, *, confirmed_by: str | None = None,
    ) -> ImportCounts:
        """确认整批，**一个事务**。

        ⚠️ 还有待决行时抛 `contracts.student.ImportUnresolved`（带计数，
        路由转 409 + hint「还有 N 行待你决定」）——**抛之前一行都不写**。

        ★★ 这是「不这样做老师导完一个班评级还是 0」的修复点：整批在这里
        被刷成 `VERIFIED`，而 `counted()` 在 `verified_only=True` 时只看 VERIFIED。
        **`verified_by` 记的是点确认的那个人**，不是批次的创建人。
        """

    def discard_import(self, import_id: str) -> None:
        """丢弃批次，**连同盘上的原件**。

        ⚠️ 已确认的批次不许丢（它已经是记录的来历了）。

        ★ 原件必须一起删：那是一份没被确认的、带姓名学号的表格，
        "以为删干净了"比没删更危险——老师会以为数据已经清了。
        """


class UnavailableRatingService:
    """数据目录或库文件没就绪时的占位实现。

    沿用 `UnavailableKBService` / `UnavailableLessonService` 的模式：
    **读接口安静地返回空**（页面要能正常渲染出来），
    **写/查接口显式报错**。

    `reason` 是**给老师看的**，所以措辞上要把「去修什么」说清楚——
    只说「评级不可用」，排查的人只能上盒子猜。
    """

    name = "unavailable"

    def __init__(self, reason: str = "") -> None:
        self.reason = reason or "这台机器上没有可用的评级后端。"

    def capabilities(self) -> set[str]:
        # ★ 空集，**不是**照列一份。前端靠 `capabilities()` 决定藏哪些按钮，
        #   在这里照列的话，老师会看到一排点下去就报 503 的入口。
        return set()

    def is_available(self) -> bool:
        return False

    def start(self) -> None:
        return None

    def stop(self) -> None:
        return None

    # ── 读接口：安静地返回空 ────────────────────────────────
    #
    # ★ 这一半**不是**为了"少报错"，是为了**页面能渲染**。「后端不可用」
    #   这件事 `/api/rating/status` 已经如实说过了；列表再抛一次，老师看到的是
    #   一整屏红色报错，而不是「不可用 + 原因」+ 一个空表格。
    #   ⚠️ 但**只有确定性的列表**能这么办——见下面 `get_*` 那半边的理由。

    def list_students(
        self, *, class_name: str | None = None, query: str | None = None,
    ) -> list[StudentProfile]:
        return []

    def list_classes(self) -> list[str]:
        return []

    def records_for(
        self, student_id: str, *,
        term: Term | None = None, kind: str | None = None,
    ) -> list[tuple[str, Any]]:
        return []

    def list_appeals(
        self, *, state: AppealState | None = None,
        student_id: str | None = None, term: Term | None = None,
    ) -> list[RatingAppeal]:
        return []

    def list_imports(self) -> list[ImportBatch]:
        return []

    def import_rows(self, import_id: str) -> list[ImportRow]:
        return []

    def config_versions(self) -> list[ConfigVersion]:
        return []

    def compute_all(
        self, term: Term, *, class_name: str | None = None,
    ) -> list[StudentRating]:
        # ★ 空列表，**不是**「每个学生一条 `rating=None`」。后者看起来更贴心，
        #   实际是把名册也读不出来的事实掩盖成"这个班一个人都没有"。
        return []

    def unreadable_rows(self) -> list[tuple[str, str]]:
        # 诊断口子：读不出来时「一条坏行都没有」是**真的**（连表都读不到）。
        return []

    # ── 写/查接口：显式报错 ─────────────────────────────────
    #
    # ★★ 「查某一个」为什么也在这里：返回 `None` 到了路由里就是
    #   **404「没这个学生」**——那是在告诉老师这个人不存在。
    #   人明明在名册里，只是后端没起来，这是一个必须说清楚的差别。
    #   （同 `deletion_preview` 当初把它从"返空"挪出来的理由。）

    def get_config(self) -> RatingConfig:
        self._unavailable()

    def config_version(self) -> str:
        # ★ 返回一个假版本号比返回 `None` 更糟：它会一路写进
        #   `RatingAppeal.rating_config_version` 存起来，变成一条查不到版本的
        #   申诉留痕——而留痕的全部价值就在于将来还查得到。
        self._unavailable()

    def get_config_version(self, version: str) -> RatingConfig | None:
        self._unavailable()

    def get_student(self, student_id: str) -> StudentProfile | None:
        self._unavailable()

    def get_appeal(self, appeal_id: str) -> RatingAppeal | None:
        self._unavailable()

    def get_import(self, import_id: str) -> ImportBatch | None:
        self._unavailable()

    def import_counts(self, import_id: str) -> ImportCounts:
        # 归这边（而不是返空）的理由：一个全 0 的 `ImportCounts` 会让
        # 「确认本批」按钮**变成可以点的**——老师在不可用的后端上点了确认，
        # 得到的是一次成功返回，而什么都没有发生。
        self._unavailable()

    def compute(
        self, student: StudentProfile, term: Term, *,
        config: RatingConfig | None = None,
        frozen: dict[tuple[str, int, int], str] | None = None,
    ) -> StudentRating:
        # ★★ 这里返回一个 0 分的 `CompositeRating` 是**最坏的一种谎**：
        #    0 分 + D 等是要影响评优的，而它凭空出现在页面上，看不出是假的。
        self._unavailable()

    def compute_one(self, student_id: str, term: Term) -> StudentRating:
        self._unavailable()

    def explain(self, student_id: str, term: Term) -> list[str]:
        # 跟 `compute_one` 成对出现，所以它其实轮不到单独失败；归这边是为了
        # 不留下"解释为空"这个状态——空解释看起来像"这个分没什么好解释的"。
        self._unavailable()

    # 下面全部是写接口，一律显式报错。
    #
    # ★ `build_record` 是纯本地的（构造一个 pydantic 模型，不碰库），
    #   严格说它不"需要"后端。但它属于**写路径**（校验完紧接着就 `add_record`），
    #   在这里返一个构造好的对象只会让失败推迟一步、还把栈顶引到别处去。

    def build_record(self, kind: str, **fields: Any) -> Any:
        self._unavailable()

    def upsert_student(self, profile: StudentProfile) -> StudentProfile:
        self._unavailable()

    def delete_student(self, student_id: str) -> None:
        self._unavailable()

    def add_record(self, record: Any) -> Any:
        self._unavailable()

    def delete_record(self, record_id: str) -> None:
        self._unavailable()

    def save_config(
        self, config: RatingConfig, *,
        created_by: str | None = None, note: str | None = None,
    ) -> ConfigVersion:
        self._unavailable()

    def file_appeal(
        self, student_id: str, term: Term, *,
        reason: str, filed_by: str | None = None,
        disputed_dimensions: Sequence[str] | None = None,
    ) -> RatingAppeal:
        self._unavailable()

    def resolve_appeal(
        self, appeal_id: str, *, state: AppealState,
        resolved_by: str | None = None, resolution_note: str | None = None,
    ) -> None:
        self._unavailable()

    def allocate_import(self, filename: str) -> tuple[str, Path]:
        # 写路径的第一跳：在这儿返一对 id/路径，路由会把文件存下来，
        # 然后 `stage_import` 抛出去——盘上就留下一份**没人管的、
        # 带姓名学号的表格**。宁可在读文件之前就断掉。
        self._unavailable()

    def stage_import(
        self, import_id: str, *, filename: str, kind: ImportKind,
        course_id: str | None = None, term: Term | None = None,
        created_by: str | None = None,
        column_map: dict[str, str] | None = None,
    ) -> ImportBatch:
        self._unavailable()

    def reparse_import(
        self, import_id: str, *, column_map: dict[str, str],
    ) -> ImportBatch:
        self._unavailable()

    def resolve_rows(
        self, import_id: str, decisions: Sequence[RowDecision],
    ) -> ImportCounts:
        self._unavailable()

    def confirm_import(
        self, import_id: str, *, confirmed_by: str | None = None,
    ) -> ImportCounts:
        # ★★ 绝不能是"回一个成功的计数、其实一行没写"——
        #    老师会以为成绩已经进去了。
        self._unavailable()

    def discard_import(self, import_id: str) -> None:
        self._unavailable()

    def _unavailable(self) -> None:
        # 带上 `reason`——构造失败的原因（数据目录建不出来 / 库文件权限不对 /
        # `edge` 没部署）比一句笼统的「尚未就绪」有用得多。
        raise NotImplementedError(f"学生评级功能尚未就绪：{self.reason}")


_service: RatingService | None = None
_service_lock = threading.Lock()


def _build() -> RatingService:
    """构造真实实现。**这里是全项目唯一允许知道 `edge.rating` 存在的地方**。

    延迟到第一次调用才构造，不在 import 时构造——`RatingStudio()` 会建数据目录，
    那是 import 的副作用，不该发生在一个「只是被 import 到」的模块上。

    ⚠️ **两层兜底，都不能省**（同 `kb_service._build`）：

    - `ImportError` —— `edge/` 整个没部署，或 `edge/rating.py` 顶层混进了
      模型相关的 import（见模块 docstring：**这是本层最该防的退化**）
    - 构造抛异常 —— 数据目录建不出来、库文件权限不对

    第二层尤其重要：`RatingStudio()` 的构造会跑**数据库迁移**
    （`Store(data_dir)`，见 `edge/store.py`）。如果它抛出去，**整个应用都起不来**——
    评级的问题让老师的知识库页面也打不开。

    ★ 这里**没有**「先问知识库」那一步（教案有），刻意的：评级不依赖检索。
    加上的话，盒子上模型栈一坏，评级就跟着降级——而它本来完全不受影响。
    """
    try:
        from edge.rating import RatingStudio
    except ImportError as exc:
        # ★★ 两种 ImportError 的**处置是反的**，所以要分开报：
        #
        # 1. `ModuleNotFoundError` —— 那个模块**根本不在**（`edge/` 没部署，
        #    或者 `edge/rating.py` 顶层引了一个没装的包）。给安装命令是对的。
        # 2. 普通 `ImportError`（"cannot import name X from Y"）—— 模块**在**，
        #    但它导不出那个名字。这时候给安装命令是**指错方向**：照着敲一遍
        #    不会有任何变化，因为模块本来就在，问题在源码里。
        #
        # 混成一条的话，`edge/rating.py` 里一个拼错的 import 会被当成
        # 「没装依赖」，变成一条查不出来的暗病。
        missing = getattr(exc, "name", "") or "edge.rating"
        if isinstance(exc, ModuleNotFoundError):
            return UnavailableRatingService(
                f"评级后端不可用：找不到模块 {missing}。"
                '在盒子上装：venv/bin/pip install -e ".[local]"'
            )
        return UnavailableRatingService(
            f"评级后端不可用：{missing} 导入失败（{exc}）。"
            "多半是 edge/rating.py 里有个 import 写错、或它依赖的东西没装。"
        )
    try:
        return RatingStudio()
    except Exception as exc:
        return UnavailableRatingService(
            f"评级初始化失败：{exc.__class__.__name__}: {exc}"
        )


def get_rating_service() -> RatingService:
    """应用层获取评级服务的唯一入口。

    构造失败时返回 `UnavailableRatingService`，**不抛异常**——
    应用要能起来，只是评级显示为不可用。
    """
    global _service
    if _service is None:
        with _service_lock:
            if _service is None:
                _service = _build()
    return _service


def set_rating_service(service: RatingService | None) -> None:
    """替换服务实例。测试注入假实现、以及将来手工装配时用。

    传 `None` 会把单例清掉，下次 `get_rating_service()` 重新构造。
    """
    global _service
    with _service_lock:
        _service = service
