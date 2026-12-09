#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""课中作答 · 学生侧 —— **整条私聊链路的入口**。

学生私聊机器人说什么，都先过这里。

## ★★ 身份从哪来（这是整个设计的前提）

实测（2026-10-12，见 `实施计划-M2a-私聊作答MVP.md` §1.2）：
**技能脚本拿不到调用者身份** —— `exec` 出来的子进程环境里
`ou_xxx` 一个都没有，命令行参数和 stdin 也是空的。

而**模型看得到**：渠道、`open_id`、`chat_id`、`message_id`。

⟹ 所以身份**由模型作为参数传进来**（`--open-id` / `--message-id`）。
   模型抄错一位的后果是**安全的**：那个 id 必然不在绑定表里，
   流程退化成"请先绑定"，**张冠李戴在概率上不成立**。

## 状态机

```
绑定了吗？
  ├─ 没有 → 把他说的话当【学号】→ 去绑定
  │         ├─ 名册里有 → 落 pending +「等老师确认」
  │         └─ 名册里没有 → 「核对一下学号」
  └─ 有   → 把他说的话当【答案】→ 提交
            ├─ 判了     → 「答对了」/「答错了」
            ├─ 没判     → 「没看懂」/「等老师确认」
            └─ 已答过   → 「这一题已经答过了」
```

★ 这个状态机**刻意放在脚本里**，不放在 SKILL.md 的提示词里：
提示词是"建议"，脚本是"保证"。而学生看到的每一句话都取决于它。

★ 纪律（照 2026-10-11 那次探针的教训）：
  - UTF-8 安全输出（盒子 locale 可能是 C/POSIX）
  - 永远退 0（非零会被当成"技能崩溃"）
  - **不打印学生的原文到 stderr**（可能含姓名/学号 → `journalctl`）
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

BASE = (os.environ.get("EDU_API_BASE") or "http://127.0.0.1:8000").rstrip("/")
TIMEOUT = 8.0

#: 数字串。学生不会只发一串数字——常见说法是「我的学号是 2023001」「2023001 张三」。
_DIGIT_RUN_RE = re.compile(r"\d{4,}")


def pick_student_id(text: str) -> str | None:
    """从一句话里挑出学号。**挑最长的那一串数字，不是第一串。**

    ★★ 这条是踩出来的：中文班名里常带数字，而 `search`（取第一串）
    会先命中班名里的那个 ——

        「我是计算机科学与技术2301班 王小明 2023110110 我觉得选B」
                                 ↑ 抽出来的是这个      ↑ 这才是学号

    于是拿 `2301` 去名册里找，必然找不到，而学生收到的是
    「**名册里没找到这个学号**」—— 他报的学号明明是对的，
    却被告知"没找到"，**两边都以为是自己错了**。

    学号通常 8–12 位、班号 2–4 位，取最长的就能分开。
    """
    runs = _DIGIT_RUN_RE.findall(text or "")
    if not runs:
        return None
    return max(runs, key=len)


def emit(text: str) -> None:
    """UTF-8 安全输出（盒子 locale 可能是 C/POSIX，中文直写会抛）。"""
    data = text.encode("utf-8", "replace")
    buf = getattr(sys.stdout, "buffer", None)
    if buf is not None:
        buf.write(data)
        buf.flush()
    else:
        sys.stdout.write(data.decode("utf-8", "replace"))
        sys.stdout.flush()


def _call(method: str, path: str, body: dict | None = None):
    """返回 `(状态码, 响应体)`。**网络不通也返回一个码**，不抛。"""
    url = BASE + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json; charset=utf-8")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8", "replace"))
        except Exception:
            return exc.code, {}
    except Exception:
        return 0, {}


def _detail(body: dict) -> str:
    """从 `{"detail": {"error": ..., "hint": ...}}` 取给**学生看**的那一句。

    ★ hint 是写给学生的（路由层刻意这么设计的），error 是写给排查的人的。
    两个都在时**优先 hint** —— 学生不需要看堆栈。
    """
    detail = body.get("detail")
    if isinstance(detail, dict):
        return str(detail.get("hint") or detail.get("error") or "")
    if isinstance(detail, str):
        return detail
    return ""


def _is_bound(open_id: str) -> bool:
    code, _ = _call("GET", "/api/quiz/bindings/" + urllib.parse.quote(open_id))
    return code == 200


