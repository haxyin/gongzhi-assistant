"""工智助手 · 教师 Web 控制台。

跑在盒子上，与 `contracts` 同源部署（见 `实施计划-v3.md` §2c）。

- `backend/` FastAPI 应用，同时提供 API 与前端静态文件
- `frontend/` React + Ant Design，构建产物由后端 serve

**为什么它在「地基」而不是「打磨」层**：教案、批改、评级三个模块最后都要通过它呈现。
没有它，做什么都看不见。
"""
