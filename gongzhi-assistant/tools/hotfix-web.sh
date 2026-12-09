#!/bin/bash
# 只推改动、不做全量部署。**日常改动的默认路径**——`web/deploy.sh` 是全量重建
# （删盒上代码目录、重建 venv、装三组依赖，几分钟），改一行文案不该走它。
#
# 在**开发机**上跑，前提是已经 `cd web/frontend && npm run build`。
#
# 用法：
#   BOX_PASS='...' BOX_HOST=设备地址 ./tools/hotfix-web.sh --frontend
#   BOX_PASS='...' BOX_HOST=设备地址 ./tools/hotfix-web.sh --backend
#   BOX_PASS='...' BOX_HOST=设备地址 ./tools/hotfix-web.sh --all
#
# 两条轨道的区别（搞错了要么白重启、要么改了不生效）：
#
#   --frontend  dist/ → 盒上 dist/。**不重启、不要 sudo**：SPA 是
#               `StaticFiles` + `FileResponse`，每个请求都从磁盘读，
#               换完文件下一个请求就是新版。
#   --backend   edge/*.py 等 Python 源码 → 盒上同名位置，**必须重启
#               `gongzhi-web`**：进程已经把旧模块加载进内存了，不重启的话
#               文件是新的、跑的还是旧的（最坑的一种「改了没生效」）。
#
# ⚠️ 不含 systemd unit、不含依赖、不含数据库。要动那三样请走 `web/deploy.sh`。
# ⚠️ 这是**运维动作**，脚本只做「备份 → 覆盖 → 验证、失败就回滚」，
#    自己不删数据、不碰供应商的 `iworker-*` 容器。
set -euo pipefail

BOX_USER="${BOX_USER:-inspur}"
APP_DIR="${APP_DIR:-/home/inspur/gongzhi}"
# ★ 前端产物在 `web/frontend/dist`，**不是** `$APP_DIR/dist`。
#   `web/backend/app.py` 里 `DIST = parent.parent / "frontend" / "dist"`，
#   也就是仓库根下的 `web/frontend/dist`。⚠️ 2026-10-03 第一版这里写成了
#   `$APP_DIR/dist`：脚本「成功」地在仓库根**新建**了一个 dist 并换得很干净，
#   而服务读的是另一个目录 → 页面仍然是旧包。**只有验证段那句
#   「页面实际引用的 js 名」抓得住它**（`/api/health` 200、`ls dist/` 都对）。
DIST_DIR="$APP_DIR/web/frontend/dist"
: "${BOX_PASS:?需要 BOX_PASS 环境变量}"
: "${BOX_HOST:?需要 BOX_HOST 环境变量（盒子 IP 会漂，先跑 tools/find-box.ps1）}"

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

DO_FRONT=0
DO_BACK=0
for arg in "$@"; do
  case "$arg" in
    --frontend) DO_FRONT=1 ;;
    --backend)  DO_BACK=1 ;;
    --all)      DO_FRONT=1; DO_BACK=1 ;;
    *) echo "未知参数：$arg（可用：--frontend --backend --all）" >&2; exit 2 ;;
  esac
done
[ $((DO_FRONT + DO_BACK)) -gt 0 ] || { echo "要指定 --frontend / --backend / --all" >&2; exit 2; }

