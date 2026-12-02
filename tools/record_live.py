#!/usr/bin/env python3
"""錄下 MEC 即時推論結果，給面板「歷史回放」用（2026-11-26，筆電 Claude）。

在實體主機上執行（只讀，不改 VM 上任何東西）；由 tools/record_live.sh 先開 SSH 通道再呼叫本程式。
每 0.5 秒輪詢一次，錄兩種資料：

  recent_a.jsonl.gz / recent_b.jsonl.gz   MEC App 的 /recent：每一則 BSM 的推論結果（0.1 秒解析度）
                                          含位置、方向、三個機率、衝突對象、前車、距離、T2/T3 時間戳
  live.jsonl.gz                           匯聚服務的 /api/live：面板當下看到的整份資料（0.5 秒一份）
  meta.json                               開始／結束時間、筆數、漏掉的筆數、MEC 是否重啟

只用 Python 標準函式庫。停止：Ctrl+C、kill（SIGTERM），或到 --duration 秒自動停。
"""
from __future__ import annotations

import argparse
import gzip
import json
import pathlib
import signal
import sys
import time
import urllib.request

STOP = False


def _stop(*_):
    global STOP
    STOP = True


def get_json(url: str, timeout: float = 3.0) -> dict:
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


class Node:
    """追蹤一個路口 /recent 的游標；從「開始錄的那一刻」往後錄，不抓舊的緩衝。"""

    def __init__(self, name: str, base: str, out: pathlib.Path) -> None:
        self.name, self.base = name, base.rstrip("/")
        self.fh = gzip.open(out / f"recent_{name}.jsonl.gz", "at", encoding="utf-8")
        self.since = None
        self.started = None
        self.count = self.gap = self.restarts = self.errors = 0

    def poll(self) -> None:
        if self.since is None:                       # 第一次：只取 latest_seq 當起點
            r = get_json(f"{self.base}/recent?since=0&limit=1")
            self.since, self.started = int(r["latest_seq"]), r["started"]
            return
        r = get_json(f"{self.base}/recent?since={self.since}&limit=5000")
        if r["started"] != self.started:             # MEC App 重啟：seq 從 1 重來
            self.restarts += 1
            self.started, self.since = r["started"], 0
            return
        self.gap += int(r.get("gap") or 0)
        for rec in r["records"]:
            self.fh.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
            self.since = max(self.since, int(rec["seq"]))
            self.count += 1

    def close(self) -> None:
        self.fh.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True, help="輸出資料夾（會自動建立）")
    ap.add_argument("--mec-a", default="http://127.0.0.1:15002")
    ap.add_argument("--mec-b", default="http://127.0.0.1:15003")
    ap.add_argument("--dash", default="http://127.0.0.1:15010")
    ap.add_argument("--interval", type=float, default=0.5)
    ap.add_argument("--duration", type=float, default=1800, help="最多錄幾秒，預設 30 分鐘")
    a = ap.parse_args(argv)

    out = pathlib.Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    nodes = [Node("a", a.mec_a, out), Node("b", a.mec_b, out)]
    live_fh = gzip.open(out / "live.jsonl.gz", "at", encoding="utf-8")
    meta = {"started_at": time.time(), "interval_s": a.interval,
            "sources": {"a": a.mec_a, "b": a.mec_b, "dash": a.dash}}
    live_count = live_err = 0
    t_end = time.monotonic() + a.duration
    last_report = 0.0
    print(f"開始錄製 → {out}（每 {a.interval} 秒，最多 {a.duration:.0f} 秒；Ctrl+C 或 kill 停止）", flush=True)

    while not STOP and time.monotonic() < t_end:
        t0 = time.monotonic()
        for n in nodes:
            try:
                n.poll()
            except Exception as e:                   # 連不上就記一筆，下一輪再試
                n.errors += 1
                if n.errors <= 5 or n.errors % 50 == 0:
                    print(f"[{n.name}] 讀取失敗（第 {n.errors} 次）：{e}", flush=True)
        try:
            live = get_json(f"{a.dash}/api/live")
            live["_recorded_at"] = time.time()
            live_fh.write(json.dumps(live, ensure_ascii=False, separators=(",", ":")) + "\n")
            live_count += 1
        except Exception as e:
            live_err += 1
            if live_err <= 5 or live_err % 50 == 0:
                print(f"[dash] 讀取失敗（第 {live_err} 次）：{e}", flush=True)
        if t0 - last_report >= 30:
            last_report = t0
            print(time.strftime("%H:%M:%S"),
                  " ".join(f"{n.name.upper()}:{n.count}筆" for n in nodes), f"面板快照:{live_count}", flush=True)
        time.sleep(max(0.0, a.interval - (time.monotonic() - t0)))

    for n in nodes:
        n.close()
    live_fh.close()
    meta.update({
        "ended_at": time.time(),
        "live_snapshots": live_count, "live_errors": live_err,
        "nodes": {n.name: {"records": n.count, "gap": n.gap, "restarts": n.restarts, "errors": n.errors}
                  for n in nodes},
    })
    meta["duration_s"] = round(meta["ended_at"] - meta["started_at"], 1)
    (out / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    print("結束：", json.dumps(meta["nodes"], ensure_ascii=False), f"面板快照 {live_count}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
