#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""课中作答 · 老师侧 —— 出题 / 关闭 / 看统计 / 确认学生。

## ★★ 出题是把自然语言**抽成结构化字段**，这件事是模型做的

脚本只负责把它抽好的东西送出去。所以 SKILL.md 里有一条硬要求：
**字段不全就问回去，不要猜。**

猜的后果特别重：一道标准答案抽错的题一旦发出去，**全班都会判错**，
而老师要到看统计时才发现——那时候学生都答完了，补救不了。

## ★ 身份同学生侧：`--open-id` 由模型从会话元数据里逐字复制

脚本拿不到（实测）。抄错的后果安全：不在老师表里 ⟹ 403「你还不
能出题」，**不会有人冒充出题**。

★ 纪律同 `edu_quiz_student`：UTF-8 安全输出、永远退 0、
**不把题目正文或学生姓名写进 stderr**。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

BASE = (os.environ.get("EDU_API_BASE") or "http://127.0.0.1:8000").rstrip("/")
TIMEOUT = 8.0


def emit(text: str) -> None:
    data = text.encode("utf-8", "replace")
    buf = getattr(sys.stdout, "buffer", None)
    if buf is not None:
        buf.write(data)
        buf.flush()
    else:
        sys.stdout.write(data.decode("utf-8", "replace"))
        sys.stdout.flush()


def _call(method: str, path: str, body: dict | None = None):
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
    detail = body.get("detail")
    if isinstance(detail, dict):
        return str(detail.get("hint") or detail.get("error") or "")
    if isinstance(detail, str):
        return detail
    return ""


def _fail_lines(code: int, body: dict) -> None:
    """统一的失败出口。★ **403 和 404 要分开说** —— 处置完全不同。"""
    if code == 403:
        emit(_detail(body) or "这个账号还不能出题。老师身份需要先绑定并确认。")
        emit("\n")
    elif code == 404:
        emit((_detail(body) or "没有找到对应的东西。") + "\n")
    elif code == 503:
        emit("课中问答的后端现在不可用，稍后再试。\n")
    elif code == 0:
        emit("连不上助教服务，稍后再试。\n")
    else:
        emit((_detail(body) or "这一步没成功。") + "\n")


# ── 各动作 ──────────────────────────────────────────────────────


def action_ask(a) -> None:
    if not a.stem.strip():
        emit("题目还没给我。把题干发一次。\n")
        return
    options = [o.strip() for o in (a.options or "").split("|") if o.strip()]
    if a.kind != "true_false" and len(options) < 2:
        emit("这道题的**选项**还没给我（至少两个）。"
             "可以这样发：题干、选项、正确答案。\n")
        return
    if not (a.answer or "").strip():
        # ★ 没答案的客观题**发不出去**（服务端也会挡），因为这题的判分
        #   会一直是"未判"，学生会看到"收到了但判不了"——比不给题还糟。
        emit("这道题的**标准答案**还没给我。客观题必须带答案。\n")
        return

    code, body = _call("POST", "/api/quiz/sessions", {
        "teacher_open_id": a.open_id, "class_name": a.klass, "stem": a.stem,
        "kind": a.kind, "options": options, "answer_key": a.answer,
        "explanation": a.explanation or None, "course_id": a.course_id or None,
    })
    if code != 200:
        _fail_lines(code, body)
        return
    q = body.get("question") or {}
    lines = [
        "题目已经发给 %s 了（第 %s 题）。" % (a.klass, body.get("quiz_id", "").split("-")[-1]),
        "",
        "  %s" % a.stem,
    ]
    for i, opt in enumerate(options):
        lines.append("  %s. %s" % (chr(65 + i), opt))
    lines.append("")
    lines.append("★ **这个班上一道活跃题已经被顶掉了** —— 让学生答新的这道。")
    lines.append("  让学生私聊我发答案就行。")
    emit("\n".join(lines) + "\n")


def action_close(a) -> None:
    code, body = _call("GET", "/api/quiz/sessions")
    if code != 200:
        _fail_lines(code, body); return
    sessions = body.get("sessions") or []
    if not sessions:
        emit("现在没有出过题。\n"); return
    # 取这个班的最后一道（列表是按时间倒序的）
    target = next((s for s in sessions if s.get("class_name") == a.klass), sessions[0])
    code, body = _call("POST", "/api/quiz/sessions/%s/close" % target["quiz_id"])
    if code != 200:
        _fail_lines(code, body); return
    emit("已经关掉 %s 的当前题目。学生再发答案会收到「现在没有题目」。\n" % a.klass)


