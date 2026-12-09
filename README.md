# 工智助手

面向高校教师的 AI 教学助手。教师在 Web 工作台管理课程、资料和课堂活动，学生可通过飞书助教参与课堂作答。工作台使用 FastAPI、React 和 SQLite，在教学边缘设备上运行。

| 模块 | 当前实现 |
| --- | --- |
| 知识库 | 导入课程资料、文本抽取、向量检索和带来源引用的答疑 |
| 课前备课 | 生成课程规划与逐周教案，支持编辑、目标覆盖检查及 Markdown、Word、PowerPoint 导出 |
| 课堂互动 | 教师发题、学生私聊作答、身份绑定、规则判分和班级统计 |
| 学情管理 | 导入学生与成绩记录、计算综合评级、追溯分项和处理申诉 |
| 作业批改 | 保留页面占位和数据契约，批改流程待实现 |

## 本地运行

需要 Python 3.10 或更新版本，建议使用 Node.js 22。以下命令在仓库根目录执行，使用 PowerShell。

```powershell
Set-Location gongzhi-assistant
python -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -e ".[dev]"
& .\.venv\Scripts\python.exe -m pytest -q

Push-Location web/frontend
npm ci
npm run build
Pop-Location

& .\.venv\Scripts\python.exe -m uvicorn web.backend.app:app --host 127.0.0.1 --port 8000
```

启动后打开 `http://127.0.0.1:8000`。课堂互动和学生评级使用本地数据库。知识库和教案的完整流程需要边缘推理依赖、模型权重、文档解析工具和 OpenClaw 网关。

## 代码与部署

- [工作台源码与测试](gongzhi-assistant/) 包含数据契约、边缘服务、前后端和测试。
- [飞书助教配置](box-agents/jiaoxuezhushou003/) 包含工作区配置和技能。部署时设置 `BOX_HOST` 和 `BOX_PASS`，可通过本地 `workbench.url` 指定教师工作台入口，缺省按 `BOX_HOST` 推导。
- [工程与部署说明](gongzhi-assistant/README.md) 记录模型配置、盒子部署及端到端验证方式。

工作台 API 按可信教学局域网设计。本地预览绑定回环地址。
