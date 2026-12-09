import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  Alert,
  App as AntdApp,
  Button,
  Card,
  Col,
  Divider,
  Drawer,
  Empty,
  Form,
  Input,
  InputNumber,
  List,
  Modal,
  Progress,
  Row,
  Segmented,
  Select,
  Space,
  Spin,
  Statistic,
  Table,
  Tag,
  Tooltip,
  Typography,
} from 'antd'
import type { ColumnsType } from 'antd/es/table'
import {
  CalendarOutlined,
  DeleteOutlined,
  DownloadOutlined,
  EditOutlined,
  FileTextOutlined,
  PlusOutlined,
  ReloadOutlined,
  ThunderboltOutlined,
} from '@ant-design/icons'

import {
  ApiError,
  AssessmentItem,
  CoursePlan,
  CourseRecord,
  CoverageState,
  JobState,
  LessonJob,
  LessonList,
  LessonPlan,
  LessonRecord,
  LessonStatus,
  addOutcome,
  commitOutcomeRewrite,
  deleteOutcome,
  exportLesson,
  createCoursePlan,
  deleteCoursePlan,
  deleteLesson,
  draftSlide,
  enqueueWeeks,
  fetchCoursePlan,
  fetchCourses,
  fetchLesson,
  fetchLessonMarkdown,
  fetchLessonStatus,
  fetchLessons,
  patchAssessmentWeights,
  patchCoursePlan,
  rewriteOutcome,
  saveLesson,
} from '../api'
// ★ 「等了多久」那三个小工具 2026-10-07 搬到 `src/useTick.ts` 了——侧边栏的
// 任务队列面板要用同一套算法（尤其是「解析不出来返回 0 而不是 NaN」那条）。
import { elapsedSeconds, humanSeconds, useTick } from '../useTick'

/** 有任务在跑时的轮询间隔。
 *
 * ★ 只在**真有活干**的时候轮询（同知识库页）：无脑 setInterval 会让空转的
 * 页面每几秒打一次盒子。而教案这边更该省——一次生成是一次**云端调用**，
 * 轮询本身不花钱，但盒子还同时在跑 OCR 和向量化。
 */
const POLL_MS = 4000

/** 一次点「生成课程教学计划」的默认周数。高校一学期基本就是 16 周。 */
const DEFAULT_WEEKS = 16

/** 课程教学计划那个任务的 kind。
 *  ★ 必须和 `contracts/lesson.py` 的 `COURSE_PLAN_KIND` 一致（2026-10-04 从那两个
 *  Python 副本上移到 contracts，TS 这边只能继续手写——跨语言的常量没法共享）。 */
const PLAN_KIND = 'course_plan'

/** 一次规划调用的预期耗时（秒）。盒子上实测 16–52 秒。 */
const PLAN_SECONDS = 45

const JOB_STATE: Record<JobState, { color: string; text: string; busy: boolean }> = {
  pending: { color: 'default', text: '排队中', busy: true },
  running: { color: 'processing', text: '生成中', busy: true },
  succeeded: { color: 'success', text: '已生成', busy: false },
  failed: { color: 'error', text: '失败', busy: false },
}

/** 对齐缺口的五种。**键是契约里的字面量**（`edge/audit.py` 的 `GAP_KINDS`）。
 *
 * ★ 键集合必须**恰好**等于 `GAP_KINDS`——少了页面就显示英文枚举值。
 *   `tests/test_frontend_contract_drift.py` 把这件事钉死了。
 */
const GAP_TEXT: Record<string, string> = {
  outcome_not_assessed: '有目标没有任何考核项覆盖',
  outcome_not_measurable: '有目标没写清楚要考到什么程度',
  assessment_orphan: '有考核项没挂到任何目标上',
  level_mismatch: '考核的认知层级与目标对不上',
  level_undeclared: '有考核项没说考到什么程度',
}

/** 认知层级的中文名。认不出来就原样显示，**不猜**。
 *
 * ★ 键集合必须**恰好**等于后端的 `VerbLevel`——
 *   `tests/test_frontend_contract_drift.py` 钉着这件事。
 *   少一个键，页面上就会出现 `evaluate` 这种英文枚举值。
 */
const LEVEL_TEXT: Record<string, string> = {
  remember: '记忆',
  understand: '理解',
  apply: '应用',
  analyze: '分析',
  evaluate: '评价',
  create: '创造',
}

/** 能出题考的层级。★ 和 `edge/audit.py` 的 `MEASURABLE_FROM` 是**同一个界**——
 *  两边都不能出题考的那两层正是「记忆」和「理解」。
 *  ⚠️ 它只在对比框的下拉里用来**提示 + 禁用保存**，真正的把关在后端
 *     （`is_measurable`，提交时 422）。前端的判断只是不让老师白点一次。 */
const MEASURABLE_LEVELS = ['apply', 'analyze', 'evaluate', 'create']

/** ★ 对齐审计面板的开关。**2026-10-04 起关掉**：老师用不上它。
 *
 *  它查的是「学习目标 ↔ 考核项」的结构性缺口，三条都是**模型填报的对应关系**
 *  自己的毛病（目标没被考、考核是孤儿、层级比目标低）。对老师的实际工作
 *  ——生成计划、逐周出教案、导出讲义——**没有任何一步需要看这个数**，
 *  而它每次都摆在计划页最上面。
 *
 *  `false` = 不渲染。**代码整块留着**（`AlignmentPanel` + `GAP_TEXT` + 测试），
 *  因为：
 *    ① 本目录**不在 git 下**，删了就真没了；
 *    ② 后端的 `alignment` 一直在算（读时重算，纯函数不花钱），数据也在，
 *       想开回来只要把这里改成 `true` 重新构建；
 *    ③ `tests/test_frontend_contract_drift.py` 还盯着 `GAP_TEXT` / `LEVEL_TEXT`
 *       两张表和后端对不对得上——面板不渲染，这两张表的漂移守卫照样有效。
 *
 *  ⚠️ 隐藏的只有**面板**。学习目标那一行的「这个说法没法直接考」标签和
 *     「重新改写」按钮**不归它管**（那是 `o.measurable`，见 §2.3），照常显示。 */
const SHOW_ALIGNMENT_PANEL = false

function levelText(level: string | null): string {
  // ★ `null` = **模型没写这一项**，不是"老师没填"。说「未申报」像是在
  //   追究老师的责任，而他什么都没漏填。
  if (!level) return '没写明'
  return LEVEL_TEXT[level] ?? level
}

/** 把异常翻成一句能显示的话。`hint` 是后端特意写的「下一步做什么」。 */
function describe(e: unknown): string {
  if (e instanceof ApiError) {
    return e.hint ? `${e.message}。${e.hint}` : e.message
  }
  return e instanceof Error ? e.message : String(e)
}

