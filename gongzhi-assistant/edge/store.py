"""知识库持久化。**只用标准库 `sqlite3`**，所以开发机上也能直接测。

## 为什么是 SQLite，不是 LanceDB

原方案（`实施计划-v3.md` §807）写的是 LanceDB，那个决定是在还没实测内存、
也没把「暴力检索」纳入比较时做的。实测后的账：

- 一位老师的全部资料约 5000 块 × 1024 维 float32 = **20 MB**，全量点积约 **5 ms**
- 精确检索（不是近似），课程/章节过滤就是 SQL `WHERE`
- 零新依赖：`sqlite3` 是标准库，`numpy` 本来就要装

LanceDB 的优势区间（带过滤的 ANN）在 5 万块以上才体现，而它要拖进
pyarrow + lance（约 150MB 安装体积、80MB 常驻）——那是给 8GB 盒子添堵。
**天花板要写明白：约 5 万–10 万块**（实测两模型常驻后整机剩 4.9GB 可用，
而 5 万块 × 1024 维 float32 的矩阵本身就是 205MB）。到顶了就换。

## 并发模型（踩过坑，写清楚）

盒子上的进程是 `uvicorn --workers 1`，所以**只有两个写者**：入库 worker 一条线程、
HTTP 请求若干。读多写少且事务都很短（100 块 × 400KB 的 BLOB）。

- **WAL**：读不挡写、写不挡读。不加 WAL 的话，搜索的 `SELECT` 会挡住
  worker 的 `COMMIT`，反之亦然。
- **每线程一个连接**，`check_same_thread=True`（**保持默认**）。
  共享连接 + 一把大锁会把「搜索加载矩阵」和「worker 更新进度」串起来，
  正好是最不该串的两件事；而且它把真正该想清楚的东西（事务边界）
  藏到锁后面去了。保持 True 还能把「不小心共用连接」变成一声响亮的异常。
- **`isolation_level=None` + 自己写 `BEGIN IMMEDIATE`**。
  Python 默认的隐式事务是 *deferred*：先读后写时升级锁可能拿到
  `SQLITE_BUSY` 且**无法合法重试**（SQLite 管这叫 upgrade deadlock），
  只能回滚。`BEGIN IMMEDIATE` 一上来就拿写锁，失败也是立刻失败、可以重试。
  另：`sqlite3.Connection.autocommit` 是 3.12+ 才有的，盒子跑 3.10，用不了。
- **`busy_timeout`**：让上传的 INSERT 等 worker 提交完，而不是立刻抛错。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Sequence, TypeVar

from pydantic import ValidationError

from contracts.classroom import (
    ActiveQuiz,
    BindingRole,
    BindingState,
    FeishuBinding,
    QuizAnswer,
    QuizQuestion,
    StudentQuestion,
)
from contracts.common import JobState, SourceDoc, Term
from contracts.kb import (
    BusyDocument,
    BusyJob,
    Chunk,
    CourseBusy,
    CourseDeleteResult,
    CourseDeletionPreview,
    CourseRecord,
    IngestState,
    KBDocument,
    KBStats,
    utcnow,
)
from contracts.lesson import (
    AlignmentReport,
    CoursePlan,
    LearningOutcome,
    LessonJob,
    LessonPlan,
    LessonRecord,
    CloudCallError,
    PlanEditConflict,
    VerbLevel,
)
from contracts.redaction import RedactionReport
from contracts.student import (
    FREEZING_APPEAL_STATES,
    AcademicRecord,
    ActivityRecord,
    AppealState,
    AwardRecord,
    CompositeRating,
    ConfigVersion,
    ImportBatch,
    ImportCounts,
    ImportKind,
    ImportRow,
    ImportState,
    ImportUnresolved,
    KIND_OF_MODEL,
    MatchState,
    PositionRecord,
    RECORD_MODELS,
    RatingAppeal,
    RatingConfig,
    RecordSource,
    Resolution,
    StudentProfile,
    VerificationStatus,
)

#: 四维记录 `payload` 列的版本，与 `SCHEMA_VERSION`（库结构版本）**不是一回事**。
#:
#: 与 `LESSON_PAYLOAD_VERSION` 同一个理由：读一行时 `ValidationError` 分不清
#: 「这行是老契约写的（也许能救）」和「这行 JSON 坏了（救不了）」。
#: 单独一个版本号才说得清。
RECORD_PAYLOAD_VERSION = 1

#: 四维记录的 `kind` ↔ 模型。★ **这一份定义在 `contracts/student.py` 里**，
#: 路由层的逐条补录也用它——各写一份的话，加第五个维度时总有一边会被忘掉。
_RECORD_MODELS = RECORD_MODELS
_KIND_OF_MODEL = KIND_OF_MODEL

#: `_RecordBase` 的字段。它们**全部走列**，不进 `payload`。
#: `term` 也在里面——它被拆成 `term_year`/`term_half` 两列。
_RECORD_BASE_KEYS = frozenset({
    "record_id", "student_id", "term", "source", "verification",
    "verified_by", "verified_at", "evidence_uri", "note",
})

# ⚠️ `edge/audit.py` 只依赖 `contracts`，不反向依赖 `store`，所以这条 import
#    无环。**但它是新加的**：`_effective_plan_from_row` 那套读取路径
#    原先完全不需要审计。改这一行之前先确认 `edge/audit.py` 的 import 没变。
from .audit import audit_alignment, with_derived_measurability

# `import_path()` 用的扩展名白名单。★ 从 **`contracts.student`** 取，
# **不另写一份**——路由层用的是同一份（见那边的 ★★）。两处各写一遍的话，
# 某天加了个格式而这里没跟上，症状是「文件能读，但落盘时扩展名被丢掉」，
# 然后重解析时读不出来。
from contracts.student import IMPORT_SUFFIXES

SCHEMA_VERSION = 5

# 教案/课程规划**载荷**的版本，与 `SCHEMA_VERSION`（库结构版本）**不是一回事**。
#
# 为什么要单独一个：读教案行时 `model_validate_json` 会因为契约变了而抛
# `ValidationError`。光看这个异常分不清两种截然不同的情况——
#
# - "这行是**老契约**写的" → 也许补个默认值就能用（可救）
# - "这行 JSON **坏了**"       → 救不了，必须报出来（不可救）
#
# `LessonPlan` **没有安全的兜底值**：伪造一个 `lesson_id`/`week=1` 比少一条更糟——
# 老师会看到一份不存在的教案，而覆盖折算会把它算进去。所以宁可隔离 + 报计数，
# 也不能像 `_state_of` 那样"认不出来就退回某个值"。
LESSON_PAYLOAD_VERSION = 1

# ⚠️ 这些错误是**暂时性**的：等一会儿再试就好了。
# 判错成永久失败，老师就得重新上传一份完全健康的文档——
# 这是本设计里最可能出现、也最让人恼火的一个 bug。
# ⚠️ 必须全小写：比对时两边都过 `.lower()`，常量里留一个大写字母
#    就会让那一条**永远匹配不上**（"disk I/O error" 曾因此漏判）。
TRANSIENT_SQLITE_ERRORS = (
    "database is locked",
    "database table is locked",
    "disk i/o error",
    "database or disk is full",
)

# ⚠️ 用 `TypeVar` 而不是 PEP 695 的 `def f[T](...)`：语法糖要 **3.11+/3.12+**，
#    而盒子上是 **Python 3.10.12**。`edge/` 是跑在盒子上的代码，
#    **本机能跑不代表盒子上能跑**——这类语法在开发机上不会报任何错。
_T = TypeVar("_T")

# 一条教案任务最多认领几次。
#
# ⚠️ **和 `edge/ingest.MAX_ATTEMPTS` 是两个常量，故意不合并**：
# 文库那条链路的单次代价是一次 OCR（约 5 秒，不出盒子），
# 而教案的单次代价是一次云端调用（**16–52 秒 + 约 14 500 输入 token**，厂商付钱）。
# 两者取同一个数只是在假装它们是同一种东西。
# `edge/lesson.py` **不能** import `edge/ingest.py` 拿那个常量——
# 那条 import 会把 numpy / onnxruntime 一起拖进来（见 `tests/test_kb_imports.py`）。
MAX_ATTEMPTS_JOBS = 3

# 允许落盘的扩展名。**白名单**，不是黑名单：
# 扩展名决定用哪个解析器，而文件名是客户端给的。
ALLOWED_SUFFIXES = frozenset({
    ".pdf", ".doc", ".docx", ".ppt", ".pptx", ".odt", ".rtf",
    ".txt", ".md", ".png", ".jpg", ".jpeg", ".bmp", ".webp",
})


def is_transient_error(exc: BaseException) -> bool:
    """这个错误值不值得重试。见 `TRANSIENT_SQLITE_ERRORS` 的说明。"""
    if isinstance(exc, sqlite3.OperationalError):
        msg = str(exc).lower()
        return any(t in msg for t in TRANSIENT_SQLITE_ERRORS)
    # 磁盘满会以 OSError 的形式从别处冒出来（写文件、写 WAL）
    if isinstance(exc, OSError):
        return True
    return False


def default_data_dir() -> Path:
    """数据根目录。

    ★ **绝对不能放在 `web/` 下面**：`web/deploy.sh:50` 每次部署都
    `rm -rf "$APP_DIR/web"`，放进去等于每次部署删光整个知识库。
    默认值是仓库根下的 `data/`，在盒子上就是 `/home/inspur/gongzhi/data/`
    ——systemd 单元里已经为它留好了位置（没有开 `ProtectHome`）。
    """
    env = os.environ.get("GONGZHI_DATA_DIR")
    if env:
        return Path(env)
    return Path(__file__).resolve().parent.parent / "data"


# ── 迁移的**进程内**串行化 ────────────────────────────────────────
#
# ★★ 同一个库文件上会同时坐着**好几个 `Store` 实例**：Web 进程里
#    kb / lesson / rating 各一个，外加知识库那个后台 worker 线程。
#    每个实例有**自己的** `_initialized` 标志，所以「我已经建过表了」
#    这件事在实例之间**不共享**——冷启动时（库还是空的）两个线程会
#    同时跑 `_migrate()`：先到的把 `lessons` 建好，后到的
#    `ALTER TABLE ... ADD COLUMN source_topic` 就撞上
#    `duplicate column name: source_topic`。
#
#    症状很有欺骗性：**只在全新库的第一次启动出现**，而且随手重试一次
#    就好了（那时读到的 `user_version` 已经是 4，`_migrate()` 直接早退），
#    所以它表现得像「偶尔有个请求 500」，而不是一个必然的竞态。
#
#    ⚠️ 它此前一直潜伏着——kb + lesson + worker 线程三个参与者就够触发了。
#    测试里从来没撞上，是因为测试注入的都是**假服务**，`lifespan` 根本不
#    构造真的 `Store`；直到评级这个第三位参与者进来，才在 `TestClient`
#    下稳定复现（`tests/test_rating_store.py` 有一条两线程的复现测试）。
#
#    锁按**库文件路径**取，不是一把全局锁：两个真的不同的库（测试里常见的
#    临时目录）不该互相排队。
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _migration_lock(db_path: Path | str) -> threading.Lock:
    """按库文件路径取一把进程内的锁。见上面那段。"""
    key = str(Path(db_path).resolve())
    with _locks_guard:
        lock = _locks.get(key)
        if lock is None:
            lock = _locks[key] = threading.Lock()
        return lock


def safe_suffix(filename: str) -> str:
    """从上传的文件名里取出**安全的**扩展名。

    ★ 扩展名决定用哪个解析器，而文件名是客户端给的。所以：
    不在白名单里就直接丢掉（返回空串），且返回的值**只会是白名单里的字面量**，
    不是从输入里截出来的——这样 `/` `\\` `..` 之类根本进不了落盘路径。
    """
    base = filename.replace("\\", "/").rsplit("/", 1)[-1]
    i = base.rfind(".")
    suffix = base[i:].lower() if i > 0 else ""
    return suffix if suffix in ALLOWED_SUFFIXES else ""


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def _parse_dt(text: str | None) -> datetime:
    """从库里读回时间。

    `fromisoformat` 在 3.10 上不认结尾的 `Z`，所以统一写 `+00:00` 形态
    （`utcnow()` 用的就是带时区的 `timezone.utc`，天然满足）。
    """
    return datetime.fromisoformat(text) if text else utcnow()


class Store:
    """知识库的持久化。**每个线程一个连接**，见模块 docstring。"""

    def __init__(self, data_dir: Path | str | None = None) -> None:
        self.data_dir = Path(data_dir) if data_dir else default_data_dir()
        self.files_dir = self.data_dir / "files"
        # 名册/成绩导入的原件。
        # ★ 与 `files/` 平级，**绝不能放在 `web/` 下**——`web/deploy.sh`
        #   每次发布都会 `rm -rf $APP_DIR/web`，放那儿等于每次发布都清空。
        # ★ 存原件而不是解析结果：老师改列映射时要拿原件**重新解析**，
        #   没有原件就只能让他重传一遍。
        self.imports_dir = self.data_dir / "imports"
        self.db_path = self.data_dir / "kb.sqlite3"

        # 索引缓存的失效依据。★ **内存计数器，不是 `MAX(rowid)`**：
        # 从库里读版本号等于每次搜索多一次读，而且可能读到一个
        # 在当前快照下看不见对应行的版本号。
        self._version = 0
        self._version_lock = threading.Lock()
        self._local = threading.local()
        # ⚠️ 这里**没有** `_init_lock`：建表那一步的互斥是**按库文件路径**取的
        #    模块级锁（`_migration_lock()`），因为同一个库上坐着好几个 `Store`
        #    实例，实例自己的锁防不住彼此。理由见那个函数上面那段。
        self._initialized = False

        # ★ 目录**立刻**建，不等到第一次碰数据库。
        #   否则 `allocate_path()` 会返回一个不存在的目录下的路径，
        #   调用方写 `.part` 时拿到 FileNotFoundError——而这个错误
        #   取决于「在这之前有没有人访问过 conn」，是最难复现的一类顺序 bug。
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.files_dir.mkdir(parents=True, exist_ok=True)
        # 同 `files_dir` 的理由：目录**立刻**建，不等到第一次碰数据库。
        self.imports_dir.mkdir(parents=True, exist_ok=True)

    # ── 连接与事务 ──────────────────────────────────────────────

    @property
    def version(self) -> int:
        """索引缓存的版本号。**只在块的增删时 +1**，进度更新不算。

        ★ 进度更新绝不能 bump：入库一份文档会写 100 次进度，
        bump 100 次就是让老师在刚传完资料、正想搜一下的时候，
        被强制重建 100 次全量矩阵。
        """
        with self._version_lock:
            return self._version

    def _bump(self) -> None:
        with self._version_lock:
            self._version += 1

    @property
    def conn(self) -> sqlite3.Connection:
        """当前线程的连接。第一次访问时建立。"""
        self._ensure_initialized()
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(
                self.db_path,
                timeout=5.0,                # busy_timeout：等别的写者提交完
                isolation_level=None,       # 事务自己管，见模块 docstring
                check_same_thread=True,     # 保持默认，见模块 docstring
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            self._local.conn = conn
        return conn

    def close(self) -> None:
        """关掉当前线程的连接。测试里用，生产上进程退出自然关。"""
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        """写事务。`BEGIN IMMEDIATE` 一上来就拿写锁——见模块 docstring。"""
        conn = self.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        """读事务。

        ★ 用完就**立刻结束**，不要把游标开着去做 numpy 转换——
        长命的读事务会挡住 WAL 的 checkpoint，`-wal` 文件会无限长大。
        正确的用法是 `fetchall()` 拿完数据就出作用域。
        """
        conn = self.conn
        conn.execute("BEGIN")
        try:
            yield conn
        finally:
            conn.execute("COMMIT")

    # ── 建表 ────────────────────────────────────────────────────

    def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        # ★ 锁是**按库文件路径**取的、模块级的，不是 `self._init_lock`：
        #   同一个库上的每个 `Store` 实例都有自己的 `_init_lock`，
        #   而它们防不住彼此。见 `_migration_lock()` 上面那段。
        with _migration_lock(self.db_path):
            if self._initialized:
                return
            conn = sqlite3.connect(self.db_path, timeout=5.0, isolation_level=None)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                try:
                    self._migrate(conn)
                except sqlite3.OperationalError:
                    # ★ 进程内已经被上面那把锁串起来了，所以走到这里只可能是
                    #   **另一个进程**（CLI 工具、verify 脚本）在同一瞬间也跑完了
                    #   迁移。判据不是"报的什么错"，而是**目标版本到底到了没有**：
                    #   到了就是成功（谁建的表不重要），没到才是真的坏了、原样抛。
                    if conn.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_VERSION:
                        raise
            finally:
                conn.close()
            self._initialized = True

    def _migrate(self, conn: sqlite3.Connection) -> None:
        """建表。用 `PRAGMA user_version` 记版本。

        ⚠️ **不要把这些包在 `BEGIN` 里**：`executescript()` 在执行前会先
        隐式 COMMIT 掉当前事务，于是外层的 `COMMIT` 会报
        「cannot commit - no transaction is active」。这个坑只在
        语句条数 > 1 时出现，很容易在本地测过、到盒子上才炸。

        这里不需要事务：所有语句都是 `CREATE ... IF NOT EXISTS`，
        跑到一半崩了，下次重跑会把剩下的补上——本身就是幂等的。

        ⚠️⚠️ **v2 只许放 `CREATE ... IF NOT EXISTS`。**
        上面那句"重跑幂等"**只在这种语句下成立**。v3 是第一次破例
        （`ALTER TABLE ... ADD COLUMN`，SQLite 没有 `ADD COLUMN IF NOT EXISTS`），
        它的做法是把 `BEGIN;` / `COMMIT;` 写进**脚本字符串内部**——
        见 `_SCHEMA_V3`。注意这**不改**本函数开头那条纪律：
        `executescript()` 会在执行前隐式提交外层事务，
        所以这里**依然不能**自己 `BEGIN`，事务必须在脚本里。
        """
        current = conn.execute("PRAGMA user_version").fetchone()[0]
        if current >= SCHEMA_VERSION:
            return
        if current < 1:
            conn.executescript(_SCHEMA_V1)
        if current < 2:
            conn.executescript(_SCHEMA_V2)
        if current < 3:
            conn.executescript(_SCHEMA_V3)
        if current < 4:
            conn.executescript(_SCHEMA_V4)
        if current < 5:
            conn.executescript(_SCHEMA_V5)
        # ⚠️ 降级回来时（库里是 2、代码是 1）`current >= SCHEMA_VERSION` 会早退，
        #    于是**新表不存在**。读接口必须容忍这一点——见 `_table_exists()`。
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    def _table_exists(self, name: str) -> bool:
        """表在不在。

        ★ 降级回来时（库里有 v2 的表、代码退回 v1）会用到；也用于
        `test_lesson_store.py` 里验证迁移确实建了表。
        """
        with self.read() as conn:
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (name,),
            ).fetchone()
        return row is not None

    # ── 课程 ────────────────────────────────────────────────────

    def upsert_course(
        self,
        name: str,
        code: str | None = None,
        term_year: int = 0,
        term_half: int = 1,
    ) -> CourseRecord:
        """按名字建课或取已有的。

        `course_id` 用**短 uuid**，不用名字的拼音 slug：中文名的拼音有歧义
        （「计算机」和「计机」同音），而 slug 撞车时的静默覆盖会让两门课的资料混在一起。
        """
        name = name.strip()
        if not name:
            raise ValueError("课程名不能为空")

        with self.write() as conn:
            row = conn.execute(
                "SELECT * FROM courses WHERE name = ?", (name,)
            ).fetchone()
            if row is not None:
                return _course_from_row(row)
            course_id = uuid.uuid4().hex[:12]
            now = utcnow()
            conn.execute(
                "INSERT INTO courses (course_id, name, code, term_year, term_half, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (course_id, name, code, term_year, term_half, _iso(now)),
            )
        return CourseRecord(
            course_id=course_id, name=name, code=code,
            term_year=term_year, term_half=term_half, created_at=now,
        )

    def list_courses(self, *, only_with_documents: bool = False) -> list[CourseRecord]:
        """课程列表。

        `only_with_documents=True` 只回**还有资料在**的课——给上传表单那个
        「选已有的课」下拉用。

        ★ 为什么需要这个开关（2026-10-04 用户报的 bug）：删掉一门课的最后一份
        资料之后，**课程行还留在库里**（`delete_document` 只删文档，课程行
        **不跟着资料**删——教案那边的计划和教案都按 `course_id` 引用它，跟着删
        就把一门课的十几周教案变成没有归属的孤儿）。可下拉框是照着课程表列的，
        于是老师删光了资料，那门课还在「选已有的课」里杵着，点它只能传上去新资料
        ——看起来像没删干净。
        ⚠️ 2026-10-04 补：上面那条只是说**删资料不连带动课程行**，不是说课程
        删不掉。整门课可以**显式**删除，走 `delete_course`（连带计划与教案，
        见那里的 docstring 和它的闸门）。所以空课在这个下拉里不出现，
        不影响它在「课程」卡片里被删掉——那才是它们该去的地方。
        ★ 所以**在读取侧过滤，不动删除侧**，而且做成**可选的**：
        `edge/lesson.py` 那边的课程选择器要的是**全部**课程——一门课资料删光了，
        它已有的课程教学计划和教案还在，不能因为没资料就从教案页面上消失。
        """
        sql = "SELECT * FROM courses"
        if only_with_documents:
            # 相关子查询，不是 JOIN：一门课有多份资料时 JOIN 会出重复行，
            # 去重得再套一层——而这里要的只是「存在与否」。
            sql += (
                " WHERE EXISTS (SELECT 1 FROM documents d"
                " WHERE d.course_id = courses.course_id)"
            )
        sql += " ORDER BY created_at DESC"
        with self.read() as conn:
            rows = conn.execute(sql).fetchall()
        return [_course_from_row(r) for r in rows]

    def get_course(self, course_id: str) -> CourseRecord | None:
        with self.read() as conn:
            row = conn.execute(
                "SELECT * FROM courses WHERE course_id = ?", (course_id,)
            ).fetchone()
        return _course_from_row(row) if row else None

    def _busy_for_course(
        self, conn: sqlite3.Connection, course_id: str
    ) -> tuple[list[BusyDocument], list[BusyJob]]:
        """这门课**正在飞的活**：在入库的资料 + 在跑的教案任务。

        ★ 抽成一个方法是为了让 `delete_course`（闸门）和
        `course_deletion_preview`（确认框）问的是**同一个问题**。
        各写一份 WHERE 的话，两边迟早对不上——而那种漂移只在"老师正好在
        传资料的时候点删除"这种偶发情况下才暴露。

        ⚠️ 它只回**行**，不做任何判断。判断由调用方做，因为两个调用方
        对同一份结果的处置完全相反：一个 raise、一个只是报给前端看。
        """
        docs = [
            BusyDocument(
                doc_id=r["doc_id"],
                filename=r["filename"],
                state=IngestState(r["state"]),
            )
            for r in conn.execute(
                "SELECT doc_id, filename, state FROM documents"
                " WHERE course_id = ? AND state IN (?, ?, ?)"
                " ORDER BY uploaded_at",
                (course_id, IngestState.PENDING.value,
                 IngestState.PARSING.value, IngestState.EMBEDDING.value),
            ).fetchall()
        ]
        jobs = [
            BusyJob(kind=r["kind"], week=r["week"])
            for r in conn.execute(
                "SELECT kind, week FROM lesson_jobs"
                " WHERE course_id = ? AND state IN (?, ?)"
                " ORDER BY kind, week",
                (course_id, JobState.PENDING.value, JobState.RUNNING.value),
            ).fetchall()
        ]
        return docs, jobs

    def delete_course(self, course_id: str) -> CourseDeleteResult | None:
        """删掉整门课：资料、块、向量、规划、教案、任务记录，**一个事务**。

        课程不存在返回 `None`（路由 404）。有活在飞则抛 `CourseBusy`（路由 409），
        **此时一个字节都没删**。

        ## ★★ 为什么闸门必须在事务里（这是本方法唯一真正的难点）

        `KnowledgeBase._process` 解析完、切完块、算完向量之后
        **从不复查文档还在不在**（见 `edge/ingest.py`），直接 `replace_chunks`；
        而 `chunks.course_id` **没有外键**（见 `_SCHEMA_V1`）。所以一条在飞的
        入库任务会给一门**已经删掉**的课重新插回块和向量，还顺手 bump 一次索引
        版本。那批向量从此**永远搜得到、点不开**，而且没有任何一行文档行能把它
        指出来——正是 `delete_document` 的 docstring 警告过的状态，只是这次
        连溯源的机会都没有了。教案侧对称：在跑的任务会给不存在的课写教案。

        ⇒ 「先查在飞、再删」分成两步就有窗口，而窗口里漏进来的东西是
        **永久损坏**，不是重试一次就能过去的抖动。`write()` 是 `BEGIN IMMEDIATE`，
        上来就拿库级写锁；worker 的 `claim_next_pending` / `replace_chunks`、
        教案侧的入队走的是同一个锁——所以同一个事务里「先 SELECT 在飞行，再
        DELETE」之间**没有任何写入者能插进来**。

        ⚠️ 谁要把这段 SELECT 挪到 `with self.write()` 外面（哪怕只是想少占一会儿
           锁），就正好把这里唯一的保证拆掉了。`tests/test_kb_store.py` 里那条
           两个连接交错的测试就是钉这个的——因为单连接的顺序测试**证明不了原子性**。

        ## 级联顺序

        `embeddings → chunks → documents` 这三段有外键，且连接上开着
        `PRAGMA foreign_keys=ON`：顺序写错直接 `IntegrityError` 回滚，
        想倒着删都删不动。**后面四张表没有外键**，不显式删就**静默**变孤儿行，
        所以它们必须逐条写出来——漏一张，测试里那句「删干净」才会说话。

        ⚠️ 四张课程相关的表都按 `course_id` 删，不是 join `documents`：
        三个写入点（`replace_chunks`、切块器、`save_lesson`）都从课程填这一列，
        两种写法等价，而按 `course_id` 能顺便清掉「文档行没了但块还在」的历史残留。

        ★ `_bump()` 在**提交之后**、且只在真动过检索索引时调**恰好一次**
        （同 `delete_course_plan` 的纪律：教案与规划都不进检索索引）。
        一门只有失败资料的空课删了也 bump，等于让老师白等一次 205MB 的矩阵重建。
        """
        with self.write() as conn:
            row = conn.execute(
                "SELECT name FROM courses WHERE course_id = ?", (course_id,)
            ).fetchone()
            if row is None:
                return None
            course_name = row["name"]

            busy_docs, busy_jobs = self._busy_for_course(conn, course_id)
            if busy_docs or busy_jobs:
                # ⚠️ 这里**必须在任何 DELETE 之前** raise。此刻事务里一条写都
                #    没发出去，`write()` 的 `except BaseException` 负责回滚
                #    （其实没什么可回滚的，但闸门和删除必须在同一段代码里，
                #    免得日后有人把它顺手挪到循环后面）。
                raise CourseBusy(course_id, busy_docs, busy_jobs)

            # ★ 原件路径必须在删行**之前**取——行删掉之后就再也查不到了。
            paths = [
                Path(r["uri"])
                for r in conn.execute(
                    "SELECT uri FROM documents WHERE course_id = ?", (course_id,)
                ).fetchall()
            ]

            # ── 有外键的三段：顺序被外键钉死，靠约束而不是靠记性 ──
            embeddings = conn.execute(
                "DELETE FROM embeddings WHERE chunk_id IN"
                " (SELECT chunk_id FROM chunks WHERE course_id = ?)", (course_id,)
            ).rowcount
            chunks = conn.execute(
                "DELETE FROM chunks WHERE course_id = ?", (course_id,)
            ).rowcount
            documents = conn.execute(
                "DELETE FROM documents WHERE course_id = ?", (course_id,)
            ).rowcount
            # ── 没有外键的四张：逐条写全，少一条就是静默孤儿 ──
            lessons = conn.execute(
                "DELETE FROM lessons WHERE course_id = ?", (course_id,)
            ).rowcount
            jobs = conn.execute(
                "DELETE FROM lesson_jobs WHERE course_id = ?", (course_id,)
            ).rowcount
            plans = conn.execute(
                "DELETE FROM course_plans WHERE course_id = ?", (course_id,)
            ).rowcount
            conn.execute("DELETE FROM courses WHERE course_id = ?", (course_id,))

        if chunks or embeddings:
            self._bump()

        # 落盘原件。**判据逐字同 `Store.delete_document`**：只删数据目录里的
        # 东西（uri 是从库里读的，理论上安全，但多一道判断的成本是零，
        # 而误删的代价是无穷），删不掉就咽下去。`.part` 一并清——它是
        # 「传了一半崩掉」的残片，课程都删了没有理由留着它占地方；
        # 真清不掉也不影响正确性，启动时的 `sweep_orphan_files` 会兜底。
        for path in paths:
            for target in (path, self.part_path(path)):
                try:
                    if target.is_file() and self.files_dir in target.parents:
                        target.unlink()
                except OSError:
                    pass

        return CourseDeleteResult(
            course_id=course_id,
            course_name=course_name,
            documents=documents,
            chunks=chunks,
            lessons=lessons,
            jobs=jobs,
            plans=plans,
        )

    def course_deletion_preview(
        self, course_id: str
    ) -> CourseDeletionPreview | None:
        """删课确认框要的**事前**数字。课程不存在返回 `None`（路由 404）。

        ★★ **只读，而且它不是闸门。** 真正的拦截在 `delete_course` 的事务里。
        这份快照和老师点下确认之间隔着几秒，中间完全可能有人上传、有人点生成，
        所以它只被用来把确认框的话说准（「会删掉 3 周教案」）——删成没删成，
        由 `DELETE` 那一发说了算，它发现状态变了就回 409。

        ⚠️⚠️ 谁要是为了"消除这个竞态"把闸门挪到这儿来，等于把
        `delete_course` 的原子性拆成两步，而拆掉之后漏进来的文档会变成
        **永久可搜索的孤儿向量**。看到这里有人改动，请连那条两连接交错的测试
        一起改——改不动它，就说明你想做的事是错的。

        `edited_lessons` 单独报一格：老师最怕失去的不是系统生成的部分，
        是他熬时间改过的那几处（同删计划确认框的口径），所以只数
        `edited_json IS NOT NULL` 的行。
        """
        with self.read() as conn:
            row = conn.execute(
                "SELECT name FROM courses WHERE course_id = ?", (course_id,)
            ).fetchone()
            if row is None:
                return None

            def _count(sql: str, params: tuple[Any, ...] = ()) -> int:
                return conn.execute(sql, params).fetchone()[0]

            busy_docs, busy_jobs = self._busy_for_course(conn, course_id)
            return CourseDeletionPreview(
                course_id=course_id,
                course_name=row["name"],
                documents=_count(
                    "SELECT COUNT(*) FROM documents WHERE course_id = ?",
                    (course_id,),
                ),
                chunks=_count(
                    "SELECT COUNT(*) FROM chunks WHERE course_id = ?", (course_id,)
                ),
                lessons=_count(
                    "SELECT COUNT(*) FROM lessons WHERE course_id = ?", (course_id,)
                ),
                edited_lessons=_count(
                    "SELECT COUNT(*) FROM lessons"
                    " WHERE course_id = ? AND edited_json IS NOT NULL", (course_id,)
                ),
                jobs=_count(
                    "SELECT COUNT(*) FROM lesson_jobs WHERE course_id = ?",
                    (course_id,),
                ),
                has_plan=bool(
                    _count(
                        "SELECT COUNT(*) FROM course_plans WHERE course_id = ?",
                        (course_id,),
                    )
                ),
                busy_documents=busy_docs,
                busy_jobs=busy_jobs,
            )

    # ── 文档 ────────────────────────────────────────────────────

    def allocate_path(self, filename: str) -> tuple[str, Path]:
        """给一份新资料分配 `doc_id` 和落盘路径。**不碰数据库。**

        ★ `doc_id` 由我们自己生成，落盘文件名只由它加一个**白名单扩展名**组成。
        客户端给的文件名只存进 `filename` 字段供显示，**永远不参与拼路径**。

        拆成两步是为了让调用方能**边收边写**（见 `register_document`）：
        一个 200MB 的上传如果先整个读进内存再落盘，8GB 的盒子会被打爆——
        何况 systemd 开了 `PrivateTmp`，`/tmp` 很可能是 tmpfs，也是内存。
        """
        doc_id = uuid.uuid4().hex
        return doc_id, self.files_dir / f"{doc_id}{safe_suffix(filename)}"

    @staticmethod
    def part_path(final: Path) -> Path:
        """暂存路径。**是 `part_path`/`finalize_upload` 唯一知道命名规则的地方。**

        `.part` 的意义：崩在写一半时留下的是它，启动清扫能一眼认出是垃圾。
        直接写正式名的话，半个文件看起来和完整的一模一样，重启后会拿它去解析。
        """
        return final.with_name(final.name + ".part")

    def finalize_upload(self, doc_id: str, filename: str) -> Path:
        """把暂存文件转正。暂存文件不存在就报错——**不能静默跳过**，
        那会让一份没有内容的资料进入流水线。
        """
        final = self.files_dir / f"{doc_id}{safe_suffix(filename)}"
        part = self.part_path(final)
        if not part.is_file():
            raise FileNotFoundError(f"暂存文件不存在：{part}")
        os.replace(part, final)
        return final

    def register_document(
        self,
        doc_id: str,
        course_id: str,
        filename: str,
        kind: str,
        size_bytes: int,
    ) -> KBDocument:
        """登记一份**已经落盘**的资料，进队列。

        调用方负责先把内容写到 `allocate_path()` 给的路径上。
        写坏了的中间态用 `.part` 后缀隔开，`sweep_orphan_files()` 启动时清掉。
        """
        uri = self.files_dir / f"{doc_id}{safe_suffix(filename)}"
        now = utcnow()
        doc = SourceDoc(
            doc_id=doc_id, course_id=course_id, kind=kind, filename=filename,
            uri=str(uri), size_bytes=size_bytes, uploaded_at=now, parsed=False,
        )
        with self.write() as conn:
            conn.execute(
                "INSERT INTO documents (doc_id, course_id, kind, filename, uri,"
                " size_bytes, uploaded_at, state, progress, chunk_count, attempts,"
                " updated_at) VALUES (?,?,?,?,?,?,?,?,0,0,0,?)",
                (doc_id, course_id, kind, filename, str(uri), size_bytes,
                 _iso(now), IngestState.PENDING.value, _iso(now)),
            )
        return KBDocument(doc=doc, state=IngestState.PENDING)

    def create_document(
        self, course_id: str, filename: str, kind: str, content: bytes
    ) -> KBDocument:
        """`allocate_path` + 落盘 + `register_document` 的便捷组合。

        测试和小文件用这个；**HTTP 上传不要用**——它会把整个文件读进内存。
        """
        doc_id, uri = self.allocate_path(filename)
        self.part_path(uri).write_bytes(content)
        self.finalize_upload(doc_id, filename)
        return self.register_document(
            doc_id, course_id, filename, kind, len(content)
        )

    def get_document(self, doc_id: str) -> KBDocument | None:
        with self.read() as conn:
            row = conn.execute(
                "SELECT * FROM documents WHERE doc_id = ?", (doc_id,)
            ).fetchone()
        return _doc_from_row(row) if row else None

    def list_documents(self, course_id: str | None = None) -> list[KBDocument]:
        with self.read() as conn:
            if course_id:
                rows = conn.execute(
                    "SELECT * FROM documents WHERE course_id = ?"
                    " ORDER BY uploaded_at DESC", (course_id,)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM documents ORDER BY uploaded_at DESC"
                ).fetchall()
        return [_doc_from_row(r) for r in rows]

    def set_state(
        self,
        doc_id: str,
        state: IngestState,
        progress: float | None = None,
        error: str | None = None,
    ) -> None:
        """更新进度。★ **不 bump 版本号**——见 `version` 的说明。"""
        with self.write() as conn:
            conn.execute(
                "UPDATE documents SET state = ?,"
                " progress = COALESCE(?, progress), error = ?, updated_at = ?"
                " WHERE doc_id = ?",
                (state.value, progress, error, _iso(utcnow()), doc_id),
            )

    def update_document_meta(self, doc_id: str, **fields: Any) -> None:
        """改 title/kind 之类的展示字段。白名单列名，杜绝 SQL 注入。

        `note` 也走这里，而不是塞进 `set_state`：状态流转每次都会调 `set_state`，
        放在那里的话 PARSING→EMBEDDING→READY 每一步都会把解析阶段写下的备注
        清掉。备注是**解析的产物**，不是状态的附属物。
        """
        allowed = {"filename", "kind", "mime", "note"}
        bad = set(fields) - allowed
        if bad:
            raise ValueError(f"不允许改这些列：{sorted(bad)}")
        if not fields:
            return
        sets = ", ".join(f"{k} = ?" for k in fields)
        with self.write() as conn:
            conn.execute(
                f"UPDATE documents SET {sets}, updated_at = ? WHERE doc_id = ?",
                (*fields.values(), _iso(utcnow()), doc_id),
            )

    def delete_document(self, doc_id: str) -> bool:
        """删文档、它的块与向量，以及落盘的原件。

        块和向量必须和行**在同一个事务里**删掉——分两步做，
        中间崩一次就会留下一批没有归属的孤儿向量，永远搜得到、点不开。
        """
        doc = self.get_document(doc_id)
        if doc is None:
            return False
        with self.write() as conn:
            conn.execute(
                "DELETE FROM embeddings WHERE chunk_id IN"
                " (SELECT chunk_id FROM chunks WHERE doc_id = ?)", (doc_id,)
            )
            conn.execute("DELETE FROM chunks WHERE doc_id = ?", (doc_id,))
            conn.execute("DELETE FROM documents WHERE doc_id = ?", (doc_id,))
        self._bump()

        path = Path(doc.doc.uri)
        # 只删数据目录里的东西。uri 是从库里读的，理论上安全，
        # 但多一道判断的成本是零，而误删的代价是无穷。
        try:
            if path.is_file() and self.files_dir in path.parents:
                path.unlink()
        except OSError:
            pass  # 删不掉原件不影响正确性，别让接口因此 500
        return True

    # ── 队列（★ 数据库本身就是队列）────────────────────────────

    def claim_next_pending(self) -> KBDocument | None:
        """取一份待处理的文档，并把它推进到 `parsing`。

        ★ 没有内存队列。数据库里的行**就是**队列：
        内存队列是同一份信息的第二个真相来源，重启后就对不上，
        还可能重复入队。用 SELECT + 状态流转，天然去重、天然 FIFO。

        `attempts` 在**取走时**就 +1，而不是失败时再加：
        如果进程被 SIGKILL（解析器段错误会这样），失败时那行代码根本没机会跑，
        attempts 永远是 0，就成了死循环。
        """
        with self.write() as conn:
            row = conn.execute(
                "SELECT * FROM documents WHERE state = ?"
                " ORDER BY uploaded_at ASC LIMIT 1",
                (IngestState.PENDING.value,),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE documents SET state = ?, attempts = attempts + 1,"
                " progress = 0, error = NULL, updated_at = ? WHERE doc_id = ?",
                (IngestState.PARSING.value, _iso(utcnow()), row["doc_id"]),
            )
            row = conn.execute(
                "SELECT * FROM documents WHERE doc_id = ?", (row["doc_id"],)
            ).fetchone()
        return _doc_from_row(row)

    def count_outstanding(self) -> int:
        """还没处理完的文档数。**背压判定用查询，不用队列长度**——
        查询能扛过重启，而且前端也能显示它。"""
        with self.read() as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM documents WHERE state IN (?,?,?)",
                (IngestState.PENDING.value, IngestState.PARSING.value,
                 IngestState.EMBEDDING.value),
            ).fetchone()[0]

    def reconcile_startup(self) -> int:
        """启动对账：把卡在中间态的行退回 `pending`。

        进程被 kill 时正做到一半的文档会停在 `parsing`/`embedding`，
        没有任何人会来推进它。这一条 UPDATE 把流水线重新接上。
        """
        with self.write() as conn:
            cur = conn.execute(
                "UPDATE documents SET state = ?, error = NULL, progress = 0,"
                " updated_at = ? WHERE state IN (?, ?)",
                (IngestState.PENDING.value, _iso(utcnow()),
                 IngestState.PARSING.value, IngestState.EMBEDDING.value),
            )
            return cur.rowcount

    def sweep_orphan_files(self) -> int:
        """删掉落盘了但没登记进库的原件，以及所有 `.part` 残片。

        两种孤儿：写完文件、INSERT 之前崩掉；以及写 `.part` 写到一半崩掉。
        `timedelta` 保护：刚写下的文件可能正被某个请求使用，不碰一分钟内的。
        """
        cutoff = utcnow().timestamp() - 60
        removed = 0
        try:
            entries = list(self.files_dir.iterdir())
        except OSError:
            return 0
        for path in entries:
            if not path.is_file():
                continue
            is_part = path.suffix == ".part"
            if not is_part and self._document_exists_for(path.name):
                continue
            try:
                if path.stat().st_mtime > cutoff:
                    continue
                path.unlink()
                removed += 1
            except OSError:
                continue
        return removed

    def _document_exists_for(self, stored_name: str) -> bool:
        """落盘文件名是 `<doc_id>` 或 `<doc_id><suffix>`，取前缀查。"""
        with self.read() as conn:
            row = conn.execute(
                "SELECT 1 FROM documents WHERE doc_id = ? LIMIT 1",
                (stored_name.split(".", 1)[0],),
            ).fetchone()
        return row is not None

    # ── 块与向量 ────────────────────────────────────────────────

    def replace_chunks(
        self, doc_id: str, chunks: Sequence[Chunk], vectors: Sequence[bytes]
    ) -> None:
        """整篇替换一份文档的块与向量，并在**同一个事务里**标 `ready`。

        ★ 三件事必须原子：
        1. 先删旧的再插新的 → 重跑是幂等的（崩溃重试安全）
        2. 插入块和标 `ready` 同一个事务 → 文档从「看不见」一步跳到「完全可见」
        3. 事务提交后再 bump 版本号一次 → **一份文档只 bump 一次**，
           而不是每个块 bump 一次
        """
        if len(chunks) != len(vectors):
            raise ValueError(
                f"块和向量数量不一致：{len(chunks)} 块 vs {len(vectors)} 个向量"
            )
        with self.write() as conn:
            conn.execute(
                "DELETE FROM embeddings WHERE chunk_id IN"
                " (SELECT chunk_id FROM chunks WHERE doc_id = ?)", (doc_id,)
            )
            conn.execute("DELETE FROM chunks WHERE doc_id = ?", (doc_id,))
            conn.executemany(
                "INSERT INTO chunks (chunk_id, doc_id, course_id, ordinal, text,"
                " locator, page, char_len, chapter, term)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                [
                    (c.chunk_id, c.doc_id, c.course_id, c.ordinal, c.text,
                     c.locator, c.page, c.char_len, c.chapter, c.term)
                    for c in chunks
                ],
            )
            conn.executemany(
                "INSERT INTO embeddings (chunk_id, dim, vec) VALUES (?,?,?)",
                [
                    (c.chunk_id, len(v) // 4, sqlite3.Binary(v))
                    for c, v in zip(chunks, vectors)
                ],
            )
            conn.execute(
                "UPDATE documents SET state = ?, progress = 1.0, error = NULL,"
                " chunk_count = ?, updated_at = ? WHERE doc_id = ?",
                (IngestState.READY.value, len(chunks), _iso(utcnow()), doc_id),
            )
        self._bump()

    def chunks_for(self, doc_id: str, limit: int | None = None) -> list[Chunk]:
        """读一份文档的块。前端「切块预览」与测试用。"""
        sql = "SELECT * FROM chunks WHERE doc_id = ? ORDER BY ordinal"
        params: tuple[Any, ...] = (doc_id,)
        if limit is not None:
            sql += " LIMIT ?"
            params = (doc_id, limit)
        with self.read() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_chunk_from_row(r) for r in rows]

    def load_matrix_rows(
        self, course_id: str | None = None
    ) -> tuple[list[Chunk], list[bytes], list[str]]:
        """把用于检索的全部块、向量、文档标题一次读出来。

        ★ **一次性 `fetchall()` 读完就出事务**，绝不留着游标去做 numpy 转换：
        长命读事务挡住 WAL checkpoint，`-wal` 会无限膨胀（见 `read()`）。

        返回 `(chunks, vector_bytes, doc_titles)`，三者下标一一对应。
        """
        # 用 JOIN 而不是「先查块再按 chunk_id 去 embeddings 里翻」：
        # 后者在按课程过滤时仍会把**整张** embeddings 表读进内存。
        # INNER JOIN 还顺带处理了「块在但向量不在」的残行——
        # 那种行直接不出现，而不是让整个索引加载失败。
        sql = (
            "SELECT c.*, d.filename AS doc_title, e.vec AS vec FROM chunks c"
            " JOIN documents d ON d.doc_id = c.doc_id"
            " JOIN embeddings e ON e.chunk_id = c.chunk_id"
            " WHERE d.state = ?"
        )
        params: list[Any] = [IngestState.READY.value]
        if course_id:
            sql += " AND c.course_id = ?"
            params.append(course_id)
        sql += " ORDER BY c.doc_id, c.ordinal"

        with self.read() as conn:
            rows = conn.execute(sql, params).fetchall()

        chunks = [_chunk_from_row(r) for r in rows]
        vectors = [bytes(r["vec"]) for r in rows]
        titles = [r["doc_title"] or r["doc_id"] for r in rows]
        return chunks, vectors, titles

    def stats(self) -> KBStats:
        with self.read() as conn:
            def count(sql: str, *params: Any) -> int:
                return conn.execute(sql, params).fetchone()[0]

            by_state = dict(
                conn.execute(
                    "SELECT state, COUNT(*) FROM documents GROUP BY state"
                ).fetchall()
            )
            return KBStats(
                course_count=count("SELECT COUNT(*) FROM courses"),
                doc_count=count("SELECT COUNT(*) FROM documents"),
                chunk_count=count("SELECT COUNT(*) FROM chunks"),
                ready_count=by_state.get(IngestState.READY.value, 0),
                pending_count=sum(
                    by_state.get(s.value, 0)
                    for s in (IngestState.PENDING, IngestState.PARSING,
                              IngestState.EMBEDDING)
                ),
                failed_count=by_state.get(IngestState.FAILED.value, 0),
            )

    def db_bytes(self) -> int:
        """库文件加上 WAL 的总大小。备份要连 `-wal` 一起考虑。"""
        total = 0
        for suffix in ("", "-wal", "-shm"):
            path = Path(str(self.db_path) + suffix)
            try:
                total += path.stat().st_size
            except OSError:
                pass
        return total

    # ── 教案：课程规划与逐周教案 ────────────────────────────────
    #
    # ★ **`_bump()` 一个都不许出现在这一节。**
    #   `version` 是**向量索引缓存**的失效依据（见 `version` 的说明）。
    #   教案的增删改**完全不影响**那份矩阵——老师改一次教案就重建 205MB 的
    #   矩阵毫无意义。风险是反的：照抄 `delete_document` 写 `delete_lesson`
    #   会把 `_bump()` 一起拖过来。`test_lesson_store.py` 有一条专门钉这个。

    @staticmethod
    def lesson_id_for(course_id: str, week: int) -> str:
        """教案 id 是**确定性**的：`{course_id}:W{week}`。

        照 `Chunk.chunk_id` 的先例（`{doc_id}:{ordinal}`）。确定性 id 让
        **重新生成同一周是幂等的**——教案 id 不变，页面上正打开的地址、
        已发的链接都不会失效。用随机 uuid 的话，重生成一次就多出一条孤儿。
        """
        return f"{course_id}:W{week}"

    @staticmethod
    def plan_id_for(course_id: str) -> str:
        """一门课**当前只有一份**课程规划，所以 id 也是确定性的。"""
        return f"{course_id}:plan"

    def save_course_plan(
        self, course_id: str, plan: CoursePlan, *, total_weeks: int = 16
    ) -> CoursePlan:
        plan_id = self.plan_id_for(course_id)
        now = utcnow()
        with self.write() as conn:
            conn.execute(
                "INSERT INTO course_plans (plan_id, course_id, total_weeks,"
                " payload_version, generated_json, edited_json, created_at, updated_at)"
                " VALUES (?,?,?,?,?,NULL,?,?)"
                " ON CONFLICT(plan_id) DO UPDATE SET"
                " total_weeks=excluded.total_weeks,"
                " payload_version=excluded.payload_version,"
                " generated_json=excluded.generated_json,"
                " edited_json=NULL, updated_at=excluded.updated_at",
                (plan_id, course_id, total_weeks, LESSON_PAYLOAD_VERSION,
                 plan.model_dump_json(), _iso(now), _iso(now)),
            )
        # ⚠️ **不 bump**——见本节开头的说明。
        return plan

    def get_course_plan(self, course_id: str) -> CoursePlan | None:
        """当前规划，**生效版本优先**（老师改过教学日历就用改过的那一版）。

        ⚠️ 返回的对象里 `lessons` / `coverage` 是**空的**——它们由
        `LessonStudio.get_course_plan()` 在读取时折出来。这里只管库里那一行。
        """
        with self.read() as conn:
            row = conn.execute(
                "SELECT * FROM course_plans WHERE plan_id = ?",
                (self.plan_id_for(course_id),),
            ).fetchone()
        if row is None:
            return None
        return _effective_plan_from_row(row)

    def course_schedule(self, course_id: str) -> dict[int, str]:
        """教学日历本身（`week -> 主题`）。没有规划就是空字典。

        ★ 单独开一个口子，是因为算「哪几周需要重新生成」只要日历，
        而 `get_course_plan()` 会顺带**折叠全部教案**——在
        `GET /lessons` 里用它等于把 16 份教案 JSON 解析两遍。
        """
        plan = self.get_course_plan(course_id)
        return dict(plan.schedule) if plan is not None else {}

    def update_course_plan(
        self, course_id: str, *,
        schedule: dict[int, str] | None = None,
        total_weeks: int | None = None,
        drop_lessons: bool = False,
    ) -> tuple[int, int, int, list[int]] | None:
        """老师改教学日历：改周数、改某些周的主题。

        返回 `(改完的周数, 删掉的教案周数, 删掉的任务条数, 删掉的周次列表)`；
        **没有规划时返回 `None`**（路由据此回 404）。

        ## 一个事务里做四件事

        1. 校验：改小之后，`week` 掉到新周数之外的教案**必须**先被处理
        2. （`drop_lessons=True` 时）删掉越界教案**和它们的任务**
        3. `schedule` 与现有日历**局部合并**
        4. 写 `edited_json` + `total_weeks` 列 + `updated_at`

        ⚠️ **`generated_json` 一个字节都不动**——老师改的那一版进 `edited_json`，
        模型原来排的那一版还在，可以对照。重新生成规划时
        （`save_course_plan` / `finish_course_plan_job`）本来就会把
        `edited_json` 置 `NULL` 并重写 `total_weeks`，所以
        "重生成会清掉日历改动"**不需要额外代码**。

        ## ★★ 为什么改小周数必须连越界教案一起删

        `coverage_from_lessons()` 是**纯折叠**（`edge/audit.py`），它
        **不看周数上限**——把所有传给它的教案都折进去。越界教案留着的话，
        第 13–16 周的知识点仍然进「已覆盖，禁止重复」清单，
        于是后面几周会去回避**没人教的内容**，而且**不报错**。

        ⚠️ `schedule` 是**局部合并**，不是整体替换。整体替换的话，
        一个只带了第 5 周的请求会把其余 15 周的主题**全部抹掉**——
        而调用方（以及写它的人）都会以为那是一次"改一周"的操作。

        ⚠️ 同 `delete_lesson` / `delete_course_plan`：**绝不能有 `_bump()`**。
        """
        with self.write() as conn:
            row = conn.execute(
                "SELECT * FROM course_plans WHERE plan_id = ?",
                (self.plan_id_for(course_id),),
            ).fetchone()
            if row is None:
                return None

            plan = _effective_plan_from_row(row)
            if plan is None:
                return None

            current_total = int(row["total_weeks"])
            new_total = current_total if total_weeks is None else int(total_weeks)

            # ── 越界教案：先问，再删 ──────────────────────────────
            #
            # ★★ 只有**调用方明确要求改小**时才走这一段。判据是
            #   `total_weeks is not None and 更小`，**不是**「有没有越界教案」。
            #
            #   ⚠️ 2026-10-03 在盒子上撞出来的：`验证课程` 是 `total_weeks=1`
            #   而教案在第 1、3、4 周（历史遗留）。按「有没有越界教案」判的话，
            #   **任何一次改主题的请求都会撞上这个闸门**——老师想改个错别字，
            #   回给他的是一句「改成 1 周之后，第 3、4 周的教案会掉到课表外面」，
            #   而他从头到尾没有动过周数。那条路是**死的**：唯一的出口是
            #   `drop_lessons=true`，也就是同意删掉他也许想要的教案；
            #   而页面上的确认框只在老师**自己**把周数改小时才弹，
            #   所以从页面上根本走不到那个出口。
            #
            #   「不缩小就别删、也别问」也正好是权限最小的那条：调用方没要求的
            #   删除，一行都不做。
            shrinking = total_weeks is not None and new_total < current_total
            gone_lessons = gone_jobs = 0
            dropped_weeks: list[int] = []
            if shrinking:
                beyond = [
                    r[0] for r in conn.execute(
                        "SELECT week FROM lessons WHERE course_id = ? AND week > ?"
                        " ORDER BY week",
                        (course_id, new_total),
                    ).fetchall()
                ]
                if beyond and not drop_lessons:
                    raise PlanEditConflict(beyond)
                if beyond:
                    gone_lessons = conn.execute(
                        "DELETE FROM lessons WHERE course_id = ? AND week > ?",
                        (course_id, new_total),
                    ).rowcount
                    gone_jobs = conn.execute(
                        "DELETE FROM lesson_jobs WHERE course_id = ? AND week > ?",
                        (course_id, new_total),
                    ).rowcount
                    dropped_weeks = beyond

            # ── 合并日历 ──────────────────────────────────────────
            merged = dict(plan.schedule)
            for week, topic in (schedule or {}).items():
                merged[int(week)] = topic
            # ★ 顺手把掉到新课表外面的主题**删掉**：日历的键数必须等于周数。
            #
            #   留着的话库里会出现「`schedule` 说 16 周、`total_weeks` 说 12 周」
            #   这种状态，而且**哪儿都不报错**——面板上的「教学周」会显示 16，
            #   任何 `for w in plan.schedule` 都会多跑 4 周。
            #   这就是"第二个真相来源"，本模块一路在防的东西。
            #
            #   ⚠️ 同样只在这一刻（**明确改小**）发生。不缩小却顺手裁剪的话，
            #   一次"改第 3 周主题"的请求会删掉若干周的主题——那些周不是
            #   调用方要动的，而且删了**不报错**。
            #
            #   ⚠️ 代价是"改小再改大"之后那几周要重新填主题。这个代价是
            #   **看得见**的（周次表上那几行是空的，生成按钮禁用并给了提示），
            #   而上面那种不一致是看不见的。
            if shrinking:
                merged = {w: t for w, t in merged.items() if w <= new_total}

            edited = plan.model_copy(update={
                "schedule": merged,
                # ⚠️ 库里那一行**只存规划本身**。把折算结果一起写进去就等于
                #    请回"第二个真相来源"（见 `contracts/lesson.py` 的
                #    `CoverageState`）。这里显式清空，而不是指望调用方传进来的
                #    `plan` 正好是干净的。
                "lessons": [],
                "coverage": None,
            })
            conn.execute(
                "UPDATE course_plans SET edited_json = ?, total_weeks = ?,"
                " updated_at = ? WHERE plan_id = ?",
                (edited.model_dump_json(), new_total, _iso(utcnow()),
                 self.plan_id_for(course_id)),
            )
        # `dropped_weeks` 是**这次真删掉的**周次。没缩小就是空——调用方据此
        # 决定要不要报"删了几周"，所以它绝不能是"所有越界周"（那些没被删）。
        return new_total, gone_lessons, gone_jobs, dropped_weeks

    def _edit_plan(
        self, course_id: str,
        mutate: Callable[[CoursePlan], tuple[CoursePlan | None, Any]],
    ) -> tuple[CoursePlan | None, Any] | None:
        """老师**直接改规划**的四条路（改目标 / 加目标 / 删目标 / 改权重）共用的那一笔事务。

        `mutate(plan)` 拿到的是**生效版本**（老师改过教学日历就用改过的那一版），
        返回 `(要写进去的计划 | None, 交给调用方的值)`：

        * 第一格是计划 → 写进 `edited_json`、更新时间戳，值原样交回；
        * 第一格是 `None` → **这一笔什么都不写**（"这次改不了，但也不是没有规划"，
          比如权重里夹了个不认识的 `item_id`），值照样交回来。

        `_edit_plan` 自己返回 `None` **只有一种含义**：这一行读不出来
        （没生成过规划，或 `generated_json`/`edited_json` 都坏了）——路由据此回 404。
        ★ 这两种 `None` 一定要分清：分不清就会把"权重里有个野 id"
          报成"你没有规划"，老师会去找一个他明明看得见的计划。

        ## 为什么要共用一个外壳

        这十步里有两步必须**一字不差**：`_effective_plan_from_row`（生效版本优先）
        和 `model_copy` 里把 `lessons`/`coverage` 清空（那是读取期折出来的，
        写进去就是请回"第二个真相来源"）。抄四份就是四个漂移点，
        而漂移的后果是**页面不报错、数据悄悄不对**。

        ## 三条纪律，四个调用方一起继承

        1. **不 `_bump()`**（见本节开头那段：教案的增删改和向量索引无关）；
        2. **不碰 `generated_json`**（模型原来那版留着对照）；
        3. **不写 `total_weeks`**（那是日历的事，见 `update_course_plan`）。

        ⚠️ `mutate` 里抛异常 = 整笔回滚（`write()` 会 ROLLBACK），
          所以乐观锁那种"发现不对就别写"直接往外抛就好。
        ⚠️ 四个 `mutate` 都必须是**纯函数**（只读 `plan`、只返回新计划），
          不许在里头再开事务、再碰 `conn`——外面的写锁已经拿住了。
        """
        with self.write() as conn:
            row = conn.execute(
                "SELECT * FROM course_plans WHERE plan_id = ?",
                (self.plan_id_for(course_id),),
            ).fetchone()
            if row is None:
                return None

            plan = _effective_plan_from_row(row)
            if plan is None:
                return None

            edited, payload = mutate(plan)
            if edited is None:
                return None, payload

            # ★ 这两格**在这里统一清掉**，不在四个 mutator 里各清一次。
            #   `lessons` / `coverage` 是**读取时折出来的**（见 `get_course_plan`
            #   的说明），库里那一行只该存规划本身。放在这里，四个调用方
            #   就**不可能**漏——而漏了不会报错，只会让库里多一份会过期的副本。
            edited = edited.model_copy(update={"lessons": [], "coverage": None})

            # ★ 只写 `edited_json` 与 `updated_at`。**不动 `generated_json`、
            #   不动 `total_weeks`**——见 docstring 里的三条纪律。
            conn.execute(
                "UPDATE course_plans SET edited_json = ?, updated_at = ?"
                " WHERE plan_id = ?",
                (edited.model_dump_json(), _iso(utcnow()),
                 self.plan_id_for(course_id)),
            )
        return edited, payload

    def update_course_plan_outcome(
        self, course_id: str, outcome_id: str, *,
        statement: str, verb_level: VerbLevel,
        base_statement: str | None = None,
    ) -> tuple[LearningOutcome, AlignmentReport] | None:
        """改一条学习目标的措辞与认知层级，**并重算对齐审计**。

        返回 `(改后的目标, 重算后的审计)`；**没有规划、或没有这个
        `outcome_id` 时返回 `None`**（路由据此回 404）。

        ## ★★ 为什么不搭 `update_course_plan` 的车

        1. `update_course_plan` 的参数是 `schedule`/`total_weeks`，目标是**正交**的。
        2. 更要紧的是：它那个 `model_copy` 把 `alignment` **原样带过去**
           （见它自己的注释）。在那里改目标就会把一份**按旧措辞算出来的审计**
           存进去——页面上显示"这条目标不可考"，而库里那条已经改好了，
           而且**哪儿都不报错**。这正是本次要修的病，不能在新代码里再犯一次。
        3. 日历的合并/缩小裁剪逻辑很密，不该加一条无关分支。
        4. 改目标**不该**声称"有周需要重新生成"，也不该卷进 `drop_lessons`
           的冲突处理——那是日历的事。

        ## 一个事务里做三件事

        1. 定位：没有规划 / 没有这个 id → `None`；`base_statement` 不符 → 抛 `stale`
        2. 换掉那一条（**`outcome_id` 与其余目标的顺序一个都不动**）
        3. `audit_alignment` 重算 → 连同新目标写进 `edited_json`

        ⚠️ **`outcome_id` 绝对不能按位置重推。** `AssessmentItem.covers_outcome_ids`
        和 `CoverageState.covered_outcome_ids` 都按 id 指着目标——
        重推一次 id，全部覆盖关系当场失效，而且**不报错**（审计只会说
        "有考核项挂在不存在的目标上"，那听起来像模型的错）。

        ⚠️ 同 `update_course_plan`：**`generated_json` 一个字节都不动**
        （模型原来那版留着对照）、**不写 `total_weeks`**（改的是目标不是周数）、
        **绝不能有 `_bump()`**。这三条由 `_edit_plan` 统一保证。
        """

        def _mutate(plan: CoursePlan) -> tuple[CoursePlan | None, Any]:
            target = next(
                (o for o in plan.outcomes if o.outcome_id == outcome_id), None,
            )
            if target is None:
                # 页面是旧的（这个 id 已经不在计划里了）→ 路由 404。
                return None, None

            # ── 乐观锁：预览到确认之间，计划被别人改过 ──────────────
            #
            # 判据是**现在库里那一句**，不是预览响应里的那一句。
            # 不带 `base_statement` 就不查——裸调接口的场合由它自己负责，
            # 而页面上那条路永远会带上。
            if base_statement is not None and target.statement != base_statement:
                # ★ 直接抛：`_edit_plan` 的 `write()` 会 ROLLBACK，整笔不落库。
                raise CloudCallError(
                    "stale",
                    "这条学习目标在你确认之前被改过了（现在是"
                    f"「{target.statement}」）。请刷新页面重新改写，"
                    "否则会把别人的改动覆盖掉。",
                )

            # ★ `measurable` **由 `verb_level` 推**，不采信任何传进来的值
            #   （同 `_assemble_plan`）。调用方就算传了个 `measurable=True`
            #   配 `understand`，推出来的也是 False。
            updated = with_derived_measurability(target.model_copy(update={
                "statement": statement,
                "verb_level": verb_level,
            }))
            outcomes = [
                updated if o.outcome_id == outcome_id else o
                for o in plan.outcomes
            ]
            # ★ 审计**必须跟着重算**：`plan.alignment` 记的是旧措辞下的结论。
            #   不重算的话，老师把「理解词法分析」改成「能分析词法分析」保存后，
            #   面板上那条"这个说法没法直接出题考"仍然挂着——他会以为没生效。
            alignment = audit_alignment(outcomes, plan.assessments)

            return plan.model_copy(update={
                "outcomes": outcomes,
                "alignment": alignment,
            }), (updated, alignment)

        result = self._edit_plan(course_id, _mutate)
        if result is None:
            return None
        return result[1]

    def add_course_plan_outcome(
        self, course_id: str, *, statement: str, verb_level: VerbLevel,
    ) -> tuple[LearningOutcome, AlignmentReport] | None:
        """往计划里**加一条**学习目标，并重算对齐审计。

        返回 `(新目标, 重算后的审计)`；没有规划时返回 `None`（路由 404）。

        ## 新编号怎么定：`max(编号) + 1`，**不是 `len + 1`**

        ★ 这是这个方法里唯一一个会**悄悄写坏数据**的地方。
        `O-1, O-2, O-3` 里删掉 `O-2`，剩两条 → `len + 1 = 3` →
        新目标也叫 `O-3`，和现存的那条**撞号**。而
        `AssessmentItem.covers_outcome_ids` 是按 id 指着目标的：
        一条考核项从此同时"覆盖"两个目标，审计按 id 查表只能查到后一个，
        于是那条考核项看着像覆盖了、实际指向别处——**不报错**。

        ★ 光看计划里现存的 id 还不够：`O-1, O-2` 删掉 `O-2` 之后
        `max + 1` 又给出 `O-2`，而**教案里那份历史拷贝还指着这个号**，
        新目标会被当成"已经讲过"。所以这里从教案折一个下界传给
        `_next_outcome_id`（细节在它的 docstring 里）。**编号只增不减。**

        ## 新目标**排在最后**，其余一个不动

        追加而不是插入：`outcome_id` 与列表顺序都别动（同
        `update_course_plan_outcome` 的理由）。

        ⚠️ **允许加一条"不可测量"的目标**（`verb_level` 低于 `apply`）。
        和改写那条路**故意不同**：提交改写时动词必须 ≥ `apply`（422），
        因为那条路的契约就是"模型被要求写出一个能考的句子却没做到"。
        而这里是老师自己新加的一条，他可能是先占个位、回头再改说法——
        拦他的话，页面上没有任何地方能让他先把它加进去。
        提醒交给那一行的橙色标签（`measurable=false`），不拦。
        """

        # ★ 下界从**教案**折出来（生效版本优先），不是从计划。
        #   为什么：删掉的目标在计划里没了，但在已生成教案的那份 `outcomes`
        #   拷贝里还在，而 `coverage_from_lessons` 会把它折进覆盖集合。
        #   新目标捡了那个号 → 它看起来"已经讲过" → 排不进任何一周。
        #   ⚠️ 这一读在写事务**外面**：并发生成的新教案用的都是当前计划里的
        #   号（≤ max(计划 id)），不会抬高下界；而"重新生成整份计划"这条
        #   真正会重排编号的路，被路由层的在飞检查挡在门外了。
        floor = max_outcome_number(
            o.outcome_id
            for lesson in self.effective_lessons(course_id)
            for o in lesson.outcomes
        )

        def _mutate(plan: CoursePlan) -> tuple[CoursePlan | None, Any]:
            new = with_derived_measurability(LearningOutcome(
                outcome_id=_next_outcome_id(plan, floor),
                statement=statement,
                verb_level=verb_level,
            ))
            outcomes = [*plan.outcomes, new]
            # ★ 加目标会改变"哪些目标没人考"（新那条一定没人考），
            #   所以审计**必须**重算——否则页面上那份还是加之前的结论。
            alignment = audit_alignment(outcomes, plan.assessments)
            return plan.model_copy(update={
                "outcomes": outcomes,
                "alignment": alignment,
            }), (new, alignment)

        result = self._edit_plan(course_id, _mutate)
        if result is None:
            return None
        return result[1]

    def delete_course_plan_outcome(
        self, course_id: str, outcome_id: str,
    ) -> tuple[AlignmentReport, list[str]] | None:
        """删掉一条学习目标，并重算对齐审计。

        返回 `(重算后的审计, 被挂空的考核项 item_id 列表)`；
        没有规划、或没有这个 `outcome_id` 时返回 `None`（路由 404）。

        ## ★ 为什么**不**顺手清理 `covers_outcome_ids`

        删掉 `O-2` 之后，原本覆盖它的考核项会指着一条不存在的目标。
        直觉做法是"把 `O-2` 从那几条考核的 `covers_outcome_ids` 里摘掉"，
        但**不能这么做**：

        1. **页面上没有任何地方能编辑 `covers_outcome_ids`**（考核项只能改权重）。
           要求"先把引用清干净再删目标"= 老师**永远删不掉**这条目标。
        2. `assessment_orphan` 本来就是审计里的一类正式缺口
           （`edge/audit.py` 的 detail：「挂在了一个已经不存在的学习目标上
           ——它实际上没在考任何东西」）。**系统已经会为此报警**，
           悄悄摘掉引用反而把一条真问题抹平了。
        3. 摘引用是**背着老师改他没让改的东西**——他要删的是一条目标，
           不是"顺便改两句考核说明"。

        所以：**允许删、引用原样留着、把受影响的考核项报出来**
        （第二个返回值），由路由/页面点名。★ 点名这一步不能省：
        唯一会报警的那个面板目前是**关着的**。

        ⚠️ 已经生成的教案里那份 `LessonPlan.outcomes` 拷贝**不受影响**
        （它们记的是当时讲过什么，那是历史）。详见计划里 §2.5 那条——
        残留会被提示词那一处的交集挡掉，这里不动 `generated_json`。
        """

        def _mutate(plan: CoursePlan) -> tuple[CoursePlan | None, Any]:
            if not any(o.outcome_id == outcome_id for o in plan.outcomes):
                # 页面是旧的（这条目标已经被删过了）→ 路由 404。
                return None, None

            outcomes = [o for o in plan.outcomes if o.outcome_id != outcome_id]
            alignment = audit_alignment(outcomes, plan.assessments)
            # ★ 用**删完之后**的计划去数：受影响的正是"引用了这个 id"的那些。
            #   注意 `covers_outcome_ids` 里可能有重复或别的野 id，
            #   所以判据是"含这个 id"，不是"等于这个 id"。
            orphaned = [
                a.item_id for a in plan.assessments
                if outcome_id in a.covers_outcome_ids
            ]
            return plan.model_copy(update={
                "outcomes": outcomes,
                "alignment": alignment,
            }), (alignment, orphaned)

        result = self._edit_plan(course_id, _mutate)
        if result is None:
            return None
        return result[1]

    def update_course_plan_weights(
        self, course_id: str, weights: dict[str, float],
    ) -> tuple[list[AssessmentItem], float, AlignmentReport | None, list[str]] | None:
        """改一个或多个考核项的权重，**整体一次写入**。

        `weights` 只放**要改的那些**：`{"A-2": 0.3}`。返回
        `(改完的考核项, 合计, 审计, 不认识的 item_id 列表)`；
        没有规划时返回 `None`（路由 404）。

        ## 两个"故意不做"

        1. ★ **不做"和必须等于 1"的校验，也不归一化。** 老师填多少就是多少
           （用户明确的口径：只提醒、不拦）。理由：真实的考核方案里权重
           常常凑不满 100（比如实验分单列、不在试卷里），系统凭什么替他改数？
           `0.9` 存进去就是 `0.9`，页面上显示合计 90% 并提醒一句。
        2. ★ **不重算审计。** `edge/audit.py` 全文没读过 `weight`
           （只读 `covers_outcome_ids` / `level` / `verb_level`），
           权重改动动不了任何一个缺口或分数。重算一次只会写进去一份
           **内容相同**的新审计——那是纯粹的噪声，还会让"审计什么时候会变"
           这件事变得更难讲清。**这是和上面两个方法唯一的差别。**

        ## 不认识的 `item_id`：一个字节都不写，原样报回

        页面可能是旧的，或者计划在这期间被重生成过（`item_id` 会重排）。
        这时**整笔拒绝**并报出是哪几个：部分写入会让老师以为"改成功了"，
        而其中一半的值还停在旧数上。
        ★ 这条也是权重的**乐观锁**——不需要再引入一份 base 快照。

        ⚠️ 返回值第四格非空 ⟺ **没写库**，前三格是**改动前**的样子
        （第三格那种情况下可能是 `None`——老计划压根没算过审计。
        反正路由会把它翻成 422，用不到这一格）。
        """

        def _mutate(plan: CoursePlan) -> tuple[CoursePlan | None, Any]:
            known = {a.item_id for a in plan.assessments}
            unknown = sorted(i for i in weights if i not in known)
            if unknown:
                # (None, …) = 这一笔什么都不写，但把"为什么"交回去。
                return None, (plan.assessments, _weights_total(plan.assessments),
                              plan.alignment, unknown)

            items = [
                a.model_copy(update={"weight": weights[a.item_id]})
                if a.item_id in weights else a
                for a in plan.assessments
            ]
            # ★ 审计**不重算**——见 docstring「两个故意不做」第 2 条。
            #   连 `alignment` 都不进 `model_copy`，让它原样带过去。
            return plan.model_copy(update={
                "assessments": items,
            }), (items, _weights_total(items), plan.alignment, [])

        result = self._edit_plan(course_id, _mutate)
        if result is None:
            return None
        return result[1]

    def get_course_plan_row(self, course_id: str) -> sqlite3.Row | None:
        """原始行。`total_weeks` 不在 `CoursePlan` 上，服务层要读它。"""
        with self.read() as conn:
            return conn.execute(
                "SELECT * FROM course_plans WHERE plan_id = ?",
                (self.plan_id_for(course_id),),
            ).fetchone()

    def delete_course_plan(self, course_id: str) -> tuple[bool, int, int]:
        """删掉整门课规划，**连同它的逐周教案与任务记录**，一个事务。

        返回 `(删掉规划了吗, 删掉的教案周数, 删掉的任务条数)`。

        ★★ 为什么**必须**连教案一起删，而不是留一个"只删规划"的选项：

        `outcome_id`（`O-1`/`O-2`…）是**按位置分配**的，重生成规划时会重排。
        如果旧教案留着，`coverage_from_lessons` 折出来的 `covered_outcome_ids`
        就指向**新规划里已经不存在的编号**，而这个集合会被原样渲染进
        逐周提示词的「已覆盖，禁止重复」清单（见 `edge/lesson.py` 的调用点）——
        模型于是被告知「已经讲过 O-3」，而新规划里没有 O-3。
        **不报错，只是每周的提示词都带着一段假信息。**

        留一个 `with_lessons=False` 的口子就等于允许进入那个状态，
        所以这里不提供。删规划 = 这门课的授课计划工作全部作废，
        代价由**调用方在删之前**讲清楚（路由层会报出会删掉几周教案）。

        ⚠️ 任务记录一起删：它们的 `week`/`error` 说的都是**即将不存在的教案**。
        留着的话，老师刚清空一门课，周次表上却还挂着一排「已失败」的标签。

        ⚠️ 同 `delete_lesson`：**绝不能有 `_bump()`**。教案与规划都不进检索索引，
        bump 一次会让老师白等一次 205MB 的矩阵重建。
        """
        with self.write() as conn:
            jobs = conn.execute(
                "DELETE FROM lesson_jobs WHERE course_id = ?", (course_id,)
            ).rowcount
            lessons = conn.execute(
                "DELETE FROM lessons WHERE course_id = ?", (course_id,)
            ).rowcount
            plan = conn.execute(
                "DELETE FROM course_plans WHERE course_id = ?", (course_id,)
            ).rowcount
        return plan > 0, lessons, jobs

    def save_lesson(
        self, course_id: str, week: int, plan: LessonPlan, *,
        plan_id: str | None = None, source_topic: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> None:
        """写入一份**新生成**的教案。**已有行会被整份替换。**

        ⚠️ `edited_json` 会一起被清成 `NULL`——**这是故意的**：
        新生成的内容和上一版完全不同，旧的编辑记录挂在它上面只会算错修改率。
        清成 NULL 的正确含义是"老师还没看过**这一版**"。

        `source_topic` 是**生成这一周时教学日历上写的主题**，用来事后判断
        "这一周过没过期"（见 `LessonRecord.source_topic`）。
        ⚠️ 它**只在生成路径上写**：`edit_lesson` 一个字都不碰它——
        老师改内容不代表改了主题，两边混起来会让"改过内容"的周
        被误判成"主题没变"或反之。

        `conn` 参数用于让 `finish_lesson_job()` 把它并进同一个事务。
        """
        now = utcnow()
        payload = plan.model_dump_json()
        sql = (
            "INSERT INTO lessons (lesson_id, course_id, plan_id, week,"
            " payload_version, generated_json, edited_json, source_topic,"
            " created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,NULL,?,?,?)"
            " ON CONFLICT(lesson_id) DO UPDATE SET"
            " plan_id=excluded.plan_id, payload_version=excluded.payload_version,"
            " generated_json=excluded.generated_json, edited_json=NULL,"
            " source_topic=excluded.source_topic,"
            " updated_at=excluded.updated_at"
        )
        params = (self.lesson_id_for(course_id, week), course_id, plan_id, week,
                  LESSON_PAYLOAD_VERSION, payload, source_topic,
                  _iso(now), _iso(now))
        if conn is not None:
            conn.execute(sql, params)
            return
        with self.write() as owned:
            owned.execute(sql, params)

    def edit_lesson(self, course_id: str, week: int, plan: LessonPlan) -> bool:
        """记录老师改过的那一版。**只写 `edited_json`，不动 `generated_json`。**

        ★ `generated_json` 必须原样留着——"人工修改率"是**生成的**和**改后的**
        比出来的，把生成的覆盖掉，这个指标就永久失真了。

        ⚠️ **也不动 `source_topic`**：它说的是"这一周是按哪个主题**生成**的"，
        老师改内容不改主题，`UPDATE` 里带上它就等于把这条记录抹了。
        """
        with self.write() as conn:
            cur = conn.execute(
                "UPDATE lessons SET edited_json = ?, updated_at = ?"
                " WHERE lesson_id = ?",
                (plan.model_dump_json(), _iso(utcnow()),
                 self.lesson_id_for(course_id, week)),
            )
            return cur.rowcount > 0

    def delete_lesson(self, course_id: str, week: int) -> bool:
        """删掉一周。

        ★ **这里绝不能有 `_bump()`**（见本节开头）。
        删完之后覆盖折算会**自然**少掉这一周的知识点——那正是
        "折算而不是增量回写"的意义所在（见 `edge/audit.py`）。
        """
        with self.write() as conn:
            cur = conn.execute(
                "DELETE FROM lessons WHERE lesson_id = ?",
                (self.lesson_id_for(course_id, week),),
            )
            return cur.rowcount > 0

    def lesson_records(self, course_id: str) -> list[LessonRecord]:
        """一门课的全部教案记录（**含两版**），按周次排序。

        坏行**跳过并计数**，不抛异常——同 `_state_of` 的纪律：一条坏行
        不该让整个页面 500，那样老师连别的周都看不到。
        """
        with self.read() as conn:
            rows = conn.execute(
                "SELECT * FROM lessons WHERE course_id = ? ORDER BY week",
                (course_id,),
            ).fetchall()
        out: list[LessonRecord] = []
        for row in rows:
            record, _ = _lesson_record_from_row(row)
            if record is not None:
                out.append(record)
        return out

    def get_lesson_record(self, course_id: str, week: int) -> LessonRecord | None:
        with self.read() as conn:
            row = conn.execute(
                "SELECT * FROM lessons WHERE lesson_id = ?",
                (self.lesson_id_for(course_id, week),),
            ).fetchone()
        if row is None:
            return None
        record, _ = _lesson_record_from_row(row)
        return record

    def effective_lessons(self, course_id: str) -> list[LessonPlan]:
        """**生效版本**的教案列表——覆盖折算与提示词都用它。

        用 `edited` 优先于 `generated`：老师改了内容之后，
        "已经讲过什么"必须以**老师认可的那一版**为准。
        """
        return [r.effective for r in self.lesson_records(course_id)]

    def unreadable_lesson_rows(self) -> list[tuple[str, str]]:
        """读不出来的教案/规划行，`(id, 原因)`。

        ★ 必须**报出来**而不是悄悄跳过：老师会看到"第 5 周不见了"，
        而没有任何地方说明为什么。有一个能显示的数字，排查才有起点。
        """
        problems: list[tuple[str, str]] = []
        with self.read() as conn:
            lesson_rows = conn.execute("SELECT * FROM lessons").fetchall()
            plan_rows = conn.execute("SELECT * FROM course_plans").fetchall()
        for row in lesson_rows:
            _, why = _lesson_record_from_row(row)
            if why:
                problems.append((row["lesson_id"], why))
        for row in plan_rows:
            _, why = _decode_payload(row, CoursePlan)
            if why:
                problems.append((row["plan_id"], why))
            # ★ 老师改过的日历（`edited_json`）坏了也要报。不报的话
            #   `_effective_plan_from_row` 会**安静地退回生成版**——
            #   老师会发现自己的教学日历改动凭空消失，而哪儿都没有线索。
            raw_edited = _row_get(row, "edited_json")
            if raw_edited is not None:
                try:
                    CoursePlan.model_validate_json(raw_edited)
                except ValidationError as exc:
                    problems.append((
                        row["plan_id"],
                        f"改过的规划解析失败（已退回生成版）："
                        f"{exc.error_count()} 处校验错误",
                    ))
        return problems

    # ── 教案任务队列（★ 数据库就是队列）──────────────────────────
    #
    # 沿用 `claim_next_pending()` 立下的全部纪律：没有内存队列、
    # `attempts` 在**认领时** +1、启动时对账把卡住的行退回 pending。

    def enqueue_lesson_jobs(
        self, course_id: str, weeks: Sequence[int], *,
        plan_id: str | None = None, kind: str = "lesson",
    ) -> list[str]:
        """把若干周**一次**排进队列。**全成或全不成。**

        ★★ 这里**故意不照抄** `web/backend/kb.py` 的批量上传——那里逐个报告成败、
        允许部分成功，注释写着「五份里坏了一份，不该把另外四份一起退掉」。
        **教案批量要的恰恰相反**：半途而入的批量会产生一门
        「第 1–7 周有、第 8–16 周永远没有」的课程，而且**哪儿都不报错**。
        老师只会觉得"生成到一半停了"，却没有任何错误可看。

        重复入队是**无害的**：`uq_lesson_jobs_inflight` 那个部分唯一索引
        让"已经在排队的周"被 `INSERT OR IGNORE` 忽略，而不是报错——
        老师连点两次「生成整门课」不该炸。
        """
        if not weeks:
            return []
        now = _iso(utcnow())
        rows = [
            (uuid.uuid4().hex[:12], course_id, plan_id, int(w), kind,
             JobState.PENDING.value, 0, now, now)
            for w in weeks
        ]
        job_ids: list[str] = []
        with self.write() as conn:
            for row in rows:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO lesson_jobs (job_id, course_id, plan_id,"
                    " week, kind, state, attempts, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?)",
                    row,
                )
                # rowcount == 0 表示这一周已经在排队（部分唯一索引挡下了）
                if cur.rowcount:
                    job_ids.append(row[0])
        return job_ids

    def claim_next_lesson_job(self) -> LessonJob | None:
        """取一条待办任务并推进到 `running`。

        ★★ **顺序必须在认领查询里保证，不能指望入队顺序。**
        批量入队时 N 行共用同一个 `_iso(utcnow())`，`ORDER BY created_at`
        在 SQLite 下**对并列项没有顺序保证**。所以用 `rowid`
        （`INTEGER PRIMARY KEY AUTOINCREMENT` 的单调递增）。

        ★★ 而且要有**同课程周次守卫**：第 5 周的提示词必须在第 4 周的教案
        提交**之后**才能拼——否则第 5 周看不到第 4 周讲了什么，
        "16 周不重复"当场失效。

        这个守卫能和状态流转放在**同一个 `BEGIN IMMEDIATE` 事务**里，
        前提是第 N 周的教案行与任务状态**同事务提交**——
        即 `finish_lesson_job()` 必须一个 `write()` 做完两件事。
        """
        with self.write() as conn:
            row = conn.execute(
                "SELECT * FROM lesson_jobs AS j"
                " WHERE j.state = 'pending'"
                # 同课程有更早的周还没跑完 → 这一周先等着
                "   AND NOT EXISTS (SELECT 1 FROM lesson_jobs AS p"
                "                    WHERE p.course_id = j.course_id"
                "                      AND p.kind = j.kind"
                "                      AND p.state IN ('pending','running')"
                "                      AND p.week < j.week)"
                " ORDER BY j.rowid ASC LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            # ⚠️ attempts 在**认领时**就 +1——进程被 SIGKILL 时
            #    失败分支根本没机会跑，attempts 永远是 0 就成了死循环。
            conn.execute(
                "UPDATE lesson_jobs SET state = 'running', attempts = attempts + 1,"
                " updated_at = ? WHERE job_id = ?",
                (_iso(utcnow()), row["job_id"]),
            )
            row = conn.execute(
                "SELECT * FROM lesson_jobs WHERE job_id = ?", (row["job_id"],)
            ).fetchone()
        return _job_from_row(row)

    def finish_lesson_job(
        self, job_id: str, plan: LessonPlan, *,
        redaction: RedactionReport | None = None,
        source_topic: str | None = None,
    ) -> None:
        """**一个事务里**做两件事：写教案行 + 把任务标成功。

        ★★ 两件事必须原子。分开做的话，崩在中间会留下
        「第 4 周的任务是 succeeded、但教案行不存在」——
        而第 5 周的守卫只看任务状态（`pending`/`running`），于是第 5 周
        会被放行，**在完全看不到第 4 周的情况下**生成。那正是这个守卫
        本来要防的事。纪律同 `replace_chunks` 的「三件事必须原子」。

        `source_topic` 由 worker 传进来（它拼提示词时手上就有），
        与教案行**同一个事务**落库——分开写的话会出现
        "教案是新的、主题记录是空的"，那一周此后**永远判不出过期**。
        """
        row = self.get_lesson_job_row(job_id)
        if row is None:
            raise KeyError(f"没有这条任务：{job_id}")
        with self.write() as conn:
            self.save_lesson(row["course_id"], row["week"], plan,
                             plan_id=row["plan_id"], source_topic=source_topic,
                             conn=conn)
            conn.execute(
                "UPDATE lesson_jobs SET state = 'succeeded', error = NULL,"
                " redaction_json = ?, updated_at = ? WHERE job_id = ?",
                (_iso_redaction(redaction), _iso(utcnow()), job_id),
            )

    def finish_course_plan_job(
        self, job_id: str, plan: CoursePlan, *, total_weeks: int = 16,
        redaction: RedactionReport | None = None,
    ) -> None:
        """同 `finish_lesson_job`：写规划 + 标成功，**一个事务**。"""
        row = self.get_lesson_job_row(job_id)
        if row is None:
            raise KeyError(f"没有这条任务：{job_id}")
        with self.write() as conn:
            plan_id = self.plan_id_for(row["course_id"])
            now = utcnow()
            conn.execute(
                "INSERT INTO course_plans (plan_id, course_id, total_weeks,"
                " payload_version, generated_json, edited_json, created_at, updated_at)"
                " VALUES (?,?,?,?,?,NULL,?,?)"
                " ON CONFLICT(plan_id) DO UPDATE SET"
                " total_weeks=excluded.total_weeks,"
                " payload_version=excluded.payload_version,"
                " generated_json=excluded.generated_json,"
                " edited_json=NULL, updated_at=excluded.updated_at",
                (plan_id, row["course_id"], total_weeks, LESSON_PAYLOAD_VERSION,
                 plan.model_dump_json(), _iso(now), _iso(now)),
            )
            conn.execute(
                "UPDATE lesson_jobs SET state = 'succeeded', error = NULL,"
                " redaction_json = ?, updated_at = ? WHERE job_id = ?",
                (_iso_redaction(redaction), _iso(now), job_id),
            )

    def fail_lesson_job(
        self, job_id: str, error: str, *,
        redaction: RedactionReport | None = None,
    ) -> None:
        """标**永久**失败。**不构造任何教案对象**——见 `edge/lesson.py` 的拒答纪律。"""
        with self.write() as conn:
            conn.execute(
                "UPDATE lesson_jobs SET state = 'failed', error = ?,"
                " redaction_json = ?, updated_at = ? WHERE job_id = ?",
                (error, _iso_redaction(redaction), _iso(utcnow()), job_id),
            )

    def requeue_lesson_job(self, job_id: str, error: str) -> None:
        """**可恢复**的失败：退回 `pending`，等下一次认领。

        为什么要有这个方法，而不是直接复用 `fail_lesson_job`：
        两种失败的处置是反的。网关没起来、预算被推理烧光，这些**等一会儿
        或者下一次就好了**；判成永久失败的话，老师得手动把 16 周重新点一遍，
        而其中大部分本来是能成的。

        ⚠️ **不重置 `attempts`**。认领时会再 +1，所以退回来 N 次之后
        自然会撞上 `MAX_ATTEMPTS` 而被 `fail_lesson_job` 判死——
        这正是要的：不重置才有上限，重置了就成死循环。

        ⚠️ 退回 `pending` 之后**仍然受周次守卫约束**（`state='pending'` 在
        守卫的 `IN ('pending','running')` 里），所以第 4 周重试期间第 5 周
        照样等着——这是对的，第 4 周最终会成或者最终会死，两条路都能往前走。
        """
        with self.write() as conn:
            conn.execute(
                "UPDATE lesson_jobs SET state = 'pending', error = ?, updated_at = ?"
                " WHERE job_id = ?",
                (error, _iso(utcnow()), job_id),
            )

    def get_lesson_job_row(self, job_id: str) -> sqlite3.Row | None:
        with self.read() as conn:
            return conn.execute(
                "SELECT * FROM lesson_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()

    def get_lesson_job(self, job_id: str) -> LessonJob | None:
        row = self.get_lesson_job_row(job_id)
        return _job_from_row(row) if row else None

    def list_lesson_jobs(self, course_id: str | None = None) -> list[LessonJob]:
        with self.read() as conn:
            if course_id:
                rows = conn.execute(
                    "SELECT * FROM lesson_jobs WHERE course_id = ?"
                    " ORDER BY week, rowid", (course_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM lesson_jobs ORDER BY rowid"
                ).fetchall()
        return [_job_from_row(r) for r in rows]

    def count_pending_lesson_jobs(self, course_id: str | None = None) -> int:
        """还没跑完的任务数。**背压与前端进度都用它**，同 `count_outstanding`。"""
        sql = "SELECT COUNT(*) FROM lesson_jobs WHERE state IN ('pending','running')"
        params: tuple[Any, ...] = ()
        if course_id:
            sql += " AND course_id = ?"
            params = (course_id,)
        with self.read() as conn:
            return conn.execute(sql, params).fetchone()[0]

    def reconcile_lesson_jobs(self) -> int:
        """启动对账：把卡在 `running` 的任务退回 `pending`。

        和 `reconcile_startup` 同理——进程被 kill 时正跑到一半的任务
        没有任何人会来推进它，不接上流水线就会永久停在那儿。

        ⚠️ 这里**只回退状态，不加 attempts**：认领时已经加过了。
        否则一次重启就能把 attempts 顶到上限，任务再也跑不起来。
        """
        with self.write() as conn:
            cur = conn.execute(
                "UPDATE lesson_jobs SET state = 'pending', updated_at = ?"
                " WHERE state = 'running'",
                (_iso(utcnow()),),
            )
            return cur.rowcount


# ── 行 → 模型 ───────────────────────────────────────────────────────


    # ── 学生与四维记录（v4）─────────────────────────────────────

    def upsert_student(self, profile: StudentProfile) -> None:
        """新增或更新一个学生。**只动名册，不动任何记录。**"""
        now = _iso(utcnow())
        with self.write() as conn:
            conn.execute(
                "INSERT INTO students (student_id, name, class_name, major,"
                " enrolled_year, created_at, updated_at) VALUES (?,?,?,?,?,?,?)"
                " ON CONFLICT(student_id) DO UPDATE SET"
                " name=excluded.name, class_name=excluded.class_name,"
                " major=excluded.major, enrolled_year=excluded.enrolled_year,"
                # created_at 故意不更新：它是「这个学生什么时候进的名册」，
                # 改个班级不该把它抹掉。
                " updated_at=excluded.updated_at",
                (profile.student_id, profile.name, profile.class_name,
                 profile.major, profile.enrolled_year, now, now),
            )

    def get_student(self, student_id: str) -> StudentProfile | None:
        with self.read() as conn:
            row = conn.execute(
                "SELECT * FROM students WHERE student_id = ?", (student_id,)
            ).fetchone()
        return _student_from_row(row) if row is not None else None

    def list_students(
        self, *, class_name: str | None = None, query: str | None = None
    ) -> list[StudentProfile]:
        sql = "SELECT * FROM students"
        where: list[str] = []
        params: list[Any] = []
        if class_name:
            where.append("class_name = ?")
            params.append(class_name)
        if query:
            # ⚠️ 转义 `%` `_`：不转的话老师搜「张_」会命中「张三」——
            #    一个搜索框里的小意外，但会让「为什么搜出来是他」说不清。
            like = f"%{_escape_like(query)}%"
            where.append("(student_id LIKE ? ESCAPE '\\' OR name LIKE ? ESCAPE '\\')")
            params += [like, like]
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY COALESCE(class_name, ''), student_id"
        with self.read() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_student_from_row(r) for r in rows]

    def list_classes(self) -> list[str]:
        """名册里出现过的班级。前端那个筛选下拉框要用，且它必须来自**数据**
        而不是写死的常量——老师建了新课就多一个班。"""
        with self.read() as conn:
            rows = conn.execute(
                "SELECT DISTINCT class_name FROM students"
                " WHERE class_name IS NOT NULL AND class_name <> ''"
                " ORDER BY class_name"
            ).fetchall()
        return [r["class_name"] for r in rows]

    def count_records(self, student_id: str, *, term: Term | None = None) -> int:
        sql = "SELECT COUNT(*) FROM student_records WHERE student_id = ?"
        params: list[Any] = [student_id]
        if term is not None:
            sql += " AND term_year = ? AND term_half = ?"
            params += [term.year, term.half]
        with self.read() as conn:
            return conn.execute(sql, params).fetchone()[0]

    def academic_keys(self, term: Term | None = None) -> set[tuple[str, str]]:
        """`(学号, 课程)` 的集合，只有学科成绩。

        ★ 导入判「重复」用：同一学期同一门课已经有成绩的行，不该被第二批
        悄无声息地再来一条（那会让学生多一条成绩、把均分拉偏）。

        **一次查完**，不在逐行的循环里一句句查——一个班几百行，
        逐行查就是几百次 `BEGIN`/`COMMIT`。整批只有一次读事务，
        所以返回的是一个集合而不是游标。
        """
        sql = "SELECT DISTINCT student_id, payload FROM student_records WHERE kind = 'academic'"
        params: list[Any] = []
        if term is not None:
            sql += " AND term_year = ? AND term_half = ?"
            params += [term.year, term.half]
        keys: set[tuple[str, str]] = set()
        with self.read() as conn:
            for row in conn.execute(sql, params):
                # 坏载荷在这里**安静跳过**：调用方拿它判「是不是重复」，
                # 读不出来的行由 `unreadable_record_rows()` 单独报出来，
                # 在这里抛异常会让一次导入整个 500。
                try:
                    course_id = json.loads(row["payload"]).get("course_id")
                except (ValueError, TypeError, AttributeError):
                    continue
                if isinstance(course_id, str):
                    keys.add((row["student_id"], course_id))
        return keys

    def delete_student(self, student_id: str) -> tuple[bool, int, int]:
        """删一个学生。返回 `(删掉了吗, 记录条数, 申诉条数)`。

        ★ **查和删在同一个事务里**。分两步的话，两次调用之间溜进来一条记录
        就会撞上外键约束，变成一句 500——而老师只是点了一下「删除」。
        在这里挡住，路由就能回一句「该学生名下还有 N 条记录」的 409。

        ★ 有申诉也拒绝。申诉是**法律事件**，把学生删掉等于让它消失，
        「可回溯」当场作废。
        """
        with self.write() as conn:
            records = conn.execute(
                "SELECT COUNT(*) FROM student_records WHERE student_id = ?",
                (student_id,),
            ).fetchone()[0]
            appeals = conn.execute(
                "SELECT COUNT(*) FROM rating_appeals WHERE student_id = ?",
                (student_id,),
            ).fetchone()[0]
            if records or appeals:
                return False, records, appeals
            cur = conn.execute(
                "DELETE FROM students WHERE student_id = ?", (student_id,)
            )
            return cur.rowcount > 0, 0, 0

    # ── 四维记录 ────────────────────────────────────────────────

    def add_student_record(
        self,
        record: Any,
        *,
        import_id: str | None = None,
        import_row: int | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> None:
        """写入一条四维记录。**`kind` 从模型的类型推出来，不接受调用方传。**

        调用方传 `kind` 的话就多了一条「两者对不上」的路径——比如把
        `PositionRecord` 标成 academic，读的时候 `model_validate` 直接炸，
        而那条记录从此在列表里凭空消失（`records_for` 会跳过读不出来的行）。
        从类型推，这种状态在库里根本表示不出来。

        `conn` 用于让 `confirm_import()` 把它并进同一个事务。
        """
        kind = _KIND_OF_MODEL.get(type(record))
        if kind is None:
            raise TypeError(f"不是四维记录之一：{type(record).__name__}")
        columns = _record_columns(record)
        now = _iso(utcnow())
        sql = (
            "INSERT INTO student_records (record_id, student_id, kind,"
            " term_year, term_half, source, verification, verified_by,"
            " verified_at, evidence_uri, note, payload, payload_version,"
            " import_id, import_row, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(record_id) DO UPDATE SET"
            " verification=excluded.verification, verified_by=excluded.verified_by,"
            " verified_at=excluded.verified_at, evidence_uri=excluded.evidence_uri,"
            " note=excluded.note, payload=excluded.payload,"
            " payload_version=excluded.payload_version,"
            " updated_at=excluded.updated_at"
        )
        params = (
            columns["record_id"], columns["student_id"], kind,
            columns["term_year"], columns["term_half"], columns["source"],
            columns["verification"], columns["verified_by"],
            columns["verified_at"], columns["evidence_uri"], columns["note"],
            columns["payload"], RECORD_PAYLOAD_VERSION,
            import_id, import_row, now, now,
        )
        if conn is not None:
            conn.execute(sql, params)
            return
        with self.write() as owned:
            owned.execute(sql, params)

    def get_student_record(self, record_id: str) -> tuple[Any | None, str | None]:
        with self.read() as conn:
            row = conn.execute(
                "SELECT * FROM student_records WHERE record_id = ?", (record_id,)
            ).fetchone()
        if row is None:
            return None, "没有这条记录"
        return _record_from_row(row)

    def records_for(
        self,
        student_id: str,
        *,
        term: Term | None = None,
        kind: str | None = None,
    ) -> list[tuple[str, Any]]:
        """某个学生的记录，`(kind, 模型)` 列表。

        ★ 读不出来的行在这里**被跳过**，但由 `unreadable_record_rows()` 报出来。
        静默跳过是绝对不行的——老师会看到「我明明录了三条活动，只剩两条」，
        而没有任何地方说明为什么。
        """
        sql = "SELECT * FROM student_records WHERE student_id = ?"
        params: list[Any] = [student_id]
        if term is not None:
            sql += " AND term_year = ? AND term_half = ?"
            params += [term.year, term.half]
        if kind is not None:
            sql += " AND kind = ?"
            params.append(kind)
        sql += " ORDER BY term_year DESC, term_half DESC, kind, record_id"
        with self.read() as conn:
            rows = conn.execute(sql, params).fetchall()

        out: list[tuple[str, Any]] = []
        for row in rows:
            record, _ = _record_from_row(row)
            if record is not None:
                out.append((row["kind"], record))
        return out

    def records_by_term(self) -> dict[tuple[str, int, int], int]:
        """`(student_id, 年, 半学期) → 记录条数`。评级列表要批量取，
        不能一个学生一次查询（一个班就 40 次）。"""
        with self.read() as conn:
            rows = conn.execute(
                "SELECT student_id, term_year, term_half, COUNT(*) AS n"
                " FROM student_records GROUP BY student_id, term_year, term_half"
            ).fetchall()
        return {(r["student_id"], r["term_year"], r["term_half"]): r["n"] for r in rows}

    def delete_student_record(self, record_id: str) -> tuple[bool, str | None]:
        """删一条记录。返回 `(删掉了吗, 被什么挡住了)`。

        ★★ 有**未裁决的申诉**时拒绝删除。

        这不是洁癖：申诉存着一份冻结的 `disputed_rating` 快照，而删掉一条
        记录会让「现在的评级」与那份快照分叉。分叉本身可以容忍（那正是
        快照的意义），但**在申诉还没裁决的时候**动证据，等于让裁决没有
        依据可查。先裁决，再改记录。

        查与删在同一个事务里，理由同 `delete_student()`。
        """
        with self.write() as conn:
            row = conn.execute(
                "SELECT student_id, term_year, term_half FROM student_records"
                " WHERE record_id = ?",
                (record_id,),
            ).fetchone()
            if row is None:
                return False, None
            blocked = conn.execute(
                f"SELECT 1 FROM rating_appeals WHERE student_id = ?"
                f" AND term_year = ? AND term_half = ?"
                f" AND state IN ({_freezing_states_sql()}) LIMIT 1",
                (row["student_id"], row["term_year"], row["term_half"]),
            ).fetchone()
            if blocked is not None:
                return False, "open_appeal"
            conn.execute(
                "DELETE FROM student_records WHERE record_id = ?", (record_id,)
            )
            return True, None

    def unreadable_record_rows(self) -> list[tuple[str, str]]:
        """读不出来的记录行，`(record_id, 原因)`。同 `unreadable_lesson_rows()`：
        必须报出来而不是悄悄跳过。"""
        problems: list[tuple[str, str]] = []
        with self.read() as conn:
            rows = conn.execute("SELECT * FROM student_records").fetchall()
        for row in rows:
            _, why = _record_from_row(row)
            if why:
                problems.append((row["record_id"], why))
        return problems

    # ── 导入批次与行（v4）───────────────────────────────────────

    def import_path(self, import_id: str, filename: str) -> Path:
        """批次原件落在哪。

        ★ 落盘名用**批次 id**，不用老师给的文件名——客户端给的东西永远不
        直接进路径（同 `safe_suffix` 的道理）。扩展名从这个白名单里取，
        白名单之外的返回空串，于是路径里不可能出现 `..` 或 `/`。
        """
        suffix = Path(filename).suffix.lower()
        if suffix not in IMPORT_SUFFIXES:
            suffix = ""
        return self.imports_dir / f"{import_id}{suffix}"

    def create_import_batch(self, batch: ImportBatch, *, stored_path: str) -> None:
        """`stored_path` 是**相对 `data_dir`** 的路径。

        ★ 存相对路径不存绝对路径：数据目录是可以整个搬走的（换盒子、
        换挂载点），存绝对路径的话搬完每一条批次都指向一个不存在的地方。
        """
        term = batch.term
        with self.write() as conn:
            conn.execute(
                "INSERT INTO import_batches (import_id, kind, filename, stored_path,"
                " column_map, detected_columns, state, course_id, term_year,"
                " term_half, default_source, total_rows, created_by, created_at,"
                " confirmed_at, confirmed_by, note)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    batch.import_id, batch.kind.value, batch.filename, stored_path,
                    json.dumps(batch.column_map, ensure_ascii=False),
                    json.dumps(batch.detected_columns, ensure_ascii=False),
                    batch.state.value, batch.course_id,
                    term.year if term else None, term.half if term else None,
                    batch.default_source.value, batch.total_rows, batch.created_by,
                    _iso(batch.created_at), _iso(batch.confirmed_at),
                    batch.confirmed_by, batch.note,
                ),
            )

    def get_import_batch(self, import_id: str) -> ImportBatch | None:
        with self.read() as conn:
            row = conn.execute(
                "SELECT * FROM import_batches WHERE import_id = ?", (import_id,)
            ).fetchone()
        return _import_batch_from_row(row) if row is not None else None

    def list_import_batches(
        self, *, state: ImportState | None = None, limit: int = 50
    ) -> list[ImportBatch]:
        sql = "SELECT * FROM import_batches"
        params: list[Any] = []
        if state is not None:
            sql += " WHERE state = ?"
            params.append(state.value)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        with self.read() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_import_batch_from_row(r) for r in rows]

    def update_import_batch(self, import_id: str, **fields: Any) -> bool:
        """改批次的少数几个字段（列映射、状态、学期、课程）。

        ★ 允许的字段写死在这儿。`**fields` 直接拼进 SQL 的话，名字来自调用方
        ——那是一条注入的路，哪怕今天所有调用方都是自己写的。
        """
        allowed = {
            "state", "column_map", "detected_columns", "course_id",
            "term_year", "term_half", "total_rows", "note",
        }
        sets: list[str] = []
        params: list[Any] = []
        for key, value in fields.items():
            if key not in allowed:
                raise ValueError(f"批次上没有可改的字段「{key}」")
            if key in ("column_map", "detected_columns"):
                value = json.dumps(value, ensure_ascii=False)
            sets.append(f"{key} = ?")
            params.append(value)
        if not sets:
            return False
        params.append(import_id)
        with self.write() as conn:
            cur = conn.execute(
                f"UPDATE import_batches SET {', '.join(sets)} WHERE import_id = ?",
                params,
            )
            return cur.rowcount > 0

    def delete_import_batch(self, import_id: str) -> bool:
        """丢掉一个批次。行级联删；**已确认的批次不许丢**（记录已经落成，
        删掉批次只会让那批记录变成无主的，追溯不到来源）。"""
        with self.write() as conn:
            row = conn.execute(
                "SELECT state FROM import_batches WHERE import_id = ?", (import_id,)
            ).fetchone()
            if row is None:
                return False
            if row["state"] == ImportState.CONFIRMED.value:
                return False
            conn.execute("DELETE FROM import_rows WHERE import_id = ?", (import_id,))
            conn.execute(
                "DELETE FROM import_batches WHERE import_id = ?", (import_id,)
            )
            return True

    def replace_import_rows(self, import_id: str, rows: Sequence[ImportRow]) -> None:
        """**整批替换**解析结果。改列映射要重解析，重解析就是整批换掉——
        在旧行上做差分会留下「上一版解析出来的行」，而那些行从来没有被
        老师复核过，却会被 confirm 当成待处置的行数报出去。
        """
        with self.write() as conn:
            conn.execute("DELETE FROM import_rows WHERE import_id = ?", (import_id,))
            conn.executemany(
                "INSERT INTO import_rows (row_id, import_id, row_number,"
                " raw_student_id, raw_name, norm_student_id, norm_name, normalized,"
                " match_state, matched_student_id, suggested_student_id, resolution,"
                " payload, record_id, message)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [_import_row_params(import_id, r) for r in rows],
            )
            conn.execute(
                "UPDATE import_batches SET total_rows = ? WHERE import_id = ?",
                (len(rows), import_id),
            )

    def import_rows(self, import_id: str) -> list[ImportRow]:
        with self.read() as conn:
            rows = _import_rows_from(conn, import_id)
        return rows

    def set_import_row_resolution(
        self,
        import_id: str,
        row_id: str,
        resolution: Resolution,
        *,
        matched_student_id: str | None = None,
        message: str | None = None,
    ) -> bool:
        """老师对一行做的处置。

        ★ `matched_student_id` 与 `resolution` 一起改：`remap` 的意义就是
        「学号打错了，这个人其实是 X」，只改处置而不改指向，那一行会落在
        「已处置」里却仍然指向原来那个（或没有）学生。
        """
        sets = ["resolution = ?"]
        params: list[Any] = [resolution.value]
        if matched_student_id is not None:
            sets.append("matched_student_id = ?")
            params.append(matched_student_id)
        if message is not None:
            sets.append("message = ?")
            params.append(message)
        params += [import_id, row_id]
        with self.write() as conn:
            cur = conn.execute(
                f"UPDATE import_rows SET {', '.join(sets)}"
                " WHERE import_id = ? AND row_id = ?",
                params,
            )
            return cur.rowcount > 0

    def confirm_import(
        self, import_id: str, *, confirmed_by: str | None = None
    ) -> ImportCounts:
        """确认一整批。**这是导入唯一会写真相表的地方。**

        ★★ 这里是「老师辛辛苦苦导完一个班，评级还是 0」的修复点。
        `_RecordBase.verification` 默认是 `UNVERIFIED`，而
        `RatingConfig.verified_only` 打开时未核验记录**不计分**。

        ## 关于「先落 UNVERIFIED、确认时再刷」的那个设计

        计划里原本写的是「matched 的行在解析时就先落成 UNVERIFIED，确认时
        整批刷成 VERIFIED」。**实现时改掉了**，因为那样有个真问题：

        未确认的行躺在真相表里，而 `verified_only` 默认是 **False** →
        它们**在默认配置下会被计入评级**。老师导完一批、还没复核就去看评级，
        看到的是一个含未复核数据的分数。批次永远不确认的话，那些行就永久
        留在库里被计入——那正是「静默接受」，也正是这套设计要防的事。

        改成「确认之前一行都不写」之后：
        - 「一行都不写」变成字面为真，导入只有一个写点，就是这里；
        - 可观测性没丢：测试可以断言确认**前** `counted(verified_only=True)`
          是 False（记录根本不存在），确认**后**是 True；
        - 复核界面上该怎么显示还怎么显示——它读的是 `import_rows`。

        ## 顺序

        1. 还有没处置的行 → 抛 `ImportUnresolved`，**一行都不写**；
        2. 逐行落库，**一律 `VERIFIED`**（老师点「确认本批」就是教师确认）；
        3. 批次置 `confirmed`。

        全程一个事务：断电或进程被杀，整批回滚，`state` 仍是 `reviewing`，
        老师重新点一次就行。
        """
        now = utcnow()
        with self.write() as conn:
            batch_row = conn.execute(
                "SELECT * FROM import_batches WHERE import_id = ?", (import_id,)
            ).fetchone()
            if batch_row is None:
                raise KeyError(import_id)
            batch = _import_batch_from_row(batch_row)
            if batch.state is ImportState.CONFIRMED:
                # 幂等：再点一次不该重复落库，也不该报错。
                return ImportCounts.from_rows(_import_rows_from(conn, import_id))

            rows = _import_rows_from(conn, import_id)
            counts = ImportCounts.from_rows(rows)
            if counts.pending:
                raise ImportUnresolved(counts)

            if batch.kind is ImportKind.SCORES and batch.term is None:
                # 成绩没有学期就不知道算哪一学期——那会静默算错一整个学期。
                # 服务层拦住它；漏到这里说明是真 bug，宁可 500。
                raise ValueError("成绩批次必须绑定学期")

            # ★ `batch` 是从库里读出来的那一行，而「本次是谁点的确认」在
            #   参数里、要等下面那句 UPDATE 才会进库。不在这儿并一下的话，
            #   `_record_for_import_row` 拿到的 `confirmed_by` 永远是 None，
            #   于是整批记录的 `verified_by` 会退化成批次的**创建人**——
            #   而「谁核验的」正是这列存在的全部理由。
            if confirmed_by is not None:
                batch = batch.model_copy(update={"confirmed_by": confirmed_by})

            accepted = [
                r for r in rows
                if r.resolution in (Resolution.ACCEPT, Resolution.CREATE,
                                    Resolution.REMAP)
                and r.record_id is None
            ]
            # ★ 一次性把要用的学生查出来，别在循环里一次次查。
            known = _existing_students(conn, _student_ids_of(accepted))

            for row in accepted:
                student_id = row.matched_student_id or row.norm_student_id
                if row.resolution is Resolution.CREATE and (
                    student_id is None or student_id not in known
                ):
                    student_id = _create_student_from_row(conn, row, now)
                    known[student_id] = True
                if not student_id:
                    # 处置成「接受」但没有学号——数据本身不成立，跳过它，
                    # 而不是拿空字符串当学号建一个学生出来。
                    continue
                if student_id not in known:
                    raise ValueError("这一行指向的学生不在名册里")
                if batch.kind is ImportKind.ROSTER:
                    # ★ 名册行**不产生记录**，但**要绑定班级**。
                    #
                    #   语义是**覆盖**（用户 2026-10-08 拍板）：名册是权威，
                    #   文件里写了新班级就改过去——学生转班、重新分班之后，
                    #   重导一次名册就对齐了，不用一个人一个人手填。
                    #   ★ 班级在这个循环里**只写这一处**：`_create_student_from_row`
                    #   建新学生时**不写班级**（它连班级列都没有）。两处都写
                    #   迟早会漂（一处改了另一处没改），而这里的 UPDATE 对
                    #   「刚建出来的」和「本来就存在的」是同一句话，没有理由分开。
                    #
                    #   ★ 空值**不覆盖**：`None` 表示这份名册没写班级
                    #   （那一格空着，或者压根没有这一列）。此时保持原样——
                    #   否则一份只填了学号姓名的名册会把全班已有的班级
                    #   一次抹成空，且哪儿都不报错。
                    if row.class_name is not None:
                        conn.execute(
                            "UPDATE students SET class_name = ?, updated_at = ?"
                            " WHERE student_id = ?",
                            (row.class_name, _iso(now), student_id),
                        )
                    continue
                if (
                    row.match_state is MatchState.DUPLICATE
                    and row.resolution is Resolution.ACCEPT
                ):
                    # ★★ 「覆盖」必须真的覆盖。
                    #
                    #   `duplicate` 的判据是「该生这一学期这门课已经有成绩」，
                    #   而界面上给老师的两个选择是「覆盖」与「跳过」（那句话就
                    #   写在 `_parse_rows` 生成的 `message` 里）。只插不删的话，
                    #   同一个学生的同一门课会**留下两条成绩**，学科均分被悄悄
                    #   拉偏——而哪儿都不报错，老师也没法从界面上看出来。
                    #
                    #   删的是**这一批之前**就存在的那一条：本批里重复行互相
                    #   覆盖也由这里管着（先删后插，后插的那条活下来）。
                    _delete_academic_records(
                        conn, student_id, batch.term, batch.course_id or ""
                    )
                record = _record_for_import_row(row, batch, now)
                self.add_student_record(record, import_id=import_id,
                                        import_row=row.row_number, conn=conn)
                conn.execute(
                    "UPDATE import_rows SET record_id = ?"
                    " WHERE import_id = ? AND row_id = ?",
                    (record.record_id, import_id, row.row_id),
                )

            conn.execute(
                "UPDATE import_batches SET state = ?, confirmed_at = ?,"
                " confirmed_by = ? WHERE import_id = ?",
                (ImportState.CONFIRMED.value, _iso(now), confirmed_by, import_id),
            )
        return counts

    # ── 申诉（v4）───────────────────────────────────────────────

    def save_appeal(self, appeal: RatingAppeal, *, conn: sqlite3.Connection | None = None) -> None:
        """写入一条申诉（含它的 `disputed_rating` 冻结快照）。"""
        sql = (
            "INSERT INTO rating_appeals (appeal_id, student_id, term_year,"
            " term_half, rating_config_version, filed_at, filed_by, reason,"
            " disputed_dimensions, state, disputed_rating, resolved_at,"
            " resolved_by, resolution_note, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
        )
        now = utcnow()
        params = (
            appeal.appeal_id, appeal.student_id, appeal.term.year, appeal.term.half,
            appeal.rating_config_version, _iso(appeal.filed_at), appeal.filed_by,
            appeal.reason, json.dumps(appeal.disputed_dimensions, ensure_ascii=False),
            appeal.state.value,
            appeal.disputed_rating.model_dump_json() if appeal.disputed_rating else None,
            _iso(appeal.resolved_at), appeal.resolved_by, appeal.resolution_note,
            _iso(now),
        )
        if conn is not None:
            conn.execute(sql, params)
            return
        with self.write() as owned:
            owned.execute(sql, params)

    def get_appeal(self, appeal_id: str) -> RatingAppeal | None:
        with self.read() as conn:
            row = conn.execute(
                "SELECT * FROM rating_appeals WHERE appeal_id = ?", (appeal_id,)
            ).fetchone()
        return _appeal_from_row(row) if row is not None else None

    def list_appeals(
        self,
        *,
        state: AppealState | None = None,
        student_id: str | None = None,
        term: Term | None = None,
    ) -> list[RatingAppeal]:
        sql = "SELECT * FROM rating_appeals"
        where: list[str] = []
        params: list[Any] = []
        if state is not None:
            where.append("state = ?")
            params.append(state.value)
        if student_id:
            where.append("student_id = ?")
            params.append(student_id)
        if term is not None:
            where.append("term_year = ? AND term_half = ?")
            params += [term.year, term.half]
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY filed_at DESC"
        with self.read() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [a for a in (_appeal_from_row(r) for r in rows) if a is not None]

    def freezing_appeals(self, term: Term | None = None) -> dict[tuple[str, int, int], str]:
        """`(student_id, 年, 半学期) → appeal_id`，只包含**正在冻结**的申诉。

        ★ 判据用的是 `FREEZING_APPEAL_STATES`（`contracts/student.py`），
        与 `RatingAppeal.freezes()` 同一份定义。这里写死字面量的话，
        新加一个状态时两边会分叉，而分叉的症状是**一份正在被申诉的结果
        被当成有效数据报了出去**。

        返回映射而不是列表，因为调用方是要按学生逐条判「冻没冻」。
        """
        sql = (
            "SELECT student_id, term_year, term_half, appeal_id FROM rating_appeals"
            f" WHERE state IN ({_freezing_states_sql()})"
        )
        params: list[Any] = []
        if term is not None:
            sql += " AND term_year = ? AND term_half = ?"
            params += [term.year, term.half]
        with self.read() as conn:
            rows = conn.execute(sql, params).fetchall()
        return {
            (r["student_id"], r["term_year"], r["term_half"]): r["appeal_id"]
            for r in rows
        }

    def resolve_appeal(
        self,
        appeal_id: str,
        *,
        state: AppealState,
        resolved_by: str | None,
        resolution_note: str | None,
    ) -> bool:
        """裁决。★ 只动申诉行，**不碰任何评级数据**。

        「调整评级」是老师去改记录（核验、删错录），然后读接口重算——
        这里写一个调整后的分数就等于造出第三个真相来源。
        """
        if state in FREEZING_APPEAL_STATES:
            raise ValueError("裁决不能把一个申诉又设回冻结状态")
        with self.write() as conn:
            cur = conn.execute(
                "UPDATE rating_appeals SET state = ?, resolved_at = ?,"
                " resolved_by = ?, resolution_note = ?, updated_at = ?"
                " WHERE appeal_id = ?",
                (state.value, _iso(utcnow()), resolved_by, resolution_note,
                 _iso(utcnow()), appeal_id),
            )
            return cur.rowcount > 0

    # ── 评级配置（v4）───────────────────────────────────────────

    def active_rating_config(self) -> RatingConfig | None:
        """当前生效的配置。**没有就返回 `None`**——调用方用契约里的默认值，
        而不是在这里造一个 `RatingConfig()` 然后假装它是「配置过的」。"""
        with self.read() as conn:
            row = conn.execute(
                "SELECT payload FROM rating_configs WHERE is_active = 1"
            ).fetchone()
        if row is None:
            return None
        try:
            return RatingConfig.model_validate_json(row["payload"])
        except ValidationError:
            # 生效配置读不出来是**严重**的（它决定所有人的分数）。
            # 返回 None 会让调用方退回契约默认值——那是错的配置但至少一致，
            # 而报出去的那一版会算错。所以宁可在这里炸，让 500 显形。
            raise

    def list_rating_configs(self) -> list[ConfigVersion]:
        with self.read() as conn:
            rows = conn.execute(
                "SELECT version, created_at, created_by, note, is_active"
                " FROM rating_configs ORDER BY created_at DESC"
            ).fetchall()
        return [
            ConfigVersion(
                version=r["version"],
                created_at=_parse_dt(r["created_at"]),
                created_by=r["created_by"],
                note=r["note"],
                is_active=bool(r["is_active"]),
            )
            for r in rows
        ]

    def get_rating_config_version(self, version: str) -> RatingConfig | None:
        """按版本号取回**那一版**配置。

        ★ 这是「改版之后历史评级仍可回溯」的执行点：重算一个
        `student@term` 要得到与当初一致的结果，光记下 `config_version` 不够，
        **那一版本身必须还在**，所以 `save_rating_config` 从来不覆盖旧行。
        """
        with self.read() as conn:
            row = conn.execute(
                "SELECT payload FROM rating_configs WHERE version = ?", (version,)
            ).fetchone()
        if row is None:
            return None
        return RatingConfig.model_validate_json(row["payload"])

    def save_rating_config(
        self, config: RatingConfig, *, created_by: str | None = None,
        note: str | None = None,
    ) -> ConfigVersion:
        """保存配置 = **新增一版**，并把 `is_active` 挪到新行上。

        版本号：`config.version` 已被占用时，依次试 `…#2`、`…#3`。
        所以「保存两次、一字不改」也会留下两版，而不是把第一版悄悄换掉。

        ## ★★ 表还是空的时候，先把**当时生效的默认配置**补成一版

        少了这一步就有个洞：`active_rating_config()` 返回 `None` 时，
        `config_version()` 退回 `RatingConfig().version`（`prd-v1.0-default`），
        于是**还没保存过配置**的那些日子里算出的评级、代录的申诉，
        记的都是这个版本号。老师的第一次保存若顶着同一个名字写进去，
        那些历史记录之后就会解析到**这份新配置**上 ——
        「学生提出异议的那一刻是这么算的」当场答错，
        而这正是 `RatingAppeal.disputed_rating` 与
        `GET /api/rating/config/versions/{v}` 存在的全部理由。

        （全新设备就是这个状态：表是空的，而它恰恰是老师第一次
        导完成绩、发起申诉、过几天再回来调权重的那个时序。）

        所以先补一版：把**此刻真正生效的那份默认配置**落成一行 ——
        它与 `config_version()` 的退路逐字相同（都是 `RatingConfig()`），
        所以补记的是被计算过的那一份，这一点是准的。
        `note` 写明了这是补记，不假装它是当时存的。

        全程一个事务，而且是 `BEGIN IMMEDIATE`（`self.write()` 就是），
        所以两次并发保存不会都读到「上一版是 v1」——否则唯一索引会拒掉一个，
        而老师看到的是「保存失败」。
        """
        now = utcnow()
        with self.write() as conn:
            if conn.execute("SELECT 1 FROM rating_configs LIMIT 1").fetchone() is None:
                default = RatingConfig()
                conn.execute(
                    "INSERT INTO rating_configs (version, payload, created_at,"
                    " created_by, note, is_active) VALUES (?,?,?,?,?,0)",
                    (
                        default.version, default.model_dump_json(), _iso(now), None,
                        "系统补记：保存第一版配置之前，生效的是这一份默认配置",
                    ),
                )
            version = config.version
            n = 1
            while conn.execute(
                "SELECT 1 FROM rating_configs WHERE version = ?", (version,)
            ).fetchone():
                n += 1
                version = f"{config.version}#{n}"
            stored = config.model_copy(update={"version": version})
            conn.execute("UPDATE rating_configs SET is_active = 0 WHERE is_active = 1")
            conn.execute(
                "INSERT INTO rating_configs (version, payload, created_at,"
                " created_by, note, is_active) VALUES (?,?,?,?,?,1)",
                (version, stored.model_dump_json(), _iso(now), created_by, note),
            )
        return ConfigVersion(
            version=version, created_at=now, created_by=created_by,
            note=note, is_active=True,
        )

    # ── 飞书私聊作答（v5）───────────────────────────────────────────
    #
    # 形态：学生主动私聊机器人作答。为什么不是机器人推题 ——
    # 实测确认**机器人不能主动私聊**（`工智助手-盒子实测`），
    # 于是"推题"只能由学生发起。设计与取舍见
    # `实施计划-M2-课堂私聊作答.md` §3.5。
    #
    # ★ 这些方法一律返回**契约对象**，不返回 `sqlite3.Row`：
    #   Row 漏到上层之后，列名就成了隐式契约，改列名会在别处静默炸。

    # 绑定 ────────────────────────────────────────────────────────

    def upsert_binding(self, binding: FeishuBinding) -> None:
        """新增或更新一条绑定。

        ★ **更新时不碰 `state` / `bound_at` / `confirmed_*`。**
        学生重新报一次学号，不该把老师**已经确认过**的绑定打回 `pending` ——
        那等于老师白确认了，而且**不会有人发现**。
        状态变更只走 `confirm_binding`，那是一个显式动作。

        （显示名跟着更新：老师会改飞书昵称，那不涉及权限。）
        """
        with self.write() as conn:
            conn.execute(
                "INSERT INTO feishu_bindings (open_id, role, subject_id, subject_name,"
                " state, bound_at, confirmed_at, confirmed_by, note)"
                " VALUES (?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(open_id) DO UPDATE SET"
                " role=excluded.role, subject_id=excluded.subject_id,"
                " subject_name=excluded.subject_name, note=excluded.note",
                (
                    binding.open_id, binding.role.value, binding.subject_id,
                    binding.subject_name, binding.state.value,
                    _iso(binding.bound_at), _iso(binding.confirmed_at),
                    binding.confirmed_by, binding.note,
                ),
            )

    def get_binding(self, open_id: str) -> FeishuBinding | None:
        with self.read() as conn:
            row = conn.execute(
                "SELECT * FROM feishu_bindings WHERE open_id = ?", (open_id,)
            ).fetchone()
        return _binding_from_row(row) if row is not None else None

    def list_bindings(
        self, *, role: BindingRole | None = None,
        state: BindingState | None = None, limit: int = 200,
    ) -> list[FeishuBinding]:
        sql = "SELECT * FROM feishu_bindings"
        where: list[str] = []
        params: list[Any] = []
        if role is not None:
            where.append("role = ?")
            params.append(role.value)
        if state is not None:
            where.append("state = ?")
            params.append(state.value)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY bound_at DESC LIMIT ?"
        params.append(limit)
        with self.read() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [_binding_from_row(r) for r in rows]

    def confirm_binding(
        self, open_id: str, *, by: str, subject_id: str | None = None
    ) -> bool:
        """老师确认一条绑定。★ **只有确认过，那个学生的作答才计入统计。**

        `subject_id` 可选：老师可以在确认时**改正**学生报错的学号 ——
        这正是"待确认"存在的意义，不是走个过场。

        返回是否真改到了行（`False` = 没这条绑定）。
        """
        with self.write() as conn:
            if subject_id is None:
                cur = conn.execute(
                    "UPDATE feishu_bindings SET state = ?, confirmed_at = ?,"
                    " confirmed_by = ? WHERE open_id = ? AND state != ?",
                    (BindingState.CONFIRMED.value, _iso(utcnow()), by, open_id,
                     BindingState.CONFIRMED.value),
                )
            else:
                cur = conn.execute(
                    "UPDATE feishu_bindings SET state = ?, confirmed_at = ?,"
                    " confirmed_by = ?, subject_id = ? WHERE open_id = ?",
                    (BindingState.CONFIRMED.value, _iso(utcnow()), by,
                     subject_id, open_id),
                )
            return cur.rowcount > 0

    def delete_binding(self, open_id: str) -> bool:
        """删掉一条绑定（解除）。

        ⚠️ **已有的作答不动。** 解除绑定不等于"那些作答没发生过" ——
        删掉它们等于篡改历史，而老师可能已经据此打过分了。
        """
        with self.write() as conn:
            cur = conn.execute(
                "DELETE FROM feishu_bindings WHERE open_id = ?", (open_id,))
            return cur.rowcount > 0

    def teacher_open_ids(self) -> set[str]:
        """已确认的老师 `open_id` 集合。

        ★ 出题前的**唯一一道门槛**：不在这个集合里的 `open_id` 出不了题。
        没有它，"谁私聊机器人谁就能给全班出题"。
        """
        with self.read() as conn:
            rows = conn.execute(
                "SELECT open_id FROM feishu_bindings WHERE role = ? AND state = ?",
                (BindingRole.TEACHER.value, BindingState.CONFIRMED.value),
            ).fetchall()
        return {r[0] for r in rows}

    # 题目 ────────────────────────────────────────────────────────

    def save_question(self, question: QuizQuestion) -> None:
        with self.write() as conn:
            conn.execute(
                "INSERT INTO quiz_questions (question_id, kind, stem, options,"
                " answer, kp_id, source_doc_id, time_limit_s, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(question_id) DO NOTHING",
                (
                    question.question_id, question.kind, question.stem,
                    json.dumps(question.options, ensure_ascii=False),
                    question.answer_key or "", question.kp_id,
                    question.source_doc_id, question.time_limit_s, _iso(utcnow()),
                ),
            )

    def get_question(self, question_id: str) -> QuizQuestion | None:
        with self.read() as conn:
            row = conn.execute(
                "SELECT * FROM quiz_questions WHERE question_id = ?", (question_id,)
            ).fetchone()
        return _quiz_question_from_row(row) if row is not None else None

    # 出题 / 活跃题 ───────────────────────────────────────────────

    def create_quiz_session(
        self, *, session_id: str, class_name: str, question_id: str,
        created_by: str, course_id: str | None = None, supersede: bool = True,
    ) -> str | None:
        """出一道题。返回**被顶掉的旧题 id**（没有就返回 None）。

        ★★ **关闭旧题 + 插入新题必须在同一个事务里。** `write()` 用的是
        `BEGIN IMMEDIATE`，一上来就拿写锁，所以两个并发出题会被**串行化**：
        后到的那个先关掉前一个、再插自己的 —— **最后一道生效**，
        这正是用户拍板的「新题顶掉旧题」。

        分两次事务写的话会留下一个中间态：两个请求都查到"没有活跃题"
        然后都插入。`uq_quiz_active_per_class` 兜得住，但**第二个老师
        收到的是一个 IntegrityError 而不是"出题成功"** —— 那不该是
        正常并发下的用户体验。
        """
        now = _iso(utcnow())
        with self.write() as conn:
            superseded: str | None = None
            if supersede:
                row = conn.execute(
                    "SELECT session_id FROM quiz_sessions"
                    " WHERE class_name = ? AND closed_at IS NULL", (class_name,)
                ).fetchone()
                if row is not None:
                    superseded = row["session_id"]
                    conn.execute(
                        "UPDATE quiz_sessions SET closed_at = ? WHERE session_id = ?",
                        (now, superseded),
                    )
            conn.execute(
                "INSERT INTO quiz_sessions (session_id, class_name, course_id,"
                " question_id, created_by, created_at) VALUES (?,?,?,?,?,?)",
                (session_id, class_name, course_id, question_id, created_by, now),
            )
        return superseded

    def get_active_quiz(self, class_name: str) -> ActiveQuiz | None:
        """当前活跃题。★ 返回的 `question` 是 `StudentQuestion`（**不含答案**）。"""
        with self.read() as conn:
            row = conn.execute(
                "SELECT * FROM quiz_sessions WHERE class_name = ? AND closed_at IS NULL",
                (class_name,),
            ).fetchone()
            if row is None:
                return None
            qrow = conn.execute(
                "SELECT * FROM quiz_questions WHERE question_id = ?",
                (row["question_id"],),
            ).fetchone()
        if qrow is None:
            # 题目不见了（不该发生：同一次事务里写的）。宁可当"没有活跃题"，
            # 也不抛 —— 学生那边收到 500 比收到"现在没有题目"糟糕得多。
            return None
        return ActiveQuiz(
            quiz_id=row["session_id"],
            class_name=row["class_name"],
            course_id=row["course_id"],
            question=StudentQuestion.from_quiz_question(_quiz_question_from_row(qrow)),
            launched_by=row["created_by"],
            started_at=_parse_dt(row["created_at"]),
        )

    def close_quiz(self, session_id: str) -> bool:
        with self.write() as conn:
            cur = conn.execute(
                "UPDATE quiz_sessions SET closed_at = ?"
                " WHERE session_id = ? AND closed_at IS NULL",
                (_iso(utcnow()), session_id),
            )
            return cur.rowcount > 0

    def list_quiz_sessions(
        self, *, class_name: str | None = None, limit: int = 50
    ) -> list[ActiveQuiz]:
        sql = ("SELECT s.*, q.kind, q.stem, q.options, q.time_limit_s"
               " FROM quiz_sessions s JOIN quiz_questions q"
               " ON q.question_id = s.question_id")
        params: list[Any] = []
        if class_name is not None:
            sql += " WHERE s.class_name = ?"
            params.append(class_name)
        sql += " ORDER BY s.created_at DESC LIMIT ?"
        params.append(limit)
        with self.read() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        out: list[ActiveQuiz] = []
        for r in rows:
            question = QuizQuestion(
                question_id=r["question_id"], stem=r["stem"], kind=r["kind"],
                options=_json_list(r["options"]), time_limit_s=r["time_limit_s"],
            )
            out.append(ActiveQuiz(
                quiz_id=r["session_id"], class_name=r["class_name"],
                course_id=r["course_id"],
                question=StudentQuestion.from_quiz_question(question),
                launched_by=r["created_by"], started_at=_parse_dt(r["created_at"]),
                closed_at=_parse_dt(r["closed_at"]) if r["closed_at"] else None,
            ))
        return out

    # 作答 ────────────────────────────────────────────────────────

    def record_answer(self, answer: QuizAnswer) -> None:
        """落一条作答。

        ⚠️ **重复会抛 `sqlite3.IntegrityError`**，由调用方翻译成人话：
          - 同一个 `message_id` → 飞书重推，**静默忽略即可**（幂等）
          - 同一个 `(session, open_id)` → 这个人已经答过
        两种要分开处置，所以这里不吞异常。
        """
        with self.write() as conn:
            conn.execute(
                "INSERT INTO quiz_responses (response_id, session_id, question_id,"
                " student_id, open_id, raw_answer, normalized, is_correct,"
                " answered_at, feishu_message_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    answer.answer_id, answer.session_id, answer.question_id,
                    answer.student_id, answer.open_id, answer.raw_answer,
                    answer.normalized,
                    None if answer.is_correct is None else int(answer.is_correct),
                    _iso(answer.answered_at), answer.message_id,
                ),
            )

    def get_answer_by_message(self, message_id: str) -> QuizAnswer | None:
        """按飞书消息 id 找 —— 幂等判断走这条。"""
        with self.read() as conn:
            row = conn.execute(
                "SELECT * FROM quiz_responses WHERE feishu_message_id = ?",
                (message_id,),
            ).fetchone()
        return _quiz_answer_from_row(row) if row is not None else None

    def get_answer(self, session_id: str, open_id: str) -> QuizAnswer | None:
        with self.read() as conn:
            row = conn.execute(
                "SELECT * FROM quiz_responses WHERE session_id = ? AND open_id = ?",
                (session_id, open_id),
            ).fetchone()
        return _quiz_answer_from_row(row) if row is not None else None

    def list_answers(
        self, session_id: str, *, attributed_only: bool = False
    ) -> list[QuizAnswer]:
        """一次出题下的全部作答。

        ★ `attributed_only=True` 只返回**已归属**的 —— **统计必须走这个模式**。
        未归属的作答留在库里是为了绑定后回填，不是用来计分的。
        """
        sql = "SELECT * FROM quiz_responses WHERE session_id = ?"
        if attributed_only:
            sql += " AND student_id IS NOT NULL"
        sql += " ORDER BY answered_at"
        with self.read() as conn:
            rows = conn.execute(sql, (session_id,)).fetchall()
        return [_quiz_answer_from_row(r) for r in rows]

    def unattributed_answers(self, open_id: str) -> list[QuizAnswer]:
        """某个 `open_id` 名下的、还没归属的作答（绑定确认后要回填）。"""
        with self.read() as conn:
            rows = conn.execute(
                "SELECT * FROM quiz_responses WHERE open_id = ? AND student_id IS NULL",
                (open_id,),
            ).fetchall()
        return [_quiz_answer_from_row(r) for r in rows]

    def adopt_answers(self, open_id: str, student_id: str) -> int:
        """把某个 `open_id` 的**未归属作答**归到学生名下。返回回填行数。

        ★ 这是"学生可能先答后绑"的解药。那些作答一直挂着 `student_id IS NULL`
        （**不计分**），绑定被老师确认后一次性回填。

        ⚠️ 回填之后**它们该不该判对错，是服务层的事**（要拿题目的答案）——
        这里只负责归属，不越界。
        """
        with self.write() as conn:
            cur = conn.execute(
                "UPDATE quiz_responses SET student_id = ?"
                " WHERE open_id = ? AND student_id IS NULL", (student_id, open_id),
            )
            return cur.rowcount

    def set_answer_correct(self, answer_id: str, is_correct: bool) -> bool:
        """给一条作答补判对错（回填之后用）。"""
        with self.write() as conn:
            cur = conn.execute(
                "UPDATE quiz_responses SET is_correct = ? WHERE response_id = ?",
                (int(is_correct), answer_id),
            )
            return cur.rowcount > 0

    def count_class_students(self, class_name: str) -> int:
        """一个班有多少学生（来自名册）。

        ★ 统计里的分母用**它**，不是"答题人数"——否则正确率永远是
        「答对 / 答了的人」，**缺勤的人在分母里凭空消失**。
        """
        with self.read() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM students WHERE class_name = ?", (class_name,)
            ).fetchone()
        return int(row[0]) if row else 0


# --------------------------------------------------------------------------
# 行 → 模型
# --------------------------------------------------------------------------


def _escape_like(text: str) -> str:
    """转义 LIKE 的通配符。`\\` 要先转，否则会把后面新加的转义符再转一遍。"""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _freezing_states_sql() -> str:
    """把 `FREEZING_APPEAL_STATES` 拼成 SQL 的 `IN` 列表。

    ★ 值来自枚举（不是调用方），所以直接内插是安全的——但**加了引号转义**，
    免得哪天有人给 `AppealState` 加一个带单引号的值。
    """
    return ", ".join(f"'{s.value.replace(chr(39), chr(39) * 2)}'"
                     for s in FREEZING_APPEAL_STATES)


def _student_from_row(row: sqlite3.Row) -> StudentProfile:
    return StudentProfile(
        student_id=row["student_id"],
        name=row["name"],
        class_name=row["class_name"],
        major=row["major"],
        enrolled_year=row["enrolled_year"],
    )


def _binding_from_row(row: sqlite3.Row) -> FeishuBinding:
    return FeishuBinding(
        open_id=row["open_id"],
        role=BindingRole(row["role"]),
        subject_id=row["subject_id"],
        subject_name=row["subject_name"],
        state=BindingState(row["state"]),
        bound_at=_parse_dt(row["bound_at"]),
        confirmed_at=_parse_dt(row["confirmed_at"]) if row["confirmed_at"] else None,
        confirmed_by=row["confirmed_by"],
        note=row["note"],
    )


def _quiz_question_from_row(row: sqlite3.Row) -> QuizQuestion:
    return QuizQuestion(
        question_id=row["question_id"],
        stem=row["stem"],
        kind=row["kind"],
        options=_json_list(row["options"]),
        answer_key=row["answer"] or None,
        kp_id=row["kp_id"],
        source_doc_id=row["source_doc_id"],
        time_limit_s=row["time_limit_s"],
    )


def _quiz_answer_from_row(row: sqlite3.Row) -> QuizAnswer:
    raw_correct = row["is_correct"]
    return QuizAnswer(
        answer_id=row["response_id"],
        session_id=row["session_id"],
        question_id=row["question_id"],
        open_id=row["open_id"],
        student_id=row["student_id"],
        raw_answer=row["raw_answer"],
        normalized=row["normalized"],
        # ★★ 三态，别图省事写 `bool(row["is_correct"])`：
        #    SQL 里 NULL 是"没判"、0 是"答错了"，`bool(None)` 会把前者
        #    变成后者 —— 于是未归属的作答在统计里**变成了答错**，
        #    班里凭空多出一个答错的人。
        is_correct=None if raw_correct is None else bool(raw_correct),
        answered_at=_parse_dt(row["answered_at"]),
        message_id=row["feishu_message_id"],
    )


def _record_columns(record: Any) -> dict[str, Any]:
    """一条四维记录 → 数据库列。

    ★ `payload` 里只放**维度特有的字段**，九个基类字段全部走列。两边都存
    的话，`student_id`/`term` 就有两个真相来源，改了列忘了 JSON 就开始漂。

    ★ 用 `mode="json"` 导出：`term` 会变成 `{"year":…,"half":…}`、
    `verified_at` 变成 ISO 串，正好是能直接塞进列的形态。
    """
    data = record.model_dump(mode="json")
    term = data.pop("term")
    payload = {k: v for k, v in data.items() if k not in _RECORD_BASE_KEYS}
    return {
        "record_id": data["record_id"],
        "student_id": data["student_id"],
        "term_year": term["year"],
        "term_half": term["half"],
        "source": data["source"],
        "verification": data["verification"],
        "verified_by": data.get("verified_by"),
        "verified_at": data.get("verified_at"),
        "evidence_uri": data.get("evidence_uri"),
        "note": data.get("note"),
        "payload": json.dumps(payload, ensure_ascii=False),
    }


def _record_from_row(row: sqlite3.Row) -> tuple[Any | None, str | None]:
    """记录行 → 四维模型之一。返回 `(对象, 失败原因)`。

    ★ **不抛异常**，纪律同 `_decode_payload`：一行坏数据不该让整个学生详情
    接口 500，那样老师连别的记录都看不到。但也**不能退回默认值**——
    `AcademicRecord` 没有安全的兜底值（伪造一个 `score_100=0` 会被算进评级，
    那是凭空给学生扣分）。所以返回 `None` + 原因，由 `unreadable_record_rows()`
    计数报出来。
    """
    model = _RECORD_MODELS.get(row["kind"])
    if model is None:
        return None, f"认不出的记录类型「{row['kind']}」（库被更新的版本写过？）"
    if row["payload_version"] != RECORD_PAYLOAD_VERSION:
        version = row["payload_version"]
        return None, (
            f"载荷版本 {version} 与当前 {RECORD_PAYLOAD_VERSION} 不一致"
            + ("（库被更新的版本写过，现在降级了）"
               if version > RECORD_PAYLOAD_VERSION else "（老版本写的，需要迁移）")
        )
    try:
        extra = json.loads(row["payload"])
    except (ValueError, TypeError):
        return None, "载荷 JSON 解析失败"
    if not isinstance(extra, dict):
        return None, "载荷不是一个对象"
    data = {
        "record_id": row["record_id"],
        "student_id": row["student_id"],
        "term": {"year": row["term_year"], "half": row["term_half"]},
        "source": row["source"],
        "verification": row["verification"],
        "verified_by": row["verified_by"],
        "verified_at": row["verified_at"],
        "evidence_uri": row["evidence_uri"],
        "note": row["note"],
        **extra,
    }
    try:
        return model.model_validate(data), None
    except ValidationError as exc:
        return None, f"记录组装失败：{exc.error_count()} 处校验错误"


def _import_batch_from_row(row: sqlite3.Row) -> ImportBatch:
    year, half = row["term_year"], row["term_half"]
    return ImportBatch(
        import_id=row["import_id"],
        kind=ImportKind(row["kind"]),
        filename=row["filename"],
        state=ImportState(row["state"]),
        course_id=row["course_id"],
        term=Term(year=year, half=half) if year and half else None,
        default_source=RecordSource(row["default_source"]),
        total_rows=row["total_rows"],
        detected_columns=_json_list(row["detected_columns"]),
        column_map=_json_dict(row["column_map"]),
        created_by=row["created_by"],
        created_at=_parse_dt(row["created_at"]),
        confirmed_at=_parse_dt(row["confirmed_at"]) if row["confirmed_at"] else None,
        confirmed_by=row["confirmed_by"],
        note=row["note"],
    )


def _import_row_from_row(row: sqlite3.Row) -> ImportRow:
    """`score` / `class_name` 都从 `payload` 里取，**都没有单独的列**——
    一个值两个地方存，改了 `payload` 忘了列就开始漂。"""
    payload = _json_dict(row["payload"] or "")
    score = payload.get("score_100")
    class_name = payload.get("class_name")
    return ImportRow(
        row_id=row["row_id"],
        import_id=row["import_id"],
        row_number=row["row_number"],
        raw_student_id=row["raw_student_id"],
        raw_name=row["raw_name"],
        norm_student_id=row["norm_student_id"],
        norm_name=row["norm_name"],
        normalized=bool(row["normalized"]),
        match_state=MatchState(row["match_state"]),
        matched_student_id=row["matched_student_id"],
        suggested_student_id=row["suggested_student_id"],
        resolution=Resolution(row["resolution"]),
        score=float(score) if score is not None else None,
        class_name=str(class_name) if class_name is not None else None,
        record_id=row["record_id"],
        message=row["message"],
    )


def _import_rows_from(conn: sqlite3.Connection, import_id: str) -> list[ImportRow]:
    rows = conn.execute(
        "SELECT * FROM import_rows WHERE import_id = ? ORDER BY row_number",
        (import_id,),
    ).fetchall()
    return [_import_row_from_row(r) for r in rows]


def _import_row_params(import_id: str, row: ImportRow) -> tuple[Any, ...]:
    normalized: str | None = None
    if row.raw_student_id != row.norm_student_id or row.raw_name != row.norm_name:
        normalized = "1"
    # ★ `payload` 是**维度特有字段的增量**，两类行各放各的：
    #   成绩行放分数，名册行放班级。两边都没有就整列 NULL（不写 `{}`，
    #   那会让「有没有载荷」这件事变得要解一次 JSON 才知道）。
    extra: dict[str, Any] = {}
    if row.score is not None:
        extra["score_100"] = row.score
    if row.class_name is not None:
        extra["class_name"] = row.class_name
    payload = json.dumps(extra, ensure_ascii=False) if extra else None
    return (
        row.row_id, import_id, row.row_number,
        row.raw_student_id, row.raw_name, row.norm_student_id, row.norm_name,
        1 if normalized else 0,
        row.match_state.value, row.matched_student_id, row.suggested_student_id,
        row.resolution.value, payload, row.record_id, row.message,
    )


def _appeal_from_row(row: sqlite3.Row) -> RatingAppeal | None:
    raw_snapshot = row["disputed_rating"]
    snapshot = None
    if raw_snapshot:
        try:
            snapshot = CompositeRating.model_validate_json(raw_snapshot)
        except ValidationError:
            # 快照坏掉**不该让整条申诉消失**——申诉本身（谁、什么时候、
            # 为什么）才是法律意义上要紧的东西。退回 None，界面上不显示快照，
            # 但申诉照常可见、可裁决。
            snapshot = None
    try:
        return RatingAppeal(
            appeal_id=row["appeal_id"],
            student_id=row["student_id"],
            term=Term(year=row["term_year"], half=row["term_half"]),
            filed_by=row["filed_by"],
            rating_config_version=row["rating_config_version"],
            filed_at=_parse_dt(row["filed_at"]),
            reason=row["reason"],
            disputed_dimensions=_json_list(row["disputed_dimensions"]),
            state=AppealState(row["state"]),
            disputed_rating=snapshot,
            resolved_at=_parse_dt(row["resolved_at"]) if row["resolved_at"] else None,
            resolved_by=row["resolved_by"],
            resolution_note=row["resolution_note"],
        )
    except (ValidationError, ValueError):
        return None


def _json_list(raw: str | None) -> list[str]:
    """读一个 JSON 字符串数组。坏了就退回空表——这一列是**给界面看的
    提示信息**（表头原文、申诉涉及的维度），不是事实数据本身。"""
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except ValueError:
        return []
    return [str(v) for v in value] if isinstance(value, list) else []


def _json_dict(raw: str | None) -> dict[str, Any]:
    """同上，读一个对象。"""
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _existing_students(
    conn: sqlite3.Connection, student_ids: Iterable[str]
) -> dict[str, bool]:
    """这些学号里哪些已经在名册里。一次查完，别在循环里逐条查。"""
    ids = [s for s in dict.fromkeys(student_ids) if s]
    if not ids:
        return {}
    found: dict[str, bool] = {}
    # 分批：SQLite 默认的变量上限是 999，一个 5000 行的班直接撞上。
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        marks = ",".join("?" * len(chunk))
        for row in conn.execute(
            f"SELECT student_id FROM students WHERE student_id IN ({marks})", chunk
        ):
            found[row["student_id"]] = True
    return found


def _student_ids_of(rows: Sequence[ImportRow]) -> list[str]:
    return [
        r.matched_student_id or r.norm_student_id
        for r in rows
        if r.matched_student_id or r.norm_student_id
    ]


def _delete_academic_records(
    conn: sqlite3.Connection, student_id: str,
    term: Term | None, course_id: str,
) -> int:
    """删掉某生某学期某门课的**已有成绩记录**，返回删了几条。

    ★ 「覆盖」的执行者（见 `confirm_import` 里那段）。课程号不在列里，
    它在 `payload` JSON 里——所以只能在 Python 里比对，不能纯 SQL。

    ⚠️ 坏载荷**安静跳过**：这里是在一次导入的写事务里，
    为一条读不出来的旧行让整批 500，比留下一条谁也看不见的脏数据更糟。
    读不出来的行由 `unreadable_record_rows()` 单独报出来。
    """
    if term is None:
        return 0
    rows = conn.execute(
        "SELECT record_id, payload FROM student_records"
        " WHERE kind = 'academic' AND student_id = ?"
        " AND term_year = ? AND term_half = ?",
        (student_id, term.year, term.half),
    ).fetchall()
    doomed: list[str] = []
    for row in rows:
        try:
            payload = json.loads(row["payload"])
        except (ValueError, TypeError):
            continue
        if isinstance(payload, dict) and payload.get("course_id") == course_id:
            doomed.append(row["record_id"])
    for record_id in doomed:
        conn.execute("DELETE FROM student_records WHERE record_id = ?", (record_id,))
    return len(doomed)


def _create_student_from_row(
    conn: sqlite3.Connection, row: ImportRow, now: datetime
) -> str:
    """给「名册外」的行建一个学生。返回新建的学号。

    ★ 用 `norm_student_id` 而不是 `raw_student_id`：这是**落进名册**的值，
    它要能被下一次导入匹配上。存原始形态的话，下一次同一个学号会再次
    「名册外」，老师得永远手工点下去。
    """
    student_id = row.norm_student_id or row.raw_student_id or ""
    conn.execute(
        "INSERT INTO students (student_id, name, created_at, updated_at)"
        " VALUES (?,?,?,?) ON CONFLICT(student_id) DO NOTHING",
        (student_id, row.raw_name or row.norm_name or "", _iso(now), _iso(now)),
    )
    return student_id


def _record_for_import_row(
    row: ImportRow, batch: ImportBatch, now: datetime
) -> AcademicRecord:
    """一行成绩 → 一条 `AcademicRecord`。

    ★ 一律 `VERIFIED` + 记下 `verified_by`：老师点「确认本批」就是
    **教师确认最终成绩**。这正是契约那句「学科成绩只接受 `FinalGrade`、
    不接受 `GradingResult`」在导入路径上的落地——凭据
    `final_grade_ref` 指向具体的批次和行号，事后可以查到是老师确认的哪一行。
    """
    term = batch.term
    if term is None:                    # pragma: no cover - confirm_import 已挡
        raise ValueError("成绩批次必须绑定学期")
    score = row.score
    if score is None:
        raise ValueError("这一行没有成绩")
    return AcademicRecord(
        record_id=uuid.uuid4().hex,
        student_id=row.matched_student_id or row.norm_student_id or "",
        term=term,
        source=batch.default_source,
        verification=VerificationStatus.VERIFIED,
        verified_by=batch.confirmed_by or batch.created_by,
        verified_at=now,
        course_id=batch.course_id or "",
        score_100=score,
        final_grade_ref=f"import:{batch.import_id}:{row.row_number}",
    )


def _course_from_row(row: sqlite3.Row) -> CourseRecord:
    return CourseRecord(
        course_id=row["course_id"], name=row["name"], code=row["code"],
        term_year=row["term_year"], term_half=row["term_half"],
        created_at=_parse_dt(row["created_at"]),
    )


def _state_of(raw: str) -> IngestState:
    """把库里的状态串转回枚举。

    认不出来（比如从新版本降级回来）就退回 `FAILED`——
    **不能让它抛异常**：一份状态串坏掉的文档不该让整个列表接口 500，
    那样老师连别的文档都看不到。
    """
    try:
        return IngestState(raw)
    except ValueError:
        return IngestState.FAILED


def _doc_from_row(row: sqlite3.Row) -> KBDocument:
    state = _state_of(row["state"])
    doc = SourceDoc(
        doc_id=row["doc_id"], course_id=row["course_id"], kind=row["kind"],
        filename=row["filename"], uri=row["uri"], size_bytes=row["size_bytes"],
        uploaded_at=_parse_dt(row["uploaded_at"]),
        parsed=state is IngestState.READY,
    )
    return KBDocument(
        doc=doc, state=state, progress=row["progress"], error=row["error"],
        chunk_count=row["chunk_count"], attempts=row["attempts"],
        note=row["note"],
    )


def _chunk_from_row(row: sqlite3.Row) -> Chunk:
    return Chunk(
        chunk_id=row["chunk_id"], doc_id=row["doc_id"],
        course_id=row["course_id"], ordinal=row["ordinal"], text=row["text"],
        locator=row["locator"], page=row["page"], char_len=row["char_len"],
        chapter=row["chapter"], term=row["term"],
    )


def _iso_redaction(report: RedactionReport | None) -> str | None:
    """脱敏留痕。`None`（没走到脱敏那一步）与 `passed=False` 是**两件事**，
    都用 `NULL` 表示的话就分不清"没脱敏"和"被拦下了"。"""
    return None if report is None else report.model_dump_json()


def _decode_payload(row: sqlite3.Row, model: type[_T]) -> tuple[_T | None, str | None]:
    """读 `generated_json` 并还原成模型。返回 `(对象, 失败原因)`。

    ★ **不抛异常**——纪律同 `_state_of`：一行坏数据不该让整个列表接口 500，
    那样老师连别的周都看不到。但也**不能像 `_state_of` 那样退回默认值**：
    `LessonPlan` 没有安全的兜底值（见 `LESSON_PAYLOAD_VERSION` 的说明），
    所以这里返回 `None` + 原因，由调用方**计数并报出来**。

    `payload_version` 参与判断：版本比我们认识的**新**，说明这个库被更新的
    版本写过又降级回来了——那是有意义的诊断信息，不是"JSON 坏了"。
    """
    version = row["payload_version"]
    if version != LESSON_PAYLOAD_VERSION:
        return None, (
            f"载荷版本 {version} 与当前 {LESSON_PAYLOAD_VERSION} 不一致"
            + ("（库被更新的版本写过，现在降级了）" if version > LESSON_PAYLOAD_VERSION
               else "（老版本写的，需要迁移）")
        )
    try:
        return model.model_validate_json(row["generated_json"]), None
    except ValidationError as exc:
        return None, f"JSON 解析失败：{exc.error_count()} 处校验错误"


def _lesson_record_from_row(row: sqlite3.Row) -> tuple[LessonRecord | None, str | None]:
    """教案行 → `LessonRecord`（**含两版**）。

    ⚠️ `edited_json` 单独解析、**单独容错**：老师的编辑坏掉时，
    **生成版仍然要能用**——把整行丢掉等于"老师的心血和模型产出一起没了"。
    编辑版解析失败就退化成 `edited=None`（语义正好是"没有可用的编辑版"），
    并在原因里说明。
    """
    generated, why = _decode_payload(row, LessonPlan)
    if generated is None:
        return None, why

    edited: LessonPlan | None = None
    edited_why: str | None = None
    raw_edited = row["edited_json"]
    if raw_edited is not None:
        try:
            edited = LessonPlan.model_validate_json(raw_edited)
        except ValidationError as exc:
            # 不返回失败——生成版是好的，记录照给
            edited_why = f"编辑版解析失败（已退回生成版）：{exc.error_count()} 处校验错误"
    try:
        record = LessonRecord(
            lesson_id=row["lesson_id"], course_id=row["course_id"],
            week=row["week"], generated=generated, edited=edited,
            # ⚠️ v3 之前写的行**没有这一列**，而 `_migrate()` 的降级早退
            #    （`current >= SCHEMA_VERSION` 时 return）意味着"库里是 v3、
            #    代码是 v2"这种降级状态下这一列**不存在**。
            #    所以按名字读要兜住 `IndexError`，退回 `None`（= 不知道）。
            #    不兜的话降级回去的盒子会在**列教案**这一步就 500。
            source_topic=_row_get(row, "source_topic"),
        )
    except ValidationError as exc:
        return None, f"记录组装失败：{exc.error_count()} 处校验错误"
    return record, edited_why


def _effective_plan_from_row(row: sqlite3.Row) -> CoursePlan | None:
    """课程规划的**生效版本**：老师改过教学日历就用改过的那一版。

    同 `LessonRecord.effective` 的纪律（`edited` 优先于 `generated`）。

    ⚠️ `edited_json` **解析失败不能让整份规划消失**：那会让老师看到
    "这门课还没有整门课规划"，然后去点「生成整门课规划」——而那份规划
    其实好好地躺在库里。退回生成版，坏行由 `unreadable_course_plan_rows()`
    报出来。
    """
    generated, _ = _decode_payload(row, CoursePlan)
    if generated is None:
        return None
    raw = _row_get(row, "edited_json")
    if raw is None:
        return generated
    try:
        return CoursePlan.model_validate_json(raw)
    except ValidationError:
        return generated


#: 生成时用的目标编号写法：`O-1`、`O-2`…（见 `edge/lesson.py` 的组装处）。
_OUTCOME_ID_RE = re.compile(r"O-(\d+)")


def max_outcome_number(ids: Iterable[str]) -> int:
    """这些 id 里符合 `O-<数字>` 写法的最大编号；一个都没有就是 `0`。

    不符合约定的写法（手改过、以后换了前缀）**不参与取 max**，但调用方
    仍然要把它们当"已占用"——否则 `int("手写的目标")` 会当场炸。
    """
    highest = 0
    for oid in ids:
        matched = _OUTCOME_ID_RE.fullmatch(oid)
        if matched:
            highest = max(highest, int(matched.group(1)))
    return highest


def _next_outcome_id(plan: CoursePlan, floor: int = 0) -> str:
    """给新加的学习目标挑一个**不会撞车、也不会顶掉历史记录**的编号。

    ## 为什么是 `max + 1`，不是 `len + 1`

    从 `O-1,O-2,O-3` 里删掉 `O-2` 之后，`len + 1` 给出的是 `O-3`——
    而 `O-3` 还在。撞号的后果见 `add_course_plan_outcome` 的 docstring
    （考核项的引用会同时指着两个目标，**不报错**）。

    只认 `O-<数字>`；别的写法不参与取 max，但仍然算"已占用"。
    最后的 `while` 是兜底：算出个已经被占的候选就往上找到空位为止。

    ## ★ `floor`：教案**历史上**引用过的最大编号

    光看计划里现存的 id 是不够的。`O-1, O-2` 里删掉 `O-2`（最后一条），
    剩下 `{O-1}` → `max + 1 = 2` → 新目标又叫 `O-2`。

    而**已经生成的教案里那份 `outcomes` 拷贝还留着 `O-2`**
    （删计划里的目标不动它们，见 `delete_course_plan_outcome`），
    `coverage_from_lessons` 会把它折进 `covered_outcome_ids`。于是这个
    从没讲过的新目标**看起来已经讲过了**：覆盖条上多算一个，逐周提示词的
    「已覆盖，禁止重复」清单里多一条 `O-2`——模型于是不再安排它。
    **不报错，只是这个目标永远轮不到被讲。**

    所以调用方把"教案引用过的最大编号"传进来当**下界**
    （`add_course_plan_outcome` 自己从 `effective_lessons` 折）。
    编号只增不减：删掉的目标留下的号**不会被回收**。
    """
    taken = {o.outcome_id for o in plan.outcomes}
    candidate = max(max_outcome_number(taken), floor) + 1
    while f"O-{candidate}" in taken:
        candidate += 1
    return f"O-{candidate}"


def _weights_total(items: Sequence[AssessmentItem]) -> float:
    """权重合计。**只是给老师看一眼的数**，不是约束。

    `round(…, 4)` 是挡浮点噪声：`0.3 + 0.15 + 0.5` 会得到
    `0.9500000000000001`，接口上回这么一个数、页面上再乘以 100，
    就成了"合计 95.00000000000001%"。生成时均分也是 `round(…, 4)`。
    """
    return round(sum(a.weight for a in items), 4)


def _row_get(row: sqlite3.Row, key: str) -> str | None:
    """按列名取值，**列不存在时返回 `None`** 而不是抛 `IndexError`。

    给"代码比库老"（降级）和"库比代码老"（还没迁移）这两种状态一个统一的出口。
    """
    try:
        return row[key]
    except IndexError:
        return None


def _job_from_row(row: sqlite3.Row) -> LessonJob:
    return LessonJob(
        job_id=row["job_id"], course_id=row["course_id"], week=row["week"],
        kind=row["kind"], state=_job_state_of(row["state"]), attempts=row["attempts"],
        error=row["error"], created_at=_parse_dt(row["created_at"]),
        updated_at=_parse_dt(row["updated_at"]),
    )


def _job_state_of(raw: str) -> JobState:
    """同 `_state_of`：认不出来退回 `FAILED`，**不抛异常**。

    退回 `FAILED` 而不是 `PENDING` 是**故意的**：退回 `PENDING` 会让一条
    状态串坏掉的任务被 `claim_next_lesson_job()` 重新认领——
    在一个可能已经跑过 16 次的批量里，这意味着**无限重跑**。
    """
    try:
        return JobState(raw)
    except ValueError:
        return JobState.FAILED


_SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS courses (
    course_id   TEXT PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    code        TEXT,
    term_year   INTEGER NOT NULL DEFAULT 0,
    term_half   INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS documents (
    doc_id      TEXT PRIMARY KEY,
    course_id   TEXT NOT NULL REFERENCES courses(course_id),
    kind        TEXT NOT NULL,
    filename    TEXT NOT NULL,
    uri         TEXT NOT NULL,
    size_bytes  INTEGER NOT NULL DEFAULT 0,
    uploaded_at TEXT NOT NULL,
    state       TEXT NOT NULL,
    progress    REAL NOT NULL DEFAULT 0,
    error       TEXT,
    chunk_count INTEGER NOT NULL DEFAULT 0,
    attempts    INTEGER NOT NULL DEFAULT 0,
    mime        TEXT,
    note        TEXT,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_documents_state  ON documents(state, uploaded_at);
CREATE INDEX IF NOT EXISTS idx_documents_course ON documents(course_id);

CREATE TABLE IF NOT EXISTS chunks (
    chunk_id  TEXT PRIMARY KEY,
    doc_id    TEXT NOT NULL REFERENCES documents(doc_id),
    course_id TEXT NOT NULL,
    ordinal   INTEGER NOT NULL,
    text      TEXT NOT NULL,
    locator   TEXT NOT NULL,
    page      INTEGER,
    char_len  INTEGER NOT NULL DEFAULT 0,
    chapter   TEXT,
    term      TEXT
);
CREATE INDEX IF NOT EXISTS idx_chunks_course ON chunks(course_id, doc_id, ordinal);
CREATE INDEX IF NOT EXISTS idx_chunks_doc    ON chunks(doc_id, ordinal);

CREATE TABLE IF NOT EXISTS embeddings (
    chunk_id TEXT PRIMARY KEY REFERENCES chunks(chunk_id),
    dim      INTEGER NOT NULL,
    vec      BLOB NOT NULL
);
"""


