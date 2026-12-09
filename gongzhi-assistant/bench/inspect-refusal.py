"""只读排查：某门课为什么被判「不可外发」。在盒子上**从应用目录**跑。

```bash
cd /home/inspur/gongzhi
venv/bin/python bench/inspect-refusal.py <course_id>
```

⚠️ 不能在别处跑：它 `import edge.redact` 来复用**产品里那个正则**（见下面的
注释），而 `edge` 包只在应用目录下能找到。数据库也是 `mode=ro` 打开，
**一个字节都不写**。

它会打印四段：库里的表、这门课的文档（全列）、**命中触发词的块和上下文**、
以及这门课所有 job 记录（含 `attempts` 与 `error`）。
最后一段是判断「是闸门拦的、还是重试三次都没产出」的关键。

课程 id 从页面上拿不到，直接从库里选（列名是 `course_id`，不是 `id`）：

```bash
venv/bin/python -c "import sqlite3;c=sqlite3.connect( \
  'file:/home/inspur/gongzhi/data/kb.sqlite3?mode=ro',uri=True); \
  print(*c.execute('select course_id,name from courses'),sep='\\n')"
```
"""

from __future__ import annotations

import sqlite3
import sys

APP_DIR = "/home/inspur/gongzhi"
# ⚠️ **必须插**，光 `cd` 到应用目录不够：`python bench/inspect-refusal.py`
#   时 `sys.path[0]` 是 `bench/` 而不是 cwd，`import edge` 照样 ModuleNotFoundError。
#   2026-10-04 就是这么翻的车（另外三个 bench 脚本一直都在这么做）。
sys.path.insert(0, APP_DIR)

# ★ 用**产品里那个正则对象本身**，不在这儿另抄一份。
#   抄一份的后果具体得很：哪天触发词改了，这个排查脚本会照着旧词报
#   「一个都没命中」，而老师那边确实生成不了——排查工具把人带偏比没有更坏。
from edge.redact import UNPUBLISHED_MARK_RE as PAT  # noqa: E402

DB = "file:/home/inspur/gongzhi/data/kb.sqlite3?mode=ro"

cid = sys.argv[1]
conn = sqlite3.connect(DB, uri=True)
conn.row_factory = sqlite3.Row

print("== 表 ==")
for r in conn.execute("select name from sqlite_master where type='table'"):
    print("  ", r["name"])

print("\n== 这门课的文档 ==")
cols = [d[1] for d in conn.execute("PRAGMA table_info(documents)")]
print("   documents 列:", cols)
for r in conn.execute("select * from documents where course_id = ?", (cid,)):
    print("  ", dict(r))

print("\n== 命中触发词的块 ==")
for r in conn.execute("select * from chunks where course_id = ?", (cid,)):
    text = r["text"] or ""
    for m in PAT.finditer(text):
        s = max(0, m.start() - 40)
        print(f"   [{r['doc_id']} #{r['ordinal']}] …{text[s:m.end() + 40]}…")

print("\n== job 记录 ==")
for r in conn.execute(
    "select job_id, kind, week, state, attempts, error from lesson_jobs"
    " where course_id = ? order by created_at", (cid,)
):
    print(f"   {r['job_id']} kind={r['kind']} week={r['week']} "
          f"state={r['state']} attempts={r['attempts']}")
    print(f"      error={(r['error'] or '')[:400]!r}")
