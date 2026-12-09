#!/bin/bash
# M2 · 教案模块端到端验证 —— **在盒子上跑，不是开发机。**
#
#   ssh inspur@gongzhi
#   cd /home/inspur/gongzhi && bash web/verify-m2.sh
#
# 它做的事，**只有这些**：
#   · 往我们自己的 `/api/lesson/*` 与 `/api/kb/*` 发请求
#   · 必要时现造一套**自己写的**教学资料（大纲 + 讲义 + 课件）传进知识库
#   · 在 `$WORK`（mktemp，退出即删）里造中间文件
# **不 sudo、不装东西、不重启服务、不碰厂商的任何服务和容器。**
#
# ⚠️ 跑一次要花**真钱**：每周教案是一次云端调用（约 14 500 输入 token），
#    整门课规划又一次。默认 WEEKS=3，连规划一共 4 次。WEEKS=16 就是 17 次、
#    十几分钟。**别随手加大，也别在没确认账号额度时跑。**
#
# 环境变量：
#   BASE=     服务地址，默认 http://127.0.0.1:8000
#   COURSE=   测试用的课程名，默认「验证课程」（和 verify-m1.sh 用同一门，
#             于是 M1 传过的教材/扫描件会被复用，接地更真实）
#   WEEKS=    逐周生成跑几周，默认 3
#   PLAN_WEEKS=  整门课规划按几周做，默认 6
#   DEEP=0    跳过「删掉第 2 周重生成第 4 周」那一段（它多花 2 次云端调用）
#   KEEP=0    跑完把**本脚本生成的教案与规划**删掉（不删知识库的资料）
set -uo pipefail   # ★ 刻意不用 -e：一项失败要继续跑完，最后给总账

BASE="${BASE:-http://127.0.0.1:8000}"
APP_DIR="${APP_DIR:-/home/inspur/gongzhi}"
COURSE="${COURSE:-验证课程}"
SECRET_COURSE="${SECRET_COURSE:-${COURSE}（密级样例）}"
WEEKS="${WEEKS:-3}"
PLAN_WEEKS="${PLAN_WEEKS:-6}"
DEEP="${DEEP:-1}"
# REUSE=1（默认）：要验的那几周**已经有教案**就不重新入队，直接验现有结果。
# ★ 有它才敢重复跑这个脚本：一次 16 周的重跑是 16 次云端调用、十几分钟，
#   而验证脚本天生要被反复跑（改一处代码就想再确认一遍）。
#   代价是「一次入队 N 周 → 202」那条断言会被跳过——那是**如实跳过**，不是静默通过。
REUSE="${REUSE:-1}"
KEEP="${KEEP:-1}"
PY="${PY:-python3}"
export PYTHONIOENCODING=utf-8   # ★ 同 verify-m1.sh：不设它，C locale 下打印中文会抛异常，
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
# ★ 这些和 verify-m1.sh 里的是**故意重复**的，不抽公共库：
#   这两个脚本的唯一用途是**在盒子上单独跑起来**（可能只 scp 其中一个过去），
#   抽库会多一个「找不到 common.sh」的失败模式。重复的代价远小于它。
CODE=""
http() {   # http METHOD PATH [curl 附加参数...]
  local method="$1" path="$2"; shift 2
  CODE="$(curl -sS -o "$RESP" -w '%{http_code}' --max-time 180 \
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

count_lines() { wc -l < "$1" | tr -d ' '; }

# 「把这门课的规划与教案清干净」的配方。**打印给人看，脚本自己不动库**——
# 删规划是运维动作，不是验证脚本该替人做的决定。
#
# ⚠️ 这两条都写错过，都是**照着做会立刻报错**的那种：
#   1. 库名是 `data/kb.sqlite3`，不是 `data/gongzhi.db`（后者根本不存在）
#   2. 盒子上**没有 `sqlite3` 命令**（最小安装，而我们不许往上装东西），
#      得借 venv 里的 python —— 它的标准库自带 sqlite3 模块
# 所以这里的配方用 venv/bin/python，SQL 里用 `?` 占位符（省掉引号嵌套），
# 课程号从 `sys.argv[1]` 传进去。
reset_recipe() {
  info "  清干净这门课的规划与教案（**只对验证课程做**；规划删掉才能重新生成）："
  info "    cd $APP_DIR && ./venv/bin/python -c 'import sqlite3,sys"
  info "    c = sqlite3.connect(\"data/kb.sqlite3\")"
  info "    for q in (\"DELETE FROM course_plans WHERE course_id=?\","
  info "              \"DELETE FROM lessons WHERE course_id=?\","
  info "              \"DELETE FROM lesson_jobs WHERE course_id=?\"):"
  info "        c.execute(q, (sys.argv[1],))"
  info "    c.commit()' $CID"
}

# 轮询一个 job 到终态。结果：JOB_STATE / JOB_ERR（错误原因）
wait_job() {   # wait_job <job_id> <超时秒>
  local jid="$1" limit="${2:-300}" deadline state
  deadline=$(( $(date +%s) + limit ))
  JOB_STATE=""; JOB_ERR=""
  while :; do
    http GET "/api/lesson/jobs/$jid"
    state="$(jget job state)"
    case "$state" in
      succeeded|failed) JOB_STATE="$state"; JOB_ERR="$(jget job error)"; return 0 ;;
    esac
    if [ "$(date +%s)" -gt "$deadline" ]; then
      JOB_STATE="timeout"; JOB_ERR="等了 ${limit} 秒还没结束（最后一次读到：${state:-取不到}）"
      return 0
    fi
    printf '\r    任务 %s：%s…' "${jid:0:8}" "${state:-排队中}"
    sleep 3
  done
}

if ! "$PY" -c 'import json, sys' >/dev/null 2>&1; then
  printf '\033[31m✗\033[0m 没有可用的 python3：%s\n' "$PY"
  printf '  本脚本靠它解析 JSON。换一个解释器：PY=/usr/bin/python3 bash web/verify-m2.sh\n'
  exit 2
fi

printf '\n\033[1mM2 教案模块验证\033[0m（WEEKS=%s，要花 %s 次云端调用）\n' \
       "$WEEKS" "$((WEEKS + 1))"

# ── A. 服务与就绪 ──────────────────────────────────────────────
sec "A. 服务与就绪（教案可用性与知识库必须一致）"

http GET /api/kb/status
KB_OK="$([ "$(jget available)" = "true" ] && echo 1 || echo 0)"
if [ "$KB_OK" = "0" ]; then
  bad "知识库不可用，教案必然也不可用 —— 后面的检查全部无意义"
  info "原因：$(jget reason)"
  info "★ 教案复用知识库的检索（这是设计如此）。先修知识库：bash web/verify-m1.sh"
  printf '\n\033[1m总账：%d 通过 / %d 失败 / %d 跳过\033[0m\n' "$PASS" "$FAIL" "$SKIP"
  exit 1
fi
ok "知识库 available = true"

T0="$(date +%s%N)"
http GET /api/lesson/status
MS=$(( ($(date +%s%N) - T0) / 1000000 ))
if [ "$CODE" = "200" ] && [ "$(jget available)" = "true" ]; then
  ok "/api/lesson/status 200，available = true（${MS}ms）"
else
  bad "/api/lesson/status：HTTP $CODE / available = $(jget available)"
  info "原因：$(jget reason)"
  info "★ 看 journalctl -u gongzhi-web；教案后端是 interfaces/lesson_service.py 里包的 edge/lesson.py"
  printf '\n\033[1m总账：%d 通过 / %d 失败 / %d 跳过\033[0m\n' "$PASS" "$FAIL" "$SKIP"
  exit 1
fi

FMT="$(jget formats)"
case "$FMT" in
  *markdown*) ok "导出格式里有 markdown（零依赖，渲染库没装也能用）：$FMT" ;;
  *)          bad "导出格式里没有 markdown：$FMT —— 它不该依赖任何第三方库" ;;
esac
info "capabilities = $(jget capabilities)"
info "一次批量上限 = $(jget max_weeks_per_batch) 周"

# 概览页与应用自相矛盾是老问题（M1 也查了知识库那一栏）
http GET /api/status
LE="$(jget modules | "$PY" -c '
import json,sys
try: mods = json.load(sys.stdin)
except Exception: sys.exit(0)
print(next((m.get("status","") for m in mods if m.get("id")=="lesson"), ""))
' 2>/dev/null)"
if [ "$LE" = "ready" ]; then ok "概览页「课前教案」= ready（与教案页一致）"
else bad "概览页「课前教案」= '${LE:-取不到}'，应为 ready（web/backend/status.py）"; fi

# ── B. 找一门有资料的课 ────────────────────────────────────────
sec "B. 找一门有资料的课（教案的接地靠它）"

http GET /api/kb/courses
CID="$("$PY" - "$RESP" "$COURSE" <<'PY'
import json,sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
for c in d.get("courses", []):
    if c.get("name") == sys.argv[2]:
        print(c["course_id"]); break
PY
)"

if [ -n "$CID" ]; then
  info "复用已有课程「$COURSE」（$CID）"
else
  # ★★ 为什么造的是**一套**资料、而不是一份大纲 —— 第一版只造了一份约 700 字的
  #    大纲，切出来 **2 块**，在干净盒子上第一次跑就塌了：教案的每一周都是
  #    「先检索资料 → 再让模型写」，检索不到支撑该周的块，模型会**如实拒答**
  #    （`INSUFFICIENT_REPLY`），整门课规划任务当场 `failed`，C–G 段全跟着挂。
  #    它之前能跑通，只是因为默认课程「验证课程」在 verify-m1.sh 里已经攒了
  #    6 份资料（6 块）—— 换个干净盒子、或换个 COURSE 名，立刻就露馅。
  #    所以这里造三份、约 8 块，覆盖到第 5 章，让默认的 C（PLAN_WEEKS=6）与
  #    D（WEEKS=3~4）在**全新盒子**上也能真验完。
  # ⚠️ 内容必须**不含密级标记**：这些块会进脱敏闸门（`LESSON_POLICY.refuse_on`），
  #    出现「内部资料」字样整个生成会被拒 —— 那正是 H 段专门在验的事，
  #    别在这里误触发。
  # ⚠️ 一次 POST 可以传多份（上传路由的 `files` 就是 list），但 `kind` 是**单个**
  #    表单字段、对本次所有文件生效，所以分两次发：大纲（syllabus）一次，
  #    讲义 + 课件（lecture_note）一次。
  info "课程「$COURSE」还不存在，现造一套教学资料传上去（大纲 + 讲义 + 课件）"
  cat > "$WORK/教学大纲.txt" <<'TXT'