# ⚠️ 全部是 `CREATE ... IF NOT EXISTS`——见 `_migrate()` 里那段警告，
#    "重跑幂等"这个保证**只在这种语句下成立**。
_SCHEMA_V2 = """
CREATE TABLE IF NOT EXISTS course_plans (
    plan_id         TEXT PRIMARY KEY,
    course_id       TEXT NOT NULL,
    total_weeks     INTEGER NOT NULL DEFAULT 16,
    payload_version INTEGER NOT NULL,
    generated_json  TEXT NOT NULL,
    -- NULL = 老师**还没看过**这一版。见 `edit_lesson()` 的说明：
    -- 不能用"两份相等"表示没改过——"看过、改完正好相同"是另一回事。
    edited_json     TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_course_plans_course ON course_plans(course_id, created_at);

CREATE TABLE IF NOT EXISTS lessons (
    lesson_id       TEXT PRIMARY KEY,
    course_id       TEXT NOT NULL,
    plan_id         TEXT,
    week            INTEGER NOT NULL,
    payload_version INTEGER NOT NULL,
    generated_json  TEXT NOT NULL,
    edited_json     TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    UNIQUE (course_id, week)
);
CREATE INDEX IF NOT EXISTS idx_lessons_course ON lessons(course_id, week);

CREATE TABLE IF NOT EXISTS lesson_jobs (
    job_id      TEXT PRIMARY KEY,
    course_id   TEXT NOT NULL,
    plan_id     TEXT,
    week        INTEGER NOT NULL,
    kind        TEXT NOT NULL,
    state       TEXT NOT NULL,
    attempts    INTEGER NOT NULL DEFAULT 0,
    error       TEXT,
    -- 脱敏留痕。被闸门拦下的任务要能说清"拦的是哪一条"——
    -- 只说"生成失败"，排查的人只能上盒子猜。
    redaction_json TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_lesson_jobs_state ON lesson_jobs(state, week);

-- ★ 同一门课的同一周**最多只能有一个在飞的任务**。
--   没有它的话，"再点一次生成整门课"会把 16 周全排第二遍——
--   每一遍都是一次约 14 500 输入 token 的云端调用，白花钱还互相覆盖。
--   用**部分索引**：已结束（succeeded/failed）的任务不参与唯一性，
--   所以失败之后可以重新入队。
CREATE UNIQUE INDEX IF NOT EXISTS uq_lesson_jobs_inflight
    ON lesson_jobs(course_id, week, kind)
    WHERE state IN ('pending', 'running');
"""


