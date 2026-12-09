import { Card, Empty, Tag, Typography } from 'antd'

interface Props {
  title: string
  desc: string
  stage: string
}

/**
 * 未开工模块的占位页。
 *
 * 不装作能用——**如实说明还没做**，比给个点不动的假界面强。
 */
export default function Placeholder({ title, desc, stage }: Props) {
  return (
    <Card>
      <Typography.Title level={4} style={{ marginTop: 0 }}>
        {title} <Tag color="default">{stage}</Tag>
      </Typography.Title>
      <Typography.Paragraph type="secondary">{desc}</Typography.Paragraph>
      <Empty description="尚未开始" image={Empty.PRESENTED_IMAGE_SIMPLE} />
    </Card>
  )
}
