#!/usr/bin/env bash
# 在實體主機背景錄下 MEC 即時推論結果（給面板「歷史回放」用）。只讀，不改 VM。
#
#   bash tools/record_live.sh start [秒數]   開始（預設最多 1800 秒）
#   bash tools/record_live.sh status         看進度
#   bash tools/record_live.sh stop           停止並寫 meta.json
#
# 做法：開一條 SSH 通道到 VM1（172.16.6.x 只在 VM1 內部），再由 record_live.py 每 0.5 秒輪詢
#   MEC A /recent、MEC B /recent、匯聚服務 /api/live。輸出在 logs/replay_rec_<時間>/。
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"   # 專案根目錄
RUN="$ROOT/logs/.record_live"            # 存目前這次錄製的 PID 與資料夾
VM1="v2x@192.168.113.131"
mkdir -p "$RUN"

case "${1:-}" in
start)
  if [[ -f "$RUN/rec.pid" ]] && kill -0 "$(cat "$RUN/rec.pid")" 2>/dev/null; then
    echo "已經在錄：$(cat "$RUN/outdir")"; exit 1
  fi
  DUR="${2:-1800}"
  OUT="$ROOT/logs/replay_rec_$(date +%Y%m%d_%H%M%S)"
  mkdir -p "$OUT"
  # 通道的輸入輸出都導走，否則從遠端 ssh 呼叫本腳本時，ssh 會等它結束而卡住
  ssh -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=15 \
      -L 15002:172.16.6.10:5002 -L 15003:172.16.6.10:5003 -L 15010:172.16.6.10:5010 "$VM1" \
      </dev/null >/dev/null 2>&1 &
  TUN=$!
  echo $TUN > "$RUN/tunnel.pid"
  sleep 2
  kill -0 "$TUN" 2>/dev/null || { echo "SSH 通道開不起來"; exit 1; }
  echo "$OUT" > "$RUN/outdir"
  # 錄製程式結束（時間到或被 stop）後，自動關掉通道
  nohup bash -c '
    python3 -u "$1/tools/record_live.py" --out "$2" --duration "$3" &
    echo $! > "$4/rec.pid"
    wait $!
    kill "$5" 2>/dev/null
    rm -f "$4/rec.pid" "$4/tunnel.pid"
  ' _ "$ROOT" "$OUT" "$DUR" "$RUN" "$TUN" </dev/null > "$OUT/record.log" 2>&1 &
  sleep 2
  cat "$OUT/record.log"
  echo "錄製中：$OUT（最多 $DUR 秒）"
  ;;
status)
  OUT="$(cat "$RUN/outdir" 2>/dev/null || true)"
  if [[ -f "$RUN/rec.pid" ]] && kill -0 "$(cat "$RUN/rec.pid")" 2>/dev/null; then echo "錄製中：$OUT"; else echo "沒有在錄（最後一次：${OUT:-無}）"; fi
  [[ -n "$OUT" ]] && tail -n 5 "$OUT/record.log" && ls -la "$OUT"
  ;;
stop)
  # 送 SIGTERM 給錄製程式，它會寫完 meta.json 再結束；外層會接著關通道
  if [[ -f "$RUN/rec.pid" ]]; then kill "$(cat "$RUN/rec.pid")" 2>/dev/null || true; fi
  for i in 1 2 3 4 5 6 7 8 9 10; do
    [[ -f "$RUN/tunnel.pid" ]] || break; sleep 1
  done
  # 保險：還在的話直接關
  if [[ -f "$RUN/tunnel.pid" ]]; then kill "$(cat "$RUN/tunnel.pid")" 2>/dev/null || true; fi
  rm -f "$RUN/rec.pid" "$RUN/tunnel.pid"
  OUT="$(cat "$RUN/outdir" 2>/dev/null || true)"
  [[ -n "$OUT" ]] && tail -n 3 "$OUT/record.log" && ls -la "$OUT"
  ;;
*) sed -n '2,10p' "$0" ;;
esac
