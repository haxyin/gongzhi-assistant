/**
 * 侧边栏底部的「任务队列」面板。
 *
 * ★★ **入库和教案是两条独立的流水线，会同时跑。** `kb-ingest` 和 `lesson-gen`
 *    是两个后台线程，各自认领自己的队列——所以这里渲染成**两条并列的泳道**，
 *    不是一条队。画成一条会在「传了三份 PDF 又点了生成」的时候说假话。
 *    「依次执行」**只在教案泳道内部**是真的（同一门课不排完第 3 周不会碰第 4 周），
 *    所以那句话只写在教案泳道的副标题里。
 *
 * ★ 数据来自**一个**聚合接口 `GET /api/tasks`，不是拉三个接口自己拼。
 *   理由在 `api.ts` 的 `TaskItem` 上和 `contracts/tasks.py` 的模块 docstring 里：
 *   主要是「哪些状态算在飞」只能有一份定义。
 *
 * ★ 没有任务在跑时**整块不渲染**（含折叠态的徽标），这是产品决定：
 *   宁可什么都没有，也不要一个"0 个任务"的常驻块占着侧边栏。
 */

import { useCallback, useEffect, useState } from 'react'
import { HourglassOutlined } from '@ant-design/icons'
import { Badge, Progress, Tooltip } from 'antd'

import { TASKS_CHANGED_EVENT, fetchTasks } from './api'
import type { TaskItem, TaskQueue } from './api'
import { elapsedSeconds, humanSeconds, useTick } from './useTick'

/** 有活在跑时的轮询间隔——和知识库页 / 教案页的 `POLL_MS` 一致。 */
const POLL_ACTIVE_MS = 4000
/** 空闲时的轮询间隔——和概览页的常驻节奏一致。
 *  ★ **不休眠**：面板要能发现别的入口（或另一个标签页）刚排进来的任务。 */
const POLL_IDLE_MS = 15000

const MUTED = 'rgba(0, 0, 0, 0.45)'

function ItemRow({ item }: { item: TaskItem }) {
  const waited = humanSeconds(elapsedSeconds(item.queued_at))
  return (
    <div style={{ marginTop: 6 }}>
      <Tooltip title={`${item.course_name} · ${item.label}`}>
        {/* 侧边栏只有 208px，长文件名必须截断——但截断的那一半要能悬停看到 */}
        <div
          style={{
            fontSize: 12,
            overflow: 'hidden',
            textOverflow: 'ellipsis',
            whiteSpace: 'nowrap',
          }}
        >
          {item.course_name} · {item.label}
        </div>
      </Tooltip>
      <div style={{ fontSize: 11, color: MUTED }}>
        {item.state_cn} · 已经等了 {waited}
      </div>
      {/* ★ **只有 `progress !== null` 才画。**
          入库解析阶段那个 0.5 是哨兵不是进度，后端已经把它滤成 null 了——
          照单全收会把一份走 OCR 的扫描件的进度条**一动不动地钉在 50%**，
          而卡住的进度条比没有进度条更糟。**不要**改成拿 `item.state` 自己判断。 */}
      {item.progress !== null && (
        <Progress
          percent={Math.round(item.progress * 100)}
          size="small"
          status="active"
          showInfo={false}
        />
      )}
    </div>
  )
}

function Lane({ title, caption, items }: {
  title: string
  caption: string
  items: TaskItem[]
}) {
  if (items.length === 0) return null
  return (
    <section style={{ marginTop: 10 }}>
      <div style={{ fontSize: 12, fontWeight: 600 }}>{title}</div>
      <div style={{ fontSize: 11, color: MUTED }}>{caption}</div>
      {items.map((item) => (
        <ItemRow key={item.task_id} item={item} />
      ))}
    </section>
  )
}

export default function TaskQueuePanel({ collapsed }: { collapsed: boolean }) {
  const [queue, setQueue] = useState<TaskQueue | null>(null)

  // ★ 依赖只能是一个**布尔**，不能是整个 `queue` 对象——否则每次轮询回来
  //   都会重建定时器，间隔被无限推迟（同 `Lesson.tsx` 那条注释的教训）。
  const active = (queue?.total ?? 0) > 0
  useTick(active)

  const load = useCallback(async () => {
    try {
      setQueue(await fetchTasks())
    } catch {
      // ★ 连不上就把整块收起来，**不留着上一次的「正在跑」**：
      //   后端都没了，我们并不知道那些任务还在不在——继续显示就是在声称
      //   一件我们不知道的事。收起最多让老师少看见一个块。
      setQueue(null)
    }
  }, [])

  useEffect(() => {
    void load()
    const timer = setInterval(() => void load(), active ? POLL_ACTIVE_MS : POLL_IDLE_MS)
    return () => clearInterval(timer)
  }, [active, load])

  // ★ 写操作完成后敲门（见 `api.ts` 的 `TASKS_CHANGED_EVENT`）。
  //   老师点完「生成」，本站的横幅 4 秒内就刷新了，而侧边栏最多要等 15 秒——
  //   那段「我到底点上没有」的焦虑正是这个面板要治的病。
  useEffect(() => {
    const knock = () => void load()
    window.addEventListener(TASKS_CHANGED_EVENT, knock)
    return () => window.removeEventListener(TASKS_CHANGED_EVENT, knock)
  }, [load])

  // ★ **唯一的显隐判据。** 没有任务在跑就什么都不渲染——
  //   折叠态的徽标也一起不渲染（一个「0」挂在那儿只会让人以为坏了）。
  if (!queue || queue.total === 0) return null

  if (collapsed) {
    return (
      <Tooltip
        title={`任务：入库 ${queue.ingest.length} · 教案 ${queue.lesson.length}`}
        placement="right"
      >
        <div style={{ padding: '12px 0', textAlign: 'center' }}>
          <Badge count={queue.total} size="small">
            <HourglassOutlined style={{ fontSize: 16, color: '#1677ff' }} />
          </Badge>
        </div>
      </Tooltip>
    )
  }

  return (
    <div
      style={{
        borderTop: '1px solid #f0f0f0',
        padding: '10px 12px 12px',
        maxHeight: '45vh',
        overflowY: 'auto',
      }}
    >
      <div style={{ fontSize: 12, fontWeight: 600 }}>任务队列</div>
      {/* ★ 这句是**反误读**的：不写它，两条泳道叠在一起看起来就是一条队。 */}
      <div style={{ fontSize: 11, color: MUTED }}>两条流水线各自独立，会同时跑</div>

      <Lane title="资料入库" caption="一次一份，按上传先后" items={queue.ingest} />
      <Lane title="教案生成" caption="一门课里依次一周接一周" items={queue.lesson} />
    </div>
  )
}
