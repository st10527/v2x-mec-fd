#!/usr/bin/env bash
# install_mec_health.sh：在本機 VM1（192.168.113.131）裝上教材 p.43 的健康檢查 MEC App
#
# 教材做法：~/MEC-APP/test/app.py，uvicorn 綁 172.16.6.10:5000，Kong 路由 /mec/health
# 我們的差別：不開終端機手動跑，改用 systemd（mec-health.service），開機自動起來、掛掉自動重啟，
#             寫法照抄 deploy/install_services.sh 的 mec-app-a/b。
# Kong 路由 mec-health -> 172.16.6.10:5000 (/mec/health) 已由 deploy/kong_routes.sh 建好，不用動。
#
# 用法（在實體主機上執行）：bash tools/install_mec_health.sh
set -euo pipefail
VM1="v2x@192.168.113.131"

ssh -o BatchMode=yes "$VM1" 'bash -s' <<'REMOTE'
set -euo pipefail
PY="$HOME/v2x-mec-fd/.venv/bin/python"          # 已有 fastapi / uvicorn
[[ -x "$PY" ]] || { echo "[FAIL] 找不到 $PY"; exit 1; }

# 1. 教材 p.43 的 app.py（內容一字不改）
mkdir -p ~/MEC-APP/test
cat > ~/MEC-APP/test/app.py <<'PYAPP'
from fastapi import FastAPI, Request
import socket, time

app = FastAPI()
@app.get("/healthz")
def healthz():
    return {"status": "ok"}

@app.get("/v1/hello")
async def hello(req: Request):
    return {
        "msg": "hello from MEC app",
        "ts": time.time(),
        "hostname": socket.gethostname(),
        "client": req.client.host
    }
PYAPP
echo "[OK] 已寫入 ~/MEC-APP/test/app.py"

# 2. systemd 服務（綁 N6 位址，所以排在 v2x-n6-addr.service 之後）
sudo tee /etc/systemd/system/mec-health.service >/dev/null <<UNIT
[Unit]
Description=MEC health-check App (teaching material p.43, port 5000)
After=network-online.target v2x-n6-addr.service
Wants=network-online.target v2x-n6-addr.service

[Service]
Type=simple
User=$(id -un)
WorkingDirectory=$HOME/MEC-APP/test
ExecStart=$PY -m uvicorn app:app --host 172.16.6.10 --port 5000 --log-level info
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload
sudo systemctl enable --now mec-health
sleep 2
echo "[OK] mec-health.service: $(systemctl is-active mec-health)"

# 3. 驗證（VM1 本機）
echo -n "  直打 App  172.16.6.10:5000/healthz      -> "; curl -s -m 3 http://172.16.6.10:5000/healthz; echo
echo -n "  經 Kong   172.16.6.100/mec/health/healthz -> "; curl -s -m 3 http://172.16.6.100/mec/health/healthz || echo "失敗（Kong 路由可能沒建，跑 deploy/kong_routes.sh）"; echo
REMOTE

echo
echo "接著在 VM2 照教材 p.58 經 5G 驗證："
echo "  ssh v2x@192.168.113.132"
echo "  curl -m 3 --interface uesimtun0 http://172.16.6.10:5000/healthz"
echo "  curl -m 3 --interface uesimtun0 http://172.16.6.100/mec/health/v1/hello"
