/**
 * 课中问答 —— 出题 / 答题情况 / 绑定确认。
 *
 * ## ★★ 这个页面存在的**唯一理由**：逐人明细不能走飞书
 *
 * 老师能在飞书里问「答题情况怎么样」，机器人会回聚合数字（名册 N 人、
 * 已参与 M 人）。但**逐人明细回不了**——那是「姓名 + 对错」，
 * 属个体学生数据，一发进飞书聊天就经过**厂商云 LLM** 了。
 *
 * ⟹ 所以逐人明细**只能在这个页面上看**。这不是"锦上添花的 UI"，
 *    是那条红线的落点。
 *
 * ## ★ 三态：`is_correct` 有**三个**值
 *
 * `true` / `false` / **`null`**。`null` 是「**没判**」——学生没说清楚，
 * 或者他的绑定还没被确认。**它和 `false`（答错）必须分开展示**：
 * 算成答错的话，老师会以为「这个知识点学生没掌握」，而实际上
 * **只是学生没说清楚**，两件事的处置完全相反。
 *
 * ⟹ 源码里**不许**出现 `a.is_correct ? '对' : '错'` 这类写法。
 *    同一条纪律在 `Rating.tsx` 那边是「零样本不是 0 分」。
 *
 * ## ⚠️ 老师身份：这个页面**不知道你是谁**
 *
 * 助教侧没有登录（平台的手机号登录在外面，见 M2 的决策）。
 * 而出题要带 `teacher_open_id`。所以这里：**列出已确认的老师让你选**，
 * 只有一个时自动选中。选中的值记在 `localStorage`。
 *
 * 单老师部署下这一下几乎无感；多老师时它是个**显式的选择**，
 * 而不是"静默用第一个"——后者会让老师出的题记在别人名下。
 */
import { useCallback, useEffect, useMemo, useState } from 'react'
import { PlusOutlined, ReloadOutlined } from '@ant-design/icons'
import {
  Alert,
  App as AntdApp,
  Button,
  Card,
  Col,
  Empty,
  Form,
  Input,
  Modal,
  Popconfirm,
  Row,
  Select,
  Space,
  Spin,
  Statistic,
  Table,
  Tabs,
  Tag,
  Typography,
} from 'antd'
import type { ColumnsType } from 'antd/es/table'

import {
  askQuiz,
  closeQuiz,
  confirmQuizBinding,
  deleteQuizBinding,
  getQuizStats,
  getQuizStatus,
  listQuizAnswers,
  listQuizBindings,
  listQuizSessions,
  type QuizActiveQuiz,
  type QuizAnswerView,
  type QuizBinding,
  type QuizDashboard,
  type QuizStatus,
} from '../api'

const TEACHER_KEY = 'quiz.teacherOpenId'

/** ★ 三态 → 标签。**`null` 单独一档**，见文件头那段注释。 */
function judgementTag(value: boolean | null) {
  if (value === true) return <Tag color="success">答对</Tag>
  if (value === false) return <Tag color="error">答错</Tag>
  return <Tag color="default">未判</Tag> // ← 归不了 / 身份没确认。**不是答错**
}

function rateText(value: number | null) {
  // ★ `null` = 一条都没判出来，**不是 0%**。显示成 0% 会骗人。
  if (value === null || value === undefined) return <Typography.Text type="secondary">暂无</Typography.Text>
  return <>{(value * 100).toFixed(0)}%</>
}

