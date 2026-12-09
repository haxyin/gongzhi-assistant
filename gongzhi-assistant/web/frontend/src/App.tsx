import {
  AppstoreOutlined,
  BookOutlined,
  DatabaseOutlined,
  FileTextOutlined,
  TeamOutlined,
  ThunderboltOutlined,
} from '@ant-design/icons'
import { App as AntdApp, Layout, Menu, Typography } from 'antd'
import { useState } from 'react'
import {
  BrowserRouter,
  Navigate,
  Route,
  Routes,
  useLocation,
  useNavigate,
} from 'react-router-dom'

import TaskQueuePanel from './TaskQueuePanel'
import Knowledge from './pages/Knowledge'
import Lesson from './pages/Lesson'
import Overview from './pages/Overview'
import Placeholder from './pages/Placeholder'
import Quiz from './pages/Quiz'
import Rating from './pages/Rating'

const { Header, Sider, Content } = Layout

const NAV = [
  { key: '/', icon: <AppstoreOutlined />, label: '概览' },
  { key: '/knowledge', icon: <DatabaseOutlined />, label: '知识库' },
  { key: '/lesson', icon: <FileTextOutlined />, label: '课前教案' },
  { key: '/grading', icon: <BookOutlined />, label: '作业批改' },
  { key: '/rating', icon: <TeamOutlined />, label: '学生评级' },
  { key: '/quiz', icon: <ThunderboltOutlined />, label: '课中问答' },
]

function Shell() {
  const navigate = useNavigate()
  const { pathname } = useLocation()

  // ★ 侧边栏折叠与否。任务队列面板在折叠态只剩一个计数徽标，
  //   所以它必须知道这个状态（`breakpoint="lg"` 会在窄屏自动折起来，
  //   那种情况下 `onCollapse` 也会被调到）。
  const [collapsed, setCollapsed] = useState(false)

  // 挂起模块不放进侧边导航——**老师看到的就是能用的东西**，
  // 未开工的模块只在概览页里以「状态」形式如实列出。
  const selected = NAV.some((n) => n.key === pathname) ? pathname : '/'

  return (
    <Layout style={{ minHeight: '100vh' }}>
      <Sider
        theme="light"
        width={208}
        breakpoint="lg"
        collapsedWidth={64}
        onCollapse={setCollapsed}
        style={{
          // ★★ 把侧栏钉在**视口**上，别让它跟着整页长高。
          //
          //   外面那个 `Layout` 只有 `minHeight: '100vh'`（不是 `height`），
          //   所以内容一长它就跟着长——`Sider` 是它的 flex 子项、默认
          //   `align-items: stretch`，于是也被拉到和整页一样高。
          //   后果是把面板顶到几千像素以下：想看任务得先滚到页面最底，
          //   而滚到底时菜单已经滚上去了，左侧就是**一片空白**。
          //
          //   `position: sticky` + `height: 100vh` 之后，
          //   侧栏固定在视口里，滚动只发生在右边内容区。
          position: 'sticky',
          top: 0,
          height: '100vh',
        }}
      >
        {/* 竖排 flex：导航占满中间，任务队列面板**贴底**。
            没有它的话，面板会紧跟在菜单最后一项下面浮在半空。
            ★ 这里的 `100%` 现在等于 `100vh`（Sider 已经钉住了）——
              这正是「贴底」的底是**屏幕底**而不是「整页底」的原因。 */}
        <div style={{ height: '100%', display: 'flex', flexDirection: 'column' }}>
          <div
            style={{
              height: 56,
              // 标题栏不参与压缩：不加这条，窄屏时它会被菜单和面板挤扁
              flexShrink: 0,
              display: 'flex',
              alignItems: 'center',
              paddingLeft: 20,
              fontWeight: 600,
              fontSize: 16,
              letterSpacing: 1,
              whiteSpace: 'nowrap',
              overflow: 'hidden',
            }}
          >
            工智助手
          </div>
          <Menu
            mode="inline"
            selectedKeys={[selected]}
            items={NAV}
            onClick={(e) => navigate(e.key)}
            style={{ flex: 1, overflowY: 'auto', borderInlineEnd: 'none' }}
          />
          {/* 在 `<Routes>` 之外 —— 所以整个应用**只有一个轮询器**，
              切路由不会让它重挂、也不会多出第二个。 */}
          <TaskQueuePanel collapsed={collapsed} />
        </div>
      </Sider>

      <Layout>
        <Header
          style={{
            background: '#fff',
            borderBottom: '1px solid #f0f0f0',
            paddingInline: 24,
          }}
        >
          <Typography.Text type="secondary">高校教师 AI 助教</Typography.Text>
        </Header>

        <Content style={{ padding: 24, background: '#f5f5f5' }}>
          <Routes>
            <Route path="/" element={<Overview />} />
            <Route path="/knowledge" element={<Knowledge />} />
            <Route path="/lesson" element={<Lesson />} />
            <Route
              path="/grading"
              element={
                <Placeholder
                  title="作业批改"
                  desc="收作业、切题、识别、按评分标准给建议分，最终分由教师确认。"
                  stage="建设中"
                />
              }
            />
            <Route path="/rating" element={<Rating />} />
            <Route path="/quiz" element={<Quiz />} />
            <Route path="*" element={<Navigate to="/" replace />} />
          </Routes>
        </Content>
      </Layout>
    </Layout>
  )
}

export default function App() {
  return (
    <BrowserRouter>
      {/* antd 的 <App> 只做一件事：给 `message` / `modal` 提供 context。
          少了它，`AntdApp.useApp()` 拿到的静态方法不认主题，控制台会一直警告。 */}
      <AntdApp>
        <Shell />
      </AntdApp>
    </BrowserRouter>
  )
}
