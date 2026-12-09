import { useCallback, useEffect, useMemo, useState } from 'react'
import {
  DeleteOutlined,
  InboxOutlined,
  ReloadOutlined,
  SearchOutlined,
} from '@ant-design/icons'
import {
  Alert,
  App as AntdApp,
  AutoComplete,
  Button,
  Card,
  Col,
  Descriptions,
  Divider,
  Drawer,
  Empty,
  Input,
  List,
  Popconfirm,
  Progress,
  Row,
  Select,
  Space,
  Spin,
  Statistic,
  Table,
  Tag,
  Tooltip,
  Typography,
  Upload,
} from 'antd'
import type { RcFile, UploadFile } from 'antd/es/upload/interface'
import type { ColumnsType } from 'antd/es/table'

import {
  ApiError,
  askKB,
  deleteCourse,
  deleteDocument,
  fetchCourses,
  fetchDocument,
  fetchDocuments,
  fetchKBStatus,
  humanBytes,
  previewCourseDeletion,
  searchKB,
  uploadDocuments,
} from '../api'
import type {
  Chunk,
  CourseDeletionPreview,
  CourseRecord,
  IngestState,
  KBDocument,
  KBStatus,
  QAAnswer,
  SearchHit,
} from '../api'

/** 有文档在跑流水线时的轮询间隔。
 *
 * ★ 只在**真的有活干**的时候轮询（见下面的 `busy`）——无脑 setInterval 会让
 * 空转的页面每几秒打一次盒子，而盒子上还跑着 OCR 和向量化。
 * 实测：1000 块要 10.8 分钟，所以「传完等一会儿」是常态，进度得能自己动起来。
 */
const POLL_MS = 4000

const STATE: Record<IngestState, { color: string; text: string; busy: boolean }> = {
  pending: { color: 'default', text: '排队中', busy: true },
  parsing: { color: 'processing', text: '解析中', busy: true },
  embedding: { color: 'processing', text: '向量化中', busy: true },
  ready: { color: 'success', text: '可检索', busy: false },
  failed: { color: 'error', text: '失败', busy: false },
}

/** 把异常翻成一句能显示的话。`hint` 是后端特意写的「下一步做什么」。 */
function describe(e: unknown): string {
  if (e instanceof ApiError) {
    return e.hint ? `${e.message}。${e.hint}` : e.message
  }
  return e instanceof Error ? e.message : String(e)
}

/** 检索结果的「地板」，对齐 `contracts/kb.py` 的 `MIN_SIMILARITY`。
 *
 * ⚠️ 这个值**只是个便宜的预筛，不是相关性判据**。实测量过：相关问题的 top-1 是
 * 0.709–0.852，无关问题（资料里根本没有）是 0.566–0.704，**两组重叠**——
 * 稠密检索对中文本来就有一个 0.55–0.60 的地板。所以 0.45 只能滤掉明显跑偏的，
 * 0.60 上下那一大片它区分不了，**UI 不能拿分数去下「找到了」的结论**。
 */
const SCORE_FLOOR = 0.45