《编译原理》教学大纲

课程性质：专业核心课，48 学时，3 学分。

第一章 引论
介绍编译程序的结构、编译过程的主要阶段（词法分析、语法分析、语义分析、
中间代码生成、代码优化、目标代码生成），以及编译程序与解释程序的区别。

第二章 词法分析
词法分析的任务是把源程序的字符流组织成记号序列。核心内容是词素与记号的
关系、正则表达式与有限自动机（NFA、DFA）的等价性、贪心最长匹配原则，
以及符号表登记、跳过空白与注释等杂务。

第三章 语法分析
上下文无关文法、推导与语法树、二义性及其消除。自顶向下分析中的递归下降
与 LL(1) 分析法，自底向上分析中的 LR(0)、SLR 与 LALR 分析法。

第四章 语义分析与中间代码
属性文法、语法制导翻译、类型检查。常见中间表示形式：三地址码、四元式、
抽象语法树。局部优化的几种基本手段。

第五章 代码优化与目标代码生成
基本块与流图、常见的循环优化、寄存器分配的基本方法。
TXT
  # 讲义：逐章展开正文。★ 这一份是「每周都检索得到东西」的主力 ——
  # 大纲只有标题级信息，模型拿它写不出某一周的教案。
  cat > "$WORK/讲义-第一至三章.txt" <<'TXT'
《编译原理》讲义 · 第一章 引论

一、什么是编译程序
编译程序是把一种语言（源语言）书写的程序翻译成另一种语言（目标语言）程序的
程序。源语言通常是高级语言，目标语言通常是汇编语言或机器语言。与解释程序
的区别在于：编译程序在运行前一次性完成翻译，产出独立的目标程序；解释程序
逐句翻译并立即执行，不产出独立目标程序。两者的分界线在实践中并不绝对，
Java 就是先编译成字节码、再由虚拟机解释或即时编译执行。

二、编译过程的主要阶段
1. 词法分析：把源程序的字符流组织成记号（Token）序列，识别标识符、关键字、
   常数、运算符与界符。
2. 语法分析：按文法规则把记号序列组织成语法树，判断结构是否合法。
3. 语义分析：检查类型匹配、变量声明与使用的一致性，收集类型信息。
4. 中间代码生成：产出与机器无关的中间表示，常见形式有三地址码、四元式、
   抽象语法树。
5. 代码优化：在不改变程序语义的前提下改进中间代码，提高运行效率或减小体积。
6. 目标代码生成：把中间代码映射到具体机器的指令与寄存器上。
符号表管理贯穿以上各个阶段；出错处理也贯穿全程。

三、为什么要学分阶段
分阶段的价值在于**可移植性与可维护性**：把前端（词法、语法、语义、中间代码）
与后端（优化、目标代码）分开，换一台机器只需重写后端，换一门语言只需重写前端。
常见的做法是把中间表示当作契约，前端后端各自独立演化。

《编译原理》讲义 · 第二章 词法分析

一、词法分析的任务
把源程序的字符流切分成记号序列。词法分析器通常还要承担一些杂务：跳过空白
字符与注释、把标识符登记进符号表、把常数转换成内部表示、记录行号以便报错。

二、词素与记号
记号是语法分析的基本单位，形如「类别 + 属性」。词素是源程序中实际出现的
字符串。例如在 int count = 0; 里，count 这个字符串是词素，它的记号是
「标识符，指向符号表表项」。

三、正则表达式与有限自动机
正则表达式是描述词素模式的工具；有限自动机是识别它们的机器模型。两者等价
（Kleene 定理）：任何一个正则表达式都存在一台识别同一语言的有限自动机。
实践中的做法是：先用正则表达式描述每一类记号的模式，再自动构造 NFA，
最后用子集构造法把 NFA 确定化成 DFA，并最小化。DFA 是词法分析器运行时
真正执行的形态。

四、贪心最长匹配与回溯
拿到一个词素时，词法分析器按**最长匹配**原则吃字符：例如在识别到 < 之后，
还要看下一个字符是不是 =，以决定返回 < 还是 <=。若最长匹配之下仍然失败，
才按次长匹配回溯；再失败就报词法错误。判断「还能不能继续吃」依赖前瞻，
DFA 的状态转移表天然支持这种前瞻。

五、常见易错点
把「正则表达式能描述的模式」与「文法能描述的结构」混为一谈 —— 括号配对、
嵌套结构不是正则语言，用词法分析器去数括号一定出错，那是语法分析的事。

《编译原理》讲义 · 第三章 语法分析

一、上下文无关文法
四元组（非终结符、终结符、产生式、开始符号）。推导是从开始符号出发、反复用
产生式右部替换左部的过程；语法树把推导过程画成了树。若一个句子存在两棵
不同的语法树，该文法就是二义性的。

二、自顶向下分析
从开始符号出发试图推导出输入串。递归下降分析法为每个非终结符写一个过程，
实现简单、报错信息友好，是很多手写编译器的选择。LL(1) 分析法要求文法
无左递归、无公共左因子，用一张预测分析表驱动：表项由 FIRST 集与 FOLLOW 集
算出。

三、自底向上分析
从输入串出发试图归约到开始符号。LR 分析法用状态栈与符号栈驱动，能处理的
文法类比 LL 更广（LR(0) 子集）。SLR 在 LR(0) 项目集规范族上按 FOLLOW 集
解决冲突；LALR 合并同心项目集，压缩状态数，是 yacc/bison 的默认选择。

四、二义性与冲突的消除
改写文法（消除左递归、提取公共左因子）、规定运算符优先级与结合性、
或在冲突时默认移进（shift）—— 最后一种是工程妥协，会改变语言的实际语义，
必须写进文档。
TXT
  # 课件要点：第四、五章。单独一份是因为**分块**是按正文长度切的 ——
  # 把五章塞进一份讲义，第四、五章的内容会被切碎在前面的块里，
  # 第 4 周的检索命中率反而低。
  cat > "$WORK/课件要点-第四至五章.txt" <<'TXT'
《编译原理》课件要点 · 第四章 语义分析与中间代码

一、为什么要语义分析
语法分析只能保证**结构**合法。int x; x = "hello"; 结构完全正确，语义不成立。
语义分析要做的事包括：类型检查、变量必须先声明后使用、函数调用的实参
个数与类型匹配、return 语句与函数返回类型一致、break/continue 出现在
循环或 switch 内。

二、属性文法与语法制导翻译
为文法符号挂上属性，为产生式挂上语义规则。属性分两类：综合属性由子节点
算出、沿语法树向上传递；继承属性由父节点或左兄弟算出、向下传递。
S 属性定义只含综合属性，可以自底向上一遍算完；L 属性定义允许继承属性但
限制其来源，适合自顶向下的深度优先遍历。语法制导翻译就是在语法分析的同时
按这些规则求值、并顺带产出中间代码。

三、类型检查
类型系统可以用类型表达式刻画：基本类型、数组类型构造器、指针、函数类型。
类型等价有两种判定：结构等价（两个类型的构造过程一致即等价）与名字等价
（必须同名）。类型转换分为隐式（自动）与显式（强制）两种，隐式转换的
插入点要记在中间代码里，否则后端生成的指令会出错。

四、常见中间表示
1. 三地址码：每条指令最多一个运算符、三个地址（两个操作数、一个结果）。
   形如 t1 = b * c 或 a[i] = b。地址可以是变量名、常数或编译器生成的临时变量。
2. 四元式：把三地址码写成（运算符，操作数1，操作数2，结果）的统一表项，
   便于在表里随机定位与回填。
3. 抽象语法树：保留结构信息，便于做树上的重写与优化。
选择哪种表示取决于后端：要配合优化器就选四元式，要做源到源改写就选语法树。

五、局部优化手段
常量折叠（编译期算出 2*3 得 6）、常量传播（把已知为常数的变量直接用常数
替换）、公共子表达式消除（同一表达式只算一次、后续复用）、复写传播、
死代码消除（结果从不被使用且无副作用的语句可以删掉）。

《编译原理》课件要点 · 第五章 代码优化与目标代码生成

一、基本块与流图
基本块是一段顺序执行、只有一个入口和一个出口的语句序列；入口是第一条语句，
出口是最后一条。划分算法：先找所有入口语句（第一条语句、跳转目标、
跳转语句的下一条），再按入口切分。把基本块作为节点、跳转关系作为有向边，
就得到控制流图（CFG）。**循环**在流图上表现为强连通子图，是优化的重点。

二、常见循环优化
1. 循环不变代码外提：循环体内值不变的表达式提到循环外只算一次。
2. 强度削弱：把循环内的乘除换成加减，例如把 i*4 换成累加 4 的指针推进。
3. 删除归纳变量：只用于控制循环次数的变量若不另有用途，可以去掉。
4. 循环展开：牺牲代码体积换减少分支开销。

三、数据流分析
到达定值分析回答「某点上的变量可能由哪些赋值语句定义」；活跃变量分析
回答「某变量在某点上之后是否还会被用到」。前者用于常量传播与死代码消除，
后者用于寄存器分配。两者的求解都是迭代：初始化、按方程反复更新、
直到不动点。

