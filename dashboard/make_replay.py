"""把 record_live 錄下的 MEC 推論紀錄轉成面板「歷史回放」模式讀的精簡 JSON。

用法（在專案根目錄執行；只用標準函式庫，不需要 Docker 或 .venv）：

    python3 dashboard/make_replay.py <錄製資料夾> -o dashboard/replay_live_YYYYMMDD.json

錄製資料夾由 tools/record_live.sh 產生，需要 recent_a.jsonl.gz、recent_b.jsonl.gz、
meta.json（live.jsonl.gz 不用）。輸出檔名要符合 replay_live_YYYYMMDD.json，匯聚服務才會提供
（server.py 的白名單）；前端在 index.html 的 PLAYBACK_FILES 陣列加一筆即可選到。

輸出格式（version 2；11/28 #4a 起警示分兩份。version 1 只有一份 alerts＝max，前端仍相容）：

    {
      "version": 2,
      "meta": {
        "start": "2026-11-26 23:55", "end": "00:05",   # 台北時間（end 只有時分）
        "started_at": <epoch>, "ended_at": <epoch>,
        "source": "<錄製資料夾名稱>",
        "note": "...說明文字..."
      },
      "fields": [...frames 裡每台車陣列的欄位名稱...],
      "stat_fields": ["vehicles", "median_mec_ms", "median_t3_ms", "rate_hz"],
      "nodes": {
        "A": {
          "t0": 16.5,                 # 回放第一格的 sim_time；回放時間 t = sim_time - t0
                                      # （錄製的頭尾兩步不完整，已去掉；records 是去掉後的筆數）
          "duration": 95.5,           # 最後一格的 t
          "step": 0.1,                # 每格 0.1 秒；frames[k] 的 t = k * step
          "records": 55549,
          "model_path": "...", "model_round": null,
          "ids":   ["E_straight.4", ...],     # 車號字串表
          "lanes": ["E2C_0", ...],            # 車道字串表
          "frames": [ [ [車, x, y, heading, speed, 車道, risk_pred, risk_rule,
                         conflict_with, rule_target, rel_dist, ttc_now, t3_infer_ms], ... ], ... ],
          "stats":  [ [vehicles, median_mec_ms, median_t3_ms, rate_hz], ... ]   # 與 frames 一一對應
        },
        "B": {...}
      },
      "alerts_model": [ {node, t, ts, seq, vehicle_id, level, risk_pred, risk_rule, conflict_with,
                         rule_target, ttc_now, rel_dist, t3_infer_ms}, ... ],  # 純模型，依 t 由小到大
      "alerts_max":   [ ...同上，等級＝max(模型, 規則)... ]
    }

- frames 裡的「車」「車道」「conflict_with」「rule_target」是 ids／lanes 的索引；conflict_with、
  rule_target 沒有時是 null（對象車號不在 ids 裡時也是 null，實際錄製資料沒有這種情形）
- sim_time 每 0.1 秒一步且連續（實測沒有缺步），frames[k] 就是 sim_time = t0 + 0.1k 那一步的所有車
- stats：截至該格（含）最近 1000 筆的 T2+T3、T3 中位數；rate_hz 用 ts_recv 算錄製當時最近 5 秒每秒筆數
  （跟 server.py 相同定義；因 sender 跟不上真實速度，這是「實際每秒處理筆數」不是「每 0.1 秒模擬步」）
- alerts_model／alerts_max：照 server.py Aggregator.ingest 的規則重算，兩份只差等級怎麼算：
  alerts_model 等級 = max(risk_pred, 0)（純模型，面板預設）；alerts_max 等級 = max(risk_pred, risk_rule, 0)；
  同一台車等級升高（或第一次出現就 >= 1）才記一筆；超過 5 秒（ts_recv）沒看到的車視為離開（VEHICLE_TTL_S）。
  ts 用該筆的 ts_recv（面板時間欄顯示原始錄製時間）
- 四捨五入：座標、速度、heading、距離 0.1；TTC 0.01；毫秒 3 位
"""
from __future__ import annotations

import argparse
import gzip
import json
import statistics
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

STEP = 0.1
LAT_WINDOW = 1000       # 同 server.py
RATE_WINDOW_S = 5.0     # 同 server.py
VEHICLE_TTL_S = 5.0     # 同 server.py
TAIPEI = timezone(timedelta(hours=8))

FIELDS = ["vid", "x", "y", "heading", "speed", "lane", "risk_pred", "risk_rule",
          "conflict_with", "rule_target", "rel_dist", "ttc_now", "t3_infer_ms"]
STAT_FIELDS = ["vehicles", "median_mec_ms", "median_t3_ms", "rate_hz"]


