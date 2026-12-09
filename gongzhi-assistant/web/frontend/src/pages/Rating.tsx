import { useCallback, useEffect, useMemo, useState } from 'react'
import {
  DeleteOutlined,
  InboxOutlined,
  PlusOutlined,
  ReloadOutlined,
  SearchOutlined,
} from '@ant-design/icons'
import {
  Alert,
  App as AntdApp,
  Button,
  Card,
  Col,
  Descriptions,
  Divider,
  Drawer,
  Empty,
  Input,
  InputNumber,
  Modal,
  Popconfirm,
  Row,
  Segmented,
  Select,
  Space,
  Spin,
  Statistic,
  Switch,
  Table,
  Tabs,
  Tag,
  Tooltip,
  Typography,
  Upload,
} from 'antd'
import type { UploadFile } from 'antd/es/upload/interface'
import type { ColumnsType } from 'antd/es/table'

import {
  ApiError,
  FREEZING_APPEAL_STATES,
  addStudentRecord,
  confirmImport,
  deleteStudent,
  deleteStudentRecord,
  discardImport,
  fetchAppeal,
  fetchAppeals,
  fetchConfigVersion,
  fetchConfigVersions,
  fetchImport,
  fetchImports,
  fetchRating,
  fetchRatingConfig,
  fetchRatings,
  fetchRatingStatus,
  fetchStudent,
  fetchStudents,
  fileAppeal,
  humanBytes,
  reparseImport,
  resolveAppeal,
  resolveImportRows,
  saveRatingConfig,
  saveStudent,
  uploadImport,
} from '../api'
import type {
  AcademicRecord,
  ActivityRecord,
  AppealState,
  AwardLevel,
  AwardRecord,
  ConfigVersion,
  ImportBatch,
  ImportCounts,
  ImportDetail,
  ImportKind,
  ImportRow,
  ImportState,
  MatchState,
  PositionLevel,
  PositionRecord,
  RatingAppeal,
  RatingConfig,
  RatingDetail,
  RatingGrade,
  RatingStatus,
  RatingWeights,
  RecordKind,
  RecordSource,
  Resolution,
  StudentProfile,
  StudentRating,
  StudentRecordBase,
  StudentRecords,
  Term,
  VerificationStatus,
} from '../api'

// ══════════════════════════════════════════════════════════════════════
// 手抄表 —— 枚举值 → 老师看得懂的话
//
// ★ 这几张表的**键集必须恰好等于**契约里枚举的取值（一个不多、一个不少）。
//   少一个的后果是页面上直接印出 `name_mismatch` 这种英文；
//   多一个的后果是一条永不复现的死文案。两种都算漂移，
//   `tests/test_frontend_contract_drift.py` 会各钉一遍。
// ══════════════════════════════════════════════════════════════════════

const GRADE_TEXT: Record<RatingGrade, string> = {
  'A+': 'A+ 卓越',
  A: 'A 优秀',
  B: 'B 良好',
  C: 'C 合格',
  D: 'D 待提升',
}

const GRADE_COLOR: Record<RatingGrade, string> = {
  'A+': 'green',
  A: 'green',
  B: 'blue',
  C: 'orange',
  D: 'red',
}

const APPEAL_STATE_TEXT: Record<AppealState, string> = {
  open: '待受理',
  under_review: '受理中',
  upheld: '维持原评级',
  adjusted: '已调整',
  rejected: '申诉不成立',
}

const APPEAL_STATE_COLOR: Record<AppealState, string> = {
  open: 'red',
  under_review: 'orange',
  upheld: 'default',
  adjusted: 'blue',
  rejected: 'default',
}

const MATCH_STATE_TEXT: Record<MatchState, string> = {
  matched: '已匹配',
  name_mismatch: '姓名不符',
  unmatched: '名册外',
  duplicate: '重复',
}

const MATCH_STATE_COLOR: Record<MatchState, string> = {
  matched: 'green',
  name_mismatch: 'orange',
  unmatched: 'blue',
  duplicate: 'purple',
}

const RESOLUTION_TEXT: Record<Resolution, string> = {
  pending: '待处置',
  accept: '接受',
  ignore: '跳过',
  create: '当新生建档',
  remap: '改指到别的学生',
}

const IMPORT_STATE_TEXT: Record<ImportState, string> = {
  staged: '待复核',
  reviewing: '复核中',
  confirmed: '已确认入库',
  discarded: '已丢弃',
}

const IMPORT_KIND_TEXT: Record<ImportKind, string> = {
  roster: '名册',
  scores: '成绩',
}

const KIND_TEXT: Record<RecordKind, string> = {
  academic: '学科成绩',
  position: '学生职务',
  activity: '校园活动',
  award: '活动奖励',
}

const SOURCE_TEXT: Record<RecordSource, string> = {
  self_reported: '学生自评',
  organizer: '活动组织方',
  certificate: '证书核验',
  counselor: '辅导员审核',
  registrar: '教务系统',
  teacher: '教师录入',
}

const VERIFICATION_TEXT: Record<VerificationStatus, string> = {
  unverified: '未核验',
  pending: '核验中',
  verified: '已核验',
  rejected: '已否决',
}

const VERIFICATION_COLOR: Record<VerificationStatus, string> = {
  unverified: 'default',
  pending: 'processing',
  verified: 'success',
  rejected: 'error',
}

const POSITION_TEXT: Record<PositionLevel, string> = {
  presidium: '主席团 / 会长',
  minister: '部长 / 副会长',
  member: '干事 / 成员',
  none: '无职务',
}

const AWARD_TEXT: Record<AwardLevel, string> = {
  national: '国家级',
  provincial: '省级',
  school: '校级',
  college: '院级',
  none: '无',
}

/** 逐条补录的表单标签。键是 `contracts/student.py` 的 `RECORD_FIELDS` 里的字段名。 */
const FIELD_TEXT: Record<string, string> = {
  course_id: '课程号',
  score_100: '分数（百分制）',
  gpa: 'GPA',
  final_grade_ref: '成绩凭据',
  title: '职务名称',
  level: '层级 / 级别',
  organization: '所属组织',
  activity_name: '活动名称',
  activity_type: '活动类型',
  hours: '学时',
  award_name: '奖励名称',
}

/** 哪些字段是数字。其余按文本处理。 */
const NUMERIC_FIELDS = new Set(['score_100', 'gpa', 'hours'])

/** 每个维度**必填**的字段。⚠️ 这是契约 `RECORD_FIELDS` 之外的第二份事实，
 *  但它只用来在界面上点一个红星、并在提交前给一句人话——
 *  **真正的把关在服务端的 pydantic 模型上**，这里判错最多让老师多提交一次。 */
const REQUIRED_FIELDS: Record<RecordKind, string[]> = {
  academic: ['course_id', 'score_100'],
  position: ['title', 'level'],
  activity: ['activity_name'],
  award: ['award_name', 'level'],
}

/** `Term.label()` 的前端镜像（`contracts/common.py:34`）。 */
function termLabel(term: Term): string {
  return `${term.year}-${term.year + 1}学年 第${term.half}学期`
}

/** 把异常翻成一句能显示的话。`hint` 是后端特意写的「下一步做什么」。 */
function describe(e: unknown): string {
  if (e instanceof ApiError) {
    return e.hint ? `${e.message}。${e.hint}` : e.message
  }
  return e instanceof Error ? e.message : String(e)
}

/** 默认看哪个学期：学年从 9 月起算，9 月之前还留在上一年度的春季学期。 */
function defaultTerm(): Term {
  const now = new Date()
  return now.getMonth() >= 8
    ? { year: now.getFullYear(), half: 1 }
    : { year: now.getFullYear() - 1, half: 2 }
}

function TermPicker({
  value,
  onChange,
  disabled,
}: {
  value: Term
  onChange: (term: Term) => void
  disabled?: boolean
}) {
  const thisYear = new Date().getFullYear()
  const years = useMemo(() => {
    const list: number[] = []
    for (let y = thisYear + 1; y >= thisYear - 6; y -= 1) list.push(y)
    return list
  }, [thisYear])

  return (
    <Space size={8} wrap>
      <Typography.Text type="secondary">学期</Typography.Text>
      <Select
        size="small"
        style={{ width: 140 }}
        value={value.year}
        disabled={disabled}
        onChange={(year) => onChange({ ...value, year })}
        options={years.map((y) => ({ value: y, label: `${y}-${y + 1}学年` }))}
      />
      <Segmented
        size="small"
        value={value.half}
        disabled={disabled}
        onChange={(half) => onChange({ ...value, half: half as 1 | 2 })}
        options={[
          { value: 1, label: '第 1 学期' },
          { value: 2, label: '第 2 学期' },
        ]}
      />
    </Space>
  )
}

/** ★★ 总分那一格。
 *
 *  `rating === null` 的意思是**没有样本**（一条记录都没有，或者有记录但一条
 *  都没被计入），**不是 0 分**。所以这里给的是灰字「暂无记录——无法评级」，
 *  而**不是** `total ?? 0`——那会把「没数据」显示成「考了 0 分」，
 *  而 D 等是要影响评优的。契约层与漂移守卫各钉了一遍这条。
 */
function TotalCell({ item }: { item: StudentRating }) {
  if (item.rating === null) {
    return (
      <Tooltip title={item.reason ?? '这一学期没有可计入的记录'}>
        <Typography.Text type="secondary">暂无记录——无法评级</Typography.Text>
      </Tooltip>
    )
  }
  return (
    <Space size={6}>
      <Typography.Text strong>{item.rating.total.toFixed(2)}</Typography.Text>
      {item.rating.disputed && (
        <Tooltip title="有未裁决的申诉：这一份结果冻结中，不应对外使用">
          <Tag color="red">申诉中</Tag>
        </Tooltip>
      )}
    </Space>
  )
}

function GradeCell({ item }: { item: StudentRating }) {
  if (item.rating === null) {
    return <Typography.Text type="secondary">—</Typography.Text>
  }
  return (
    <Tag color={GRADE_COLOR[item.rating.grade]}>{GRADE_TEXT[item.rating.grade]}</Tag>
  )
}

/** 把 `explanation` 那一串渲染出来。
 *
 *  ★★ **原样渲染服务端给的文字**，绝不在这里拿 `raw_score × weight` 重算——
 *  那是两个地方在算同一个数，迟早分叉，而它是给老师和申诉学生当依据看的。
 */
function Explanation({ lines }: { lines: string[] }) {
  if (lines.length === 0) return null
  return (
    <div>
      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
        解释（服务端产出，原样展示）
      </Typography.Text>
      <pre
        style={{
          margin: '4px 0 0',
          padding: 8,
          background: 'rgba(0,0,0,0.03)',
          fontSize: 12,
          lineHeight: 1.7,
          whiteSpace: 'pre-wrap',
          maxHeight: 320,
          overflow: 'auto',
        }}
      >
        {lines.join('\n')}
      </pre>
    </div>
  )
}

