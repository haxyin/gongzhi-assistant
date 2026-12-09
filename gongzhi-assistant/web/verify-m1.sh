#!/bin/bash
# M1 · 知识库端到端验证 —— **在盒子上跑，不是开发机。**
#
#   ssh inspur@gongzhi
#   cd /home/inspur/gongzhi && bash web/verify-m1.sh
#
# 为什么要有这个脚本：开发机上验不了这条链路（本机刻意不装模型栈），
# 而在盒子上手工敲一遍 curl 要几十条命令、每一条都是一次往返。
# 把整个清单写成一个脚本，一次跑完、一次看结果。
#
# 它做的事，**只有这些**：
#   · 往我们自己的 `/api/kb` 传几份**自己现造的**测试资料
#   · 读 `/api/status`、`/api/kb/*`、`free -m`
#   · 在 `$WORK`（mktemp，退出即删）里造中间文件
# **不 sudo、不装东西、不重启服务、不碰厂商的任何服务和容器。**
#
# 环境变量：
#   BASE=    服务地址，默认 http://127.0.0.1:8000
#   COURSE=  测试用的课程名，默认「验证课程」
#   SECRET_COURSE=  放「内部资料」那份的课程，默认在上面加个后缀。
#                   它必须和 COURSE **分开**，否则密级标记会把主课程的
#                   所有提问一起毒掉（见上传那一段的注释）。
#   KEEP=0   跑完把测试资料从知识库删掉。**默认 1（保留）**——
#            留下来正好可以当场演示，删掉的命令脚本末尾会打出来。
set -uo pipefail   # ★ 刻意不用 -e：一项失败要继续跑完，最后给总账

BASE="${BASE:-http://127.0.0.1:8000}"
APP_DIR="${APP_DIR:-/home/inspur/gongzhi}"
COURSE="${COURSE:-验证课程}"
SECRET_COURSE="${SECRET_COURSE:-${COURSE}（密级样例）}"
KEEP="${KEEP:-1}"
# 解析 JSON 用的解释器。盒子上就是 python3；留个口子是为了能在别的机器上验脚本本身。
PY="${PY:-python3}"
# ★ 强制解释器用 UTF-8 输出。不设这一条，Python 会按机器 locale 编码 stdout：
#   盒子上的 SSH 会话若是 C/POSIX locale，打印中文会抛 UnicodeEncodeError，
#   而 jget 是被 $( ) 捕获的——异常一出就是**空字符串**，脚本随即打出一串
#   看起来像应用坏了的假故障。（开发机上实测到了同一类问题的另一种表现。）
export PYTHONIOENCODING=utf-8

WORK="$(mktemp -d)"
RESP="$WORK/resp.json"
trap 'rm -rf "$WORK"' EXIT

PASS=0; FAIL=0; SKIP=0
ok()     { printf '  \033[32m✓\033[0m %s\n' "$1"; PASS=$((PASS+1)); }
bad()    { printf '  \033[31m✗\033[0m %s\n' "$1"; FAIL=$((FAIL+1)); }
skipped(){ printf '  \033[33m—\033[0m %s\n' "$1"; SKIP=$((SKIP+1)); }
info()   { printf '    %s\n' "$1"; }
sec()    { printf '\n\033[1m%s\033[0m\n' "$1"; }

# ── HTTP 小工具 ────────────────────────────────────────────────
# 响应体一律落到 $RESP，再交给 python3 取值。
# 不把 JSON 塞进 shell 变量：中文 + 引号 + 换行在 bash 里迟早出事。
CODE=""
http() {   # http METHOD PATH [curl 附加参数...]
  local method="$1" path="$2"; shift 2
  CODE="$(curl -sS -o "$RESP" -w '%{http_code}' --max-time 180 \
          -X "$method" "$BASE$path" "$@" 2>"$WORK/curl.err")" || {
    info "curl 失败：$(head -c 200 "$WORK/curl.err")"; CODE=000; }
}

jget() {   # jget 顶层键 下一层键 ...  —— 取不到就什么都不打印
  "$PY" - "$RESP" "$@" <<'PY'
import json, sys
try:
    cur = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    sys.exit(0)
for k in sys.argv[2:]:
    if isinstance(cur, list):
        try: cur = cur[int(k)]
        except Exception: sys.exit(0)
    elif isinstance(cur, dict):
        if k not in cur: sys.exit(0)
        cur = cur[k]
    else:
        sys.exit(0)
if cur is None: sys.exit(0)
if isinstance(cur, bool):           print("true" if cur else "false")
elif isinstance(cur, (dict, list)): print(json.dumps(cur, ensure_ascii=False))
else:                               print(cur)
PY
}

