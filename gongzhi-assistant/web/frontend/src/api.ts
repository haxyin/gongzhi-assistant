/**
 * 后端接口。
 *
 * 同源部署，所以路径直接写 `/api/...` 即可——开发时由 Vite proxy 转给 FastAPI，
 * 生产时由 FastAPI 自己 serve。**两端路径一致，不需要环境变量。**
 */

export type ModuleStatus = 'ready' | 'planned' | 'suspended'

export interface ModuleInfo {
  id: string
  name: string
  status: ModuleStatus
  note: string
}

export interface MemoryInfo {
  total?: number
  used?: number
  available?: number
  used_pct?: number
}

export interface DiskInfo {
  total?: number
  used?: number
  free?: number
  used_pct?: number
}

/** 生成能力。R2 定案后生成走云端，断网即不可用——首页最重要的一张卡片。 */
export interface GenerationInfo {
  endpoint: string
  model: string
  available: boolean
  latency_ms: number | null
  detail: string
}

export interface BoxStatus {
  hostname: string
  time: string
  memory: MemoryInfo
  disk: DiskInfo
  generation: GenerationInfo
  modules: ModuleInfo[]
}

async function getJSON<T>(path: string): Promise<T> {
  const resp = await fetch(path, { headers: { Accept: 'application/json' } })
  if (!resp.ok) {
    throw new Error(`${resp.status} ${resp.statusText}`)
  }
  return (await resp.json()) as T
}

export const fetchStatus = () => getJSON<BoxStatus>('/api/status')

// ---------------------------------------------------------------------------
// 知识库
//
// ★ 后端的错误一律是 `{"error": ..., "hint": ...}`（见 `web/backend/kb.py`），
// 所以这一层要把它们翻成人能读的话再抛出去。直接抛 `500 Internal Server Error`
// 等于把「下一步该做什么」丢掉了——而那正是后端特意写进 `hint` 的东西。
// ---------------------------------------------------------------------------

/** 后端明确告知失败的调用。`hint` 是「下一步该做什么」，尽量展示给老师。 */
export class ApiError extends Error {
  status: number
  hint: string
  constructor(status: number, message: string, hint = '') {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.hint = hint
  }
}

/** 把后端的错误体翻成人话。三种形状都要认。 */
async function toApiError(resp: Response): Promise<ApiError> {
  const fallback = `${resp.status} ${resp.statusText}`
  try {
    const body: unknown = await resp.json()
    const detail = (body as { detail?: unknown })?.detail ?? body

    // 形状一：我们自己的 `{"error", "hint"}`
    if (detail && typeof detail === 'object' && 'error' in detail) {
      const d = detail as { error?: string; hint?: string }
      return new ApiError(resp.status, d.error || fallback, d.hint || '')
    }
    // 形状二：FastAPI 的 422 参数校验（`detail` 是一个数组）
    if (Array.isArray(detail)) {
      const msg = detail
        .map((d) => {
          const item = d as { loc?: unknown[]; msg?: string }
          const where = (item.loc ?? []).slice(1).join('.')
          return where ? `${where}: ${item.msg}` : String(item.msg ?? '')
        })
        .filter(Boolean)
        .join('；')
      return new ApiError(resp.status, msg || '请求参数不对', '刷新页面后重试。')
    }
    // 形状三：FastAPI 默认的 `{"detail": "..."}`
    if (typeof detail === 'string') {
      return new ApiError(resp.status, detail)
    }
  } catch {
    // 响应体不是 JSON（比如被反代换了页面）——用状态码兜底
  }
  return new ApiError(resp.status, fallback)
}

/**
 * ★ 写操作成功后「敲一下门」的事件名，让侧边栏的任务队列面板**立刻**刷新。
 *
 * 面板自己也在轮询，但空闲时是 15 秒一次。老师点完「生成」的那几秒里，
 * 页面自己的 4 秒轮询会马上刷新本站的横幅，而侧边栏可能最多等 15 秒才亮起——
 * 那段「我到底点上没有」的焦虑，正是这个面板要治的病。
 *
 * 做法刻意保持最小：**不引入 Context / 状态库**（那会多出第二个真相来源），
 * 只是「写完之后敲一下门」，面板听到就重拉一次。
 */
export const TASKS_CHANGED_EVENT = 'gongzhi:tasks-changed'

/**
 * 所有写操作的唯一出口（`postJSON` / `putJSON` / `postForm` / `delJSON`
 * 都汇到这里）。
 *
 * ★ 敲门只写在这一处：**读操作不走 `send`**（`getJSON` 是另一条路），
 *   所以面板自己的轮询不会把自己敲醒，不会变成自激循环。
 */
async function send<T>(path: string, init: RequestInit): Promise<T> {
  const resp = await fetch(path, init)
  if (!resp.ok) {
    throw await toApiError(resp)
  }
  const body = (await resp.json()) as T
  window.dispatchEvent(new Event(TASKS_CHANGED_EVENT))
  return body
}

const JSON_HEADERS = {
  Accept: 'application/json',
  'Content-Type': 'application/json',
}

function postJSON<T>(path: string, body: unknown): Promise<T> {
  return send<T>(path, { method: 'POST', headers: JSON_HEADERS, body: JSON.stringify(body) })
}

/** PUT。**2026-09-28 才加的**——教案是第一个需要「改一份已有的东西」的模块，
 *  在那之前只有 POST（新建）和 DELETE（删掉）。
 *
 *  ⚠️ 别在页面里手搓 `fetch`：`send` 里那套 `toApiError` 是把后端的
 *  `{"error","hint"}` 翻成人话的唯一地方，绕过它的报错会是一句
 *  「500 Internal Server Error」，而老师该看到的是「下一步做什么」。 */
function putJSON<T>(path: string, body: unknown): Promise<T> {
  return send<T>(path, { method: 'PUT', headers: JSON_HEADERS, body: JSON.stringify(body) })
}

/**
 * 发 FormData。
 *
 * ⚠️ **绝不能手写 `Content-Type`**：浏览器必须自己填
 * `multipart/form-data; boundary=...` 里的 boundary，
 * 手写会丢掉 boundary，后端解析出来是一个空表单（表现为 422 且看不出原因）。
 */
function postForm<T>(path: string, form: FormData): Promise<T> {
  return send<T>(path, { method: 'POST', headers: { Accept: 'application/json' }, body: form })
}

function delJSON<T>(path: string): Promise<T> {
  return send<T>(path, { method: 'DELETE', headers: { Accept: 'application/json' } })
}

export type IngestState = 'pending' | 'parsing' | 'embedding' | 'ready' | 'failed'

export interface CourseRecord {
  course_id: string
  name: string
  code: string | null
  term_year: number
  term_half: number
  created_at: string
}

/** 这门课里**还在入库**的一份资料。`filename` 是给老师看的，
 *  `doc_id` 只出现在日志和测试里。 */
export interface BusyDocument {
  doc_id: string
  filename: string
  state: IngestState
}

/** 这门课里**还在跑**的一个教案任务。
 *  ★ `kind === 'course_plan'` 时 `week` 里存的是**总周数**，不是第几周——
 *    照着它念「第 16 周」会念出一个不存在的任务（同 `Lesson.tsx` 的 `PLAN_KIND`）。 */
export interface BusyJob {
  kind: string
  week: number
}

/** 删课确认框要的事前数字。**只读快照，不是许可**——见 `previewCourseDeletion`。 */
export interface CourseDeletionPreview {
  course_id: string
  course_name: string
  documents: number
  chunks: number
  lessons: number
  /** 其中**老师改过**的周数。确认框要单独提醒一句，那是最心疼的部分。 */
  edited_lessons: number
  jobs: number
  has_plan: boolean
  busy_documents: BusyDocument[]
  busy_jobs: BusyJob[]
}

