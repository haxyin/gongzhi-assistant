#!/bin/bash
# 把教师 Web 控制台部署到盒子。
#
# 在**开发机**上跑这个脚本，它负责打包 → scp → 在盒子上建 venv、装依赖。
# 部署完不会自动启 systemd 服务——那一句单独给，见文件末尾。
#
# 用法：
#   BOX_HOST=设备地址 BOX_PASS=... ./deploy.sh
#
# 前置：开发机已跑过 cd web/frontend && npm run build。
set -euo pipefail

BOX_HOST="${BOX_HOST:?请先设置 BOX_HOST 为目标设备地址}"
BOX_USER="${BOX_USER:-inspur}"
APP_DIR="${APP_DIR:-/home/inspur/gongzhi}"
PIP_INDEX="${PIP_INDEX:-https://pypi.tuna.tsinghua.edu.cn/simple}"

: "${BOX_PASS:?需要 BOX_PASS 环境变量}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

[ -f "$ROOT/web/frontend/dist/index.html" ] || {
  echo "✗ 前端还没构建。先跑：cd web/frontend && npm install && npm run build" >&2
  exit 1
}

# ── SSH 免交互 ────────────────────────────────────────────────
# 盒子上没有 ssh 密钥、也不给免密 sudo，只能靠 askpass 喂密码。
ASKPASS="$(mktemp)"
printf '#!/bin/sh\nprintf "%%s\\n" "$BOX_PASS"\n' > "$ASKPASS"
chmod +x "$ASKPASS"
export SSH_ASKPASS="$ASKPASS" SSH_ASKPASS_REQUIRE=force DISPLAY=:0
SSH_OPTS=(-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null
          -o PreferredAuthentications=password -o NumberOfPasswordPrompts=1
          -o ConnectTimeout=15)
trap 'rm -f "$ASKPASS"' EXIT

ssh_box() { ssh "${SSH_OPTS[@]}" "$BOX_USER@$BOX_HOST" "$@"; }

echo "==> 1/6 打包"
TARBALL="$(mktemp -t gongzhi-XXXXXX.tar.gz)"
# 只装跑起来需要的东西：前端只带 dist，源码和 node_modules 不上盒子。
#
# ⚠️ `edge` 必须在这里。少了它，接口层会走 `ImportError` 兜底——
# 应用照常起、**不报错**，只是知识库永远显示「不可用」。
# 症状看起来像模型没装，其实是代码没传上去。
#
# `models/` 和 `data/` 不在包里：权重（568MB）在盒子上单独放，数据是老师自己的。
#
# ⚠️ `tools/`（找盒子的脚本）**也不在包里，这是有意的**——它跑在老师的笔记本上，
# 在盒子上跑它没有意义（盒子不需要找自己）。别顺手加进去。
tar -czf "$TARBALL" -C "$ROOT" \
  --exclude='__pycache__' --exclude='*.pyc' --exclude='node_modules' \
  --exclude='data' --exclude='models' \
  contracts interfaces edge bench web/__init__.py web/backend web/frontend/dist \
  web/systemd web/verify-m1.sh web/verify-m2.sh web/verify-m4.sh \
  pyproject.toml README.md
echo "    $(du -h "$TARBALL" | cut -f1)"

echo "==> 2/6 上传到 $BOX_HOST:$APP_DIR"
# ★ 只删我们自己铺的代码目录。**别碰 models/ 和 data/**——
# 那是权重和老师上传的资料，删掉就没了（重新下权重要 568MB）。
ssh_box "mkdir -p '$APP_DIR' && rm -rf '$APP_DIR/contracts' '$APP_DIR/interfaces' '$APP_DIR/edge' '$APP_DIR/web'"
scp "${SSH_OPTS[@]}" -q "$TARBALL" "$BOX_USER@$BOX_HOST:$APP_DIR/payload.tar.gz"
rm -f "$TARBALL"
ssh_box "cd '$APP_DIR' && tar -xzf payload.tar.gz && rm payload.tar.gz"
echo "    解包完成"

echo "==> 3/6 建 venv"
# 用 venv 而不是 --user 装进系统 Python：盒子是厂商的系统，
# 动它的 site-packages 迟早会和浪潮自己的服务打架。
#
# 坑：盒子（Ubuntu 22.04）**没装 python3.10-venv**，python3 -m venv 会报
# "ensurepip is not available" 并留下一个半残的 venv 目录。装那个 apt 包要 sudo、
# 且会改厂商系统，所以退回用 virtualenv——它自带 pip wheel，不需要 ensurepip，
# 装进 ~/.local 就能用。
#
# ⚠️ 本块是**无引号 heredoc**：里面的反引号会被开发机的 shell 当命令替换先跑一遍。
# 写注释时用「」代替反引号，否则本地会冒出一串莫名其妙的 command not found。
ssh_box bash -s <<EOS
set -euo pipefail
cd '$APP_DIR'