export default function Quiz() {
  const { message } = AntdApp.useApp()
  const [status, setStatus] = useState<QuizStatus | null>(null)
  const [sessions, setSessions] = useState<QuizActiveQuiz[]>([])
  const [loading, setLoading] = useState(false)

  // ── 老师身份（见文件头：这个页面不知道你是谁）──
  const [teachers, setTeachers] = useState<QuizBinding[]>([])
  const [teacherOpenId, setTeacherOpenId] = useState<string>(
    () => localStorage.getItem(TEACHER_KEY) ?? '',
  )

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const [st, ss, ts] = await Promise.all([
        getQuizStatus(),
        listQuizSessions(),
        listQuizBindings('teacher', 'confirmed'),
      ])
      setStatus(st)
      setSessions(ss.sessions)
      setTeachers(ts.bindings)
      // ★ 只有一个已确认的老师时自动选上（单老师部署下这一下几乎无感）。
      //   多个时**不自动选**——那会让老师出的题记在别人名下。
      if (!teacherOpenId && ts.bindings.length === 1) {
        setTeacherOpenId(ts.bindings[0].open_id)
        localStorage.setItem(TEACHER_KEY, ts.bindings[0].open_id)
      }
    } catch (e) {
      message.error(String(e))
    } finally {
      setLoading(false)
    }
  }, [message, teacherOpenId])

  useEffect(() => { void load() }, [load])

  // ★★ 老师要能**选**在看哪一道题。
  //
  // 第一版写的是 `sessions[0]`（取最新的那道），而**一个班同时最多一道活跃题、
  // 不同班可以各有一道**。于是出现过一个真事故：老师给小号确认完绑定，
  // 看「答题情况」里什么都没有 —— 因为页面显示的是**另一个班**的那道题，
  // 而小号答的是这一道。**两边都没报错，只是各看各的。**
  const [selectedId, setSelectedId] = useState<string>('')
  const selected = useMemo(
    () => sessions.find((s) => s.quiz_id === selectedId) ?? sessions[0] ?? null,
    [sessions, selectedId],
  )
  // ★ 还有几道**别的班**的题开着。用 `closed_at === null` 判——
  //   不要拿"是不是 sessions[0]"或时间戳去猜。
  const otherOpen = sessions.filter(
    (s) => s.quiz_id !== selected?.quiz_id && s.closed_at === null,
  ).length

  if (status && !status.available) {
    return (
      <Alert
        type="warning"
        showIcon
        message="课中问答后端不可用"
        description={status.reason || '数据目录不可写，或 edge/ 没部署。'}
      />
    )
  }

  return (
    <Spin spinning={loading}>
      <Space direction="vertical" size="middle" style={{ width: '100%' }}>
        <TeacherPicker
          teachers={teachers}
          value={teacherOpenId}
          onChange={(v) => { setTeacherOpenId(v); localStorage.setItem(TEACHER_KEY, v) }}
        />

        {sessions.length > 1 && (
          <Card size="small">
            <Space wrap>
              <Typography.Text type="secondary">在看哪一道题：</Typography.Text>
              <Select
                style={{ minWidth: 420 }}
                value={selected?.quiz_id}
                onChange={setSelectedId}
                options={sessions.map((s) => ({
                  value: s.quiz_id,
                  label: `${s.class_name} · ${s.question.stem.slice(0, 18)}`
                    + (s.closed_at ? '（已关闭）' : '（进行中）'),
                }))}
              />
              {otherOpen > 0 && (
                <Typography.Text type="warning">
                  ⚠️ 还有 {otherOpen} 道**别的班**的题也开着 —— 别看成那一道
                </Typography.Text>
              )}
            </Space>
          </Card>
        )}

        <Tabs
          items={[
            {
              key: 'active',
              label: '当前题目',
              children: (
                <ActiveTab
                  teacherOpenId={teacherOpenId}
                  active={selected}
                  status={status}
                  onChanged={load}
                />
              ),
            },
            {
              key: 'stats',
              label: '答题情况',
              children: <StatsTab active={selected} />,
            },
            {
              key: 'bindings',
              label: '绑定确认',
              children: <BindingsTab teacherOpenId={teacherOpenId} onChanged={load} />,
            },
          ]}
        />
      </Space>
    </Spin>
  )
}

// ---------------------------------------------------------------------------
// 老师身份
// ---------------------------------------------------------------------------

function TeacherPicker(props: {
  teachers: QuizBinding[]
  value: string
  onChange: (v: string) => void
}) {
  if (props.teachers.length === 0) {
    return (
      <Alert
        type="info"
        showIcon
        message="还没有已确认的老师"
        description="老师身份要在飞书里绑定、由管理员确认之后才能出题。"
      />
    )
  }
  return (
    <Card size="small">
      <Space>
        <Typography.Text type="secondary">以哪位老师的身份出题：</Typography.Text>
        <Select
          style={{ minWidth: 260 }}
          value={props.value || undefined}
          placeholder="选一位老师"
          onChange={props.onChange}
          options={props.teachers.map((t) => ({
            value: t.open_id,
            label: `${t.subject_name || t.subject_id}（${t.open_id.slice(0, 12)}…）`,
          }))}
        />
      </Space>
    </Card>
  )
}