export default function Lesson() {
  const { message, modal } = AntdApp.useApp()

  const [status, setStatus] = useState<LessonStatus | null>(null)
  const [courses, setCourses] = useState<CourseRecord[]>([])
  const [courseId, setCourseId] = useState<string | undefined>(undefined)
  const [plan, setPlan] = useState<CoursePlan | null>(null)
  const [list, setList] = useState<LessonList | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  // 整门课规划
  const [weeks, setWeeks] = useState(DEFAULT_WEEKS)

  // ── 编辑教学日历 ────────────────────────────────────────────────
  // ★ 改的都是**本地草稿**：开关一打开就把当前日历抄一份进来，点「保存」
  //   才发请求，点「取消」直接丢掉。直接拿 `plan` 当编辑对象的话，老师
  //   改到一半点取消，页面上显示的是改过的值、而库里没改——**两边不一致
  //   而且不报错**，下次刷新才发现"我的改动没了"。
  const [calEditing, setCalEditing] = useState(false)
  const [calWeeks, setCalWeeks] = useState(DEFAULT_WEEKS)
  const [calTopics, setCalTopics] = useState<Record<number, string>>({})

  // 批量选择
  const [picked, setPicked] = useState<number[]>([])

  // ★ 本批生成了哪些周。**进度条的分母只能来自这里**（我们自己记的），
  //   不能用后端的 `pending`——那是「所有还没跑完的」，老师中途再点一次就变了，
  //   分母一变，进度条会**往回退**，看起来像出了问题。
  const [batch, setBatch] = useState<number[]>([])

  // 详情抽屉
  const [detail, setDetail] = useState<LessonPlan | null>(null)
  const [detailWeek, setDetailWeek] = useState<number | null>(null)
  const [editedBefore, setEditedBefore] = useState(false)
  const [detailOpen, setDetailOpen] = useState(false)
  const [saving, setSaving] = useState(false)
  const [preview, setPreview] = useState<string | null>(null)
  const [tab, setTab] = useState<'edit' | 'preview'>('edit')
  // 表单实例在 EditForm 里（它按周次 key 重挂载，initialValues 才可靠）。
  // 抽屉头部那个「保存修改」要跨组件触发它，所以拿一个 ref 接住它的提交函数。
  const submitRef = useRef<() => void>(() => undefined)

  // ── 学习目标一键改写 ────────────────────────────────────────────
  // ★ 对比框里的新句**是可以改的**（老师不一定要模型给的那一版），所以它
  //   必须是一份**草稿状态**，不能直接把服务端的返回值渲染进框里——
  //   那样老师改的字会立刻被下一次渲染覆盖掉。
  // ★ `original` 单独留着：它是提交时那个乐观锁 `base_statement`——必须填
  //   **预览时看到的那一句**，不能填老师改后的那一句（那等于把锁拆了）。
  const [rewriting, setRewriting] = useState<string | null>(null)
  const [draft, setDraft] = useState<{
    outcomeId: string
    original: string
    statement: string
    verbLevel: string
    warning: string | null
  } | null>(null)
  const [savingRewrite, setSavingRewrite] = useState(false)

  // 对比框里选中的那一档能不能保存。★ 这只是**提前告知**，真正的把关在后端
  //   （`is_measurable`，提交时 422）——前端算这一下，只是为了别让老师
  //   填完句子、点了保存，才吃一个「这一档不行」。
  const draftLevelOk = draft ? MEASURABLE_LEVELS.includes(draft.verbLevel) : false

  // ── 老师直接改规划：加 / 删目标、改权重 ──────────────────────────
  // ★ 权重和日历一样是**本地草稿**（见上面 `calEditing` 那段注释）：老师在
  //   输入框里改的是草稿，点「保存权重」才发请求。直接改 `plan` 的话，
  //   改到一半没保存，页面上显示的是新值、库里是旧值——**两边不一致还不报错**。
  const [newStatement, setNewStatement] = useState('')
  const [newLevel, setNewLevel] = useState('apply')
  const [addingOutcome, setAddingOutcome] = useState(false)
  const [deletingOutcome, setDeletingOutcome] = useState<string | null>(null)
  //: `item_id → 百分比`（**整数**）。只放**改过**的那些，没碰过的项不进来。
  const [weightDraft, setWeightDraft] = useState<Record<string, number>>({})
  const [savingWeights, setSavingWeights] = useState(false)

  const load = useCallback(async () => {
    if (!courseId) {
      setPlan(null)
      setList(null)
      setLoading(false)
      return
    }
    try {
      const [s, p, l] = await Promise.all([
        fetchLessonStatus(),
        fetchCoursePlan(courseId),
        fetchLessons(courseId),
      ])
      setStatus(s)
      setPlan(p.plan)
      setList(l)
      setError(null)
      // ★ 每次成功重拉都丢掉权重草稿：页面上的值必须来自**刚拿到的** `plan`。
      //   留着旧草稿的话，计划被重新生成过（`A-1…` 全变）时，页面上会显示
      //   一批挂在旧编号上的数字，而保存时后端 409——`load()` 之后
      //   草稿本来就该作废（同「关掉抽屉即弃稿」那条规矩）。
      setWeightDraft({})
    } catch (e) {
      setError(describe(e))
    } finally {
      setLoading(false)
    }
  }, [courseId])

  useEffect(() => {
    fetchCourses()
      .then((r) => {
        setCourses(r.courses)
        // 一门课都没传过资料时不要自动选中——选了个空课程，老师看到的是
        // 「还没有整门课规划」加一个生成按钮，而他并没有想给这门课排课
        // （以前这里会渲染出一整页「缺 16 周」，现在没规划不显示周次表了，
        //   但"替老师随便选一门课"这件事本身还是不该做）
        if (r.courses.length === 1) setCourseId(r.courses[0].course_id)
      })
      .catch((e) => setError(describe(e)))
    fetchLessonStatus()
      .then(setStatus)
      .catch(() => undefined)
    setLoading(false)
  }, [])

  useEffect(() => {
    load()
  }, [load])

  // 有任务在跑就轮询。★ 依赖是 `pending` 这个**数字**而不是整个 list，
  // 否则每次轮询回来的新对象都会重建定时器，间隔会被无限推迟。
  const pending = list?.pending ?? 0
  const running = (list?.jobs ?? []).some(
    (j) => j.state === 'pending' || j.state === 'running',
  )
  const shouldPoll = pending > 0 || running

  useEffect(() => {
    if (!shouldPoll) return undefined
    const t = setInterval(load, POLL_MS)
    return () => clearInterval(t)
  }, [shouldPoll, load])

  // 这一周的任务状态。一周可能有多条历史任务（失败后重排），取**新的那条**。
  const jobOf = useMemo(() => {
    const m = new Map<number, LessonJob>()
    for (const j of list?.jobs ?? []) {
      if (j.kind !== 'lesson') continue
      m.set(j.week, j) // 后端按 created_at 升序回，后写的覆盖前面的
    }
    return (week: number) => m.get(week)
  }, [list])

  const lessonOf = useMemo(() => {
    const m = new Map((list?.lessons ?? []).map((r) => [r.week, r]))
    return (week: number) => m.get(week)
  }, [list])

  // ── 整门课规划那条任务 ────────────────────────────────────────
  // ★ 规划**也是异步的**（202 + worker），而规划没生成完之前
  //   `plan` 一直是 `null`——页面会原样停在那个「还没有规划 + 生成按钮」的空状态上。
  //   老师等三十秒看不到任何变化，只能怀疑自己没点上。所以要**从任务列表里**
  //   把这条找出来，明说「正在生成」。
  const planJob = useMemo(() => {
    const jobs = (list?.jobs ?? []).filter((j) => j.kind === PLAN_KIND)
    // `list_jobs` 是按 `week, rowid` 排的，而规划任务的 `week` 存的是总周数
    // （改过周数就不单调了），所以不能靠数组顺序取"最新那条"。
    // ISO 时间串按字典序排 == 按时间排（都是 UTC），排序后再取末尾。
    const sorted = [...jobs].sort((a, b) => a.created_at.localeCompare(b.created_at))
    return sorted.length > 0 ? sorted[sorted.length - 1] : undefined
  }, [list])

  const planInFlight =
    planJob?.state === 'pending' || planJob?.state === 'running'

  // ── 本批逐周生成的进度 ────────────────────────────────────────
  const lessonJobs = (list?.jobs ?? []).filter((j) => j.kind === 'lesson')
  const runningWeek = lessonJobs.find((j) => j.state === 'running')?.week
  const queuedWeeks = lessonJobs.filter((j) => j.state === 'pending').length

  const batchTotal = batch.length
  const batchDone = batch.filter((w) => lessonOf(w)).length
  const batchFailedWeeks = batch.filter(
    (w) => !lessonOf(w) && jobOf(w)?.state === 'failed',
  )
  // ★★ 「还在跑」= 最新那条任务还是 pending/running 的周。
  //   **不能**写成「还没有教案的周」：老师生成完这一批、过一会儿把第 2 周
  //   删掉，那一周就永远补不上了，进度条会**一直卡在 15/16 且不会消失**——
  //   看起来像还在跑，而它其实早停了。判断依据必须是任务状态，不是结果。
  const batchInFlight = batch.filter((w) => {
    const s = jobOf(w)?.state
    return s === 'pending' || s === 'running'
  })
  const batchSettled = batchTotal - batchInFlight.length
  const batchActive = batchInFlight.length > 0

  // 数字要会动（见 `useTick`）。有任务在跑时才开。
  useTick(planInFlight || runningWeek !== undefined)

  // 换课程就清掉——上一门课的批次进度挂在另一门课上毫无意义。
  // ★ 日历草稿同理，而且更危险：留着的话老师在新课程上点「保存」，
  //   发过去的是**上一门课的主题**，而请求的 course_id 是新的。
  useEffect(() => {
    setBatch([])
    setCalEditing(false)
    setCalTopics({})
  }, [courseId])

  // ★ 列表接口给的是**两版**（`generated` + `edited`），没有拼好的
  //   `effective`——服务端只给了一个 `effective_is_edited` 告诉前端取哪版。
  //   折算和导出用的都是它，页面上显示的也必须是它：老师在列表里看到的
  //   知识点个数，得和导出的 pptx 一致
  const effectiveOf = (rec: LessonRecord): LessonPlan =>
    rec.effective_is_edited && rec.edited ? rec.edited : rec.generated

  const available = status?.available ?? false
  const totalWeeks = list?.total_weeks ?? DEFAULT_WEEKS

  const weeksRange = useMemo(
    () => Array.from({ length: totalWeeks }, (_, i) => i + 1),
    [totalWeeks],
  )

  // 这一周教学日历上的主题。
  // ★ 空串和"日历上根本没有这一项"是**同一件事**：生成时两样都会被后端
  //   挡下来（`enqueue_lessons` 的 `or ""`）。所以这里统一收成一个判据，
  //   免得三处调用各写各的、其中一处漏了 `.trim()`。
  const topicOf = (w: number) => (plan?.schedule?.[String(w)] ?? '').trim()

  // ★ 没有主题的周**生成不出来**（接口层 409 拦）。与其等老师点了
  //   「生成全部缺失」才弹一句错，不如现在就把是哪几周列出来——
  //   周数改大之后新增的那几周正是这样，而它们看起来和别的周**一模一样**。
  const noTopicWeeks = weeksRange.filter((w) => !topicOf(w))

  // ── 动作 ──────────────────────────────────────────────────────

  function showError(e: unknown) {
    message.error({ content: describe(e), duration: 8 })
  }

  async function doCreatePlan() {
    if (!courseId) return
    setBusy(true)
    try {
      const r = await createCoursePlan(courseId, weeks)
      if (!r.created) {
        message.info(r.note ?? '这门课已有规划，未重新生成。')
      } else {
        message.success('正在生成课程教学计划，大约半分钟，页面会自动刷新')
      }
      await load()
    } catch (e) {
      showError(e)
    } finally {
      setBusy(false)
    }
  }

  // ── 学习目标一键改写 ──────────────────────────────────────────

  /** 预览：请模型把这一条目标换个写法，然后弹对比框。
   *
   * ★ 每一行都能点（不只判错的那条），所以这既可能是「修一个错误」，
   *   也可能只是「换一种说法」——两种都只要改写，不要重排课程。
   * ★ **不落库、也不自动重试**：这一步是一次云端调用，重试就是重花钱。
   *   失败就让老师自己再点——那也比我们背着他花两次钱好。
   * ★ 3–10 秒。**不要**给它套 `busy`（那会把整页的按钮都禁掉）——
   *   只让这一个按钮转圈。
   */
  async function doRewrite(outcomeId: string) {
    if (!courseId) return
    setRewriting(outcomeId)
    try {
      const r = await rewriteOutcome(courseId, outcomeId)
      setDraft({
        outcomeId,
        original: r.original.statement,
        statement: r.proposed.statement,
        // ★ 模型给的层级可能仍然不可考（那种情况后端会带 `warning`）。
        //   这时默认落在「应用」上：框里的下拉一共六个层级，老师选了下面两层
        //   我们会拦住不让保存（见 `draftLevelOk`）。默认给一个能存的值，
        //   免得他改完句子才发现存不了。
        verbLevel: r.proposed.measurable ? r.proposed.verb_level : 'apply',
        warning: r.warning,
      })
    } catch (e) {
      showError(e)
    } finally {
      setRewriting(null)
    }
  }

  /** 保存改写后的目标。后端会**重算**并返回 `alignment`——面板虽然关着
   *  （`SHOW_ALIGNMENT_PANEL`），这个字段照算不误，哪天开回来就是最新的。
   *  页面上一切照旧走 `load()` 重拉，见下面那句注释。 */
  async function doCommitRewrite() {
    if (!courseId || !draft) return
    setSavingRewrite(true)
    try {
      const r = await commitOutcomeRewrite(courseId, draft.outcomeId, {
        statement: draft.statement.trim(),
        verb_level: draft.verbLevel,
        // ★ 填的是**预览时看到的那一句**（`draft.original`），不是框里这句。
        //   填框里那句的话，乐观锁就永远对得上——等于没有锁。
        base_statement: draft.original,
      })
      setDraft(null)
      message.success(r.note || '已保存。')
      // ⚠️ 这里**必须**重拉：落库的是后端重算后的审计，页面上还有目标列表
      //   和各处对 `outcome_id` 的引用，让 `load()` 一次性对齐最稳。
      //   （周次表/教案列表的刷新也靠它——见本函数上方对「旧措辞」的说明。）
      await load()
    } catch (e) {
      // ★ 409 有两种：这门课有任务在飞，或**预览之后计划被人改过**
      //   （`base_statement` 对不上）。两种都意味着**这个框里的新句已经
      //   无处可写**——后端给的下一步也是「刷新页面重新改写一次」。
      //   那就把框关掉并重拉：留着它只会让老师对着一个存不进去的框反复点保存。
      if (e instanceof ApiError && e.status === 409) {
        setDraft(null)
        await load()
      }
      showError(e)
    } finally {
      setSavingRewrite(false)
    }
  }

  /** 加一条学习目标。★ **不可测量的说法也收**（后端如此，见 `addOutcome`）——
   *  老师可能先加一句占位、回头再改。拦他的话页面上没有别的地方能安放它。 */
  async function doAddOutcome() {
    if (!courseId) return
    const statement = newStatement.trim()
    if (!statement) return
    setAddingOutcome(true)
    try {
      const r = await addOutcome(courseId, {
        statement,
        verb_level: newLevel,
      })
      setNewStatement('')
      message.success(r.note || '已加进计划。')
      await load()
    } catch (e) {
      showError(e)
    } finally {
      setAddingOutcome(false)
    }
  }

  /** 删一条学习目标。
   *
   * ★★ 删之前**用本地的 `plan.assessments` 算出哪几项考核会被挂空**，并写进
   *   确认框。页面上唯一会报警的对齐面板是关着的（`SHOW_ALIGNMENT_PANEL`），
   *   而「覆盖目标」那栏又把失效的 id 渲染得和有效的一样——不在这儿说，
   *   老师点完「删除」没有任何提示，要到导出教学大纲时才发现考核挂空了。
   */
  async function doDeleteOutcome(outcomeId: string) {
    if (!courseId || !plan) return
    const target = plan.outcomes.find((o) => o.outcome_id === outcomeId)
    const orphans = plan.assessments.filter((a) =>
      a.covers_outcome_ids.includes(outcomeId),
    )
    modal.confirm({
      title: `删掉学习目标 ${outcomeId}？`,
      content: (
        <Space direction="vertical" size={8} style={{ width: '100%' }}>
          <Typography.Text>{target?.statement}</Typography.Text>
          {orphans.length > 0 ? (
            <Typography.Text type="danger">
              {orphans.map((a) => a.item_id).join('、')} 原来挂在它上面，
              删掉之后这几项考核就没在考任何目标了。这一步找不回来，
              要重新安排得重新生成课程教学计划。
            </Typography.Text>
          ) : (
            <Typography.Text type="secondary">
              没有考核项挂在它上面。
            </Typography.Text>
          )}
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            已经生成的教案不受影响（那里面记的是当时讲过的内容）。
          </Typography.Text>
        </Space>
      ),
      okText: orphans.length > 0 ? `删掉，${orphans.length} 项考核会挂空` : '删掉',
      okButtonProps: { danger: true },
      cancelText: '算了',
      onOk: async () => {
        setDeletingOutcome(outcomeId)
        try {
          const r = await deleteOutcome(courseId, outcomeId)
          message.success(r.note || '已删除。')
          await load()
        } catch (e) {
          showError(e)
        } finally {
          setDeletingOutcome(null)
        }
      },
    })
  }

  /** 保存权重。**只传改过的那些**。
   *
   * ⚠️ 页面按**百分比整数**填，传输一律**小数**——`/100` 只在这一个地方做。
   * ★ 前端**不校验合计等于 100%**（用户口径：只提醒、不拦），后端也不改数。
   */
  async function doSaveWeights() {
    if (!courseId || !plan) return
    const patch: Record<string, number> = {}
    for (const [itemId, pct] of Object.entries(weightDraft)) {
      const stored = plan.assessments.find((a) => a.item_id === itemId)
      if (!stored) continue
      const value = Math.round(pct) / 100
      if (Math.abs(value - stored.weight) > 1e-9) patch[itemId] = value
    }
    if (Object.keys(patch).length === 0) {
      setWeightDraft({})
      return
    }
    setSavingWeights(true)
    try {
      const r = await patchAssessmentWeights(courseId, patch)
      message.success(r.note || '已保存。')
      await load()
    } catch (e) {
      // ★ 409 = 有任务在飞，或**编号对不上**（计划被重新生成过）。
      //   两种都意味着这批数已经无处可写，后端也说了"刷新页面"。
      //   把草稿丢掉并重拉：留着它只会让老师对着一个存不进去的框反复点保存。
      if (e instanceof ApiError && e.status === 409) {
        setWeightDraft({})
        await load()
      }
      showError(e)
    } finally {
      setSavingWeights(false)
    }
  }

  async function doDeletePlan() {
    if (!courseId) return
    const n = (list?.lessons ?? []).length
    modal.confirm({
      title: '删掉这门课的课程教学计划？',
      content: (
        <Space direction="vertical" size={8} style={{ width: '100%' }}>
          <Typography.Text>
            删掉之后学习目标、考核项和教学日历都没了，要重新生成一份规划，
            才能再生成每周的教案。
          </Typography.Text>
          {n > 0 && (
            // ⚠️ 这一句必须**在确认框里**、必须说清"包括改过的内容"。
            //    老师最可能失去的不是那 12 周生成结果，而是他熬时间改过的那几处，
            //    而"删掉教案"这句话读起来很容易被理解成只删系统生成的部分。
            <Typography.Text type="danger">
              已经生成的 {n} 周教案会一起删掉，包括你在「编辑」里改过的内容。
              这一步找不回来。
            </Typography.Text>
          )}
        </Space>
      ),
      okText: n > 0 ? `删掉规划和 ${n} 周教案` : '删掉规划',
      // 按钮上就写着会删几周——老师点下去之前不用回忆确认框里说了什么
      okButtonProps: { danger: true },
      cancelText: '算了',
      onOk: async () => {
        setBusy(true)
        try {
          const r = await deleteCoursePlan(courseId)
          message.success(
            r.deleted_lessons > 0
              ? `已删除规划，连同 ${r.deleted_lessons} 周教案。`
              : '已删除规划。',
          )
          setBatch([])      // 上一批的进度条挂在已经不存在的东西上
          await load()
        } catch (e) {
          showError(e)
        } finally {
          setBusy(false)
        }
      },
    })
  }

  async function doEnqueue(target: number[]) {
    if (!courseId || target.length === 0) return
    setBusy(true)
    try {
      const r = await enqueueWeeks(courseId, target)
      const parts = [`${r.added} 周已排队`]
      if (r.skipped.length > 0) {
        // ★ 如实说清楚被忽略的是哪几周。老师连点两次时，静默忽略会让他
        //   以为「排了两遍」——那是两倍的钱
        parts.push(`第 ${r.skipped.join('、')} 周已在队列里，没有重复排`)
      }
      message.success(parts.join('；'))
      setPicked([])
      // ★ 记下这一批，进度条才有分母（见 `batch` 的注释）。
      //   用 `skipped` 里的周**不**算进去：它们这次没被排上（多半是上次
      //   点了还没跑完），算进来的话进度条永远差着那几周到不了 100%。
      const started = target.filter((w) => !r.skipped.includes(w))
      setBatch((b) => Array.from(new Set([...b, ...started])))
      await load()
    } catch (e) {
      showError(e)
    } finally {
      setBusy(false)
    }
  }

  function confirmGenerateAll() {
    const target = list?.missing_weeks ?? []
    if (target.length === 0) {
      message.info('每一周都已有教案了')
      return
    }
    // ★ 每周一次云端调用（16–52 秒）。16 周是十几分钟——**必须先说清楚**，
    //   不能让老师以为点一下就好了，然后在页面上刷新十几次
    modal.confirm({
      title: `生成 ${target.length} 周的教案？`,
      content: (
        <>
          <p>
            第 {target.join('、')} 周。每一周都要调用一次云端模型，
            大约需要 {Math.ceil(target.length * 0.6)}–{target.length} 分钟。
          </p>
          <p style={{ marginBottom: 0 }}>
            <Typography.Text type="secondary">
              生成期间可以关掉页面，任务在系统里继续跑。
            </Typography.Text>
          </p>
        </>
      ),
      okText: '开始生成',
      cancelText: '再想想',
      onOk: () => doEnqueue(target),
    })
  }

  /** 有教案的周：重新生成这一周。
   *
   * 它和「生成」是**同一个动作**（都是 `enqueue_weeks`），分开只是因为
   * 老师的心智不一样：一个是"还没有，去生成"，一个是"这一周不对，再来一遍"。
   * 而后者是**又一次云端调用**，所以必须过一次确认框。
   */
  function doRegenerate(week: number) {
    const rec = lessonOf(week)
    modal.confirm({
      title: `重新生成第 ${week} 周的教案？`,
      content: (
        <Space direction="vertical" size={8} style={{ width: '100%' }}>
          <Typography.Text>
            要重新调用一次云端模型，通常 16–52 秒。生成期间可以关掉页面。
          </Typography.Text>
          {/* ⚠️ 只在**真改过**的时候才说这一句。每次都挂上的话，老师会以为
              自己改的东西迟早会丢——然后不敢点，或者干脆不改了。
              ★ 这不是新引入的行为：`save_lesson` 的 upsert 本来就会把
              `edited_json` 清掉（重新生成的内容和上一版完全不同，
              旧的编辑记录挂在它上面只会算错人工修改率）。 */}
          {rec?.effective_is_edited && (
            <Typography.Text type="danger">
              你在这一周「编辑」里改过的内容会被换成新生成的版本，找不回来。
            </Typography.Text>
          )}
        </Space>
      ),
      okText: '重新生成',
      cancelText: '取消',
      onOk: () => doEnqueue([week]),
    })
  }

  // ── 编辑教学日历 ──────────────────────────────────────────────

  function startEditCalendar() {
    if (!plan) return
    const draft: Record<number, string> = {}
    for (const w of weeksRange) draft[w] = topicOf(w)
    setCalTopics(draft)
    setCalWeeks(totalWeeks)
    setCalEditing(true)
  }

  /** 关掉编辑态。**草稿不保存**——下次打开时会重新抄一份当前的日历。 */
  function cancelEditCalendar() {
    setCalEditing(false)
  }

  async function applyCalendar(drop: boolean) {
    if (!courseId) return
    setBusy(true)
    try {
      // ★ 只发**改过且非空**的周。局部合并是后端保证的，前端也得配合：
      //   把没改的周一起发过去，等于把"页面上显示的值"当成"老师的意图"——
      //   万一这个页面是几分钟前打开的（别人刚改过），就会把新值覆盖回去，
      //   而且两边的提示都是"保存成功"。
      const patch: Record<number, string> = {}
      for (const w of weeksRange) {
        const text = (calTopics[w] ?? '').trim()
        if (text && text !== topicOf(w)) patch[w] = text
      }
      const body: { total_weeks?: number; schedule?: Record<number, string> } = {}
      if (calWeeks !== totalWeeks) body.total_weeks = calWeeks
      if (Object.keys(patch).length > 0) body.schedule = patch

      const r = await patchCoursePlan(courseId, body, drop)
      // ★ 后端的 `note` 已经把"删了哪几周、哪几周要重新生成"写好了，
      //   原样显示——老师不用自己去周次表里找那几行橙标签。
      message.success({ content: r.note || '教学日历已保存。', duration: 8 })
      setCalEditing(false)
      setBatch([])  // 掉到课表外的周可能还在这一批里，进度条挂在不存在的东西上了
      setPicked((p) => p.filter((w) => w <= r.total_weeks))
      await load()
    } catch (e) {
      showError(e)
    } finally {
      setBusy(false)
    }
  }

  function saveCalendar() {
    if (!courseId || !plan) return

    // ⚠️ 清空一格 = «这一周不要主题»，而后端只允许 1..30 周**且每周都要有主题**
    //    （想去掉一周得把周数改小）。所以这里**明说挡住**，不能默默不发：
    //    默默不发的话老师看着输入框是空的、以为清掉了，刷新一下主题又回来了。
    const cleared = weeksRange.filter(
      (w) => !(calTopics[w] ?? '').trim() && topicOf(w) !== '',
    )
    if (cleared.length > 0) {
      message.error(
        `第 ${cleared.join('、')} 周原本有主题，不能改成空的。` +
          '不想讲这一周的话，请把上面的周数改小——那会连它的教案一起删掉。',
      )
      return
    }

    const changedTopics = weeksRange.filter(
      (w) => (calTopics[w] ?? '').trim() !== topicOf(w),
    )
    const weeksChanged = calWeeks !== totalWeeks
    if (!weeksChanged && changedTopics.length === 0) {
      message.info('教学日历没有改动。')
      return
    }

    // ★ 改小之前**自己在本地算出会删掉哪几周**：不是为了省一次请求，
    //   而是确认框里必须点得出周次。等后端 409 回来再弹框的话，中间那一秒
    //   页面是卡住的，而且老师看到的是一句错误提示，不是一个可以点"算了"的选择。
    const dropping =
      weeksChanged && calWeeks < totalWeeks
        ? (list?.lessons ?? [])
            .filter((r) => r.week > calWeeks)
            .map((r) => r.week)
            .sort((a, b) => a - b)
        : []

    if (dropping.length === 0) {
      void applyCalendar(false)
      return
    }

    modal.confirm({
      title: `改成 ${calWeeks} 周，会删掉第 ${dropping.join('、')} 周的教案`,
      content: (
        <Space direction="vertical" size={8} style={{ width: '100%' }}>
          <Typography.Text>
            第 {dropping.join('、')} 周会掉到新课表外面。这些教案留着会继续算进
            「已覆盖」，后面几周就会去回避不再讲的内容，所以必须一起删掉。
          </Typography.Text>
          {/* ⚠️ 同「删除规划」：必须说清"包括你改过的内容"。老师最可能失去的
              不是那几周生成结果，而是他熬时间改过的那几处。 */}
          <Typography.Text type="danger">
            这 {dropping.length} 周的教案会一起删掉，包括你在「编辑」里改过的内容。
            这一步找不回来。
          </Typography.Text>
          {changedTopics.length > 0 && (
            <Typography.Text type="secondary">
              另外有 {changedTopics.length} 周的主题会一起改掉。
            </Typography.Text>
          )}
        </Space>
      ),
      okText: `改成 ${calWeeks} 周`,
      okButtonProps: { danger: true },
      cancelText: '算了',
      onOk: () => applyCalendar(true),
    })
  }

  async function openDetail(week: number) {
    if (!courseId) return
    try {
      const r = await fetchLesson(courseId, week)
      // ★ 编辑的是**生效版本**：老师改过就用改过的，没改过就是生成的那份。
      //   直接拿 `generated` 会让老师第二次进来时看到自己改的东西不见了
      const effective = r.effective_is_edited ? r.edited! : r.generated
      setDetail(effective)
      setDetailWeek(week)
      setEditedBefore(r.effective_is_edited)
      setPreview(null)
      setTab('edit')
      setDetailOpen(true)
    } catch (e) {
      showError(e)
    }
  }

  // ★ 值由 EditForm 传进来：表单实例在它那儿（见 submitRef 的注释）。
  //   校验已经由 `validateFields` 在调用前做掉了，这里拿到的一定是合法的值。
  async function doSave(values: Partial<LessonPlan>) {
    if (!courseId || detailWeek === null || !detail) return
    setSaving(true)
    try {
      // ⚠️ 拼回去的必须是**完整的 LessonPlan**：`citations` 是必填且非空的，
      //    表单里没有这个字段，漏掉它后端会 422（而老师会以为保存坏了）
      await saveLesson(courseId, detailWeek, {
        ...detail,
        ...values,
        week: detailWeek,
        course_id: courseId,
      })
      // ★ 2026-10-07 改：旧句是「后面几周会按你改过的内容避开重复的知识点」，
      //   它对**已经生成**的后面几周**不成立**——那些周不会自动跟着变。
      //   覆盖本来就只有**下一次生成**时才被读进去（`LessonRecord.effective`）。
      //   老师按旧句理解，会以为改完就生效了，然后在课堂上发现第 5 周还在讲
      //   他刚删掉的知识点。宁可说清「要重新生成一遍」。
      message.success(
        '已保存。已经生成的那几周不会自动跟着变；以后重新生成时，才会按你改过的内容避开重复的知识点。',
      )
      setEditedBefore(true)
      await load()
    } catch (e) {
      showError(e)
    } finally {
      setSaving(false)
    }
  }

  async function doPreview() {
    if (!courseId || detailWeek === null) return
    setTab('preview')
    if (preview !== null) return
    try {
      const r = await fetchLessonMarkdown(courseId, detailWeek)
      setPreview(r.markdown)
    } catch (e) {
      showError(e)
    }
  }

  async function doDelete(week: number) {
    if (!courseId) return
    modal.confirm({
      title: `删掉第 ${week} 周的教案？`,
      content: '删掉之后这一周的知识点不再算作「已覆盖」，后面几周会重新讲它。',
      okText: '删除',
      okButtonProps: { danger: true },
      cancelText: '取消',
      onOk: async () => {
        try {
          await deleteLesson(courseId, week)
          message.success('已删除')
          if (detailWeek === week) setDetailOpen(false)
          await load()
        } catch (e) {
          showError(e)
        }
      },
    })
  }

  async function doExport(week: number, fmt: string) {
    if (!courseId) return
    try {
      await exportLesson(courseId, week, fmt)
    } catch (e) {
      showError(e)
    }
  }

  // ── 表格 ──────────────────────────────────────────────────────

  const columns: ColumnsType<number> = [
    {
      title: '周次',
      // ⚠️⚠️ **这一列不能写 `dataIndex`**。表的行**就是周次本身**（`number`，
      //   见 `dataSource={weeksRange}` 与 `rowKey={(w) => w}`），不是对象。
      //   antd 有 `dataIndex` 时会去取 `record.week` → `(5).week` → `undefined`，
      //   于是整列渲染成「第  周」——数字没了，而且**不报错**。
      //   （下面几列本来就没写 dataIndex，所以它们一直是对的。
      //     这是它们唯一的差别，也是这个 bug 藏得住的原因。）
      width: 90,
      render: (w: number) => <Typography.Text strong>第 {w} 周</Typography.Text>,
    },
    {
      title: '主题',
      width: 200,
      render: (w: number) => {
        if (calEditing) {
          return (
            <Input
              size="small"
              value={calTopics[w] ?? ''}
              placeholder="给这一周填个主题"
              onChange={(e) =>
                setCalTopics((m) => ({ ...m, [w]: e.target.value }))
              }
            />
          )
        }
        const topic = topicOf(w)
        return topic || <Typography.Text type="secondary">—</Typography.Text>
      },
    },
    {
      title: '状态',
      width: 200,
      render: (w: number) => {
        const rec = lessonOf(w)
        const job = jobOf(w)
        if (rec) {
          // ★★ `job` 在这里**也必须看**。原先有教案就 `return`，于是正在
          //    「重新生成」的那一周照旧写着「已生成」——而那个按钮**只**
          //    出现在有教案的周上，也就是说**它自己的动作永远是隐形的**。
          //    2026-10-03 在盒子上撞出来的：老师点完重新生成，页面上唯一的
          //    反馈是周次表顶上那条进度提示，而它是组件状态、**一刷新就没了**；
          //    剩下的信号只有这一列，他看完 16 行全是「已生成」。
          //    接着去点「删除规划」被 409 拦住（那条提示已经改成点名周次了），
          //    而原来的提示让他"等状态变成「已生成」"——它现在就是「已生成」。
          // ⚠️ 只在 pending/running 时显示：跑完 `job` 是 succeeded、教案也换成
          //    新版了，还挂着「重新生成中」的话那个标签永远擦不掉。
          const regenState =
            job?.state === 'pending' || job?.state === 'running' ? job.state : null
          return (
            <Space size={4} wrap>
              <Tag color="success">已生成</Tag>
              {/* ★ 只说「改过」，不说「一不一样」：`edited` 非空只代表老师
                  看过并保存过。改完正好和生成版相同是**一次通过**，
                  是有意义的信号，不是没改 */}
              {rec.effective_is_edited && <Tag color="blue">已人工修改</Tag>}
              {/* ★★ 「需重新生成」= 这一周的教学日历主题**改过了**，而教案还是
                  按旧主题生成的（后端比 `source_topic` 比出来的，不是猜的）。
                  ⚠️ 老教案（v3 之前生成的）`source_topic` 是 `null`，后端**不标**——
                     猜"老教案都过期"会让老师把十几周全重生成一遍。
                  ★ 这个标签**只是提示**，不挡任何操作：过期的教案继续参与
                     "已覆盖"折算（已知局限，见交付说明），重不重生成由老师定。 */}
              {rec.stale && (
                <Tooltip title="这一周的主题改过了，教案还是按旧主题生成的">
                  <Tag color="orange">需重新生成</Tag>
                </Tooltip>
              )}
              {regenState && (
                <Tooltip
                  title={
                    '这一周正在重新生成，页面上现在显示的还是旧教案。'
                    + '跑完会换成新生成的那一版，这期间在「编辑」里存的改动会被覆盖掉。'
                  }
                >
                  <Tag color={JOB_STATE[regenState].color}>
                    {regenState === 'pending' ? '重新生成排队中' : '重新生成中'}
                  </Tag>
                </Tooltip>
              )}
            </Space>
          )
        }
        if (job) {
          const s = JOB_STATE[job.state]
          return (
            <Tooltip title={job.error ?? ''}>
              <Tag color={s.color}>{s.text}</Tag>
              {job.state === 'failed' && job.error && (
                <Typography.Text type="danger" style={{ fontSize: 12 }}>
                  {job.error.slice(0, 40)}
                  {job.error.length > 40 ? '…' : ''}
                </Typography.Text>
              )}
            </Tooltip>
          )
        }
        return <Tag>未生成</Tag>
      },
    },
    {
      title: '知识点',
      width: 90,
      render: (w: number) => {
        const rec = lessonOf(w)
        return rec ? effectiveOf(rec).knowledge_points.length : '—'
      },
    },
    {
      title: '操作',
      render: (w: number) => {
        const rec = lessonOf(w)
        // ⚠️ 没有主题的周**生成按钮要禁用**，并说清为什么。
        //    后端也会拦（409），但让老师点下去再弹一句错，他会以为"这一周坏了"；
        //    禁用 + 一句「先填主题」才是能照着做的。
        const noTopic = !topicOf(w)
        return (
          <Space size={4} wrap>
            <Button
              size="small"
              type={rec ? 'default' : 'primary'}
              icon={rec ? <EditOutlined /> : undefined}
              loading={busy}
              disabled={!rec && noTopic}
              onClick={() => (rec ? openDetail(w) : doEnqueue([w]))}
            >
              {rec ? '查看 / 编辑' : '生成'}
            </Button>
            {rec && (
              <>
                {/* ★★ 重新生成**只放在这一列**，不进批量复选框（见
                    `getCheckboxProps` 的注释）：一次就是一次云端调用，
                    不能顺手触发。 */}
                <Button
                  size="small"
                  icon={<ReloadOutlined />}
                  loading={busy}
                  onClick={() => doRegenerate(w)}
                >
                  重新生成
                </Button>
                <Button
                  size="small"
                  icon={<DownloadOutlined />}
                  onClick={() => doExport(w, 'pptx')}
                >
                  课件
                </Button>
                <Button
                  size="small"
                  icon={<DeleteOutlined />}
                  danger
                  onClick={() => doDelete(w)}
                />
              </>
            )}
            {!rec && noTopic && (
              <Tooltip title="先在教学日历里给这一周填上主题">
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  没有主题
                </Typography.Text>
              </Tooltip>
            )}
          </Space>
        )
      },
    },
  ]

  // ── 渲染 ──────────────────────────────────────────────────────

  return (
    <Space direction="vertical" size={16} style={{ width: '100%' }}>
      <Card
        title="课前教案"
        extra={
          <Space>
            <Select
              style={{ minWidth: 220 }}
              placeholder="选一门课"
              value={courseId}
              onChange={setCourseId}
              options={courses.map((c) => ({ value: c.course_id, label: c.name }))}
              notFoundContent={<Typography.Text type="secondary">还没有课程，先去知识库上传资料</Typography.Text>}
            />
            <Button icon={<ReloadOutlined />} onClick={load} loading={loading} />
          </Space>
        }
      >
        {error && (
          <Alert type="error" showIcon message={error} style={{ marginBottom: 16 }} />
        )}

        {!available && status?.reason && (
          <Alert
            type="warning"
            showIcon
            message="教案功能暂时不可用"
            description={status.reason}
            style={{ marginBottom: 16 }}
          />
        )}

        {courses.length === 0 && (
          <Empty description="还没有课程。先去「知识库」上传一份教学大纲或教材——教案是就着老师的资料生成的，没有资料就无法保证内容有依据。" />
        )}

        {courseId && (
          <Spin spinning={loading}>
            <PlanPanel
              plan={plan}
              planJob={planJob}
              weeks={weeks}
              setWeeks={setWeeks}
              busy={busy}
              available={available}
              onCreate={doCreatePlan}
              onDelete={doDeletePlan}
              lessonCount={(list?.lessons ?? []).length}
              totalWeeks={totalWeeks}
              onRewrite={doRewrite}
              rewriting={rewriting}
              // ★ 服务不可用时**不显示**改写按钮：点它必然 503，而这里
              //   不是「用不了但不该显示」的地方——状态卡已经把原因说清楚了。
              canRewrite={available && (status?.capabilities ?? []).includes('rewrite')}
              // ★ 同理：不报 `plan_edit` 就不显示加/删目标、改权重那几块。
              //   降级实现（`UnavailableLessonService`）报空集，UI 自动全隐藏。
              edit={{
                canEdit:
                  available && (status?.capabilities ?? []).includes('plan_edit'),
                statement: newStatement,
                setStatement: setNewStatement,
                level: newLevel,
                setLevel: setNewLevel,
                adding: addingOutcome,
                onAdd: doAddOutcome,
                deleting: deletingOutcome,
                onDelete: doDeleteOutcome,
                weights: weightDraft,
                setWeight: (itemId, pct) =>
                  setWeightDraft((prev) => ({ ...prev, [itemId]: pct })),
                savingWeights,
                onSaveWeights: doSaveWeights,
              }}
            />
          </Spin>
        )}
      </Card>

      {/* ★★ 规划还没生成之前**不显示周次表**。
          "这门课有几周"是**规划**的属性，由老师在「生成课程教学计划」那一步定。
          之前这里只判 `list`，没规划时也照常渲染，周数用的是 `DEFAULT_WEEKS`
          兜底的那个 16 —— 老师在输入框里填 12，下面这张表却写着「共 16 周」，
          两个数字打架（同 `教学周` 那条注释防的是同一件事）。
          而且那 16 行里主题全是空的、每个控件都是禁用的（`编辑教学日历` 和
          `生成全部缺失` 都带 `disabled={!plan}`，逐行「生成」因为没有主题也禁用），
          对老师没有任何可做的动作。
          ⚠️ 判 `plan` 是安全的：`plan` 和 `list` 是同一个 `Promise.all` 里
             一起 set 的（见 `load`），拉失败时两个都不更新、`list` 会是 null，
             所以不会出现「有教案却看不到表」。 */}
      {courseId && list && plan && (
        <Card
          title="周次表"
          extra={
            // ★ 编辑态下**换掉整条工具条**，而不是把按钮挤在一边：
            //   编辑时页面上显示的主题是**草稿**，而生成用的是库里已经存的那份。
            //   两套值同时可操作的话，老师会以为「我刚填的主题没生效」。
            calEditing ? (
              <Space>
                <Typography.Text type="secondary">教学周数</Typography.Text>
                <InputNumber
                  min={1}
                  max={30}
                  value={calWeeks}
                  // ⚠️ 清空输入框时 onChange 给的是 null，`Number(null)` 是 0，
                  //    会立刻被 min 拦成一个 1 周 —— 老师只是想把 16 删掉重打。
                  //    清空就退回当前周数，等他打完再变。
                  onChange={(v) => setCalWeeks(Number(v ?? totalWeeks))}
                  addonAfter="周"
                />
                <Button type="primary" loading={busy} onClick={saveCalendar}>
                  保存
                </Button>
                <Button onClick={cancelEditCalendar} disabled={busy}>
                  取消
                </Button>
              </Space>
            ) : (
              <Space>
                <Typography.Text type="secondary">
                  共 {totalWeeks} 周，已有 {(list.lessons ?? []).length} 周
                  {list.missing_weeks.length > 0 && `，缺 ${list.missing_weeks.length} 周`}
                </Typography.Text>
                <Button
                  icon={<CalendarOutlined />}
                  onClick={startEditCalendar}
                  disabled={!plan}
                >
                  编辑教学日历
                </Button>
                <Button
                  onClick={() => doEnqueue(picked)}
                  disabled={picked.length === 0}
                  loading={busy}
                >
                  生成选中（{picked.length}）
                </Button>
                <Button
                  type="primary"
                  icon={<ThunderboltOutlined />}
                  onClick={confirmGenerateAll}
                  disabled={!plan || list.missing_weeks.length === 0}
                  loading={busy}
                >
                  生成全部缺失
                </Button>
              </Space>
            )
          }
        >
          {/* ★★ 点了「生成」之后的**反馈**。
              周次表里那一列小标签（排队中 / 生成中）太安静了：16 周要跑十几分钟，
              老师需要一个「还剩几周、现在跑到哪」的总账，否则根本分不清
              「在跑」和「点空了没反应」——而这两件事的处置完全相反
              （等着 vs 再点一次，后者是又一次云端调用 = 又一次花钱）。
              只在**这一批**还在跑、或者刚跑完时出现；关掉页面再来就没了。 */}
          {batchTotal > 0 && (
            <Alert
              type={batchActive ? 'info' : batchFailedWeeks.length > 0 ? 'warning' : 'success'}
              showIcon
              closable
              onClose={() => setBatch([])}
              style={{ marginBottom: 12 }}
              message={
                batchActive
                  ? `正在生成：已完成 ${batchDone} / ${batchTotal} 周`
                  : `这一批生成完了：有教案 ${batchDone} 周${
                      batchFailedWeeks.length > 0
                        ? `，失败 ${batchFailedWeeks.length} 周`
                        : ''
                    }${
                      // ⚠️ 这两个数加起来可能不等于批次的周数——生成完之后
                      //    老师删掉了某一周就会这样。**如实补一句**，否则
                      //    「成功 15 周」和表里 14 行对不上，而页面上
                      //    没有任何解释
                      batchDone + batchFailedWeeks.length < batchTotal
                        ? `，另有 ${
                            batchTotal - batchDone - batchFailedWeeks.length
                          } 周没有教案（删掉了？）`
                        : ''
                    }`
              }
              description={
                <Space direction="vertical" size={4} style={{ width: '100%' }}>
                  {/* 百分比是**真的**（数的是已完成的任务条数），同下面规划那条不一样 */}
                  {batchActive && (
                    <Progress
                      percent={Math.round((batchSettled / batchTotal) * 100)}
                      status="active"
                    />
                  )}
                  <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                    {batchActive && runningWeek !== undefined && (
                      <>正在生成第 {runningWeek} 周</>
                    )}
                    {batchActive && runningWeek === undefined && queuedWeeks > 0 && (
                      <>有 {queuedWeeks} 周在排队</>
                    )}
                    {batchActive && '。'}
                    每周一次云端调用，通常 16–52 秒，所以整批要十几分钟。
                    进度也在左下角的「任务队列」里；生成期间可以关掉页面，
                    任务在系统里继续跑。
                  </Typography.Text>
                  {batchFailedWeeks.length > 0 && (
                    <Typography.Text type="danger" style={{ fontSize: 12 }}>
                      失败的是第 {batchFailedWeeks.join('、')} 周，原因看周次表的「状态」列。
                      其余周不受影响——一个坏周不会挡住后面的周。
                    </Typography.Text>
                  )}
                </Space>
              }
            />
          )}

          {/* ★ 第 4 周永久失败后第 5 周仍会生成（这是对的，一个坏周不该
              卡死 12 周），但老师必须知道第 4 周是空的 */}
          {/* ★ 编辑态要**明说保存之后会发生什么**：改主题只标不跑、改小周数才删。
              不说的话老师会以为改完主题教案就自动更新了——然后下周上课才发现
              讲的还是旧的。 */}
          {calEditing && (
            <Alert
              type="info"
              showIcon
              style={{ marginBottom: 12 }}
              message="正在编辑教学日历"
              description={
                <Space direction="vertical" size={4}>
                  <Typography.Text>
                    改完点右上角「保存」。只改主题不会重新生成教案——
                    改过的那几周会在「状态」列标上「需重新生成」，
                    你自己决定什么时候点「重新生成」。
                  </Typography.Text>
                  <Typography.Text>
                    把周数改小，掉到新课表外面的教案会一起删掉（保存前会先弹确认框）。
                  </Typography.Text>
                </Space>
              }
            />
          )}

          {/* ★★ 没有主题的周**生成不出来**（接口层 409 拦）。列在这里是因为
              周数改大之后新增的那几周在教学日历上和别的周**长得一模一样**——
              老师点「生成全部缺失」，那几周会失败，而原因藏在周次表里看不出来。
              ⚠️ 只在**没在编辑**时显示：编辑态下老师正在填的就是这些主题。 */}
          {!calEditing && plan && noTopicWeeks.length > 0 && (
            <Alert
              type="warning"
              showIcon
              style={{ marginBottom: 12 }}
              message={`第 ${noTopicWeeks.join('、')} 周还没有主题，生成不出来`}
              description={
                <>
                  教案是就着主题去检索资料、拼提示词的，没有主题就没有依据。
                  点右上角的「编辑教学日历」给这几周填上主题，再点生成。
                </>
              }
            />
          )}

          {list.missing_weeks.length > 0 && (
            <Alert
              type="info"
              showIcon
              style={{ marginBottom: 12 }}
              message={
                <>
                  还缺这些周：{list.missing_weeks.map((w) => `第 ${w} 周`).join('、')}
                  。其中某一周反复失败不会挡住后面的周，但这一周的内容是空的。
                </>
              }
            />
          )}

          {plan?.coverage && <CoverageBar coverage={plan.coverage} total={totalWeeks} />}

          {/* ★ 2026-10-07 **挂起**（用户决定）：这个位置原先渲染 PRD 6.1 的
              「人工修改率」。后端照旧每次列表都把它算好（`list.edit_stats`），
              界面组件整体挪去了 `./_suspended_edit_stats_bar.tsx` ——
              要恢复，从那个文件 import 回来、在这里渲染一次即可，
              步骤写在那个文件的开头。 */}

          <Table
            rowKey={(w) => w}
            size="small"
            columns={columns}
            dataSource={weeksRange}
            pagination={false}
            scroll={{ y: 460 }}
            rowSelection={{
              selectedRowKeys: picked,
              onChange: (keys) => setPicked(keys as number[]),
              // 已有教案的周不必再选（重生成要走「查看/编辑」里的路径，
              // 那是**又一次云端调用**，不该被一个勾选框顺手触发）
              getCheckboxProps: (w) => ({ disabled: Boolean(lessonOf(w)) }),
            }}
          />
        </Card>
      )}

      <Drawer
        width={860}
        open={detailOpen}
        onClose={() => setDetailOpen(false)}
        title={detailWeek ? `第 ${detailWeek} 周 · ${detail?.title ?? ''}` : ''}
        extra={
          <Space>
            {editedBefore && <Tag color="blue">已人工修改</Tag>}
            <Button onClick={() => doExport(detailWeek!, 'pptx')} icon={<DownloadOutlined />}>
              课件 pptx
            </Button>
            <Button onClick={() => doExport(detailWeek!, 'docx')}>讲义 docx</Button>
            <Button type="primary" loading={saving} onClick={() => submitRef.current()}>
              保存修改
            </Button>
          </Space>
        }
      >
        {detail && detailWeek !== null && (
          <Space direction="vertical" size={12} style={{ width: '100%' }}>
            <Segmented
              value={tab}
              onChange={(v) => (v === 'preview' ? doPreview() : setTab('edit'))}
              options={[
                { value: 'edit', label: '编辑' },
                { value: 'preview', label: '预览（markdown）' },
              ]}
            />

            {/* ⚠️ 编辑区**用 display 藏起来，不卸载**：老师改了一半去看预览，
                回来发现改动没了——这种「静默丢东西」比任何报错都伤人。
                （预览只渲染**已保存**的那一版，所以两边不一致是正常的，
                Alert 里已经说了。） */}
            <div style={{ display: tab === 'edit' ? 'block' : 'none' }}>
              <EditForm
                key={detailWeek}
                plan={detail}
                onSave={doSave}
                saving={saving}
                submitRef={submitRef}
                // ★ 不报 `slide_draft` 就不显示「让 AI 写这一页」。
                //   降级实现（`UnavailableLessonService`）报空集，按钮自动消失。
                canDraftSlide={
                  available && (status?.capabilities ?? []).includes('slide_draft')
                }
              />
            </div>

            {tab === 'preview' && (
              <>
                <Alert
                  type="info"
                  showIcon
                  message="这就是导出的样子（改过的话是改过的那一版）。编辑里还没保存的改动不会出现在这里。"
                />
                <pre style={PRE_STYLE}>{preview ?? '加载中…'}</pre>
              </>
            )}

            <Divider style={{ margin: '8px 0' }} />
            <Typography.Title level={5} style={{ margin: 0 }}>
              依据（这条教案是从这些资料里来的）
            </Typography.Title>
            {/* ⚠️ 这张表是**生成那一刻**的来源，不会跟着后面的编辑走。
                「让 AI 写这一页」补出来的内容也**不在**这里面——它的依据是
                这一周的教案本身，不是某一份资料。不说清楚的话，老师会以为
                每一页都能在这里找到出处。 */}
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              这份清单是生成这条教案时用到的资料。后来手工加的内容（包括「让 AI
              写这一页」补的）不在里面——那些的依据是这一周的教案本身，不是某一份资料。
            </Typography.Text>
            <List
              size="small"
              dataSource={detail.citations}
              renderItem={(c) => (
                <List.Item>
                  <Space direction="vertical" size={0}>
                    <Typography.Text strong>
                      《{c.source_title}》{c.locator}
                    </Typography.Text>
                    <Typography.Text type="secondary">{c.snippet}</Typography.Text>
                  </Space>
                </List.Item>
              )}
            />
          </Space>
        )}
      </Drawer>

      {/* ★★ 改写对比框。**新句是可编辑的**——模型给的措辞不一定合老师的意，
          而这一句会跟着讲义发到学生手里。
          也正因为可编辑，框里渲染的是**草稿状态**（`draft`），不是服务端
          返回值的镜像；照抄返回值的话，老师每敲一个字都会被下一次渲染抹掉。
          原句做只读：它是提交时的乐观锁（`base_statement`），改它就没意义了
          （而"锁"一旦可以自己填，就等于没有锁）。 */}
      <Modal
        open={draft !== null}
        title="改写对比"
        okText="保存"
        cancelText="取消"
        confirmLoading={savingRewrite}
        okButtonProps={{ disabled: !draft?.statement.trim() || !draftLevelOk }}
        onOk={doCommitRewrite}
        onCancel={() => setDraft(null)}
        // ⚠️ 保存中**不许关**：请求还在飞的时候把框关掉，老师就永远不知道
        //    到底存没存上。宁可让他多等这两秒。
        maskClosable={!savingRewrite}
        closable={!savingRewrite}
        keyboard={!savingRewrite}
      >
        {draft && (
          <Space direction="vertical" size={12} style={{ width: '100%' }}>
            <div>
              <Typography.Text type="secondary">原句</Typography.Text>
              <Typography.Paragraph style={{ marginBottom: 0 }}>
                {draft.original}
              </Typography.Paragraph>
            </div>
            <div>
              <Typography.Text type="secondary">新句</Typography.Text>
              <Input.TextArea
                value={draft.statement}
                onChange={(e) => setDraft({ ...draft, statement: e.target.value })}
                autoSize={{ minRows: 2, maxRows: 4 }}
                maxLength={200}
                showCount
              />
            </div>
            <div>
              <Typography.Text type="secondary">这一条要考到哪一档</Typography.Text>
              <Select
                style={{ width: '100%' }}
                value={draft.verbLevel}
                onChange={(v) => setDraft({ ...draft, verbLevel: v })}
                options={Object.keys(LEVEL_TEXT).map((k) => ({
                  value: k,
                  label: MEASURABLE_LEVELS.includes(k)
                    ? LEVEL_TEXT[k]
                    : `${LEVEL_TEXT[k]}（考不出来，不建议）`,
                }))}
              />
            </div>

            {/* ★ 两个 Alert 说的是两件事，都要给：
                `draftLevelOk` 是**老师手上这一档**能不能存（前端提前告知）；
                `draft.warning` 是**模型自己给的那一版**不达标时后端带回来的
                解释——句子可能还是模型原样，老师还没动手。 */}
            {!draftLevelOk && (
              <Alert
                type="warning"
                showIcon
                message="这一档出不了题，存不了"
                description="「记忆」「理解」只能出成默写，考的是背没背下来、不是会不会用。改成「应用」或更靠上的档就能保存。"
              />
            )}
            {draft.warning && <Alert type="warning" showIcon message={draft.warning} />}

            <Typography.Text type="secondary">
              ⓘ 只改措辞，不改要教的内容。已经生成的教案里还是原来的写法。
            </Typography.Text>
          </Space>
        )}
      </Modal>
    </Space>
  )
}