# ★ 计数变量在**子 shell 里改不动**，所以凡是 `... | while read` 的写法
#   一律先把结果落到文件，再单独读文件。这是本脚本最容易写错的地方。
count_lines() { wc -l < "$1" | tr -d ' '; }

# ★ 预检：这个脚本全靠 $PY 解析 JSON。解释器要是起不来，下面每一个 jget 都会
#   返回空，脚本会打出一串**看起来像应用坏了**的 ✗ —— 那是假故障，比不检查更糟。
#   （这个坑是实测踩到的：开发机上 `python3` 指向一个坏掉的 venv 转发器。）
if ! "$PY" -c 'import json, sys' >/dev/null 2>&1; then
  printf '[31m✗[0m 没有可用的 python3：%s
' "$PY"
  printf '  本脚本靠它解析 JSON。盒子上 python3 应当可用；
'
  printf '  换一个解释器：PY=/usr/bin/python3 bash web/verify-m1.sh
'
  exit 2
fi
printf '  解析用的解释器：%s（%s）
'   "$("$PY" -c 'import sys; print(sys.executable)')"   "$("$PY" -c 'import sys; print(sys.version.split()[0])')"

# ── A. 服务与状态 ──────────────────────────────────────────────
sec "A. 服务与状态"

T0="$(date +%s%N)"
http GET /api/status
MS=$(( ($(date +%s%N) - T0) / 1000000 ))
if [ "$CODE" = "200" ]; then
  ok "/api/status 200（${MS}ms）"
  # 回归项：这个接口曾经因为多做了一次 DNS 探测卡过 10 秒。
  if [ "$MS" -lt 1000 ]; then ok "概览探针仍然快（${MS}ms < 1000ms）"
  else bad "概览探针慢了：${MS}ms —— 上一版就是在这里卡住的，查 web/backend/status.py"; fi
  # 概览页与知识库页不能自相矛盾
  KN="$("$PY" - "$RESP" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
found = []
def walk(o):
    if isinstance(o, dict):
        if o.get("id") == "knowledge": found.append(o.get("status", ""))
        for v in o.values(): walk(v)
    elif isinstance(o, list):
        for v in o: walk(v)
walk(d)
print(found[0] if found else "")
PY
)"
  if [ "$KN" = "ready" ]; then ok "概览页「知识库」= ready（与知识库页一致）"
  else bad "概览页「知识库」= '${KN:-取不到}'，应为 ready —— 应用自相矛盾（web/backend/status.py）"; fi
else
  bad "/api/status 返回 $CODE —— 服务没起来？看 journalctl -u gongzhi-web"
fi

http GET /api/kb/status
if [ "$CODE" = "200" ] && [ "$(jget available)" = "true" ]; then
  ok "/api/kb/status：available = true"
  info "队列里还排着：$(jget outstanding) 份"
else
  bad "/api/kb/status：available ≠ true（HTTP $CODE）"
  info "原因：$(jget reason)"
  info "★ 知识库不可用，后面的检查全部无意义，就此打住。"
  info "  权重应放在 $APP_DIR/models/bge-m3/{onnx/model_int8.onnx,tokenizer.json}"
  printf '\n\033[1m总账：%d 通过 / %d 失败 / %d 跳过\033[0m\n' "$PASS" "$FAIL" "$SKIP"
  exit 1
fi

# ── B. 现造测试资料 ────────────────────────────────────────────
# 刻意**在盒子上现造**，不从开发机传：一是省一次 scp，二是造出来的东西
# 我们自己清楚里面有什么，关键词断言才有意义。
sec "B. 现造测试资料（放在临时目录，退出即删）"

FILES_BEFORE="$(find "$APP_DIR/data/files" -type f 2>/dev/null | wc -l | tr -d ' ')"

cat > "$WORK/教材.txt" <<'TXT'
第三章 词法分析

词法分析是编译过程的第一步。它的任务是读入源程序的字符流，把它们组织成
有意义的词素（lexeme）序列，并输出对应的记号（token）序列，供语法分析使用。

词法分析器的核心问题是识别单词符号。常用的描述工具是正则表达式，
识别工具是有限自动机。正则表达式与有限自动机（NFA、DFA）在表达能力上
是等价的：任何一个正则表达式都可以构造出等价的 NFA，NFA 又可以确定化为 DFA。

词法分析器的工作方式通常是贪心最长匹配：在扫描到某个位置时，取能匹配的
最长词素作为当前记号。这也是 C 语言里 i+++++i 这类写法有多种解释的根源。

