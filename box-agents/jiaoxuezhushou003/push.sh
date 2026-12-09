#!/usr/bin/env bash
# 把「教学助手」智能体推上盒子。幂等，可反复跑。
#
# 做五件事：
#   1. agents.create 建智能体（走网关 RPC，和平台前端同一套）
#   2. 覆盖 IDENTITY.md / SOUL.md / AGENTS.md
#   3. 推 skills/ 到 workspace 的 skills 目录
#   4. 删 BOOTSTRAP.md（不做"出生仪式"——身份是我们写死的）
#   5. git 提交
#
# ★ SSH 纪律：不重定向 stdin（会破坏 askpass）；一次连接做完所有事（sshd 有认证频率限制）。
#
# 用法：
#   export BOX_PASS='...'
#   BOX_HOST=设备地址 ./push.sh
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BOX_HOST="${BOX_HOST:?用法: BOX_HOST=... BOX_PASS=... ./push.sh}"
BOX_USER="${BOX_USER:-inspur}"
BOX_PASS="${BOX_PASS:?需要 export BOX_PASS}"
AGENT_ID="jiaoxuezhushou003"
WS="/home/inspur/.openclaw/workspace-${AGENT_ID}"

WORK="$(mktemp -d)"
ASKPASS="$(mktemp)"
trap 'rm -rf "$WORK" "$ASKPASS"' EXIT

mkdir -p "$WORK/files"
cp "$HERE/IDENTITY.md" "$HERE/SOUL.md" "$WORK/files/"

# ★ 工作台入口：本机单一配置源 workbench.url，push 时分发到两处
#   ① AGENTS.md（每次会话都进模型上下文 —— 这才是"每条会话都带指引"的主力）
#   ② workspace 根的 workbench.url（技能脚本读它）
#
# 文件不存在或值是 `AUTO` 时**按 BOX_HOST 推导**：盒子和老师在同一局域网，
# 我们能 SSH 到的地址就是老师浏览器能打开的地址。部署时不用另填。
WORKBENCH_RAW=""
if [ -f "$HERE/workbench.url" ]; then
    WORKBENCH_RAW="$(tr -d '\r\n' < "$HERE/workbench.url")"
fi
case "$WORKBENCH_RAW" in
  ""|AUTO|auto)
    WORKBENCH="http://${BOX_HOST}:8000"
    echo "工作台地址：workbench.url=${WORKBENCH_RAW:-空} → 按 BOX_HOST 推导 = $WORKBENCH"
    ;;
  *)
    WORKBENCH="${WORKBENCH_RAW%/}"
    echo "工作台地址：workbench.url 显式指定 = $WORKBENCH"
    ;;
esac
sed "s|__WORKBENCH_URL__|$WORKBENCH|g" "$HERE/AGENTS.md" > "$WORK/files/AGENTS.md"
grep -q '__WORKBENCH_URL__' "$WORK/files/AGENTS.md" && {
  echo "★ AGENTS.md 里还有没替换掉的占位符，中止" >&2; exit 1; }
printf '%s\n' "$WORKBENCH" > "$WORK/workbench.url"

if [ -d "$HERE/skills" ]; then
  cp -r "$HERE/skills" "$WORK/skills"
else
  mkdir -p "$WORK/skills"
fi
tar -C "$WORK" -czf "$WORK/pkg.tgz" files skills workbench.url
B64="$(base64 -w0 < "$WORK/pkg.tgz")"
echo "包 $(wc -c < "$WORK/pkg.tgz") 字节 / base64 ${#B64}"
echo "技能: $(ls -1 "$WORK/skills" 2>/dev/null | tr '\n' ' ')"
echo "工作台: $WORKBENCH"

cat > "$ASKPASS" <<'ASKPASS_EOF'
#!/bin/sh
printf '%s\n' "$BOX_PASS"
ASKPASS_EOF
chmod 700 "$ASKPASS"
export BOX_PASS
export SSH_ASKPASS="$ASKPASS"
export SSH_ASKPASS_REQUIRE=force
export DISPLAY=:0

REMOTE_SCRIPT="$(cat <<REMOTE_EOF
set -u
AGENT_ID=$AGENT_ID
WS="$WS"

echo '=== 1) 建智能体（已存在则跳过）==='
if openclaw agents list 2>/dev/null | grep -qE "^- \$AGENT_ID\\\$"; then
  echo "已存在：\$AGENT_ID（跳过 create）"
else
  timeout 40 openclaw gateway call agents.create --json \\
    --params "{\\"name\\":\\"\$AGENT_ID\\",\\"workspace\\":\\"\$WS\\"}" 2>&1 | head -10
fi

echo
echo '=== 2) 推身份文件 + 技能 ==='
echo '$B64' | base64 -d > /tmp/_agent.tgz
rm -rf /tmp/_agentfiles && mkdir -p /tmp/_agentfiles
tar -xzf /tmp/_agent.tgz -C /tmp/_agentfiles
cp -f /tmp/_agentfiles/files/*.md "\$WS/"
cp -f /tmp/_agentfiles/workbench.url "\$WS/workbench.url"

mkdir -p "\$WS/skills"
cp -r /tmp/_agentfiles/skills/. "\$WS/skills/"
rm -rf /tmp/_agent.tgz /tmp/_agentfiles

echo '--- workspace 根 ---'
ls -1 "\$WS"/*.md "\$WS/workbench.url"
echo '--- 工作台入口（AGENTS.md 里）---'
grep -n '入口' "\$WS/AGENTS.md" | head -3
echo '--- skills ---'
ls -1 "\$WS/skills"
echo '--- edu_summary ---'
find "\$WS/skills/edu_summary" -type f | sed "s|\$WS/||"

echo
echo '=== 3) 删 BOOTSTRAP.md ==='
if [ -f "\$WS/BOOTSTRAP.md" ]; then rm -f "\$WS/BOOTSTRAP.md" && echo '已删'; else echo '(本来就没有)'; fi

echo
echo '=== 4) ★ 技能能不能跑（不经模型，直接执行）==='
PY=\$(command -v python3 || command -v python)
timeout 30 "\$PY" "\$WS/skills/edu_summary/scripts/main.py" 2>&1 | head -20
echo "退出码 \$?"

echo
echo '=== 5) 这个智能体能看到哪些技能 ==='
timeout 40 openclaw skills list --agent "\$AGENT_ID" 2>&1 \\
  | grep -vE 'duplicate|npm/projects|^[╭╰├]|Config warnings' | head -14

echo
echo '=== 6) git 提交 ==='
cd "\$WS" && git add -A && \\
  git -c user.name=deploy -c user.email=deploy@local \\
      commit -m "教学助手：身份三件套 + edu_summary 技能" 2>&1 | tail -3

echo
echo '=== 7) 结果 ==='
openclaw agents list 2>&1 | grep -vE 'duplicate|npm/projects|^\\s*│|^[╭╰├]|Config warnings' | grep -A3 'jiaoxuezhushou' | head -8
echo
echo DONE
REMOTE_EOF
)"

ssh -o StrictHostKeyChecking=no \
    -o UserKnownHostsFile=/dev/null \
    -o ConnectTimeout=20 \
    -o NumberOfPasswordPrompts=1 \
    -o PreferredAuthentications=publickey,password \
    "$BOX_USER@$BOX_HOST" "$REMOTE_SCRIPT"