/** 删成功之后的回执。**每一项都报回去**——只说「已删除」老师没法核对。 */
export interface CourseDeletionResult {
  deleted: boolean
  course_id: string
  course_name: string
  documents: number
  chunks: number
  lessons: number
  jobs: number
  plans: number
}

export interface SourceDoc {
  doc_id: string
  course_id: string
  kind: string
  filename: string
  uri: string
  size_bytes: number
  uploaded_at: string
  parsed: boolean
}

export interface KBDocument {
  doc: SourceDoc
  state: IngestState
  progress: number
  /** 永久失败的原因。★ 和 `note` 不是一回事。 */
  error: string | null
  /** ★ 不是错误：「这份是扫描件，走了 OCR」「共 380 页，只解析了前 60 页」。
   *  状态是 ready 的文档也可能带着它——静默截断比解析失败更糟。 */
  note: string | null
  chunk_count: number
  attempts: number
}

export interface Chunk {
  chunk_id: string
  doc_id: string
  course_id: string
  ordinal: number
  text: string
  locator: string
  page: number | null
  char_len: number
  chapter: string | null
  term: string | null
}

export interface SearchHit {
  chunk: Chunk
  score: number
  doc_title: string
}

export interface KBStats {
  course_count: number
  doc_count: number
  chunk_count: number
  ready_count: number
  pending_count: number
  failed_count: number
  db_bytes: number
}

export interface KBStatus {
  available: boolean
  /** 只在不可用时出现——**必须展示给老师**，不然他只能上盒子猜。 */
  reason?: string
  capabilities: string[]
  stats: KBStats
  outstanding: number
  max_outstanding: number
  max_upload_bytes: number
  note?: string
}

export interface QACitation {
  source_doc_id: string
  source_title: string
  locator: string
  snippet: string
}

export interface RedactionHit {
  kind: string
  layer: string
  placeholder: string
  confidence: number
}

/** 脱敏审计。★ 只有「拦了什么类型」，**不含原文**——所以能安全回给前端。 */
export interface RedactionReport {
  policy: string
  hits: RedactionHit[]
  passed: boolean
  refusal_reason: string | null
  created_at: string | null
}

export interface QAAnswer {
  query_id: string
  /** False = 检索门控判定为无依据而拒答。**这是正常结果，不是错误**。 */
  answered: boolean
  answer: string | null
  citations: QACitation[]
  refusal_reason: string | null
  top_similarity: number | null
  redaction: RedactionReport | null
}

export interface UploadAccepted {
  doc_id: string
  filename: string
  state: IngestState
  note: string | null
}

export interface UploadResult {
  accepted: UploadAccepted[]
  rejected: { filename: string; error: string }[]
  course_id: string
  course_name: string
  outstanding: number
}

export const fetchKBStatus = () => getJSON<KBStatus>('/api/kb/status')

/** 课程列表。`onlyWithDocuments` 只回还有资料在的课（知识库页面用）。
 *
 *  ★ 教案页面**不要**打开它：一门课的资料删光了，它的课程教学计划和教案还在，
 *    从教案页面的课程选择器里消失就等于那些东西没入口了。 */
export const fetchCourses = (onlyWithDocuments = false) =>
  getJSON<{ available: boolean; courses: CourseRecord[] }>(
    `/api/kb/courses${onlyWithDocuments ? '?only_with_documents=true' : ''}`,
  )

export const fetchDocuments = (courseId?: string) =>
  getJSON<{ available: boolean; outstanding: number; documents: KBDocument[] }>(
    courseId ? `/api/kb/documents?course_id=${encodeURIComponent(courseId)}` : '/api/kb/documents',
  )

export const fetchDocument = (docId: string, preview = 5) =>
  getJSON<{ document: KBDocument; chunks: Chunk[] }>(
    `/api/kb/documents/${encodeURIComponent(docId)}?preview=${preview}`,
  )

export const deleteDocument = (docId: string) =>
  delJSON<{ deleted: boolean; doc_id: string }>(
    `/api/kb/documents/${encodeURIComponent(docId)}`,
  )

/** 删这门课会连带删掉什么。**点开确认框时现取。**
 *
 *  ★★ 这是一份**事前快照，不是许可**。它和老师点下确认之间隔着几秒，
 *  中间完全可能有人上传、有人点生成。所以确认框用它把话说准，
 *  而「到底删没删成」由 `deleteCourse` 说了算——它会回 409。
 *
 *  ⚠️ 别把它当成"删除前的检查"去用（比如先预览、再决定发不发 DELETE）：
 *  那等于把后端那道原子闸门拆成两步，而拆掉之后漏进来的资料会变成
 *  **搜得到、点不开的残留**。 */
export const previewCourseDeletion = (courseId: string) =>
  getJSON<CourseDeletionPreview>(
    `/api/kb/courses/${encodeURIComponent(courseId)}/deletion`,
  )

/** 删掉整门课：资料、块、向量、计划、教案、任务记录。**不可撤销。**
 *
 *  ★ 成功时回的是**真实计数**（用它渲染 toast，不要用预览那份快照，
 *  两者可能不一样，而且以这一份为准）。
 *
 *  ⚠️ **409 = 还有活在飞**（有资料在入库 / 有教案任务在跑），此时**一个字节
 *  都没删**，不是"删了一半失败"。文案在后端写好了（点名了文件名和第几周），
 *  照原样展示给老师，别在这里自己拼一句"删除失败"。 */
export const deleteCourse = (courseId: string) =>
  delJSON<CourseDeletionResult>(`/api/kb/courses/${encodeURIComponent(courseId)}`)

export const uploadDocuments = (courseName: string, files: File[], kind = '') => {
  const form = new FormData()
  form.append('course_name', courseName)
  if (kind) form.append('kind', kind)
  for (const f of files) form.append('files', f, f.name)
  return postForm<UploadResult>('/api/kb/documents', form)
}

export const searchKB = (query: string, topK: number, courseId?: string) =>
  postJSON<{ query: string; hits: SearchHit[] }>('/api/kb/search', {
    query,
    top_k: topK,
    course_id: courseId ?? null,
  })

export const askKB = (question: string, courseId?: string) =>
  postJSON<QAAnswer>('/api/kb/ask', { question, course_id: courseId ?? null })

/** 字节数转可读。盒子上的数字动辄几十 GB，直接印字节没人看得懂。 */
export function humanBytes(n?: number): string {
  if (n === undefined || n === null) return '—'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let v = n
  let i = 0
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024
    i += 1
  }
  return `${v.toFixed(i === 0 ? 0 : 1)} ${units[i]}`
}

// ---------------------------------------------------------------------------
// 教案
//
// ★ 生成全是**异步**的（一次云端调用实测 16–52 秒，整门课十几分钟），
// 所以这一层每个生成函数回的都是 `job_id`，进度靠轮询任务拿到。
// 同步等一个 16 周的批量 = 浏览器必然超时。
// ---------------------------------------------------------------------------

export type JobState = 'pending' | 'running' | 'succeeded' | 'failed'

export interface LearningOutcome {
  outcome_id: string
  statement: string
  verb_level: string
  /** ★ 由质量门判定。模型不写这个字段时默认 true，所以**不能只看它**。 */
  measurable: boolean
}

export interface AssessmentItem {
  item_id: string
  kind: string
  description: string
  weight: number
  covers_outcome_ids: string[]
  /** 这项考的是哪一层认知能力。`null` = 模型**没申报**，不等于对上了。 */
  level: string | null
}

export interface AlignmentGap {
  kind: string
  outcome_id: string | null
  item_id: string | null
  detail: string
}

/** 目标-考核对齐审计。
 *
 * ⚠️⚠️ **通过不等于对齐成立**：审计只能查模型**自己申报**的对应关系，
 * 它把 `covers_outcome_ids` 填得乐观一点就能空洞地通过。确定性检查
 * 只拦得住**结构性**不一致。这句要显示在界面上，别只写在注释里。
 */