# ── v3：教案记住"我是按哪个主题生成的" ──────────────────────────────
#
# ★★ 这是**全项目第一处 `ALTER TABLE`**，所以下面三条必须一起看：
#
# ① `BEGIN;` / `COMMIT;` **写在脚本字符串内部**，不是包在 Python 那边。
#    `executescript()` 在执行前会隐式 COMMIT 掉当前事务，所以在 `_migrate()`
#    里写 `with conn:` 是没用的。这两句在这里的作用是：ALTER 跑到一半崩了
#    （断电、进程被杀），事务回滚、`PRAGMA user_version` 仍停在 2，
#    下次启动从头再来一遍。**这才是"重跑幂等"在 v3 上的等价物**——
#    没有它，第二次启动会撞上 `duplicate column name: source_topic`
#    然后**永远卡在启动失败**，而库里已经有这一列了。
#
# ② 列可空、**没有默认值**。`NULL` 的语义是"**不知道**这一周是按哪个主题
#    生成的"（v3 之前生成的教案），调用方不许猜。见 `LessonRecord.source_topic`。
#
# ③ 老行一条都不会动：SQLite 的 `ADD COLUMN` 是 O(1) 的元数据操作，
#    不重写表。盒上现有的教案（数据结构 14 周等）在迁移后原样可用。
_SCHEMA_V3 = """
BEGIN;
ALTER TABLE lessons ADD COLUMN source_topic TEXT;
COMMIT;
"""