def level(rec: dict[str, Any]) -> int:
    """與 server.py _level 相同：模型與規則取較高者（-1＝模型還沒輸出，當 0）。"""
    return max(int(rec.get("risk_pred") or 0), int(rec.get("risk_rule") or 0), 0)


def level_model(rec: dict[str, Any]) -> int:
    """與 server.py _level_model 相同：只看模型（-1＝模型還沒輸出，當 0）。"""
    return max(int(rec.get("risk_pred") or 0), 0)


LEVEL_FUNCS = {"model": level_model, "max": level}   # 同 server.py


def _r(v: Any, nd: int) -> Any:
    return None if v is None else round(float(v), nd)


def read_records(path: Path) -> list[dict[str, Any]]:
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


class Table:
    """字串 → 索引表。"""

    def __init__(self) -> None:
        self.items: list[str] = []
        self.index: dict[str, int] = {}

    def add(self, s: Any) -> int:
        s = str(s)
        if s not in self.index:
            self.index[s] = len(self.items)
            self.items.append(s)
        return self.index[s]


def step_index(sim_time: float, t0: float) -> int:
    return int(round((sim_time - t0) / STEP))


def build_alerts(node: str, recs: list[dict[str, Any]], t0: float, level_fn) -> list[dict[str, Any]]:
    """照 server.py 的規則算一份警示清單（等級由 level_fn 決定）。recs 需依 seq 排序。"""
    alerts: list[dict[str, Any]] = []
    prev: dict[str, tuple[int, float]] = {}      # 車號 → (上次等級, 上次 ts_recv)
    for r in recs:
        vid = str(r["vehicle_id"])
        lvl = level_fn(r)
        p = prev.get(vid)
        if p is not None and r["ts_recv"] - p[1] > VEHICLE_TTL_S:
            p = None                              # 太久沒看到＝已離開，server 會 prune 掉
        if lvl >= 1 and (p is None or lvl > p[0]):
            alerts.append({
                "node": node, "t": round(r["sim_time"] - t0, 1), "ts": round(r["ts_recv"], 3),
                "seq": r["seq"], "vehicle_id": r["vehicle_id"], "level": lvl,
                "risk_pred": r.get("risk_pred"), "risk_rule": r.get("risk_rule"),
                "conflict_with": r.get("conflict_with"), "rule_target": r.get("rule_target"),
                "ttc_now": _r(r.get("ttc_now"), 2), "rel_dist": _r(r.get("rel_dist"), 1),
                "t3_infer_ms": _r(r.get("t3_infer_ms"), 3),
            })
        prev[vid] = (lvl, r["ts_recv"])
    return alerts


def build_node(node: str, recs: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, list[dict[str, Any]]]]:
    """回傳 (nodes[node] 的內容, {"model": 警示清單, "max": 警示清單})。"""
    recs = sorted(recs, key=lambda r: r["seq"])
    # 頭尾兩步通常不完整（錄製在某一步送到一半時開始／結束，例如 A 第一步只有 2 台、第二步 28 台），去掉
    lo, hi = min(r["sim_time"] for r in recs), max(r["sim_time"] for r in recs)
    trimmed = [r for r in recs if lo < r["sim_time"] < hi]
    if trimmed:
        recs = trimmed
    t0 = min(r["sim_time"] for r in recs)
    n_steps = step_index(max(r["sim_time"] for r in recs), t0) + 1

    # 先把車號都登記（含 conflict_with／rule_target 指到的車），索引順序穩定
    ids, lanes = Table(), Table()
    for r in recs:
        ids.add(r["vehicle_id"])
    frames: list[list[list[Any]]] = [[] for _ in range(n_steps)]
    last_rec_of_step: list[int] = [-1] * n_steps   # 每格最後一筆在 recs 的位置（算 stats 用）

    def ref(v: Any) -> int | None:
        return None if v is None or v == "" else ids.index.get(str(v))

    for i, r in enumerate(recs):
        k = step_index(r["sim_time"], t0)
        frames[k].append([
            ids.index[str(r["vehicle_id"])], _r(r["x"], 1), _r(r["y"], 1), _r(r["heading"], 1),
            _r(r["speed"], 1), lanes.add(r.get("lane_id")), r.get("risk_pred"), r.get("risk_rule"),
            ref(r.get("conflict_with")), ref(r.get("rule_target")), _r(r.get("rel_dist"), 1),
            _r(r.get("ttc_now"), 2), _r(r.get("t3_infer_ms"), 3),
        ])
        last_rec_of_step[k] = max(last_rec_of_step[k], i)

    # stats：依 seq 順序累積，到每格最後一筆時取樣
    stats: list[list[Any]] = []
    t2t3: deque[float] = deque(maxlen=LAT_WINDOW)
    t3: deque[float] = deque(maxlen=LAT_WINDOW)
    recv: deque[float] = deque()
    first_recv = recs[0]["ts_recv"]
    pos = 0
    prev_stat: list[Any] = [0, None, None, None]
    for k in range(n_steps):
        end = last_rec_of_step[k]
        while pos <= end:
            r = recs[pos]
            if r.get("t2_feature_ms") is not None and r.get("t3_infer_ms") is not None:
                t2t3.append(r["t2_feature_ms"] + r["t3_infer_ms"])
                t3.append(r["t3_infer_ms"])
            recv.append(r["ts_recv"])
            pos += 1
        if end < 0:            # 這一步沒有任何紀錄（實際資料沒有），沿用上一格
            stats.append(prev_stat)
            continue
        now = recs[end]["ts_recv"]
        while recv and now - recv[0] > RATE_WINDOW_S:
            recv.popleft()
        span = min(RATE_WINDOW_S, now - first_recv)
        rate = round(len(recv) / span, 1) if span >= 1.0 else None   # 不到 1 秒的資料算不準
        prev_stat = [len(frames[k]),
                     round(statistics.median(t2t3), 3) if t2t3 else None,
                     round(statistics.median(t3), 3) if t3 else None,
                     rate]
        stats.append(prev_stat)

    # 警示：照 server.py 的規則，兩份
    alerts = {k: build_alerts(node, recs, t0, f) for k, f in LEVEL_FUNCS.items()}

    last = recs[-1]
    out = {
        "t0": round(t0, 1),
        "duration": round((n_steps - 1) * STEP, 1),
        "step": STEP,
        "records": len(recs),
        "model_path": last.get("model_path"),
        "model_round": last.get("model_round"),
        "ids": ids.items,
        "lanes": lanes.items,
        "frames": frames,
        "stats": stats,
    }
    return out, alerts