export interface AlignmentReport {
  passed: boolean
  score: number
  gaps: AlignmentGap[]
  created_at: string
}

export interface SlideOutline {
  title: string
  bullets: string[]
  notes: string | null
}

export interface LessonPlan {
  lesson_id: string
  course_id: string
  week: number
  title: string
  outcomes: LearningOutcome[]
  knowledge_points: string[]
  key_points: string[]
  difficult_points: string[]
  activities: string[]
  slides_outline: SlideOutline[]
  homework: string | null
  duration_min: number
  /** 出处。★ 不是模型产出的，是生成后注入的——**必填且非空**。 */
  citations: QACitation[]
}

export interface CoverageState {
  course_id: string
  covered_points: string[]
  /** ★ 硬保证（id 对 id）；`covered_points` 只是**尽力而为**（自由文本去重必漏）。 */
  covered_outcome_ids: string[]
  last_week: number
}

export interface CoursePlan {
  plan_id: string
  course: { course_id: string; name: string; code?: string | null; term: { year: number; half: number } }
  outcomes: LearningOutcome[]
  assessments: AssessmentItem[]
  /** 教学日历：week -> 主题。JSON 的键永远是字符串。 */
  schedule: Record<string, string>
  lessons: LessonPlan[]
  alignment: AlignmentReport | null
  coverage: CoverageState | null
}

export interface LessonRecord {
  lesson_id: string
  course_id: string
  week: number
  generated: LessonPlan
  /** ⚠️ `null` = **老师还没看过**，不是「看过但没改」。两者在指标里不一样。 */
  edited: LessonPlan | null
  /** 服务端算好的：覆盖折算与导出用的都是生效版本。 */
  effective_is_edited: boolean
  /** 生成这一周时教学日历上写的主题。
   *
   * ⚠️ `null` = **不知道**（v3 迁移之前生成的老教案），不是「没有主题」。
   *   页面对这种情况**不许猜**——见 `stale`。 */
  source_topic: string | null
  /** ★ 「这一周的教案是按**旧**主题生成的」，周次表据此打「需重新生成」。
   *
   * 服务端精确比对 `source_topic` 与当前日历得出，零猜测。
   * ⚠️ `source_topic` 为 `null` 时**恒为 false**：不知道就不标，
   *   猜"老教案都过期"会让老师把十几周全部重生成（十几次云端调用）。
   * ⚠️ 过期的教案**照旧**参与覆盖折算与导出——它仍是当前最好的信息。 */
  stale: boolean
}

export interface LessonJob {
  job_id: string
  course_id: string
  week: number
  kind: string
  state: JobState
  attempts: number
  error: string | null
  created_at: string
  updated_at: string | null
}

export interface LessonStatus {
  available: boolean
  /** 只在不可用时出现。★ 多半是「这门课还没传资料」而不是教案坏了。 */
  reason?: string
  capabilities: string[]
  formats: string[]
  max_weeks_per_batch: number
}

/** PRD 6.1 的验收指标「教案人工修改率」（≤ 20%）。
 *
 * ★★ 三个比率在**样本为空时是 `null`，绝不是 `0`**。
 *   `null` = 还没有审过任何一周；`0` 只表示「真的审过、且真的没改」（一次通过）。
 *   渲染时**不许** `?? 0` —— 那会把「没样本」画成一个漂亮的 0% 达标。
 *   定义与理由见 `contracts/lesson.py` 的 `EditStats`。
 */
export interface EditStats {
  weeks_generated: number
  /** `edited` 非空 = 老师**看过**这一版。 */
  weeks_reviewed: number
  /** 看过且内容真变了。看过但原样通过的**不计入**（那是好消息）。 */
  weeks_changed: number
  /** `weeks_reviewed / weeks_generated`。分母为 0 时是 `null`。 */
  review_coverage: number | null
  /** ★ PRD 那个数：`weeks_changed / weeks_reviewed`。分母为 0 时是 `null`。 */
  edit_rate: number | null
  /** 改动幅度：已审阅的周里内容平均变了多少（没改的按 0 计入）。周数为 0 时是 `null`。 */
  avg_change: number | null
}

export interface LessonList {
  available: boolean
  course_id: string
  total_weeks: number
  lessons: LessonRecord[]
  /** ★ 缺口必须报出来：第 4 周失败后第 5 周仍会生成，但老师要知道第 4 周是空的。 */
  missing_weeks: number[]
  coverage: CoverageState | null
  /** ★ PRD 6.1 的人工修改率。服务端用**同一份 records**折出来的，与 `coverage` 并列。 */
  edit_stats: EditStats
  jobs: LessonJob[]
  pending: number
}

export const fetchLessonStatus = () => getJSON<LessonStatus>('/api/lesson/status')

export const fetchCoursePlan = (courseId: string) =>
  getJSON<{ available: boolean; course_id: string; plan: CoursePlan | null }>(
    `/api/lesson/courses/${encodeURIComponent(courseId)}/plan`,
  )

export const createCoursePlan = (courseId: string, totalWeeks: number) =>
  postJSON<{ job_id: string | null; plan_id: string | null; created: boolean; note?: string }>(
    `/api/lesson/courses/${encodeURIComponent(courseId)}/plan`,
    { total_weeks: totalWeeks },
  )

/** 删掉课程教学计划，**连同已经生成的逐周教案**。
 *
 * ★ `cascade` 必须**显式**传 `true`：后端在「已有教案但没带这个标记」时
 *   回 409，把「会删掉几周教案」再摆一次。页面上的确认框已经说过一遍，
 *   这里是给**绕过页面调接口**的人留的第二道闸门。
 */
export const deleteCoursePlan = (courseId: string) =>
  delJSON<{
    deleted: boolean
    course_id: string
    deleted_lessons: number
    deleted_jobs: number
  }>(`/api/lesson/courses/${encodeURIComponent(courseId)}/plan?cascade=true`)

/** 改教学日历：周数和（或）若干周的主题。
 *
 * ★ **两个字段都可以不传，不传就是"不动"**。`schedule` 到后端是**局部合并**，
 *   所以只改一周时只带那一周——带整个日历的话，一个手滑就把别的周抹了。
 *
 * ★ `dropLessons` 必须**显式**传 `true`：后端在「改小周数会删掉教案但没带
 *   这个标记」时回 409，并点名是哪几周。页面上的确认框已经说过一遍，
 *   这里是给**绕过页面调接口**的人留的第二道闸门（同 `deleteCoursePlan`）。
 */