function RatingBreakdown({
  item,
  detail,
}: {
  item: StudentRating
  detail: RatingDetail | undefined
}) {
  if (item.rating === null) {
    return (
      <Space direction="vertical" size={4}>
        <Typography.Text type="secondary">暂无记录——无法评级</Typography.Text>
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          {item.reason ?? '这一学期没有可计入的记录'}
          （共 {item.record_count} 条记录，其中 {item.counted_count} 条参与计算）
        </Typography.Text>
      </Space>
    )
  }

  const rating = item.rating
  return (
    <Space direction="vertical" size={12} style={{ display: 'flex' }}>
      {rating.disputed && (
        <Alert
          type="error"
          showIcon
          message="结果冻结中，不应对外使用"
          description={`这名学生这一学期有一条未裁决的申诉（${rating.appeal_id}）。裁决之后会自动解冻。`}
        />
      )}

      {/* 维度名由服务端给（`DimensionScore.dimension` 本来就是中文），原样印。 */}
      <Table
        size="small"
        rowKey="dimension"
        pagination={false}
        dataSource={rating.breakdown}
        columns={[
          { title: '维度', dataIndex: 'dimension', width: 110 },
          {
            title: '维度分',
            dataIndex: 'raw_score',
            width: 90,
            render: (v: number) => v.toFixed(2),
          },
          {
            title: '权重',
            dataIndex: 'weight',
            width: 80,
            render: (v: number) => `${(v * 100).toFixed(0)}%`,
          },
          {
            title: '贡献',
            dataIndex: 'contribution',
            width: 90,
            render: (v: number) => v.toFixed(2),
          },
          {
            title: '计入 / 排除',
            width: 110,
            render: (_, d) => `${d.included_records.length} / ${d.excluded_records.length}`,
          },
          {
            title: '说明',
            render: (_, d) =>
              d.notes.length ? d.notes.join('；') : <Typography.Text type="secondary">—</Typography.Text>,
          },
        ]}
      />

      <Descriptions size="small" column={2}>
        <Descriptions.Item label="配置版本">{rating.config_version}</Descriptions.Item>
        <Descriptions.Item label="计算时间">
          {new Date(rating.computed_at).toLocaleString('zh-CN')}
        </Descriptions.Item>
        <Descriptions.Item label="计分口径" span={2}>
          {rating.verified_only
            ? '只算已核验记录'
            : '全部记录都计入（含未核验）——对外使用评级前应当改为只算已核验'}
        </Descriptions.Item>
      </Descriptions>

      {detail ? (
        <Explanation lines={detail.explanation} />
      ) : (
        <Spin size="small" tip="正在取解释…">
          <div style={{ height: 24 }} />
        </Spin>
      )}
    </Space>
  )
}

// ══════════════════════════════════════════════════════════════════════
// ① 评级总览
// ══════════════════════════════════════════════════════════════════════

function OverviewTab({
  term,
  available,
  classes,
}: {
  term: Term
  available: boolean
  classes: string[]
}) {
  const { message } = AntdApp.useApp()
  const [data, setData] = useState<{ list: StudentRating[]; notes: string[]; version: string } | null>(null)
  const [loading, setLoading] = useState(false)
  const [className, setClassName] = useState<string>()
  const [details, setDetails] = useState<Record<string, RatingDetail>>({})
  const [appealFor, setAppealFor] = useState<StudentRating | null>(null)

  const load = useCallback(async () => {
    if (!available) {
      setData(null)
      return
    }
    setLoading(true)
    try {
      const res = await fetchRatings(term, className)
      setData({ list: res.ratings, notes: res.calibration_notes, version: res.config_version })
    } catch (e) {
      message.error(describe(e))
    } finally {
      setLoading(false)
    }
  }, [available, term, className, message])

  useEffect(() => {
    void load()
  }, [load])

  // 换了学期，缓存的解释就都不对了——清掉，用到时再取。
  useEffect(() => {
    setDetails({})
  }, [term])

  const loadDetail = useCallback(
    async (studentId: string) => {
      try {
        const d = await fetchRating(studentId, term)
        setDetails((prev) => ({ ...prev, [studentId]: d }))
      } catch (e) {
        message.error(describe(e))
      }
    },
    [term, message],
  )

  const columns: ColumnsType<StudentRating> = [
    {
      title: '姓名',
      dataIndex: 'name',
      width: 130,
      render: (name: string, r) => (
        <Space size={4}>
          <Typography.Text strong>{name}</Typography.Text>
          {r.rating?.disputed && <Tag color="red">申诉中</Tag>}
        </Space>
      ),
    },
    { title: '学号', dataIndex: 'student_id', width: 130 },
    {
      title: '班级',
      dataIndex: 'class_name',
      width: 130,
      render: (v: string | null) => v || '—',
    },
    { title: '总分', width: 150, render: (_, r) => <TotalCell item={r} /> },
    { title: '等级', width: 110, render: (_, r) => <GradeCell item={r} /> },
    {
      title: '计入 / 记录',
      width: 110,
      render: (_, r) => `${r.counted_count} / ${r.record_count}`,
    },
    {
      title: '操作',
      width: 110,
      render: (_, r) => (
        <Button size="small" disabled={!available} onClick={() => setAppealFor(r)}>
          发起申诉
        </Button>
      ),
    },
  ]

  return (
    <Space direction="vertical" size={16} style={{ display: 'flex' }}>
      {data && data.notes.length > 0 && (
        <Alert
          type="warning"
          showIcon
          message="评分口径尚未经校方标定"
          description={
            <ul style={{ margin: 0, paddingLeft: 18 }}>
              {data.notes.map((n) => (
                <li key={n}>{n}</li>
              ))}
            </ul>
          }
        />
      )}

      <Card
        size="small"
        title={`${termLabel(term)} 的评级`}
        extra={
          <Space>
            <Select
              allowClear
              size="small"
              style={{ width: 160 }}
              placeholder="全部班级"
              value={className}
              onChange={setClassName}
              options={classes.map((c) => ({ value: c, label: c }))}
            />
            <Button size="small" icon={<ReloadOutlined />} onClick={load} disabled={!available}>
              刷新
            </Button>
          </Space>
        }
      >
        <Table
          rowKey="student_id"
          size="small"
          loading={loading}
          columns={columns}
          dataSource={data?.list ?? []}
          pagination={{ pageSize: 20, hideOnSinglePage: true }}
          locale={{ emptyText: <Empty description="这个学期还没有名册或记录" /> }}
          expandable={{
            expandedRowRender: (r) => (
              <RatingBreakdown item={r} detail={details[r.student_id]} />
            ),
            onExpand: (expanded, r) => {
              if (expanded && !details[r.student_id]) void loadDetail(r.student_id)
            },
          }}
        />
      </Card>

      {data && data.version && (
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          本页按配置版本 {data.version} 计算。口径改了之后，这里的数字会跟着变——
          历史申诉看到的是它自己那份快照，不是这里。
        </Typography.Text>
      )}

      <AppealModal
        target={appealFor}
        term={term}
        available={available}
        onClose={() => setAppealFor(null)}
        onFiled={load}
      />
    </Space>
  )
}

// ══════════════════════════════════════════════════════════════════════
// ② 学生与记录
// ══════════════════════════════════════════════════════════════════════

/** 一条记录要显示成什么样。四个维度共用一个渲染入口，按字段在不在来分支。 */
function recordSummary(kind: RecordKind, record: StudentRecordBase): string {
  if (kind === 'academic') {
    const r = record as AcademicRecord
    return `${r.course_id}　${r.score_100} 分${r.gpa === null ? '' : `（GPA ${r.gpa}）`}`
  }
  if (kind === 'position') {
    const r = record as PositionRecord
    return `${r.title}　${POSITION_TEXT[r.level] ?? r.level}${r.organization ? `　${r.organization}` : ''}`
  }
  if (kind === 'activity') {
    const r = record as ActivityRecord
    return `${r.activity_name}${r.activity_type ? `　${r.activity_type}` : ''}${
      r.hours === null ? '' : `　${r.hours} 学时`
    }`
  }
  const r = record as AwardRecord
  return `${r.award_name}　${AWARD_TEXT[r.level] ?? r.level}`
}

function RecordTable({
  kind,
  rows,
  available,
  onDeleted,
}: {
  kind: RecordKind
  rows: StudentRecordBase[]
  available: boolean
  onDeleted: () => void
}) {
  const { message } = AntdApp.useApp()
  const [deleting, setDeleting] = useState<string | null>(null)

  const remove = async (recordId: string) => {
    setDeleting(recordId)
    try {
      await deleteStudentRecord(recordId)
      message.success('这条记录已删除')
      onDeleted()
    } catch (e) {
      message.error(describe(e))
    } finally {
      setDeleting(null)
    }
  }

  return (
    <Table
      rowKey="record_id"
      size="small"
      dataSource={rows}
      pagination={false}
      locale={{ emptyText: <Empty description={`还没有${KIND_TEXT[kind]}记录`} /> }}
      columns={[
        { title: '内容', render: (_, r) => recordSummary(kind, r) },
        {
          title: '学期',
          width: 150,
          render: (_, r) => termLabel(r.term),
        },
        {
          title: '来源',
          width: 110,
          render: (_, r) => SOURCE_TEXT[r.source] ?? r.source,
        },
        {
          title: '核验',
          width: 100,
          render: (_, r) => (
            <Tag color={VERIFICATION_COLOR[r.verification]}>
              {VERIFICATION_TEXT[r.verification]}
            </Tag>
          ),
        },
        {
          title: '操作',
          width: 80,
          render: (_, r) => (
            <Popconfirm
              title="删掉这条记录？"
              description="该生该学期的评级会立刻按新的记录重算。"
              onConfirm={() => remove(r.record_id)}
              okText="删除"
              cancelText="算了"
            >
              <Button
                size="small"
                danger
                type="text"
                loading={deleting === r.record_id}
                disabled={!available}
                icon={<DeleteOutlined />}
              />
            </Popconfirm>
          ),
        },
      ]}
    />
  )
}

