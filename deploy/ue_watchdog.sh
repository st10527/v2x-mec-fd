#!/usr/bin/env bash
# VM2 的 UE 看門狗 v2（由 deploy/install_services.sh 安裝成 /usr/local/bin/ue-watchdog）
# 由 ueransim-watchdog.timer 每 30 秒執行一次（timer 沿用原本的，不用改）。
#
# v1 只檢查 uesimtun0 有沒有 10.60.x 位址。11/12 → 11/23 實際發生過：UE 掉進 RRC-IDLE 後
# 喚醒失敗（RRC Setup Request 沒回應、T3517/T3510 逾時），uesimtun0 和位址都還在，
# v1 認為正常，5G 斷了 11 天沒人發現。
#
# v2 的判斷順序：
#   1. 沒有 uesimtun0 位址      → 同 v1：過了開機寬限期就重啟 gNB + UE
#   2. 有位址 → 經 5G 實際打 3 個端點（任一個通就算 5G 正常）：
#        a. 172.16.6.100/mec/health/healthz  （經 DNAT + Kong，教材 p.58 的完整路徑）
#        b. 172.16.6.10:5000/healthz          （直打健康檢查 App，跳過 Kong）
#        c. 172.16.6.10:5002/healthz          （直打 MEC App A，跳過 Kong）
#      - 全部不通，連續 FAIL_MAX 次 → 重啟 gNB + UE
#      - b/c 通但 a 不通          → 5G 正常、是 Kong/DNAT 的問題，重啟 UE 沒用，只記 log
#   3. 重啟後 COOLDOWN_S 秒內不再重啟（VM1 整台掛掉時避免一直重啟）
#
# 看紀錄：sudo journalctl -t ue-watchdog
set -u
IF="${UE_IF:-uesimtun0}"
GRACE_S=40          # UE 剛啟動時給它時間完成註冊
FAIL_MAX=2          # 連續幾次（每次間隔 30 秒）都不通才重啟
COOLDOWN_S=120      # 重啟後多久內不再重啟
STATE=/run/ue-watchdog
mkdir -p "$STATE"

log() { logger -t ue-watchdog "$*"; }
uptime_s() { awk '{printf "%d", $1}' /proc/uptime; }

restart_ran() {
  # 沒有紀錄（例如剛開機，/run 是 tmpfs 會被清空）＝從沒重啟過，不套用冷卻。
  # 11/24 修正：原本沒紀錄時當成 0，開機前 120 秒 uptime 本來就 < 120，會被誤判成「剛重啟過」而白等。
  if [[ -f "$STATE/last_restart" ]] && (( $(uptime_s) - $(cat "$STATE/last_restart") < COOLDOWN_S )); then
    log "$1；但 ${COOLDOWN_S}s 內剛重啟過，這次先不動"
    return
  fi
  log "$1 → 重啟 gNB 與 UE"
  systemctl restart ueransim-gnb
  sleep 4
  systemctl restart ueransim-ue
  uptime_s > "$STATE/last_restart"
  echo 0 > "$STATE/fails"
}

# 1. UE 有沒有位址（v1 原本的檢查）
if ! ip -4 addr show "$IF" 2>/dev/null | grep -q 'inet 10\.60\.'; then
  since=$(systemctl show ueransim-ue -p ActiveEnterTimestampMonotonic --value)
  now=$(awk '{printf "%d", $1 * 1000000}' /proc/uptime)
  (( since > 0 && now - since < GRACE_S * 1000000 )) && exit 0
  restart_ran "${IF} 沒有位址"
  exit 0
fi

# 2. 經 5G 實際打打看
probe() { curl -s -o /dev/null -m 5 -w '%{http_code}' --interface "$IF" "$1" 2>/dev/null | grep -q '^200$'; }
via_kong=0; direct=0
probe "http://172.16.6.100/mec/health/healthz" && via_kong=1
if (( via_kong == 0 )); then
  probe "http://172.16.6.10:5000/healthz" && direct=1
  (( direct == 0 )) && probe "http://172.16.6.10:5002/healthz" && direct=1
fi

if (( via_kong == 1 )); then
  echo 0 > "$STATE/fails"
  exit 0
fi

if (( direct == 1 )); then
  echo 0 > "$STATE/fails"
  log "5G 正常（直打 MEC App 通），但經 Kong 的 /mec/health 不通：問題在 VM1 的 Kong/DNAT，重啟 UE 無效；請在 VM1 跑 deploy/vm1_boot.sh"
  exit 0
fi

fails=$(( $(cat "$STATE/fails" 2>/dev/null || echo 0) + 1 ))
echo "$fails" > "$STATE/fails"
if (( fails < FAIL_MAX )); then
  log "經 ${IF} 三個端點都不通（第 ${fails}/${FAIL_MAX} 次），下次再確認"
  exit 0
fi
restart_ran "經 ${IF} 連續 ${fails} 次都打不到 MEC（UE 可能卡在 RRC-IDLE）"
