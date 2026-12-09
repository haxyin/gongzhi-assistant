#!/bin/bash
# M4 · 学生库与评级端到端验证 —— **在盒子上跑，不是开发机。**
#
#   ssh inspur@gongzhi
#   cd /home/inspur/gongzhi && bash web/verify-m4.sh
#
# 它做的事，**只有这些**：
#   · 往我们自己的 `/api/rating/*` 发请求
#   · 现造**一份自己写的** CSV 与一份 xlsx（合成学号与姓名，绝不是真学生）
#   · 在 `$WORK`（mktemp，退出即删）里造中间文件
# **不 sudo、不装东西、不重启服务、不碰厂商的任何服务和容器。**
#
# ⚠️ 它会**往盒子的库里写东西**——这是「端到端」的定义。学号一律是
#    `M4TEST*` 加一个本次运行的随机后缀（唯一一个例外是纯数字的 `99990001`，
#    它要给「Excel 把学号存成数值」那个用例当靶子，撞上真人之前会先停手），
#    学期一律是 2031-2032 学年，配置版本会多出两条。
#    **都撞不上真实数据**；清理配方在脚本最后打印（清理是运维决定，不是脚本的）。
#
# ★ **可以反复跑，随便跑多少遍。** 每遍的合成学号都带随机后缀，互不干扰；
#   固定学号在盒子上是行不通的——第二遍会撞上第一遍的数据，导入整批判成
#   「重复」、零样本学生已经有记录，满屏红字而模块其实好好的。
#
# ⚠️ **绝不要把真实的学生名册或成绩喂给这个脚本。** 它自造数据，不需要
#    任何真实数据；真实数据进来既没有验证价值，又平白多一份姓名+学号落在
#    `data/imports/` 上（PIPL）。
#
# ⚠️ 唯一会改到**全局状态**的是配置（权重 / 赋分 / verified_only）：
#    它错了是**所有学生的分数一起错**，比多几个合成学生严重得多。
#    所以 B 段改、Z 段改回来，并且**断言确实改回来了**。
#
# 环境变量：
#   BASE=        服务地址，默认 http://127.0.0.1:8000
#   APP_DIR=     应用目录，默认 /home/inspur/gongzhi
#   TERM_YEAR=   验证用学年，默认 2031（**别改成今年的**，那会和真实学期撞上）
#   TERM_HALF=   1 或 2，默认 2
#   CONFIG=0     跳过配置那一段（重复跑时少产生两个配置版本）
#   KEEP=0       跑完把本脚本造的批次丢掉（学生仍在，清理配方见末尾）
set -uo pipefail   # ★ 刻意不用 -e：一项失败要继续跑完，最后给总账

BASE="${BASE:-http://127.0.0.1:8000}"
APP_DIR="${APP_DIR:-/home/inspur/gongzhi}"
TERM_YEAR="${TERM_YEAR:-2031}"
TERM_HALF="${TERM_HALF:-2}"
COURSE="${COURSE:-M4-VERIFY}"
CONFIG="${CONFIG:-1}"
KEEP="${KEEP:-1}"
PY="${PY:-python3}"
export PYTHONIOENCODING=utf-8   # ★ 同 verify-m1/m2：不设它，C locale 下打印中文会抛异常，
                                #   而 jget 是被 $( ) 捕获的 —— 异常一出就是**空字符串**，
                                #   脚本随即打出一串**看起来像应用坏了**的假故障。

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
# ★ 和 verify-m1/m2 里的是**故意重复**的，不抽公共库：这几个脚本的唯一用途是
#   在盒子上单独跑起来（可能只 scp 其中一个过去），抽库会多一个
#   「找不到 common.sh」的失败模式。重复的代价远小于它。
CODE=""
http() {   # http METHOD PATH [curl 附加参数...]
  local method="$1" path="$2"; shift 2
  CODE="$(curl -sS -o "$RESP" -w '%{http_code}' --max-time 60 \
          -X "$method" "$BASE$path" "$@" 2>"$WORK/curl.err")" || {
    info "curl 失败：$(head -c 200 "$WORK/curl.err")"; CODE=000; }
}