// ---------------------------------------------------------------------------
// 课程教学计划
// ---------------------------------------------------------------------------

/** 「老师直接改规划」那一组的状态与动作（加/删目标、改权重）。
 *
 * ★ 打包成一个形参，是因为它有十来项——平铺进去会把「这个面板本来在讲什么」
 *   淹掉。★ 状态**由页面持有**，不是 `PlanPanel` 自己：改完要 `load()` 重拉，
 *   而 `load()` 属于页面（而且要能顺手清掉权重草稿）。
 */
interface PlanEdit {
  /** 后端报没报 `plan_edit`。★ 不报就**不显示**这三块 UI——而不是
   *  显示出来、点了才报错（同 `canRewrite` 的设计）。 */
  canEdit: boolean
  /** 新目标那句话（草稿）。 */
  statement: string
  setStatement: (v: string) => void
  /** 新目标的层级（草稿）。 */
  level: string
  setLevel: (v: string) => void
  adding: boolean
  onAdd: () => void
  /** 正在删的那一条 `outcome_id`（只给那一个按钮转圈）。 */
  deleting: string | null
  onDelete: (outcomeId: string) => void
  /** `item_id → 百分比整数`。**只放改过的那些**。 */
  weights: Record<string, number>
  setWeight: (itemId: string, pct: number) => void
  savingWeights: boolean
  onSaveWeights: () => void
}