四、寄存器分配
把**活跃区间不重叠**的变量分配到同一个寄存器。做法是先构造干扰图 ——
两个变量若在某点上同时活跃，就连一条边 —— 然后对图着色；颜色数等于
可用寄存器数时分配成功。着色失败就选一个变量溢写到内存（spill），
插入存取指令后重新分析，反复直到成功。

五、目标代码生成
以基本块为单位，为每条三地址码选择指令、分配寄存器、处理寻址方式。
常见技术：指令选择（用树覆盖法把语法树映射到指令序列）、寄存器分配、
指令调度（重排指令以填充分支延迟与流水线空闲）。生成的目标代码再交给
汇编器与链接器。
TXT
  http POST /api/kb/documents -F "files=@$WORK/教学大纲.txt" \
       -F "course_name=$COURSE" -F "kind=syllabus"
  if [ "$CODE" != "202" ]; then
    bad "上传教学大纲返回 $CODE，应为 202"
    info "$(head -c 300 "$RESP")"
    printf '\n\033[1m总账：%d 通过 / %d 失败 / %d 跳过\033[0m\n' "$PASS" "$FAIL" "$SKIP"
    exit 1
  fi
  http POST /api/kb/documents \
       -F "files=@$WORK/讲义-第一至三章.txt" \
       -F "files=@$WORK/课件要点-第四至五章.txt" \
       -F "course_name=$COURSE" -F "kind=lecture_note"
  if [ "$CODE" != "202" ]; then
    bad "上传讲义与课件返回 $CODE，应为 202"
    info "$(head -c 300 "$RESP")"
    printf '\n\033[1m总账：%d 通过 / %d 失败 / %d 跳过\033[0m\n' "$PASS" "$FAIL" "$SKIP"
    exit 1
  fi
  http GET /api/kb/courses
  CID="$("$PY" - "$RESP" "$COURSE" <<'PY'
import json,sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
for c in d.get("courses", []):
    if c.get("name") == sys.argv[2]:
        print(c["course_id"]); break
PY
)"
  ok "已上传大纲+讲义+课件 → 课程「$COURSE」（$CID）"
fi

# 等这份资料入库（新传的要等；复用 M1 的课程时这里立刻就满足）
DEADLINE=$(( $(date +%s) + 600 ))
while :; do
  http GET "/api/kb/documents?course_id=$CID"
  LEFT="$("$PY" - "$RESP" <<'PY'
import json,sys
try: d = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception: print("?"); raise SystemExit
docs = d.get("documents", [])
busy = sum(1 for x in docs if x.get("state") in ("pending","parsing","embedding"))
print("%d %d" % (len(docs), busy))
PY
)"
  set -- $LEFT
  NDOC="${1:-0}"; BUSY="${2:-1}"
  [ "$LEFT" = "?" ] && { bad "读不出文档列表：$(head -c 200 "$RESP")"; break; }
  [ "$BUSY" = "0" ] && break
  if [ "$(date +%s)" -gt "$DEADLINE" ]; then bad "等入库超时（还有 $BUSY 份在跑）"; break; fi
  printf '\r    等入库：还有 %s 份…' "$BUSY"
  sleep 5
done
printf '\r                        \r'

READY="$("$PY" - "$RESP" <<'PY'
import json,sys
try: d = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception: sys.exit(0)
docs = d.get("documents", [])
ready = [x for x in docs if x.get("state") == "ready" and x.get("chunk_count", 0) > 0]
print("%d %d" % (len(ready), sum(x.get("chunk_count",0) for x in ready)))
PY
)"
set -- $READY
NREADY="${1:-0}"; NCHUNK="${2:-0}"
if [ "${NREADY:-0}" -gt 0 ]; then
  ok "这门课有 $NREADY 份可用资料，共 $NCHUNK 块（教案将就着它们生成）"
  # ★ 资料太薄的告警。第一版脚本就是踩在这上面：复用的是一门只有 1 份大纲（2 块）
  #   的课，C 段的规划任务如实拒答（「资料里没有能支撑这一周教案的内容」），
  #   而失败信息里**看不出**是脚本喂得太少 —— 是模型的措辞把根因指向了应用。
  #   这里提前说清楚，并给出修法（换个课程名，让 B 段自己造一套）。
  #   阈值取 4：默认 C 段要排 6 周规划、D 段要生成 3~4 周教案，
  #   2 块连一周都撑不满。
  if [ "${NCHUNK:-0}" -lt 4 ]; then
    info "⚠️ 资料偏薄（$NCHUNK 块 < 4）—— 这是**复用了已有的、资料很少的课**。"
    info "   教案每周都要先检索到支撑它的内容，太薄时模型会**如实拒答**，"
    info "   于是 C–G 段会成片失败，而那**不是应用的缺陷**。"
    info "   想让脚本自己造一套够用的资料：换一个课程名重跑，例如"
    info "     COURSE='验证课程3' WEEKS=4 DEEP=1 bash web/verify-m2.sh"
  fi
else
  bad "这门课一份可用资料都没有 —— 教案会走「无资料拒答」，后面的检查全都会是「拒答」"
  info "★ 这是**如实的降级**而不是缺陷，但这样跑一遍验不到东西"
  printf '\n\033[1m总账：%d 通过 / %d 失败 / %d 跳过\033[0m\n' "$PASS" "$FAIL" "$SKIP"
  exit 1
fi

# 调用方塞进来的 coverage 不能被采信（契约里那条 ⚠️ 的验证）。
# ★ 查的是**请求模型的字段表**，不是发一个真请求：
#   第一版脚本真的 POST 了一个 `kind: course_plan` 来试，结果是
#   —— 它**入队了一个真任务**，白花一次云端调用，还顺带在 C 段之前
#   抢先建了一份规划（C 段于是撞上竞态）。查 schema 零成本，而且更硬：
#   它证明的是「这个字段压根没有入口」，而不是「这一条请求碰巧没炸」。
http GET /openapi.json
if "$PY" - "$RESP" <<'PY' > "$WORK/schema.txt" 2>&1
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
props = (d.get("components", {}).get("schemas", {})
          .get("WeeksBody", {}).get("properties", {}))
raise SystemExit(1 if "coverage" in props else 0)
PY
then ok "WeeksBody 的字段表里**没有** coverage —— 调用方注入覆盖集合这条路不存在"
else bad "WeeksBody 里出现了 coverage 字段 —— 一个请求就能注入空集合强制重复"
     head -3 "$WORK/schema.txt" | sed 's/^/      /'
fi

# ★★ 批量入队**不许代劳规划**：`kind: "course_plan"` 必须被 422 挡在服务层之外。
#
# 这一条是上面那段注释里说的「第一版踩过的坑」，但现在发它是**零成本**的
# —— 因为请求在 pydantic 校验那一步就被拒了，**到不了**服务层，不会入队、
# 不会花钱。所以这里可以放心地发**真请求**，比查 schema 更硬（schema 只能
# 证明字段表长什么样，这一条证明的是「这个洞真的关上了」）。
#
# ⚠️ 非零成本的只有 `kind: "lesson"` 的请求——那个会**真的排课**，不许在这里发。
#
# 为什么值得单独验：这条请求曾经是**放行**的，`weeks` 会被当成 `total_weeks`，
# 于是凭空排出一个规划任务，跑完把已有规划**覆盖掉**（真实事故：6 周的规划被
# 覆盖成 1 周，`total_weeks` 跟着缩到 1，第 2 周此后永远不进 missing_weeks）。
http POST "/api/lesson/courses/$CID/lessons" -H 'Content-Type: application/json' \
  -d '{"weeks":[1],"kind":"course_plan"}'
if [ "$CODE" = "422" ]; then
  ok "批量入队拒收 kind=course_plan → 422（规划只有 /plan 一条路，那条带幂等检查）"
else
  bad "批量入队居然收下了 kind=course_plan（HTTP $CODE）—— 它能覆盖掉已有规划"
  info "  ★ 这条请求不花钱（被拒了才不花钱），但它排出的任务会覆盖规划："
  info "    规划一换，total_weeks 就变，多了的教案在页面上看不见、也不报缺。"
fi

# ── C. 整门课规划 ──────────────────────────────────────────────
sec "C. 整门课规划（一次云端调用，16–52 秒）"

http GET "/api/lesson/courses/$CID/plan"
if [ "$(jget plan plan_id)" != "" ]; then
  info "这门课已有规划（$(jget plan plan_id)），本次不重新生成 —— 下面只验幂等"
  EXISTING_PLAN=1
  # ★ 已有规划的周次和本次要验的 PLAN_WEEKS 必须一致，否则**下面几条断言验的是
  #   上一次留下的那份**：C 段的日历断言是拿 schedule 的长度比 PLAN_WEEKS，
  #   而 D 段只列 1..total_weeks —— 规划要是 1 周，D 段会安静地只列第 1 周。
  #   （真踩过：上一轮的规划被覆盖成 1 周，D 段就只列了一周，看起来像「没生成」。）
  PREV_WEEKS="$("$PY" - "$RESP" <<'PY'
import json, sys
p = json.load(open(sys.argv[1], encoding="utf-8")).get("plan") or {}
print(max((int(k) for k in (p.get("schedule") or {})), default=0))
PY
)"
  if [ "${PREV_WEEKS:-0}" != "$PLAN_WEEKS" ]; then
    bad "已有规划 $PREV_WEEKS 周，本次 PLAN_WEEKS=$PLAN_WEEKS —— 下面验的是**旧那份**"
    info "  ★ 规划不会自动重生成（重生成会让目标 id 重排、静默废掉覆盖折算）。"
    info "    要么按 PLAN_WEEKS=$PREV_WEEKS 重跑，要么先清干净："
    reset_recipe
  else
    ok "已有规划 $PREV_WEEKS 周，与 PLAN_WEEKS 一致（下面拿它验，不重新生成）"
  fi
else
  EXISTING_PLAN=0
fi

T0="$(date +%s)"
http POST "/api/lesson/courses/$CID/plan" -H 'Content-Type: application/json' \
  -d "{\"total_weeks\":$PLAN_WEEKS}"