function AddRecordModal({
  open,
  student,
  term,
  recordFields,
  available,
  onClose,
  onAdded,
}: {
  open: boolean
  student: StudentProfile | null
  term: Term
  recordFields: Record<string, string[]>
  available: boolean
  onClose: () => void
  onAdded: () => void
}) {
  const { message } = AntdApp.useApp()
  const [kind, setKind] = useState<RecordKind>('academic')
  const [source, setSource] = useState<RecordSource>('teacher')
  const [values, setValues] = useState<Record<string, string | number | undefined>>({})
  const [saving, setSaving] = useState(false)

  useEffect(() => {
    if (open) {
      setKind('academic')
      setSource('teacher')
      setValues({})
    }
  }, [open])

  const fields = recordFields[kind] ?? []
  const required = REQUIRED_FIELDS[kind]
  const missing = required.filter((f) => {
    const v = values[f]
    return v === undefined || v === null || v === ''
  })

  /** `level` 这一栏的候选：职务维度给职务档位，奖励维度给奖励档位。 */
  const levelOptions: { value: string; label: string }[] =
    kind === 'position'
      ? (Object.keys(POSITION_TEXT) as PositionLevel[]).map((k) => ({
          value: k,
          label: POSITION_TEXT[k],
        }))
      : (Object.keys(AWARD_TEXT) as AwardLevel[]).map((k) => ({
          value: k,
          label: AWARD_TEXT[k],
        }))

  const submit = async () => {
    if (!student) return
    if (missing.length) {
      message.warning(`还要填：${missing.map((f) => FIELD_TEXT[f] ?? f).join('、')}`)
      return
    }
    // ★ 空的可选字段**不发出去**：发一个 `''` 进去，数值字段会被 pydantic
    //   判成类型错，而不填的可选字段本来就不该被当成"填了空值"。
    const payload: Record<string, unknown> = {}
    for (const [key, value] of Object.entries(values)) {
      if (value === undefined || value === null || value === '') continue
      payload[key] = value
    }
    setSaving(true)
    try {
      await addStudentRecord(student.student_id, {
        kind,
        term,
        fields: payload,
        source,
      })
      message.success('已补录一条记录')
      onAdded()
      onClose()
    } catch (e) {
      message.error(describe(e))
    } finally {
      setSaving(false)
    }
  }

  return (
    <Modal
      open={open}
      title={`逐条补录${student ? `　${student.name}（${student.student_id}）` : ''}`}
      onCancel={onClose}
      onOk={submit}
      okText="保存"
      cancelText="算了"
      confirmLoading={saving}
      okButtonProps={{ disabled: !available }}
      destroyOnClose
    >
      <Space direction="vertical" size={12} style={{ display: 'flex' }}>
        <div>
          <Typography.Text type="secondary">维度</Typography.Text>
          <Select
            style={{ width: '100%', marginTop: 4 }}
            value={kind}
            onChange={(k) => {
              setKind(k)
              setValues({})
            }}
            options={(Object.keys(KIND_TEXT) as RecordKind[]).map((k) => ({
              value: k,
              label: KIND_TEXT[k],
            }))}
          />
        </div>

        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          学期固定为 {termLabel(term)}（页头选的）。职务 / 活动 / 奖励**只能这样逐条录**——
          它们没有自然键，批量导入会重复计分。
        </Typography.Text>

        {fields.map((field) => (
          <div key={field}>
            <Typography.Text type="secondary">
              {FIELD_TEXT[field] ?? field}
              {required.includes(field) ? ' *' : ''}
            </Typography.Text>
            {field === 'level' ? (
              <Select
                style={{ width: '100%', marginTop: 4 }}
                value={(values[field] as string) ?? undefined}
                placeholder="请选择"
                onChange={(v) => setValues((prev) => ({ ...prev, [field]: v }))}
                // ★ 两个维度都有 `level`，但档位取值不同。收成 `string` 的
                //   选项表——否则 TS 会把 Select 的泛型钉在 `PositionLevel`
                //   上，然后嫌 `AwardLevel` 那一支不匹配。
                options={levelOptions}
              />
            ) : NUMERIC_FIELDS.has(field) ? (
              <InputNumber
                style={{ width: '100%', marginTop: 4 }}
                value={(values[field] as number) ?? undefined}
                min={0}
                max={field === 'score_100' ? 100 : undefined}
                onChange={(v) =>
                  setValues((prev) => ({ ...prev, [field]: v ?? undefined }))
                }
              />
            ) : (
              <Input
                style={{ marginTop: 4 }}
                value={(values[field] as string) ?? ''}
                onChange={(e) => setValues((prev) => ({ ...prev, [field]: e.target.value }))}
              />
            )}
          </div>
        ))}

        <div>
          <Typography.Text type="secondary">来源</Typography.Text>
          <Select
            style={{ width: '100%', marginTop: 4 }}
            value={source}
            onChange={setSource}
            options={(Object.keys(SOURCE_TEXT) as RecordSource[]).map((k) => ({
              value: k,
              label: SOURCE_TEXT[k],
            }))}
          />
        </div>
      </Space>
    </Modal>
  )
}

function StudentDrawer({
  student,
  term,
  available,
  onClose,
  onChanged,
}: {
  student: StudentProfile | null
  term: Term
  available: boolean
  onClose: () => void
  onChanged: () => void
}) {
  const { message, modal } = AntdApp.useApp()
  const [records, setRecords] = useState<StudentRecords | null>(null)
  const [recordFields, setRecordFields] = useState<Record<string, string[]>>({})
  const [rating, setRating] = useState<StudentRating | null>(null)
  const [loading, setLoading] = useState(false)
  const [addOpen, setAddOpen] = useState(false)

  const load = useCallback(async () => {
    if (!student) return
    setLoading(true)
    try {
      const res = await fetchStudent(student.student_id, term)
      setRecords(res.records)
      setRecordFields(res.record_fields)
      setRating(res.rating)
    } catch (e) {
      message.error(describe(e))
    } finally {
      setLoading(false)
    }
  }, [student, term, message])

  useEffect(() => {
    if (student) {
      void load()
    } else {
      setRecords(null)
      setRating(null)
    }
  }, [student, load])

  const removeStudent = () => {
    if (!student) return
    modal.confirm({
      title: `从名册里删掉 ${student.name}？`,
      content: '有四维记录或申诉时删不掉——那会连坐删掉别人要看的凭据。',
      okText: '删除',
      okButtonProps: { danger: true },
      cancelText: '算了',
      onOk: async () => {
        try {
          await deleteStudent(student.student_id)
          message.success('已从名册删除')
          onClose()
          onChanged()
        } catch (e) {
          message.error(describe(e))
        }
      },
    })
  }

  return (
    <Drawer
      open={student !== null}
      width={880}
      title={student ? `${student.name}　${student.student_id}` : ''}
      onClose={onClose}
      extra={
        <Space>
          <Button
            type="primary"
            icon={<PlusOutlined />}
            disabled={!available}
            onClick={() => setAddOpen(true)}
          >
            逐条补录
          </Button>
          <Button danger onClick={removeStudent} disabled={!available}>
            从名册删除
          </Button>
        </Space>
      }
    >
      {student && (
        <Space direction="vertical" size={16} style={{ display: 'flex' }}>
          <Descriptions size="small" column={2} bordered>
            <Descriptions.Item label="学号">{student.student_id}</Descriptions.Item>
            <Descriptions.Item label="姓名">{student.name}</Descriptions.Item>
            <Descriptions.Item label="班级">{student.class_name || '—'}</Descriptions.Item>
            <Descriptions.Item label="专业">{student.major || '—'}</Descriptions.Item>
            <Descriptions.Item label="入学年份">
              {student.enrolled_year ?? '—'}
            </Descriptions.Item>
            <Descriptions.Item label={`${termLabel(term)} 评级`}>
              {rating ? (
                <Space size={6}>
                  <TotalCell item={rating} />
                  <GradeCell item={rating} />
                </Space>
              ) : (
                <Typography.Text type="secondary">—</Typography.Text>
              )}
            </Descriptions.Item>
          </Descriptions>

          <Spin spinning={loading}>
            <Tabs
              size="small"
              items={(Object.keys(KIND_TEXT) as RecordKind[]).map((kind) => ({
                key: kind,
                label: KIND_TEXT[kind],
                children: (
                  <RecordTable
                    kind={kind}
                    rows={records ? records[kind] : []}
                    available={available}
                    onDeleted={() => {
                      void load()
                      onChanged()
                    }}
                  />
                ),
              }))}
            />
          </Spin>
        </Space>
      )}

      <AddRecordModal
        open={addOpen}
        student={student}
        term={term}
        recordFields={recordFields}
        available={available}
        onClose={() => setAddOpen(false)}
        onAdded={() => {
          void load()
          onChanged()
        }}
      />
    </Drawer>
  )
}

function StudentsTab({
  term,
  available,
  classes,
  onRosterChanged,
}: {
  term: Term
  available: boolean
  classes: string[]
  /** 名册或班级变了 → 通知页头重取班级下拉。 */
  onRosterChanged: () => void
}) {
  const { message } = AntdApp.useApp()
  const [students, setStudents] = useState<StudentProfile[]>([])
  const [loading, setLoading] = useState(false)
  const [query, setQuery] = useState('')
  const [className, setClassName] = useState<string>()
  const [open, setOpen] = useState<StudentProfile | null>(null)
  const [newOpen, setNewOpen] = useState(false)
  const [draft, setDraft] = useState({ student_id: '', name: '', class_name: '' })
  const [saving, setSaving] = useState(false)

  const load = useCallback(async () => {
    if (!available) {
      setStudents([])
      return
    }
    setLoading(true)
    try {
      const res = await fetchStudents({
        class_name: className,
        query: query.trim() || undefined,
      })
      setStudents(res.students)
    } catch (e) {
      message.error(describe(e))
    } finally {
      setLoading(false)
    }
  }, [available, className, query, message])

  useEffect(() => {
    void load()
  }, [load])

  const saveNew = async () => {
    if (!draft.student_id.trim() || !draft.name.trim()) {
      message.warning('学号和姓名都要填')
      return
    }
    setSaving(true)
    try {
      await saveStudent({
        student_id: draft.student_id.trim(),
        name: draft.name.trim(),
        class_name: draft.class_name.trim() || null,
      })
      message.success('已保存')
      setNewOpen(false)
      setDraft({ student_id: '', name: '', class_name: '' })
      void load()
      onRosterChanged()
    } catch (e) {
      message.error(describe(e))
    } finally {
      setSaving(false)
    }
  }

  return (
    <Space direction="vertical" size={16} style={{ display: 'flex' }}>
      <Card
        size="small"
        title="学生名册"
        extra={
          <Space>
            <Input
              size="small"
              allowClear
              style={{ width: 200 }}
              placeholder="搜索姓名或学号"
              prefix={<SearchOutlined />}
              value={query}
              onChange={(e) => setQuery(e.target.value)}
            />
            <Select
              allowClear
              size="small"
              style={{ width: 150 }}
              placeholder="全部班级"
              value={className}
              onChange={setClassName}
              options={classes.map((c) => ({ value: c, label: c }))}
            />
            <Button
              size="small"
              type="primary"
              icon={<PlusOutlined />}
              disabled={!available}
              onClick={() => setNewOpen(true)}
            >
              新增学生
            </Button>
            <Button size="small" icon={<ReloadOutlined />} onClick={load} disabled={!available}>
              刷新
            </Button>
          </Space>
        }
      >
        <Table
          rowKey="student_id"
          size="small"
          loading={loading}
          dataSource={students}
          pagination={{ pageSize: 20, hideOnSinglePage: true }}
          locale={{ emptyText: <Empty description="名册是空的——先导入一份名册，或手工新增" /> }}
          onRow={(r) => ({
            style: { cursor: 'pointer' },
            onClick: () => setOpen(r),
          })}
          columns={[
            { title: '姓名', dataIndex: 'name', width: 140 },
            { title: '学号', dataIndex: 'student_id', width: 150 },
            {
              title: '班级',
              dataIndex: 'class_name',
              render: (v: string | null) => v || '—',
            },
            { title: '专业', dataIndex: 'major', render: (v: string | null) => v || '—' },
            {
              title: '入学年份',
              dataIndex: 'enrolled_year',
              width: 110,
              render: (v: number | null) => v ?? '—',
            },
          ]}
        />
      </Card>

      <StudentDrawer
        student={open}
        term={term}
        available={available}
        onClose={() => setOpen(null)}
        onChanged={() => {
          void load()
          onRosterChanged()
        }}
      />

      <Modal
        open={newOpen}
        title="新增学生"
        onCancel={() => setNewOpen(false)}
        onOk={saveNew}
        okText="保存"
        cancelText="算了"
        confirmLoading={saving}
        okButtonProps={{ disabled: !available }}
      >
        <Space direction="vertical" size={12} style={{ display: 'flex' }}>
          <div>
            <Typography.Text type="secondary">学号 *</Typography.Text>
            <Input
              style={{ marginTop: 4 }}
              value={draft.student_id}
              onChange={(e) => setDraft({ ...draft, student_id: e.target.value })}
            />
          </div>
          <div>
            <Typography.Text type="secondary">姓名 *</Typography.Text>
            <Input
              style={{ marginTop: 4 }}
              value={draft.name}
              onChange={(e) => setDraft({ ...draft, name: e.target.value })}
            />
          </div>
          <div>
            <Typography.Text type="secondary">班级</Typography.Text>
            <Input
              style={{ marginTop: 4 }}
              value={draft.class_name}
              onChange={(e) => setDraft({ ...draft, class_name: e.target.value })}
            />
          </div>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            学号是**自然键**：导入匹配、逐条录入都认它，所以别写错。
            已有这个学号时会更新，不会新建一个。
          </Typography.Text>
        </Space>
      </Modal>
    </Space>
  )
}