function PlanPanel({
  plan,
  planJob,
  weeks,
  setWeeks,
  busy,
  available,
  onCreate,
  onDelete,
  lessonCount,
  totalWeeks,
  onRewrite,
  rewriting,
  canRewrite,
  edit,
}: {
  plan: CoursePlan | null
  planJob: LessonJob | undefined
  weeks: number
  setWeeks: (n: number) => void
  busy: boolean
  available: boolean
  onCreate: () => void
  onDelete: () => void
  lessonCount: number
  totalWeeks: number
  /** 一键改写某一条学习目标（预览 → 弹对比框）。 */
  onRewrite: (outcomeId: string) => void
  /** 正在改写的那一条 `outcome_id`，用来只给那一个按钮转圈。 */
  rewriting: string | null
  /** 后端报没报 `rewrite` 能力。★ 不报就**不显示按钮**——而不是
   *  显示出来、点了才报错（同 `capabilities()` 的设计）。 */
  canRewrite: boolean
  edit: PlanEdit
}) {
  // ★★ 规划**没生成完之前 `plan` 一直是 null**，而生成要 16–52 秒。
  //   没有这一段的话，老师点完「生成课程教学计划」看到的还是原来那个空状态 +
  //   同一个按钮——**和没点过一模一样**。他只能再点一次，或者以为坏了。
  if (!plan && planJob) {
    const elapsed = elapsedSeconds(planJob.created_at)
    const queued = planJob.state === 'pending'

    if (planJob.state === 'failed') {
      return (
        <Alert
          type="error"
          showIcon
          message="课程教学计划没生成出来"
          description={
            <Space direction="vertical" size={8} style={{ width: '100%' }}>
              <Typography.Text style={{ fontSize: 12 }}>
                等了几次都失败。下面是失败原因。
              </Typography.Text>
              {/* ⚠️ 把原始错误**原样**给出来：截断或翻译成「生成失败」之后，
                  老师和管理员都无从下手。
                  ⚠️ 这里**不猜原因**。原先写过一句「多半是云端那一侧临时抽风，
                  不是这门课的资料有问题」——2026-10-03 被证伪了：数据结构那门课
                  连续失败 8 次，真原因是**这门课只有一份资料**（见 `edge/index.py`
                  的 `max_per_doc`），正是「资料的问题」。一句安慰话把老师
                  指向了错误的方向，让他一直重试而不是去补资料。 */}
              <Typography.Text code style={{ fontSize: 12 }}>
                {planJob.error ?? '（任务没有留下错误信息）'}
              </Typography.Text>
              <Button
                type="primary"
                icon={<ThunderboltOutlined />}
                loading={busy}
                disabled={!available}
                onClick={onCreate}
              >
                再试一次
              </Button>
            </Space>
          }
        />
      )
    }

    // ⚠️ 那个百分比是**按已等时间估的**，不是服务端的真实进度——
    //   一次云端调用没有中间状态可查。
    //   上限压在 95%：估过头会先冲到 100% 再退回「失败」，比慢更难受。
    //   文案里**不再解释**它是不是真进度（2026-10-03 用户明确要求删掉）：
    //   老师要的是「点下去有反应、成功失败看得见」，不是一段免责声明。
    const pct = queued ? 0 : Math.min(95, Math.round((elapsed / PLAN_SECONDS) * 100))
    return (
      <Alert
        type="info"
        showIcon
        message={queued ? '课程教学计划已排队' : '正在生成课程教学计划…'}
        description={
          <Space direction="vertical" size={6} style={{ width: '100%' }}>
            <Progress
              percent={pct}
              status={queued ? 'normal' : 'active'}
              showInfo={!queued}
            />
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              {queued
                ? `已等 ${humanSeconds(elapsed)}，前面还有别的任务在跑，轮到它就开始了。`
                : `已等 ${humanSeconds(elapsed)}。一次调用通常 16–52 秒。`}
              生成期间可以关掉页面，任务在系统里继续跑。
            </Typography.Text>
          </Space>
        }
      />
    )
  }

  if (!plan) {
    return (
      <Empty
        description={
          <Space direction="vertical" size={4}>
            <Typography.Text>这门课还没有课程教学计划</Typography.Text>
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              课程教学计划决定这门课的学习目标、考核项与教学日历；后面每周的教案都挂在它上面。
            </Typography.Text>
          </Space>
        }
      >
        <Space>
          <InputNumber
            min={1}
            max={30}
            value={weeks}
            onChange={(v) => setWeeks(Number(v ?? DEFAULT_WEEKS))}
            addonAfter="周"
          />
          <Button
            type="primary"
            icon={<ThunderboltOutlined />}
            loading={busy}
            disabled={!available}
            onClick={onCreate}
          >
            生成课程教学计划
          </Button>
        </Space>
      </Empty>
    )
  }

  // 计划里**还活着**的目标编号。★ 「覆盖目标」那一栏要靠它把失效的 id 标红：
  // 删掉一条目标之后，引用它的考核项还留着那个死 id（我们**故意**不清，
  // 见 `store.delete_course_plan_outcome`），而唯一会报警的对齐面板是关着的
  // （`SHOW_ALIGNMENT_PANEL`）——不标红的话，页面上没有任何地方看得出它坏了。
  const liveOutcomes = new Set(plan.outcomes.map((o) => o.outcome_id))
  // 这一栏显示的是**将要保存的数**（草稿优先），不是库里那个旧数——
  // 否则老师改完还没点保存，合计就跟他填的对不上。
  const pctOf = (a: AssessmentItem) =>
    edit.weights[a.item_id] ?? Math.round(a.weight * 100)
  const totalPct = plan.assessments.reduce((sum, a) => sum + pctOf(a), 0)
  const dirtyWeights = Object.keys(edit.weights).length > 0

  return (
    <Space direction="vertical" size={16} style={{ width: '100%' }}>
      <Row gutter={16}>
        <Col span={6}>
          <Statistic title="学习目标" value={plan.outcomes.length} />
        </Col>
        <Col span={6}>
          <Statistic title="考核项" value={plan.assessments.length} />
        </Col>
        <Col span={6}>
          {/* ⚠️ 分母用 `totalWeeks`（课程实际几周），**不是** `Object.keys(schedule)`
              ——周数改大之后新增的周在日历上还没有主题，用日历键数会显示成
              「12 周」，而页面上明明写着「改成 16 周」。两个数字打架，老师
              会以为周数没改成功。 */}
          <Statistic title="教学周" value={totalWeeks} />
        </Col>
        <Col span={6}>
          <Statistic
            title="已生成教案"
            value={plan.lessons?.length ?? 0}
            suffix={`/ ${totalWeeks}`}
          />
        </Col>
      </Row>

      {/* 对齐审计面板：默认关（见 `SHOW_ALIGNMENT_PANEL` 上方的理由）。
          数据没丢——`plan.alignment` 后端一直在算，开回来只要改那个常量。 */}
      {SHOW_ALIGNMENT_PANEL && plan.alignment && (
        <AlignmentPanel report={plan.alignment} outcomes={plan.outcomes} />
      )}

      <div>
        <Typography.Title level={5}>学习目标</Typography.Title>
        <List
          size="small"
          dataSource={plan.outcomes}
          renderItem={(o) => {
            // ★★ 两个动作放到**行尾**（`List.Item` 的 `actions`），不再
            //    跟在句子尾巴上。理由（2026-10-04 用户提的）：挤在文字后面
            //    既难横向扫读，又容易被当成那句话的一部分——一行 40 多个字
            //    的目标后面挂两个按钮，看着像文字长出了两只脚。
            // ★ 两个按钮**同一套观感**：都是 `size="small"` 的描边按钮、
            //   都带图标。**只有删除是 `danger`**——危险动作靠颜色区分，
            //    不靠"一个是链接、一个是按钮"这种样式上的不一致。
            //    （原来是两个 `type="link"`，那是文字样式的"按钮"，
            //     所以才会看着像句子的后续。）
            const rowActions = [
                    // ★ 改写**不跟着上面那个橙色标签走**——它挂在每一行上。
                    //   理由：计划生成时就要求动词 apply 及以上，所以橙色标签在盒上
                    //   三份计划里一条都没出现过；按钮要是和它绑在一起，老师就永远
                    //   看不到这个功能（2026-10-04 发现并改掉）。而「换一种写法」对
                    //   任何一条目标都是正当需求，不限于判错的那条。
                    //   ⚠️ 后端契约没跟着放宽：提交时动词仍必须 apply 及以上（422）。
              ...(canRewrite
                ? [
                    <Button
                      key="rewrite"
                      size="small"
                      icon={<ThunderboltOutlined />}
                      loading={rewriting === o.outcome_id}
                      disabled={
                        busy || (rewriting !== null && rewriting !== o.outcome_id)
                      }
                      onClick={() => onRewrite(o.outcome_id)}
                    >
                      重新改写
                    </Button>,
                  ]
                : []),
                    // ★ 删除**不弹对比框**，只弹一句确认——而且确认里必须点名
                    //   哪几项考核会被挂空（见 `doDeleteOutcome`）：页面上唯一会
                    //   报警的对齐面板是关着的。
              ...(edit.canEdit
                ? [
                    <Button
                      key="delete"
                      size="small"
                      danger
                      icon={<DeleteOutlined />}
                      loading={edit.deleting === o.outcome_id}
                      disabled={
                        busy ||
                        (edit.deleting !== null && edit.deleting !== o.outcome_id)
                      }
                      onClick={() => edit.onDelete(o.outcome_id)}
                    >
                      删除
                    </Button>,
                  ]
                : []),
            ]
            return (
              <List.Item actions={rowActions.length > 0 ? rowActions : undefined}>
                <Space wrap>
                  <Tag>{o.outcome_id}</Tag>
                  <span>{o.statement}</span>
                  <Tag color="geekblue">{levelText(o.verb_level)}</Tag>
                  {/* ★ `measurable` 默认 true，模型不写这个字段就白过质量门。
                      审计是从 `verb_level` 自己推的——所以这个标记**不能**只看字段。
                      ★ 文案改过：「不可测量」是内部说法，老师看不懂它是什么毛病、
                        更不知道该怎么改。现在这句直接说**这句目标的问题**，
                        并把改法放在 Tooltip 里。 */}
                  {!o.measurable && (
                    <Tooltip
                      title={
                        '出题只能出成默写，考的是记忆不是能力。'
                        + '改成「能分析…」「能应用…」这样的说法就能出题考了。'
                      }
                    >
                      <Tag color="orange">这个说法没法直接考</Tag>
                    </Tooltip>
                  )}
                </Space>
              </List.Item>
            )
          }}
        />
        {/* ★ 加一条。层级默认「应用」——那是**最低一个能出题考**的档
            （`MEASURABLE_LEVELS`），先给一个能存的值，免得老师填完才发现
            要换个档。⚠️ 但**不拦**不可测量的说法：老师可能先占个位、
            回头再改（后端 `addOutcome` 同理）。 */}
        {edit.canEdit && (
          <Space wrap style={{ marginTop: 8 }}>
            <Input
              placeholder="一句话，例如：能分析词法错误"
              maxLength={200}
              value={edit.statement}
              onChange={(e) => edit.setStatement(e.target.value)}
              style={{ width: 340 }}
            />
            <Select
              value={edit.level}
              onChange={edit.setLevel}
              style={{ width: 150 }}
              options={Object.keys(LEVEL_TEXT).map((k) => ({
                value: k,
                label: MEASURABLE_LEVELS.includes(k)
                  ? LEVEL_TEXT[k]
                  : `${LEVEL_TEXT[k]}（考不出来，不建议）`,
              }))}
            />
            <Button
              type="primary"
              loading={edit.adding}
              disabled={busy || !edit.statement.trim()}
              onClick={edit.onAdd}
            >
              加一条
            </Button>
          </Space>
        )}
      </div>

      <div>
        <Typography.Title level={5}>考核项</Typography.Title>
        <Table
          rowKey="item_id"
          size="small"
          pagination={false}
          dataSource={plan.assessments}
          columns={[
            { title: '编号', dataIndex: 'item_id', width: 80 },
            { title: '方式', dataIndex: 'kind', width: 100 },
            { title: '说明', dataIndex: 'description' },
            {
              title: '权重',
              dataIndex: 'weight',
              width: 150,
              // ⚠️ 页面按**百分比整数**填，传给后端的一律是**小数**
              //   （`/100` 只在 `doSaveWeights` 那一个地方做）。
              //   ★ 两个方向都在这一个格子里的唯一理由：让"哪边乘了 100"
              //     只有一个答案。
              render: (v: number, a: AssessmentItem) =>
                edit.canEdit ? (
                  <InputNumber
                    min={0}
                    max={100}
                    step={5}
                    addonAfter="%"
                    style={{ width: 120 }}
                    value={pctOf(a)}
                    onChange={(n) => edit.setWeight(a.item_id, Number(n ?? 0))}
                  />
                ) : (
                  `${Math.round(v * 100)}%`
                ),
            },
            {
              title: '覆盖目标',
              dataIndex: 'covers_outcome_ids',
              width: 180,
              // ★ 指向**已经不存在的**目标时标红。删目标不会清这些引用
              //   （页面上没有编辑它们的入口，清了就等于永远删不掉），
              //   而唯一会报警的对齐面板是关着的——这里不标，就没人说。
              render: (ids: string[]) =>
                ids.length === 0 ? (
                  <Typography.Text type="danger">一个都没有</Typography.Text>
                ) : (
                  ids.map((i) => (
                    <Tag key={i} color={liveOutcomes.has(i) ? undefined : 'error'}>
                      {i}
                    </Tag>
                  ))
                ),
            },
            {
              title: '考的层级',
              dataIndex: 'level',
              width: 110,
              render: (l: string | null) =>
                // ★ `null` = **模型没申报**这一项。原先写「未申报」，读起来像在
                //   追究老师的责任（他什么都没漏填），而且"申报"是内部说法。
                l ? (
                  levelText(l)
                ) : (
                  <Tooltip title="模型没写这项考核要达到什么程度，所以判断不了它考得够不够深">
                    <Typography.Text type="warning">没写明</Typography.Text>
                  </Tooltip>
                ),
            },
          ]}
        />
        {/* ⚠️ 这里原先写的是「权重是我们均分的（PRD 只要求「有权重」，没给算法），
            可以在页面上改」——**后半句是假的**：那个单元格是只读的，页面上没有
            任何编辑控件。老师会去找那个不存在的开关。
            「PRD」也是内部词，不该出现在老师眼前。
            ★ 2026-10-04：权重真能改了，「可以改」加回来了，同时删掉
              「系统按考核项数量平均分」——那句现在既不准确（数由老师定），
              也会让人以为不该动它。 */}
        {edit.canEdit && (
          <Space direction="vertical" size={8} style={{ width: '100%', marginTop: 8 }}>
            <Space wrap>
              <Typography.Text strong>合计 {totalPct}%</Typography.Text>
              <Button
                type="primary"
                size="small"
                loading={edit.savingWeights}
                disabled={busy || !dirtyWeights}
                onClick={edit.onSaveWeights}
              >
                保存权重
              </Button>
              {!dirtyWeights && (
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  改哪个填哪个，改完点「保存权重」。
                </Typography.Text>
              )}
            </Space>
            {/* ★ 合计 ≠ 100% **只提醒、不拦**（用户明确口径）：实验分常常单列、
                不在试卷里，老师填 95% 就该存成 95%。归一化的话页面显示 95%、
                刷新后变 100%，他会以为自己填错了。 */}
            {totalPct !== 100 && (
              <Alert
                type="warning"
                showIcon
                message={`合计是 ${totalPct}%，不是 100%`}
                description="按你填的数存，系统不会替你改。如果这是学校的口径（比如实验分单列），就这样保存。"
              />
            )}
          </Space>
        )}
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          {edit.canEdit
            ? '权重按学校教学大纲填。改哪个填哪个，改完点「保存权重」；合计不等于 100% 只会提醒，不会拦着不让你存。'
            : '权重是生成这份计划时定下的，这一栏当前不能改。'}
        </Typography.Text>
      </div>

      {/* ★★「删除规划」：
          在这之前它不存在：`PLAN_EXISTS_REPLY` 教老师"先删掉现有规划再重新生成"，
          而页面上根本没有那个按钮——老师照着做只会找不到。
          ⚠️ 文案里**不再说"要重排周数或教学日历时用它"**：那两样现在在
             周次表的「编辑教学日历」里改，而且**不用删教案**。留着旧说法的话，
             老师会为了改一个主题去点删除规划，把十几周教案赔进去。 */}
      <Divider style={{ margin: '4px 0' }} />
      <Space wrap>
        <Button danger icon={<DeleteOutlined />} loading={busy} onClick={onDelete}>
          删除规划
        </Button>
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          要重新生成学习目标、考核项时用它（周数和每周主题请用周次表右上角的
          「编辑教学日历」，那里改不会删教案）。
          {lessonCount > 0 && (
            <Typography.Text type="danger" style={{ fontSize: 12 }}>
              会连已经生成的 {lessonCount} 周教案一起删掉。
            </Typography.Text>
          )}
        </Typography.Text>
      </Space>
    </Space>
  )
}