if [ "$CODE" = "202" ]; then
  ok "生成规划 → 202（$(( $(date +%s) - T0 ))s）"
  JID="$(jget job_id)"
  if [ "$(jget created)" = "false" ]; then
    ok "幂等：已有规划 → created = false，job_id = 空（★ 重生成会让目标 id 重排，静默废掉覆盖）"
    info "提示：$(jget note)"
  elif [ -n "$JID" ]; then
    wait_job "$JID" 300; printf '\r                    \r'
    if [ "$JOB_STATE" = "succeeded" ]; then
      ok "规划任务成功（$(( $(date +%s) - T0 ))s）"
    else
      bad "规划任务 state=$JOB_STATE：$JOB_ERR"
      info "★ 常见原因：资料全是图片（OCR 没读出字）→ 模型说「资料不足」；或被脱敏闸门拦下。"
      info "  这两种都是**如实拒答**，不是崩溃 —— 但这样后面的检查全无意义。"
      printf '\n\033[1m总账：%d 通过 / %d 失败 / %d 跳过\033[0m\n' "$PASS" "$FAIL" "$SKIP"
      exit 1
    fi
  fi
else
  bad "生成规划返回 $CODE，应为 202"
  info "$(head -c 300 "$RESP")"
  printf '\n\033[1m总账：%d 通过 / %d 失败 / %d 跳过\033[0m\n' "$PASS" "$FAIL" "$SKIP"
  exit 1
fi

http GET "/api/lesson/courses/$CID/plan"
PLAN_ID="$(jget plan plan_id)"
if [ -z "$PLAN_ID" ]; then
  bad "规划生成完了，GET 却拿不到 —— 落库那一步可能没提交"
  printf '\n\033[1m总账：%d 通过 / %d 失败 / %d 跳过\033[0m\n' "$PASS" "$FAIL" "$SKIP"
  exit 1
fi

"$PY" - "$RESP" "$PLAN_WEEKS" > "$WORK/plan.txt" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
plan = d["plan"]; want = int(sys.argv[2])
sch = plan.get("schedule") or {}
oc  = plan.get("outcomes") or []
asr = plan.get("assessments") or []
print("SCHED\t%d\t%d" % (len(sch), want))
print("OUT\t%d\t%d" % (sum(1 for o in oc if (o.get("statement") or "").strip()),
                        sum(1 for o in asr if (o.get("description") or "").strip())))
# 权重和：我们均分的（PRD 只要求「有权重」，没给算法），所以断言的是「加起来是 1」
print("WSUM\t%.3f" % sum(float(a.get("weight") or 0) for a in asr))
print("LEVELS\t%s" % ",".join(sorted({(o.get("verb_level") or "?") for o in oc})))
print("UNMEAS\t%d" % sum(1 for o in oc if not o.get("measurable", True)))
al = plan.get("alignment")
print("ALIGN\t%s\t%s\t%d" % (
    "yes" if al else "no",
    ("%.2f" % al["score"]) if al else "-",
    len(al.get("gaps") or []) if al else -1))
for i, o in enumerate(oc[:8]):
    print("O\t%s\t%s\t%s" % (o.get("outcome_id"), o.get("verb_level"), (o.get("statement") or "")[:60]))
PY
# ⚠️ 变量个数要和 python 打印的**列数**对齐：bash 的 `read` 在变量不够时会把
#    剩下的整段（连制表符）塞进最后一个变量。少写一个变量，$c 就会变成
#    "0.85\t3" 这种东西，然后 awk 静默地拿它当 0 用。
while IFS=$'\t' read -r tag a b c; do
  case "$tag" in
    SCHED)  if [ "${a:-0}" -ge "$PLAN_WEEKS" ]; then ok "教学日历覆盖 $a 周（要求 $b 周）"
            else bad "教学日历只覆盖 $a 周，要求 $b 周 —— 规划没排满"; fi ;;
    OUT)    if [ "${a:-0}" -gt 0 ] && [ "${b:-0}" -gt 0 ]; then ok "学习目标 $a 条、考核项 $b 条"
            else bad "学习目标或考核项为空（$a / $b）—— 规划是空壳"; fi ;;
    WSUM)   if awk -v s="$a" 'BEGIN{exit !(s >= 0.99 && s <= 1.01)}'; then ok "考核项权重合计 $a（均分，加起来是 1）"
            else info "考核项权重合计 $a —— 不是 1。不是缺陷（权重是我们均分的、可改），但记下来" ; fi ;;
    LEVELS) ok "目标申报的认知层级：$a" ;;
    UNMEAS) if [ "$a" = "0" ]; then ok "没有「不可测量」的目标（0 条）"
            else info "有 $a 条目标被判为不可测量（apply 以下；这是**我们的**启发式，PRD 没定义）" ; fi ;;
    ALIGN)  if [ "$a" = "yes" ]; then
              ok "对齐审计存在：score=$b，gap $c 条"
              info "⚠️ 通过不等于对齐成立：审计只查模型自己申报的 covers_outcome_ids，"
              info "   它填得乐观一点就能空洞地通过。这句要一起进交付说明。"
            else bad "CoursePlan.alignment 是空的 —— 审计算出来却没落库" ; fi ;;
    O)      info "  $a  [$b]  $c" ;;
  esac
done < "$WORK/plan.txt"

# ── D. 逐周生成（批量，一次入队） ──────────────────────────────
sec "D. 逐周生成（先批量入队 $WEEKS 周，再看结果）"

WEEKLIST="$("$PY" -c "print(','.join(str(i) for i in range(1, $WEEKS + 1)))")"

# 先看这 N 周里有哪几周还没有教案（REUSE=1 时只排缺的那几周）
http GET "/api/lesson/courses/$CID/lessons"
TOREQ="$("$PY" - "$RESP" "$WEEKS" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
have = {r["week"] for r in d.get("lessons", [])}
print(",".join(str(w) for w in range(1, int(sys.argv[2]) + 1) if w not in have))
PY
)"

T0="$(date +%s)"
if [ -z "$TOREQ" ] && [ "$REUSE" = "1" ]; then
  skipped "入队断言跳过：第 1–$WEEKS 周都已有教案，REUSE=1 不重新生成（要重跑入队，用 REUSE=0）"
else
  [ -z "$TOREQ" ] && TOREQ="$WEEKLIST"
  NWANT="$("$PY" -c 'import sys; print(len(sys.argv[1].split(",")))' "$TOREQ")"
  http POST "/api/lesson/courses/$CID/lessons" -H 'Content-Type: application/json' \
    -d "{\"weeks\":[$TOREQ],\"kind\":\"lesson\"}"
  if [ "$CODE" = "202" ]; then
    ADDED="$(jget added)"
    if [ "${ADDED:-0}" = "$NWANT" ]; then ok "一次入队 $ADDED 周 → 202（全成或全不成）"
    else info "入队 $ADDED 周（另有 $(jget skipped) 周已在队列里 —— 之前跑过？）" ; fi
  else
    bad "批量入队返回 $CODE，应为 202"
    info "$(head -c 300 "$RESP")"
  fi
fi

# 越界的周次必须被 422 挡住（不是静默截断）
http POST "/api/lesson/courses/$CID/lessons" -H 'Content-Type: application/json' \
  -d '{"weeks":[0,99],"kind":"lesson"}'
[ "$CODE" = "422" ] && ok "越界周次 → 422（0 与 99 都被挡住）" \
                   || bad "越界周次返回 $CODE，应为 422"

# 逐周等完。★ 等的是「还有没有 pending/running 的任务」，不是「教案齐了没」：
#   永久失败的那一周**会**留下缺口，而缺口是**要报出来的结果**，不是卡住。
DEADLINE=$(( $(date +%s) + 1800 ))
while :; do
  http GET "/api/lesson/courses/$CID/lessons"
  BUSY="$("$PY" - "$RESP" <<'PY'
import json,sys
try: d = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception: print("?"); raise SystemExit
jobs = [j for j in d.get("jobs", []) if j.get("kind") == "lesson"]
print(sum(1 for j in jobs if j.get("state") in ("pending","running")))
PY
)"
  [ "$BUSY" = "?" ] && { bad "读不出周次表：$(head -c 200 "$RESP")"; break; }
  [ "$BUSY" = "0" ] && break
  if [ "$(date +%s)" -gt "$DEADLINE" ]; then bad "等了 30 分钟还有 $BUSY 个任务没结束"; break; fi
  printf '\r    还在生成：%s 个任务…（已 %s 秒）' "$BUSY" "$(( $(date +%s) - T0 ))"
  sleep 4
done
printf '\r                                              \r'
info "逐周生成共花 $(( $(date +%s) - T0 )) 秒"

"$PY" - "$RESP" > "$WORK/weeks.txt" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
lessons = {r["week"]: r for r in d.get("lessons", [])}
jobs = {}
for j in d.get("jobs", []):
    if j.get("kind") != "lesson": continue
    jobs[j["week"]] = j          # 后端按 created_at 升序，后写的覆盖前面的
DASH = "-"
def cell(v):
    v = (v or "").replace("\t", " ").replace("\n", " ").strip()
    return v or DASH
for w in range(1, int(d.get("total_weeks") or 0) + 1):
    if w in lessons:
        r = lessons[w]
        eff = r["edited"] if r.get("effective_is_edited") else r["generated"]
        print("ROW\t%d\tok\t%s\t%d\t%d\t%d\t%s" % (
            w, "edited" if r.get("effective_is_edited") else "generated",
            len(eff.get("knowledge_points") or []),
            len(eff.get("slides_outline") or []),
            len(eff.get("citations") or []),
            cell(r.get("lesson_id"))))
    elif w in jobs:
        print("ROW\t%d\t%s\t%s\t%s\t%s\t%s\t%s" % (
            w, jobs[w]["state"], DASH, DASH, DASH, DASH, cell(jobs[w].get("error"))))
    else:
        print("ROW\t%d\tmissing\t%s\t%s\t%s\t%s\t%s" % (w, DASH, DASH, DASH, DASH, DASH))
