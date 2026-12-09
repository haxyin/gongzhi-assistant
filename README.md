# 工智助手 · 高校 AI 教学助理

面向高校教师的边缘部署项目。教师在 Web 工作台管理课程资料、备课、组织随堂练习和查看学情，学生从飞书私聊入口作答。

**技术栈** · Python / FastAPI / Pydantic / React / TypeScript / Ant Design / SQLite / OpenClaw / 飞书

## 实际部署与模型链路

项目当时部署在 **浪潮云洲智能体盒子（iWSA0201）** 上。盒子运行教师工作台的前后端、SQLite 数据库和 OpenClaw 网关。课程资料在盒子上完成文本解析、OCR、向量化和检索。 [盒子部署说明](gongzhi-assistant/README.md#部署)

知识库答疑、课程规划和教案生成由 FastAPI 后端发起。后端检索课程资料，并按模块策略对送入模型的文本进行脱敏。生成请求发送到**盒子上的 OpenClaw 网关**，由网关转发给配置的云端模型服务。 [网关客户端](gongzhi-assistant/edge/llm.py)

## Windows 本地演示与截图

下面的截图是在 Windows 上启动项目的 React 工作台和 FastAPI 后端后拍摄的。演示使用临时 SQLite 数据库，课程资料、账号和成绩均为虚构。

- **知识库与教案**使用测试向量和预设的模型回复，展示资料入库、引用与教案编辑流程。演示未连接智能体盒子或云端模型。
- **课堂互动与评级**通过本地 API 模拟飞书学生绑定和作答消息。答案归一化、判分、统计和评级分项由项目代码执行。

**课堂作答统计** · 教师能看到班级参与情况、学生原始作答、归一化答案和判定结果。

![课堂作答统计，展示参与人数、逐人作答与判分](docs/screenshots/quiz.png)

<details>
<summary>知识库答疑与资料引用</summary>

![知识库资料列表及带来源引用的答疑](docs/screenshots/knowledge.png)

</details>

<details>
<summary>逐周教案编辑与导出</summary>

![第 2 周教案编辑，展示知识点、教学活动和 PowerPoint、Word 导出入口](docs/screenshots/lesson.png)

</details>

<details>
<summary>学生评级与分项解释</summary>

![学生综合评级明细，展示四个维度的分数、权重与贡献](docs/screenshots/rating.png)

</details>

## 我实现的核心功能

| 功能 | 实现细节 |
| --- | --- |
| **课程知识库与 RAG 答疑** | 实现资料导入、文本解析、切块、向量检索和引用定位。本地完成 OCR 与向量化，传给模型的文本先脱敏，答疑支持在资料不足时拒答。 [入库与检索](gongzhi-assistant/edge/ingest.py) |
| **课程规划与逐周教案** | 用异步任务生成课程计划和周教案，检查教学目标与考核的对齐情况。保存生成稿和教师编辑稿，支持 Markdown、Word 和 PowerPoint 导出。 [教案服务](gongzhi-assistant/edge/lesson.py) · [导出](gongzhi-assistant/edge/export.py) |
| **飞书课堂互动** | 将出题、私聊作答和统计封装成 OpenClaw 技能。消息按飞书消息 ID 去重，学生身份确认后可为之前的作答补判。SQLite 约束确保每班同时只有一道进行中的题。 [作答服务](gongzhi-assistant/edge/quiz.py) · [助教技能](box-agents/jiaoxuezhushou003/skills/) |
| **可解释的学生评级** | 实现名册与成绩导入、行级匹配复核和四维加权评级。教师可追溯每项得分及配置版本，发起申诉时冻结评级快照。 [评级服务](gongzhi-assistant/edge/rating.py) |

教师工作台通过服务接口声明各模块能力。知识库或模型服务不可用时，课堂作答和学生评级仍可使用本地数据库独立运行。作业批改目前保留页面与数据契约。 [服务接口](gongzhi-assistant/interfaces/) · [测试](gongzhi-assistant/tests/)

## 本地启动

需要 Python 3.10 或更新版本及 Node.js 22。以下命令从仓库根目录在 PowerShell 执行。

```powershell
Set-Location gongzhi-assistant
python -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -e ".[dev]"

Push-Location web/frontend
npm ci
npm run build
Pop-Location

& .\.venv\Scripts\python.exe -m uvicorn web.backend.app:app --host 127.0.0.1 --port 8000
```

启动后打开 `http://127.0.0.1:8000`。以上命令启动默认工作台，截图用的演示数据和测试替身由截图过程临时注入。接入知识库和教案的完整功能需要配置边缘推理依赖、模型权重、文档解析工具和 OpenClaw 网关。 [部署与验证说明](gongzhi-assistant/README.md)

在 `gongzhi-assistant` 目录执行 `& .\.venv\Scripts\python.exe -m pytest -q` 可运行测试。