// ---------------------------------------------------------------------------
// 当前题目 + 出题
// ---------------------------------------------------------------------------

function ActiveTab(props: {
  teacherOpenId: string
  active: QuizActiveQuiz | null
  status: QuizStatus | null
  onChanged: () => void
}) {
  const { message } = AntdApp.useApp()
  const [open, setOpen] = useState(false)
  const [busy, setBusy] = useState(false)

  return (
    <Space direction="vertical" size="middle" style={{ width: '100%' }}>
      {props.active ? (
        <Card
          title={`当前题目 · ${props.active.class_name}`}
          extra={
            <Popconfirm
              title="关掉这道题？"
              description="关掉之后学生再发答案会收到「现在没有题目」。"
              onConfirm={async () => {
                await closeQuiz(props.active!.quiz_id)
                message.success('已关闭')
                props.onChanged()
              }}
            >
              <Button danger size="small">关闭</Button>
            </Popconfirm>
          }
        >
          <Typography.Title level={5}>{props.active.question.stem}</Typography.Title>
          <Space direction="vertical" size={2}>
            {props.active.question.options.map((opt, i) => (
              <Typography.Text key={i}>
                {String.fromCharCode(65 + i)}. {opt}
              </Typography.Text>
            ))}
          </Space>
          <Alert
            style={{ marginTop: 12 }}
            type="info"
            showIcon
            message="★ 出下一题会**自动顶掉**这一道"
            description="学生手上还是旧题的话，他们会答到旧题上——所以换题之后要在班上喊一声。"
          />
        </Card>
      ) : (
        <Empty description="现在没有活跃题目" />
      )}

      <Button type="primary" icon={<PlusOutlined />} onClick={() => setOpen(true)}>
        出题
      </Button>

      <AskModal
        open={open}
        teacherOpenId={props.teacherOpenId}
        maxOptions={props.status?.max_options ?? 8}
        busy={busy}
        onCancel={() => setOpen(false)}
        onSubmit={async (values) => {
          setBusy(true)
          try {
            await askQuiz({
              teacher_open_id: props.teacherOpenId,
              class_name: values.class_name,
              stem: values.stem,
              kind: values.kind,
              options: values.options ?? [],
              answer_key: values.answer_key ?? null,
            })
            message.success('出题成功')
            setOpen(false)
            props.onChanged()
          } catch (e) {
            message.error(String(e))
          } finally {
            setBusy(false)
          }
        }}
      />
    </Space>
  )
}

function AskModal(props: {
  open: boolean
  teacherOpenId: string
  maxOptions: number
  busy: boolean
  onCancel: () => void
  onSubmit: (v: {
    class_name: string
    stem: string
    kind: string
    options: string[]
    answer_key: string | null
  }) => void
}) {
  const [form] = Form.useForm()
  const kind = Form.useWatch('kind', form) ?? 'single_choice'

  return (
    <Modal
      open={props.open}
      title="出一道随堂题"
      okText="发出去"
      confirmLoading={props.busy}
      onCancel={props.onCancel}
      onOk={() => form.submit()}
      width={640}
    >
      <Form
        form={form}
        layout="vertical"
        initialValues={{ kind: 'single_choice' }}
        onFinish={props.onSubmit}
      >
        <Form.Item label="班级" name="class_name" rules={[{ required: true }]}>
          <Input placeholder="如 计算机科学与技术2301班" />
        </Form.Item>
        <Form.Item label="题型" name="kind" rules={[{ required: true }]}>
          <Select
            options={[
              { value: 'single_choice', label: '单选' },
              { value: 'multi_choice', label: '多选' },
              { value: 'true_false', label: '判断' },
            ]}
          />
        </Form.Item>
        <Form.Item label="题干" name="stem" rules={[{ required: true }]}>
          <Input.TextArea rows={2} />
        </Form.Item>
        {kind !== 'true_false' && (
          <Form.Item
            label="选项"
            name="options"
            rules={[{ required: true, message: '至少两个选项' }]}
            extra={`最多 ${props.maxOptions} 个`}
          >
            <Select mode="tags" open={false} placeholder="输入一个选项按回车" />
          </Form.Item>
        )}
        <Form.Item
          label="标准答案"
          name="answer_key"
          rules={[{ required: true, message: '客观题必须带答案' }]}
          extra={
            kind === 'true_false'
              ? '填「对」或「错」'
              : '填选项字母，如 B；多选填 AC'
          }
        >
          <Input />
        </Form.Item>
      </Form>
    </Modal>
  )
}