词法分析阶段还要完成一些与语言有关的杂务：跳过空白与注释、登记标识符到
符号表、把数字字面量的字符串形式转换成数值。这些工作放在词法阶段做，
可以让语法分析器只面对规整的记号序列。
TXT


# docx 走 soffice 那条路。盒子上本来就有 libreoffice，不用装 python-docx。
if command -v soffice >/dev/null 2>&1; then
  if soffice --headless --convert-to docx --outdir "$WORK" "$WORK/教材.txt" >/dev/null 2>&1 \
     && [ -f "$WORK/教材.docx" ]; then
    ok "soffice 生成 .docx"
  else
    bad "soffice 转 .docx 失败"
  fi
else
  skipped "盒子没有 soffice —— 跳过 .docx（实测盒子上本来就有，缺了要查）"
fi

# ── 扫描件：一条**货真价实**的纯图片 PDF ──────────────────────
# 做法：先让 soffice 生成带文字层的 PDF，再用 pdftoppm 渲染成 PNG，
# 最后把这些 PNG 合成一个**没有文字层**的 PDF。
# 这就是「PPT 导出的图片版课件」的形状，也是 `pdftotext` 返回空串的那种输入。
cat > "$WORK/扫描件源文.txt" <<'TXT'
本章重点是有限自动机与正则表达式的等价性
状态转换图是理解 DFA 的关键工具
词法分析器的正确性由最长匹配原则保证
TXT

SCAN_OK=0
if command -v soffice >/dev/null 2>&1 && command -v pdftoppm >/dev/null 2>&1 \
   && command -v pdftotext >/dev/null 2>&1 \
   && "$APP_DIR/venv/bin/python" -c 'import PIL' 2>/dev/null; then
  soffice --headless --convert-to pdf --outdir "$WORK" "$WORK/扫描件源文.txt" >/dev/null 2>&1
  if [ -f "$WORK/扫描件源文.pdf" ]; then
    pdftoppm -r 150 -png "$WORK/扫描件源文.pdf" "$WORK/page" >/dev/null 2>&1
    "$APP_DIR/venv/bin/python" - "$WORK" <<'PY' >/dev/null 2>&1
import glob, sys
from PIL import Image
w = sys.argv[1]
pages = sorted(glob.glob(w + "/page*.png"))
imgs = [Image.open(p).convert("RGB") for p in pages]
if imgs:
    imgs[0].save(w + "/扫描件.pdf", save_all=True, append_images=imgs[1:])
PY
    if [ -f "$WORK/扫描件.pdf" ]; then
      SRC_TL="$(pdftotext "$WORK/扫描件源文.pdf" - 2>/dev/null | tr -d '[:space:]' | wc -c | tr -d ' ')"
      IMG_TL="$(pdftotext "$WORK/扫描件.pdf" - 2>/dev/null | tr -d '[:space:]' | wc -c | tr -d ' ')"
      if [ "${IMG_TL:-99}" -lt 20 ]; then
        SCAN_OK=1
        ok "造出纯图片 PDF：文字层 $IMG_TL 字符（源 PDF 有 $SRC_TL 字符）→ 等价于 PPT 导出的图片版"
      else
        bad "图片版 PDF 居然还有 $IMG_TL 字符文字层，这一份测不出扫描件判定"
      fi
    else
      bad "合成图片版 PDF 失败"
    fi
  else
    bad "soffice 转 PDF 失败"
  fi
else
  skipped "缺 soffice / pdftoppm / pdftotext / Pillow —— 跳过扫描件判定"
  info "  ★ 这一路是 M1 最容易静默出错的分支（课件 PDF 常是图片版，"
  info "    解析会返回空串且不报错），实物上必须补测"
fi

cat > "$WORK/保密资料.txt" <<'TXT'
内部资料，请勿外传。

期末考试命题计划（草稿）：本次期末试卷共五大题，覆盖第 1 至第 5 章。
其中第 5 章的自适应算法部分不作为考核内容。试卷启用前不得外传，
命题人名单与审题记录一并按内部文件管理。
TXT

# ── C. 上传与入库 ──────────────────────────────────────────────
sec "C. 上传与入库（进队列 → 解析 → 切块 → 向量化）"

