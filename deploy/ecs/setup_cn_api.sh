#!/usr/bin/env bash
# 给看板开通「单独分析」入口：在页面上输入股票代码，服务器替你触发一次完整分析。
#
# 用法（在 ECS 上）:
#   sudo bash /opt/trendradar-src/deploy/ecs/setup_cn_api.sh
#
# 它会做什么:
#   1. 安装一个只监听本机的小后端 /usr/local/bin/trendradar-api（systemd 服务 trendradar-api，开机自启、挂了自动拉起）。
#      它沿用定时触发已经在用的 GitHub 令牌（/etc/dsa-trigger.env，仍然只有 root 可读；服务本身用临时的无权限账号运行）
#   2. 在 nginx 的加密站点里加一条 /api/ 转发 —— 放在登录保护之内，没登录的人碰不到
#
# 前提：已经运行过 setup_cn_trigger.sh（有令牌）和 setup_cn_private.sh（有登录保护）。
# 可以重复运行（更新后端程序时也是重新运行本脚本）。
# 卸载：sudo systemctl disable --now trendradar-api && sudo rm /etc/systemd/system/trendradar-api.service /usr/local/bin/trendradar-api
#       （nginx 里的 /api/ 转发可以留着：后端不在时它只会返回 502，页面会提示入口未开通）
set -euo pipefail

DESTDIR="${DESTDIR:-}"                      # 仅测试用：所有文件写到这个目录下，不碰 systemd / nginx
SRC="${TR_SRC:-/opt/trendradar-src}"
API_PORT="${TR_API_PORT:-8787}"
TRIGGER_ENV="$DESTDIR/etc/dsa-trigger.env"
SITE="$DESTDIR/etc/nginx/sites-available/trendradar"
BIN="$DESTDIR/usr/local/bin/trendradar-api"
UNIT="$DESTDIR/etc/systemd/system/trendradar-api.service"

if [ -z "$DESTDIR" ] && [ "$(id -u)" -ne 0 ]; then echo "请用 root 执行：sudo bash $0" >&2; exit 1; fi
command -v python3 >/dev/null 2>&1 || { echo "缺少 python3，请先运行 setup_cn_web.sh 安装基础环境" >&2; exit 1; }
[ -f "$SRC/deploy/ecs/trendradar-api.py" ] || { echo "找不到 ${SRC}/deploy/ecs/trendradar-api.py，请确认仓库已同步（等 2 分钟或手动 git pull）" >&2; exit 1; }
[ -f "$TRIGGER_ENV" ] || { echo "找不到 ${TRIGGER_ENV}（GitHub 令牌）。请先运行 setup_cn_trigger.sh" >&2; exit 1; }
[ -f "$SITE" ] || { echo "找不到 nginx 站点 ${SITE}。请先运行 setup_cn_private.sh" >&2; exit 1; }
grep -q 'auth_basic_user_file' "$SITE" || { echo "nginx 站点还没有登录保护，不能开放触发入口。请先运行 setup_cn_private.sh" >&2; exit 1; }
mkdir -p "$(dirname "$BIN")" "$(dirname "$UNIT")"

# ---------- 1. 后端服务 ----------
echo "==> 1/2 安装后端服务 trendradar-api（只监听 127.0.0.1:${API_PORT}）"
install -m 755 "$SRC/deploy/ecs/trendradar-api.py" "$BIN"
cat > "$UNIT" <<EOF
# 由 setup_cn_api.sh 生成
[Unit]
Description=511 dashboard API (on-demand single stock analysis)
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=/usr/bin/env python3 ${BIN#"$DESTDIR"}
# 令牌文件只有 root 可读：由 systemd 读入后传给进程，进程本身用临时的无权限账号运行
EnvironmentFile=${TRIGGER_ENV#"$DESTDIR"}
Environment=TR_API_ADDR=127.0.0.1:${API_PORT}
DynamicUser=yes
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
MemoryMax=96M
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
if [ -z "$DESTDIR" ]; then
  systemctl daemon-reload
  systemctl enable trendradar-api >/dev/null 2>&1
  systemctl restart trendradar-api
  ANSWER=""
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    sleep 1
    ANSWER="$(curl -sS -m 30 "http://127.0.0.1:${API_PORT}/api/analyze/status" 2>/dev/null || true)"
    [ -n "$ANSWER" ] && break
  done
  if printf '%s' "$ANSWER" | grep -q '"ok": true'; then
    echo "    服务已启动，令牌可用（能查到分析任务列表）"
  elif [ -n "$ANSWER" ]; then
    echo "    服务已启动，但查询 GitHub 没成功：$(printf '%s' "$ANSWER" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("error",""))' 2>/dev/null || true)"
    echo "    入口照常安装；上面的问题解决后不用再运行本脚本"
  else
    echo "服务没有起来。最近的日志：" >&2
    journalctl -u trendradar-api -n 20 --no-pager >&2 || true
    exit 1
  fi
fi

# ---------- 2. nginx 转发 ----------
echo "==> 2/2 nginx：在登录保护之内转发 /api/"
if grep -q 'location /api/' "$SITE"; then
  echo "    已经配置过，跳过"
else
  cp -p "$SITE" "$SITE.rollback-api"
  API_PORT="$API_PORT" python3 - "$SITE" <<'PY'
import os
import re
import sys

path = sys.argv[1]
text = open(path, encoding="utf-8").read()
block = (
    "    # 单独分析的小后端（setup_cn_api.sh 安装），同样在登录保护之内\n"
    "    location /api/ {\n"
    "        proxy_pass http://127.0.0.1:%s;\n"
    "        proxy_set_header Authorization \"\";   # 登录密码只给 nginx 校验，不往后端传\n"
    "        proxy_read_timeout 60s;\n"
    "        client_max_body_size 2k;\n"
    "    }\n\n" % os.environ["API_PORT"]
)
# 插到加密站点的兜底规则 `location / {` 之前
new, count = re.subn(r"(?m)^(?=[ \t]*location / \{)", lambda m: block, text, count=1)
if count != 1:
    sys.exit("站点配置里找不到 `location / {`，不敢乱改。请重新运行 setup_cn_private.sh 后再运行本脚本")
open(path, "w", encoding="utf-8").write(new)
PY
  if [ -z "$DESTDIR" ]; then
    if nginx -t 2>/tmp/trendradar-nginx-test.log; then
      systemctl reload nginx
      rm -f "$SITE.rollback-api"
    else
      echo "nginx 配置检查没通过，已恢复原来的配置（页面不受影响）。错误信息：" >&2
      cat /tmp/trendradar-nginx-test.log >&2
      mv -f "$SITE.rollback-api" "$SITE"
      exit 1
    fi
  fi
fi

if [ -z "$DESTDIR" ]; then
  HTTPS_PORT="$(sed -n 's/^[[:space:]]*listen \([0-9][0-9]*\) ssl.*/\1/p' "$SITE" | head -n 1)"
  CODE="$(curl -sk -m 15 -o /dev/null -w '%{http_code}' "https://127.0.0.1:${HTTPS_PORT:-443}/api/analyze/status" 2>/dev/null || true)"
  if [ "$CODE" = "401" ]; then
    echo "    已生效：没登录访问 /api/ 会被拒绝（401），登录后才能用"
  else
    echo "    注意：没登录访问 /api/ 返回的是 ${CODE:-000}，预期是 401。请把这行输出发给我排查"
  fi
fi

echo
echo "完成。打开看板 → 「单独分析」，输入 6 位代码点「分析」即可。一次分析从点下去到出结果大约 5～10 分钟。"