print("GAP\t%s" % ",".join(str(w) for w in d.get("missing_weeks") or []))
# ★ E/F 两段要拿一份**真实存在**的教案去验编辑与导出。第一版写死第 1 周，
#   于是只要第 1 周碰巧生成失败（模型回坏 JSON 是**会发生的**，见
#   `edge/lesson.py` 的 `_RETRYABLE_MARKS`），E 段 1 条 + F 段 5 条断言
#   全跟着挂 —— 而它们想验的东西（编辑留痕、导出字节）跟第几周没关系。
#   挑「最小那个已生成周」就与周次无关了。
print("FIRST\t%d" % (min(lessons) if lessons else 0))
cv = d.get("coverage") or {}
print("COV\t%d\t%d" % (len(cv.get("covered_points") or []),
                       len(cv.get("covered_outcome_ids") or [])))
# 第 2 周的知识点单独留一份：G 段要把第 2 周删掉再重生成第 4 周，
# 拿它来反证「删掉的那周确实退出了覆盖集合」。
#
# ⚠️ 别写成 `eff(lessons[2])`：上面那个 `eff` 是**第 15 行赋的 dict**，
#    不是函数（函数在下面那个 heredoc 里）——当函数调用会抛
#    `TypeError: 'dict' object is not callable`，而这个块是 `> "$WORK/weeks.txt"`，
#    于是**前面已经打印的行全丢了**，症状是「只列了第 1 周」。
if 2 in lessons:
    r2 = lessons[2]
    w2 = r2["edited"] if r2.get("effective_is_edited") else r2["generated"]
    print("W2PTS\t%s" % "｜".join(w2.get("knowledge_points") or []))
PY

"$PY" - "$RESP" "$WORK/weeks.txt" > "$WORK/weekcheck.txt" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
lessons = {r["week"]: r for r in d.get("lessons", [])}
def eff(r): return r["edited"] if r.get("effective_is_edited") else r["generated"]
# ★ citations 必须逐条能溯源：source_doc_id 要能在知识库里查到
ids = sorted({c.get("source_doc_id") for r in lessons.values()
              for c in eff(r).get("citations") or []})
print("CITEDOC\t%s" % ",".join(x for x in ids if x))
# ★ 相邻两周的知识点交集必须为空（「不重复」的唯一可测形式）
for a, b in zip(sorted(lessons), sorted(lessons)[1:]):
    pa = {p.strip() for p in eff(lessons[a]).get("knowledge_points") or []}
    pb = {p.strip() for p in eff(lessons[b]).get("knowledge_points") or []}
    print("DUP\t%d\t%d\t%d\t%s" % (a, b, len(pa & pb), "｜".join(sorted(pa & pb))[:80]))
# 目标覆盖：已生成的那几周覆盖了哪些 outcome_id
# （和规划里的全集比对放在外面做 —— 这个响应里**没有**规划，
#   这里写 `d["course_plan"]` 会静默取到空集，然后反过来说「全都被覆盖了」）
#
# ⚠️ 读的是 `outcomes`（`list[LearningOutcome]`），**不是** `covered_outcome_ids`：
#   `LessonPlan` 上**没有** `covered_outcome_ids` 这个键——草稿里的同名字段
#   映射到契约的 `outcomes`（`edge/prompt.py` 的 `DRAFT_TO_PLAN`：模型只报 id，
#   我们拿 id 去课程目标表里查完整的 `LearningOutcome`）。
#   第一版读错了键，于是这里**恒为空集**：外面那条「有 N 个目标还没被覆盖」
#   永远报「全部都没被覆盖」。一条恒为空的读数比没有读数更坏——它看起来
#   像一个真实的发现（「只生成了前几周，正常」），而且永远不会变红。
#   对照：`d["coverage"]["covered_outcome_ids"]` 是**真的**那个字段
#   （`CoverageState`），所以上面 COV 那一行一直是对的。
covered = set()
for r in lessons.values():
    covered |= {o.get("outcome_id") for o in eff(r).get("outcomes") or []}
print("COVERED\t%s" % ",".join(sorted(x for x in covered if x)))
PY

while IFS=$'\t' read -r tag w state how kp sl ci extra; do
  case "$tag" in
    ROW)
      case "$state" in
        ok)      ok "第 $w 周：已生成（$how）｜知识点 $kp｜课件 $sl 页｜引用 $ci 条" ;;
        succeeded) bad "第 $w 周：任务 succeeded 但**库里没有教案** —— 状态转移与落库不是一个事务" ;;
        failed)  bad "第 $w 周：生成失败 —— $extra"
                 info "  ★ 失败是**如实的业务结果**（资料不足/脱敏拦下/回复解析不了），不是崩溃" ;;
        # ★ 上面那个循环按**规划的** `total_weeks` 走（PLAN_WEEKS=6 是默认），
        #   而这一次只入队了 $WEEKS 周 —— 超出的那几周「没有教案」是**设计如此**，
        #   报成失败就是在给一次正常的跑法记账。第一版就是这么错的：默认参数下
        #   恒定多出 2 条假失败，把真失败淹在里面。
        #   反过来，$WEEKS **以内**却没有教案、也没有任务行，那才是真问题
        #   （入队时漏了它，或者状态行被谁删了）。
        missing) if [ "$w" -le "$WEEKS" ]; then
                   bad "第 $w 周：既没有教案、也没有任务行 —— 入队时漏了它（或任务行被删了）"
                 else info "第 $w 周：按设计没生成（只入队了 1–$WEEKS 周）" ; fi ;;
        *)       bad "第 $w 周：state=$state" ;;
      esac ;;
    # ⚠️ 只有两列，所以值落在 $w（第二个变量）上，不是 $extra
    GAP)     info "missing_weeks = ${w:-（无）}" ;;
    FIRST)   FIRST_WEEK="${w:-0}"
             [ "${FIRST_WEEK:-0}" -gt 0 ] && info "E/F 两段拿**第 $FIRST_WEEK 周**来验编辑与导出" ;;
    COV)     info "覆盖折算：知识点 ${w} 个、学习目标 ${state} 个" ;;
    # ⚠️ 别用 `tr '｜' '\n'` 拆：tr 是**按字节**干的，而「｜」在 UTF-8 里是 3 个字节，
    #    于是每个分隔符变成 3 个换行，顺带把知识点里每个汉字的字节也切碎。
    #    （GNU tr 不认多字节字符，这个坑在别的脚本里也踩得到。）
    W2PTS)   "$PY" -c 'import sys; sys.stdout.write(sys.argv[1].replace("｜", "\n"))' \
               "$w" > "$WORK/w2pts.txt"
             info "记下第 2 周的知识点（G 段要用它反证折算纯净性）" ;;
  esac
done < "$WORK/weeks.txt"

while IFS=$'\t' read -r tag a b c rest; do
  case "$tag" in
    CITEDOC)
      if [ -z "${a:-}" ]; then bad "一条引用都没有 —— 「无依据的教案构造不出来」这条纪律没生效"
      else
        ALLFOUND=1
        IFS=',' read -ra IDS <<< "$a"
        for did in "${IDS[@]}"; do
          http GET "/api/kb/documents/$did"
          [ "$CODE" = "200" ] || { ALLFOUND=0; info "  引用指向的文档 $did 查不到（HTTP $CODE）"; }
        done
        [ "$ALLFOUND" = "1" ] && ok "引用可溯源：${#IDS[@]} 份来源文档都能在知识库里查到（$a）" \
                              || bad "有引用指不回去 —— 老师点不回原文"
      fi ;;
    DUP)
      # ★ 这是 M2 最值钱的一条断言：它一破，整门课的「不重复」就是空话
      if [ "${c:-1}" = "0" ]; then ok "第 $a 周与第 $b 周的知识点交集为空"
      else bad "第 $a 周与第 $b 周重复了 $c 个知识点：$rest"
           info "  ★ 查 edge/audit.py 的 coverage_from_lessons 与提示词里的「已覆盖，禁止重复」清单" ; fi ;;
    COVERED)
      covered="$a"
      info "被覆盖的学习目标：${covered:-（无）}"
      # 和规划里的全集比：只生成了 $WEEKS 周，覆盖不满是**正常的**，所以只报数
      "$PY" - "$WORK/plan.txt" "$covered" <<'PY'
import sys
plan_ids = [l.split("\t")[1] for l in open(sys.argv[1], encoding="utf-8")
            if l.startswith("O\t")]
covered = {x for x in sys.argv[2].split(",") if x}
missing = [i for i in plan_ids if i not in covered]
if missing:
    print("   规划里有 %d 个目标还没被任何一周覆盖：%s（只生成了前几周，正常）"
          % (len(missing), "、".join(missing)))
else:
    print("   已生成的那几周覆盖了规划里的**全部**学习目标")
PY
      ;;
  esac
done < "$WORK/weekcheck.txt"

if [ "$EXISTING_PLAN" = "0" ]; then
  http GET "/api/lesson/courses/$CID/plan"
  $PY - "$RESP" <<'PY' > "$WORK/plan2.txt"
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
plan = d["plan"]
print("LESSONS\t%d" % len(plan.get("lessons") or []))
cv = plan.get("coverage") or {}
print("COV\t%d" % len(cv.get("covered_points") or []))
PY
  while IFS=$'\t' read -r tag n; do
    case "$tag" in
      LESSONS) [ "${n:-0}" -gt 0 ] && ok "CoursePlan.lessons 读时算出来了（$n 条）—— 没被持久化，所以不会变成第二个真相来源" \
                                   || bad "CoursePlan.lessons 是空的，但库里明明有 $WEEKS 周的教案" ;;
      COV)     info "CoursePlan.coverage 知识点 $n 个（与上面的折算应当一致）" ;;
    esac
  done < "$WORK/plan2.txt"
fi