function AlignmentPanel({
  report,
  outcomes,
}: {
  report: CoursePlan['alignment']
  outcomes: CoursePlan['outcomes']
}) {
  if (!report) return null
  // ★ 分子分母都从**目标条数**推：`score` 就是「完全达标的目标占比」
  //   （公式是 `edge/audit.py` 定的）。写成「12 个目标里，10 个既安排了考核、
  //   又写得出题」——老师一眼知道差在哪两个上。
  const total = outcomes.length
  const ok = Math.round(report.score * total)
  return (
    <Alert
      type={report.passed ? 'success' : 'warning'}
      showIcon
      message={
        <Space wrap>
          {/* ★ 标题问的是**老师真正关心的那件事**：这份计划和期末考试对不对得上。
              原来写「目标-考核对齐：有缺口」——"目标""考核""对齐"三个词
              都是我们内部的说法，老师看完不知道这跟他有什么关系、
              也不知道该不该管。 */}
          <span>期末考试能不能考到你教的东西</span>
          <Tag>
            {total === 0
              ? '还没有学习目标'
              : report.passed
                ? '全部都有考核 ✓'
                : `${total} 个目标里，${ok} 个既安排了考核、又写得出题`}
          </Tag>
        </Space>
      }
      description={
        <Space direction="vertical" size={4} style={{ width: '100%' }}>
          {/* ★ 这一段原先在解释"目标侧 / 考核侧"两个内部术语，还专门说明
              「为什么 100% 和'有缺口'能同时出现」。真正要说的只有一句：
              这个数只数目标，考核项自己的毛病在下面单列。
              ⚠️ 那句提醒**不能删**：不说的话，「12/12 达标」挨着下面一串
                 缺口，看起来就是页面算错了。 */}
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            这个数只数学习目标：一个目标算达标，要既安排了考核、又写得出题。
            下面这些是考核项自己的问题，所以上面可能全部达标、下面仍然有缺口。
          </Typography.Text>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            ⚠️ 通过不等于对齐成立：这里只能核对你（或模型）自己填报的对应关系，
            它填得乐观一点就能空洞地通过。这里只拦得住明显的对不上。
          </Typography.Text>
          {report.gaps.length > 0 && (
            <ul style={{ margin: 0, paddingLeft: 18 }}>
              {report.gaps.map((g, i) => (
                <li key={`${g.kind}-${g.outcome_id ?? g.item_id ?? i}`}>
                  <Tag>{GAP_TEXT[g.kind] ?? g.kind}</Tag>
                  {g.detail}
                </li>
              ))}
            </ul>
          )}
        </Space>
      }
    />
  )
}