def action_stats(a) -> None:
    code, body = _call("GET", "/api/quiz/sessions")
    if code != 200:
        _fail_lines(code, body); return
    sessions = body.get("sessions") or []
    target = next((s for s in sessions if s.get("class_name") == a.klass), None) if a.klass else (sessions[0] if sessions else None)
    if target is None:
        emit("没有找到出过的题。\n"); return

    code, body = _call("GET", "/api/quiz/sessions/%s/stats" % target["quiz_id"])
    if code != 200:
        _fail_lines(code, body); return

    total = body.get("total_students", 0)
    responded = body.get("responded_students", 0)
    lines = [
        "「%s」这道题的答题情况：" % (target.get("question", {}).get("stem") or "(题目)")[:40],
        "",
        "  **名册 %d 人，已有 %d 人参与**" % (total, responded),
    ]
    if total and responded < total:
        lines.append("  （还有 %d 人没答——缺勤的不该在统计里消失，所以分母是名册）" % (total - responded))
    by_student = body.get("by_student") or []
    judged = [s for s in by_student if s.get("correct_rate") is not None]
    if judged:
        right = sum(s.get("correct_count", 0) for s in judged)
        answered = sum(s.get("answered_count", 0) for s in judged)
        lines.append("  已判出来的：%d / %d 答对" % (right, answered))
    lines.append("")
    # ★★ 这里**只给聚合数字**，逐人明细给不了 —— 那是「姓名 + 对错」，
    #    属个体学生数据，一发进飞书聊天就经过厂商云 LLM 了。
    #    （`QuizAnswerView` 的注释里写了这条红线。）
    lines.append("★ 逐人明细（谁答的、答的什么）到工作台看——"
                 "聊天里我只能给聚合数字。")
    lines.append("  工作台 → 课中问答：见 `workbench.url` 里那个地址 + `/quiz`")
    emit("\n".join(lines) + "\n")


def action_pending(a) -> None:
    code, body = _call("GET", "/api/quiz/bindings?role=student&state=pending")
    if code != 200:
        _fail_lines(code, body); return
    rows = body.get("bindings") or []
    if not rows:
        emit("没有等着确认的学生。\n"); return
    lines = ["有 **%d 个学生**报了学号等着确认：" % len(rows), ""]
    for r in rows[:20]:
        lines.append("  - %s → 学号 %s（open_id `%s`）"
                     % (r.get("subject_name") or "(飞书名)", r.get("subject_id"), r.get("open_id")))
    lines.append("")
    lines.append("确认一个：「确认 <open_id>」，或者要改正学号：「确认 <open_id> 学号 <新学号>」。")
    emit("\n".join(lines) + "\n")


def action_confirm(a) -> None:
    if not a.student_open_id:
        emit("要确认哪一位？把他的 open_id 发给我（在待确认列表里能看到）。\n")
        return
    code, body = _call(
        "POST", "/api/quiz/bindings/%s/confirm" % urllib.parse.quote(a.student_open_id),
        {"teacher_open_id": a.open_id, "subject_id": a.student_id or None},
    )
    if code != 200:
        _fail_lines(code, body); return
    backfilled = body.get("backfilled", 0)
    lines = ["确认好了。"]
    if backfilled:
        lines.append("")
        lines.append("★ 他之前答过的 **%d 条**已经归到他名下，并且**补判**过了——"
                     "这批不用重答。" % backfilled)
    else:
        lines.append("他之前没答过题。")
    emit("\n".join(lines) + "\n")


ACTIONS = {
    "ask": action_ask, "close": action_close,
    "stats": action_stats, "pending": action_pending, "confirm": action_confirm,
}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--open-id", required=True, help="老师的 open_id（逐字复制）")
    parser.add_argument("--action", required=True, choices=sorted(ACTIONS))
    parser.add_argument("--class", dest="klass", default="", help="班级，如 计算机2301")
    parser.add_argument("--stem", default="")
    parser.add_argument("--options", default="", help="选项用 | 分隔，如 A项|B项|C项")
    parser.add_argument("--answer", default="", help="标准答案的选项字母，如 B")
    parser.add_argument("--kind", default="single_choice",
                        choices=["single_choice", "multi_choice", "true_false"])
    parser.add_argument("--explanation", default="")
    parser.add_argument("--course-id", default="")
    parser.add_argument("--student-open-id", default="")
    parser.add_argument("--student-id", default="", help="确认时可以改正学号")
    args = parser.parse_args()

    if not args.open_id.strip():
        emit("没拿到你的身份标识，这一步做不了。\n")
        return
    if args.action in ("ask", "close", "stats") and not args.klass.strip():
        # ★ 班级必填：题是按**班**出的（一个班可能有多位老师上不同的课）
        emit("还没告诉我是**哪个班**。把班级名发一次（比如「计算机2301」）。\n")
        return
    ACTIONS[args.action](args)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        emit("这一步出了点问题，稍后再试。\n")
    sys.exit(0)