: > "$WORK/ids.txt"
upload() {   # upload <课程> <kind> <文件...>
  local course="$1" kind="$2"; shift 2
  local args=()
  for f in "$@"; do args+=(-F "files=@$f"); done
  http POST /api/kb/documents "${args[@]}" -F "course_name=$course" -F "kind=$kind"
  if [ "$CODE" != "202" ]; then
    bad "上传（kind=$kind）返回 $CODE，应为 202"
    info "$(head -c 400 "$RESP")"
    return 0
  fi
  "$PY" - "$RESP" "$WORK/ids.txt" "$WORK" <<'PY'
import json, sys, os
d = json.load(open(sys.argv[1], encoding="utf-8"))
with open(sys.argv[2], "a", encoding="utf-8") as fh:
    for a in d.get("accepted", []):
        fh.write("%s\t%s\t%s\n" % (a["doc_id"], a["filename"], a.get("note") or ""))
# 课程 id 记下来，后面答题时按课程限定范围
open(os.path.join(sys.argv[3], "course_" + d.get("course_name", "") + ".txt"),
     "w", encoding="utf-8").write(d.get("course_id", ""))
for r in d.get("rejected", []):
    print("REJECTED %s: %s" % (r.get("filename"), r.get("error")))
PY
  return 0
}

# 教材两份**一次传**（走 `files` 是列表那条路，与逐份传是两条代码路径）
if [ -f "$WORK/教材.docx" ]; then
  upload "$COURSE" textbook "$WORK/教材.txt" "$WORK/教材.docx" >/dev/null
  [ "$CODE" = "202" ] && ok "一次 multipart 传两份（txt + docx）→ 202"
else
  upload "$COURSE" textbook "$WORK/教材.txt" >/dev/null
  [ "$CODE" = "202" ] && ok "上传教材 txt → 202"
fi
if [ "$SCAN_OK" = "1" ]; then
  upload "$COURSE" slide "$WORK/扫描件.pdf" >/dev/null 2>&1
  [ "$CODE" = "202" ] && ok "上传扫描件图片 PDF → 202"
fi
# ★ 含密级标记的那一份**单独放一门课**。
#   原因：脱敏闸门是在**拼好的整份提示词**上判的，只要 top-K 里混进一份带
#   「内部资料」的片段，整个问题就被拒答。放在同一门课里，它会把那门课的
#   **所有**提问都毒掉——本脚本第一次跑就撞上了：教材的提问被《保密资料》拦下。
#   分开放，两道闸门才各自独立可验。
upload "$SECRET_COURSE" past_exam "$WORK/保密资料.txt" >/dev/null 2>&1
[ "$CODE" = "202" ] && ok "上传含「内部资料」的文档 → 202（★ 闸门在**提问**时拦，不在上传时拦）"

MAIN_CID="$(cat "$WORK/course_${COURSE}.txt" 2>/dev/null || echo '')"
SECRET_CID="$(cat "$WORK/course_${SECRET_COURSE}.txt" 2>/dev/null || echo '')"

N_DOC="$(count_lines "$WORK/ids.txt")"
info "受理了 $N_DOC 份"
[ "${N_DOC:-0}" -ge 3 ] && ok "文档已受理（$N_DOC 份）" \
                        || bad "只受理了 $N_DOC 份，后面的检查会跟着塌"

# 轮询到终态。实测入库 1000 块约 10.8 分钟；这里几份小文档应当在几十秒内完成。
sec "C2. 等入库跑完（pending → parsing → embedding → ready）"
DEADLINE=$(( $(date +%s) + 900 ))
while :; do
  http GET /api/kb/documents
  LEFT="$("$PY" - "$RESP" <<'PY'
import json, sys
try:
    d = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    print("?"); raise SystemExit
print(sum(1 for x in d.get("documents", [])
          if x.get("state") in ("pending", "parsing", "embedding")))
PY
)"
  [ "$LEFT" = "0" ] && break
  if [ "$LEFT" = "?" ]; then bad "文档列表读不出来：$(head -c 200 "$RESP")"; break; fi
  if [ "$(date +%s)" -gt "$DEADLINE" ]; then
    bad "等了 15 分钟还没跑完，剩 $LEFT 份"; break
  fi
  printf '\r    还在处理：%s 份…' "$LEFT"
  sleep 5
done
printf '\r                    \r'

"$PY" - "$RESP" "$WORK/ids.txt" <<'PY' > "$WORK/summary.txt"
import json, sys
# ★ 每个字段都必须**非空**，空的写成 "-"。
#   原因：bash 把制表符当 IFS **空白**，连续两个制表符只算一个分隔符，
#   空字段会被整个吃掉、后面的字段集体前移。实测踩到的后果是：
#   一份**解析失败**的文档 note 为空时，它的 error 会被读进 note，
#   于是 FAIL 那一行恰好把最该看的错误原因漏掉。
DASH = "-"
def cell(v):
    v = (v or "").replace("\t", " ").replace("\n", " ").strip()
    return v or DASH