// ══════════════════════════════════════════════════════════════════════
// ③ 导入
// ══════════════════════════════════════════════════════════════════════

/** 每行能选哪些处置。按匹配结局给——给错了等于让老师做一件没意义的事。 */
const RESOLUTION_OPTIONS: Record<MatchState, Resolution[]> = {
  matched: ['accept', 'ignore'],
  name_mismatch: ['accept', 'remap', 'create', 'ignore'],
  unmatched: ['create', 'remap', 'ignore'],
  duplicate: ['accept', 'ignore'],
}

function ImportReview({
  detail,
  students,
  available,
  maxRowDecisions,
  onRefresh,
}: {
  detail: ImportDetail
  students: StudentProfile[]
  available: boolean
  /** 服务端一次接得下多少条处置（`/status` 的 `max_row_decisions`）。
   *  批量按钮按它切片——一份 600 人的名册会超过单次请求的上限。
   *  ★ 从服务端来，不在这儿写死：写死就是第二份真相来源。 */
  maxRowDecisions: number
  onRefresh: () => void
}) {
  const { message } = AntdApp.useApp()
  const [rows, setRows] = useState<ImportRow[]>(detail.rows ?? [])
  const [counts, setCounts] = useState<ImportCounts | null>(detail.counts)
  const [filter, setFilter] = useState<'all' | 'pending' | MatchState>('all')
  const [confirming, setConfirming] = useState(false)
  const [bulking, setBulking] = useState(false)
  const [busyRow, setBusyRow] = useState<string | null>(null)
  const [remapFor, setRemapFor] = useState<string | null>(null)

  useEffect(() => {
    setRows(detail.rows ?? [])
    setCounts(detail.counts)
  }, [detail])

  const decide = async (row: ImportRow, resolution: Resolution, studentId?: string) => {
    setBusyRow(row.row_id)
    try {
      const res = await resolveImportRows(detail.batch.import_id, [
        { row_id: row.row_id, resolution, student_id: studentId ?? null },
      ])
      setCounts(res.counts)
      setRows((prev) =>
        prev.map((r) =>
          r.row_id === row.row_id
            ? {
                ...r,
                resolution,
                // ★ 本地那一行要连**指向**一起改，不能只改 `resolution`。
                //   这里点了处置之后**不会重新拉详情**（`setRows` 就是唯一
                //   的更新），所以刷新之前页面靠的就是这一份。`remap` 指到了
                //   谁只存在 `matched_student_id` 里——不同步的话，老师点完
                //   「改指到别的学生」反而**看不出指到了谁**，而那正是他
                //   唯一一次能核对的机会（确认入库之后这批就进真相表了）。
                //   语义与 `store.set_import_row_resolution` 逐字一致：
                //   给了目标才覆盖，没给就留着原来的。
                matched_student_id: studentId ?? r.matched_student_id,
              }
            : r,
        ),
      )
      setRemapFor(null)
    } catch (e) {
      message.error(describe(e))
    } finally {
      setBusyRow(null)
    }
  }

  const doConfirm = async () => {
    setConfirming(true)
    try {
      await confirmImport(detail.batch.import_id)
      message.success('这一批已确认入库，记录一律标记为「已核验」')
      onRefresh()
    } catch (e) {
      message.error(describe(e))
    } finally {
      setConfirming(false)
    }
  }

  const shown = useMemo(() => {
    if (filter === 'all') return rows
    if (filter === 'pending') return rows.filter((r) => r.resolution === 'pending')
    return rows.filter((r) => r.match_state === filter)
  }, [rows, filter])

  const pending = counts?.pending ?? 0
  const locked = detail.batch.state === 'confirmed'

  const byId = useMemo(
    () => new Map(students.map((s) => [s.student_id, s])),
    [students],
  )

  /** ★★ 批量处置**只给「整类行共用一个不必判断的答案」的那两种**。
   *
   *  | 批次 | 行 | 一次处置成 | 为什么不必逐行看 |
   *  |---|---|---|---|
   *  | 名册 | 名册外 | 当新生建档 | 名册导入时库里本来还没有这些人 |
   *  | 成绩 | 重复 | 接受（覆盖） | 老师主动重导同一门课，意思就是「以此为准」 |
   *
   *  **「姓名不符」永远不给批量。** 「张三」和「张叁」是不是同一个人，
   *  只有人知道；而给了一个「全部接受」，实际结果是所有人都会去点它——
   *  那正是 `edge/rating.py::_parse_rows` 那段注释点名要防的静默接受。
   *
   *  成绩批次里的「名册外」也不给：那多半是学号打错了一位，
   *  批量建档会凭空造出一批学生，而文件看起来完全正常。
   *
   *  ★ 一份真名册几十上百行、每行都要点一次下拉框，这条是「教师核心操作
   *     ≤ 3 步」过不去的地方；但省步骤不能靠放宽判断。
   */
  const bulk = useMemo(() => {
    const waiting = (state: MatchState) =>
      rows.filter((r) => r.resolution === 'pending' && r.match_state === state)

    if (detail.batch.kind === 'roster') {
      const target = waiting('unmatched')
      return target.length > 0
        ? {
            rows: target,
            resolution: 'create' as Resolution,
            label: `把这 ${target.length} 行名册外的全部建档`,
            hint: '名册里还没有这些学号——每一行都会建成一名新生。',
          }
        : null
    }
    const target = waiting('duplicate')
    return target.length > 0
      ? {
          rows: target,
          resolution: 'accept' as Resolution,
          label: `把这 ${target.length} 行重复的全部覆盖`,
          hint: '这些学生这门课已经有成绩了——覆盖之后只留这次导入的这一条。',
        }
      : null
  }, [rows, detail.batch.kind])

  const runBulk = async () => {
    const target = bulk
    if (!target || maxRowDecisions < 1) return
    setBulking(true)
    try {
      // ★ 按服务端给的上限切片，别指望一次塞得下。
      let latest = counts
      for (let i = 0; i < target.rows.length; i += maxRowDecisions) {
        const res = await resolveImportRows(
          detail.batch.import_id,
          target.rows.slice(i, i + maxRowDecisions).map((r) => ({
            row_id: r.row_id,
            resolution: target.resolution,
            student_id: null,
          })),
        )
        latest = res.counts
      }
      if (latest) setCounts(latest)
      const done = new Set(target.rows.map((r) => r.row_id))
      setRows((prev) =>
        prev.map((r) =>
          done.has(r.row_id) ? { ...r, resolution: target.resolution } : r,
        ),
      )
      setRemapFor(null)
      message.success(`已处置 ${target.rows.length} 行`)
    } catch (e) {
      message.error(describe(e))
      // 中途失败时前面几片其实已经写进去了——把服务端的真实计数取回来，
      // 别让界面停在一个「以为自己没动过」的状态上。
      onRefresh()
    } finally {
      setBulking(false)
    }
  }

  return (
    <Card
      size="small"
      title={`复核：${detail.batch.filename}`}
      extra={
        <Space>
          <Typography.Text type="secondary">
            {IMPORT_KIND_TEXT[detail.batch.kind]}
            {detail.batch.term ? `　${termLabel(detail.batch.term)}` : ''}
          </Typography.Text>
          <Tooltip
            title={
              pending > 0
                ? `还有 ${pending} 行没有处置，处置完才能确认`
                : locked
                  ? '这一批已经确认过了'
                  : '确认后整批记录标记为「已核验」，评级才算得上'
            }
          >
            <span>
              <Button
                type="primary"
                size="small"
                loading={confirming}
                disabled={!available || locked || pending > 0}
                onClick={doConfirm}
              >
                确认本批
              </Button>
            </span>
          </Tooltip>
        </Space>
      }
    >
      <Space direction="vertical" size={12} style={{ display: 'flex' }}>
        {counts && (
          <Row gutter={12}>
            <Col xs={8} md={4}>
              <Statistic title="总行数" value={counts.total} />
            </Col>
            <Col xs={8} md={4}>
              <Statistic title="已匹配" value={counts.matched} valueStyle={{ color: '#389e0d' }} />
            </Col>
            <Col xs={8} md={4}>
              <Statistic title="姓名不符" value={counts.name_mismatch} valueStyle={{ color: '#d46b08' }} />
            </Col>
            <Col xs={8} md={4}>
              <Statistic title="名册外" value={counts.unmatched} valueStyle={{ color: '#0958d9' }} />
            </Col>
            <Col xs={8} md={4}>
              <Statistic title="重复" value={counts.duplicate} valueStyle={{ color: '#531dab' }} />
            </Col>
            <Col xs={8} md={4}>
              <Statistic
                title="待处置"
                value={counts.pending}
                valueStyle={{ color: counts.pending > 0 ? '#cf1322' : '#389e0d' }}
              />
            </Col>
          </Row>
        )}

        {pending > 0 && (
          <Alert
            type="info"
            showIcon
            message={`还有 ${pending} 行要你逐行决定`}
            description="学号与姓名都对上的行已经自动接受；需要人判断的（姓名不符 / 名册外 / 重复 / 成绩为空）会停在这里。确认之前，一行都不会进学生库。整批的同一类行只有一个显然答案时（名册导入的「名册外」、重导的「重复」）可以用下面的批量按钮；**姓名不符永远要你逐行看**。"
          />
        )}

        {detail.batch.detected_columns.length > 0 && (
          <ColumnMapper batch={detail.batch} available={available} onDone={onRefresh} />
        )}

        <Space>
          <Segmented
            size="small"
            value={filter}
            onChange={(v) => setFilter(v as typeof filter)}
            options={[
              { value: 'all', label: `全部 ${rows.length}` },
              { value: 'pending', label: `待处置 ${pending}` },
              { value: 'name_mismatch', label: MATCH_STATE_TEXT.name_mismatch },
              { value: 'unmatched', label: MATCH_STATE_TEXT.unmatched },
              { value: 'duplicate', label: MATCH_STATE_TEXT.duplicate },
            ]}
          />
          {bulk && maxRowDecisions > 0 && (
            <Popconfirm
              title={bulk.label}
              description={bulk.hint}
              okText="就这么办"
              cancelText="再看看"
              onConfirm={() => void runBulk()}
            >
              <Button
                size="small"
                loading={bulking}
                disabled={!available || locked}
              >
                {bulk.label}
              </Button>
            </Popconfirm>
          )}
        </Space>

        <Table<ImportRow>
          rowKey="row_id"
          size="small"
          dataSource={shown}
          pagination={{ pageSize: 20, hideOnSinglePage: true }}
          locale={{ emptyText: <Empty description="这个筛选下没有行" /> }}
          columns={[
            { title: '行号', dataIndex: 'row_number', width: 70 },
            {
              title: '表里的学号 / 姓名',
              width: 220,
              render: (_, r) => (
                <Space direction="vertical" size={0}>
                  <span>{r.raw_student_id || '—'}</span>
                  <span>{r.raw_name || '—'}</span>
                  {r.normalized && (
                    // ★ 归一化改过值（全角、Excel 存成数值的学号…）。
                    //   这一类行要留痕：老师得看得见我们动过什么。
                    <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                      归一化后：{r.norm_student_id || '—'} / {r.norm_name || '—'}
                    </Typography.Text>
                  )}
                </Space>
              ),
            },
            {
              title: '结局',
              width: 110,
              render: (_, r) => (
                <Tag color={MATCH_STATE_COLOR[r.match_state]}>
                  {MATCH_STATE_TEXT[r.match_state]}
                </Tag>
              ),
            },
            {
              title: '说明',
              render: (_, r) => {
                // ★ 后端在 `_match` 里算出了「学号不在名册、但姓名唯一命中，
                //   多半是这个人」——`suggested_student_id`。**别让它只活在
                //   响应体里**：只印一句「姓名唯一命中」，老师根本不知道是谁，
                //   还得自己在下拉框里搜。这里把**姓名和学号一起点出来**。
                const who = r.suggested_student_id
                  ? byId.get(r.suggested_student_id)
                  : undefined
                return (
                  <Space direction="vertical" size={0}>
                    <span>
                      {r.message || (
                        <Typography.Text type="secondary">—</Typography.Text>
                      )}
                    </span>
                    {r.suggested_student_id && (
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        建议挂到：
                        {who
                          ? `${who.name}（${who.student_id}）`
                          : r.suggested_student_id}
                      </Typography.Text>
                    )}
                    {/* ★ 名册行读到的班级要**看得见**：确认时会按它**覆盖**
                        已有学生的班级（这是 2026-10-08 定的语义）。老师得
                        先能核对「读进来的是这个班」，才能放心点确认——
                        否则「班级对不对」只能等导完去名册里翻。 */}
                    {r.class_name && (
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        班级：{r.class_name}
                      </Typography.Text>
                    )}
                  </Space>
                )
              },
            },
            {
              title: '成绩',
              width: 80,
              render: (_, r) => (r.score === null ? '—' : r.score),
            },
            {
              title: '处置',
              width: 200,
              render: (_, r) => {
                // ★ 后端给了**建议**（学号对不上、姓名在名册里唯一命中），
                //   文案也白纸黑字写着「请确认是不是要挂到这个人名下」——
                //   可「名册外」的三个处置是 建档 / 改指到别的学生 / 跳过，
                //   **没有一个是「就是这个人」**。想采纳建议只能绕道
                //   「改指到别的学生」，再在一个列着全班的下拉里把这个人
                //   重新搜一遍。那句话承诺了一个点不到的动作。
                //   所以把建议直接变成一个按钮：一次点击 = `remap` 到他。
                const suggestedId = r.suggested_student_id
                const suggested = suggestedId ? byId.get(suggestedId) : undefined
                // ★ 改指完要能**回看**指到了谁。`remap` 的目标后端写在
                //   `matched_student_id` 里（`store.set_import_row_resolution`
                //   与 `decide` 的本地同步都写它），可这一列原先只印
                //   `resolution`——指对了和手滑指到隔壁班**长得一模一样**，
                //   要到确认入库之后才发现。
                const pointed =
                  r.resolution === 'remap' && r.matched_student_id
                    ? byId.get(r.matched_student_id)
                    : undefined
                return (
                  <Space size={4} wrap>
                    <Select
                      size="small"
                      style={{ width: 130 }}
                      placeholder="请选择"
                      value={r.resolution === 'pending' ? undefined : r.resolution}
                      loading={busyRow === r.row_id}
                      disabled={!available || locked}
                      onChange={(v) => {
                        if (v === 'remap') {
                          setRemapFor(r.row_id)
                          return
                        }
                        void decide(r, v as Resolution)
                      }}
                      options={RESOLUTION_OPTIONS[r.match_state].map((v) => ({
                        value: v,
                        label: RESOLUTION_TEXT[v],
                      }))}
                    />
                    {remapFor === r.row_id && (
                      <Select
                        size="small"
                        showSearch
                        style={{ width: 170 }}
                        placeholder="改指到哪名学生"
                        optionFilterProp="label"
                        onChange={(sid) => void decide(r, 'remap', sid)}
                        options={students.map((s) => ({
                          value: s.student_id,
                          label: `${s.name}（${s.student_id}）`,
                        }))}
                      />
                    )}
                    {suggestedId && r.resolution === 'pending' && (
                      <Button
                        size="small"
                        loading={busyRow === r.row_id}
                        disabled={!available || locked}
                        onClick={() => void decide(r, 'remap', suggestedId)}
                      >
                        挂到{' '}
                        {suggested
                          ? `${suggested.name}（${suggested.student_id}）`
                          : suggestedId}
                      </Button>
                    )}
                    {pointed && (
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        → {pointed.name}（{pointed.student_id}）
                      </Typography.Text>
                    )}
                  </Space>
                )
              },
            },
          ]}
        />
      </Space>
    </Card>
  )
}