function CoverageBar({ coverage, total }: { coverage: CoverageState; total: number }) {
  return (
    <Alert
      type="info"
      style={{ marginBottom: 12 }}
      message={
        <Space size={16} wrap>
          <span>
            已覆盖知识点 <strong>{coverage.covered_points.length}</strong> 个
          </span>
          <span>
            已覆盖学习目标 <strong>{coverage.covered_outcome_ids.length}</strong> 个
          </span>
          <span>最近讲到第 {coverage.last_week} 周（共 {total} 周）</span>
        </Space>
      }
      description={
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          目标覆盖是精确的（编号对编号）。知识点是自由文本，去重靠字符串匹配，
          「词法分析」和「词法分析器（Lexer）」这类会被当成两个——所以这里的数字只是参考。
          生成每一周时会把已覆盖的清单交给模型，要求它不要重复。
        </Typography.Text>
      }
    />
  )
}

// ---------------------------------------------------------------------------
// 编辑表单
// ---------------------------------------------------------------------------

const PRE_STYLE: React.CSSProperties = {
  background: '#fafafa',
  border: '1px solid #f0f0f0',
  borderRadius: 6,
  padding: 12,
  maxHeight: 520,
  overflow: 'auto',
  whiteSpace: 'pre-wrap',
  fontSize: 13,
}