def fmt_taipei(ts: float, fmt: str = "%Y-%m-%d %H:%M") -> str:
    return datetime.fromtimestamp(ts, TAIPEI).strftime(fmt)


def build(rec_dir: Path) -> dict[str, Any]:
    meta_in = json.loads((rec_dir / "meta.json").read_text(encoding="utf-8"))
    nodes: dict[str, Any] = {}
    alerts: dict[str, list[dict[str, Any]]] = {k: [] for k in LEVEL_FUNCS}
    for n in ("a", "b"):
        recs = read_records(rec_dir / f"recent_{n}.jsonl.gz")
        if not recs:
            continue
        nodes[n.upper()], al = build_node(n.upper(), recs)
        for k in alerts:
            alerts[k].extend(al[k])
    for lst in alerts.values():
        lst.sort(key=lambda a: (a["t"], a["ts"]))

    started, ended = meta_in.get("started_at"), meta_in.get("ended_at")
    start_s = fmt_taipei(started) if started else "?"
    end_s = fmt_taipei(ended, "%H:%M") if ended else "?"   # 只寫時分（跨午夜也一樣，例如 23:55–00:05）
    counts = "、".join(f"{k} {v['records']:,} 筆（sim_time {v['t0']}～{round(v['t0'] + v['duration'], 1)}）"
                      for k, v in nodes.items())
    return {
        "version": 2,
        "meta": {
            "start": start_s,
            "end": end_s,
            "started_at": started,
            "ended_at": ended,
            "duration_s": meta_in.get("duration_s"),
            "source": rec_dir.name,
            "records": {k: v["records"] for k, v in nodes.items()},
            "note": (f"{start_s}–{end_s} 錄製的真實 MEC 推論結果（/recent 全部紀錄，{counts}）。"
                     "回放時間軸用 sim_time，1× = 真實車速；錄製當時 sender 跟不上真實速度，"
                     "所以錄製時間（時間欄）走得比回放時間快。"),
        },
        "fields": FIELDS,
        "stat_fields": STAT_FIELDS,
        "nodes": nodes,
        "alerts_model": alerts["model"],
        "alerts_max": alerts["max"],
    }


def main(argv: Iterable[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("rec_dir", type=Path, help="record_live 的錄製資料夾")
    ap.add_argument("-o", "--output", type=Path, required=True, help="輸出 JSON（replay_live_YYYYMMDD.json）")
    args = ap.parse_args(list(argv) if argv is not None else None)

    data = build(args.rec_dir)
    args.output.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    size = args.output.stat().st_size
    print(f"寫入 {args.output}（{size / 1e6:.2f} MB）")
    for k, v in data["nodes"].items():
        print(f"  {k}: {v['records']} 筆、{len(v['frames'])} 格（0～{v['duration']} s）、"
              f"{len(v['ids'])} 台車、警示 純模型 {sum(1 for a in data['alerts_model'] if a['node'] == k)} 筆／"
              f"AI＋TTC 規則 {sum(1 for a in data['alerts_max'] if a['node'] == k)} 筆")


if __name__ == "__main__":
    main()
