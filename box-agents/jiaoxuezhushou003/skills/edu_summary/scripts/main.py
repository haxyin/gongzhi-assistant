#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""助教·聚合速览 —— 在盒子上算完，只把**计数**回给模型。

★ 纪律（PIPL / 数据出境）：
  只输出计数与课程名。绝不输出姓名、学号、个体成绩、个体评级。
  ★ 也不输出导入批次的**文件名** —— 老师完全可能把学生名字写进文件名
    （实测：`1-名册-计算机2301.csv` 里是班级名，但换个人就可能写成姓名）。
  本脚本只读 /status 这类聚合端点，**不碰** /api/rating/students、
  /api/rating/ratings 这些个体端点。

★ Python 3.10 兼容（盒子是 3.10、开发机是 3.12 —— 别用 3.11+ 才有的名字）。
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request

BASE = (os.environ.get("EDU_API_BASE") or "http://127.0.0.1:8000").rstrip("/")
TIMEOUT = 6.0

# 导入批次里「还没办完」的状态（契约 ImportState）
PENDING_STATES = {"staged", "reviewing"}


def workbench_url() -> str:
    """工作台入口。

    优先级：环境变量 > workspace 根的 `workbench.url` 文件 > 空。
    ★ 同一个文件在 push 时也会被写进 AGENTS.md —— 那边才是「每条会话都带着指引」
      的主力（AGENTS.md 每次会话都进模型上下文，技能不跑就没有输出）。
    """
    env = (os.environ.get("EDU_WORKBENCH_URL") or "").strip()
    if env:
        return env.rstrip("/")
    try:
        # __file__ = <WS>/skills/edu_summary/scripts/main.py  → 上溯四层到 <WS>
        root = os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        )
        with open(os.path.join(root, "workbench.url"), encoding="utf-8") as handle:
            return handle.read().strip().rstrip("/")
    except Exception:
        return ""

FALLBACK = "助教服务当前不可用，拿不到数据。请稍后再试，或到工作台查看。\n"


def emit(text: str) -> None:
    """UTF-8 安全输出。

    ★ 这个函数是从探针那轮学来的：盒子上的 locale 若是 C/POSIX，
      Python 会退回 ASCII，中文一写就抛 UnicodeEncodeError，
      表现为「技能静默不返回任何东西」——最难诊断的失败。
    """
    data = text.encode("utf-8", "replace")
    buf = getattr(sys.stdout, "buffer", None)
    if buf is not None:
        buf.write(data)
        buf.flush()
    else:
        sys.stdout.write(data.decode("utf-8", "replace"))
        sys.stdout.flush()


def get(path: str):
    """GET 一个聚合端点。失败一律返回 None —— 单项失败不该让整份报告消失。"""
    try:
        req = urllib.request.Request(BASE + path, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:
        return None


def main() -> None:
    lines = []
    reachable = False

    kb = get("/api/kb/status")
    if kb and kb.get("available"):
        reachable = True
        s = kb.get("stats") or {}
        lines.append(
            "知识库：{c} 门课，{d} 份文档，{k} 个知识块（就绪 {r}）".format(
                c=s.get("course_count", 0),
                d=s.get("doc_count", 0),
                k=s.get("chunk_count", 0),
                r=s.get("ready_count", 0),
            )
        )

    rating = get("/api/rating/status")
    if rating and rating.get("available"):
        reachable = True
        s = rating.get("stats") or {}
        lines.append(
            "学生库：{n} 名学生，{i} 个导入批次".format(
                n=s.get("students", 0), i=s.get("imports", 0)
            )
        )
        lines.append("待裁决申诉：{a} 条".format(a=s.get("appeals_open", 0)))

    imports = get("/api/rating/imports")
    if imports is not None:
        reachable = True
        # ★ 只数个数，不回传 filename / detected_columns / column_map
        pending = [
            item
            for item in (imports.get("imports") or [])
            if str(item.get("state")) in PENDING_STATES
        ]
        if pending:
            lines.append("★ 有 {n} 个导入批次等待复核（请到工作台处理）".format(n=len(pending)))

    courses = get("/api/kb/courses")
    if courses and courses.get("courses"):
        names = []
        for course in courses["courses"]:
            name = str(course.get("name") or "").strip()
            if name:
                names.append(name)
        if names:
            lines.append("课程：" + " / ".join(names[:10]))

    if not lines:
        emit(FALLBACK if not reachable else "助教里现在还没有数据。\n")
        return

    out = ["【助教·聚合速览】以下只有计数与课程名，不含任何个体学生信息。", ""]
    out.extend(lines)
    url = workbench_url()
    if url:
        out.append("")
        out.append("工作台：{u}".format(u=url))
    emit("\n".join(out) + "\n")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        emit(FALLBACK)
    # ★ 永远退 0：非零退出会被当成「技能崩溃」，反而更难诊断
    sys.exit(0)