# 判据是 **pip 能不能 import**，不是 python 在不在。第一次失败留下的半残 venv
# 里 venv/bin/python 是个指向系统解释器的符号链接，能跑但没 pip——只看文件
# 存在会直接复用它，然后在下一步「No module named pip」上撞墙。
if [ -x venv/bin/python ] && venv/bin/python -c 'import pip' 2>/dev/null; then
  echo '    venv 已存在，复用'
else
  rm -rf venv                      # 清掉上一次可能留下的半残目录
  if python3 -m venv venv 2>/dev/null; then
    echo '    venv 已建（标准库 venv）'
  else
    echo '    系统缺 python3.10-venv，改用 virtualenv'
    rm -rf venv
    python3 -m pip install -q --user -i '$PIP_INDEX' virtualenv
    python3 -m virtualenv -q --python=python3 venv
    echo '    venv 已建（virtualenv）'
  fi
fi
venv/bin/python -m pip install -q --upgrade pip -i '$PIP_INDEX'
venv/bin/python -c 'import sys; print("    venv Python", sys.version.split()[0])'
EOS

echo "==> 4/6 装 Web 依赖（走清华镜像）"
ssh_box bash -s <<EOS
set -euo pipefail
cd '$APP_DIR'
# python-multipart 是知识库上传要用的：**少了它，multipart 接口会在请求进来时
# 才 500**，本地测试未必覆盖得到，所以在这里就装上。
#
# 刻意**不用**「pip install -e .」：应用是从 cwd（APP_DIR）起 uvicorn 的，
# contracts / interfaces / edge / web 本来就在 sys.path 上。
# 换成 editable 安装会多出「构建隔离要联网拉 setuptools」这一个失败点，
# 而它带来的好处（能在任意目录 import）我们用不上。
venv/bin/pip install -q -i '$PIP_INDEX' 'fastapi>=0.115' 'uvicorn[standard]>=0.32' 'python-multipart>=0.0.9'
echo '    已装：'
venv/bin/pip list 2>/dev/null | grep -iE 'fastapi|uvicorn|pydantic|uvloop|multipart' | sed 's/^/      /'

# 教案导出（pyproject.toml 的 [project.optional-dependencies].export）。
# ★ **装失败不算部署失败**，理由同下面的推理栈：没它照常起、照常备课，
#   只是「导出 pptx / docx」报 503，而 markdown 预览**零依赖**、永远可用
#   （见 edge/export.py 的 docstring）。为它中断部署反而会把一个能用的控制台卡住。
if venv/bin/pip install -q -i '$PIP_INDEX' 'python-pptx>=1.0' 'python-docx>=1.1'; then
  echo '    教案导出已装：'
  venv/bin/pip list 2>/dev/null | grep -iE '^(python-pptx|python-docx|lxml|pillow) ' | sed 's/^/      /'
else
  echo '    ⚠️ 教案导出安装失败——导出 pptx/docx 会报 503，markdown 预览不受影响'
fi
EOS

echo "==> 5/6 装本地推理栈（几百 MB，几分钟）+ 检查模型权重"
ssh_box bash -s <<EOS
set -euo pipefail
cd '$APP_DIR'

# 这份列表要和 pyproject.toml 的 [project.optional-dependencies].local 保持一致。
#
# ★ **装失败不算部署失败**：没有这一层，应用照常起、概览页照常开，
# 只是知识库显示为「不可用 + 原因」（见 interfaces/kb_service.py 的兜底）。
# 为它中断整个部署反而会把一个已经能用的 Web 控制台卡住。
if venv/bin/pip install -q -i '$PIP_INDEX' \
     numpy onnxruntime tokenizers rapidocr-onnxruntime Pillow; then
  echo '    本地推理栈已装：'
  venv/bin/pip list 2>/dev/null | grep -iE '^(numpy|onnxruntime|tokenizers|rapidocr|pillow) ' | sed 's/^/      /'
else
  echo '    ⚠️ 本地推理栈安装失败——应用照常起，知识库会显示为不可用'
fi

# 模型权重不在代码包里（568MB），必须单独放。**只检查、不下载**：
# 下载要联网、要挑源，不该由部署脚本替老师决定。
MODEL_DIR='$APP_DIR/models/bge-m3'
if [ -f "\$MODEL_DIR/onnx/model_int8.onnx" ] && [ -f "\$MODEL_DIR/tokenizer.json" ]; then
  echo "    模型权重在：\$(du -sh "\$MODEL_DIR" | cut -f1)"
else
  echo "    ⚠️ 找不到 BGE-M3 权重。知识库会显示为不可用。需要放在："
  echo "         \$MODEL_DIR/onnx/model_int8.onnx   （Xenova/bge-m3 的 int8 版本）"
  echo "         \$MODEL_DIR/tokenizer.json"
  echo "       或用 GONGZHI_BGE_M3 指向别的目录（systemd unit 里设）。"
fi

# 上传的临时文件目录。★ 必须存在且**在磁盘上**：
# systemd 开了 PrivateTmp，/tmp 是 tmpfs（内存），一份 300MB 的教材
# 会先占 300MB 内存再写盘，8GB 的盒子会被打爆。
mkdir -p '$APP_DIR/data/files' '$APP_DIR/data/tmp'
echo "    数据目录：\$(du -sh '$APP_DIR/data' | cut -f1)"
EOS

