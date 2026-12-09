import { useCallback, useEffect, useState } from 'react'
import {
  Alert,
  Badge,
  Card,
  Col,
  Descriptions,
  Progress,
  Row,
  Space,
  Spin,
  Statistic,
  Table,
  Tag,
  Typography,
} from 'antd'
import type { ColumnsType } from 'antd/es/table'

import { fetchStatus, humanBytes } from '../api'
import type { BoxStatus, ModuleInfo } from '../api'

/** 轮询间隔。首页要反映现实，但也不能把盒子问垮——15 秒够用。 */
const POLL_MS = 15000

const MODULE_STATUS: Record<
  ModuleInfo['status'],
  { color: string; text: string }
> = {
  ready: { color: 'success', text: '可用' },
  planned: { color: 'processing', text: '建设中' },
  suspended: { color: 'warning', text: '已挂起' },
}

export default function Overview() {
  const [status, setStatus] = useState<BoxStatus | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)

  const load = useCallback(async () => {
    try {
      setStatus(await fetchStatus())
      setError(null)
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    load()
    const t = setInterval(load, POLL_MS)
    return () => clearInterval(t)
  }, [load])

  if (loading && !status) {
    return (
      <Card>
        <Spin tip="正在读取设备状态…">
          <div style={{ height: 120 }} />
        </Spin>
      </Card>
    )
  }

  const gen = status?.generation
  const mem = status?.memory
  const disk = status?.disk

  const columns: ColumnsType<ModuleInfo> = [
    {
      title: '模块',
      dataIndex: 'name',
      width: 140,
      render: (v: string, r) => (
        <Space>
          <Badge status={MODULE_STATUS[r.status].color as never} />
          {v}
        </Space>
      ),
    },
    {
      title: '状态',
      dataIndex: 'status',
      width: 110,
      render: (s: ModuleInfo['status']) => (
        <Tag color={MODULE_STATUS[s].color}>{MODULE_STATUS[s].text}</Tag>
      ),
    },
    { title: '说明', dataIndex: 'note' },
  ]

  return (
    <Space direction="vertical" size={16} style={{ display: 'flex' }}>
      {error && (
        <Alert
          type="error"
          showIcon
          message="读取设备状态失败"
          description={`${error}——如果页面是刚打开的，稍等会自动重试。`}
        />
      )}

      {/* ★ 最重要的一张卡片：老师能不能干活，全看这个 */}
      <Card>
        <Row gutter={24} align="middle">
          <Col flex="auto">
            <Space direction="vertical" size={4}>
              <Space align="center">
                <Typography.Title level={4} style={{ margin: 0 }}>
                  生成能力
                </Typography.Title>
                {gen?.available ? (
                  <Tag color="success">可用</Tag>
                ) : (
                  <Tag color="error">不可用</Tag>
                )}
              </Space>
              <Typography.Text type="secondary">
                {gen?.detail || '正在检测…'}
              </Typography.Text>
            </Space>
          </Col>
          <Col>
            <Statistic
              title="响应延迟"
              value={gen?.latency_ms ?? '—'}
              suffix="ms"
              valueStyle={{
                color: gen?.available ? '#3f8600' : '#cf1322',
              }}
            />
          </Col>
        </Row>

        {gen && !gen.available && (
          <Alert
            style={{ marginTop: 16 }}
            type="warning"
            showIcon
            message="生成类功能当前不可用"
            description="教案生成、作业判分、答疑都要用云端模型。设备离线或网络不通时这些功能无法使用；知识库检索和本地识别不受影响。"
          />
        )}

        {gen && (
          <Descriptions
            size="small"
            column={{ xs: 1, sm: 2 }}
            style={{ marginTop: 16 }}
            items={[
              { key: 'model', label: '模型', children: gen.model },
              {
                key: 'endpoint',
                label: '服务地址',
                children: <Typography.Text code>{gen.endpoint}</Typography.Text>,
              },
            ]}
          />
        )}
      </Card>

      <Row gutter={16}>
        <Col xs={24} md={12}>
          <Card title="内存" size="small">
            {mem?.total ? (
              <>
                <Progress
                  percent={mem.used_pct}
                  status={mem.used_pct && mem.used_pct > 85 ? 'exception' : 'normal'}
                />
                <Typography.Text type="secondary">
                  已用 {humanBytes(mem.used)} / 共 {humanBytes(mem.total)}，
                  可用 {humanBytes(mem.available)}
                </Typography.Text>
              </>
            ) : (
              <Typography.Text type="secondary">
                读不到内存信息（本项在设备上正常，开发机上为空）
              </Typography.Text>
            )}
          </Card>
        </Col>
        <Col xs={24} md={12}>
          <Card title="磁盘" size="small">
            {disk?.total ? (
              <>
                <Progress
                  percent={disk.used_pct}
                  status={disk.used_pct && disk.used_pct > 90 ? 'exception' : 'normal'}
                />
                <Typography.Text type="secondary">
                  已用 {humanBytes(disk.used)} / 共 {humanBytes(disk.total)}，
                  可用 {humanBytes(disk.free)}
                </Typography.Text>
              </>
            ) : (
              <Typography.Text type="secondary">读不到磁盘信息</Typography.Text>
            )}
          </Card>
        </Col>
      </Row>

      <Card title="模块状态" size="small">
        <Table
          rowKey="id"
          size="small"
          pagination={false}
          columns={columns}
          dataSource={status?.modules ?? []}
        />
      </Card>

      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
        设备 {status?.hostname} · 读取于 {status?.time} · 每 {POLL_MS / 1000} 秒自动刷新
      </Typography.Text>
    </Space>
  )
}