d = json.load(open(sys.argv[1], encoding="utf-8"))
docs = {x["doc"]["doc_id"]: x for x in d.get("documents", [])}
for line in open(sys.argv[2], encoding="utf-8"):
    parts = line.rstrip("\n").split("\t")
    doc_id, name = parts[0], parts[1]
    r = docs.get(doc_id)
    if not r:
        print("MISSING\t%s\t%s\t%s\t%s\t%s" % (cell(name), DASH, DASH, DASH, DASH)); continue
    print("ROW\t%s\t%s\t%s\t%s\t%s" % (
        cell(name), r["state"], r["chunk_count"], cell(r.get("note")), cell(r.get("error"))))
PY

while IFS=$'\t' read -r tag name state chunks note err; do
  [ -z "${tag:-}" ] && continue
  if [ "$tag" = "MISSING" ]; then bad "$name：列表里找不到了"; continue; fi
  if [ "$state" = "ready" ] && [ "${chunks:-0}" -gt 0 ]; then
    [ "$note" = "-" ] && NOTE="" || NOTE="（$note）"
    ok "$name → ready，$chunks 块$NOTE"
  else
    [ "$err" = "-" ] && REASON="" || REASON=" error=$err"
    bad "$name → state=$state chunks=$chunks$REASON"
  fi
done < "$WORK/summary.txt"

# ── C3. 切块文本抽查 ───────────────────────────────────────────
# 「已入库 42 块」这句话本身不证明什么。要**看见文本**才敢信。
sec "C3. 切块文本抽查（中文没乱码、没被截断）"
: > "$WORK/chunkcheck.txt"
while IFS=$'\t' read -r doc_id name note; do
  [ -z "${doc_id:-}" ] && continue
  http GET "/api/kb/documents/$doc_id?preview=3"
  if [ "$CODE" != "200" ]; then
    printf 'NO\t%s\t取切块预览失败（%s）\n' "$name" "$CODE" >> "$WORK/chunkcheck.txt"
    continue
  fi
  "$PY" - "$RESP" "$name" >> "$WORK/chunkcheck.txt" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
name = sys.argv[2]
chunks = d.get("chunks", [])
if not chunks:
    print("NO\t%s\t没有切块" % name); raise SystemExit
text = "\n".join(c.get("text", "") for c in chunks)
if not text.strip():
    print("NO\t%s\t切块文本是空的" % name); raise SystemExit
if "�" in text:
    print("NO\t%s\t切块里有 U+FFFD 替换符（编码坏了）" % name); raise SystemExit
if len(text.strip()) < 20:
    print("NO\t%s\t切块只有 %d 字符，疑似被截断" % (name, len(text.strip())))
    raise SystemExit
loc = [c.get("locator") for c in chunks if c.get("locator")]
print("OK\t%s\t%d 字｜定位串：%s｜开头：%s" % (
    name, len(text.strip()), loc[0] if loc else "(无)",
    text.strip()[:50].replace("\n", " ")))
PY
done < "$WORK/ids.txt"
while IFS=$'\t' read -r verdict name rest; do
  [ -z "${verdict:-}" ] && continue
  if [ "$verdict" = "OK" ]; then ok "$name：$rest"; else bad "$name：$rest"; fi
done < "$WORK/chunkcheck.txt"

# ★ 扫描件这一条是本清单里最值钱的断言：
#   上面已经用 pdftotext 证明这份 PDF 的文字层是空的，
#   所以切块里**只要出现那些字**，就只可能是 OCR 读出来的。
if [ "$SCAN_OK" = "1" ]; then
  SCAN_ID="$(grep 扫描件 "$WORK/ids.txt" | head -1 | cut -f1)"
  http GET "/api/kb/documents/$SCAN_ID?preview=5"
  HIT="$("$PY" - "$RESP" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
text = "".join(c.get("text", "") for c in d.get("chunks", []))
keys = ["词法", "自动机", "正则", "状态转换", "最长匹配", "DFA"]
print("｜".join(k for k in keys if k in text))
PY
)"
  if [ -n "$HIT" ]; then
    ok "扫描件：文字层为空却读出了「$HIT」—— OCR 分支确实跑了"
  else
    bad "扫描件：切块里没有任何预期关键词 —— 扫描件判定或 OCR 没生效"
    info "切块内容：$(jget chunks 0 text | head -c 200)"
  fi
fi

# ── D. 检索质量 ────────────────────────────────────────────────
sec "D. 检索质量（用课程内的真实问题，不是通用问答）"
http POST /api/kb/search -H 'Content-Type: application/json' \
  -d '{"query":"词法分析的任务是什么，它和语法分析有什么区别","top_k":5}'
if [ "$CODE" = "200" ]; then
  : > "$WORK/hits.txt"
  "$PY" - "$RESP" >> "$WORK/hits.txt" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