# 后端推**整个 `edge/` 包 + 整个 `web/backend/` 包**。
#
# ⚠️ 这里一开始写死的是一张短清单（index/ingest/lesson 三个文件），理由是
#   「推哪些文件是决策，别把本地半成品顺手带上盒子」。**2026-10-03 那张清单
#   把改动漏了**：修提示词改的是 `edge/prompt.py`，不在清单里 →
#   脚本报「上传 3 个文件、重启成功、health 200」，**而盒子上跑的还是旧提示词**。
#   一张要人肉维护的清单，迟早会在「你改了哪几个文件」这件事上和现实脱节，
#   而且**它脱节时不报错**——只是白跑一趟。
#
# ⚠️⚠️ **同一天同一个坑踩了第二次，而且这次更隐蔽**：修完清单只补了 `edge/`，
#   而路由层在 `web/backend/`。新增 `DELETE /courses/{id}/plan` 之后，
#   脚本报「上传 15 个文件、逐字节一致 ✓、重启成功」——**`web/backend/lesson.py`
#   一个字节都没推**，盒子上那条路由根本不存在。抓出来的是 `/openapi.json`
#   里没有它（`curl` 回 405），不是脚本的任何一行。
#   教训：这里的分类**不是"哪个目录"**，是"**改动可能落在哪儿**"。
#   凡是我们要重启才生效的 Python 源码，都得在这张表里。
#
#   ⚠️⚠️ **2026-10-03 第三次踩，而且这次是把服务打挂了。** 清单里只有
#   `edge/` 和 `web/backend/`，而那一项改动落在 `contracts/`（新增
#   `PlanEditConflict`）和 `interfaces/`（Protocol 加两个方法）。
#   结果：脚本报「上传 20 个文件、逐字节一致 ✓、重启成功」，
#   然后 `web/backend/lesson.py` 在 `from contracts.lesson import
#   PlanEditConflict` 上 **ImportError**，服务起不来，**空转重启 5 次后自杀**。
#   哈希核对那一关也拦不住——它核的是"我推的和我本机的一样"，而问题恰恰是
#   **"我根本没推那个文件"**。所以下面那句「凡是重启才生效的 Python 源码
#   都得在这张表里」不是清单，是判据：`gongzhi-web` 会 import 的每个包都算。
#
#   四个包全是我们的代码，整包推没有副作用（`web/deploy.sh` 本来就整仓推）。
#   真正该防的是「本地半成品」，而那件事的答案是**先在本地跑绿测试**，
#   不是靠一张会过期的文件名清单。
shopt -s nullglob
BACKEND_FILES=(contracts/*.py edge/*.py interfaces/*.py web/backend/*.py)
shopt -u nullglob
[ ${#BACKEND_FILES[@]} -gt 0 ] || { echo "✗ 没找到要推的 Python 源码" >&2; exit 1; }

if [ "$DO_FRONT" = 1 ]; then
  [ -f "$ROOT/web/frontend/dist/index.html" ] || {
    echo "✗ 前端还没构建。先跑：cd web/frontend && npm run build" >&2; exit 1
  }
fi

# ── SSH 免交互（盒子没有 ssh 密钥、也不给免密 sudo）────────────
ASKPASS="$(mktemp)"
printf '#!/bin/sh\nprintf "%%s\\n" "$BOX_PASS"\n' > "$ASKPASS"
chmod +x "$ASKPASS"
export SSH_ASKPASS="$ASKPASS" SSH_ASKPASS_REQUIRE=force DISPLAY=:0
SSH_OPTS=(-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null
          -o PreferredAuthentications=password -o NumberOfPasswordPrompts=1
          -o ConnectTimeout=15)
trap 'rm -f "$ASKPASS"' EXIT

ssh_box() { ssh "${SSH_OPTS[@]}" "$BOX_USER@$BOX_HOST" "$@"; }

echo "==> 探测 $BOX_HOST"
ssh_box "test -d '$APP_DIR' && echo ok" | grep -q ok || {
  echo "✗ $BOX_HOST 上找不到 $APP_DIR（地址漂了？跑 tools/find-box.ps1）" >&2; exit 1
}

# ★ 推之前先确认盒上有对应的目录：`scp` 到一个**不存在的目录**不会失败，
#   它会把文件当成目标路径整个写下去（`contracts/lesson.py` 变成一个文件），
#   而 `import` 那边照样报找不到——症状和"没推"一模一样，很难往回倒。
if [ "$DO_BACK" = 1 ]; then
  for d in contracts edge interfaces web/backend; do
    ssh_box "test -d '$APP_DIR/$d'" >/dev/null 2>&1 || {
      echo "✗ 盒上没有 $APP_DIR/$d 这个目录" >&2; exit 1
    }
  done
fi

# ── 前端 ─────────────────────────────────────────────────────
if [ "$DO_FRONT" = 1 ]; then
  echo "==> 前端：打包 dist"
  tar -czf /tmp/gongzhi-dist.tgz -C "$ROOT/web/frontend/dist" .

  echo "==> 前端：上传"
  ssh_box "test -d '$DIST_DIR' || { echo '✗ 盒上没有 $DIST_DIR'; exit 1; }
           rm -rf '$DIST_DIR.new' && mkdir -p '$DIST_DIR.new'"
  scp "${SSH_OPTS[@]}" -q /tmp/gongzhi-dist.tgz \
      "$BOX_USER@$BOX_HOST:$DIST_DIR.new/dist.tgz"

  echo "==> 前端：解开并**先验证再换**"
  # ⚠️ 顺序不能反。先 `mv dist dist.old` 再解包的话，tar 坏掉的那一刻
  #   盒子上就没有 dist 了，页面直接白屏——而这时想回滚还得再 scp 一次。
  #   所以解到 dist.new、确认 index.html 在、再换。
  ssh_box "
    set -e
    cd '$DIST_DIR.new'
    tar -xzf dist.tgz && rm -f dist.tgz
    test -f index.html || { echo '✗ 解出来没有 index.html，没换'; exit 1; }
    ls assets/index-*.js >/dev/null || { echo '✗ 解出来没有 js 包，没换'; exit 1; }
    cd '$DIST_DIR/..'
    rm -rf dist.old
    # ⚠️ 用 if 而不是 `[ -d dist ] && mv ...`：后者在**首次部署**（还没有 dist）时
    #   整个 AND 列表返回 1，`set -e` 会当场退出——正是最需要它继续跑的那一次。
    if [ -d dist ]; then mv dist dist.old; fi
    mv dist.new dist
    echo '   换好了，旧的留在 dist.old'
    ls dist/assets/
  "
fi

# ── 后端 ─────────────────────────────────────────────────────
if [ "$DO_BACK" = 1 ]; then
  STAMP="$(date +%Y%m%d-%H%M%S)"
  echo "==> 后端：上传 ${#BACKEND_FILES[@]} 个文件（备份后缀 .bak-$STAMP）"
  for f in "${BACKEND_FILES[@]}"; do
    [ -f "$ROOT/$f" ] || { echo "✗ 本机没有 $f" >&2; exit 1; }
    ssh_box "cp -a '$APP_DIR/$f' '$APP_DIR/$f.bak-$STAMP'" 2>/dev/null || true
    scp "${SSH_OPTS[@]}" -q "$ROOT/$f" "$BOX_USER@$BOX_HOST:$APP_DIR/$f"
  done

  # ★★ 逐文件核对哈希，**在重启之前**做。
  #   这不是仪式：上传清单曾经漏掉一个真改过的文件，脚本照样报「上传 3 个文件」
  #   然后重启、health 200 —— 盒子上跑的却是旧代码，**全程没有任何异常信号**。
  #   加了这一段，同样的漏推会当场变成一行 `✗`。
  #   放在重启前，是为了别拿一个半新半旧的状态去重启服务。
  echo "==> 后端：核对盒上文件与本机逐字节一致"
  remote="$(ssh_box "cd '$APP_DIR' && sha256sum ${BACKEND_FILES[*]}")"
  mismatch=0
  for f in "${BACKEND_FILES[@]}"; do
    lh="$(sha256sum "$ROOT/$f" | cut -d' ' -f1)"
    rh="$(printf '%s\n' "$remote" | awk -v p="$f" '$2 == p { print $1 }')"
    if [ "$lh" = "$rh" ]; then
      echo "   ✓ $f"
    else
      echo "   ✗ $f   本机=${lh:0:12}…  盒上=${rh:0:12}…" >&2
      mismatch=1
    fi
  done
  [ "$mismatch" = 0 ] || {
    echo "✗ 有文件没推上去或推错了位置——**没有重启**，盒上还是改动前的可用状态。" >&2
    exit 1
  }

  echo "==> 后端：重启 gongzhi-web"
  # ⚠️ 必须重启：Python 模块已经在进程内存里了，光换文件跑的还是旧的。
  #   ⚠️ 密码走 **stdin**（`sudo -S` 从标准输入读），**不要**拼进命令字符串——
  #   那样它会出现在盒子上的 `bash -c` 进程参数里，`ps` 能看见。
  printf '%s\n' "$BOX_PASS" | ssh_box "sudo -S systemctl restart gongzhi-web" 2>/dev/null
  sleep 4
fi

# ── 验证 ─────────────────────────────────────────────────────
echo "==> 验证"
# ⚠️ 每一句都兜住非零退出：验证段的**全部价值**是「出了事把现场打全」，
#   第一句失败就退出等于只看一个症状。
ssh_box "curl -s -o /dev/null -w '   /api/health  %{http_code}\n' http://127.0.0.1:8000/api/health" || true
if [ "$DO_FRONT" = 1 ]; then
  # ★ 断言的是**页面引用的那个包名**，不是「dist 换过了」——
  #   换错目录、tar 解到别处，都会让前一句检查通过而后一句露馅。
  ssh_box "curl -s http://127.0.0.1:8000/ | grep -o 'assets/index-[A-Za-z0-9_-]*\.js'" || true
fi
if [ "$DO_BACK" = 1 ]; then
  # ⚠️ `is-active` 在服务**没起来**时返回非零——不兜住的话 `set -e` 会让脚本
  #   在「最有价值的那条诊断」上直接退出，而它本该被打印出来。
  ssh_box "systemctl is-active gongzhi-web" 2>/dev/null | sed 's/^/   gongzhi-web: /' || true
  # ★ 进程启动时刻必须**晚于**最后一次写文件。只比「文件对不对」还不够：
  #   文件对了、忘了重启，跑的还是内存里的旧模块（本文件开头那张表说的就是这个）。
  #   两个时刻一前一后印出来，人和脚本都能一眼判。
  ssh_box "echo \"   进程启动于 \$(systemctl show gongzhi-web -p ActiveEnterTimestamp --value)\"; \
           echo \"   最新源码   \$(cd '$APP_DIR' && ls -t ${BACKEND_FILES[*]} | head -1) \
\$(cd '$APP_DIR' && stat -c '%y' \$(ls -t ${BACKEND_FILES[*]} | head -1) | cut -d. -f1)\"" || true
fi

echo "==> 完成。回滚办法："
# ⚠️ 用 if 而不是 `[ ... ] && echo`：条件为假时整个 AND 列表返回 1，
#   `set -e` 会让脚本**在成功路径上以失败退出**。这个坑本文件里已经踩第三次了
#   （另两处见 `if [ -d dist ]` 与验证段的 `|| true`）。
if [ "$DO_BACK" = 1 ]; then
  echo "    后端：盒上把 contracts/ edge/ interfaces/ web/backend/ 里的 *.py.bak-$STAMP 覆盖回原名字，再重启 gongzhi-web"
fi
if [ "$DO_FRONT" = 1 ]; then
  echo "    前端：盒上 mv '$DIST_DIR.old' '$DIST_DIR'（不用重启）"
fi