/** 列名映射。只在表头认不出来时才需要老师动手——猜得准就一路自动。 */
function ColumnMapper({
  batch,
  available,
  onDone,
}: {
  batch: ImportBatch
  available: boolean
  onDone: () => void
}) {
  const { message } = AntdApp.useApp()
  const [open, setOpen] = useState(false)
  const [map, setMap] = useState<Record<string, string>>(batch.column_map)
  const [saving, setSaving] = useState(false)

  useEffect(() => {
    setMap(batch.column_map)
  }, [batch])

  const fields = Object.keys(batch.column_map)

  const submit = async () => {
    setSaving(true)
    try {
      await reparseImport(batch.import_id, map)
      message.success('已按新的列名重新解析这一批')
      setOpen(false)
      onDone()
    } catch (e) {
      message.error(describe(e))
    } finally {
      setSaving(false)
    }
  }

  return (
    <>
      <Space size={8}>
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          认到的列：
          {fields.map((f) => `${FIELD_TEXT[f] ?? f}←「${batch.column_map[f]}」`).join('，')}
        </Typography.Text>
        <Button size="small" disabled={!available} onClick={() => setOpen(true)}>
          改列名
        </Button>
      </Space>

      <Modal
        open={open}
        title="改列名映射"
        onCancel={() => setOpen(false)}
        onOk={submit}
        okText="重新解析"
        cancelText="算了"
        confirmLoading={saving}
      >
        <Space direction="vertical" size={12} style={{ display: 'flex' }}>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            这份文件的表头是：{batch.detected_columns.join('、')}。
            改完会用留存的原件整批重解析——不用重新上传。
          </Typography.Text>
          {fields.map((f) => (
            <div key={f}>
              <Typography.Text type="secondary">{FIELD_TEXT[f] ?? f}</Typography.Text>
              <Select
                style={{ width: '100%', marginTop: 4 }}
                value={map[f]}
                onChange={(v) => setMap((prev) => ({ ...prev, [f]: v }))}
                options={batch.detected_columns.map((c) => ({ value: c, label: c }))}
              />
            </div>
          ))}
        </Space>
      </Modal>
    </>
  )
}