# ── v4：学生库与评级（PRD 6.6 / 第 7 章）────────────────────────────
#
# ★★ 全部是 `CREATE ... IF NOT EXISTS`（含索引），**没有 `ALTER`**。
#    所以下面第 ① 条就够了，不需要 v3 那套脚本内事务——"重跑幂等"
#    在这种语句下是**免费**的（见 `_migrate()` 开头的警告）。
#    `tests/test_rating_store.py` 里有一条测试逐句剥掉注释来钉这一点：
#    谁哪天往这里加了 `ALTER`，它会红。
#
# ① 这个库开了 `PRAGMA foreign_keys=ON`（见 `Store.conn`），所以下面写出来的
#    `REFERENCES` 是**真的会拦人**的，不是装饰。
_SCHEMA_V4 = """
-- ① 学生名册。「学号命中 + 姓名不一致 → 待确认」靠它当权威名册。
CREATE TABLE IF NOT EXISTS students (
    student_id    TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    class_name    TEXT,
    major         TEXT,
    enrolled_year INTEGER,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_students_class ON students(class_name, student_id);
CREATE INDEX IF NOT EXISTS idx_students_name  ON students(name);

-- ② 四维记录：**一张表 + kind + payload**，不是四张表。
--    那九个基类字段（record_id/student_id/term/source/verification/
--    verified_by/verified_at/evidence_uri/note）在四维里**逐字相同**，
--    四张表 = 抄四遍，将来给基类加一个字段就是四次 ALTER TABLE。
--    仓里已有 JSON 载荷的先例（lessons + LESSON_PAYLOAD_VERSION）。
--
-- ★ `payload` 只存**维度特有字段的增量**，不存整个模型。否则 student_id/term
--   会同时活在列和 JSON 里——那是第二个真相来源，改了这边忘了那边就开始漂。
--
-- ★ 这里**只放已经接受的记录**。名册外/姓名不符/重复的行待在 import_rows 里，
--   老师确认那一刻才落进来。未解析的行绝不进真相表：`verified_only` 默认是
--   False，它们一旦落库就会在**默认配置下被计入**，那正是「静默接受」。
CREATE TABLE IF NOT EXISTS student_records (
    record_id       TEXT PRIMARY KEY,
    student_id      TEXT NOT NULL REFERENCES students(student_id),
    kind            TEXT NOT NULL,          -- academic|position|activity|award
    term_year       INTEGER NOT NULL,
    term_half       INTEGER NOT NULL,
    source          TEXT NOT NULL,
    verification    TEXT NOT NULL DEFAULT 'unverified',
    verified_by     TEXT,
    verified_at     TEXT,
    evidence_uri    TEXT,
    note            TEXT,
    payload         TEXT NOT NULL,
    payload_version INTEGER NOT NULL,
    -- 导入留痕。
    -- ★ 故意**不加外键**：加了它，删掉一个未确认的批次会被已落成的记录挡住。
    import_id       TEXT,
    import_row      INTEGER,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_records_student
    ON student_records(student_id, term_year, term_half, kind);
CREATE INDEX IF NOT EXISTS idx_records_import ON student_records(import_id);

-- ③ 导入批次。「老师确认后整批一次置 VERIFIED」的锚点。
--    ★ 没有这一层的话，`_RecordBase.verification` 默认 UNVERIFIED，而
--      `RatingConfig.verified_only` 打开时未核验记录不计分——老师辛辛苦苦
--      导完一个班、评级还是 0，那是**静默失败**。
CREATE TABLE IF NOT EXISTS import_batches (
    import_id        TEXT PRIMARY KEY,
    kind             TEXT NOT NULL,          -- roster|scores（只有这两类）
    filename         TEXT NOT NULL,
    stored_path      TEXT NOT NULL,          -- 相对 data_dir：改列映射要重解析
    column_map       TEXT,                   -- 老师给的列名映射 JSON
    detected_columns TEXT,                   -- 表头原文 JSON list，给映射界面用
    state            TEXT NOT NULL,
    -- ★★ `course_id` **不带 REFERENCES**，这是刻意的一处不对称——
    --    同表的 `students` 引用都写了外键，唯独这里不写。
    --    加了外键，`Store.delete_course()` 在删一门有评级记录的课时会撞上
    --    约束失败，把知识库的删课流程整个打回原形（那是老师天天用的路径）。
    --    `course_plans.course_id` / `lessons.course_id` 也都是裸列，照抄它们。
    --    `tests/test_rating_store.py::test_course_id_has_no_foreign_key` 钉住这一点。
    course_id        TEXT,
    term_year        INTEGER,
    term_half        INTEGER,
    default_source   TEXT NOT NULL DEFAULT 'teacher',
    total_rows       INTEGER NOT NULL DEFAULT 0,
    created_by       TEXT,
    created_at       TEXT NOT NULL,
    confirmed_at     TEXT,
    confirmed_by     TEXT,
    note             TEXT
);
CREATE INDEX IF NOT EXISTS idx_import_batches_state ON import_batches(state, created_at);

-- ④ 解析出来的每一行。★ 老师的复核台面；确认之前这里是唯一的数据。
CREATE TABLE IF NOT EXISTS import_rows (
    row_id          TEXT PRIMARY KEY,
    import_id       TEXT NOT NULL,
    row_number      INTEGER NOT NULL,        -- 原文件行号，报错要指得到
    raw_student_id  TEXT,
    raw_name        TEXT,
    norm_student_id TEXT,
    norm_name       TEXT,
    normalized      INTEGER NOT NULL DEFAULT 0,  -- 归一化是否**改变了**值（留痕）
    match_state     TEXT NOT NULL,
    matched_student_id   TEXT,               -- 学号命中的学生
    suggested_student_id TEXT,               -- 名册外但姓名唯一命中时的**建议**，不许自动采纳
    resolution      TEXT NOT NULL DEFAULT 'pending',
    payload         TEXT,                    -- 该行的成绩 JSON；名册行为 NULL
    record_id       TEXT,                    -- 落成的记录；没落成就是 NULL
    message         TEXT,                    -- 给老师看的那一句
    UNIQUE (import_id, row_number)
);
CREATE INDEX IF NOT EXISTS idx_import_rows_pending
    ON import_rows(import_id, resolution, match_state);

-- ⑤ 申诉。这一版只做**教师侧代录**。
CREATE TABLE IF NOT EXISTS rating_appeals (
    appeal_id             TEXT PRIMARY KEY,
    student_id            TEXT NOT NULL REFERENCES students(student_id),
    term_year             INTEGER NOT NULL,
    term_half             INTEGER NOT NULL,
    rating_config_version TEXT NOT NULL,
    filed_at              TEXT NOT NULL,
    filed_by              TEXT,
    reason                TEXT NOT NULL,
    disputed_dimensions   TEXT NOT NULL DEFAULT '[]',
    state                 TEXT NOT NULL DEFAULT 'open',
    -- ★★ 申诉发起那一刻的评级**快照**（不可变）。
    --    申诉是**法律事件**，要回答的是「学生提出异议的那一刻，数字是多少」；
    --    而读接口的重算是「现在是多少」。申诉期间老师又核验了一条记录，
    --    重算就会变，学生被冻结时看到的数字就再也找不回来了。
    --    同教案的「两版留痕」：留一份不可变的历史版本来对照，
    --    但**永远不把它当当前值对外**。
    disputed_rating       TEXT,
    resolved_at           TEXT,
    resolved_by           TEXT,
    resolution_note       TEXT,
    updated_at            TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_appeals_student
    ON rating_appeals(student_id, term_year, term_half);
CREATE INDEX IF NOT EXISTS idx_appeals_open
    ON rating_appeals(student_id, term_year, term_half)
    WHERE state IN ('open', 'under_review');

-- ⑥ 评级配置的**版本历史**——不可变。
--    ★★ 配置必须版本化，这才是「改版之后还能回溯」的答案：重算一个
--       student@term 要得到与当初一致的结果，得同时满足 ①记下了用的是哪一版
--       （CompositeRating.config_version / RatingAppeal.rating_config_version
--       本来就有）②**那一版还在**。所以「保存配置」永远是**新增一行**，
--       旧的 payload 逐字节不动，is_active 挪到新行上。
CREATE TABLE IF NOT EXISTS rating_configs (
    version    TEXT PRIMARY KEY,
    payload    TEXT NOT NULL,
    created_at TEXT NOT NULL,
    created_by TEXT,
    note       TEXT,
    is_active  INTEGER NOT NULL DEFAULT 0
);
-- ★ 部分唯一索引：同时**只能有一版 active**。仓里已有先例
--   （uq_lesson_jobs_inflight）。没有它，两次并发「保存配置」会留下两个
--   active，之后算出来的评级用的是哪一版就说不清了。
CREATE UNIQUE INDEX IF NOT EXISTS uq_rating_config_active
    ON rating_configs(is_active) WHERE is_active = 1;
"""