export default function Knowledge() {
  const { message, modal } = AntdApp.useApp()

  const [status, setStatus] = useState<KBStatus | null>(null)
  const [courses, setCourses] = useState<CourseRecord[]>([])
  /** ★★ **全部**课程，和上面那份**必须分开**。
   *
   *  `courses`（`fetchCourses(true)`）只列还有资料的课，是给「选已有的课」
   *  下拉用的——资料删光的那门课不该继续杵在那儿。
   *  而「课程」卡片是**管理入口**，`false` 那份才是对的：
   *  **一门资料删光的空课，恰恰是最需要被删掉的那一类**。
   *  两处用途不同，所以是两个状态、两次请求，不是一个开关来回切。 */
  const [allCourses, setAllCourses] = useState<CourseRecord[]>([])
  const [docs, setDocs] = useState<KBDocument[]>([])
  const [courseId, setCourseId] = useState<string | undefined>(undefined)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  /** 正在现取预览的那门课。取到之前别让老师连点。 */
  const [previewing, setPreviewing] = useState<string | null>(null)

  // 上传
  const [fileList, setFileList] = useState<UploadFile[]>([])
  const [courseName, setCourseName] = useState('')
  const [uploading, setUploading] = useState(false)

  // 详情抽屉
  const [detail, setDetail] = useState<{ document: KBDocument; chunks: Chunk[] } | null>(null)
  const [detailOpen, setDetailOpen] = useState(false)

  // 检索
  const [query, setQuery] = useState('')
  const [hits, setHits] = useState<SearchHit[] | null>(null)
  const [searching, setSearching] = useState(false)

  // 答疑
  const [question, setQuestion] = useState('')
  const [answer, setAnswer] = useState<QAAnswer | null>(null)
  const [asking, setAsking] = useState(false)

  const busy = docs.some((d) => STATE[d.state].busy)

  const load = useCallback(async () => {
    try {
      const [s, c, all, d] = await Promise.all([
        fetchKBStatus(),
        // ★ 只要还有资料在的课：资料删光的那门课不该继续留在「选已有的课」里
        //   （课程行没删——教案还引用它，只是这里不列了）。
        fetchCourses(true),
        // ★★ 而「课程」那张管理卡片要的是**全部**课程，理由见 `allCourses`。
        fetchCourses(false),
        fetchDocuments(courseId),
      ])
      setStatus(s)
      setCourses(c.courses)
      setAllCourses(all.courses)
      setDocs(d.documents)
      setError(null)
    } catch (e) {
      setError(describe(e))
    } finally {
      setLoading(false)
    }
  }, [courseId])

  useEffect(() => {
    load()
  }, [load])

  useEffect(() => {
    if (!busy) return undefined
    const t = setInterval(load, POLL_MS)
    return () => clearInterval(t)
  }, [busy, load])

  const courseNames = useMemo(() => courses.map((c) => c.name), [courses])
  const nameOf = useMemo(() => {
    const m = new Map(courses.map((c) => [c.course_id, c.name]))
    return (id: string) => m.get(id) ?? id
  }, [courses])

  const available = status?.available ?? false
  const tooMany = (status?.outstanding ?? 0) >= (status?.max_outstanding ?? 50)

  // ★ 删课程这个按钮，**后端报了才显示**。
  //   拼接两半：`available`（后端在不在）+ 能力串（这个后端**会不会**删课程）。
  //   少了任何一半都是假绿：只看 `available` 的话，一个还没升级的后端会
  //   显示一个点了必然 404/405 的按钮。`tests/test_frontend_contract_drift.py`
  //   钉着这条——改这里之前先看那条测试。
  const canDeleteCourse = available && (status?.capabilities ?? []).includes('course_delete')

  // ── 动作 ──────────────────────────────────────────────────────

  function showError(e: unknown) {
    message.error({ content: describe(e), duration: 8 })
  }

  async function doUpload() {
    const name = courseName.trim()
    if (!name) {
      message.warning('先选一门课，或直接输入一个新的课程名')
      return
    }
    // `originFileObj` 是 antd 自己的 `RcFile`（继承 `File`，多带 uid/lastModifiedDate），
    // 用它而不是重造一个 File——重造会丢掉原名之外的信息，也没必要
    const files = fileList
      .map((f) => f.originFileObj)
      .filter((f): f is RcFile => Boolean(f))
    if (files.length === 0) {
      message.warning('先拖入要上传的资料')
      return
    }

    setUploading(true)
    try {
      const r = await uploadDocuments(name, files)
      if (r.rejected.length > 0) {
        // 逐份说明，而不是一句「部分失败」——老师要知道是哪一份、为什么
        modal.warning({
          title: `${r.accepted.length} 份已收下，${r.rejected.length} 份没通过`,
          content: (
            <ul style={{ paddingLeft: 18, margin: 0 }}>
              {r.rejected.map((x) => (
                <li key={x.filename}>
                  <Typography.Text strong>{x.filename || '(无名文件)'}</Typography.Text>
                  ：{x.error}
                </li>
              ))}
            </ul>
          ),
        })
      } else {
        message.success(`${r.accepted.length} 份已收下，正在后台解析`)
      }
      setFileList([])
      await load()
    } catch (e) {
      showError(e)
    } finally {
      setUploading(false)
    }
  }

  async function openDetail(docId: string) {
    try {
      setDetail(await fetchDocument(docId, 5))
      setDetailOpen(true)
    } catch (e) {
      showError(e)
    }
  }

  async function doDelete(docId: string) {
    try {
      await deleteDocument(docId)
      message.success('已删除')
      if (detail?.document.doc.doc_id === docId) setDetailOpen(false)
      await load()
    } catch (e) {
      showError(e)
    }
  }

  /** 点「删除」：**先现取一份预览**，再弹确认框。
   *
   *  ★★ 预览是**快照，不是许可**。它和老师点下确认之间隔着几秒，中间完全可能
   *  有人上传、有人点生成。所以这里只拿它把话说准（「会删掉 3 周教案」）；
   *  **真正拦人的是 `deleteCourse` 那一发**——409 = 还有活在飞，
   *  而那一下**一个字节都没删**（不是"删了一半失败"）。
   *  ⚠️ 别改成"预览过就直接删"：那等于把后端那道原子闸门拆成两步。
   */
  async function confirmDeleteCourse(course: CourseRecord) {
    setPreviewing(course.course_id)
    let preview: CourseDeletionPreview
    try {
      preview = await previewCourseDeletion(course.course_id)
    } catch (e) {
      showError(e)     // 404（课没了）/ 503（后端不可用）都在这里
      return
    } finally {
      setPreviewing(null)
    }

    const nDocs = preview.busy_documents.length
    const nJobs = preview.busy_jobs.length
    const empty = preview.documents === 0 && preview.lessons === 0 && !preview.has_plan
    modal.confirm({
      title: `删掉「${preview.course_name}」这门课？`,
      width: 520,
      content: (
        <Space direction="vertical" size={8} style={{ width: '100%' }}>
          {empty && (
            <Typography.Text>
              这门课是空的：没有资料，也没有课程教学计划和教案。
            </Typography.Text>
          )}
          {preview.documents > 0 && (
            <Typography.Text>
              这门课的 {preview.documents} 份资料（共 {preview.chunks} 个切块、
              含落盘的原件）会一起删掉。
            </Typography.Text>
          )}
          {preview.has_plan && (
            <Typography.Text>课程教学计划会一起删掉。</Typography.Text>
          )}
          {preview.lessons > 0 && (
            /* ⚠️ 这一句必须**在确认框里**、必须说清"包括改过的内容"。
               老师最可能失去的不是系统生成的那几周，而是他熬时间改过的那几处，
               而「删掉教案」读起来很容易被理解成只删系统生成的部分。
               同 `Lesson.tsx` 删计划那个确认框。 */
            <Typography.Text type="danger">
              已经生成的 {preview.lessons} 周教案会一起删掉，
              包括你在「编辑」里改过的内容
              {preview.edited_lessons > 0 ? `（其中 ${preview.edited_lessons} 周改过）` : ''}。
              这一步找不回来。
            </Typography.Text>
          )}
          {nDocs + nJobs > 0 && (
            /* ★ 提前警告，省得老师点下去才被 409 挡回来。文案只说事实，
               不解释后面那套孤儿向量的道理——他不是运维。 */
            <Typography.Text type="warning">
              现在还有
              {[
                nDocs > 0 ? `${nDocs} 份资料在入库` : '',
                nJobs > 0 ? `${nJobs} 个教案任务在跑` : '',
              ]
                .filter(Boolean)
                .join('、')}
              ，直接删会被拒绝——等它们跑完再来。
            </Typography.Text>
          )}
        </Space>
      ),
      // 按钮上就写着会删几周——老师点下去之前不用回忆确认框里说了什么
      okText: preview.lessons > 0 ? `删掉课程和 ${preview.lessons} 周教案` : '删掉这门课',
      okButtonProps: { danger: true },
      cancelText: '算了',
      onOk: async () => {
        try {
          const r = await deleteCourse(course.course_id)
          // ★ 报的是**响应里的真实计数**，不是上面那份预览快照——
          //   两者可能不一样，而这一份才是真删掉的东西。
          const bits = [`${r.documents} 份资料`]
          if (r.lessons > 0) bits.push(`${r.lessons} 周教案`)
          if (r.plans > 0) bits.push('课程教学计划')
          message.success(`已删除「${r.course_name}」（${bits.join('、')}）。`)
          // 正在按这门课筛选的话，筛选条件已经指向一个不存在的东西了
          if (courseId === r.course_id) setCourseId(undefined)
          await load()
        } catch (e) {
          // 409 的文案是后端写的（点名了哪几份资料、第几周），照原样展示
          showError(e)
          await load()   // 状态多半已经变了，把页面拉回真实的样子
        }
      },
    })
  }

  async function doSearch() {
    const q = query.trim()
    if (!q) return
    setSearching(true)
    try {
      setHits((await searchKB(q, 5, courseId)).hits)
    } catch (e) {
      showError(e)
    } finally {
      setSearching(false)
    }
  }

  async function doAsk() {
    const q = question.trim()
    if (!q) return
    setAsking(true)
    try {
      setAnswer(await askKB(q, courseId))
    } catch (e) {
      showError(e)
    } finally {
      setAsking(false)
    }
  }

  // ── 渲染 ──────────────────────────────────────────────────────

  const columns: ColumnsType<KBDocument> = [
    {
      title: '资料',
      dataIndex: ['doc', 'filename'],
      render: (_: string, r) => (
        <Space direction="vertical" size={0}>
          <Space size={6}>
            <Typography.Text strong>{r.doc.filename}</Typography.Text>
            <Tag>{r.doc.kind}</Tag>
          </Space>
          {/* ★ note 不是错误：「这份走了 OCR 识别」「共 380 页，只解析了前 60 页」。
              不显示的话老师会以为整本书都能搜到。 */}
          {r.note && (
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              {r.note}
            </Typography.Text>
          )}
          {r.error && (
            <Typography.Text type="danger" style={{ fontSize: 12 }}>
              {r.error}
            </Typography.Text>
          )}
        </Space>
      ),
    },
    {
      title: '课程',
      dataIndex: ['doc', 'course_id'],
      width: 130,
      render: (id: string) => nameOf(id),
    },
    {
      title: '状态',
      dataIndex: 'state',
      width: 150,
      render: (s: IngestState, r) => (
        <Space direction="vertical" size={2} style={{ width: '100%' }}>
          <Tag color={STATE[s].color}>{STATE[s].text}</Tag>
          {/* ★ **只有向量化阶段才画进度条**（2026-10-07 改）。
              以前是「只要 busy 就画」，而解析开始时 `progress` 会被置成 0.5
              ——那是一个**哨兵值不是进度**（见 `edge/ingest.py`）。于是一份
              走 OCR 的扫描件（一页 5.2 秒、几百页十几分钟）会让进度条
              **一动不动地钉在 50%**，而卡住的进度条比没有进度条更糟：
              老师会以为卡死了，然后重传一遍。
              解析阶段只显示状态词「解析中」，让他知道是在跑就够了。 */}
          {s === 'embedding' && (
            <Progress
              percent={Math.round((r.progress || 0) * 100)}
              size="small"
              status="active"
              showInfo={false}
            />
          )}
        </Space>
      ),
    },
    {
      title: '块数',
      dataIndex: 'chunk_count',
      width: 70,
      render: (n: number) => (n ? n : '—'),
    },
    {
      title: '大小',
      dataIndex: ['doc', 'size_bytes'],
      width: 90,
      render: (n: number) => humanBytes(n),
    },
    {
      title: '上传时间',
      dataIndex: ['doc', 'uploaded_at'],
      width: 160,
      render: (s: string) => (s ? s.replace('T', ' ').slice(0, 16) : '—'),
    },
    {
      title: '操作',
      width: 120,
      render: (_: unknown, r) => (
        <Space size={4}>
          <Button type="link" size="small" onClick={() => openDetail(r.doc.doc_id)}>
            查看
          </Button>
          <Popconfirm
            title="删除这份资料？"
            description="连同切块、向量和落盘的原件一起删掉，不能撤销。"
            okText="删除"
            okButtonProps={{ danger: true }}
            cancelText="取消"
            onConfirm={() => doDelete(r.doc.doc_id)}
          >
            <Button type="link" size="small" danger icon={<DeleteOutlined />} />
          </Popconfirm>
        </Space>
      ),
    },
  ]

  if (loading && !status) {
    return (
      <Card>
        <Spin tip="正在读取知识库状态…">
          <div style={{ height: 120 }} />
        </Spin>
      </Card>
    )
  }

  return (
    <Space direction="vertical" size={16} style={{ display: 'flex' }}>
      {error && (
        <Alert type="error" showIcon message="读取知识库失败" description={error} />
      )}

      {status && !available && (
        <Alert
          type="error"
          showIcon
          message="知识库在这台设备上不可用"
          description={
            <>
              <div>{status.reason}</div>
              <div style={{ marginTop: 4 }}>
                下面的上传、检索、答疑都无法使用——不是没有资料，是后端没起来。
              </div>
            </>
          }
        />
      )}

      {status?.note && <Alert type="warning" showIcon message={status.note} />}

      {available && tooMany && (
        <Alert
          type="warning"
          showIcon
          message={`还有 ${status?.outstanding} 份资料在排队处理`}
          description="解析和向量化是单线程跑的（设备上要串行用 CPU）。等前面的处理完再传新的。"
        />
      )}

      {/* ── 概览数字 ─────────────────────────────────────────── */}
      <Card size="small">
        <Row gutter={16}>
          <Col xs={12} md={6}>
            <Statistic title="课程" value={status?.stats.course_count ?? 0} />
          </Col>
          <Col xs={12} md={6}>
            <Statistic title="资料" value={status?.stats.doc_count ?? 0} />
          </Col>
          <Col xs={12} md={6}>
            <Statistic title="可检索块" value={status?.stats.chunk_count ?? 0} />
          </Col>
          <Col xs={12} md={6}>
            <Statistic
              title="处理中"
              value={status?.outstanding ?? 0}
              suffix={status ? `/ ${status.max_outstanding}` : ''}
              valueStyle={{ color: busy ? '#1677ff' : undefined }}
            />
          </Col>
        </Row>
      </Card>

      {/* ── 课程 ─────────────────────────────────────────────── */}
      {/* ★★ 这一块列的是**全部**课程（`allCourses`），不是上传下拉那份。
          空课恰恰是最需要被删掉的那一类，用过滤后的列表做管理入口就永远删不掉它们。
          删除走 `modal.confirm`，计数由 `GET …/deletion` **点的时候现取**，
          所以这里不列任何数字列——数字会过期，现取的那份不会。 */}
      {allCourses.length > 0 && (
        <Card title="课程" size="small">
          <Typography.Text type="secondary">
            删掉一门课，它的资料、切块、课程教学计划和已经生成的教案会一起删掉。
            这里列出全部课程，包括资料已经删光的那些。
          </Typography.Text>
          <List
            size="small"
            style={{ marginTop: 8 }}
            dataSource={allCourses}
            renderItem={(c) => (
              <List.Item
                actions={
                  canDeleteCourse
                    ? [
                        <Button
                          key="delete"
                          size="small"
                          danger
                          icon={<DeleteOutlined />}
                          loading={previewing === c.course_id}
                          disabled={previewing !== null}
                          onClick={() => confirmDeleteCourse(c)}
                        >
                          删除
                        </Button>,
                      ]
                    : undefined
                }
              >
                <Typography.Text strong>{c.name}</Typography.Text>
              </List.Item>
            )}
          />
        </Card>
      )}

      {/* ── 上传 ─────────────────────────────────────────────── */}
      <Card
        title="上传资料"
        size="small"
        extra={
          <Button
            icon={<ReloadOutlined />}
            size="small"
            onClick={load}
            disabled={!available}
          >
            刷新
          </Button>
        }
      >
        <Row gutter={16}>
          <Col xs={24} md={9}>
            <Space direction="vertical" size={8} style={{ display: 'flex' }}>
              <div>
                <Typography.Text type="secondary">课程</Typography.Text>
                <AutoComplete
                  style={{ width: '100%', marginTop: 4 }}
                  value={courseName}
                  onChange={setCourseName}
                  options={courseNames.map((n) => ({ value: n }))}
                  placeholder="选已有的，或输入新课程名"
                  disabled={!available}
                  filterOption={(input, option) =>
                    String(option?.value ?? '')
                      .toLowerCase()
                      .includes(input.toLowerCase())
                  }
                />
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  输入一个列表里没有的名字会自动新建这门课。
                </Typography.Text>
              </div>

              <Button
                type="primary"
                loading={uploading}
                disabled={!available || fileList.length === 0 || tooMany}
                onClick={doUpload}
              >
                上传并入库{fileList.length > 0 ? `（${fileList.length} 份）` : ''}
              </Button>

              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                PDF 教材、PPT 课件、Word 讲义、图片作业都可以。
                扫描件会自动走本地 OCR 识别（图片不出这台设备）。
              </Typography.Text>
            </Space>
          </Col>

          <Col xs={24} md={15}>
            <Upload.Dragger
              multiple
              // ★ 交给按钮统一提交：课程要先选好，而 dragger 的自动上传
              // 会在老师还没填课程时就发出去（那时候后端只能 400）
              beforeUpload={() => false}
              fileList={fileList}
              onChange={({ fileList: fl }) => setFileList(fl)}
              disabled={!available}
              style={{ padding: '8px 0' }}
            >
              <p className="ant-upload-drag-icon">
                <InboxOutlined />
              </p>
              <p className="ant-upload-text">把文件拖到这里，或点击选择</p>
              <p className="ant-upload-hint">
                单份最大 {humanBytes(status?.max_upload_bytes)}
              </p>
            </Upload.Dragger>
          </Col>
        </Row>
      </Card>

      {/* ── 资料列表 ─────────────────────────────────────────── */}
      <Card
        title="资料列表"
        size="small"
        extra={
          <Space>
            <Select
              allowClear
              size="small"
              style={{ width: 170 }}
              placeholder="全部课程"
              value={courseId}
              onChange={setCourseId}
              options={courses.map((c) => ({ value: c.course_id, label: c.name }))}
            />
            {busy && <Tag color="processing">处理中，自动刷新</Tag>}
          </Space>
        }
      >
        <Table
          rowKey={(r) => r.doc.doc_id}
          size="small"
          columns={columns}
          dataSource={docs}
          pagination={{ pageSize: 10, hideOnSinglePage: true }}
          locale={{ emptyText: <Empty description="还没有上传任何资料" /> }}
        />
      </Card>

      {/* ── 检索 ─────────────────────────────────────────────── */}
      <Card title="检索原文" size="small">
        <Typography.Text type="secondary">
          只查资料，不经过生成模型——断网也能用，返回的是原文片段和页码。
        </Typography.Text>
        <Input.Search
          style={{ marginTop: 8 }}
          placeholder="用课程里的说法搜，例如「最长匹配」"
          enterButton={<SearchOutlined />}
          loading={searching}
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          onSearch={doSearch}
          disabled={!available}
        />

        {hits !== null && (
          <>
            <Divider style={{ margin: '12px 0' }} />
            {hits.length === 0 || hits[0].score < SCORE_FLOOR ? (
              /* 连最高的那条都在地板以下 —— 这次是真的什么都没搜到。
                 注意判的是 `hits[0]`（列表已按分数降序），不是「有没有结果」：
                 暴力检索**永远**会返回 top-k，跟分数高低无关，
                 所以「有结果」和「找到了」在这里是两回事。 */
              <Empty
                description={
                  hits.length === 0
                    ? '没有命中任何段落'
                    : '没有足够相关的段落'
                }
              >
                <Typography.Text type="secondary">
                  换个更贴近材料的说法试试，比如用课件里的原词。
                </Typography.Text>
              </Empty>
            ) : (
              <>
                <Alert
                  type="info"
                  showIcon
                  style={{ marginBottom: 8 }}
                  message="这是按相似度排的原文片段，不是「找到了答案」"
                  description={
                    '百分比只表示词义上的接近程度。中文检索的分数有个 0.55–0.60 的地板 —— '
                    + '资料里根本没有的时候，分数也常在 60% 上下。请直接看下面的原文判断。'
                  }
                />
                <List
                  size="small"
                  dataSource={hits}
                  renderItem={(h) => (
                    <List.Item>
                      <Space direction="vertical" size={2} style={{ display: 'flex' }}>
                        <Space size={8} wrap>
                          {/* ★ 这个分数**不做颜色分级**。
                              以前这里是 `>= 0.6 ? 'success'`（绿色）—— 而无关问题的
                              分数就在 0.566–0.704，绿标签等于在说「找到了」，实际没有。
                              绝对分数区分不了相关与不相关，所以只如实显示数字，不下结论。 */}
                          <Typography.Text strong>{h.doc_title}</Typography.Text>
                          <Typography.Text type="secondary">{h.chunk.locator}</Typography.Text>
                          <Tooltip title="词义接近程度，不是「有没有答案」的判据">
                            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                              {(h.score * 100).toFixed(0)}%
                            </Typography.Text>
                          </Tooltip>
                        </Space>
                        <Typography.Text style={{ whiteSpace: 'pre-wrap' }}>
                          {h.chunk.text.length > 300
                            ? `${h.chunk.text.slice(0, 300)}…`
                            : h.chunk.text}
                        </Typography.Text>
                      </Space>
                    </List.Item>
                  )}
                />
              </>
            )}
          </>
        )}
      </Card>

      {/* ── 答疑 ─────────────────────────────────────────────── */}
      <Card title="就资料提问" size="small">
        <Typography.Text type="secondary">
          答案只依据你上传的资料，每条都带引用。资料里没有的会被直接拒答——
          教错比不答严重得多。需要联网调用云端模型。
        </Typography.Text>
        <Space.Compact style={{ display: 'flex', marginTop: 8 }}>
          <Input.TextArea
            autoSize={{ minRows: 1, maxRows: 4 }}
            placeholder="问一个课程里的问题，例如「词法分析这一章的重点是什么」"
            value={question}
            onChange={(e) => setQuestion(e.target.value)}
            disabled={!available}
          />
          <Button
            type="primary"
            loading={asking}
            onClick={doAsk}
            disabled={!available}
            style={{ height: 'auto' }}
          >
            提问
          </Button>
        </Space.Compact>

        {answer && (
          <div style={{ marginTop: 12 }}>
            {answer.answered ? (
              <Alert
                type="success"
                showIcon
                message={<Typography.Text strong>{answer.answer}</Typography.Text>}
                description={
                  <Space direction="vertical" size={4} style={{ display: 'flex' }}>
                    <Space size={8} wrap>
                      <Typography.Text type="secondary">
                        依据 {answer.citations.length} 处资料
                      </Typography.Text>
                      {answer.top_similarity !== null && (
                        <Tag>最高相似度 {(answer.top_similarity * 100).toFixed(0)}%</Tag>
                      )}
                      {answer.redaction && answer.redaction.hits.length > 0 && (
                        <Tag color="blue">
                          上云前已脱敏 {answer.redaction.hits.length} 处
                        </Tag>
                      )}
                    </Space>
                    {answer.citations.map((c, i) => (
                      <Typography.Text key={`${c.source_doc_id}-${i}`} type="secondary">
                        [{i + 1}] {c.source_title} · {c.locator}
                      </Typography.Text>
                    ))}
                  </Space>
                }
              />
            ) : (
              <Alert
                type="warning"
                showIcon
                message="资料里没有能回答这个问题的内容，已拒答"
                description={
                  <Space direction="vertical" size={2}>
                    <span>{answer.refusal_reason}</span>
                    {answer.top_similarity !== null && (
                      <span>
                        最相关的一段相似度为 {(answer.top_similarity * 100).toFixed(0)}%
                        ——有可能是资料没传全，也有可能是问法跟资料里的说法不一样。
                      </span>
                    )}
                  </Space>
                }
              />
            )}
          </div>
        )}
      </Card>

      {/* ── 切块预览抽屉 ─────────────────────────────────────── */}
      <Drawer
        width={720}
        open={detailOpen}
        onClose={() => setDetailOpen(false)}
        title={detail?.document.doc.filename ?? '资料详情'}
      >
        {detail && (
          <Space direction="vertical" size={12} style={{ display: 'flex' }}>
            <Descriptions
              size="small"
              column={2}
              items={[
                { key: 'state', label: '状态', children: STATE[detail.document.state].text },
                { key: 'chunks', label: '切块数', children: detail.document.chunk_count },
                { key: 'size', label: '大小', children: humanBytes(detail.document.doc.size_bytes) },
                { key: 'kind', label: '类型', children: detail.document.doc.kind },
                { key: 'course', label: '课程', children: nameOf(detail.document.doc.course_id) },
                {
                  key: 'uri',
                  label: '本地路径',
                  children: (
                    <Tooltip title="只存在这台设备上，不会上传">
                      <Typography.Text code style={{ fontSize: 12 }}>
                        {detail.document.doc.uri}
                      </Typography.Text>
                    </Tooltip>
                  ),
                },
              ]}
            />

            {detail.document.note && (
              <Alert type="info" showIcon message={detail.document.note} />
            )}
            {detail.document.error && (
              <Alert type="error" showIcon message={detail.document.error} />
            )}

            <Divider style={{ margin: 0 }}>切块预览（前 {detail.chunks.length} 块）</Divider>
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              检索命中就是这些块。切得太碎会让答案缺上下文，切得太整会让页码指不准。
            </Typography.Text>

            {detail.chunks.length === 0 ? (
              <Empty description="还没有切块——文档可能还在处理，或者解析失败了" />
            ) : (
              <List
                size="small"
                dataSource={detail.chunks}
                renderItem={(c: Chunk) => (
                  <List.Item>
                    <Space direction="vertical" size={2} style={{ display: 'flex' }}>
                      <Space size={8}>
                        <Tag>#{c.ordinal}</Tag>
                        <Typography.Text type="secondary">{c.locator}</Typography.Text>
                        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                          {c.char_len} 字
                        </Typography.Text>
                      </Space>
                      <Typography.Text style={{ whiteSpace: 'pre-wrap' }}>
                        {c.text.length > 400 ? `${c.text.slice(0, 400)}…` : c.text}
                      </Typography.Text>
                    </Space>
                  </List.Item>
                )}
              />
            )}
          </Space>
        )}
      </Drawer>
    </Space>
  )
}