// ---------------------------------------------------------------------------
// 答题情况
// ---------------------------------------------------------------------------

function StatsTab(props: { active: QuizActiveQuiz | null }) {
  const { message } = AntdApp.useApp()
  const [data, setData] = useState<QuizDashboard | null>(null)
  const [answers, setAnswers] = useState<QuizAnswerView[]>([])

  const load = useCallback(async () => {
    if (!props.active) return
    try {
      const [d, a] = await Promise.all([
        getQuizStats(props.active.quiz_id),
        listQuizAnswers(props.active.quiz_id),
      ])
      setData(d)
      setAnswers(a.answers)
    } catch (e) {
      message.error(String(e))
    }
  }, [props.active, message])

  useEffect(() => { void load() }, [load])

  const partColumns = useMemo<ColumnsType<QuizDashboard['by_student'][number]>>(
    () => [
      { title: '学号', dataIndex: 'student_id', width: 160 },
      { title: '作答数', dataIndex: 'answered_count', width: 90 },
      { title: '答对', dataIndex: 'correct_count', width: 80 },
      {
        title: '正确率',
        dataIndex: 'correct_rate',
        width: 100,
        // ★ 一条都没判出来时是「暂无」，不是 0%
        render: (v: number | null) => rateText(v),
      },
    ],
    [],
  )

  // ★★ 逐人明细 —— **这是这个页面存在的理由**：
  //    姓名 + 对错是个体学生数据，飞书那条链（终点是厂商云 LLM）不能带。
  const answerColumns = useMemo<ColumnsType<QuizAnswerView>>(
    () => [
      {
        title: '学生',
        dataIndex: 'student_name',
        width: 140,
        render: (_: unknown, r) =>
          r.student_name || (r.student_id
            ? <Typography.Text code>{r.student_id}</Typography.Text>
            : <Typography.Text type="secondary">（未确认身份）</Typography.Text>),
      },
      { title: '学号', dataIndex: 'student_id', width: 150,
        render: (v: string | null) => v ?? <Typography.Text type="secondary">—</Typography.Text> },
      { title: '学生的原话', dataIndex: 'raw_answer', ellipsis: true },
      {
        title: '归一后',
        dataIndex: 'normalized',
        width: 100,
        render: (v: string | null) => v ?? <Typography.Text type="secondary">—</Typography.Text>,
      },
      {
        title: '判定',
        dataIndex: 'is_correct',
        width: 90,
        // ★ 三态标签 —— `null`（没判）与 `false`（答错）**分开展示**
        render: (v: boolean | null) => judgementTag(v),
      },
    ],
    [],
  )

  if (!props.active) return <Empty description="先出一道题" />
  if (!data) return <Spin />

  const missing = data.total_students - data.responded_students

  return (
    <Space direction="vertical" size="middle" style={{ width: '100%' }}>
      <Row gutter={16}>
        <Col span={8}>
          <Card size="small">
            <Statistic title="名册人数" value={data.total_students} />
          </Card>
        </Col>
        <Col span={8}>
          <Card size="small">
            <Statistic title="已参与" value={data.responded_students} />
          </Card>
        </Col>
        <Col span={8}>
          <Card size="small">
            <Statistic
              title="未参与"
              value={missing}
              valueStyle={missing > 0 ? { color: '#cf1322' } : undefined}
            />
          </Card>
        </Col>
      </Row>

      <Alert
        type="info"
        showIcon
        message="★ 分母是**名册人数**，不是答题人数"
        description="用答题人数当分母的话，正确率永远是「答对 / 答了的人」——全班一半没来，只要来的都答对了，看起来还是 100%。"
      />

      <Card
        title="逐人明细"
        size="small"
        extra={
          <Typography.Text type="secondary">
            含姓名 —— 所以**只在工作台看**，飞书那条链回的是聚合数字
          </Typography.Text>
        }
      >
        {answers.length === 0
          ? <Empty description="还没有人作答" />
          : <Table rowKey="open_id" size="small" pagination={false}
                   columns={answerColumns} dataSource={answers} />}
      </Card>

      <Card title="按人汇总" size="small">
        {data.by_student.length === 0
          ? <Empty description="还没有已确认身份的作答" />
          : <Table rowKey="student_id" size="small" pagination={false}
                   columns={partColumns} dataSource={data.by_student} />}
      </Card>

      <Button icon={<ReloadOutlined />} onClick={() => void load()}>刷新</Button>
    </Space>
  )
}