function ImportTab({
  term,
  available,
  status,
  students,
  onRosterChanged,
}: {
  term: Term
  available: boolean
  status: RatingStatus | null
  students: StudentProfile[]
  /** 确认本批可能把「名册外」的行建成了新生 → 通知页头重取班级下拉。 */
  onRosterChanged: () => void
}) {
  const { message } = AntdApp.useApp()
  const [fileList, setFileList] = useState<UploadFile[]>([])
  const [kind, setKind] = useState<ImportKind>('scores')
  const [courseId, setCourseId] = useState('')
  const [uploading, setUploading] = useState(false)
  const [detail, setDetail] = useState<ImportDetail | null>(null)
  const [history, setHistory] = useState<ImportBatch[]>([])
  const [loading, setLoading] = useState(false)

  const loadHistory = useCallback(async () => {
    if (!available) {
      setHistory([])
      return
    }
    setLoading(true)
    try {
      const res = await fetchImports()
      setHistory(res.imports)
    } catch (e) {
      message.error(describe(e))
    } finally {
      setLoading(false)
    }
  }, [available, message])

  useEffect(() => {
    void loadHistory()
  }, [loadHistory])

  const refreshDetail = useCallback(async () => {
    if (!detail) return
    try {
      setDetail(await fetchImport(detail.batch.import_id))
      void loadHistory()
      // 确认之后才会真的落库（可能还建了新生），这时才需要刷新名册与班级。
      onRosterChanged()
    } catch (e) {
      message.error(describe(e))
    }
  }, [detail, loadHistory, message, onRosterChanged])

  const doUpload = async () => {
    const file = fileList[0]?.originFileObj
    if (!file) {
      message.warning('先选一份文件')
      return
    }
    setUploading(true)
    try {
      const res = await uploadImport(file, {
        kind,
        course_id: courseId.trim() || undefined,
        // 名册不需要学期；成绩一定要（后端会 400 挡着）。
        term: kind === 'scores' ? term : undefined,
      })
      setDetail(res)
      setFileList([])
      message.success(`已解析 ${res.batch.total_rows} 行，请在下面逐行复核`)
      void loadHistory()
    } catch (e) {
      message.error(describe(e))
    } finally {
      setUploading(false)
    }
  }

  const openBatch = async (importId: string) => {
    try {
      setDetail(await fetchImport(importId))
    } catch (e) {
      message.error(describe(e))
    }
  }

  const drop = async (importId: string) => {
    try {
      await discardImport(importId)
      message.success('批次与盘上的原件都删掉了')
      if (detail?.batch.import_id === importId) setDetail(null)
      void loadHistory()
    } catch (e) {
      message.error(describe(e))
    }
  }

  return (
    <Space direction="vertical" size={16} style={{ display: 'flex' }}>
      <Card size="small" title="导入名册 / 成绩">
        <Row gutter={16}>
          <Col xs={24} md={10}>
            <Space direction="vertical" size={8} style={{ display: 'flex' }}>
              <div>
                <Typography.Text type="secondary">这一份是什么</Typography.Text>
                <Select
                  style={{ width: '100%', marginTop: 4 }}
                  value={kind}
                  onChange={setKind}
                  options={[
                    { value: 'roster', label: '学生名册（学号 + 姓名）' },
                    { value: 'scores', label: '学科成绩（学号 + 姓名 + 分数）' },
                  ]}
                />
              </div>
              {kind === 'scores' && (
                <div>
                  <Typography.Text type="secondary">课程号</Typography.Text>
                  <Input
                    style={{ marginTop: 4 }}
                    value={courseId}
                    onChange={(e) => setCourseId(e.target.value)}
                    placeholder="这份成绩属于哪门课"
                  />
                </div>
              )}
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                {kind === 'scores'
                  ? `成绩会记在 ${termLabel(term)}（页头选的学期）`
                  : '名册不绑定学期'}
                。上限 {humanBytes(status?.max_import_bytes)}、
                {status?.max_import_rows ?? '—'} 行。
                职务 / 活动 / 奖励没有自然键，只能逐条录入。
              </Typography.Text>
              <Button
                type="primary"
                loading={uploading}
                disabled={!available || fileList.length === 0}
                onClick={doUpload}
              >
                上传并解析
              </Button>
            </Space>
          </Col>
          <Col xs={24} md={14}>
            <Upload.Dragger
              maxCount={1}
              accept=".csv,.xlsx,.xlsm"
              // ★ 交给按钮统一提交：自动上传会在老师还没选课程号时就发出去
              // （那时候后端只能 400）。同 `Knowledge.tsx` 的上传。
              beforeUpload={() => false}
              fileList={fileList}
              onChange={({ fileList: fl }) => setFileList(fl.slice(-1))}
              disabled={!available}
              style={{ padding: '8px 0' }}
            >
              <p className="ant-upload-drag-icon">
                <InboxOutlined />
              </p>
              <p className="ant-upload-text">把 .csv / .xlsx 拖到这里，或点击选择</p>
              <p className="ant-upload-hint">
                老式的 .xls 不支持，请先在 Excel 或 WPS 里「另存为」.xlsx
              </p>
            </Upload.Dragger>
          </Col>
        </Row>
      </Card>

      {detail && (
        <ImportReview
          detail={detail}
          students={students}
          available={available}
          maxRowDecisions={status?.max_row_decisions ?? 0}
          onRefresh={refreshDetail}
        />
      )}

      <Card size="small" title="历史批次">
        <Table
          rowKey="import_id"
          size="small"
          loading={loading}
          dataSource={history}
          pagination={{ pageSize: 10, hideOnSinglePage: true }}
          locale={{ emptyText: <Empty description="还没有导入过" /> }}
          columns={[
            { title: '文件', dataIndex: 'filename' },
            {
              title: '类型',
              width: 90,
              render: (_, b) => IMPORT_KIND_TEXT[b.kind],
            },
            {
              title: '学期',
              width: 150,
              render: (_, b) => (b.term ? termLabel(b.term) : '—'),
            },
            {
              title: '状态',
              width: 110,
              render: (_, b) => (
                <Tag color={b.state === 'confirmed' ? 'success' : 'default'}>
                  {IMPORT_STATE_TEXT[b.state]}
                </Tag>
              ),
            },
            { title: '行数', dataIndex: 'total_rows', width: 80 },
            {
              title: '导入时间',
              width: 170,
              render: (_, b) => new Date(b.created_at).toLocaleString('zh-CN'),
            },
            {
              title: '确认人',
              width: 110,
              render: (_, b) => b.confirmed_by || '—',
            },
            {
              title: '操作',
              width: 150,
              render: (_, b) => (
                <Space size={4}>
                  <Button size="small" onClick={() => void openBatch(b.import_id)}>
                    查看
                  </Button>
                  {b.state !== 'confirmed' && (
                    <Popconfirm
                      title="丢掉这一批？"
                      description="批次和它上传的原件都会删掉。原件里有姓名学号，留一份没用的在盘上不是好事。"
                      onConfirm={() => drop(b.import_id)}
                      okText="丢掉"
                      cancelText="算了"
                    >
                      <Button size="small" danger disabled={!available}>
                        丢弃
                      </Button>
                    </Popconfirm>
                  )}
                </Space>
              ),
            },
          ]}
        />
      </Card>
    </Space>
  )
}

// ══════════════════════════════════════════════════════════════════════
// ④ 申诉
// ══════════════════════════════════════════════════════════════════════

function AppealModal({
  target,
  term,
  available,
  onClose,
  onFiled,
}: {
  target: StudentRating | null
  term: Term
  available: boolean
  onClose: () => void
  onFiled: () => void
}) {
  const { message } = AntdApp.useApp()
  const [reason, setReason] = useState('')
  const [filedBy, setFiledBy] = useState('')
  const [saving, setSaving] = useState(false)

  useEffect(() => {
    if (target) {
      setReason('')
      setFiledBy('')
    }
  }, [target])

  const submit = async () => {
    if (!target) return
    if (!reason.trim()) {
      message.warning('理由不能空着——裁决的人要有依据可看')
      return
    }
    setSaving(true)
    try {
      await fileAppeal({
        student_id: target.student_id,
        term,
        reason: reason.trim(),
        filed_by: filedBy.trim() || null,
      })
      message.success('申诉已代录。这名学生这一学期的评级从现在起冻结')
      onFiled()
      onClose()
    } catch (e) {
      message.error(describe(e))
    } finally {
      setSaving(false)
    }
  }

  return (
    <Modal
      open={target !== null}
      title={target ? `代 ${target.name}（${target.student_id}）发起申诉` : ''}
      onCancel={onClose}
      onOk={submit}
      okText="发起申诉"
      cancelText="算了"
      confirmLoading={saving}
      okButtonProps={{ disabled: !available }}
    >
      <Space direction="vertical" size={12} style={{ display: 'flex' }}>
        <Alert
          type="warning"
          showIcon
          message={`学期：${termLabel(term)}`}
          description="发起之后，这名学生这一学期的评级会冻结——在裁决之前，它不该被拿去对外使用。"
        />
        <div>
          <Typography.Text type="secondary">申诉理由 *</Typography.Text>
          <Input.TextArea
            rows={4}
            style={{ marginTop: 4 }}
            value={reason}
            onChange={(e) => setReason(e.target.value)}
            placeholder="学生提了什么异议、什么时候提的"
          />
        </div>
        <div>
          <Typography.Text type="secondary">代录人</Typography.Text>
          <Input
            style={{ marginTop: 4 }}
            value={filedBy}
            onChange={(e) => setFiledBy(e.target.value)}
            placeholder="辅导员 / 教师姓名"
          />
        </div>
      </Space>
    </Modal>
  )
}

function AppealDrawer({
  appealId,
  available,
  onClose,
  onResolved,
}: {
  appealId: string | null
  available: boolean
  onClose: () => void
  onResolved: () => void
}) {
  const { message } = AntdApp.useApp()
  const [data, setData] = useState<Awaited<ReturnType<typeof fetchAppeal>> | null>(null)
  const [loading, setLoading] = useState(false)

  useEffect(() => {
    if (!appealId) {
      setData(null)
      return
    }
    let alive = true
    setLoading(true)
    fetchAppeal(appealId)
      .then((res) => {
        if (alive) setData(res)
      })
      .catch((e) => message.error(describe(e)))
      .finally(() => {
        if (alive) setLoading(false)
      })
    return () => {
      alive = false
    }
  }, [appealId, message])

  return (
    <Drawer
      open={appealId !== null}
      width={760}
      title="申诉详情"
      onClose={onClose}
      extra={
        data &&
        FREEZING_APPEAL_STATES.includes(data.appeal.state) && (
          <ResolveButton
            appealId={data.appeal.appeal_id}
            available={available}
            onDone={() => {
              onResolved()
              onClose()
            }}
          />
        )
      }
    >
      <Spin spinning={loading}>
        {data && (
          <Space direction="vertical" size={16} style={{ display: 'flex' }}>
            <Descriptions size="small" column={2} bordered>
              <Descriptions.Item label="学号">{data.appeal.student_id}</Descriptions.Item>
              <Descriptions.Item label="学期">
                {termLabel(data.appeal.term)}
              </Descriptions.Item>
              <Descriptions.Item label="状态">
                <Tag color={APPEAL_STATE_COLOR[data.appeal.state]}>
                  {APPEAL_STATE_TEXT[data.appeal.state]}
                </Tag>
              </Descriptions.Item>
              <Descriptions.Item label="代录人">
                {data.appeal.filed_by || '—'}
              </Descriptions.Item>
              <Descriptions.Item label="发起时间">
                {new Date(data.appeal.filed_at).toLocaleString('zh-CN')}
              </Descriptions.Item>
              <Descriptions.Item label="配置版本">
                {data.appeal.rating_config_version}
              </Descriptions.Item>
              <Descriptions.Item label="理由" span={2}>
                {data.appeal.reason}
              </Descriptions.Item>
              {data.appeal.resolved_at && (
                <>
                  <Descriptions.Item label="裁决时间">
                    {new Date(data.appeal.resolved_at).toLocaleString('zh-CN')}
                  </Descriptions.Item>
                  <Descriptions.Item label="裁决人">
                    {data.appeal.resolved_by || '—'}
                  </Descriptions.Item>
                  <Descriptions.Item label="裁决说明" span={2}>
                    {data.appeal.resolution_note || '—'}
                  </Descriptions.Item>
                </>
              )}
            </Descriptions>

            <Divider style={{ margin: 0 }}>学生提出异议时是多少 ← → 现在重算是多少</Divider>

            <Row gutter={16}>
              <Col span={12}>
                <Card size="small" title="冻结快照（不可变）">
                  {data.appeal.disputed_rating ? (
                    <Space direction="vertical" size={8} style={{ display: 'flex' }}>
                      <Typography.Text strong>
                        {data.appeal.disputed_rating.total.toFixed(2)} 分
                        {GRADE_TEXT[data.appeal.disputed_rating.grade]}
                      </Typography.Text>
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        按配置版本 {data.appeal.disputed_rating.config_version} 算出来的，
                        一个字节都不会变。
                      </Typography.Text>
                    </Space>
                  ) : (
                    <Typography.Text type="secondary">
                      发起时这名学生没有可计入的记录，当时就没有分数可冻结。
                    </Typography.Text>
                  )}
                </Card>
              </Col>
              <Col span={12}>
                <Card size="small" title="当前评级（会变）">
                  {data.current ? (
                    <Space direction="vertical" size={8} style={{ display: 'flex' }}>
                      <Space size={6}>
                        <TotalCell item={data.current} />
                        <GradeCell item={data.current} />
                      </Space>
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        申诉期间核验或补录了记录，这个数就会跟着动。
                      </Typography.Text>
                    </Space>
                  ) : (
                    <Typography.Text type="secondary">—</Typography.Text>
                  )}
                </Card>
              </Col>
            </Row>

            {data.disputed_config && (
              <Alert
                type="info"
                showIcon
                message={`发起时那一版配置：${data.disputed_config.version}`}
                description={
                  <ul style={{ margin: 0, paddingLeft: 18 }}>
                    <li>
                      权重：成绩 {(data.disputed_config.weights.academic * 100).toFixed(0)}%、
                      职务 {(data.disputed_config.weights.position * 100).toFixed(0)}%、
                      活动 {(data.disputed_config.weights.activity * 100).toFixed(0)}%、
                      奖励 {(data.disputed_config.weights.award * 100).toFixed(0)}%
                    </li>
                    <li>
                      职务赋分：
                      {(Object.keys(POSITION_TEXT) as PositionLevel[])
                        .map((k) => `${POSITION_TEXT[k]} ${data.disputed_config?.position_scores[k] ?? '—'}`)
                        .join('，')}
                    </li>
                    <li>
                      奖励赋分：
                      {(Object.keys(AWARD_TEXT) as AwardLevel[])
                        .map((k) => `${AWARD_TEXT[k]} ${data.disputed_config?.award_scores[k] ?? '—'}`)
                        .join('，')}
                    </li>
                  </ul>
                }
              />
            )}

            <Explanation lines={data.explanation} />
          </Space>
        )}
      </Spin>
    </Drawer>
  )
}

