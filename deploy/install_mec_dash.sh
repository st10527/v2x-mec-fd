#!/usr/bin/env bash
# install_mec_dash.sh：在 VM1 安裝匯聚服務（面板）mec-dash.service
#
# 在 VM1 上執行：bash ~/v2x-mec-fd/deploy/install_mec_dash.sh
#   --status   看狀態      --uninstall   停止並移除
#
# 寫法照 deploy/install_services.sh 的 mec-app-a/b：
#   ・綁 N6 位址 172.16.6.10:5010，所以排在 v2x-n6-addr.service 之後
#   ・Restart=always，掛掉 3 秒後自動重啟；開機自動起來
#   ・輸出接到 logs/mec_dash.out
# Kong 路由 /mec/dash → 172.16.6.10:5010 由 deploy/kong_routes.sh 建好（vm1_boot.sh 開機會補），這裡不動。
# 瀏覽器：http://172.16.6.100/mec/dash/（經 SSH 通道時見 docs）
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="${ROOT}/.venv/bin/python"
UNIT=/etc/systemd/system/mec-dash.service
ok()  { echo "  [OK]   $*"; }
die() { echo "  [FAIL] $*"; exit 1; }

case "${1:-install}" in
  --status)
    systemctl --no-pager status mec-dash | head -5
    curl -s -m 3 http://172.16.6.10:5010/healthz; echo
    exit 0 ;;
  --uninstall)
    sudo systemctl disable --now mec-dash 2>/dev/null || true
    sudo rm -f "$UNIT"; sudo systemctl daemon-reload
    ok "已移除 mec-dash.service"; exit 0 ;;
esac

[[ -x "$PY" ]] || die "找不到 $PY"
"$PY" -c "import fastapi, uvicorn, httpx" 2>/dev/null || die ".venv 缺 fastapi/uvicorn/httpx"
[[ -f "${ROOT}/dashboard/server.py" && -f "${ROOT}/dashboard/index.html" ]] || die "缺 dashboard/server.py 或 index.html"
mkdir -p "${ROOT}/logs"

sudo tee "$UNIT" >/dev/null <<EOF
[Unit]
Description=V2X dashboard aggregator (polls MEC /recent via Kong, port 5010)
After=network-online.target v2x-n6-addr.service
Wants=network-online.target v2x-n6-addr.service

[Service]
Type=simple
User=$(id -un)
WorkingDirectory=${ROOT}
ExecStart=${PY} -m uvicorn dashboard.server:app --host 172.16.6.10 --port 5010 --log-level warning
StandardOutput=append:${ROOT}/logs/mec_dash.out
StandardError=append:${ROOT}/logs/mec_dash.out
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable mec-dash >/dev/null 2>&1
sudo systemctl restart mec-dash
for _ in $(seq 20); do curl -s -m 1 http://172.16.6.10:5010/healthz >/dev/null && break; sleep 0.5; done
ok "mec-dash.service：$(systemctl is-active mec-dash)"
echo -n "  直打    172.16.6.10:5010/healthz          -> "; curl -s -m 3 http://172.16.6.10:5010/healthz || echo "失敗"; echo
echo -n "  經 Kong 172.16.6.100/mec/dash/healthz     -> "; curl -s -m 3 http://172.16.6.100/mec/dash/healthz \
  || echo "失敗（Kong 路由可能沒建，跑 deploy/kong_routes.sh）"; echo