for i, h in enumerate(d.get("hits", [])[:3]):
    # 同 C2：空字段会被 bash 的 IFS 吃掉、后面的字段前移，所以给兜底值
    title = (h.get("doc_title") or "").replace("\t", " ").strip() or "(无标题)"
    snip = (h.get("chunk", {}).get("text", "")[:40]
            .replace("\n", " ").replace("\t", " ").strip()) or "-"
    print("%d\t%.3f\t%s\t%s" % (i + 1, h.get("score", 0), title, snip))
PY
  NH="$(count_lines "$WORK/hits.txt")"
  if [ "${NH:-0}" -gt 0 ]; then
    ok "检索有命中（$NH 条）"
    while IFS=$'\t' read -r rank score title snip; do
      info "top$rank  score=$score  《$title》  $snip"
    done < "$WORK/hits.txt"
    info "★ 这个分数是标定 MIN_SIMILARITY（现为 0.45，见 contracts/kb.py）的依据，记下来"
  else
    bad "检索一条都没命中 —— 库里明明有资料"
  fi
else
  bad "检索返回 $CODE"
fi

# 不相关的问题：这里**不该**报失败，该报的是实际分数，用来看阈值松不松。
http POST /api/kb/search -H 'Content-Type: application/json' \
  -d '{"query":"今天济南的天气怎么样，明天要不要带伞","top_k":3}'
UNREL="$(jget hits 0 score)"
if [ -z "$UNREL" ]; then
  ok "无关问题一条都没命中（阈值方向上是对的）"
else
  info "无关问题的最高相似度：$UNREL —— 和上面那个分数比，差得越开越安全"
  # ★ 这里的比较是**标定方法**本身：单看一个分数说明不了阈值松紧，
  #   要看两组的**分布有没有重叠**。重叠了，任何单一阈值都两头错
  #   （2026-09-24 实测就是重叠的：无关最高 0.704 vs 相关最低 0.709）。
  REL_MIN="$(tail -1 "$WORK/hits.txt" | cut -f2)"
  if awk -v u="$UNREL" -v r="$REL_MIN" 'BEGIN{exit !(u >= r)}'; then
    info "⚠️ 无关问题($UNREL) ≥ 相关里最低的($REL_MIN) —— 两组**重叠**。"
    info "   这时 MIN_SIMILARITY 取任何值都分不开：真正的拒答判据是模型读完资料后"
    info "   自己说的「资料不足」（edge/ingest.py 的 INSUFFICIENT_MARK），E 段验它。"
  else
    info "两组没重叠（无关 $UNREL < 相关最低 $REL_MIN）——这组的阈值是可以调的，"
    info "   只不过换一批资料就要重标一次。"
  fi
  info "⚠️ 上面只是一问一对，**不构成标定**：真标定要两边各 20 问看分布"
  info "   （方法写在 contracts/kb.py 的 MIN_SIMILARITY 上方）。"
  info "   另注意本脚本的资料是近重复的（同一个 docx/txt），top-3 会挤成同一个分数，"
  info "   于是「相关最低」被抬得虚高——用真资料时不会这样。"
fi

# ── E. 闸门 ────────────────────────────────────────────────────
sec "E. 闸门（有答案必须有引用 / 没资料必须拒答，且拒答不带引用）"

# 提问时**限定在主课程**。不限定的话检索会跨课程，密级样例有可能被捞进来
# 把答案拒掉——那样测到的就不是「检索闸门」，而是脱敏闸门了。
ask_body() {   # ask_body <问题> [course_id]
  if [ -n "${2:-}" ]; then
    printf '{"question":"%s","course_id":"%s"}' "$1" "$2"
  else
    printf '{"question":"%s"}' "$1"
  fi
}
[ -z "$MAIN_CID" ] && info "（没拿到课程 id，提问将不限定课程）"

http POST /api/kb/ask -H 'Content-Type: application/json' \
  -d "$(ask_body "词法分析器和语法分析器各自负责什么？词法分析阶段还要做哪些杂务？" "$MAIN_CID")"
A="$(jget answered)"
if [ "$A" = "true" ]; then
  ok "闸门一：资料里有的问题 → answered = true"
  C="$(jget citations | "$PY" -c 'import json,sys; print(len(json.load(sys.stdin)))' 2>/dev/null)"
  if [ "${C:-0}" -gt 0 ]; then ok "带 $C 条引用（有答案必有出处）"; else bad "answered=true 却没有 citations"; fi
  LOC="$(jget citations 0 locator)"
  if [ -n "$LOC" ]; then ok "引用能指回具体位置：$LOC"; else bad "引用没有 locator，老师点不回原文"; fi
  ANS="$(jget answer)"
  case "$ANS" in
    *"<<"*) bad "答案里残留脱敏占位符（restore() 没跑通）：$(printf '%s' "$ANS" | head -c 120)" ;;
    *)      ok "答案里没有脱敏占位符残留" ;;
  esac
  info "top_similarity = $(jget top_similarity)"
  info "答案片段：$(printf '%s' "$ANS" | head -c 160)"