function ResolveButton({
  appealId,
  available,
  onDone,
}: {
  appealId: string
  available: boolean
  onDone: () => void
}) {
  const { message } = AntdApp.useApp()
  const [open, setOpen] = useState(false)
  const [state, setState] = useState<AppealState>('upheld')
  const [by, setBy] = useState('')
  const [note, setNote] = useState('')
  const [saving, setSaving] = useState(false)

  const submit = async () => {
    setSaving(true)
    try {
      await resolveAppeal(appealId, {
        state,
        resolved_by: by.trim() || null,
        resolution_note: note.trim() || null,
      })
      message.success('已裁决，这一条不再冻结评级')
      setOpen(false)
      onDone()
    } catch (e) {
      message.error(describe(e))
    } finally {
      setSaving(false)
    }
  }

  return (
    <>
      <Button type="primary" disabled={!available} onClick={() => setOpen(true)}>
        裁决
      </Button>
      <Modal
        open={open}
        title="裁决这条申诉"
        onCancel={() => setOpen(false)}
        onOk={submit}
        okText="确认裁决"
        cancelText="算了"
        confirmLoading={saving}
      >
        <Space direction="vertical" size={12} style={{ display: 'flex' }}>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            裁决之后冻结**自动解除**。要调整评级的话，去改记录（核验、删错录），
            评级会照着新记录重算——不在这里直接写一个分数。
          </Typography.Text>
          <div>
            <Typography.Text type="secondary">结论</Typography.Text>
            <Select
              style={{ width: '100%', marginTop: 4 }}
              value={state}
              onChange={setState}
              options={[
                { value: 'upheld', label: APPEAL_STATE_TEXT.upheld },
                { value: 'adjusted', label: APPEAL_STATE_TEXT.adjusted },
                { value: 'rejected', label: APPEAL_STATE_TEXT.rejected },
              ]}
            />
          </div>
          <div>
            <Typography.Text type="secondary">裁决人</Typography.Text>
            <Input style={{ marginTop: 4 }} value={by} onChange={(e) => setBy(e.target.value)} />
          </div>
          <div>
            <Typography.Text type="secondary">裁决说明</Typography.Text>
            <Input.TextArea
              rows={3}
              style={{ marginTop: 4 }}
              value={note}
              onChange={(e) => setNote(e.target.value)}
            />
          </div>
        </Space>
      </Modal>
    </>
  )
}

function AppealTab({ available }: { available: boolean }) {
  const { message } = AntdApp.useApp()
  const [appeals, setAppeals] = useState<RatingAppeal[]>([])
  const [loading, setLoading] = useState(false)
  const [filter, setFilter] = useState<'all' | 'open' | 'resolved'>('all')
  const [openId, setOpenId] = useState<string | null>(null)

  const load = useCallback(async () => {
    if (!available) {
      setAppeals([])
      return
    }
    setLoading(true)
    try {
      const res = await fetchAppeals()
      setAppeals(res.appeals)
    } catch (e) {
      message.error(describe(e))
    } finally {
      setLoading(false)
    }
  }, [available, message])

  useEffect(() => {
    void load()
  }, [load])

  const shown = useMemo(() => {
    if (filter === 'all') return appeals
    // ★ 用 api.ts 里那一份，不在页面里再写一遍 `['open','under_review']`——
    //   冻结判据只能有一个来源，抄第二遍就是等着两边分叉。
    if (filter === 'open') {
      return appeals.filter((a) => FREEZING_APPEAL_STATES.includes(a.state))
    }
    return appeals.filter((a) => !FREEZING_APPEAL_STATES.includes(a.state))
  }, [appeals, filter])

  return (
    <Space direction="vertical" size={16} style={{ display: 'flex' }}>
      <Card
        size="small"
        title="申诉"
        extra={
          <Space>
            <Segmented
              size="small"
              value={filter}
              onChange={(v) => setFilter(v as typeof filter)}
              options={[
                { value: 'all', label: '全部' },
                { value: 'open', label: '冻结中' },
                { value: 'resolved', label: '已裁决' },
              ]}
            />
            <Button size="small" icon={<ReloadOutlined />} onClick={load} disabled={!available}>
              刷新
            </Button>
          </Space>
        }
      >
        <Table
          rowKey="appeal_id"
          size="small"
          loading={loading}
          dataSource={shown}
          pagination={{ pageSize: 15, hideOnSinglePage: true }}
          locale={{
            emptyText: <Empty description="还没有申诉。在「评级总览」那一行上可以代学生发起" />,
          }}
          columns={[
            { title: '学号', dataIndex: 'student_id', width: 140 },
            {
              title: '学期',
              width: 160,
              render: (_, a) => termLabel(a.term),
            },
            {
              title: '状态',
              width: 120,
              render: (_, a) => (
                <Tag color={APPEAL_STATE_COLOR[a.state]}>{APPEAL_STATE_TEXT[a.state]}</Tag>
              ),
            },
            { title: '理由', dataIndex: 'reason' },
            {
              title: '代录人',
              width: 110,
              dataIndex: 'filed_by',
              render: (v: string | null) => v || '—',
            },
            {
              title: '发起时间',
              width: 170,
              render: (_, a) => new Date(a.filed_at).toLocaleString('zh-CN'),
            },
            {
              title: '操作',
              width: 90,
              render: (_, a) => (
                <Button size="small" onClick={() => setOpenId(a.appeal_id)}>
                  详情
                </Button>
              ),
            },
          ]}
        />
      </Card>

      <AppealDrawer
        appealId={openId}
        available={available}
        onClose={() => setOpenId(null)}
        onResolved={load}
      />
    </Space>
  )
}

// ══════════════════════════════════════════════════════════════════════
// ⑤ 配置
// ══════════════════════════════════════════════════════════════════════