def _try_bind(open_id: str, text: str, message_id: str) -> None:
    student_id = pick_student_id(text)
    if not student_id:
        emit("把你的**学号**发给我（一串数字），我先认一下你是谁。\n")
        return

    code, body = _call("POST", "/api/quiz/bindings", {
        "open_id": open_id, "subject_id": student_id,
    })
    if code != 200:
        if code == 404:
            emit(_detail(body) or "名册里没找到这个学号，核对一下再发一次。")
            emit("\n")
        elif code == 503:
            emit("课中问答的后端现在不可用，稍后再试，或告诉老师。\n")
        else:
            emit("这一步没成功，稍后再试一次。\n")
        return

    # ★★ 同一条消息里**往往还带着答案** ——
    #    学生第一次发的是「我是计算机科学与技术2301班 李雨桐 2023110103 我觉得选B」。
    #
    #    不处理的话，后半句会被**这次绑定整个吞掉**，而学生等老师确认完
    #    回来一看「没有记录」，只能再发一次。
    #
    #    （实测踩到过，而且当时的提示语还写着「答了会先记下来」——
    #      **说了但没做**，比不说更糟：学生信了，就不会再发第二遍。）
    #
    #    这里把**原文**当答案提交：服务端会归一（`normalize_answer` 从整句里
    #    抽选项字母），抽不出来就记成「未判」并留着原话给老师看。
    #    此时绑定是 `pending`，所以它落成**未归属**的作答——**不计分**，
    #    等老师确认，`confirm_student` 会**回填 + 补判**。
    remainder = (text or "").replace(student_id, "", 1).strip()
    recorded = bool(remainder) and _submit(open_id, text, message_id, quiet=True)

    state = body.get("state")
    if state == "confirmed":
        emit("认出来了。现在可以直接答题。\n" if not recorded
             else "认出来了。\n")
    elif recorded:
        emit("收到，学号 %s。**你的答案也一起记下了** —— "
             "等老师确认之后就会计入。**不用再发一遍。**\n" % student_id)
    else:
        emit("收到，学号 %s。**等老师确认之后**，把答案发给我就行。\n" % student_id)


def _submit(open_id: str, text: str, message_id: str, *, quiet: bool = False) -> bool:
    """提交一条作答。返回**是否真的记下了**。

    `quiet=True` 时不输出——绑定那一步要把结果**并进它自己那句话**里说，
    分两条说学生会以为要发两次。
    """
    if not text.strip():
        if not quiet:
            emit("我这边没收到内容。把答案发一次（比如 A、AB 或「对」）。\n")
        return False
    code, body = _call("POST", "/api/quiz/answers", {
        "open_id": open_id, "raw_answer": text, "message_id": message_id,
    })
    if code == 200:
        if not quiet:
            correct = body.get("is_correct")
            if correct is True:
                emit("✅ 答对了。\n")
            elif correct is False:
                emit("❌ 答错了。\n")
            else:
                # ★ 没判 ≠ 答错。这两句话对学生的意义完全不同。
                emit((body.get("reason") or "收到了，但我还判不了。") + "\n")
        return True
    if quiet:
        return False
    if code == 404:
        emit((_detail(body) or "现在没有题目。") + "\n")
    elif code == 409:
        emit("这一题你已经答过了（首次为准）。\n")
    elif code == 503:
        emit("课中问答的后端现在不可用，稍后再试，或告诉老师。\n")
    else:
        emit("没提交成功，稍后再试一次。\n")
    return False


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--open-id", required=True,
                        help="★ 从会话元数据里逐字复制的 open_id")
    parser.add_argument("--text", default="", help="学生这句话的原文")
    parser.add_argument("--message-id", default="",
                        help="飞书消息 id，幂等用；拿不到就传空")
    args = parser.parse_args()

    if not args.open_id.strip():
        emit("没拿到你的身份标识，这一步做不了。\n")
        return

    message_id = args.message_id or ("local-" + args.open_id)
    if _is_bound(args.open_id):
        _submit(args.open_id, args.text, message_id)
    else:
        # ★ 绑定那一步**也要**把消息里可能带的答案一起交上去，见 `_try_bind`。
        _try_bind(args.open_id, args.text, message_id)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # ★ 技能绝不能因为自己崩了就什么都不说
        emit("这一步出了点问题，稍后再试，或告诉老师。\n")
    sys.exit(0)
