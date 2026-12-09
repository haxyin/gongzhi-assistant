"""学生库与综合评级的编排层。实现 `interfaces.rating_service.RatingService`。

## 这一层在干什么

契约（`contracts/student.py`）已经把**算**写完了——`compute_rating()` 是完整的
四维加权 + 可解释分解。存储（`edge/store.py` 的 `_SCHEMA_V4`）把**存**写完了。
这一层是中间那段**接线**：

1. **导入管线**：文件 → 格子（`edge/tabular.py`）→ 归一化（`edge/normalize.py`）
   → 双匹配（学号 + 姓名）→ 逐行复核 → 确认落库；
2. **评级包装**：给 `compute_rating()` 的结果套上「有没有样本」这一层
   （`StudentRating.rating` 可以是 `None`，见下）；
3. **派生判断**：冻结标志不落库，算的时候看有没有未裁决的申诉（见 `_freeze`）。

## ★★ 本文件最要紧的一条：`None` 与 `0.0` 必须分开

`compute_rating()` 对一个**一条记录都没有**的学生返回 `total=0.0, grade=D`。
那是**一个假数字**——它把「没数据」显示成「考了 0 分」，而 D 等是要影响评优的。

所以 `StudentRating.rating` 是 `| None`，而这一层负责：
- `record_count == 0` → `rating=None` + 说清为什么；
- `record_count > 0` 但**一条都没被计入**（全未核验 / 全被驳回 /
  `verified_only=True` 下的未核验）→ **同样是「无样本」，同样 `None`**。

第二条容易被漏掉：分母不是「记录数」，是**被计入的记录数**。

这与 `edit_stats`（修改率）是同一条纪律的第二次落地：分母为零时给 `None`，
`0.0` 只允许表示「真的有样本，而且真的是零」。

## 为什么不走任务队列

对照仓里的判据（异步且耗时 / 必须扛重启 + 进度）：教案生成（16–52 秒云端）与
入库（OCR/嵌入分钟级）走队列；名册/成绩解析是**纯本地、无云端、无模型、
班级量级、亚秒完成**，两条判据都不成立。所以**全程同步**，
`RatingStudio` 里没有线程、没有 `JobState`、没有后台 worker。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Sequence

from contracts.common import Term
from contracts.kb import utcnow
from contracts.student import (
    KIND_OF_MODEL,
    RECORD_MODELS,
    AppealState,
    CompositeRating,
    ConfigVersion,
    ImportBatch,
    ImportCounts,
    ImportKind,
    ImportMappingError,
    ImportRow,
    ImportRowError,
    ImportState,
    ImportUnresolved,
    MatchState,
    RatingAppeal,
    RatingConfig,
    RatingDisputed,
    RecordSource,
    Resolution,
    RowDecision,
    StudentHasRecords,
    StudentProfile,
    StudentRating,
    VerificationStatus,
    compute_rating,
)

from .normalize import norm_name, norm_student_id
from .store import Store, default_data_dir
from .tabular import MAX_IMPORT_ROWS, TabularError, read_table

#: 表头 → 字段的猜测规则。**顺序要紧**：先命中先算。
#:
#: 猜错的代价不对称——把「平时分」猜成成绩列，导进去的是错的分数，
#: 而文件看起来完全正常。所以这里只认**明确**的说法，剩下的交给老师在
#: 映射界面上手工指定（`column_map` 本来就是留给他改的）。
_HEADER_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("student_id", ("学号", "学籍号", "编号", "工号", "studentid", "id")),
    ("name", ("姓名", "名字", "学生", "name")),
    ("score", ("成绩", "分数", "得分", "总评", "score", "grade")),
    # ★ 班级是**可选**列（见 `_REQUIRED`）：有就绑定，没有就照旧。
    #   辨识顺序在 `student_id`/`name` 之后——「班级」这两个字不会撞上
    #   学号/姓名的别名，反过来「学生班级」这种表头会先被 `name` 的
    #   `学生` 抢走，那是既有的辨识顺序决定的，不是这里引入的。
    ("class_name", ("班级", "教学班", "行政班", "class")),
)

#: 只有成绩批次要这一列。
_REQUIRED: dict[ImportKind, tuple[str, ...]] = {
    ImportKind.ROSTER: ("student_id", "name"),
    ImportKind.SCORES: ("student_id", "name", "score"),
}

_FIELD_CN = {
    "student_id": "学号", "name": "姓名", "score": "成绩", "class_name": "班级",
}

#: 班级名的长度上限。**和 `web/backend/rating.py::StudentBody.class_name` 对齐**——
#: 两条路（导入 / 手工录入）能写进同一个字段，上限就不该有两个数。
MAX_CLASS_NAME = 64


class RatingStudio:
    """学生库与评级编排。实现 `interfaces.rating_service.RatingService`。

    ★ 依赖可注入，理由同 `LessonStudio`：把 `store` 换掉之后，
    整条导入与评级链路能在**没有模型、没有网络**的开发机上跑完。
    这一层本来就不碰模型栈（见模块 docstring），所以这里的注入是
    为了**可测**，不是为了绕开依赖。
    """

    name = "edge-rating"

    def __init__(
        self,
        store: Store | None = None,
        data_dir: Path | str | None = None,
    ) -> None:
        self._data_dir = Path(data_dir) if data_dir else default_data_dir()
        self._store = store if store is not None else Store(self._data_dir)

    # ── 依赖 ────────────────────────────────────────────────────

    @property
    def store(self) -> Store:
        return self._store

    def capabilities(self) -> set[str]:
        # 每条对应一组前端门控 UI：降级实现不报这几项，按钮就不出现，
        # 而不是出现了、点了才报错。
        return {"roster", "records", "rating", "explain", "appeal", "config", "import"}

    def is_available(self) -> bool:
        """★ **不加载任何模型**——这一层不用模型栈，只用一个 SQLite 文件。"""
        try:
            with self._store.read() as conn:
                conn.execute("SELECT 1").fetchone()
            return True
        except Exception:
            return False

    def start(self) -> None:
        """空实现。**刻意留着的**：`app.py` 的 lifespan 一视同仁地
        `start()`/`stop()` 每个服务，这里不实现就会在启动时抛
        `AttributeError`。将来真需要预热（比如给评级建缓存）就有地方放。"""
        return None

    def stop(self) -> None:
        return None

    # ══════════════════════════════════════════════════════════════
    # 配置
    # ══════════════════════════════════════════════════════════════

    def get_config(self) -> RatingConfig:
        """当前生效的配置。库里一版都没有时回**契约里的默认值**。

        ⚠️ 回默认值**不等于**悄悄造了一版存进库——库里仍然是空的，
        `config_versions()` 仍然是空表。这条区分很重要：老师在界面上
        看到「还没保存过配置」和「保存过一版」是两件事。
        """
        return self._store.active_rating_config() or RatingConfig()

    def config_version(self) -> str:
        """当前配置的版本号。写进 `CompositeRating.config_version`，
        将来重算对不上时要能查出当时用的是哪一版。"""
        active = self._store.active_rating_config()
        return active.version if active else RatingConfig().version

    def save_config(
        self, config: RatingConfig, *, created_by: str | None = None,
        note: str | None = None,
    ) -> ConfigVersion:
        """保存配置 = **新增一版**（见 `Store.save_rating_config`）。"""
        return self._store.save_rating_config(config, created_by=created_by, note=note)

    def config_versions(self) -> list[ConfigVersion]:
        return self._store.list_rating_configs()

    def get_config_version(self, version: str) -> RatingConfig | None:
        return self._store.get_rating_config_version(version)

    # ══════════════════════════════════════════════════════════════
    # 名册
    # ══════════════════════════════════════════════════════════════

    def list_students(
        self, *, class_name: str | None = None, query: str | None = None,
    ) -> list[StudentProfile]:
        return self._store.list_students(class_name=class_name, query=query)

    def list_classes(self) -> list[str]:
        return self._store.list_classes()

    def get_student(self, student_id: str) -> StudentProfile | None:
        return self._store.get_student(student_id)

    def upsert_student(self, profile: StudentProfile) -> StudentProfile:
        self._store.upsert_student(profile)
        return profile

    def delete_student(self, student_id: str) -> None:
        """删学生。**有记录或有申诉就抛**（路由翻成 409）。

        ★ 返回 `(False, 3, 1)` 之类的元组让路由自己翻译是不行的——
        那句提示要带上「还有 3 条记录」，而数字是在事务里数的，
        出了事务就可能过期。所以异常对象上直接带着它。
        """
        deleted, records, appeals = self._store.delete_student(student_id)
        if deleted:
            return None
        if records:
            raise StudentHasRecords(student_id, records)
        if appeals:
            raise StudentHasRecords(student_id, appeals)
        raise KeyError(student_id)

    # ══════════════════════════════════════════════════════════════
    # 四维记录
    # ══════════════════════════════════════════════════════════════

    def records_for(
        self, student_id: str, *, term: Term | None = None, kind: str | None = None,
    ) -> list[tuple[str, Any]]:
        return self._store.records_for(student_id, term=term, kind=kind)

    def build_record(self, kind: str, **fields: Any) -> Any:
        """按 `kind` 造一条四维记录。字段名与类型由模型自己校验。

        ★ **不允许传 `record_id`**：它是内部主键，让调用方指定就有两条记录
        撞上同一个 id 的可能，而 `add_student_record` 遇到主键冲突是
        **覆盖**（`ON CONFLICT DO UPDATE`），于是后来的记录会安静地吃掉前一条。
        """
        model = RECORD_MODELS.get(kind)
        if model is None:
            raise ValueError(f"认不出的记录类型「{kind}」")
        fields.pop("record_id", None)
        return model(record_id=uuid.uuid4().hex, **fields)

    def add_record(self, record: Any) -> Any:
        self._store.add_student_record(record)
        return record

    def delete_record(self, record_id: str) -> None:
        """删一条记录。有未裁决的申诉时抛 `RatingDisputed`（→ 409）。

        理由见 `Store.delete_student_record`：申诉期间动证据，
        等于让裁决没有依据可查。
        """
        deleted, blocked = self._store.delete_student_record(record_id)
        if deleted:
            return None
        if blocked == "open_appeal":
            # 要把申诉 id 报出来，老师才知道去裁决哪一条。
            record = self._record_student(record_id)
            raise RatingDisputed(record[0], record[1])
        raise KeyError(record_id)

    def _record_student(self, record_id: str) -> tuple[str, str]:
        with self._store.read() as conn:
            row = conn.execute(
                "SELECT r.student_id, a.appeal_id FROM student_records r"
                " LEFT JOIN rating_appeals a ON a.student_id = r.student_id"
                "   AND a.term_year = r.term_year AND a.term_half = r.term_half"
                "   AND a.state IN ('open','under_review')"
                " WHERE r.record_id = ? LIMIT 1",
                (record_id,),
            ).fetchone()
        if row is None:                     # pragma: no cover - 调用方刚查过
            raise KeyError(record_id)
        return row["student_id"], row["appeal_id"] or ""

    def unreadable_rows(self) -> list[tuple[str, str]]:
        """读到一半坏掉的记录行。**不能静默跳过**，界面上要能列出来。"""
        return self._store.unreadable_record_rows()

    # ══════════════════════════════════════════════════════════════
    # 评级
    # ══════════════════════════════════════════════════════════════

    def _freeze(self, term: Term) -> dict[tuple[str, int, int], str]:
        """正在冻结的 `(学号, 年, 学期) → 申诉 id`。判据在 `Store` 里。"""
        return self._store.freezing_appeals(term)

    def _split(self, pairs: Iterable[tuple[str, Any]]) -> dict[str, list[Any]]:
        out: dict[str, list[Any]] = {
            "academic": [], "position": [], "activity": [], "award": [],
        }
        for kind, record in pairs:
            out.setdefault(kind, []).append(record)
        return out

    def compute(
        self, student: StudentProfile, term: Term, *,
        config: RatingConfig | None = None,
        frozen: dict[tuple[str, int, int], str] | None = None,
    ) -> StudentRating:
        """一个学生的评级，**带「有没有样本」这一层**。

        ★★ 零样本 → `rating is None`。契约对这种情况返回 `total=0.0, D 等`，
        那是个假数字：它把「没数据」说成「考了 0 分」，而 D 等要影响评优。
        分母是**被计入的记录数**，不是记录数——「有 5 条记录但全是未核验」
        同样是「无样本」。
        """
        config = config or self.get_config()
        # ★ `None` 走查询、`{}` 表示「我知道没有冻结，别再查了」——
        #   两件事必须区分开：`file_appeal` 就是靠显式传 `{}` 来避免
        #   刚发起的这条申诉把自己冻上（快照取的是**发起之前**的评级）。
        if frozen is None:
            frozen = self._freeze(term)
        pairs = self._store.records_for(student.student_id, term=term)
        buckets = self._split(pairs)
        counted = sum(
            1 for _, record in pairs if record.counted(config.verified_only)
        )

        if counted == 0:
            return StudentRating(
                student_id=student.student_id,
                name=student.name,
                class_name=student.class_name,
                term=term,
                record_count=len(pairs),
                counted_count=0,
                rating=None,
                reason=_no_sample_reason(len(pairs), config),
            )

        rating = compute_rating(
            student_id=student.student_id,
            term=term,
            computed_at=utcnow(),
            config=config,
            academic=buckets["academic"],
            positions=buckets["position"],
            activities=buckets["activity"],
            awards=buckets["award"],
        )

        # ★ `disputed` 是**算出来的**，不是存出来的。往记录或评级里写一个
        #   冻结标志的话，「申诉已裁决」与「冻结标志」就成了两份必须同步的
        #   状态，而它们一定会漂（裁决接口忘了清标志就够了）。
        appeal_id = frozen.get((student.student_id, term.year, term.half))
        if appeal_id:
            rating = rating.model_copy(
                update={"disputed": True, "appeal_id": appeal_id}
            )

        return StudentRating(
            student_id=student.student_id,
            name=student.name,
            class_name=student.class_name,
            term=term,
            record_count=len(pairs),
            counted_count=counted,
            rating=rating,
            reason=None,
        )

    def compute_all(
        self, term: Term, *, class_name: str | None = None,
    ) -> list[StudentRating]:
        """一个班（或全部）的评级。★ **一次配置、一次冻结表、一次记录查询**，
        不按学生反复查——一个班 40 个人就是 40 次 `BEGIN`/`COMMIT`。
        """
        config = self.get_config()
        frozen = self._freeze(term)
        students = self._store.list_students(class_name=class_name)
        return [
            self.compute(s, term, config=config, frozen=frozen) for s in students
        ]

    def compute_one(self, student_id: str, term: Term) -> StudentRating:
        student = self._store.get_student(student_id)
        if student is None:
            raise KeyError(student_id)
        return self.compute(student, term)

    def explain(self, student_id: str, term: Term) -> list[str]:
        """★ **可解释性的服务端实现**。

        分解文本一律由这里产出，前端**只负责显示**。让前端拿 `raw_score`
        和 `weight` 自己乘出 `contribution` 的话，就有两个地方在算同一个数，
        而它们迟早会因为四舍五入或改字段而分叉——屏幕上显示的和库里存的
        不是一回事，且没有任何地方会报错。
        """
        rating = self.compute_one(student_id, term)
        if rating.rating is None:
            return [rating.reason or "暂无记录——无法评级"]

        lines: list[str] = []
        for dim in rating.rating.breakdown:
            lines.append(
                f"{dim.dimension}：{_num(dim.raw_score)} × 权重 {_num(dim.weight)}"
                f" = {dim.contribution:.2f} 分"
            )
            for note in dim.notes:
                lines.append(f"　· {note}")
            if dim.excluded_records:
                lines.append(f"　· 另有 {len(dim.excluded_records)} 条未计入")
        lines.append(
            f"合计 {rating.rating.total:.2f} 分 → {rating.rating.grade.value} 等"
        )
        if rating.rating.disputed:
            lines.append("★ 该结果正在申诉中，已冻结，不应对外使用。")
        lines.extend(self.get_config().calibration_notes())
        return lines

    # ══════════════════════════════════════════════════════════════
    # 申诉
    # ══════════════════════════════════════════════════════════════

    def file_appeal(
        self, student_id: str, term: Term, *, reason: str,
        filed_by: str | None = None,
        disputed_dimensions: Sequence[str] | None = None,
    ) -> RatingAppeal:
        """教师侧代录一条申诉。**发起时冻结该生该学期的评级**。

        ★★ 冻结快照（`disputed_rating`）在这里取，而且**只在这里取**。
        它回答的是「学生提出异议的那一刻，数字是多少」——与读接口的
        「现在是多少」是两个不同的问题，所以它必须落库，
        不能靠读时重算（申诉期间老师核验了一条记录，重算就变了，
        学生被冻结时看到的数字就再也找不回来）。

        这与教案的「两版留痕」是同一个模式：**留一份不可变的历史版本来对照，
        但永远不把它当当前值对外**。
        """
        student = self._store.get_student(student_id)
        if student is None:
            raise KeyError(student_id)

        existing = self._freeze(term)
        already = existing.get((student_id, term.year, term.half))
        if already:
            # 同一个学生同一学期两条未裁决申诉——两条都写着不同的快照，
            # 冻结的是哪一个就说不清了。先裁决再提。
            raise RatingDisputed(student_id, already)

        current = self.compute(student, term, frozen={})
        appeal = RatingAppeal(
            appeal_id=uuid.uuid4().hex,
            student_id=student_id,
            term=term,
            filed_by=filed_by,
            rating_config_version=self.config_version(),
            filed_at=utcnow(),
            reason=reason,
            disputed_dimensions=list(disputed_dimensions or []),
            state=AppealState.OPEN,
            # ★ 零样本时**快照就是 None**，不许塞一个 0 分的
            #   `CompositeRating` 进去——那会把「当时还没数据」记成
            #   「当时是 0 分」，而申诉正是要拿这个数字去对质。
            disputed_rating=current.rating,
        )
        self._store.save_appeal(appeal)
        return appeal

    def list_appeals(
        self, *, state: AppealState | None = None,
        student_id: str | None = None, term: Term | None = None,
    ) -> list[RatingAppeal]:
        return self._store.list_appeals(state=state, student_id=student_id, term=term)

    def get_appeal(self, appeal_id: str) -> RatingAppeal | None:
        return self._store.get_appeal(appeal_id)

    def resolve_appeal(
        self, appeal_id: str, *, state: AppealState,
        resolved_by: str | None = None, resolution_note: str | None = None,
    ) -> None:
        """裁决。★ **只动申诉行，不碰任何评级数据。**

        「调整评级」是老师去改记录（核验、删错录），然后读接口重算——
        在这里写一个调整后的分数就等于造出第三个真相来源。
        """
        if not self._store.resolve_appeal(
            appeal_id, state=state, resolved_by=resolved_by,
            resolution_note=resolution_note,
        ):
            raise KeyError(appeal_id)

    # ══════════════════════════════════════════════════════════════
    # 导入 —— 第一步：落原件
    # ══════════════════════════════════════════════════════════════

    def allocate_import(self, filename: str) -> tuple[str, Path]:
        """分配 `(import_id, 暂存路径)`。调用方往那儿**边收边写**。

        ⚠️ 不要改成「接收整个 `bytes`」：这一步存在的理由就是让路由层
        把上传流直接落到盘上，不把整个文件读进内存。8GB 的盒子上
        同时来几个 20MB 的上传，内存里堆的就不只是文件本身了。
        """
        import_id = uuid.uuid4().hex
        return import_id, self._store.import_path(import_id, filename)

    def stage_import(
        self, import_id: str, *, filename: str, kind: ImportKind,
        course_id: str | None = None, term: Term | None = None,
        created_by: str | None = None,
        column_map: dict[str, str] | None = None,
    ) -> ImportBatch:
        """读原件、认列、解析、匹配，把结果写进 `import_rows`。

        ★★ **到这一步为止，`student_records` 一个字节都没写。**
        真相表只在 `confirm_import` 里落——因为 `verified_only` 默认是
        **False**，未复核的行一旦先落进去就会被**默认计入评级**，
        那正是这套设计要防的「静默接受」。

        重跑（老师改了列映射）会**整批换掉** `import_rows`，
        而不是在旧行上打补丁：旧行是上一版解析的产物，从来没被复核过，
        留着就会被确认时的行数算进去。
        """
        path = self._store.import_path(import_id, filename)
        if not path.exists():
            raise FileNotFoundError(path)

        batch = ImportBatch(
            import_id=import_id,
            kind=kind,
            filename=filename,
            state=ImportState.REVIEWING,
            course_id=course_id,
            term=term,
            created_by=created_by,
            created_at=utcnow(),
        )
        table = read_table(path)
        mapping = column_map or guess_mapping(kind, table.headers)
        _require_columns(kind, mapping, table.headers)

        rows = self._parse_rows(import_id, kind, table, mapping, course_id, term)
        batch = batch.model_copy(
            update={
                "total_rows": len(rows),
                "detected_columns": list(table.headers),
                "column_map": dict(mapping),
            }
        )
        self._persist_batch(batch, path)
        self._store.replace_import_rows(import_id, rows)
        return batch

    def reparse_import(
        self, import_id: str, *, column_map: dict[str, str],
    ) -> ImportBatch:
        """老师手工改了列映射 → 用**留存的原件**重解析。

        原件必须留着（`import_batches.stored_path`）就是为了这件事：
        不重读原件的话，「改映射」就得让老师重新上传一次文件。
        """
        batch = self._store.get_import_batch(import_id)
        if batch is None:
            raise KeyError(import_id)
        if batch.state is ImportState.CONFIRMED:
            # 确认之后重解析会让已落成的记录与行对不上（`record_id` 回填的是
            # 旧行的 id）。更正走重导，或逐条补录。
            raise ValueError("这一批已经确认了，改列映射请重新导入")

        # ★ 路径由 `(import_id, filename)` 重算，不存进契约里：
        #   `Store.import_path` 就是「`<批次 id>` + 白名单内的扩展名」这条
        #   规则本身，重算得到的是同一个结果，而且**不存在两份可能不一致的
        #   真相**（存一份、算一份，搬过数据目录之后就对不上了）。
        path = self._store.import_path(import_id, batch.filename)
        if not path.exists():
            raise FileNotFoundError(path)

        table = read_table(path)
        _require_columns(batch.kind, column_map, table.headers)
        rows = self._parse_rows(
            import_id, batch.kind, table, column_map, batch.course_id, batch.term
        )
        self._persist_batch(
            batch.model_copy(
                update={
                    "state": ImportState.REVIEWING,
                    "total_rows": len(rows),
                    "column_map": dict(column_map),
                    "detected_columns": list(table.headers),
                }
            ),
            path,
        )
        self._store.replace_import_rows(import_id, rows)
        return self._store.get_import_batch(import_id) or batch

    def _persist_batch(self, batch: ImportBatch, path: Path) -> None:
        """批次行落库：**新的就插、已有的就改**。

        ★ 不是洁癖：`stage_import` 与 `reparse_import` 走的是同一段落库逻辑，
        只在「插还是改」上不同。分两处写的话，`stored_path` 与那些
        元数据字段迟早有一边会漏掉，而漏掉的那一边症状是
        「批次详情页说这份文件不存在」。

        `created_at`/`created_by` 在改的时候**不动**——那是「谁在什么时候
        建的这个批次」，改列映射不改变这个事实。
        """
        stored_path = _relative_to(self._store.imports_dir, path)
        if self._store.get_import_batch(batch.import_id) is None:
            self._store.create_import_batch(batch, stored_path=stored_path)
            return
        self._store.update_import_batch(
            batch.import_id,
            state=batch.state.value,
            total_rows=batch.total_rows,
            column_map=batch.column_map,
            detected_columns=batch.detected_columns,
            course_id=batch.course_id,
            term_year=batch.term.year if batch.term else None,
            term_half=batch.term.half if batch.term else None,
        )

    # ── 解析 & 匹配 ──────────────────────────────────────────────

    def _parse_rows(
        self, import_id: str, kind: ImportKind, table: Any,
        mapping: dict[str, str], course_id: str | None, term: Term | None,
    ) -> list[ImportRow]:
        if len(table.rows) > MAX_IMPORT_ROWS:
            # `read_table` 已经拦过一次，这里再拦是因为调用方可能直接构造
            # `Table`（测试就是这么干的）。
            raise TabularError(
                f"这张表有 {len(table.rows)} 行，超过一次能处理的"
                f" {MAX_IMPORT_ROWS} 行，请拆分后再上传。"
            )

        index = StudentIndex(self._store.list_students())
        columns = list(table.headers)
        taken = (
            self._store.academic_keys(term)
            if kind is ImportKind.SCORES and term is not None else set()
        )

        rows: list[ImportRow] = []
        for source in table.rows:
            raw_id = _cell(source, columns, mapping, "student_id")
            raw_name = _cell(source, columns, mapping, "name")
            nid = norm_student_id(raw_id or "")
            nname = norm_name(raw_name or "")

            state, matched, suggested, message = _match(nid, nname, index)
            if (
                state is MatchState.MATCHED
                and kind is ImportKind.SCORES
                and (nid, course_id or "") in taken
            ):
                state = MatchState.DUPLICATE
                message = "这一学期这门课已经有成绩了（确认时会覆盖，或选择跳过）"

            score: float | None = None
            needs_decision = False
            if kind is ImportKind.SCORES:
                score = _parse_score(
                    _cell(source, columns, mapping, "score"),
                    source.number, mapping["score"],
                )
                if score is None:
                    # ★ 空成绩**不能变成 0**（那会凭空调低这个学生的均分），
                    #   也不能让这一行安静地过去 —— `None` 是「没成绩」，
                    #   `0.0` 是「考了零分」，两者必须分开。
                    #   → 停在「待处置」，老师要么补录，要么明确忽略。
                    needs_decision = True
                    message = "成绩是空的，请确认是缺考/缓考后选择「忽略」"

            class_name: str | None = None
            if kind is ImportKind.ROSTER:
                # ★ 班级是**可选**列：没这一列、或这一格空着，都是 `None`
                #   （= 「这份名册没写」），**不是空串**。两者在确认时的差别
                #   是「不动已有班级」与「把已有班级改成空」——见 `store.py`。
                class_name = _parse_class(
                    _cell(source, columns, mapping, "class_name"),
                    source.number, mapping.get("class_name") or _FIELD_CN["class_name"],
                )

            rows.append(
                ImportRow(
                    row_id=uuid.uuid4().hex,
                    import_id=import_id,
                    row_number=source.number,
                    raw_student_id=raw_id,
                    raw_name=raw_name,
                    norm_student_id=nid or None,
                    norm_name=nname or None,
                    normalized=bool(
                        (raw_id or "") != nid or (raw_name or "") != nname
                    ),
                    match_state=state,
                    matched_student_id=matched,
                    suggested_student_id=suggested,
                    # ★★ **双中的行直接算处置完毕。**
                    #
                    #   学号命中 + 姓名一致是无歧义的，让老师为几百行里
                    #   已经没问题的那些挨个点「接受」，实际结果是所有人
                    #   都去点「全部接受」——那才是真正的静默接受。
                    #   需要人判断的（姓名不符 / 名册外 / 重复 / 成绩为空）
                    #   一律停在 PENDING，`pending > 0` 就挡住确认。
                    resolution=(
                        Resolution.ACCEPT
                        if state is MatchState.MATCHED and not needs_decision
                        else Resolution.PENDING
                    ),
                    score=score,
                    class_name=class_name,
                    message=message,
                )
            )
        return rows

    # ── 导入：复核与确认 ─────────────────────────────────────────

    def list_imports(self) -> list[ImportBatch]:
        return self._store.list_import_batches()

    def get_import(self, import_id: str) -> ImportBatch | None:
        return self._store.get_import_batch(import_id)

    def import_rows(self, import_id: str) -> list[ImportRow]:
        return self._store.import_rows(import_id)

    def import_counts(self, import_id: str) -> ImportCounts:
        return ImportCounts.from_rows(self._store.import_rows(import_id))

    def resolve_rows(
        self, import_id: str, decisions: Sequence[RowDecision],
    ) -> ImportCounts:
        """老师逐行处置。一次一批，**整批一个事务**。

        ★ 成绩行为空时不许处置成「接受」——那会走到 `confirm_import` 里
        那句「这一行没有成绩」，变成一句 500，而老师只是在下拉框里选了一下。
        在这里挡住，路由就能回一句指得到行号的 400。
        """
        batch = self._store.get_import_batch(import_id)
        if batch is None:
            raise KeyError(import_id)
        rows = {r.row_id: r for r in self._store.import_rows(import_id)}
        for decision in decisions:
            row = rows.get(decision.row_id)
            if row is None:
                raise KeyError(decision.row_id)
            # ★ 名册批次的行本来就没有成绩，别拿成绩去卡它。
            if (
                batch.kind is ImportKind.SCORES
                and decision.resolution in (Resolution.ACCEPT, Resolution.CREATE)
                and row.score is None
            ):
                raise ImportRowError(
                    row.row_number, _FIELD_CN["score"], "是空的，没法作为成绩入库"
                )
            if decision.resolution is Resolution.REMAP and not decision.student_id:
                raise ImportRowError(
                    row.row_number, _FIELD_CN["student_id"], "没有指定要改成哪个学生"
                )
            self._store.set_import_row_resolution(
                import_id, decision.row_id, decision.resolution,
                matched_student_id=decision.student_id,
            )
        return self.import_counts(import_id)

    def confirm_import(
        self, import_id: str, *, confirmed_by: str | None = None,
    ) -> ImportCounts:
        """确认整批。★ **导入唯一会写真相表的地方**（见 `Store.confirm_import`）。

        还有没处置的行 → `ImportUnresolved`（路由翻成 409，带四类计数），
        **且一个字节都不写**。
        """
        batch = self._store.get_import_batch(import_id)
        if batch is None:
            raise KeyError(import_id)
        if batch.kind is ImportKind.SCORES and batch.term is None:
            raise ValueError("成绩批次必须绑定学期")
        return self._store.confirm_import(import_id, confirmed_by=confirmed_by)

    def discard_import(self, import_id: str) -> None:
        """丢弃批次，**连同落盘的原件**。已确认的不许丢（`KeyError` → 404）——
        记录已经落成，删掉批次只会让那批记录变成无主的
        （`final_grade_ref` 指向一个不存在的批次）。

        ★ 原件必须跟着走：它是一份**没被确认的**、带姓名和学号的表格，
        躺在 `data/imports/` 里没有任何用处，却是一份货真价实的
        PIPL 敏感数据。批次能在界面上删掉、原件却留在盘上，
        正是那种「以为删干净了」的状态。
        """
        if not self._store.delete_import_batch(import_id):
            raise KeyError(import_id)
        # 落盘名是 `<批次 id>.<白名单扩展名>`（见 `Store.import_path`），
        # 所以这个 glob 只会命中这个批次自己的原件。
        for candidate in self._store.imports_dir.glob(f"{import_id}.*"):
            candidate.unlink(missing_ok=True)


# ══════════════════════════════════════════════════════════════════
# 列识别
# ══════════════════════════════════════════════════════════════════


def guess_mapping(kind: ImportKind, headers: Sequence[str]) -> dict[str, str]:
    """从表头猜「字段 → 列名」。

    ★ 猜不出来不是错误——`_require_columns` 才决定要不要拒绝。
    老师可以在映射界面上手工指定（`column_map` 就是留给他的）。
    """
    mapping: dict[str, str] = {}
    used: set[str] = set()
    for field, hints in _HEADER_HINTS:
        if field in mapping:
            continue
        for header in headers:
            if header in used:
                continue
            folded = norm_name(header).lower()
            if any(hint in folded for hint in hints):
                mapping[field] = header
                used.add(header)
                break
    return mapping


def _require_columns(
    kind: ImportKind, mapping: dict[str, str], headers: Sequence[str],
) -> None:
    missing = [
        _FIELD_CN[field]
        for field in _REQUIRED[kind]
        if not mapping.get(field)
    ]
    if missing:
        raise ImportMappingError(missing, list(headers))


class StudentIndex:
    """名册的查找索引。**一次建好**，逐行匹配时不再查库。

    一个班几百行，每行查两次库就是上千次 `BEGIN`/`COMMIT`——
    在盒子的慢 eMMC 上是能感觉到的。

    两张表都是从同一份 `list_students()` 推出来的，所以不存在
    「按学号查得到、按姓名查不到」这种状态。
    """

    __slots__ = ("by_id", "by_name")

    def __init__(self, students: Iterable[StudentProfile]) -> None:
        self.by_id: dict[str, StudentProfile] = {}
        self.by_name: dict[str, list[StudentProfile]] = {}
        for student in students:
            self.by_id[student.student_id] = student
            self.by_name.setdefault(norm_name(student.name), []).append(student)


def _match(
    nid: str, nname: str, index: StudentIndex,
) -> tuple[MatchState, str | None, str | None, str | None]:
    """双匹配：**学号命中 + 姓名一致**才算匹配上。

    四种结局，各带一句给老师看的话：

    | 条件 | 结局 |
    |---|---|
    | 学号命中 && 姓名一致 | `matched` |
    | 学号命中 && 姓名不一致 | `name_mismatch`（**绝不落库**） |
    | 学号未命中 | `unmatched`；姓名唯一命中时给**建议**，不许自动采纳 |
    | 学号 + 学期 + 课程 已有 | `duplicate` |

    ★ 「姓名唯一命中」只能是**建议**：同名同姓在一个学院里是常事，
    自动采纳会把整份成绩记到另一个人头上。
    """
    if not nid:
        return MatchState.UNMATCHED, None, None, "文件里这一行没有学号"
    hit = index.by_id.get(nid)
    if hit is not None:
        if not nname:
            return (
                MatchState.NAME_MISMATCH, hit.student_id, None,
                "文件里这一行没有姓名，无法与名册核对",
            )
        if norm_name(hit.name) == nname:
            return MatchState.MATCHED, hit.student_id, None, None
        return (
            MatchState.NAME_MISMATCH, hit.student_id, None,
            f"学号对得上，但姓名不一致（名册上是{_mask(hit.name)}）",
        )

    if nname:
        candidates = index.by_name.get(nname, [])
        if len(candidates) == 1:
            return (
                MatchState.UNMATCHED, None, candidates[0].student_id,
                "学号不在名册里，但姓名唯一命中——请确认是不是要挂到这个人名下",
            )
        if len(candidates) > 1:
            return (
                MatchState.UNMATCHED, None, None,
                f"学号不在名册里，而且有 {len(candidates)} 个同名学生——"
                "请手工指定",
            )
    return MatchState.UNMATCHED, None, None, "学号不在名册里"


def _mask(name: str) -> str:
    """姓名打码。**这句话会一路回到浏览器、也会进日志**，所以只留姓氏。

    同名的两个人本来就分不清，而写出全名等于把「这个学号对应谁」
    印在一条提示里——提示是会被截图、会被粘进工单的。
    """
    if len(name) <= 1:
        return name
    return name[0] + "…"


def _cell(
    row: Any, columns: list[str], mapping: dict[str, str], field: str,
) -> str | None:
    """按**列名**取值，不按出现顺序。

    ★ 这条看着像废话，但 `edge/tabular.py` 里那个「缺格子会让整行左移」的
    陷阱就长在这一步的上一层：格子是按各自的 `r="C5"` 定位的，所以这里
    只要老老实实按表头里的位置取，就不会串列。
    """
    header = mapping.get(field)
    if not header:
        return None
    try:
        position = columns.index(header)
    except ValueError:                  # pragma: no cover - _require_columns 已挡
        return None
    if position >= len(row.cells):
        return None
    value = row.cells[position]
    return value if value not in (None, "") else None


def _parse_score(raw: str | None, row_number: int, column: str) -> float | None:
    """成绩格子 → `float | None`。

    ★ **空 → `None`，绝不 → `0.0`**。空格子表示「没成绩」，
    而 `0.0` 是「考了零分」——后者会实实在在把这个学生的均分拉下来。
    这是本模块那条 `None` vs `0.0` 纪律在**单元格**这一层的落地。

    非空但不是数字 → `ImportRowError`，**指名道姓**。整批拒绝而不是
    「这一行跳过」：静默跳过的症状是「导进去少了几个人」而没人报错。
    """
    if raw is None:
        return None
    text = raw.strip().replace("％", "%").rstrip("%").strip()
    if not text:
        return None
    try:
        value = float(text)
    except ValueError:
        raise ImportRowError(row_number, column, "不是数字") from None
    if not (0.0 <= value <= 100.0):
        raise ImportRowError(row_number, column, "不在 0–100 之间")
    return value


def _parse_class(raw: str | None, row_number: int, column: str) -> str | None:
    """班级格子 → `str | None`。

    ★ **空 → `None`，绝不 → `""`**。这是 `_parse_score` 那条
    「`None` 和空值不是一回事」在同一张表上的第二次落地，但后果不同：

    - `None` = 「这份名册没写这个人的班级」→ 确认时**保持原样**；
    - `""`   = 「把他改成没班级」→ 会**抹掉**已有的班级。

    一份只填了学号姓名的名册（这类文件很常见）如果落成后者，全班几百人
    的班级会被一次导空，而且**哪里都不报错**。所以这里只做去空白，
    空就是 `None`。

    太长的班级名 → `ImportRowError`。上限和手工录入那条路一致，
    不给出第二个数。
    """
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    if len(text) > MAX_CLASS_NAME:
        raise ImportRowError(
            row_number, column, f"太长了，超过 {MAX_CLASS_NAME} 个字"
        )
    return text


def _no_sample_reason(record_count: int, config: RatingConfig) -> str:
    """为什么给 `None`。★ 这句话是给老师看的，要说清是**哪种**没有样本。"""
    if record_count == 0:
        return "本学期还没有任何成绩与表现记录——暂无评级。"
    if config.verified_only:
        return (
            f"本学期有 {record_count} 条记录，但在「只采用已核验记录」的配置下"
            "一条都没核验——暂无评级。"
        )
    return (
        f"本学期有 {record_count} 条记录，但全部被排除在外"
        "（未核验或已驳回）——暂无评级。"
    )


def _is_roster_row(row: ImportRow) -> bool:
    """名册批次的行没有成绩，这是正常的。"""
    return row.score is None and row.import_id != "" and False


def _num(value: float) -> str:
    """`88.0` 显示成 `88`，`0.5` 保持 `0.5`。"""
    return f"{value:g}"


def _relative_to(base: Path, path: Path) -> str:
    """存成**相对数据目录**的路径。

    ★ 存绝对路径的话，数据目录一旦整体搬走（换盒子、换挂载点），
    每一条批次都指向一个不存在的地方——而批次详情页不该因为搬家就坏掉。
    """
    try:
        return str(path.relative_to(base.parent)).replace("\\", "/")
    except ValueError:                  # pragma: no cover
        return path.name