/** 编辑表单。
 *
 * ★ 表单实例在**这里**建、不放在页面里：它按周次被 `key` 重挂载，
 *   于是 `initialValues` 一定在挂载时生效。
 *   （先建实例、`openDetail` 里再 `setFieldsValue` 的写法在 antd 下不可靠：
 *    那时 Form 还没挂载，值可能丢；这是「偶发地打开一看是空白的」的常见来源。）
 */
function EditForm({
  plan,
  onSave,
  saving,
  submitRef,
  canDraftSlide,
}: {
  plan: LessonPlan
  onSave: (values: Partial<LessonPlan>) => void
  saving: boolean
  submitRef: React.MutableRefObject<() => void>
  /** ★ 服务不报 `slide_draft` 就不显示「让 AI 写这一页」。 */
  canDraftSlide: boolean
}) {
  const [form] = Form.useForm<LessonPlan>()
  const { message, modal } = AntdApp.useApp()

  // ★ **逐页独立**的 loading，存的是**页序号**而不是布尔：
  //   点第 3 页时第 1 页的按钮不该跟着转（老师会以为点错了页）。
  const [drafting, setDrafting] = useState<number | null>(null)

  const submit = useCallback(() => {
    // 校验不过时 antd 会自己把字段标红，这里**吞掉异常**——
    // 冒泡出去会变成一个红色的报错框，而老师该看的是那几个标红的字段
    form.validateFields().then(onSave).catch(() => undefined)
  }, [form, onSave])

  useEffect(() => {
    submitRef.current = submit
  }, [submitRef, submit])

  // ⚠️ `Form.useWatch('slides_outline', form)` 回的是**值**，不是
  //    `[值, setter]`。写成 `const [x] = ...` 拿到的是第一页大纲
  //    （数组被当元组解构了）——页数提示会永远显示「共 1 页」，且报错说
  //    `outline.length` 是 undefined 时才看得出来
  const outline: LessonPlan['slides_outline'] =
    Form.useWatch('slides_outline', form) ?? []

  function pageAt(idx: number): LessonPlan['slides_outline'][number] {
    // ★ 从**表单**里读当前值，不从 `plan`（初始值）读：老师可能刚改过标题，
    //   而 AI 要写的正是**现在这一页**。
    const slides = (form.getFieldValue('slides_outline') ??
      []) as LessonPlan['slides_outline']
    return slides[idx] ?? { title: '', bullets: [], notes: null }
  }

  /** 让 AI 给第 `idx` 页起草要点与备注。
   *
   * ★★ 产出**只写进表单字段**，**永不自动保存**——老师核对、改完，
   *    点「保存修改」才写进库里（走的是现有的整对象 `PUT`）。
   * ⚠️ 失败**不自动重试**：这是花钱的调用，重试 = 再花一次。
   */
  async function doDraft(idx: number) {
    const page = pageAt(idx)
    const title = (page.title ?? '').trim()
    if (!title) {
      // ★ 先拦在这里：标题为空后端会 422，而老师看到的是一个 HTTP 错误码，
      //   不知道"得先写标题"。
      message.warning('先给这一页写个标题——AI 得知道这一页要讲什么。')
      return
    }
    setDrafting(idx)
    try {
      const r = await draftSlide(plan.course_id, plan.week, {
        page: idx + 1,
        title,
        bullets: page.bullets ?? [],
        notes: page.notes ?? null,
      })
      // ★★ 只写**这一页的这两个字段**。整份 `setFieldsValue` 会把老师
      //    在别的页上正在改的东西一起冲掉。
      form.setFieldValue(['slides_outline', idx, 'bullets'], r.bullets)
      form.setFieldValue(['slides_outline', idx, 'notes'], r.notes)
      // ★ 后端那句「这是草稿、还没保存、关掉抽屉就丢了」原样转达——
      //   老师看到「成功」会以为已经存了。
      message.success(r.note)
    } catch (e) {
      // ⚠️ 这里**不重试**：这是花钱的调用（重试 = 再花一次），
      //   而且 422/502 重发一次还是同样的结果。话术由 `describe` 拼，
      //   和页面别处一致（含后端给的 `hint`）。
      message.error({ content: describe(e), duration: 8 })
    } finally {
      setDrafting(null)
    }
  }

  /** 删掉第 `idx` 页。★ `removeField` 由 `Form.List` 的渲染回调提供。 */
  function doRemovePage(idx: number, name: number, removeField: (n: number) => void) {
    const page = pageAt(idx)
    const hasContent = Boolean(
      (page.title ?? '').trim() ||
      (page.bullets ?? []).length ||
      (page.notes ?? '').trim(),
    )
    if (!hasContent) {
      removeField(name)
      return
    }
    // ★ 有内容才问。空的还弹框，老师每删一次都要多点一下。
    modal.confirm({
      title: `删掉第 ${idx + 1} 页？`,
      // ⚠️ 文案里**不出现 markdown 星号**——它直接显示给老师看。
      content: '这一页的标题、要点、备注都会从表单里去掉（还没保存，关掉抽屉就还在）。',
      okText: '删除这一页',
      okButtonProps: { danger: true },
      cancelText: '算了',
      onOk: () => removeField(name),
    })
  }

  return (
    <Form form={form} layout="vertical" initialValues={plan}>
      <Row gutter={12}>
        <Col span={16}>
          <Form.Item name="title" label="标题" rules={[{ required: true }]}>
            <Input />
          </Form.Item>
        </Col>
        <Col span={8}>
          <Form.Item name="duration_min" label="课时（分钟）">
            <InputNumber min={5} max={300} style={{ width: '100%' }} />
          </Form.Item>
        </Col>
      </Row>

      {/* 知识点用 tags 模式：一个一个改太慢，老师通常是一整条替换 */}
      <Form.Item
        name="knowledge_points"
        label="知识点"
        extra="这一栏决定「16 周不重复」——后面几周会避开这里列出的内容。"
      >
        <Select mode="tags" open={false} placeholder="回车添加一个知识点" />
      </Form.Item>

      <Row gutter={12}>
        <Col span={12}>
          <Form.Item name="key_points" label="重点">
            <Select mode="tags" open={false} />
          </Form.Item>
        </Col>
        <Col span={12}>
          <Form.Item name="difficult_points" label="难点">
            <Select mode="tags" open={false} />
          </Form.Item>
        </Col>
      </Row>

      <Form.Item name="activities" label="教学活动">
        <Select mode="tags" open={false} />
      </Form.Item>

      <Form.Item label="课件大纲">
        {/* ★★ 渲染回调解构出 `{fields, add, remove}`——加页、删页就是它们。
            ⚠️ 别写成 `(fields) =>`：那样拿不到 `add`/`remove`，
               加页/删页按钮就没法实现（原先这里正是这样，所以只能改不能增删）。 */}
        <Form.List name="slides_outline">
          {(fields, { add, remove }) => (
            <Space direction="vertical" size={8} style={{ width: '100%' }}>
              {fields.map((field, idx) => (
                <Card
                  key={field.key}
                  size="small"
                  title={`第 ${idx + 1} 页`}
                  extra={
                    <Space size={4}>
                      {/* ★ 让 AI 按**这一周已备好的教案**起草这一页的要点与备注。
                          ⚠️ 产出只进表单字段，**永不自动保存**；老师核对、
                             改完，点「保存修改」才写进去（见 `doDraft`）。 */}
                      {canDraftSlide && (
                        <Button
                          size="small"
                          icon={<ThunderboltOutlined />}
                          loading={drafting === idx}
                          disabled={drafting !== null || saving}
                          onClick={() => doDraft(idx)}
                        >
                          让 AI 写这一页
                        </Button>
                      )}
                      <Button
                        size="small"
                        danger
                        icon={<DeleteOutlined />}
                        disabled={drafting !== null}
                        onClick={() => doRemovePage(idx, field.name, remove)}
                      >
                        删页
                      </Button>
                    </Space>
                  }
                >
                  <Form.Item name={[field.name, 'title']} label="标题" style={{ marginBottom: 8 }}>
                    <Input />
                  </Form.Item>
                  <Form.Item name={[field.name, 'bullets']} label="要点" style={{ marginBottom: 8 }}>
                    <Select mode="tags" open={false} />
                  </Form.Item>
                  <Form.Item name={[field.name, 'notes']} label="备注（只在备注页，不投影）" style={{ marginBottom: 0 }}>
                    <Input />
                  </Form.Item>
                </Card>
              ))}
              {/* ★ 空态时也要能加页——原先这里只有一句"没有课件大纲"，
                  老师想加一页得先知道下面那个按钮在哪儿。 */}
              <Button
                size="small"
                icon={<PlusOutlined />}
                onClick={() => add({ title: '', bullets: [], notes: '' })}
              >
                添加一页
              </Button>
              {fields.length === 0 && (
                <Typography.Text type="secondary">
                  这份教案没有课件大纲，导出的 pptx 只会有一页封面。
                </Typography.Text>
              )}
            </Space>
          )}
        </Form.List>
        {outline.length > 0 && (
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            共 {outline.length} 页。导出的 pptx 一页对一页。
          </Typography.Text>
        )}
      </Form.Item>

      <Form.Item name="homework" label="作业">
        <Input.TextArea rows={3} />
      </Form.Item>

      <Button type="primary" loading={saving} onClick={submit} block>
        保存修改
      </Button>
      {/* ★ 2026-10-07：这个数字现在**真的算了**（`contracts/lesson.py` 的
          `edit_stats`，就是从这两版比出来的）——但**页面上不显示**，
          用户拍板先挂起。这里原先挂着一句 ⚠️，提醒别把一个**还没算**的
          指标说成现成的；现在它算得出来、只是不展示，那句提醒到此为止。 */}
      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
        <FileTextOutlined /> 保存只记录「改过的那一版」，原始生成的版本不会被覆盖，
        随时可以对照。
      </Typography.Text>
    </Form>
  )
}