// ---------------------------------------------------------------------------
// 绑定确认
// ---------------------------------------------------------------------------

function BindingsTab(props: { teacherOpenId: string; onChanged: () => void }) {
  const { message } = AntdApp.useApp()
  const [rows, setRows] = useState<QuizBinding[]>([])
  const [fixing, setFixing] = useState<QuizBinding | null>(null)
  const [newId, setNewId] = useState('')

  const load = useCallback(async () => {
    try {
      const r = await listQuizBindings('student', 'pending')
      setRows(r.bindings)
    } catch (e) {
      message.error(String(e))
    }
  }, [message])

  useEffect(() => { void load() }, [load])

  return (
    <Space direction="vertical" size="middle" style={{ width: '100%' }}>
      <Alert
        type="warning"
        showIcon
        message="学生自报的学号一律**先等确认**"
        description="不确认就直接计分的话，任何一个人一句话就能把分数领到别人头上。确认时如果学号报错了，可以就地改正。"
      />

      {rows.length === 0 ? (
        <Empty description="没有等着确认的学生" />
      ) : (
        <Table
          rowKey="open_id"
          size="small"
          pagination={false}
          dataSource={rows}
          columns={[
            { title: '飞书名', dataIndex: 'subject_name', width: 140,
              render: (v: string | null) => v || <Typography.Text type="secondary">（未提供）</Typography.Text> },
            { title: '报的学号', dataIndex: 'subject_id', width: 160 },
            { title: 'open_id', dataIndex: 'open_id',
              render: (v: string) => <Typography.Text code>{v}</Typography.Text> },
            {
              title: '操作',
              width: 200,
              render: (_, r) => (
                <Space>
                  <Button
                    type="primary" size="small"
                    onClick={async () => {
                      try {
                        const res = await confirmQuizBinding(r.open_id, props.teacherOpenId)
                        message.success(
                          res.backfilled > 0
                            ? `已确认，他之前答过的 ${res.backfilled} 条也归过去了（并补判过）`
                            : '已确认',
                        )
                        void load(); props.onChanged()
                      } catch (e) { message.error(String(e)) }
                    }}
                  >
                    确认
                  </Button>
                  <Button size="small" onClick={() => { setFixing(r); setNewId(r.subject_id) }}>
                    改学号后确认
                  </Button>
                  <Popconfirm
                    title="删掉这条？"
                    description="他之后要重新报一次学号。已有的作答不会动。"
                    onConfirm={async () => {
                      try { await deleteQuizBinding(r.open_id); void load() }
                      catch (e) { message.error(String(e)) }
                    }}
                  >
                    <Button size="small" danger>删除</Button>
                  </Popconfirm>
                </Space>
              ),
            },
          ]}
        />
      )}

      <Modal
        open={fixing !== null}
        title="改正学号后确认"
        okText="确认"
        onCancel={() => setFixing(null)}
        onOk={async () => {
          if (!fixing) return
          try {
            const res = await confirmQuizBinding(fixing.open_id, props.teacherOpenId, newId)
            message.success(`已确认（学号改为 ${newId}）` +
              (res.backfilled > 0 ? `，回填 ${res.backfilled} 条` : ''))
            setFixing(null); void load(); props.onChanged()
          } catch (e) { message.error(String(e)) }
        }}
      >
        <Typography.Paragraph type="secondary">
          学生报的是 <Typography.Text code>{fixing?.subject_id}</Typography.Text>，
          确认时可以就地改正——这正是「待确认」存在的意义，不是走个过场。
        </Typography.Paragraph>
        <Input value={newId} onChange={(e) => setNewId(e.target.value)} placeholder="正确的学号" />
      </Modal>
    </Space>
  )
}