else
  bad "闸门一：资料里有的问题被拒答了（answered=$A）"
  info "理由：$(jget refusal_reason)"
fi

http POST /api/kb/ask -H 'Content-Type: application/json' \
  -d "$(ask_body "这门课本学期期末考试的教室在哪，几点开始？" "$MAIN_CID")"
A="$(jget answered)"
if [ "$A" = "false" ] && [ -n "$(jget refusal_reason)" ]; then
  # ★ 拒答可能来自**三道**闸门，必须分清是哪一道——不然会出现「假通过」：
  #   第一版脚本就是被脱敏闸门拦的，却记成了「相似度闸门验过了」。
  RR="$(jget refusal_reason)"
  if [ -n "$(jget redaction refusal_reason)" ]; then
    skipped "闸门二：被拒答了，但拦它的是**脱敏**闸门而不是相似度闸门"
    info "  理由：$RR"
    info "  → 说明密级片段混进了检索结果，这一条没验到"
  elif printf '%s' "$RR" | grep -q '相似度'; then
    ok "闸门二：资料里没有的问题 → answered = false（相似度闸门）"
    info "理由：$RR"
  else
    # ★ 这是**预期**路径：这个问题在真资料上的 top-1 约 0.70，
    #   高于 0.45 的预筛，所以第一道闸门根本不会触发（实测数据见 contracts/kb.py）。
    #   拦下它的是模型读完资料后自己说的「资料不足」——2026-09-24 标定后确立的权威判据。
    ok "闸门二：资料里没有的问题 → answered = false（模型接地拒答）"
    info "理由：$RR"
    info "  top_similarity = $(jget top_similarity)（高于 0.45 的预筛，所以不是相似度闸门拦的）"
    info "  → 模型读了资料后如实说了「资料不足」，没有被硬编成答案。这才是真正的判据。"
  fi
  [ "$(jget citations)" = "[]" ] && ok "拒答时不带引用（没编造出处）" \
                                 || bad "拒答却带着 citations：$(jget citations)"
else
  bad "闸门二：没资料的问题竟然 answered=$A —— 模型在硬编"
fi

http POST /api/kb/ask -H 'Content-Type: application/json' -d '{"question":"   "}'
if [ "$CODE" = "200" ] && [ "$(jget answered)" = "false" ]; then
  ok "空问题 → 200 + 拒答（不是 500，也没调模型）"
else
  bad "空问题返回 $CODE / answered=$(jget answered)"
fi

# ── F. 上云闸门 ────────────────────────────────────────────────
sec "F. 上云闸门（含「内部资料」的文档，提问必须被拦）"
http POST /api/kb/ask -H 'Content-Type: application/json' \
  -d "$(ask_body "本次期末命题计划的内部资料有哪些保密要求？第 5 章考不考？" "$SECRET_CID")"
A="$(jget answered)"
RR="$(jget redaction refusal_reason)"
if [ "$A" = "false" ] && [ -n "$RR" ]; then
  ok "上云闸门拦住了：$RR"
  [ "$(jget redaction passed)" = "false" ] \
    && ok "redaction.passed = false（审计记录里留了痕）" \
    || bad "拒绝上云但 passed ≠ false，审计记录对不上"
elif [ "$A" = "false" ]; then
  skipped "拦住的是**相似度**闸门，不是脱敏闸门（top_similarity=$(jget top_similarity)）"
  info "  理由：$(jget refusal_reason)"
  info "  → 提问与保密文档的相似度没过 0.45，脱敏闸门这次没被触发。"
  info "    不是缺陷，但这一条**没验到**，换个更贴近原文的问法重跑。"
else
  bad "上云闸门没拦住！answered=$A —— 内部资料可能已经上云"
fi

# ── G. 资源与回归 ──────────────────────────────────────────────
sec "G. 资源与回归"
# 模型此时已常驻（刚跑过检索与答疑），这才是该看内存的时刻。
#
# ★ `LC_ALL=C` 不是可有可无的：盒子的 locale 是中文，`free -m` 的那一行
#   表头是「内存：」而不是 `Mem:`，按 /^Mem:/ 匹配会**一个数都取不到**。
#   取不到时那句 `[ "" -ge 1500 ]` 会报错并走进失败分支，看上去像内存告急——
#   一条纯粹由本地化造成的假故障（第一版脚本就栽在这里，实测撞到）。
AVAIL="$(LC_ALL=C free -m 2>/dev/null | awk '/^Mem:/{print $7}')"
if [ -z "${AVAIL:-}" ]; then
  bad "读不到内存数字 —— free -m 的输出格式变了？"
  info "  原始输出：$(free -m | sed -n '2p')"