jget() {   # jget 顶层键 下一层键 ... —— 取不到就什么都不打印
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

jlen() {   # jlen 路径... —— 列表/字典的元素个数；取不到打印 -1
  "$PY" - "$RESP" "$@" <<'PY'
import json, sys
try: cur = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception: print(-1); sys.exit(0)
for k in sys.argv[2:]:
    if isinstance(cur, dict): cur = cur.get(k)
    elif isinstance(cur, list):
        try: cur = cur[int(k)]
        except Exception: cur = None
    else: cur = None
print(len(cur) if isinstance(cur, (list, dict)) else -1)
PY
}

at() {   # at <期望状态码> <说明>
  if [ "$CODE" = "$1" ]; then ok "$2"
  else bad "$2 —— 期望 $1，实际 $CODE：$(jget detail error)"; fi
}

eq() {   # eq <期望> <实际> <说明>
  if [ "$1" = "$2" ]; then ok "$3"
  else bad "$3 —— 期望「$1」，实际「$2」"; fi
}

is_null() {   # is_null <说明> <jget 路径...>
  local label="$1"; shift
  # ★ 先确认**上一次请求本身是成功的**。取不到值也可能是因为响应是
  #   404/500 —— 不区分的话这里会**假通过**：一个挂在错误响应上的「正确」，
  #   而它恰恰是这套验证里最要紧的那条断言（零样本不许显示成 0 分）。
  #   `eq` 不需要这道守卫：实参取空时它必然判失败，是安全的失败方向。
  if [ "$CODE" != "200" ]; then
    bad "$label —— 上一次请求就不是 200（是 $CODE），这一条无从谈起"
    return
  fi
  local v; v="$(jget "$@")"
  if [ -z "$v" ]; then ok "$label"
  else bad "$label —— 应当是 null/不存在，实际是「$v」。★ 多半是「没样本」被兜成 0 分了"; fi
}

# native <路径> —— **只在开发机的 Git Bash 上转换**，盒子上是恒等变换。
#
# MSYS 会把「整个参数就是一个路径」的情况自动转成 Windows 路径（所以
# `-o /tmp/x` 能用），但 `file=@/tmp/x` 这种「参数里夹着一个路径」它不管，
# 原生 curl.exe 于是找不到文件：`(26) Failed to open/read local data`。
# 盒子上 `MSYSTEM` 是空的，这个分支不会进。
native() { if [ -n "${MSYSTEM:-}" ]; then cygpath -m "$1"; else printf '%s' "$1"; fi; }

# ★ 正文一律**先落成文件**再交给 curl（`--data-binary @文件`），不走命令行参数。
#   两个原因，第二个是硬的：
#   ① 正文里本来就有引号和换行，写文件省掉一层转义；
#   ② **开发机的 Git Bash 在 exec 原生 curl.exe 时会把参数从 UTF-8 转成
#      ANSI（这台机器上是 GBK）**——中文姓名、申诉理由、配置备注会被整个
#      转坏，服务端只回一句 `There was an error parsing the body`（400）。
#      `printf` 是 bash 内建、不经过 exec，所以写进文件的是正确的 UTF-8。
#      这一条**只在开发机上会踩**，但那正是我们要能先跑通的地方。
postj() { printf '%s' "$2" > "$WORK/body.json"
          http POST "$1" -H 'Content-Type: application/json' \
               --data-binary "@$(native "$WORK/body.json")"; }
putj()  { printf '%s' "$2" > "$WORK/body.json"
          http PUT  "$1" -H 'Content-Type: application/json' \
               --data-binary "@$(native "$WORK/body.json")"; }
# 正文已经在文件里（现造的配置快照），别再从 `$(cat …)` 过一遍。
postf() { http POST "$1" -H 'Content-Type: application/json' --data-binary "@$(native "$2")"; }
putf()  { http PUT  "$1" -H 'Content-Type: application/json' --data-binary "@$(native "$2")"; }

TERM_Q="year=$TERM_YEAR&half=$TERM_HALF"
# ★★ 合成标识每次运行都带一个随机后缀 —— **这个脚本必须能反复跑**。
#
#   固定学号的话，第二次跑就会撞上第一次留下的数据：名册导入原本该判
#   「名册外」的行会变成「已匹配」，成绩导入会整批判成「重复」，
#   零样本学生已经有记录了……于是第二遍满屏红字，而模块其实好好的。
#   一个必须「先把上次的数据删干净才能再跑」的验证脚本，
#   在盒子上就是不可用的（盒子连 `sqlite3` 命令都没有）。
#
#   加了后缀之后，每一次运行的数据都自成一摊，随便跑多少遍都是绿的；
#   清理仍然按前缀走（`M4TEST%` / `verify-m4%`），一次删干净。
NONCE="$(printf '%08X' $((RANDOM * 32768 + RANDOM)))"
CREATED_BY="verify-m4-$NONCE"
CLASS="M4-验证班-$NONCE"
# ★ 班级名是中文，URL 里必须百分号编码。两个理由：这是正确的 HTTP；
#   而且中文直接塞进 URL 参数，在开发机上会被 MSYS 转成 GBK（见下面 `native`）。
CLASS_Q="$("$PY" -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1]))' "$CLASS")"
#
#   ★★ 后缀**直接接**在学号后面，中间不加 `-` 之类的分隔符。这不是审美问题：
#      `norm_student_id()` 会把 `-_/\ ` 全部抹掉（`edge/normalize.py` 的
#      `_ID_SEPARATORS`），于是「存进名册的号」和「下次导入拿来匹配的号」
#      是不同的字符串——`M4TEST01-2BEF` 存下去，导入时归一化成 `M4TEST012BEF`，
#      **永远匹配不上**，整批成绩会安静地全判成「名册外」。
#      （真实学号是连续数字，碰不到这个；而且这是产品**正确**的行为——
#      同一个学号在不同系统里写成 `2023-001` / `2023 001` 时应该算同一个。
#      手工 `POST /students` 走的是原文、名册导入落的是归一化后的号，
#      两条路只有在**不含分隔符**时才重合。合成数据照做就不会踩。）
T01="M4TEST01$NONCE"; T02="M4TEST02$NONCE"; T03="M4TEST03$NONCE"
T05="M4TEST05$NONCE"; T07="M4TEST07$NONCE"
# 丁由导入建出来（名册外 → 新建），所以它也得是一个这次运行没见过的学号。
T04="M4TEST04$NONCE"
# ★ 这一条**故意不带后缀**：它要给 xlsx 那个「学号被存成数值」的用例当靶子，
#   所以必须是纯数字。它不落任何成绩记录（只走名册导入），因此重复运行
#   不会累积。撞上真实学号的概率极低，但**不为零**——所以 C 段先验一次
#   「这个名字是不是我们的」，不是就当场退出，绝不覆盖真人的姓名。
NUM="99990001"
NUM_NAME="验证学生庚"

if ! "$PY" -c 'import json, sys' >/dev/null 2>&1; then
  printf '\033[31m✗\033[0m 没有可用的 python3：%s\n' "$PY"
  printf '  本脚本靠它解析 JSON。换一个解释器：PY=/usr/bin/python3 bash web/verify-m4.sh\n'
  exit 1
fi

printf '\033[1mM4 · 学生库与评级 —— %s\033[0m\n' "$BASE"
info "验证数据一律是合成的：学号 M4TEST*、学期 ${TERM_YEAR}-$((TERM_YEAR + 1)) 学年 第${TERM_HALF}学期"
info "**不会碰任何真实学生的记录。**"

# ══════════════════════════════════════════════════════════════
sec "A. 状态与能力"
http GET /api/rating/status
at 200 "/api/rating/status 回 200（★ 模块不可用时**也是 200**，靠 available 字段说事）"

AVAILABLE="$(jget available)"
CAPS="$(jget capabilities)"
if [ "$AVAILABLE" = "true" ]; then
  ok "available = true"
  for cap in roster records rating explain appeal config import; do
    if printf '%s' "$CAPS" | grep -q "\"$cap\""; then ok "capability「$cap」在"
    else bad "capability 里没有「$cap」——前端那组门控 UI 会整片消失"; fi
  done
else
  bad "available = false —— 盒子上的评级后端没起来"
  info "  原因：$(jget reason)"
  info "  排障：journalctl -u gongzhi-web -n 100 --no-pager"
  info ""
  info "  ★ 降级也有一条契约要守：**纯列表接口安静返空（200 空表），"
  info "    问某一个与写接口显式 503**。先验这一条，再跳过其余："
  http GET /api/rating/students
  at 200 "降级时 /students 仍然 200"
  eq "0" "$(jlen students)" "降级时名册是空表，不是 503"
  http GET "/api/rating/ratings?$TERM_Q"
  at 200 "降级时 /ratings 仍然 200"
  postj /api/rating/students '{"student_id":"M4TEST-Z","name":"不该建出来"}'
  at 503 "降级时写接口显式 503（不是 200 也不是 500）"
  printf '\n\033[1m总账：%d 通过 / %d 失败 / %d 跳过\033[0m\n' "$PASS" "$FAIL" "$SKIP"
  printf '\033[31m模块不可用，后面的段落全部跳过。\033[0m\n'
  exit 1
fi
info "上限：单文件 $(( $(jget max_import_bytes) / 1048576 ))MB、单批 $(jget max_import_rows) 行"
info "现状：名册 $(jget stats students) 人、批次 $(jget stats imports) 个、冻结中的申诉 $(jget stats appeals_open) 条"

# ══════════════════════════════════════════════════════════════
CONFIG_SKIPPED=""
if [ "$CONFIG" = "0" ]; then
  CONFIG_SKIPPED="1"
  sec "B. 配置（CONFIG=0，跳过）"
  skipped "按环境变量跳过配置那一段（重复跑时少产生两个配置版本）"
else
  sec "B. 配置：改一版 → 旧版逐字节不动 → 权重和不为 1 会被拒"

  http GET /api/rating/config
  at 200 "读配置"
  CFG0_VER="$(jget version)"
  CFG0_ACADEMIC="$(jget config weights academic)"
  info "当前生效版本：$CFG0_VER（成绩权重 $CFG0_ACADEMIC）"

  # 原样存一份，Z 段照着它还原。
  "$PY" - "$RESP" > "$WORK/config0.json" <<'PY'
import json, sys
c = json.load(open(sys.argv[1], encoding="utf-8"))["config"]
json.dump({k: c[k] for k in ("weights", "position_scores", "award_scores",
                             "activity_points_per", "activity_cap", "verified_only")},
          sys.stdout, ensure_ascii=False)
PY

  # ① 改一版：权重换一套（和仍为 1.0），并打开 verified_only。
  cat > "$WORK/config1.json" <<'JSON'
{"weights": {"academic": 0.4, "position": 0.3, "activity": 0.2, "award": 0.1},
 "position_scores": {"presidium": 100, "minister": 70, "member": 40, "none": 0},
 "award_scores": {"national": 100, "provincial": 80, "school": 60, "college": 40, "none": 0},
 "activity_points_per": 15, "activity_cap": 100, "verified_only": true,
 "note": "verify-m4.sh 验证用（Z 段会改回来）"}
JSON
  putf /api/rating/config "$WORK/config1.json"
  at 200 "保存新一版配置"
  CFG1_VER="$(jget saved version)"
  if [ -n "$CFG1_VER" ] && [ "$CFG1_VER" != "$CFG0_VER" ]; then
    ok "版本号是新分配的：$CFG0_VER → $CFG1_VER（★ 客户端指定不了版本号）"
  else
    bad "版本号没变（$CFG1_VER）——两次保存撞了同一版，历史就回溯不了"
  fi
  eq "0.4" "$(jget config weights academic)" "新版本读回来是新权重"
  eq "true" "$(jget config verified_only)" "verified_only 打开（只算已核验记录）"

  # ② ★★ 旧的那一版必须**一个字节都没动**。
  http GET "/api/rating/config/versions/$CFG0_VER"
  if [ "$CODE" = "404" ]; then
    skipped "旧版 $CFG0_VER 不在版本表里（全新设备还没存过配置）——改版不变性改由下一段验"
  else
    at 200 "读得到旧版 $CFG0_VER"
    eq "$CFG0_ACADEMIC" "$(jget config weights academic)" \
       "★ 旧版 $CFG0_VER 的成绩权重还是 $CFG0_ACADEMIC（历史申诉指向的就是它）"
  fi

  # ③ 权重和不为 1.0 → 硬校验拒绝。不是「建议」。
  putj /api/rating/config '{"weights": {"academic": 0.5, "position": 0.3, "activity": 0.2, "award": 0.2}}'
  at 422 "四项权重之和 1.2 → 422 被拒（契约里是硬校验，不是「建议」）"
  # ⚠️ 只取 `msg`，**不打印整个 `detail`**：FastAPI 的 422 里带 `input`
  #    （提交的原文）。这里是权重无所谓，但学生接口上那个字段就是姓名和学号 ——
  #    仓里的路由专门用 `_field_problems()` 把 `input` 剥掉，就是为这个（PIPL）。
  WEIGHT_MSG="$(jget detail 0 msg)"
  if printf '%s' "$WEIGHT_MSG" | grep -q '权重'; then
    ok "回绝文案说清了原因：$WEIGHT_MSG"
  else
    bad "422 没给出可读的原因，老师只会看到一串校验错误：$WEIGHT_MSG"
  fi

  http GET /api/rating/config/versions
  at 200 "版本历史"
  info "  版本数：$(jlen versions)"
fi

# ══════════════════════════════════════════════════════════════
sec "C. 名册：建几个合成学生"
mk_student() {   # mk_student <学号> <姓名> <班级>
  postj /api/rating/students \
    "{\"student_id\":\"$1\",\"name\":\"$2\",\"class_name\":\"$3\",\"major\":\"验证专业\"}"
  at 201 "建学生 $1"
}
mk_student "$T01" "验证学生甲" "$CLASS"
mk_student "$T02" "验证学生乙" "$CLASS"
mk_student "$T03" "验证学生丙" "$CLASS"
mk_student "$T05" "验证学生戊" "$CLASS"

# ★ `$NUM` 是**唯一一个固定学号**（它要给 xlsx 的数值学号当靶子，必须是纯数字）。
#   建它之前先确认那个学号不是真人的 —— 撞上的概率极低，但这一条是
#   「绝不动真实数据」里唯一靠概率撑着的地方，把它验掉。
http GET "/api/rating/students/$NUM"
if [ "$CODE" = "200" ] && [ "$(jget student name)" != "$NUM_NAME" ]; then
  bad "学号 $NUM 已经属于另一个学生（不是本脚本的合成数据）——**立刻停手**"
  info "  本脚本要拿这个学号当「Excel 把它存成数值」的靶子。"
  info "  换一个学号重跑：NUM=<另一个 8 位纯数字> bash web/verify-m4.sh"
  exit 1
fi
mk_student "$NUM" "$NUM_NAME" "$CLASS"

# 同一学号再 POST 一次 = 更新，不是新建第二个。
postj /api/rating/students "{\"student_id\":\"$T01\",\"name\":\"验证学生甲\",\"major\":\"改过的专业\"}"
at 201 "同一学号再 POST = 更新"
http GET "/api/rating/students?query=$T01"
eq "1" "$(jlen students)" "★ 学号是自然键：更新之后名册里还是**一个人**"

# ══════════════════════════════════════════════════════════════
sec "D. ★★ 零样本：没有记录的学生，评级必须是 null，不是 0"
# ⚠️ `/ratings/{id}` 回的是 `{"rating": StudentRating, "explanation": […], …}` ——
#    「有没有样本」那一层（record_count / counted_count / rating / reason）
#    在 `StudentRating` 上，`total`/`grade` 在它里面那个 `CompositeRating` 上。
#    所以路径是 `rating rating total`，两层不是笔误。
http GET "/api/rating/ratings/$T05?$TERM_Q"
at 200 "读零样本学生的评级"
eq "0" "$(jget rating record_count)" "record_count = 0"
is_null "$T05 的 rating 不存在（★ 不是 0 分、不是 D 等）" rating rating total
info "  服务端给的理由：$(jget rating reason)"
if [ -n "$(jget rating reason)" ]; then ok "零样本时 reason 非空（界面拿它显示灰字）"
else bad "零样本时 reason 是空的——界面只能显示一个没有解释的空白"; fi

# 名单列表里同样不许出现 0 分。
http GET "/api/rating/ratings?$TERM_Q&class_name=$CLASS_Q"
at 200 "按班级列评级"
FIRST_NULL="$(jget ratings 0 rating)"
if [ -z "$FIRST_NULL" ]; then ok "列表接口里第一个学生的 rating 也是 null"
else info "  列表里第一个学生的 rating 非空（顺序不保证，这一条只作参考）"; fi

# ══════════════════════════════════════════════════════════════
sec "E. 名册导入（CSV）：名册外 → 新建 → 确认 → 进名册，且不产生成绩"
printf '学号,姓名\n%s,验证学生己\n' "$T07" > "$WORK/roster.csv"

http POST /api/rating/imports \
  -F "file=@$(native "$WORK/roster.csv");type=text/csv" -F "kind=roster" -F "created_by=$CREATED_BY"
at 201 "上传名册（★ 201 而不是 202：解析是同步的，回来时行已经在台面上了）"
ROSTER_ID="$(jget batch import_id)"
eq "1" "$(jget batch total_rows)" "解析出 1 行"
eq "unmatched" "$(jget rows 0 match_state)" "名册外的行判成 unmatched"
eq "pending" "$(jget rows 0 resolution)" "而且默认是 pending——不许自动采纳"
ROW0="$(jget rows 0 row_id)"

# 还有未决的行 → 确认必须被拒，且**一个字节都不写**。
postj "/api/rating/imports/$ROSTER_ID/confirm" '{}'
at 409 "未决时确认整批 → 409"
info "  回绝文案：$(jget detail error)"
http GET "/api/rating/students?query=$T07"
eq "0" "$(jlen students)" "★ 409 之后 $T07 **没有**进名册（不是「写了一半」）"

postj "/api/rating/imports/$ROSTER_ID/rows" \
  "{\"decisions\":[{\"row_id\":\"$ROW0\",\"resolution\":\"create\"}]}"
at 200 "把这一行处置成「当新生建档」"
eq "0" "$(jget counts pending)" "pending 归零"
postj "/api/rating/imports/$ROSTER_ID/confirm?confirmed_by=$CREATED_BY" '{}'
at 200 "确认整批"
http GET "/api/rating/students?query=$T07"
eq "1" "$(jlen students)" "$T07 进名册了"

http GET "/api/rating/students/$T07?$TERM_Q"
eq "0" "$(jlen records academic)" "★ 名册批次不产生任何成绩记录"

# ══════════════════════════════════════════════════════════════
sec "F. xlsx 导入 + 归一化留痕：Excel 把学号存成数字"
# 用标准库现造一份最小 xlsx（inlineStr，不依赖 openpyxl）。学号一格写成
# **数字 `$NUM.0`** —— 这是 Excel 把「学号」列当数值存时的真实长相，
# 也正是「不处理就会整列 miss」的那个坑（学号读出来带小数点尾巴，
# 与名册里的 `$NUM` 对不上，全班都判成「名册外」）。
"$PY" - "$WORK/num.xlsx" "$NUM" "$NUM_NAME" <<'PY'
import sys, zipfile

CT = '''<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
</Types>'''
RELS = '''<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>'''
WB = '''<?xml version="1.0" encoding="UTF-8"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
 xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>'''
WB_RELS = '''<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
</Relationships>'''


def cell(ref, text=None, number=None):
    if number is not None:
        return f'<c r="{ref}"><v>{number}</v></c>'
    return f'<c r="{ref}" t="inlineStr"><is><t>{text}</t></is></c>'


SHEET = ('<?xml version="1.0" encoding="UTF-8"?>'
         '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
         '<sheetData>'
         f'<row r="1">{cell("A1", "学号")}{cell("B1", "姓名")}</row>'
         f'<row r="2">{cell("A2", number=f"{sys.argv[2]}.0")}'
         f'{cell("B2", sys.argv[3])}</row>'
         '</sheetData></worksheet>')

with zipfile.ZipFile(sys.argv[1], "w", zipfile.ZIP_DEFLATED) as z:
    z.writestr("[Content_Types].xml", CT)
    z.writestr("_rels/.rels", RELS)
    z.writestr("xl/workbook.xml", WB)
    z.writestr("xl/_rels/workbook.xml.rels", WB_RELS)
    z.writestr("xl/worksheets/sheet1.xml", SHEET)
PY

http POST /api/rating/imports \
  -F "file=@$(native "$WORK/num.xlsx");type=application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" \
  -F "kind=roster" -F "created_by=$CREATED_BY"
at 201 "上传 xlsx"
NUM_ID="$(jget batch import_id)"
if [ "$(jget batch total_rows)" = "1" ]; then
  ok "xlsx 解析出 1 行（读得到第一个 sheet，认得表头）"
else
  bad "xlsx 没解析出行（total_rows=$(jget batch total_rows)）——表头或 sheet 读取坏了"
fi
eq "matched" "$(jget rows 0 match_state)" "★ 数字学号 $NUM.0 命中了名册里的 $NUM"
eq "$NUM.0" "$(jget rows 0 raw_student_id)" "原件里的原样值留着（界面要给老师看 raw → norm 对照）"
eq "true" "$(jget rows 0 normalized)" "★ 归一化**改变了**值，留痕为 true"
eq "$NUM" "$(jget rows 0 norm_student_id)" "★ 归一化后没有小数点尾巴——有的话这一行会变成「名册外」"
http DELETE "/api/rating/imports/$NUM_ID"
at 200 "丢掉这个批次（确认前可丢，连盘上的原件一起）"

# ══════════════════════════════════════════════════════════════
sec "G. 成绩导入：三种结局各自落库 / 不落库"
# 甲、乙：学号 + 姓名都对上 → matched
# 丙：学号对上、姓名不对  → name_mismatch（★ 绝不落库）
# 丁：学号不在名册里      → unmatched（★ 绝不落库）
printf '学号,姓名,成绩\n%s,验证学生甲,88\n%s,验证学生乙,76\n%s,验证学生丙X,90\n%s,验证学生丁,80\n' \
  "$T01" "$T02" "$T03" "$T04" > "$WORK/scores.csv"

http POST /api/rating/imports \
  -F "file=@$(native "$WORK/scores.csv");type=text/csv" -F "kind=scores" \
  -F "course_id=$COURSE" -F "year=$TERM_YEAR" -F "half=$TERM_HALF" -F "created_by=$CREATED_BY"
at 201 "上传成绩表"
IMP_ID="$(jget batch import_id)"
eq "4" "$(jget counts total)" "4 行"
eq "2" "$(jget counts matched)" "2 行双中 → matched"
eq "1" "$(jget counts name_mismatch)" "1 行学号中姓名不符 → name_mismatch"
eq "1" "$(jget counts unmatched)" "1 行名册外 → unmatched"
eq "2" "$(jget counts pending)" "★ 2 行待处置：双中的那 2 行自动接受，**不占 pending**"

info "  姓名不符那一行的说明（★ 姓名是打码的，PIPL）：$(jget rows 2 message)"

# ★ 未决的两行**绝不许**进真相表。
for sid in "$T03" "$T04"; do
  http GET "/api/rating/students/$sid?$TERM_Q"
  if [ "$CODE" = "404" ]; then
    ok "★ $sid 连名册都还没进（未决的行不许建人）"
  else
    eq "0" "$(jlen records academic)" "★★ $sid 的未决行**没有**落进 student_records"
  fi
done

# ★★ 双中的行**同样一行都不写** —— 确认之前，整批都不在真相表里。
#
#   计划里原本写的是「双中的行在解析时就先落成 UNVERIFIED，确认时整批刷成
#   VERIFIED」。**实现时改掉了**，理由很硬：`verified_only` 默认是 **False**，
#   未确认的行一旦进了真相表，就会**在默认配置下被计入评级** —— 老师还没
#   复核就看到一个含未复核数据的分数；批次若永远不确认，那些行就永久计分。
#   那正是「静默接受」，也正是这套设计要防的事。
#
#   改完之后「确认是导入**唯一**的写点」是**字面为真**的，可观测性也没丢：
http GET "/api/rating/students/$T01?$TERM_Q"
eq "0" "$(jlen records academic)" "★★ 双中的行也没落库——确认之前一行都不写"
http GET "/api/rating/ratings/$T01?$TERM_Q"
eq "0" "$(jget rating record_count)" "甲名下 0 条记录（解析结果只在 import_rows 里）"
is_null "★★ 于是甲仍然是**零样本**——不是 0 分，也不是 D 等" rating rating total
info "  ← 这是「导完一个班、评级还是 0」那个坑的另一面：宁可说没有，也不给假数字。"

# 未决时确认 → 409，且什么都不写。
postj "/api/rating/imports/$IMP_ID/confirm" '{}'
at 409 "未决时确认整批 → 409"
COUNT_HINT="$(jget detail hint)"
if printf '%s' "$COUNT_HINT" | grep -q '处置' \
   && printf '%s' "$COUNT_HINT" | grep -q '确认'; then
  ok "hint 说清了去哪儿、做什么：$COUNT_HINT"
else
  bad "409 的 hint 没说清老师该做什么（要提到「处置」和「确认」）：$COUNT_HINT"
fi
info "  ⚠️ 计数是写在 **hint 的文字**里的，不是结构化字段——「确认本批」按钮的"
info "     disabled 读的是 `GET /imports/{id}` 的 `counts.pending`，前端不从 409 里抠。"
http GET "/api/rating/students/$T03?$TERM_Q"
eq "0" "$(jlen records academic)" "★★ 409 之后丙名下**还是** 0 条记录"

# ══════════════════════════════════════════════════════════════
sec "H. 逐行处置 + 确认整批 → 一律已核验 → 评级不再是零样本"
http GET "/api/rating/imports/$IMP_ID"
R2="$(jget rows 2 row_id)"; R3="$(jget rows 3 row_id)"
postj "/api/rating/imports/$IMP_ID/rows" \
  "{\"decisions\":[{\"row_id\":\"$R2\",\"resolution\":\"accept\"},{\"row_id\":\"$R3\",\"resolution\":\"create\"}]}"
at 200 "处置两行：姓名不符以学号为准（accept）、名册外当新生建档（create）"
eq "0" "$(jget counts pending)" "pending 归零"

postj "/api/rating/imports/$IMP_ID/confirm?confirmed_by=$CREATED_BY" '{}'
at 200 "确认整批"
http GET "/api/rating/imports/$IMP_ID"
eq "confirmed" "$(jget batch state)" "批次状态 confirmed"

for sid in "$T01" "$T02" "$T03"; do
  http GET "/api/rating/students/$sid?$TERM_Q"
  eq "verified" "$(jget records academic 0 verification)" "★ $sid 的记录一次性置成 verified"
done
http GET "/api/rating/students/$T04?$TERM_Q"
eq "verified" "$(jget records academic 0 verification)" "★ 丁（导入时新建的）也是 verified"

http GET "/api/rating/ratings/$T01?$TERM_Q"
eq "true" "$(jget rating rating verified_only)" "评级是按 verified_only=true 算的"
eq "1" "$(jget rating counted_count)" "★ 甲现在有 1 条计入的记录"
if [ -n "$(jget rating rating total)" ]; then
  ok "★★ 甲不再是零样本了：总分 $(jget rating rating total)（$(jget rating rating grade)）"
else bad "确认之后甲仍然是零样本——整批置 VERIFIED 没生效"; fi
info "  解释（服务端产出，前端原样渲染）："
jget explanation | head -c 400
printf '\n'

# ══════════════════════════════════════════════════════════════
sec "I. ★★ duplicate：界面说「覆盖」，就必须真的覆盖"
# 同一学期同一门课再导一次，分数改掉。
printf '学号,姓名,成绩\n%s,验证学生甲,95\n' "$T01" > "$WORK/again.csv"
http POST /api/rating/imports \
  -F "file=@$(native "$WORK/again.csv");type=text/csv" -F "kind=scores" \
  -F "course_id=$COURSE" -F "year=$TERM_YEAR" -F "half=$TERM_HALF"
at 201 "重导同一门课"
DUP_ID="$(jget batch import_id)"
eq "duplicate" "$(jget rows 0 match_state)" "★ 判成 duplicate"
info "  给老师的说明：$(jget rows 0 message)"
DROW="$(jget rows 0 row_id)"
postj "/api/rating/imports/$DUP_ID/rows" \
  "{\"decisions\":[{\"row_id\":\"$DROW\",\"resolution\":\"accept\"}]}"
at 200 "选「接受」= 覆盖"
postj "/api/rating/imports/$DUP_ID/confirm?confirmed_by=$CREATED_BY" '{}'
at 200 "确认这一批"

http GET "/api/rating/students/$T01?$TERM_Q"
eq "1" "$(jlen records academic)" "★★ 甲这门课**只有一条**成绩（不是两条）"
eq "95.0" "$(jget records academic 0 score_100)" "★★ 而且是新的 95，不是旧的 88"
info "  ← 这一条钉的是一个真出现过的缺陷：只插不删会让同一门课留下两条成绩，"
info "    学科均分被悄悄拉偏，两条记录看上去都正常，哪儿都不报错。"

# ══════════════════════════════════════════════════════════════
sec "J. 一条未核验记录 + verified_only：**有记录，但依然没有样本**"
postj "/api/rating/students/$T05/records" \
  "{\"kind\":\"academic\",\"term\":{\"year\":$TERM_YEAR,\"half\":$TERM_HALF},\"fields\":{\"course_id\":\"$COURSE\",\"score_100\":70},\"source\":\"teacher\"}"
at 201 "逐条补录一条成绩（老师手录的，此刻是 unverified）"
REC_ID="$(jget record record_id)"
eq "unverified" "$(jget record verification)" "它落成 unverified"
http GET "/api/rating/ratings/$T05?$TERM_Q"
eq "1" "$(jget rating record_count)" "戊名下**有** 1 条记录"
eq "0" "$(jget rating counted_count)" "★ 但计入的是 0 条（verified_only 只看已核验的）"
is_null "★★ 于是仍然是「没有样本」——不是 0 分，也不是 D 等" rating rating total
info "  ← 这是最阴的一种：有记录却没样本。兜个 0 分在这儿看起来**特别合理**。"

# ══════════════════════════════════════════════════════════════
sec "K. 申诉：发起即冻结 → 冻结期不许删记录 → 裁决 → 解冻"
postj /api/rating/appeals \
  "{\"student_id\":\"$T01\",\"term\":{\"year\":$TERM_YEAR,\"half\":$TERM_HALF},\"reason\":\"验证用：学生对学科成绩有异议\",\"filed_by\":\"$CREATED_BY\"}"
at 201 "代学生发起申诉"
APL_ID="$(jget appeal appeal_id)"
eq "open" "$(jget appeal state)" "新申诉是 open"

http GET "/api/rating/ratings/$T01?$TERM_Q"
eq "true" "$(jget rating rating disputed)" "★★ 评级立刻被冻结：disputed = true"
eq "$APL_ID" "$(jget rating rating appeal_id)" "并指回是哪一条申诉"

http GET "/api/rating/appeals/$APL_ID"
at 200 "申诉详情"
if [ -n "$(jget appeal disputed_rating total)" ]; then
  ok "★★ 冻结快照在：$(jget appeal disputed_rating total)（学生提出异议那一刻的数字）"
else
  bad "申诉详情里没有 disputed_rating 快照——「那时候是多少」永远答不出来了"
fi
if [ -n "$(jget current rating total)" ]; then
  ok "当前评级也在：$(jget current rating total)（与快照**并排**显示，不混成一个数）"
else
  info "  当前评级为空（此刻甲没有计入的记录）"
fi
if [ -n "$(jget disputed_config version)" ]; then
  ok "快照记的那一版配置也在：$(jget disputed_config version)"
else
  bad "没有 disputed_config——「那时候是这么算的」答不出来"
fi

# ★ 冻结期间删除该生该学期的记录 → 拒绝。这是「挂了申诉又删记录会与快照分叉」的缓解措施。
http GET "/api/rating/students/$T01?$TERM_Q"
DEL_ID="$(jget records academic 0 record_id)"
http DELETE "/api/rating/records/$DEL_ID"
at 409 "★★ 冻结期间删记录被拒（★ 要先裁决申诉）"
info "  回绝文案：$(jget detail error)"
http GET "/api/rating/students/$T01?$TERM_Q"
eq "1" "$(jlen records academic)" "被拒之后记录还在（没有「删了一半」）"

postj "/api/rating/appeals/$APL_ID/resolve" \
  "{\"state\":\"upheld\",\"resolved_by\":\"$CREATED_BY\",\"resolution_note\":\"验证用：维持原评级\"}"
at 200 "裁决"
http GET "/api/rating/ratings/$T01?$TERM_Q"
eq "false" "$(jget rating rating disputed)" "★★ 裁决之后解冻：disputed = false"

http DELETE "/api/rating/records/$DEL_ID"
at 200 "★ 解冻之后同一条记录能删了（解冻是真的生效）"
http GET "/api/rating/ratings/$T01?$TERM_Q"
is_null "删掉之后甲又回到零样本（仍然是 null，不是 0）" rating rating total

# 同一名学生再发一条 → 必须还能发（终态不是「这条学生永久锁死」）。
postj /api/rating/appeals \
  "{\"student_id\":\"$T01\",\"term\":{\"year\":$TERM_YEAR,\"half\":$TERM_HALF},\"reason\":\"验证用：第二条\"}"
at 201 "同一学生同一学期可以再发起一条申诉"
LATE_ID="$(jget appeal appeal_id)"
postj "/api/rating/appeals/$LATE_ID/resolve" '{"state":"rejected"}'
at 200 "把它裁决掉（不留悬挂的冻结）"

# ══════════════════════════════════════════════════════════════
if [ -n "$CONFIG_SKIPPED" ]; then
  sec "Z. 配置还原（B 段跳过了，无需还原）"
  skipped "CONFIG=0，没改过配置"
else
  sec "Z. 配置还原 —— 并**断言**确实还原了"
  putf /api/rating/config "$WORK/config0.json"
  at 200 "把配置写回原样"
  http GET /api/rating/config
  eq "$CFG0_ACADEMIC" "$(jget config weights academic)" \
     "★ 成绩权重回到 $CFG0_ACADEMIC（这台设备上所有学生的分数因此没被改动）"
  info "  现在的生效版本：$(jget version)（原版本 $CFG0_VER 仍然在历史里，一个字节没动）"
  info "  ⚠️ 每跑一次这个脚本会多两个配置版本。这是**设计使然**（版本不可变），"
  info "     不是垃圾；重复跑用 CONFIG=0 可以不再增加。"
fi

# ══════════════════════════════════════════════════════════════
if [ "$KEEP" = "0" ]; then
  sec "清理：丢掉本脚本造的导入批次（学生仍在）"
  for iid in "$ROSTER_ID" "$IMP_ID" "$DUP_ID"; do
    http DELETE "/api/rating/imports/$iid"
    [ "$CODE" = "200" ] && ok "丢掉批次 ${iid:0:8}…" || info "  批次 ${iid:0:8}… 回 $CODE（已确认的批次不许丢，符合预期）"
  done
else
  sec "保留：本脚本造的东西都留着（KEEP=1）"
  info "合成数据留在库里，正是为了能当场打开界面看："
  info "  $BASE/rating → 学期选 ${TERM_YEAR}-$((TERM_YEAR + 1)) 第${TERM_HALF}学期 → 班级「$CLASS」"
  info "  重导一次成绩，看复核台面上 已匹配/姓名不符/名册外/重复 四种结局"
fi

sec "清理配方（**脚本不替你动库**——删数据是运维决定）"
info "只删本脚本造的合成数据，一条真实的都不碰。跑过几遍就多几摊，"
info "但学号都带同一批前缀，下面这一段一次全清："
info ""
info "  cd $APP_DIR && ./venv/bin/python - <<'EOF'"
info "  import sqlite3"
info "  c = sqlite3.connect('data/kb.sqlite3')"
info "  ids = ('M4TEST%', '99990001')"
info "  for q in ('DELETE FROM rating_appeals  WHERE student_id LIKE ?',"
info "            'DELETE FROM student_records WHERE student_id LIKE ?',"
info "            'DELETE FROM students        WHERE student_id LIKE ?'):"
info "      for i in ids: c.execute(q, (i,))"
info "  c.execute('DELETE FROM import_rows    WHERE import_id IN'"
info "            ' (SELECT import_id FROM import_batches WHERE created_by LIKE ?)', ('verify-m4%',))"
info "  c.execute('DELETE FROM import_batches WHERE created_by LIKE ?', ('verify-m4%',))"
info "  c.commit()"
info "  EOF"
info ""
info "  ★ 顺序是有意的：申诉和记录先于学生删，否则学生那一句会被外键挡住。"
info "  ★ 盘上的原件在 data/imports/ —— 批次行删了它不会自己走，还要手动删；"
info "    KEEP=0 跑一次则由服务端把原件连批次一起删掉，那样最干净。"
info "  ★ 配置版本删不掉，也**不该**删——历史申诉指向它们（这正是版本不可变的用处）。"

sec "本脚本不覆盖的几项（交给人）"
info "1) 重启回归（要 sudo）："
info "     sudo systemctl restart gongzhi-web     # ★ 不能超时：两个 worker 串行停 = 60s < 70s"
info "     sleep 3; curl -s $BASE/api/rating/status | head -c 200   # available 应当仍为 true"
info "     curl -s \"$BASE/api/rating/ratings?$TERM_Q\" | head -c 200  # 记录还在（在 SQLite 里）"
info "2) 前端走一遍（必做，脚本证明不了版式）："
info "     $BASE/rating → 五个分页签逐个点开；★ 重点看**零样本那一行显示的是"
info "     灰字「暂无记录——无法评级」而不是 0.00 分**；展开一行看四维分解与解释文字；"
info "     导入页拖一份自己的 CSV，四种结局各处置一次，确认按钮在还有待处置时为灰。"
info "3) 真实规模：拿一份**真班级**的导出表（几十行）按 §2 走一遍导入 → 复核 → 确认，"
info "     看评级分布是否离谱。★ 真实数据只在这一步用，且用完把批次丢掉。"
info "4) 校方标定：配置页那套赋分与权重必须由校方拍板；脚本只证明它算得对、"
info "     改得可回溯，证明不了它**合理**。"

printf '\n\033[1m总账：%d 通过 / %d 失败 / %d 跳过\033[0m\n' "$PASS" "$FAIL" "$SKIP"
if [ "$FAIL" -gt 0 ]; then
  printf '有失败项。排障起点：journalctl -u gongzhi-web -n 100 --no-pager\n'
  exit 1
fi
exit 0