function ConfigTab({ available }: { available: boolean }) {
  const { message } = AntdApp.useApp()
  const [config, setConfig] = useState<RatingConfig | null>(null)
  const [notes, setNotes] = useState<string[]>([])
  const [versions, setVersions] = useState<ConfigVersion[]>([])
  const [loading, setLoading] = useState(false)
  const [saving, setSaving] = useState(false)
  const [showVersion, setShowVersion] = useState<string | null>(null)

  const load = useCallback(async () => {
    if (!available) {
      setConfig(null)
      return
    }
    setLoading(true)
    try {
      const [view, history] = await Promise.all([
        fetchRatingConfig(),
        fetchConfigVersions(),
      ])
      setConfig(view.config)
      setNotes(view.calibration_notes)
      setVersions(history.versions)
    } catch (e) {
      message.error(describe(e))
    } finally {
      setLoading(false)
    }
  }, [available, message])

  useEffect(() => {
    void load()
  }, [load])

  const weightTotal = config
    ? config.weights.academic +
      config.weights.position +
      config.weights.activity +
      config.weights.award
    : 0
  const weightOff = Math.abs(weightTotal - 1) > 1e-6

  const patch = (part: Partial<RatingConfig>) => {
    if (!config) return
    setConfig({ ...config, ...part })
  }

  const patchWeight = (key: keyof RatingWeights, value: number | null) => {
    if (!config) return
    patch({ weights: { ...config.weights, [key]: value ?? 0 } })
  }

  const save = async () => {
    if (!config) return
    setSaving(true)
    try {
      const res = await saveRatingConfig({
        weights: config.weights,
        position_scores: config.position_scores,
        award_scores: config.award_scores,
        activity_points_per: config.activity_points_per,
        activity_cap: config.activity_cap,
        verified_only: config.verified_only,
      })
      setConfig(res.config)
      setNotes(res.calibration_notes)
      message.success(`已存成新的一版（${res.saved.version}），旧版一个字节没动`)
      void load()
    } catch (e) {
      message.error(describe(e))
    } finally {
      setSaving(false)
    }
  }

  if (!available) {
    return <Empty description="评级后端不可用，配置看不了" />
  }

  return (
    <Space direction="vertical" size={16} style={{ display: 'flex' }}>
      {notes.length > 0 && (
        <Alert
          type="warning"
          showIcon
          message="这套赋分与权重会产生这些效果，请校方核对"
          description={
            <ul style={{ margin: 0, paddingLeft: 18 }}>
              {notes.map((n) => (
                <li key={n}>{n}</li>
              ))}
            </ul>
          }
        />
      )}

      <Spin spinning={loading}>
        {config && (
          <Space direction="vertical" size={16} style={{ display: 'flex' }}>
            <Card size="small" title={`四维权重（当前版本 ${config.version}）`}>
              <Row gutter={16}>
                {(Object.keys(config.weights) as (keyof RatingWeights)[]).map((key) => (
                  <Col xs={12} md={6} key={key}>
                    <Typography.Text type="secondary">{KIND_TEXT[key]}</Typography.Text>
                    <InputNumber
                      style={{ width: '100%', marginTop: 4 }}
                      min={0}
                      max={1}
                      step={0.05}
                      value={config.weights[key]}
                      onChange={(v) => patchWeight(key, v)}
                    />
                  </Col>
                ))}
              </Row>
              <div style={{ marginTop: 8 }}>
                <Typography.Text type={weightOff ? 'danger' : 'secondary'}>
                  合计 {(weightTotal * 100).toFixed(0)}%
                  {weightOff ? '　不是 100%——四项之和必须正好是 1.0，保存会被后端挡回来' : ''}
                </Typography.Text>
              </div>
            </Card>

            <Card size="small" title="职务赋分（PRD 7.2②）">
              <Row gutter={16}>
                {(Object.keys(POSITION_TEXT) as PositionLevel[]).map((k) => (
                  <Col xs={12} md={6} key={k}>
                    <Typography.Text type="secondary">{POSITION_TEXT[k]}</Typography.Text>
                    <InputNumber
                      style={{ width: '100%', marginTop: 4 }}
                      min={0}
                      max={100}
                      value={config.position_scores[k]}
                      onChange={(v) =>
                        patch({
                          position_scores: { ...config.position_scores, [k]: v ?? 0 },
                        })
                      }
                    />
                  </Col>
                ))}
              </Row>
            </Card>

            <Card size="small" title="活动与奖励">
              <Row gutter={16}>
                <Col xs={12} md={6}>
                  <Typography.Text type="secondary">每次参与计分</Typography.Text>
                  <InputNumber
                    style={{ width: '100%', marginTop: 4 }}
                    min={0}
                    value={config.activity_points_per}
                    onChange={(v) => patch({ activity_points_per: v ?? 0 })}
                  />
                </Col>
                <Col xs={12} md={6}>
                  <Typography.Text type="secondary">活动封顶</Typography.Text>
                  <InputNumber
                    style={{ width: '100%', marginTop: 4 }}
                    min={0}
                    value={config.activity_cap}
                    onChange={(v) => patch({ activity_cap: v ?? 0 })}
                  />
                </Col>
              </Row>
              <Row gutter={16} style={{ marginTop: 12 }}>
                {(Object.keys(AWARD_TEXT) as AwardLevel[]).map((k) => (
                  <Col xs={12} md={4} key={k}>
                    <Typography.Text type="secondary">{AWARD_TEXT[k]}</Typography.Text>
                    <InputNumber
                      style={{ width: '100%', marginTop: 4 }}
                      min={0}
                      max={100}
                      value={config.award_scores[k]}
                      onChange={(v) =>
                        patch({ award_scores: { ...config.award_scores, [k]: v ?? 0 } })
                      }
                    />
                  </Col>
                ))}
              </Row>
            </Card>

            <Card size="small" title="计分口径">
              <Space direction="vertical" size={8} style={{ display: 'flex' }}>
                <Space>
                  <Switch
                    checked={config.verified_only}
                    onChange={(v) => patch({ verified_only: v })}
                  />
                  <Typography.Text>只采用已核验记录</Typography.Text>
                </Space>
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  关闭时未核验的记录**也计入**（只是会被标出来）。正式对外使用评级前
                  应当打开——导入的批次在确认之后一律是已核验的。
                </Typography.Text>
              </Space>
            </Card>

            <Space>
              <Button type="primary" loading={saving} onClick={save} disabled={weightOff}>
                保存为新的一版
              </Button>
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                保存**不会改掉旧版**：历史申诉指向的是它发起时的那一版，
                改了旧版，「那时候是这么算的」就再也答不出来了。
              </Typography.Text>
            </Space>
          </Space>
        )}
      </Spin>

      <Card size="small" title="配置版本历史">
        <Table
          rowKey="version"
          size="small"
          dataSource={versions}
          pagination={false}
          locale={{ emptyText: <Empty description="还没有版本记录" /> }}
          columns={[
            { title: '版本', dataIndex: 'version', width: 220 },
            {
              title: '生效中',
              width: 90,
              render: (_, v) => (v.is_active ? <Tag color="green">当前</Tag> : '—'),
            },
            {
              title: '创建时间',
              width: 180,
              render: (_, v) => new Date(v.created_at).toLocaleString('zh-CN'),
            },
            {
              title: '创建人',
              width: 120,
              dataIndex: 'created_by',
              render: (v: string | null) => v || '—',
            },
            { title: '备注', dataIndex: 'note', render: (v: string | null) => v || '—' },
            {
              title: '操作',
              width: 90,
              render: (_, v) => (
                <Button size="small" onClick={() => setShowVersion(v.version)}>
                  看这一版
                </Button>
              ),
            },
          ]}
        />
      </Card>

      <VersionModal
        version={showVersion}
        onClose={() => setShowVersion(null)}
      />
    </Space>
  )
}

function VersionModal({
  version,
  onClose,
}: {
  version: string | null
  onClose: () => void
}) {
  const { message } = AntdApp.useApp()
  const [config, setConfig] = useState<RatingConfig | null>(null)
  const [notes, setNotes] = useState<string[]>([])

  useEffect(() => {
    if (!version) {
      setConfig(null)
      return
    }
    let alive = true
    fetchConfigVersion(version)
      .then((res) => {
        if (!alive) return
        setConfig(res.config)
        setNotes(res.calibration_notes)
      })
      .catch((e) => message.error(describe(e)))
    return () => {
      alive = false
    }
  }, [version, message])

  return (
    <Modal
      open={version !== null}
      title={`配置版本 ${version ?? ''}`}
      footer={null}
      width={680}
      onCancel={onClose}
    >
      {config && (
        <Space direction="vertical" size={12} style={{ display: 'flex' }}>
          <Descriptions size="small" column={1} bordered>
            <Descriptions.Item label="权重">
              成绩 {(config.weights.academic * 100).toFixed(0)}%、
              职务 {(config.weights.position * 100).toFixed(0)}%、
              活动 {(config.weights.activity * 100).toFixed(0)}%、
              奖励 {(config.weights.award * 100).toFixed(0)}%
            </Descriptions.Item>
            <Descriptions.Item label="职务赋分">
              {(Object.keys(POSITION_TEXT) as PositionLevel[])
                .map((k) => `${POSITION_TEXT[k]} ${config.position_scores[k] ?? '—'}`)
                .join('，')}
            </Descriptions.Item>
            <Descriptions.Item label="奖励赋分">
              {(Object.keys(AWARD_TEXT) as AwardLevel[])
                .map((k) => `${AWARD_TEXT[k]} ${config.award_scores[k] ?? '—'}`)
                .join('，')}
            </Descriptions.Item>
            <Descriptions.Item label="活动">
              每次 {config.activity_points_per} 分，封顶 {config.activity_cap} 分
            </Descriptions.Item>
            <Descriptions.Item label="计分口径">
              {config.verified_only ? '只算已核验记录' : '全部记录都计入'}
            </Descriptions.Item>
          </Descriptions>
          <Alert
            type="info"
            showIcon
            message="这一版的标定说明"
            description={
              <ul style={{ margin: 0, paddingLeft: 18 }}>
                {notes.map((n) => (
                  <li key={n}>{n}</li>
                ))}
              </ul>
            }
          />
        </Space>
      )}
    </Modal>
  )
}

// ══════════════════════════════════════════════════════════════════════
// 页面
// ══════════════════════════════════════════════════════════════════════

export default function Rating() {
  const { message } = AntdApp.useApp()
  const [status, setStatus] = useState<RatingStatus | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [term, setTerm] = useState<Term>(defaultTerm)
  const [classes, setClasses] = useState<string[]>([])
  /** ★ 名册的**完整**一份，给导入页的「改指到别的学生」用。
   *  它不是列表页的数据源（那一份在 `StudentsTab` 里，带自己的筛选）。 */
  const [roster, setRoster] = useState<StudentProfile[]>([])

  const load = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const info = await fetchRatingStatus()
      setStatus(info)
      if (info.available) {
        const list = await fetchStudents()
        setClasses(list.classes)
        setRoster(list.students)
      } else {
        setClasses([])
        setRoster([])
      }
    } catch (e) {
      setError(describe(e))
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  const available = Boolean(status?.available)

  const reloadRoster = useCallback(async () => {
    try {
      const list = await fetchStudents()
      setClasses(list.classes)
      setRoster(list.students)
    } catch (e) {
      message.error(describe(e))
    }
  }, [message])

  if (loading && !status) {
    return (
      <Card>
        <Spin tip="正在读取评级状态…">
          <div style={{ height: 120 }} />
        </Spin>
      </Card>
    )
  }

  return (
    <Space direction="vertical" size={16} style={{ display: 'flex' }}>
      {error && <Alert type="error" showIcon message="读取评级状态失败" description={error} />}

      {status && !available && (
        <Alert
          type="error"
          showIcon
          message="学生评级在这台设备上不可用"
          description={
            <>
              <div>{status.reason}</div>
              <div style={{ marginTop: 4 }}>
                下面的列表还能打开，但会是空的；新增、导入、申诉都用不了。
                这不是「还没有数据」，是后端没起来。
              </div>
            </>
          }
        />
      )}

      <Card size="small">
        <Row gutter={16} align="middle">
          <Col flex="auto">
            <TermPicker value={term} onChange={setTerm} />
          </Col>
          <Col>
            <Space size={16}>
              <Statistic title="名册人数" value={status?.stats.students ?? 0} />
              <Statistic title="导入批次" value={status?.stats.imports ?? 0} />
              <Statistic
                title="冻结中的申诉"
                value={status?.stats.appeals_open ?? 0}
                valueStyle={
                  status && status.stats.appeals_open > 0 ? { color: '#cf1322' } : undefined
                }
              />
              <Button icon={<ReloadOutlined />} onClick={load}>
                刷新
              </Button>
            </Space>
          </Col>
        </Row>
      </Card>

      <Tabs
        items={[
          {
            key: 'overview',
            label: '评级总览',
            children: (
              <OverviewTab term={term} available={available} classes={classes} />
            ),
          },
          {
            key: 'students',
            label: '学生与记录',
            children: (
              <StudentsTab
                term={term}
                available={available}
                classes={classes}
                onRosterChanged={reloadRoster}
              />
            ),
          },
          {
            key: 'imports',
            label: '导入',
            children: (
              <ImportTab
                term={term}
                available={available}
                status={status}
                students={roster}
                onRosterChanged={reloadRoster}
              />
            ),
          },
          {
            key: 'appeals',
            label: '申诉',
            children: <AppealTab available={available} />,
          },
          {
            key: 'config',
            label: '配置',
            children: <ConfigTab available={available} />,
          },
        ]}
      />
    </Space>
  )
}