# ── E. 编辑留痕 + 折算跟着改 ───────────────────────────────────
sec "E. 编辑留痕（生成版一个字节都不能动）"

# ★ 周次由 D 段给（「最小那个已生成的周」），不写死第 1 周：写死的话，
#   第 1 周一旦生成失败，E 段 1 条 + F 段 5 条断言会跟着一起挂，
#   而它们要验的是「编辑留痕」「导出字节」，跟第几周无关。
FIRST_WEEK="${FIRST_WEEK:-1}"
http GET "/api/lesson/courses/$CID/lessons/$FIRST_WEEK"
if [ "$CODE" = "200" ]; then
  ORIG_TITLE="$(jget generated title)"
  ORIG_ID="$(jget lesson_id)"
  # 把第 1 周第一个知识点换成一个**只可能来自这里**的串，再折算一次
  MARK="验证用独特知识点-ZZ9"
  "$PY" - "$RESP" "$WORK/edit.json" "$MARK" "$CID" "$FIRST_WEEK" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
eff = d["edited"] if d.get("effective_is_edited") else d["generated"]
eff = json.loads(json.dumps(eff))          # 深拷贝，别动源对象
eff["title"] = (eff.get("title") or "") + "（已验证）"
kp = list(eff.get("knowledge_points") or [])
if kp: kp[0] = sys.argv[3]
else:  kp = [sys.argv[3]]
eff["knowledge_points"] = kp
# ⚠️ citations 必须原样带着：它必填且非空，漏了后端会 422
json.dump(eff, open(sys.argv[2], "w", encoding="utf-8"), ensure_ascii=False)
PY
  http PUT "/api/lesson/courses/$CID/lessons/$FIRST_WEEK" \
       -H 'Content-Type: application/json' --data-binary "@$WORK/edit.json"
  if [ "$CODE" = "200" ]; then
    ok "PUT 编辑版 → 200"
    http GET "/api/lesson/courses/$CID/lessons/$FIRST_WEEK"
    if [ "$(jget effective_is_edited)" = "true" ]; then ok "edited 非空、effective_is_edited = true"
    else bad "改完了 effective_is_edited 还是 false —— 生效版本没切过去"; fi
    NOW_TITLE="$(jget generated title)"
    if [ "$NOW_TITLE" = "$ORIG_TITLE" ]; then
      ok "生成版**没被动过**（title 仍是「$ORIG_TITLE」）—— 「人工修改率」算得出来了"
    else
      bad "生成版被改了：「$ORIG_TITLE」→「$NOW_TITLE」—— 验收指标（PRD 6.1 ≤20%）从此算不出来"
    fi
    http GET "/api/lesson/courses/$CID/lessons"
    # ⚠️ 用 `SystemExit` 表达结论，不要 `print(...)` 然后靠 `if` 判空字符串：
    #    python 正常结束就是 0，那个 `if` 会**永远走 true 分支**——
    #    一条永远通过的断言比没有断言更糟。
    if "$PY" - "$RESP" "$MARK" <<'PY' >/dev/null 2>&1
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
points = (d.get("coverage") or {}).get("covered_points") or []
# ⚠️ `covered_points` 是**规范化过的**（`edge/audit.py` 的 `normalize_point`：
#    去括号内容、去标点、大小写折叠），所以拿原文 `验证用独特知识点-ZZ9` 去
#    `in` 比对**永远不成立**——那条断言会一直报「折算没用生效版本」，
#    是个**永远失败**的断言（比永远通过更难发现：它看起来像真 bug）。
#    这里按同样的规则把标记规范化再比。
mark = "".join(ch for ch in sys.argv[2].casefold() if ch.isalnum())
raise SystemExit(0 if any(mark in p for p in points) else 1)
PY
    then ok "折算用了**生效版本**：改出来的「$MARK」立刻进了覆盖集合"
    else bad "折算没用生效版本 —— 老师删掉的知识点还会被后面几周回避（静默失效，不报错）"
         info "  比对前先规范化：covered_points 里是「去标点、折叠大小写」的形态"; fi

    # ── PRD 6.1「人工修改率」（2026-10-07 起真的算了）─────────────
    # ⏸️ 界面已**挂起**（用户决定不显示），但**接口照旧给**，
    #   所以下面这条断言依然有意义：它验的是接口契约，不是页面。
    #   而且它现在是这个指标「非空路径」**唯一一处端到端证明**。
    # 上面那次 PUT 是一次**货真价实的编辑**，所以这里必须出**真数**。
    # ★ 用的是本脚本自己造的验证课程，**不碰老师真实的数据**。
    # 反过来，只有 `edit_rate is not None` 才证明分母是「已审阅」而不是
    # 「已生成」：本课程有 $WEEKS 周，只审了 1 周，两者差 $WEEKS 倍。
    if "$PY" - "$RESP" <<'PY' >/dev/null 2>&1
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
s = d.get("edit_stats") or {}
raise SystemExit(0 if (s.get("weeks_reviewed", 0) >= 1
                       and s.get("weeks_changed", 0) >= 1
                       and s.get("edit_rate") is not None) else 1)
PY
    then ok "人工修改率出了**真数**（已审阅 $(jget edit_stats weeks_reviewed) 周、改动 $(jget edit_stats weeks_changed) 周、比率 $(jget edit_stats edit_rate)）"
    else bad "刚 PUT 过一周编辑，edit_stats 却没出数 —— 分母是不是又变回「已生成」，或者没样本时给了 0.0？"
         info "  edit_stats = $(jget edit_stats)"; fi
  else
    bad "PUT 编辑版返回 $CODE"
    info "$(head -c 300 "$RESP")"
  fi
  # 身份不符必须 400（照单全收会把 A 课的教案写到 B 课名下）
  "$PY" - "$WORK/edit.json" "$WORK/bad.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
d["week"] = 999
json.dump(d, open(sys.argv[2], "w", encoding="utf-8"), ensure_ascii=False)
PY
  http PUT "/api/lesson/courses/$CID/lessons/$FIRST_WEEK" \
       -H 'Content-Type: application/json' --data-binary "@$WORK/bad.json"
  [ "$CODE" = "400" ] && ok "请求体与路径身份不符 → 400（不是默默写到第 999 周）" \
                      || bad "身份不符返回 $CODE，应为 400"
else
  bad "取第 $FIRST_WEEK 周教案返回 $CODE（$WEEKS 周里一周都没生成成功）"
  info "  E/F 两段的断言只能跳过 —— 它们验的是编辑留痕与导出字节，没有教案就无从下手"
  info "  先看 D 段这些周的失败原因；生成失败会进 missing_weeks，不是静默的"
fi

# ── F. 导出 ────────────────────────────────────────────────────
sec "F. 导出（pptx / docx / markdown）"

http GET "/api/lesson/courses/$CID/lessons/$FIRST_WEEK/preview"
if [ "$CODE" = "200" ] && [ -n "$(jget markdown)" ]; then
  ok "preview 返回 markdown（零依赖，渲染库没装也能用）"
  jget markdown > "$WORK/preview.md"
  head -3 "$WORK/preview.md" | sed 's/^/      /'
else
  bad "preview 返回 $CODE / 空 —— 页面上的「预览」靠它"
fi
http GET "/api/lesson/courses/$CID/lessons/$FIRST_WEEK/preview?fmt=pdf"
[ "$CODE" = "400" ] && ok "二进制格式不许当预览读 → 400（含指路 hint）" \
                    || bad "preview?fmt=pdf 返回 $CODE，应为 400"

export_one() {   # export_one <格式> <落盘名> <后缀>
  http GET "/api/lesson/courses/$CID/lessons/$FIRST_WEEK/export?fmt=$1" \
       -H 'Accept: */*' -D "$WORK/hdr.txt"
  cp "$RESP" "$WORK/$2"
  local size; size="$(wc -c < "$WORK/$2" | tr -d ' ')"
  if [ "$CODE" = "200" ] && [ "${size:-0}" -gt 200 ]; then
    ok "导出 $1：200，$size 字节"
  else
    bad "导出 $1：HTTP $CODE，$size 字节"
    info "$(head -c 300 "$RESP")"
    return 1
  fi
  # ★ 中文文件名必须 RFC 5987 编码，否则浏览器拿到乱码名字
  if grep -qi "filename\*=UTF-8''" "$WORK/hdr.txt"; then
    info "  文件名：$(grep -i 'content-disposition' "$WORK/hdr.txt" | head -1 | tr -d '\r')"
  else
    bad "Content-Disposition 里没有 RFC 5987 的 filename* —— 中文文件名会是乱码"
  fi
  return 0
}

export_one markdown week1.md &&
  info "  预览就是它（同一份渲染器，页面看到的和下载的不会不一致）"
DOCX_OK=0; PPTX_OK=0
export_one docx week1.docx && DOCX_OK=1
export_one pptx week1.pptx && PPTX_OK=1

# ★ 在盒子上**用渲染库读回**：只看文件大小证明不了什么，
#   一个 200KB 的坏 zip 也是 200KB。
if [ "$DOCX_OK" = "1" ] || [ "$PPTX_OK" = "1" ]; then
  # ⚠️ 别在这里往里传 `$(jget ...)`：此刻 $RESP 里装的是刚下载的**二进制 pptx**，
  #    jget 解析不了会静默回空串 —— 一个看不出错的空参数。
  "$APP_DIR/venv/bin/python" - "$WORK" "$DOCX_OK" "$PPTX_OK" \
                              <<'PY' > "$WORK/readback.txt" 2>&1
import sys
work, docx_ok, pptx_ok = sys.argv[1], sys.argv[2], sys.argv[3]