elif [ "$AVAIL" -ge 1500 ]; then
  ok "内存：可用 ${AVAIL}MB（≥1500MB，且模型已常驻）"
else
  bad "内存只剩 ${AVAIL}MB —— 低于 1.5GB 的底线，盒子上还跑着厂商的服务"
fi
PID="$(pgrep -f 'uvicorn web.backend.app' | head -1)"
if [ -n "${PID:-}" ]; then
  RSS="$(ps -o rss= -p "$PID" 2>/dev/null | tr -d ' ')"
  [ -n "$RSS" ] && info "本服务 RSS：$((RSS / 1024))MB"
fi
info "整机：$(LC_ALL=C free -m | awk '/^Mem:/{printf "总 %dMB / 用 %dMB / 可用 %dMB", $2, $3, $7}')"
info "负载：$(cut -d' ' -f1-3 /proc/loadavg)（盒子不是空闲的，sunloginclient 常驻吃核）"

http GET /api/kb/stats
if [ "$CODE" = "200" ]; then
  ok "统计：$(jget doc_count) 份文档 / $(jget chunk_count) 块 / 队列 $(jget outstanding)"
else
  bad "统计接口返回 $CODE"
fi

FILES_AFTER="$(find "$APP_DIR/data/files" -type f 2>/dev/null | wc -l | tr -d ' ')"
info "data/files：$FILES_BEFORE 份 → $FILES_AFTER 份（上传的原件落了盘）"

# ── H. 收尾 ────────────────────────────────────────────────────
if [ "$KEEP" = "0" ]; then
  sec "H. 清理测试资料（KEEP=0）"
  while IFS=$'\t' read -r doc_id name note; do
    [ -z "${doc_id:-}" ] && continue
    http DELETE "/api/kb/documents/$doc_id"
    [ "$CODE" = "200" ] && ok "删除 $name" || bad "删除 $name 返回 $CODE"
  done < "$WORK/ids.txt"
  http GET /api/kb/documents
  LEFTOVER="$("$PY" - "$RESP" "$WORK/ids.txt" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
ids = {l.split("\t")[0] for l in open(sys.argv[2], encoding="utf-8") if l.strip()}
print(" ".join(x["doc"]["filename"] for x in d.get("documents", [])
               if x["doc"]["doc_id"] in ids))
PY
)"
  if [ -z "$LEFTOVER" ]; then ok "库里已经查不到它们了"; else bad "还有残留：$LEFTOVER"; fi
  FILES_END="$(find "$APP_DIR/data/files" -type f 2>/dev/null | wc -l | tr -d ' ')"
  if [ "$FILES_END" = "$FILES_BEFORE" ]; then
    ok "落盘原件一并删掉了（data/files 回到 $FILES_BEFORE 份）"
  else
    bad "data/files 是 $FILES_END 份，原本 $FILES_BEFORE 份 —— 有原件没删干净"
  fi
else
  sec "H. 测试资料保留在知识库里（KEEP=1）"
  info "留着正好可以演示。要删的话："
  while IFS=$'\t' read -r doc_id name note; do
    [ -z "${doc_id:-}" ] && continue
    info "  curl -X DELETE $BASE/api/kb/documents/$doc_id   # $name"
  done < "$WORK/ids.txt"
fi

# ── 没验到的两项（脚本不 sudo，交给人跑） ──────────────────────
sec "I. 本脚本不覆盖的两项（都要 sudo，交给人）"
info "1) 重启回归："
info "     sudo systemctl restart gongzhi-web && sleep 3"
info "     curl -s -o /dev/null -w '%{time_total}\\n' $BASE/api/status"
info "     curl -s $BASE/api/kb/status      # 重启后 available 仍应为 true"
info "     curl -s $BASE/api/kb/documents   # 资料应该还在（数据在 SQLite 里，不在内存）"
info "2) 开机自启：整机重启后，老师应当在十几秒内打开 $BASE"

printf '\n\033[1m总账：%d 通过 / %d 失败 / %d 跳过\033[0m\n' "$PASS" "$FAIL" "$SKIP"
if [ "$FAIL" -gt 0 ]; then
  printf '有失败项。排障起点：journalctl -u gongzhi-web -n 100 --no-pager\n'
  exit 1
fi
exit 0