_SCHEMA_V5 = """
-- ── v5：飞书私聊作答（2026-10-13）─────────────────────────────────
-- 形态：**学生主动私聊机器人**作答。为什么不是机器人推题：
-- 实测确认**机器人不能主动私聊**（见 `工智助手-盒子实测`），
-- 于是"推题"这个动作只能由学生发起。设计与取舍见
-- `实施计划-M2-课堂私聊作答.md` §3.5。
--
-- ★ 全部 CREATE ... IF NOT EXISTS（含索引），没有 ALTER —— "重跑幂等"
--   和 v1/v2 是同一个免费的保证，不需要 _SCHEMA_V3 那套脚本内事务。

-- ① 飞书身份绑定。
--    ★ 老师和学生**共用一张表**：两者的形状完全一样
--      （open_id ↔ 一个内部 id），分两张表就是把绑定逻辑抄两遍，
--      将来改一处漏一处。用 role 区分。
--    ⚠️ `open_id` 是**应用级 + 租户内**的：换一所学校 = 换一个应用
--      = 映射全部重建。这是每校部署时都要做一次的，不是缺陷。
CREATE TABLE IF NOT EXISTS feishu_bindings (
    open_id      TEXT PRIMARY KEY,
    role         TEXT NOT NULL,             -- teacher|student
    subject_id   TEXT NOT NULL,
    subject_name TEXT,                      -- 飞书给的显示名，只用于显示
    -- ★ 默认 pending：学生自报的学号一律等老师确认。
    --   照评级模块那条纪律——「建议挂到谁」从不自动采纳。
    state        TEXT NOT NULL DEFAULT 'pending',
    bound_at     TEXT NOT NULL,
    confirmed_at TEXT,
    confirmed_by TEXT,                      -- 确认人的老师 open_id
    note         TEXT
);
CREATE INDEX IF NOT EXISTS idx_bindings_subject ON feishu_bindings(role, subject_id);
CREATE INDEX IF NOT EXISTS idx_bindings_state   ON feishu_bindings(role, state);

-- ② 题目本体。★ `answer` 一列**绝不许出现在给学生的任何响应里**
--    （契约层用 StudentQuestion 从类型上堵死了这条路）。
CREATE TABLE IF NOT EXISTS quiz_questions (
    question_id   TEXT PRIMARY KEY,
    kind          TEXT NOT NULL,             -- single_choice|multi_choice|true_false
    stem          TEXT NOT NULL,
    options       TEXT NOT NULL,             -- JSON list
    answer        TEXT NOT NULL,
    explanation   TEXT,
    -- ★ 列与 `QuizQuestion` **逐字对齐**（单个 kp_id，不是列表）：
    --   契约里就是一个知识点，列里塞个 JSON 列表等于凭空发明一种形状。
    kp_id         TEXT,
    source_doc_id TEXT,
    time_limit_s  INTEGER,
    created_at    TEXT NOT NULL
);

-- ③ 一次出题。
CREATE TABLE IF NOT EXISTS quiz_sessions (
    session_id  TEXT PRIMARY KEY,
    -- ★ 按**班级**而不是课程：一个班可能有多位老师上不同的课，
    --   而"现在该答哪道题"是班级级别的问题。
    class_name  TEXT NOT NULL,
    -- ★ `course_id` **不带 REFERENCES**，与 import_batches.course_id
    --   同一个理由：加了外键，`Store.delete_course()` 删一门有过课堂
    --   记录的课就会撞约束失败，把知识库的删课流程打回原形（老师天天用的路径）。
    course_id   TEXT,
    question_id TEXT NOT NULL,
    created_by  TEXT NOT NULL,               -- ★ 出题老师的 open_id，追责要用
    created_at  TEXT NOT NULL,
    closed_at   TEXT                         -- 非 NULL = 已关闭
);
-- ★★ 「一个班同时只有一道活跃题」的落地。
--    用**部分唯一索引**，不是应用层"先查再写"：
--    后者是 TOCTOU —— 两位老师同时出题会双双查到"没有活跃题"、
--    然后双双写入，于是两道题同时活跃，学生答哪道看运气。
--    索引让第二条 INSERT 直接撞约束，**并发在库这一层就被挡住**。
--    ⚠️ 不能写成表级 `UNIQUE (class_name) WHERE ...`：
--      SQLite 的表级约束**不接受 WHERE**，必须独立的 CREATE UNIQUE INDEX。
CREATE UNIQUE INDEX IF NOT EXISTS uq_quiz_active_per_class
    ON quiz_sessions(class_name) WHERE closed_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_quiz_sessions_class
    ON quiz_sessions(class_name, created_at);

-- ④ 作答。
--    ★ `student_id` **可空**：学生可能在绑定之前就答题了，
--      那时候我们**不知道是谁**。这份作答要留着（不然他答了等于没答），
--      但**不判对错、不计入统计** —— 不知道是谁，就别给他判分。
--      等老师确认绑定后，它才升级成 StudentResponse（回填 student_id）。
CREATE TABLE IF NOT EXISTS quiz_responses (
    response_id       TEXT PRIMARY KEY,
    session_id        TEXT NOT NULL,
    question_id       TEXT NOT NULL,
    student_id        TEXT,                  -- NULL = 还没归属
    open_id           TEXT NOT NULL,
    raw_answer        TEXT NOT NULL,
    normalized        TEXT,                  -- 归一后的答案，留痕
    -- ★ 三态：NULL=未判 / 0=答错 / 1=答对。
    --   「未判」和「答错」必须分得开：混成一样的后果是未绑定的作答
    --   被当成"答错"计入正确率，于是班里凭空多出一个答错的人。
    is_correct        INTEGER,
    answered_at       TEXT NOT NULL,
    feishu_message_id TEXT NOT NULL
);
-- ★ 幂等：飞书事件是「至少一次」，同一条消息会重推。
--   官方明确说**不要用 `event_id`**（老文档 §5.1 第 3 条），用 `message_id`。
CREATE UNIQUE INDEX IF NOT EXISTS uq_quiz_response_msg
    ON quiz_responses(feishu_message_id);
-- ★ 一个学生对一道题**只有一条作答**（首次为准）。
--   用户 2026-10-12 定「一次一道活跃题」，重答规则当时留给产品定；
--   这里按**推荐默认**落地：不允许重答。
--   ⚠️ 要改成允许重答 = 删掉这个索引（一行迁移），
--     但要同时想清楚「哪一条算数」——不然统计里会多出重复作答。
CREATE UNIQUE INDEX IF NOT EXISTS uq_quiz_response_once
    ON quiz_responses(session_id, open_id);
CREATE INDEX IF NOT EXISTS idx_quiz_responses_session
    ON quiz_responses(session_id, answered_at);
CREATE INDEX IF NOT EXISTS idx_quiz_responses_student
    ON quiz_responses(session_id, student_id);
"""