echo "==> 6/6 试跑（前台起 3 秒，确认能 import 且端口能绑）"
ssh_box bash -s <<EOS
set -euo pipefail
cd '$APP_DIR'
if ! venv/bin/python -c 'from web.backend.app import app; print("    应用导入成功")' 2>&1; then
  echo '    ✗ 导入失败'; exit 1
fi
venv/bin/python -c '
from web.backend.app import DIST
print("    前端目录:", DIST, "存在" if DIST.is_dir() else "★不存在★")
'
# -k 5：TERM 之后再给 5 秒，还在就 KILL。
# 关机时应用会等入库 worker 收尾（一次 OCR 是 5.2 秒级），正常情况下是瞬时的；
# 万一卡住，不能让部署脚本在这儿无限等下去。
timeout -k 5 8 venv/bin/uvicorn web.backend.app:app --host 0.0.0.0 --port 8000 --log-level warning &
sleep 2.5
if curl -fsS --max-time 2 http://127.0.0.1:8000/api/health >/dev/null; then
  echo '    本机探活 ✓'
else
  echo '    ✗ 本机探活失败'; exit 1
fi
# 知识库自己的状态。**如实打印**，包括不可用时的原因——
# 这一步是给部署的人看的，不是给老师看的。
echo '    知识库状态：'
curl -fsS --max-time 3 http://127.0.0.1:8000/api/kb/status \
  | venv/bin/python -c 'import json,sys; d=json.load(sys.stdin); print("      available =", d["available"], d.get("reason", ""))' \
  || echo '      ✗ 取不到 /api/kb/status'
wait 2>/dev/null || true
EOS

cat <<'MSG'

==> 部署完成。代码在盒子上跑得起来了。

启动为常驻服务（**需要 sudo，会开机自启**，确认后再执行）：

  ssh inspur@BOX_HOST
  sudo cp /home/inspur/gongzhi/web/systemd/gongzhi-web.service /etc/systemd/system/
  sudo systemctl daemon-reload
  sudo systemctl enable --now gongzhi-web
  systemctl status gongzhi-web
  journalctl -u gongzhi-web -f

之后教师的笔记本浏览器打开：  http://BOX_HOST:8000
知识库页面：                   http://BOX_HOST:8000/knowledge

⚠️ **部署完请跑一遍端到端验证**（在盒子上跑，不是开发机）：

  ssh inspur@BOX_HOST
  cd /home/inspur/gongzhi && bash web/verify-m1.sh

它把整个 M1 清单走一遍——现造几份测试资料（含一份**纯图片 PDF**，
用来验扫描件判定与 OCR 分支）、上传、等入库、抽查切块文本、
用课程内的真实问题检索、各道闸门（相似度预筛 / 模型接地拒答 / 脱敏上云）、
内存与概览延迟，最后给一张总账。
**它不 sudo、不装东西、不重启服务、不碰厂商的服务**，
测试资料默认保留（KEEP=0 则跑完删掉）。

教案模块（M2）另有一份：

  cd /home/inspur/gongzhi && bash web/verify-m2.sh

它验整门课规划、逐周生成、**相邻两周知识点不重复**、引用可溯源、
编辑留痕（生成版不许被动）、覆盖折算的纯净性、pptx/docx 导出
（★ 在盒子上**用渲染库读回**，不是只看文件大小）、上云闸门。
⚠️ 它**要花钱**：默认 4 次云端调用（规划 1 次 + 3 周），WEEKS=16 就是 17 次。
同样不 sudo、不装东西、不重启服务。

学生库与评级（M4）另有一份（**M3 没有，批改还挂着**）：

  cd /home/inspur/gongzhi && bash web/verify-m4.sh

它现造合成学生与两张表（CSV + 一份数值学号的 xlsx），把评级整条链走一遍：
零样本必须是 `null` 而不是 0 分、导入的四种结局、未决时整批一个字都不写、
确认后一次性置已核验、**重复行覆盖必须真的覆盖**、申诉发起即冻结 →
冻结期删记录被拒 → 裁决解冻。
⚠️ 它会往库里写合成数据（学号一律 `M4TEST*` / `99990001`，学期一律
2031-2032，**撞不上真实数据**），清理配方在它最后打印；
⚠️ 改配置那一段会**动全局权重**，但脚本自己会改回来并断言改回来了。

⚠️ 上面第 5 步如果报了「找不到 BGE-M3 权重」，先看清楚再继续：
   知识库会显示为不可用（原因写在页面上），上传、检索、答疑都用不了。
   把权重放到 /home/inspur/gongzhi/models/bge-m3/ 之后重启服务即可，
   不用重新部署。

⚠️ 第一次上传资料时才会真正加载模型（约 1.5 秒、830MB 常驻），
   所以**开机不会变慢**，但第一次检索会比之后慢一点。

只想临时试一下、不装服务：

  ssh inspur@BOX_HOST
  cd /home/inspur/gongzhi && venv/bin/uvicorn web.backend.app:app --host 0.0.0.0 --port 8000

MSG