if docx_ok == "1":
    try:
        from docx import Document
        from docx.oxml.ns import qn
        doc = Document(work + "/week1.docx")
        paras = [p.text for p in doc.paragraphs if p.text.strip()]
        font = None
        try:
            font = doc.styles["Normal"].element.rPr.rFonts.get(qn("w:eastAsia"))
        except Exception:
            pass
        # 中文必须真的在文档里 —— 空段落数也是「打开成功」
        cjk = sum(1 for p in paras if any("一" <= ch <= "鿿" for ch in p))
        print("DOCX\t%d\t%d\t%s" % (len(paras), cjk, font or "(未设)"))
    except Exception as exc:
        print("DOCX\tERR\t0\t%s: %s" % (exc.__class__.__name__, exc))

if pptx_ok == "1":
    try:
        from pptx import Presentation
        prs = Presentation(work + "/week1.pptx")
        slides = list(prs.slides)
        texts = "\n".join(sh.text_frame.text for s in slides for sh in s.shapes
                          if sh.has_text_frame)
        blank = sum(1 for s in slides
                    if not any(sh.has_text_frame and sh.text_frame.text.strip()
                               for sh in s.shapes))
        notes = sum(1 for s in slides
                    if s.has_notes_slide and s.notes_slide.notes_text_frame.text.strip())
        print("PPTX\t%d\t%d\t%d\t%d" % (len(slides), blank, notes,
                                        sum(1 for ch in texts if "一" <= ch <= "鿿")))
    except Exception as exc:
        print("PPTX\tERR\t0\t0\t%s: %s" % (exc.__class__.__name__, exc))
PY
  while IFS=$'\t' read -r tag a b c d; do
    case "$tag" in
      DOCX)
        # ⚠️ 字段布局：成功行是 `DOCX <段数> <含中文字段数> <字体>`，
        #    失败行是 `DOCX ERR 0 <异常>`——**都是 3 个字段**，所以中文段数
        #    落在 `$b` 上（字体在 `$c`）。第一版按 4 个字段读，于是
        #    `[ "$c" -gt 0 ]` 拿字体名当整数比，报
        #    「[: 微软雅黑: 需要整数表达式」，然后 docx 那行**永远判失败**
        #    —— 一份 90 段、正文全是中文的文档被说成「像是空文档」。
        if [ "$a" = "ERR" ]; then bad "docx 读不回来（$c）—— 导出的是个坏文件"
        elif [ "${a:-0}" -gt 3 ] && [ "${b:-0}" -gt 0 ]; then
          ok "docx 读回：$a 个非空段落，其中 $b 段含中文；中文字体 eastAsia = $c"
          [ "$c" = "微软雅黑" ] || info "  ★ eastAsia 不是微软雅黑 —— Word 里中文会退化成默认字体"
        else bad "docx 读回：只有 $a 个非空段落、$b 段含中文 —— 像是空文档" ; fi ;;
      PPTX)
        if [ "$a" = "ERR" ]; then bad "pptx 读不回来（$d）—— 导出的是个坏文件"
        elif [ "${a:-0}" -ge 2 ] && [ "${b:-1}" -eq 0 ]; then
          ok "pptx 读回：$a 页，没有空白页，$c 页有备注，正文含 $d 个中文字"
          info "  ★ 逐页核对请在笔记本上打开看 —— 这里只能证明「页数与文字对得上」"
        else bad "pptx 读回：$a 页、其中 $b 页是空的 —— 形状不对" ; fi ;;
    esac
  done < "$WORK/readback.txt"
  # 一行都没匹配上，说明读回脚本整个炸了（最可能是 venv 里没装渲染库）。
  # 这种情况**必须说出来**：不说的话上面那两条 ✓ 会让人以为版式验过了。
  if ! grep -q '^\(DOCX\|PPTX\)' "$WORK/readback.txt"; then
    bad "读回脚本没跑起来 —— 上面的字节数不能当作版式验过"
    head -5 "$WORK/readback.txt" | sed 's/^/      /'
    info "  在盒子上补装：$APP_DIR/venv/bin/pip install -i https://pypi.tuna.tsinghua.edu.cn/simple python-pptx python-docx"
  fi
fi

http GET "/api/lesson/courses/$CID/lessons/29/export?fmt=pptx"
[ "$CODE" = "404" ] && ok "没生成的周导出 → 404（不是一份空文件）" \
                    || bad "导出不存在的周返回 $CODE，应为 404"
http GET "/api/lesson/courses/$CID/lessons/$FIRST_WEEK/export?fmt=xlsx"
[ "$CODE" = "400" ] && ok "不认识的格式 → 400（含可用格式清单）" \
                    || bad "未知格式返回 $CODE，应为 400"

# ── G. 折算纯净性（删掉的一周必须真的消失） ────────────────────
sec "G. 折算纯净性（这是本模块最容易写错、错了不报错的地方）"

if [ "$WEEKS" -lt 2 ]; then
  skipped "只生成了 $WEEKS 周，删掉第 2 周再观察第 4 周这一条要 WEEKS≥4，跳过"
elif [ "$DEEP" = "0" ]; then
  # ★★ DEEP=0 时**不做删除**。这几条断言的删除是「纯净性实验」的搭台
  #    （删掉第 2 周 → 覆盖折算该忘掉它 → 重生成第 4 周时它不该再被回避），
  #    而 DEEP=0 恰好就是「不做那个实验」——于是删完什么都不验，
  #    只在课程上留一个洞。**验证脚本不该在验不到东西的时候动数据。**
  #    （真实代价：DEEP=0 跑完，那门课的 missing_weeks 会永久多一个 2，
  #      下次打开页面看到「第 2 周没生成」，而没人知道是脚本删的。）
  skipped "「删掉第 2 周 → missing_weeks 报出来」—— 那是 DEEP 实验的搭台，DEEP=0 时不动数据"
  info "  要验它：DEEP=1（会删第 2 周并重生成第 4 周，多花 2 次云端调用）"
else
  http DELETE "/api/lesson/courses/$CID/lessons/2"
  if [ "$CODE" = "200" ]; then
    ok "删除第 2 周 → 200"
    http GET "/api/lesson/courses/$CID/lessons"
    # 这个响应要留着给下面的重生成用（$RESP 会被后续请求覆盖），先存一份
    cp "$RESP" "$WORK/after_del.json"
    # ★ 先分清「算错了」和「规划被换过」：`missing_weeks` 的定义是
    #   `range(1, total_weeks+1)` 减去已有周次。规划要是被换成了 1 周的，
    #   第 2 周**不可能**进这个集合——那时候该报的是「规划被覆盖」，
    #   不是「missing_weeks 算错了」。
    #   真实事故：一条误发的 `kind: course_plan` 入队任务把 6 周的规划覆盖成
    #   1 周，这条断言于是成了一条**看起来像 bug 的假警报**（真相反而是更重的
    #   那件事：规划被改过，多有出来的教案全成了孤儿）。
    TOTAL_NOW="$("$PY" - "$WORK/after_del.json" <<'PY'
import json, sys
print(json.load(open(sys.argv[1], encoding="utf-8")).get("total_weeks") or 0)
PY
)"
    if [ "${TOTAL_NOW:-0}" -lt 2 ]; then
      bad "第 2 周有教案，规划却说这门课只有 $TOTAL_NOW 周 —— 规划被换过，教案成了孤儿"
      info "  ★ 教案挂在（课程, 周次）上，周数却由规划决定：规划一缩，多出来的"
      info "    教案在页面上**看不见**，missing_weeks 也报不出来（静默丢数据）。"
      info "  规划本该不可覆盖（\`edge/lesson.py\` 的 PLAN_EXISTS_REPLY）。查一下："
      info "    journalctl -u gongzhi-web --no-pager | grep -i course_plan"
    elif "$PY" - "$WORK/after_del.json" <<'PY' >/dev/null 2>&1
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
raise SystemExit(0 if 2 in (d.get("missing_weeks") or []) else 1)
PY
    then ok "missing_weeks 立刻包含第 2 周 —— 缺口报出来了（第 4 周仍会继续生成，不会被卡死）"
    else bad "删了第 2 周，missing_weeks 却不含它 —— 老师看不出这门课缺了一周"; fi
    http DELETE "/api/lesson/courses/$CID/lessons/2"
    [ "$CODE" = "404" ] && ok "再删一次 → 404（不是静默成功）" \
                        || bad "重复删除返回 $CODE，应为 404"
  else
    bad "删除第 2 周返回 $CODE"
  fi
fi

if [ "$DEEP" = "0" ] || [ "$WEEKS" -lt 4 ]; then
  skipped "「重生成第 4 周看被删的第 2 周内容是否回来」—— 要 WEEKS≥4 且 DEEP=1（多花 2 次云端调用）"
  info "  这一条是「不遗漏」的**实证**：光看代码看不出折算到底有没有把删掉的那周漏在里面。"
elif [ ! -s "$WORK/w2pts.txt" ]; then
  skipped "没记下第 2 周的知识点（它当时就没生成成功），纯净性实证做不了"
else
  info "第 2 周原讲：$(paste -sd'｜' "$WORK/w2pts.txt" | head -c 100)"
  http DELETE "/api/lesson/courses/$CID/lessons/4"
  if [ "$CODE" != "200" ]; then
    skipped "第 4 周本来就不在（WEEKS=$WEEKS 但它生成失败了），跳过纯净性实证"
  else
    http POST "/api/lesson/courses/$CID/lessons" -H 'Content-Type: application/json' \
      -d '{"weeks":[4],"kind":"lesson"}'
    if [ "$CODE" != "202" ] || [ -z "$(jget job_ids 0)" ]; then
      bad "重生成第 4 周入队返回 $CODE"
    else
      wait_job "$(jget job_ids 0)" 300; printf '\r                    \r'
      if [ "$JOB_STATE" != "succeeded" ]; then
        bad "重生成第 4 周失败：$JOB_STATE / $JOB_ERR"
      else
        ok "第 2 周删掉之后重生成第 4 周：成功（这一次的提示词里**没有**第 2 周讲过的东西）"
        http GET "/api/lesson/courses/$CID/lessons"
        "$PY" - "$RESP" "$WORK/w2pts.txt" > "$WORK/purity.txt" <<'PY'