export const patchCoursePlan = (
  courseId: string,
  patch: { total_weeks?: number; schedule?: Record<number, string> },
  dropLessons = false,
) =>
  send<{
    updated: boolean
    course_id: string
    total_weeks: number
    dropped_lessons: number
    dropped_jobs: number
    dropped_weeks: number[]
    /** ★ 哪几周需要重新生成。后端**就地**算好，toast 可以直接报周次。 */
    need_regeneration: number[]
    /** ★ 本来就存在的越界教案（`week` > 周数），不是这次改出来的。
     *  它们不在周次表里、点不到，但仍算「已讲过」——后端把这一点
     *  写进了 `note`，前端只要原样显示就够了。 */
    out_of_range_lessons: number[]
    note: string
  }>(`/api/lesson/courses/${encodeURIComponent(courseId)}/plan${dropLessons ? '?drop_lessons=true' : ''}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
    body: JSON.stringify(patch),
  })

export const fetchLessons = (courseId: string) =>
  getJSON<LessonList>(`/api/lesson/courses/${encodeURIComponent(courseId)}/lessons`)

/** 请模型把**一条**学习目标改写成能出题考的说法。**预览，不落库。**
 *
 * ★ 这是本模块唯一一条**同步**的生成接口（房规是 202 + job_id）：
 *   提示词里没有资料片段、没有教学日历，量级 3–10 秒，老师就盯着框等。
 *
 * ⚠️ **不要自动重试**：重试就是重花一次钱。失败让老师自己点。
 */
export const rewriteOutcome = (courseId: string, outcomeId: string) =>
  postJSON<{
    course_id: string
    outcome_id: string
    original: LearningOutcome
    proposed: LearningOutcome
    /** 模型改完**仍然不可考**时的提示。不是错误——那个写法照样摆给老师看。 */
    warning: string | null
    note: string
  }>(
    `/api/lesson/courses/${encodeURIComponent(courseId)}/plan/outcomes/${encodeURIComponent(outcomeId)}/rewrite`,
    {},
  )


/** 保存改写后的学习目标，**并让后端重算对齐审计**。
 *
 * ★ 返回的 `alignment` 是重算后的，面板直接用它刷新，**不用再拉一次计划**。
 *
 * ★ `base_statement` 是乐观锁：预览到确认之间这句话被别人改过时后端回 409。
 *   它填的是**预览时看到的那一句**（不是老师改后的那一句）。
 */
export const commitOutcomeRewrite = (
  courseId: string,
  outcomeId: string,
  body: { statement: string; verb_level: string; base_statement?: string | null },
) =>
  send<{
    saved: boolean
    course_id: string
    outcome_id: string
    outcome: LearningOutcome
    alignment: AlignmentReport
    note: string
  }>(
    `/api/lesson/courses/${encodeURIComponent(courseId)}/plan/outcomes/${encodeURIComponent(outcomeId)}`,
    {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      body: JSON.stringify(body),
    },
  )

/** 往计划里**加一条**学习目标。★ 编号由后端分配（`max + 1`），前端不许拼。
 *
 * ★ `alignment` 是**重算后**的，面板直接用它刷新，不用再拉一次计划。
 *
 * ★ 「不可测量」的说法在这里**收**（和 `commitOutcomeRewrite` 相反）：
 *   老师可能先加一句占位、回头再改。提醒交给行上的橙色标签。
 */
export const addOutcome = (
  courseId: string,
  body: { statement: string; verb_level: string },
) =>
  postJSON<{
    added: boolean
    course_id: string
    outcome: LearningOutcome
    alignment: AlignmentReport
    note: string
  }>(`/api/lesson/courses/${encodeURIComponent(courseId)}/plan/outcomes`, body)

/** 删掉一条学习目标，**并让后端重算对齐审计**。
 *
 * ★ `orphaned_assessments` = 删完之后**挂空了的考核项编号**。
 *   toast 必须点名——页面上唯一会报警的对齐面板是关着的，
 *   不点名的话这次删除**没有任何提示**。
 */
export const deleteOutcome = (courseId: string, outcomeId: string) =>
  send<{
    deleted: boolean
    course_id: string
    outcome_id: string
    alignment: AlignmentReport
    orphaned_assessments: string[]
    note: string
  }>(
    `/api/lesson/courses/${encodeURIComponent(courseId)}/plan/outcomes/${encodeURIComponent(outcomeId)}`,
    { method: 'DELETE', headers: { Accept: 'application/json' } },
  )

/** 改考核项权重。**只传改过的那些**，`{"A-2": 0.3}`。
 *
 * ⚠️ 权重是 **0..1 的小数**，不是百分数。页面上按 % 填，
 *   传输一律小数——这里不替谁乘除，省得两边各说各话。
 *
 * ★ **不校验合计、不归一化**：老师填 95% 就存 95%。
 *   `total_weight` 带回来给页面显示 + 提醒，但不拦保存。
 *
 * ★ `item_id` 对不上就是这一路的乐观锁：计划被重生成过 → 后端回 409，
 *   一个字节都不写（所以**不要**自动重试）。
 */
export const patchAssessmentWeights = (
  courseId: string,
  weights: Record<string, number>,
) =>
  send<{
    saved: boolean
    course_id: string
    assessments: AssessmentItem[]
    /** ★ 0..1 的小数。页面 ×100 显示。 */
    total_weight: number
    alignment: AlignmentReport | null
    note: string
  }>(`/api/lesson/courses/${encodeURIComponent(courseId)}/plan/assessments`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
    body: JSON.stringify({ weights }),
  })

export const enqueueWeeks = (courseId: string, weeks: number[], kind = 'lesson') =>
  postJSON<{
    course_id: string
    kind: string
    job_ids: string[]
    added: number
    skipped: number[]
    pending: number
  }>(`/api/lesson/courses/${encodeURIComponent(courseId)}/lessons`, { weeks, kind })

/** 让 AI 按**这一周的教案**给课件大纲的第 `page` 页起草要点与备注。
 *
 * ★★ **同步**（房规的第三条书面例外）：秒级、无检索、老师盯着等。
 *
 * ★★ **草稿不落库**：产出写进表单字段，老师核对后走**现有的** `saveLesson`
 *   （整对象 `PUT`）保存。所以这条调用**不改变任何已存的数据**。
 *   ⚠️ 关掉抽屉 = 丢掉草稿，和页面别处一个规矩。
 *
 * ⚠️ 失败时**不要自动重试**：这是花钱的调用（重试 = 再花一次），
 *   而且 502 / 422 重试一次还是同样结果。
 */
export const draftSlide = (
  courseId: string,
  week: number,
  body: { page: number; title: string; bullets?: string[]; notes?: string | null },
) =>
  postJSON<{
    course_id: string
    week: number
    page: number
    bullets: string[]
    notes: string
    /** ★ 给老师看的一句话：这是草稿、还没保存、关掉抽屉就丢了。 */
    note: string
  }>(
    `/api/lesson/courses/${encodeURIComponent(courseId)}/lessons/${week}/slides/draft`,
    body,
  )

export const fetchLesson = (courseId: string, week: number) =>
  getJSON<LessonRecord & { course_id: string; week: number }>(
    `/api/lesson/courses/${encodeURIComponent(courseId)}/lessons/${week}`,
  )

/** 保存老师改过的那一版。
 *
 * ⚠️ 后端**只写编辑版**，生成版一个字节都不动——「人工修改率」是两者比出来的。
 * 所以别在保存前把 `generated` 也一起改掉，那会让指标失真。
 */
export const saveLesson = (courseId: string, week: number, plan: LessonPlan) =>
  putJSON<{ saved: boolean }>(
    `/api/lesson/courses/${encodeURIComponent(courseId)}/lessons/${week}`,
    plan,
  )

export const deleteLesson = (courseId: string, week: number) =>
  delJSON<{ deleted: boolean }>(
    `/api/lesson/courses/${encodeURIComponent(courseId)}/lessons/${week}`,
  )

export const fetchLessonMarkdown = (courseId: string, week: number) =>
  getJSON<{ markdown: string }>(
    `/api/lesson/courses/${encodeURIComponent(courseId)}/lessons/${week}/preview`,
  )

export const fetchLessonJobs = (courseId?: string) =>
  getJSON<{ available: boolean; jobs: LessonJob[] }>(
    courseId ? `/api/lesson/jobs?course_id=${encodeURIComponent(courseId)}` : '/api/lesson/jobs',
  )

export const fetchLessonJob = (jobId: string) =>
  getJSON<{ job: LessonJob }>(`/api/lesson/jobs/${encodeURIComponent(jobId)}`)

// ---------------------------------------------------------------------------
// 任务队列（侧边栏面板）
//
// ★ 一个**聚合**只读接口，不是把 `/api/kb/documents` + `/api/lesson/jobs`
// 拉回来自己拼。理由在后端 `contracts/tasks.py` 的模块 docstring 里：
// 主要是「哪些状态算在飞」只能有**一份**定义，抄到 TS 里一旦漂移，
// 症状是**面板说「空闲」而删课回 409**，两边都不报错。
// ---------------------------------------------------------------------------

/**
 * 两条流水线。★ 它们是**两个独立的后台线程**，会同时跑——
 * 所以面板渲染成两条并列的泳道，**不是一条队**。
 * 「依次执行」只在教案泳道内部是真的（同一门课不排完第 3 周不会碰第 4 周）。
 */
export type TaskLane = 'ingest' | 'lesson'

export interface TaskItem {
  lane: TaskLane
  task_id: string
  course_id: string
  /** 课程名。查不到时后端会退回 `course_id`，不会是空字符串。 */
  course_name: string
  /**
   * ★ **服务端拼好的人话**（文件名 / 「第 3 周」/「课程教学计划」），
   *   **原样渲染**。
   *
   *   前端不自己拼，是为了让「认 kind」只有一处——`course_plan` 那个任务的
   *   `week` 列里存的是**总周数**，前端一认错就会渲染出一个
   *   「第 16 周」这种根本不存在的任务。所以这里也**不出现** `'course_plan'`。
   */
  label: string
  state: string
  state_cn: string
  /**
   * ★ **只有入库的向量化阶段才非 null。**
   *
   *   `documents.progress` 在解析开始时会被置成 `0.5`，那是**哨兵不是进度**；
   *   服务端已经把它滤成 `null` 了。**不要**拿 `state` 自己再判一次要不要
   *   画进度条——照单全收会把一份扫描件的进度条钉死在 50%。
   */
  progress: number | null
  /**
   * 入队时刻。★ 算出来的是**「已经等了 N 分钟」，不是「已运行」**——
   * `documents` 和 `lesson_jobs` 都**没有 `started_at`**，
   * 我们分不清「在排队」和「正在跑」，就不声称能分清。
   */
  queued_at: string
  kind: string | null
  /** ★ 教案任务的周次。`course_plan` 恒为 `null`（见 `total_weeks`）。 */
  week: number | null
  /** 仅 `course_plan`：这门课一共几周。 */
  total_weeks: number | null
}

export interface TaskQueue {
  /** 资料入库泳道。按上传先后。 */
  ingest: TaskItem[]
  /** 教案生成泳道。正在跑的在最前，其余按周次。 */
  lesson: TaskItem[]
  /** ★ 前端**唯一**的显隐判据：为 0 就整块不渲染（含折叠态的徽标）。 */
  total: number
  /** 只作诊断，**不参与显隐判定**——不可用时两列本来就空、`total` 就是 0。 */
  kb_available: boolean
  lesson_available: boolean
}

export const fetchTasks = () => getJSON<TaskQueue>('/api/tasks')

// ---------------------------------------------------------------------------
// 下载
// ---------------------------------------------------------------------------

/**
 * 从 `Content-Disposition` 里取文件名。
 *
 * ★ 后端用 RFC 5987 编码中文名（`filename*=UTF-8''%E7%AC%AC3%E5%91%A8...`），
 * 因为 HTTP 头是 latin-1 的，中文直接写进去就是乱码。这里必须**优先读
 * `filename*`**：先读 `filename=` 的话拿到的是后端给的 ASCII 退路
 * （下划线版），中文全没了。
 */
function filenameFrom(header: string | null, fallback: string): string {
  if (!header) return fallback
  const star = /filename\*=UTF-8''([^;]+)/i.exec(header)
  if (star) {
    try {
      return decodeURIComponent(star[1])
    } catch {
      // 编码坏了就退回 ASCII 版本，总比不下载好
    }
  }
  const plain = /filename="?([^";]+)"?/i.exec(header)
  return plain ? plain[1] : fallback
}

/**
 * 下载一个文件。
 *
 * ⚠️ **不能直接把 `window.open(url)` 或 `<a href>` 指过去**：那样
 * 「渲染库没装（503）」「这一周没有教案（404）」都会被浏览器当成一次
 * 普通的页面跳转，老师只会看到一个新标签页闪一下，**什么提示都没有**。
 * 走 fetch 才能把后端那句「下一步装什么」显示出来。
 */
async function download(path: string, fallbackName: string): Promise<void> {
  const resp = await fetch(path, { headers: { Accept: '*/*' } })
  if (!resp.ok) {
    throw await toApiError(resp)
  }
  const blob = await resp.blob()
  const name = filenameFrom(resp.headers.get('Content-Disposition'), fallbackName)
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = name
  document.body.appendChild(a)
  a.click()
  a.remove()
  // 立刻 revoke 会让某些浏览器（Safari）来不及取数据，挪到下一轮事件循环
  setTimeout(() => URL.revokeObjectURL(url), 0)
}

export const exportLesson = (courseId: string, week: number, fmt: string) =>
  download(
    `/api/lesson/courses/${encodeURIComponent(courseId)}/lessons/${week}/export?fmt=${encodeURIComponent(fmt)}`,
    `第${week}周.${fmt === 'markdown' ? 'md' : fmt}`,
  )

// ---------------------------------------------------------------------------
// 学生评级（PRD 6.6 / 第 7 章）
//
// ★★ 这个模块有一条贯穿前后端的纪律，前端这一层同样要守：
//
//    `StudentRating.rating === null` 的意思是**没有样本**（一条记录都没有，
//    或者有记录但一条都没被计入），**不是 0 分**。页面上必须显示
//    「暂无记录——无法评级」，源码里**不许出现 `r.rating?.total ?? 0`
//    这类兜底**——它会把「没数据」显示成「考了 0 分」，而 D 等是要影响
//    评优的。契约层有硬校验（`StudentRating._no_sample_must_not_look_like_a_score`），
//    前端漂移守卫也在盯着这一条。
//
//    同理，解释文字（`GET /ratings/{id}` 返回的 `explanation`）**一律由服务端
//    产出、前端原样渲染**，不许拿 `raw_score * weight` 在 TS 里重算——
//    两处各算一遍迟早分叉，而它是给老师和申诉学生当依据看的
//    （PIPL 的「可解释」那一项就落在这里）。
// ---------------------------------------------------------------------------

/** 学期。★ 评级是**按学期**算的：同一个学生在不同学期是两个不同的结果，
 *  申诉冻结的也是某一个学期的那一份。 */
export interface Term {
  year: number
  /** 1 = 秋季学期，2 = 春季学期 */
  half: number
}

/** 拼 query string。空值（`undefined` / `null` / `''`）一律不出现——把
 *  `?class_name=` 发出去会被后端当成一个空字符串的筛选项，而不是"没筛"。 */
function withQuery(
  path: string,
  params: Record<string, string | number | undefined | null>,
): string {
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null && value !== '') {
      search.set(key, String(value))
    }
  }
  const qs = search.toString()
  return qs ? `${path}?${qs}` : path
}

// ── 四维记录 ────────────────────────────────────────────────────────────

/** 记录的四个维度。`kind` 只出现在**请求**里（`POST /students/{id}/records`）；
 *  读回来的时候后端按维度分了组（见 `StudentDetail.records`），
 *  记录本身不带 `kind`。 */
export type RecordKind = 'academic' | 'position' | 'activity' | 'award'

/** 记录的来源。注释抄自 `contracts/student.py` 的 `RecordSource`。 */
export type RecordSource =
  | 'self_reported'
  | 'organizer'
  | 'certificate'
  | 'counselor'
  | 'registrar'
  | 'teacher'

export type VerificationStatus = 'unverified' | 'pending' | 'verified' | 'rejected'

export type PositionLevel = 'presidium' | 'minister' | 'member' | 'none'
export type AwardLevel = 'national' | 'provincial' | 'school' | 'college' | 'none'

/** 四个维度**共有**的那部分字段（契约里是 `_RecordBase`）。 */
export interface StudentRecordBase {
  record_id: string
  student_id: string
  term: Term
  source: RecordSource
  verification: VerificationStatus
  verified_by: string | null
  verified_at: string | null
  /** 佐证材料**本地路径**。见 `SourceDoc`：不上云。 */
  evidence_uri: string | null
  note: string | null
}

/** ① 学科成绩。`score_100` 是归一化到百分制之后的分数。 */
export interface AcademicRecord extends StudentRecordBase {
  course_id: string
  score_100: number
  gpa: number | null
  /** 成绩凭据。★ 导入落成的记录这里是 `import:<批次>:<行号>`。 */
  final_grade_ref: string | null
}

/** ② 学生职务。 */
export interface PositionRecord extends StudentRecordBase {
  title: string
  level: PositionLevel
  organization: string | null
}

/** ③ 校园活动。**一条记录 = 一次参与**（分数由配置的每次分值算出，不在这里）。 */
export interface ActivityRecord extends StudentRecordBase {
  activity_name: string
  activity_type: string | null
  hours: number | null
}

/** ④ 活动奖励。 */
export interface AwardRecord extends StudentRecordBase {
  award_name: string
  level: AwardLevel
}

/** 四个维度的记录，**一次全给**（详情抽屉里就是四张表）。 */
export interface StudentRecords {
  academic: AcademicRecord[]
  position: PositionRecord[]
  activity: ActivityRecord[]
  award: AwardRecord[]
}

export interface StudentProfile {
  student_id: string
  name: string
  class_name: string | null
  major: string | null
  enrolled_year: number | null
}

// ── 评级 ────────────────────────────────────────────────────────────────

export type RatingGrade = 'A+' | 'A' | 'B' | 'C' | 'D'

/** 单个维度的得分分解。★ 可解释性的最小单位，能追到具体的 `record_id`。 */
export interface DimensionScore {
  dimension: string
  raw_score: number
  weight: number
  /** ★ `raw_score * weight`。**只用来显示**，别拿它去推别的数。 */
  contribution: number
  included_records: string[]
  excluded_records: string[]
  notes: string[]
}

export interface CompositeRating {
  student_id: string
  term: Term
  computed_at: string
  config_version: string
  total: number
  grade: RatingGrade
  /** 恒非空（契约里是 `min_length=1`）——构造不出没有分解的评级。 */
  breakdown: DimensionScore[]
  verified_only: boolean
  calibration_notes: string[]
  /** ★ 处于申诉中。**这个结果不该对外使用**（不是"仅供参考"那么轻）。 */
  disputed: boolean
  appeal_id: string | null
}

/** 一名学生的评级结果，**外加「有没有样本」这一层**。
 *
 *  ★★ `rating` 是 `null` 时必须渲染成「暂无记录——无法评级」，
 *     **绝不许兜成 0 分**。见文件顶部那段纪律。 */
export interface StudentRating {
  student_id: string
  name: string
  class_name: string | null
  term: Term
  /** 该学期的**全部**记录条数（不论是否计入） */
  record_count: number
  /** 其中真正参与计算的条数。为 0 ⇒ `rating` 必为 `null` */
  counted_count: number
  rating: CompositeRating | null
  /** `rating === null` 时，服务端写好的一句话：为什么没有样本 */
  reason: string | null
}

export interface RatingList {
  ratings: StudentRating[]
  term: Term
  /** 这一版配置的标定说明，不是某个学生的——列表页顶上那条横幅用它。 */
  calibration_notes: string[]
  config_version: string
}

export interface RatingDetail {
  rating: StudentRating
  /** ★★ 服务端产出的解释文字，**原样渲染**。别自己重算。 */
  explanation: string[]
  term: Term
}

// ── 配置 ────────────────────────────────────────────────────────────────

/** 四维权重。★ 四项之和必须为 1.0（契约里是硬校验，不是建议）。 */
export interface RatingWeights {
  academic: number
  position: number
  activity: number
  award: number
}

export interface RatingConfig {
  version: string
  weights: RatingWeights
  /** 职务档位 → 分。键是 `PositionLevel` 的取值。 */
  position_scores: Record<string, number>
  activity_points_per: number
  activity_cap: number
  /** 奖励档位 → 分。键是 `AwardLevel` 的取值。 */
  award_scores: Record<string, number>
  /** ★ 打开之后只有**已核验**的记录计分。对外使用评级时应当打开。 */
  verified_only: boolean
}

/** 存配置的请求体。**不含 `version`**——版本号由服务端分配，
 *  让客户端指定等于让两次并发保存可能撞同一个版本号，而旧的那一版
 *  必须逐字节不动（历史申诉指向的就是它）。 */
export interface RatingConfigBody {
  weights: RatingWeights
  /** ★ 缺的档位由服务端用默认值补齐，不会把没提到的那几档抹成 0。 */
  position_scores: Record<string, number>
  award_scores: Record<string, number>
  activity_points_per: number
  activity_cap: number
  verified_only: boolean
  note?: string | null
}

export interface RatingConfigView {
  available: boolean
  config: RatingConfig
  version: string
  /** ★ 服务端产出的**标定说明**，原样渲染。那是给校方核对赋分合理性的。 */
  calibration_notes: string[]
}

export interface RatingConfigSaved {
  saved: ConfigVersion
  config: RatingConfig
  calibration_notes: string[]
}

/** 配置的一个历史版本。★ 配置**不可变**：改配置是新增一版，旧版一字不动。 */
export interface ConfigVersion {
  version: string
  created_at: string
  created_by: string | null
  note: string | null
  is_active: boolean
}

// ── 申诉 ────────────────────────────────────────────────────────────────

export type AppealState = 'open' | 'under_review' | 'upheld' | 'adjusted' | 'rejected'

/** 正在**冻结**评级的两个状态。★ 与 `contracts/student.py` 的
 *  `FREEZING_APPEAL_STATES` 是同一份判据——那边是唯一一份定义，
 *  这里只用来决定标签颜色与「冻结中」提示，不参与任何计算。 */
export const FREEZING_APPEAL_STATES: AppealState[] = ['open', 'under_review']

export interface RatingAppeal {
  appeal_id: string
  student_id: string
  term: Term
  /** 代录这条申诉的老师/辅导员。★ 本项目只做教师侧代录。 */
  filed_by: string | null
  rating_config_version: string
  filed_at: string
  reason: string
  disputed_dimensions: string[]
  state: AppealState
  /** ★★ **发起那一刻的冻结快照，不是当前值。** 申诉是法律事件，
   *  要回答的是「学生提出异议时数字是多少」；而重算是「现在是多少」。 */
  disputed_rating: CompositeRating | null
  resolved_at: string | null
  resolved_by: string | null
  resolution_note: string | null
}

export interface AppealPayload {
  student_id: string
  term: Term
  reason: string
  filed_by?: string | null
  disputed_dimensions?: string[]
}

export interface ResolvePayload {
  /** ★ 只能是终态（`upheld` / `adjusted` / `rejected`）——设回冻结态
   *  会让这条申诉永远解不了冻。 */
  state: AppealState
  resolved_by?: string | null
  resolution_note?: string | null
}

export interface AppealDetail {
  appeal: RatingAppeal
  /** 「现在重算出来是多少」——与 `appeal.disputed_rating` **并排显示**，
   *  绝不混成一个数。 */
  current: StudentRating | null
  explanation: string[]
  /** ★ 快照记的那一版配置。没有它，「那时候是这么算的」答不出来。 */
  disputed_config: RatingConfig | null
}

// ── 导入 ────────────────────────────────────────────────────────────────

/** ★ 只有两类。职务/活动/奖励没有自然键，重导会重复计分，只做逐条录入。 */
export type ImportKind = 'roster' | 'scores'
export type ImportState = 'staged' | 'reviewing' | 'confirmed' | 'discarded'
export type MatchState = 'matched' | 'name_mismatch' | 'unmatched' | 'duplicate'
export type Resolution = 'pending' | 'accept' | 'ignore' | 'create' | 'remap'

export interface ImportBatch {
  import_id: string
  kind: ImportKind
  filename: string
  state: ImportState
  course_id: string | null
  term: Term | null
  default_source: RecordSource
  total_rows: number
  /** 文件表头的原文，给列名映射界面用 */
  detected_columns: string[]
  column_map: Record<string, string>
  created_by: string | null
  created_at: string
  confirmed_at: string | null
  confirmed_by: string | null
  note: string | null
}

export interface ImportRow {
  row_id: string
  import_id: string
  /** 原文件里的行号——报错要指得到具体哪一行 */
  row_number: number
  raw_student_id: string | null
  raw_name: string | null
  norm_student_id: string | null
  norm_name: string | null
  /** ★ 归一化**改变了**值（全角/Excel 数值化的学号）。这类行要留痕。 */
  normalized: boolean
  match_state: MatchState
  matched_student_id: string | null
  /** 名册外、但姓名唯一命中时的**建议**。★ 建议不是采纳。 */
  suggested_student_id: string | null
  resolution: Resolution
  score: number | null
  /** ★ 只有名册行有：文件里那一列「班级」。确认时会**覆盖**已有班级。 */
  class_name: string | null
  record_id: string | null
  /** 给老师看的一句话（姓名不符时含两端的差异） */
  message: string | null
}

export interface ImportCounts {
  matched: number
  name_mismatch: number
  unmatched: number
  duplicate: number
  /** ★ 「还没处置」的唯一定义。不为 0 就不许确认整批。 */
  pending: number
  total: number
}

export interface RowDecision {
  row_id: string
  resolution: Resolution
  /** 只有 `remap` 用得上 */
  student_id?: string | null
}

export interface ImportDetail {
  batch: ImportBatch
  /** 后端不可用时可能是 `null`——那时整页只显示「不可用 + 原因」。 */
  counts: ImportCounts | null
  rows?: ImportRow[]
}

export interface ImportUploadFields {
  kind: ImportKind
  course_id?: string
  term?: Term
  created_by?: string
}

// ── 状态 ────────────────────────────────────────────────────────────────

export interface RatingStatus {
  /** ★ 后端不可用也是 **200**，靠这个字段说事——不是一个错误。 */
  available: boolean
  /** `roster` / `records` / `rating` / `explain` / `appeal` / `config` / `import` */
  capabilities: string[]
  max_import_bytes: number
  max_import_rows: number
  max_row_decisions: number
  stats: {
    students: number
    imports: number
    config_versions: number
    /** ★ 只数**冻结中**的（`open` / `under_review`），已裁决的不算。 */
    appeals_open: number
  }
  /** 只在 `available === false` 时出现 */
  reason?: string
}

// ── 请求 ────────────────────────────────────────────────────────────────

export const fetchRatingStatus = () => getJSON<RatingStatus>('/api/rating/status')

export const fetchRatingConfig = () => getJSON<RatingConfigView>('/api/rating/config')

export const saveRatingConfig = (body: RatingConfigBody) =>
  putJSON<RatingConfigSaved>('/api/rating/config', body)

export const fetchConfigVersions = () =>
  getJSON<{ versions: ConfigVersion[] }>('/api/rating/config/versions')

export const fetchConfigVersion = (version: string) =>
  getJSON<{ config: RatingConfig; calibration_notes: string[] }>(
    `/api/rating/config/versions/${encodeURIComponent(version)}`,
  )

export const fetchStudents = (params: { class_name?: string; query?: string } = {}) =>
  getJSON<{ students: StudentProfile[]; classes: string[] }>(
    withQuery('/api/rating/students', params),
  )

export interface StudentProfileBody {
  student_id: string
  name: string
  class_name?: string | null
  major?: string | null
  enrolled_year?: number | null
}

/** 新增或更新一名学生（**同一学号就是更新**）。 */
export const saveStudent = (body: StudentProfileBody) =>
  postJSON<{ student: StudentProfile }>('/api/rating/students', body)

/** 学生详情。**不给学期时 `rating` 是 `null`**——那不是「这个人不存在」
 *  （人就在 `student` 里），只是"选个学期看评级"。 */
export const fetchStudent = (studentId: string, term?: Term) =>
  getJSON<{
    student: StudentProfile
    records: StudentRecords
    /** 每个维度允许填的字段，与 `RECORD_FIELDS` 同源——逐条补录的表单按它生成 */
    record_fields: Record<string, string[]>
    rating: StudentRating | null
  }>(
    withQuery(`/api/rating/students/${encodeURIComponent(studentId)}`, {
      year: term?.year,
      half: term?.half,
    }),
  )

export const deleteStudent = (studentId: string) =>
  delJSON<{ deleted: string }>(`/api/rating/students/${encodeURIComponent(studentId)}`)

export interface RecordPayload {
  kind: RecordKind
  term: Term
  /** ★ 字段名要**恰好**是这个维度允许的那些（见 `record_fields`）：
   *  多传一个会被路由层 400 挡下，而不是被静默忽略。 */
  fields: Record<string, unknown>
  source?: RecordSource
  evidence_uri?: string | null
  note?: string | null
}

export const addStudentRecord = (studentId: string, body: RecordPayload) =>
  postJSON<{ record: StudentRecordBase; kind: RecordKind }>(
    `/api/rating/students/${encodeURIComponent(studentId)}/records`,
    body,
  )

export const deleteStudentRecord = (recordId: string) =>
  delJSON<{ deleted: string }>(`/api/rating/records/${encodeURIComponent(recordId)}`)

export const fetchRatings = (term: Term, className?: string) =>
  getJSON<RatingList>(
    withQuery('/api/rating/ratings', {
      year: term.year,
      half: term.half,
      class_name: className,
    }),
  )

export const fetchRating = (studentId: string, term: Term) =>
  getJSON<RatingDetail>(
    withQuery(`/api/rating/ratings/${encodeURIComponent(studentId)}`, {
      year: term.year,
      half: term.half,
    }),
  )

export const fetchAppeals = (
  params: { state?: AppealState; student_id?: string; term?: Term } = {},
) =>
  getJSON<{ appeals: RatingAppeal[] }>(
    withQuery('/api/rating/appeals', {
      state: params.state,
      student_id: params.student_id,
      year: params.term?.year,
      half: params.term?.half,
    }),
  )

/** 代录一条申诉。**发起即冻结**该生该学期的评级。 */
export const fileAppeal = (body: AppealPayload) =>
  postJSON<{ appeal: RatingAppeal }>('/api/rating/appeals', body)

export const fetchAppeal = (appealId: string) =>
  getJSON<AppealDetail>(`/api/rating/appeals/${encodeURIComponent(appealId)}`)

export const resolveAppeal = (appealId: string, body: ResolvePayload) =>
  postJSON<{ appeal: RatingAppeal }>(
    `/api/rating/appeals/${encodeURIComponent(appealId)}/resolve`,
    body,
  )

/** 上传一张名册 / 成绩表。**回 201，不是 202**——解析是同步的，
 *  回来的时候行已经在复核台面上了，没有"过一会儿再来拿"这回事。 */
export const uploadImport = (file: File, fields: ImportUploadFields) => {
  const form = new FormData()
  form.append('file', file, file.name)
  form.append('kind', fields.kind)
  if (fields.course_id) form.append('course_id', fields.course_id)
  // ★ 成绩批次**必须**带学期（后端 400 挡着）；名册不带也无妨。
  if (fields.term) {
    form.append('year', String(fields.term.year))
    form.append('half', String(fields.term.half))
  }
  if (fields.created_by) form.append('created_by', fields.created_by)
  return postForm<ImportDetail>('/api/rating/imports', form)
}

export const fetchImports = () => getJSON<{ imports: ImportBatch[] }>('/api/rating/imports')

export const fetchImport = (importId: string) =>
  getJSON<ImportDetail>(`/api/rating/imports/${encodeURIComponent(importId)}`)

/** 改列映射 → 用**留存的原件**整批重解析。★ 空映射不算"清空"，要换就带整套。 */
export const reparseImport = (importId: string, columnMap: Record<string, string>) =>
  putJSON<ImportDetail>(`/api/rating/imports/${encodeURIComponent(importId)}/mapping`, {
    column_map: columnMap,
  })

/** 逐行处置。★ 返回**最新计数**——「确认本批」的 `disabled` 就靠它，
 *  别在前端自己数一遍（那会变成第二份计数逻辑）。 */
export const resolveImportRows = (importId: string, decisions: RowDecision[]) =>
  postJSON<{ counts: ImportCounts }>(
    `/api/rating/imports/${encodeURIComponent(importId)}/rows`,
    { decisions },
  )

/** 确认整批。★★ **导入唯一会写 `student_records` 的地方。**
 *
 *  还有没处置的行 → **409 + 计数**，此时**一个字节都没写**，不是"写了一半"。
 *  `confirmed_by` 走查询参数（后端这条路由没有请求体）。 */
export const confirmImport = (importId: string, confirmedBy?: string) =>
  postJSON<{ counts: ImportCounts; batch: ImportBatch | null }>(
    withQuery(`/api/rating/imports/${encodeURIComponent(importId)}/confirm`, {
      confirmed_by: confirmedBy,
    }),
    {},
  )

/** 丢弃批次，**连同盘上的原件**。已确认的不许丢（后端 404）。 */
export const discardImport = (importId: string) =>
  delJSON<{ discarded: string }>(`/api/rating/imports/${encodeURIComponent(importId)}`)

// ---------------------------------------------------------------------------
// 课中问答（2026-10-13）
//
// ★★ 这个模块有一条**身份**上的纪律，前端这一层要理解：
//
//    `open_id` 是飞书那边的身份，**不是助教的用户模型**。老师/学生在飞书里
//    说话时，是**机器人**从会话元数据里读出来、再传给后端的。
//    这个页面里的「确认绑定」用的也是同一个 `open_id`——页面上显示它是因为
//    老师**必须**拿它来指认「我要确认的是哪一条」（同一个班里可能有两个张三）。
//
// ★★ 另一条是**三态**：
//
//    `is_correct` 有**三个**值：`true` / `false` / `null`。
//    `null` 是「**没判**」——归不了（学生没说清楚）或者身份还没确认。
//    页面上必须和 `false`（答错）**分开展示**：算成答错的话，
//    老师会以为「这个知识点学生没掌握」，而实际上**只是学生没说清楚**，
//    两件事的处置完全不同。源码里不许出现 `a.is_correct ? '对' : '错'` 这类写法。
// ---------------------------------------------------------------------------

/** 给学生看的那道题。★ **结构上没有答案字段**（契约层堵死的）。 */
export interface QuizStudentQuestion {
  question_id: string
  stem: string
  kind: 'single_choice' | 'multi_choice' | 'true_false' | 'short_answer'
  options: string[]
  time_limit_s: number | null
}

/** 当前活跃的那道题（每个班级同时最多一道）。 */
export interface QuizActiveQuiz {
  quiz_id: string
  class_name: string
  course_id: string | null
  question: QuizStudentQuestion
  /** 出题老师的 `open_id`。 */
  launched_by: string
  started_at: string
  /** 非 `null` = **已关闭**。★ 区分「还开着的题」和「历史题」——
   *  一个班同时最多一道活跃题，但不同班可以各有一道。 */
  closed_at: string | null
}

/** **逐人明细的一条**：谁答的、答的什么、判成什么。
 *
 *  ★★ 含**姓名** —— 这是个体学生数据。它**只走工作台**：
 *  飞书那条链的终点是厂商云 LLM，个体数据一发过去就收不回来了。
 *  所以老师能在飞书里问到的只有聚合数字。 */
export interface QuizAnswerView {
  student_id: string | null
  student_name: string | null
  open_id: string
  raw_answer: string
  normalized: string | null
  /** ⚠️ 三态：`null` = **没判**（归不了 / 身份没确认），不是答错。 */
  is_correct: boolean | null
  answered_at: string
}

/** 一次作答的判定结果。⚠️ `is_correct` 是三态，见文件头那段注释。 */
export interface QuizAnswerOutcome {
  accepted: boolean
  /** `null` = **没判**，不是答错。 */
  is_correct: boolean | null
  normalized: string | null
  reason: string | null
}

export type QuizBindingRole = 'teacher' | 'student'
export type QuizBindingState = 'pending' | 'confirmed' | 'revoked'

/** 一条飞书身份绑定。 */
export interface QuizBinding {
  open_id: string
  role: QuizBindingRole
  subject_id: string
  subject_name: string | null
  state: QuizBindingState
  bound_at: string
  confirmed_at: string | null
  confirmed_by: string | null
  note: string | null
}

export interface QuizStatus {
  available: boolean
  capabilities: string[]
  max_options: number
  max_stem_chars: number
  stats: { bindings: number; pending_bindings: number; sessions: number }
  reason?: string
}

export interface QuizParticipation {
  student_id: string
  answered_count: number
  correct_count: number
  /** `null` = 一条都没判出来（不是 0%）。 */
  correct_rate: number | null
  avg_response_s: number | null
}

export interface QuizDashboard {
  quiz_id: string
  generated_at: string
  /** ★ **名册人数**，不是答题人数。缺勤的人不该在分母里消失。 */
  total_students: number
  responded_students: number
  by_knowledge_point: unknown[]
  by_student: QuizParticipation[]
  weak_knowledge_points: string[]
}

/** 拼 query string（空值不出现——`?role=` 会被当成空字符串的筛选）。 */
function quizQuery(params: Record<string, string | undefined>): string {
  const q = Object.entries(params)
    .filter(([, v]) => v !== undefined && v !== null && v !== '')
    .map(([k, v]) => `${k}=${encodeURIComponent(v as string)}`)
    .join('&')
  return q ? `?${q}` : ''
}

export const getQuizStatus = () => getJSON<QuizStatus>('/api/quiz/status')

export const listQuizSessions = (className?: string) =>
  getJSON<{ sessions: QuizActiveQuiz[] }>(
    `/api/quiz/sessions${quizQuery({ class_name: className })}`,
  )

export const getQuizStats = (sessionId: string) =>
  getJSON<QuizDashboard>(`/api/quiz/sessions/${encodeURIComponent(sessionId)}/stats`)

export const listQuizAnswers = (sessionId: string) =>
  getJSON<{ answers: QuizAnswerView[] }>(
    `/api/quiz/sessions/${encodeURIComponent(sessionId)}/answers`,
  )

export const askQuiz = (body: {
  teacher_open_id: string
  class_name: string
  stem: string
  kind: string
  options: string[]
  answer_key: string | null
}) => postJSON<QuizActiveQuiz>('/api/quiz/sessions', body)

export const closeQuiz = (sessionId: string) =>
  postJSON<{ closed: boolean }>(
    `/api/quiz/sessions/${encodeURIComponent(sessionId)}/close`, {},
  )

export const listQuizBindings = (role?: QuizBindingRole, state?: QuizBindingState) =>
  getJSON<{ bindings: QuizBinding[] }>(`/api/quiz/bindings${quizQuery({ role, state })}`)

export const confirmQuizBinding = (
  openId: string, teacherOpenId: string, subjectId?: string,
) =>
  postJSON<{ confirmed: boolean; backfilled: number }>(
    `/api/quiz/bindings/${encodeURIComponent(openId)}/confirm`,
    { teacher_open_id: teacherOpenId, subject_id: subjectId ?? null },
  )

export const deleteQuizBinding = (openId: string) =>
  delJSON<{ deleted: boolean }>(`/api/quiz/bindings/${encodeURIComponent(openId)}`)
