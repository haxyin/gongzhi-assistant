#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""助教·待办哨兵 —— 只在待办**发生变化**时输出一句通知，否则一个字都不输出。

配合 cron 用：有变化 → 输出 → 通道把这句话送出去；没变化 → 静默（不打扰)。

★ 为什么是"变化"而不是"有"：
  待办会持续存在好几天。如果每跑一次就喊一遍，老师会把它当背景噪音，
  真正来新活的时候反而看不见了。**只在数量或组成变了的时候说一次。**

★ 纪律（PIPL / 数据出境）：
  只输出计数。绝不输出姓名、学号、个体成绩，**也不输出导入批次的文件名**
  （老师可能把学生名字写进文件名）。工作台地址不含任何个体信息。

★ Python 3.10 兼容（盒子是 3.10、开发机是 3.12）。
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request

BASE = (os.environ.get("EDU_API_BASE") or "http://127.0.0.1:8000").rstrip("/")
TIMEOUT = 6.0

# 契约里的状态值
PENDING_IMPORT_STATES = {"staged", "reviewing"}
OPEN_APPEAL_STATES = {"open", "under_review"}


def emit(text: str) -> None:
    """UTF-8 安全输出（盒子 locale 可能是 C/POSIX，中文直写会抛 UnicodeEncodeError）。"""
    data = text.encode("utf-8", "replace")
    buf = getattr(sys.stdout, "buffer", None)
    if buf is not None:
        buf.write(data)
        buf.flush()
    else:
        sys.stdout.write(data.decode("utf-8", "replace"))
        sys.stdout.flush()


def workbench_url() -> str:
    env = (os.environ.get("EDU_WORKBENCH_URL") or "").strip()
    if env:
        return env.rstrip("/")
    try:
        root = os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        )
        with open(os.path.join(root, "workbench.url"), encoding="utf-8") as handle:
            return handle.read().strip().rstrip("/")
    except Exception:
        return ""


def state_path() -> str:
    root = os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    )
    return os.path.join(root, "notify_state.json")


def get(path: str):
    try:
        req = urllib.request.Request(BASE + path, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:
        return None


def snapshot():
    """当前待办的指纹。连不上助教时返回 None —— 那表示"不知道"，不是"没有"。"""
    imports = get("/api/rating/imports")
    rating = get("/api/rating/status")
    if imports is None and rating is None:
        return None

    pending_ids = []
    if imports is not None:
        for item in imports.get("imports") or []:
            if str(item.get("state")) in PENDING_IMPORT_STATES:
                pending_ids.append(str(item.get("import_id") or ""))

    appeals = 0
    if rating is not None:
        try:
            appeals = int((rating.get("stats") or {}).get("appeals_open") or 0)
        except Exception:
            appeals = 0

    return {
        # ★ 指纹用 id 集合而不是个数：3 批换成了另外 3 批，个数不变但事情变了
        "imports": sorted(pending_ids),
        "appeals": appeals,
    }


def load_prev():
    try:
        with open(state_path(), encoding="utf-8") as handle:
            return json.load(handle)
    except Exception:
        return None


def save_prev(snap: dict) -> None:
    try:
        with open(state_path(), "w", encoding="utf-8") as handle:
            json.dump(snap, handle, ensure_ascii=False)
    except Exception:
        pass


def main() -> None:
    current = snapshot()
    if current is None:
        # 助教不可用。**不更新状态**——否则恢复后会漏报。
        return

    previous = load_prev()
    if previous == current:
        return  # 没变化，静默

    save_prev(current)

    n_imports = len(current["imports"])
    n_appeals = current["appeals"]
    if n_imports == 0 and n_appeals == 0:
        return  # 清零了，不用喊

    parts = []
    if n_imports:
        parts.append("有 {n} 个导入批次等待复核".format(n=n_imports))
    if n_appeals:
        parts.append("有 {n} 条申诉等待裁决".format(n=n_appeals))

    lines = ["【助教提醒】" + "，".join(parts) + "。"]
    if previous is not None:
        # 说清"变了"，老师才知道为什么现在被提醒
        was = []
        if len(previous.get("imports") or []):
            was.append("待复核 {n}".format(n=len(previous["imports"])))
        if previous.get("appeals"):
            was.append("待裁决 {n}".format(n=previous["appeals"]))
        if was:
            lines.append("（上次是：{a}）".format(a="、".join(was)))

    url = workbench_url()
    if url:
        lines.append("工作台：{u}".format(u=url))

    emit("\n".join(lines) + "\n")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # ★ 哨兵失败必须安静：它不是业务功能，不该把 cron 报错刷屏
        pass
    sys.exit(0)