import json, re, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
lessons = {r["week"]: r for r in d.get("lessons", [])}
def eff(r): return r["edited"] if r.get("effective_is_edited") else r["generated"]
# ★ 比对前要**规范化**：去掉空白与常见标点。
#   审计那边（edge/audit.py）就是这么做的，这里跟着做，否则
#   「词法分析」和「词法分析 」会被当成两个不同的知识点，字符串比对必然漏。
def norm(p):
    return re.sub(r"[\s，。、；：（）()【】「」,.;:]+", "", p or "")
def pts(w):
    return {norm(p) for p in eff(lessons[w]).get("knowledge_points") or []} if w in lessons else set()
w4 = pts(4)
alive = pts(1) | pts(3)          # 还在的周：和它们重复就是真 bug
gone  = {norm(l) for l in open(sys.argv[2], encoding="utf-8") if l.strip()}
print("N4\t%d" % len(w4))
print("ALIVE\t%s" % "｜".join(sorted(w4 & alive))[:120])
print("BACK\t%s" % "｜".join(sorted(w4 & gone))[:120])
PY
        while IFS=$'\t' read -r tag v; do
          case "$tag" in
            N4)    [ "${v:-0}" -gt 0 ] && ok "新的第 4 周有 $v 个知识点" || bad "新的第 4 周没有知识点" ;;
            ALIVE) if [ -z "${v:-}" ]; then ok "新的第 4 周与**仍在的第 1/3 周**没有重复（「不重复」在重生成后依然成立）"
                   else bad "新的第 4 周与仍在的周重复了：$v"; fi ;;
            # ★ 这一条是**实证**：删掉的那周如果还赖在覆盖集合里，
            #   第 4 周就会被要求回避一批**根本没人在教**的知识点。
            BACK)  if [ -n "${v:-}" ]; then
                     ok "第 2 周讲过的内容回到了可讲范围：$v"
                     info "  → 说明折算确实按「当前还在的教案」重算了，删掉的那周没有变成幽灵"
                   else
                     skipped "新的第 4 周没有讲第 2 周讲过的内容 —— 可能是模型自己选了别的点，"
                     info "  ★ 这一条**没验到**，不能当「折算是对的」的证据。多跑几周（WEEKS=8）再看。"
                   fi ;;
          esac
        done < "$WORK/purity.txt"
      fi
    fi
  fi
fi

# ── H. 脱敏闸门 ────────────────────────────────────────────────
sec "H. 上云闸门（含「内部资料」的课，生成必须被拦在云外）"

http GET /api/kb/courses
SECRET_CID="$("$PY" - "$RESP" "$SECRET_COURSE" <<'PY'
import json,sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
for c in d.get("courses", []):
    if c.get("name") == sys.argv[2]:
        print(c["course_id"]); break
PY
)"
if [ -z "$SECRET_CID" ]; then
  skipped "没有课程「$SECRET_COURSE」—— 先跑一遍 bash web/verify-m1.sh（KEEP=1）再回来"
else
  http GET "/api/lesson/courses/$SECRET_CID/plan"
  if [ "$(jget plan plan_id)" != "" ]; then
    skipped "这门课已经有规划了，闸门只在上云那一刻拦，这里验不到（要重验就先删掉规划）"
  else
    T0="$(date +%s)"
    http POST "/api/lesson/courses/$SECRET_CID/plan" -H 'Content-Type: application/json' \
      -d '{"total_weeks":4}'
    if [ "$CODE" = "202" ]; then
      JID="$(jget job_id)"
      wait_job "$JID" 300; printf '\r                    \r'
      ELAPSED=$(( $(date +%s) - T0 ))
      if [ "$JOB_STATE" = "failed" ]; then
        ok "生成被拦下（$JOB_STATE，${ELAPSED}s）：$JOB_ERR"
        if [ "$ELAPSED" -lt 12 ]; then
          info "★ ${ELAPSED}s 就失败了 —— 短到不可能是云端往返，说明**根本没上云**。这才是要的结果。"
        else
          info "⚠️ 花了 ${ELAPSED}s —— 偏长，确认一下是真被闸门拦的还是模型自己说资料不足"
        fi
      elif [ "$JOB_STATE" = "succeeded" ]; then
        info "生成成功了 —— 说明这一批检索没捞到《保密资料》（相似度/切块命中问题），"
        info "  闸门这次没被触发。**不是缺陷**（闸门只在资料真被捞出来时才起作用），"
        info "  但这一条没验到，换个更贴近原文的问法：见 verify-m1.sh 的 F 段。"
        skipped "上云闸门这次没被触发"
      else
        bad "生成任务 state=$JOB_STATE：$JOB_ERR"
      fi
    else
      bad "生成规划返回 $CODE"
    fi
  fi
fi

# ── I. 资源与回归 ──────────────────────────────────────────────
sec "I. 资源与回归"

AVAIL="$(LC_ALL=C free -m 2>/dev/null | awk '/^Mem:/{print $7}')"
if [ -z "${AVAIL:-}" ]; then
  bad "读不到内存数字 —— free -m 的输出格式变了？"
  info "  原始输出：$(free -m | sed -n '2p')"
elif [ "$AVAIL" -ge 1500 ]; then
  ok "内存：可用 ${AVAIL}MB（≥1500MB，模型已常驻）"
else
  bad "内存只剩 ${AVAIL}MB —— 低于 1.5GB 的底线"
fi
info "整机：$(LC_ALL=C free -m | awk '/^Mem:/{printf "总 %dMB / 用 %dMB / 可用 %dMB", $2, $3, $7}')"
info "负载：$(cut -d' ' -f1-3 /proc/loadavg)（sunloginclient 常驻吃核，别指望空闲）"

T0="$(date +%s%N)"
http GET /api/lesson/status
MS=$(( ($(date +%s%N) - T0) / 1000000 ))
[ "$MS" -lt 1000 ] && ok "教案状态接口仍然快（${MS}ms）" \
                   || bad "教案状态接口 ${MS}ms —— 它只是读能力集，不该慢"

# 队列不应该留活口（留了说明认领查询卡住或者 worker 死了）
http GET "/api/lesson/courses/$CID/lessons"
PEND="$(jget pending)"
if [ "${PEND:-1}" = "0" ]; then ok "队列已清空（pending = 0）"
else bad "队列里还剩 $PEND 个任务 —— worker 是不是停了？journalctl -u gongzhi-web"; fi

# ── J. 收尾 ────────────────────────────────────────────────────
if [ "$KEEP" = "0" ]; then
  sec "J. 清理本脚本生成的东西（KEEP=0，不动知识库的资料）"
  http GET "/api/lesson/courses/$CID/lessons"
  WEEKS_ALL="$("$PY" - "$RESP" <<'PY'
import json,sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
print(" ".join(str(r["week"]) for r in d.get("lessons", [])))
PY
)"
  for w in $WEEKS_ALL; do
    http DELETE "/api/lesson/courses/$CID/lessons/$w"
    [ "$CODE" = "200" ] && ok "删掉第 $w 周教案" || bad "删第 $w 周返回 $CODE"
  done
  info "★ 整门课规划（course_plans 表）**故意没有删除接口**：它挂着 outcome_id 的编号，"
  info "  删掉再生成会让目标 id 全排一遍、静默废掉所有 covered_outcome_ids。"
  reset_recipe
else
  sec "J. 生成的东西都留着（KEEP=1）"
  info "教案和规划留在库里，正好可以当场演示："
  info "  浏览器打开  $BASE/lesson   → 选「$COURSE」"
  # ★ G 段为了验「折算纯净性」**真的删掉了第 2 周**（DEEP=1 时）。删是必需的
  #   （不删就没法反证「删掉的一周退出了覆盖集合」），但**不顺手替老师补回来**：
  #   生成要花钱、要时间，补不补是人的决定。这里只说清楚状态和怎么补。
  if [ "$DEEP" != "0" ] && [ "$WEEKS" -ge 2 ]; then
    info "⚠️ 注意：G 段（纯净性实验）把**第 2 周**删掉了，现在它是一份缺口"
    info "   （\`missing_weeks\` 里报得出来，不是静默的）。要补回来，页面上点一次生成，或者："
    info "     curl -sS -X POST $BASE/api/lesson/courses/$CID/lessons \\"
    info "       -H 'Content-Type: application/json' -d '{\"weeks\":[2],\"kind\":\"lesson\"}'"
  fi
fi

# ── 本脚本不覆盖的几项（要 sudo / 要人看） ─────────────────────
sec "K. 本脚本不覆盖的四项（交给人）"
info "1) 重启回归（要 sudo）："
info "     sudo systemctl restart gongzhi-web     # ★ 不能超时：两个 worker 串行停 = 60s < 70s"
info "     sleep 3; curl -s -o /dev/null -w '%{time_total}\\n' $BASE/api/status"
info "     curl -s $BASE/api/lesson/courses/$CID/lessons | head -c 200   # 教案应当还在（在 SQLite 里）"
info "2) 开机自启：整机重启后，老师应当在十几秒内打开 $BASE"
info "3) 前端走一遍（必做）：$BASE/lesson → 选课 → 生成整门课 → 看周次表 →"
info "     改一份 → 导出 pptx → 用 PowerPoint/WPS 打开看版式（脚本只能证明页数与文字对得上）"
info "4) 16 周整门课：WEEKS=16 bash web/verify-m2.sh —— 十几分钟、17 次云端调用，"
info "     确认账号额度后再跑。周数越多，「不重复不遗漏」才越说明问题。"

printf '\n\033[1m总账：%d 通过 / %d 失败 / %d 跳过\033[0m\n' "$PASS" "$FAIL" "$SKIP"
info "本次云端调用约 $((WEEKS + 1)) 次（每次固定约 14 500 输入 token 的 agent 脚手架，厂商付）"
if [ "$FAIL" -gt 0 ]; then
  printf '有失败项。排障起点：journalctl -u gongzhi-web -n 100 --no-pager\n'
  exit 1
fi
exit 0
