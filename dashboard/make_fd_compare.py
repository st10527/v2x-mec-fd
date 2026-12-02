"""產生面板「歷史回放 → 協同對照」用的 dashboard/replay_fdcompare_a.json（2026-11-28）。

目的：證明「聯邦蒸餾讓 A 學會了 B 本來就會的判斷」。A 路口測試時段 336 件危險事件中，
A 單獨訓練（第 0 輪）漏掉、聯邦蒸餾後（第 5 輪）抓到、而且 B 路口的模型（第 0 輪）本來就抓得到的 5 件，
每件取事件前 6 秒到後 1.5 秒、每 0.1 秒一格，畫面內所有車在三個模型下的危險機率與等級。

在專案根目錄執行（要 torch 與 data/replay_a_test.npz，見 README「從頭重現」第 2 段）：

    python dashboard/make_fd_compare.py
    python dashboard/make_fd_compare.py --check   # 只做一致性檢查，不寫檔

只讀，不改任何模型、門檻、資料或 training/events.py。

=== 為什麼數字跟 events.py 一定一致 ===
機率不是自己重算特徵，而是直接用 events.py 的重播快取 data/replay_a_test.npz 的 X（同一套 F.compute、
20 格視窗、edge padding）丟進模型（events.danger_scores）。快取只存整數車輛 id，所以這裡照
events.build_replay 一模一樣的迴圈再跑一次（同樣呼叫 F.compute 與 rule_baseline，iid() 的呼叫順序相同），
得到「整數 id → 車號」對照與每筆的座標；並逐筆檢查：
  ① 每一筆的 t、vid、partner、rule_target 與快取相同
  ② 事件視窗內每一筆自己算的 20 格特徵視窗與快取的 X 逐位元相同（float16）
  ③ 事件的 ev_a／ev_b／ev_t 與快取相同
  ④ 5 件事件用這裡的機率照 events.alert_metrics 的定義重算（事件前 3 秒到後 0.5 秒、雙方任一台
     p >= 危險門檻）：A 第 0 輪都漏、A 第 5 輪與 B 第 0 輪都抓到，且與 logs/fd_events_20261127.json 一致
任何一項不符就中止，不寫檔。

輸出格式（version 1，kind "fd_compare"）：
{
  "version": 1, "kind": "fd_compare", "site": "A", "split": "test",
  "meta": {"title", "caption"（圖下說明原文）, "note", "generated_at", "generated_by",
           "lookback_s": 3.0, "after_tol_s": 0.5, "pre_s": 6.0, "post_s": 1.5, "step": 0.1,
           "totals": {"events": 336, "a0_caught": 324, "a5_caught": 329, "gained": 5, "lost": 0}},
  "models": [{"key": "a0", "label", "short", "weights": "models/a/round_0.pt",
              "caution": 0.98, "danger": 0.98}, …b0, a5],
  "fields": ["vid", "x", "y", "heading", "speed", "conflict_with", "p_a0", "p_b0", "p_a5",
             "lv_a0", "lv_b0", "lv_a5"],
  "events": [{
      "no": 1, "ev_index": 18, "t_event": 3137.3,
      "t_start": 3131.4,                # frames[k] 的 sim_time = t_start + 0.1k
      "ids": ["N_straight.12", …],       # 本件的車號表；frames 的 vid／conflict_with 是索引
      "a": 0, "b": 1, "a_id": "…", "b_id": "…",
      "type": "N_straight×W_left", "type_text": "北側直行 × 西側左轉（交叉）", "view": [x0, y0, size],
      "summary": {"a0": {"max_p", "caught": false, "first_t": null, "lead_s": null, "lead_capped": false,
                         "max_p_vehicle": "…"}, "b0": {…}, "a5": {…}},
      "frames": [[[vid, x, y, heading, speed, conflict_with, p_a0, p_b0, p_a5, lv_a0, lv_b0, lv_a5], …], …]
  }, …]
}
- 等級：各模型用自己的門檻（models/{a,b}/thresholds.json），p >= 危險 → 2、p >= 注意 → 1、否則 0；
  等級用未四捨五入的機率算，所以畫面顏色與 events.py 完全一致（顯示的機率四捨五入到 4 位）
- 只存視野外擴 10 m 內的車；view = [x0, y0, size]（SUMO 座標、y 往北）是面板這件的視野：
  框住兩台事件車整段（事件前 6 秒到後 1.5 秒）軌跡＋15 m 邊界、至少 90 m 見方。
  （第 4 件的後車在事件前 3 秒還在路口中心 100 m 外，用面板原本 ±100 m 的畫面會看不到）
- summary：事件兩台車在「事件前 3 秒到後 0.5 秒」（events.py 的抓到判準）內的最高機率（無條件捨去到
  4 位，避免四捨五入後看起來達到門檻）、是否有任一台 >= 危險門檻、第一次 >= 危險門檻的時間與比事件早幾秒。
  lead_capped = true 表示判準視窗一開始（事件前 3 秒）就已經在警示，實際可能更早（面板顯示「3.0 秒以上」）
- conflict_with：features.py 選的衝突對象（模型的輸入之一），不在本件車號表就是 null
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
from collections import deque
from datetime import datetime, timezone

import numpy as np

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mec_app import config, features as F, rule_baseline as R  # noqa: E402
from training import events as E  # noqa: E402
from training.build_dataset import _geometry_for, iter_frames  # noqa: E402
from training.lead_time import AFTER_TOL_S  # noqa: E402

SITE, SPLIT = "a", "test"
PRE_S, POST_S = 6.0, 1.5
VIEW_MIN, VIEW_MARGIN = 90.0, 15.0    # 每件事件的視野：框住兩台事件車整段軌跡＋邊界，至少 90 m
VIEW_PAD = 10.0                       # 存視野外 10 m 內的車（車身跨邊界時才畫得完整）
OUT = ROOT / "dashboard" / "replay_fdcompare_a.json"
FD_EVENTS = ROOT.parent / "logs" / "fd_events_20261127.json"   # 筆電 Claude 11/27 的分析結果

MODELS = [  # (key, 節點, 權重, 按鈕文字, 短名)
    ("a0", "a", "round_0", "A 單獨（第 0 輪）", "A 單獨"),
    ("b0", "b", "round_0", "B 的模型（第 0 輪）", "B 的模型"),
    ("a5", "a", "round_5", "A 協同後（第 5 輪）", "A 協同後"),
]
FIELDS = ["vid", "x", "y", "heading", "speed", "conflict_with",
          "p_a0", "p_b0", "p_a5", "lv_a0", "lv_b0", "lv_a5"]
CAPTION = ("A 路口測試時段 336 件危險事件：A 單獨訓練抓到 324 件，聯邦蒸餾後 329 件；"
           "新抓到的 5 件 B 路口的模型本來就抓得到，且沒有新漏掉任何一件。")
DIR_TEXT = {"N": "北側", "S": "南側", "E": "東側", "W": "西側"}
MOVE_TEXT = {"left": "左轉", "right": "右轉", "straight": "直行"}
OPPOSITE = {"N": "S", "S": "N", "E": "W", "W": "E"}


class Mismatch(RuntimeError):
    pass


def tcode(t) -> np.ndarray:
    """與 events._enc 相同的時間編碼（0.1 秒為單位的整數）。"""
    return np.rint(np.asarray(t, np.float64) * E.TSCALE).astype(np.int64)


def replay_with_ids(cfg: dict, rep: dict, ev_windows: list[tuple[float, float]]):
    """照 events.build_replay 的迴圈再跑一次，回傳 (車號表, 事件視窗內每筆 {row: 資料})。

    iid() 的呼叫順序與 build_replay 完全相同（ego → partner → rule target，事件 a → b），
    所以整數 id 對得上快取。同時逐筆比對快取的 t／vid／partner／rule_target，事件視窗內再比 X。
    """
    scen_key = config.node(SITE)["scenario"]
    signalized = bool(cfg["sumo"]["scenarios"][scen_key]["signalized"])
    steps = int(cfg["window"]["steps"])
    step_len = float(cfg["sumo"]["step_length"])
    t0, t1 = E._window(SITE, SPLIT, cfg)
    states, _ = E._sources(SITE, cfg, SPLIT)
    geom = _geometry_for(scen_key, cfg)
    if not np.allclose([t0, t1], rep["window"]):
        raise Mismatch(f"測試時段 {t0}–{t1} 與快取 {rep['window']} 不同")

    ids: dict[str, int] = {}

    def iid(v):
        if v is None:
            return -1
        if v not in ids:
            ids[v] = len(ids)
        return ids[v]

    lo = min(a for a, _ in ev_windows)
    hi = max(b for _, b in ev_windows)
    windows: dict[str, deque] = {}
    last_seen: dict[str, float] = {}
    rows: dict[int, dict] = {}
    row = 0
    c_t, c_v, c_p, c_r = rep["t"], rep["vid"], rep["partner"], rep["rule_target"]
    n_x_checked = 0
    warm = t0 - steps * step_len
    for t, frame in iter_frames(states):
        if t < warm:
            continue
        if t > t1:
            break
        tc = int(tcode(t))
        in_any = lo <= t <= hi and any(a <= t <= b for a, b in ev_windows)
        for ego in frame:
            norm, _, conflict = F.compute(ego, frame, geom, signalized, cfg)
            q = windows.get(ego.vehicle_id)
            if q is None:
                q = windows[ego.vehicle_id] = deque(maxlen=steps)
            q.append(norm)
            last_seen[ego.vehicle_id] = t
            if t < t0:
                continue
            lvl, _, target = R.evaluate_platform(ego, frame, cfg)
            v, p, r = iid(ego.vehicle_id), iid(conflict.partner_id), iid(target)
            if (int(tcode(c_t[row])) != tc or c_v[row] != v or c_p[row] != p or c_r[row] != r):
                raise Mismatch(f"第 {row} 筆與快取不同：t={t} vid={v}/{c_v[row]} "
                               f"partner={p}/{c_p[row]} target={r}/{c_r[row]}")
            if in_any:
                w = list(q)
                if len(w) < steps:
                    w = [w[0]] * (steps - len(w)) + w
                if not np.array_equal(np.stack(w).astype(np.float16), rep["X"][row]):
                    raise Mismatch(f"第 {row} 筆（t={t}、{ego.vehicle_id}）的特徵視窗與快取 X 不同")
                n_x_checked += 1
                rows[row] = {"t": t, "vid": ego.vehicle_id, "x": ego.x, "y": ego.y,
                             "heading": ego.heading, "speed": ego.speed,
                             "partner": conflict.partner_id}
            row += 1
        if len(windows) > 500:
            for v in [v for v, s in last_seen.items() if t - s > 1.0]:
                windows.pop(v, None); last_seen.pop(v, None)
    if row != len(c_t):
        raise Mismatch(f"重跑 {row} 筆，快取 {len(c_t)} 筆")
    print(f"  重跑 {row:,} 筆與快取的 t／vid／partner／rule_target 全部相同；"
          f"事件視窗內 {n_x_checked:,} 筆特徵視窗與快取 X 逐位元相同", flush=True)
    return ids, rows


def event_type(a_id: str, b_id: str) -> tuple[str, str]:
    def part(v):
        d, _, rest = v.partition("_")
        return d, rest.split(".")[0]
    (da, ma), (db, mb) = part(a_id), part(b_id)
    if da == db:
        rel = "同向追撞"
    elif OPPOSITE.get(da) == db:
        rel = "對向"
    else:
        rel = "交叉"
    code = f"{da}_{ma}×{db}_{mb}"
    text = (f"{DIR_TEXT.get(da, da)}{MOVE_TEXT.get(ma, ma)} × "
            f"{DIR_TEXT.get(db, db)}{MOVE_TEXT.get(mb, mb)}（{rel}）")
    return code, text


def caught_info(rep, scores, tau, ev_i, lookback):
    """events.alert_metrics（pair=False）對單一事件的判斷：事件前 lookback 秒到後 0.5 秒，
    ev_a 或 ev_b 任一筆 p >= tau 即抓到；回傳 (抓到, 第一次警示時間, 視窗內兩車最高機率, 最高的是哪台)。"""
    ev_t = float(rep["ev_t"][ev_i])
    lo_c, hi_c = int(tcode(ev_t - lookback)), int(tcode(ev_t + AFTER_TOL_S))
    tc = tcode(rep["t"])
    sel = ((rep["vid"] == rep["ev_a"][ev_i]) | (rep["vid"] == rep["ev_b"][ev_i])) & (tc >= lo_c) & (tc <= hi_c)
    idx = np.nonzero(sel)[0]
    if not len(idx):
        return False, None, None, None
    s = scores[idx]
    warn = idx[s >= tau]
    first = float(tc[warn].min()) / E.TSCALE if len(warn) else None
    k = idx[int(np.argmax(s))]
    return bool(len(warn)), first, float(s.max()), int(rep["vid"][k])


def level(p: float, th: dict) -> int:
    return 2 if p >= th["danger"] else (1 if p >= th["caution"] else 0)


def build(check_only: bool = False) -> dict:
    cfg = config.load()
    lookback = float(cfg["label"]["horizon_seconds"])
    th_all = {n: json.loads((ROOT / "models" / n / "thresholds.json").read_text()) for n in "ab"}
    th = {k: th_all[n][w] for k, n, w, _, _ in MODELS}

    print("讀重播快取與三個模型…", flush=True)
    rep = E.load_replay(SITE, SPLIT, cfg)
    scores = {k: E.danger_scores(E.load_weights(n, w), rep) for k, n, w, _, _ in MODELS}

    # 依 events.py 定義重算 336 件，找出「A 第 0 輪漏、第 5 輪抓到、B 第 0 輪抓到」的事件
    n_ev = len(rep["ev_t"])
    caught = {k: np.array([caught_info(rep, scores[k], th[k]["danger"], i, lookback)[0]
                           for i in range(n_ev)]) for k in scores}
    gained = np.nonzero(~caught["a0"] & caught["a5"])[0]
    lost = np.nonzero(caught["a0"] & ~caught["a5"])[0]
    chosen = [int(i) for i in gained if caught["b0"][i]]
    totals = {"events": int(n_ev), "a0_caught": int(caught["a0"].sum()),
              "a5_caught": int(caught["a5"].sum()), "b0_caught": int(caught["b0"].sum()),
              "gained": int(len(gained)), "lost": int(len(lost)), "gained_and_b0": len(chosen)}
    print(f"  事件 {n_ev} 件：A0 抓到 {totals['a0_caught']}、A5 {totals['a5_caught']}、"
          f"B0 {totals['b0_caught']}；新抓到 {len(gained)}（B0 本來就會 {len(chosen)}）、新漏掉 {len(lost)}", flush=True)

    # 與筆電 Claude 11/27 的結果（fd_events.py，交接包 §7 重現）比對
    if FD_EVENTS.exists():
        ref = json.loads(FD_EVENTS.read_text())["sites"]["a"]["danger"]
        exp = [e["ev_index"] for e in ref["gained_examples"]]
        same = (ref["events"], ref["r0_caught"], ref["r5_caught"], ref["other_r0_caught"],
                ref["gained"], ref["lost"], exp) == \
               (n_ev, totals["a0_caught"], totals["a5_caught"], totals["b0_caught"],
                len(gained), len(lost), chosen)
        if not same:
            raise Mismatch(f"與 {FD_EVENTS.name} 不一致：期待事件 {exp}，得到 {chosen}")
        for e in ref["gained_examples"]:
            i = e["ev_index"]
            if (int(rep["ev_a"][i]), int(rep["ev_b"][i])) != (e["a"], e["b"]) or \
                    abs(float(rep["ev_t"][i]) - e["t"]) > 1e-3:
                raise Mismatch(f"事件 {i} 的車輛／時間與 {FD_EVENTS.name} 不同")
        print(f"  ✔ 與 {FD_EVENTS.name} 一致：事件 {chosen}", flush=True)
    else:
        print(f"  （找不到 {FD_EVENTS}，略過與 11/27 結果的比對）", flush=True)
    if len(chosen) != 5:
        raise Mismatch(f"預期 5 件，得到 {len(chosen)} 件")

    ev_windows = [(float(rep["ev_t"][i]) - PRE_S - 1e-6, float(rep["ev_t"][i]) + POST_S + 1e-6)
                  for i in chosen]
    print("照 events.build_replay 的順序重跑測試時段，重建車號對照…", flush=True)
    ids, rows = replay_with_ids(cfg, rep, ev_windows)
    name = {v: k for k, v in ids.items()}

    events = []
    for no, (i, (w_lo, w_hi)) in enumerate(zip(chosen, ev_windows), 1):
        ev_t = float(rep["ev_t"][i])
        a_id, b_id = name[int(rep["ev_a"][i])], name[int(rep["ev_b"][i])]
        rws = sorted((r for r, d in rows.items() if w_lo <= d["t"] <= w_hi), key=lambda r: r)
        times = sorted({rows[r]["t"] for r in rws})
        t_start = times[0]
        # 每格都要有：0.1 秒連續
        if [int(tcode(t)) for t in times] != list(range(int(tcode(t_start)), int(tcode(t_start)) + len(times))):
            raise Mismatch(f"事件 {i} 的時間格不連續")
        table: dict[str, int] = {}

        def ref_(v):
            if v is None:
                return None
            if v not in table:
                table[v] = len(table)
            return table[v]
        ref_(a_id); ref_(b_id)
        # 視野：框住兩台事件車整段軌跡＋邊界；只存視野外擴 VIEW_PAD 內的車（面板只畫視野內）
        pts = np.array([(rows[r]["x"], rows[r]["y"]) for r in rws if rows[r]["vid"] in (a_id, b_id)])
        lo_xy, hi_xy = pts.min(0) - VIEW_MARGIN, pts.max(0) + VIEW_MARGIN
        size = float(max(VIEW_MIN, *(hi_xy - lo_xy)))
        cx, cy = (lo_xy + hi_xy) / 2
        view = [round(float(np.clip(cx - size / 2, 0, 400 - size)), 1),
                round(float(np.clip(cy - size / 2, 0, 400 - size)), 1), round(size, 1)]
        visible = [r for r in rws
                   if view[0] - VIEW_PAD <= rows[r]["x"] <= view[0] + size + VIEW_PAD
                   and view[1] - VIEW_PAD <= rows[r]["y"] <= view[1] + size + VIEW_PAD]
        for r in visible:
            ref_(rows[r]["vid"])
        frames: list[list] = [[] for _ in times]
        for r in visible:
            d = rows[r]
            k = int(tcode(d["t"]) - tcode(t_start))
            ps = [float(scores[m][r]) for m, *_ in MODELS]
            p_ = d["partner"]
            frames[k].append([table[d["vid"]], round(d["x"], 1), round(d["y"], 1), round(d["heading"], 1),
                              round(d["speed"], 1), table.get(p_) if p_ is not None else None,
                              *[round(p, 4) for p in ps],
                              *[level(p, th[m]) for p, (m, *_) in zip(ps, MODELS)]])
        summary = {}
        for m, *_ in MODELS:
            ok, first, mx, mxv = caught_info(rep, scores[m], th[m]["danger"], i, lookback)
            capped = first is not None and int(tcode(first)) == int(tcode(ev_t - lookback))
            summary[m] = {"caught": ok, "max_p": float(np.floor(mx * 1e4) / 1e4),
                          "max_p_vehicle": name.get(mxv), "first_t": first,
                          "lead_s": round(ev_t - first, 1) if first is not None else None,
                          "lead_capped": capped}
        if summary["a0"]["caught"] or not summary["a5"]["caught"] or not summary["b0"]["caught"]:
            raise Mismatch(f"事件 {i} 不是「A0 漏、A5 與 B0 抓到」：{summary}")
        # 事件兩台車在畫面內（否則面板看不到）
        for v in (a_id, b_id):
            if not any(rows[r]["vid"] == v for r in visible):
                raise Mismatch(f"事件 {i} 的 {v} 不在畫面內")
        code, text = event_type(a_id, b_id)
        events.append({
            "no": no, "ev_index": i, "t_event": round(ev_t, 2), "t_start": round(t_start, 1),
            "ids": list(table), "a": table[a_id], "b": table[b_id], "a_id": a_id, "b_id": b_id,
            "type": code, "type_text": text, "view": view, "summary": summary, "frames": frames,
        })
        s = summary
        print(f"  第 {no} 件 ev {i}：t={ev_t:.2f} {a_id} × {b_id}（{text}）"
              f"｜A0 max {s['a0']['max_p']:.4f} 未警示｜B0 {s['b0']['max_p']:.4f} 早 {s['b0']['lead_s']} s"
              f"｜A5 {s['a5']['max_p']:.4f} 早 {s['a5']['lead_s']} s｜{len(frames)} 格、{len(table)} 台車", flush=True)

    # 用寫進檔案的等級（未四捨五入的機率算的）再驗一次抓到與否
    for ev in events:
        a, b = ev["a"], ev["b"]
        for m_i, (m, *_) in enumerate(MODELS):
            lv_col = FIELDS.index(f"lv_{m}")
            hit = False
            for k, fr in enumerate(ev["frames"]):
                t = ev["t_start"] + 0.1 * k
                if ev["t_event"] - lookback - 1e-6 <= t <= ev["t_event"] + AFTER_TOL_S + 1e-6:
                    hit |= any(row[0] in (a, b) and row[lv_col] == 2 for row in fr)
            if hit != ev["summary"][m]["caught"]:
                raise Mismatch(f"第 {ev['no']} 件 {m}：檔案裡的等級與抓到判斷不一致")
    print("  ✔ 檔案裡的等級：5 件 A0 都漏、B0 與 A5 都抓到", flush=True)

    return {
        "version": 1, "kind": "fd_compare", "site": "A", "split": SPLIT,
        "meta": {
            "title": "協同對照：A 路口 5 件（蒸餾前漏、蒸餾後抓到）",
            "caption": CAPTION,
            "note": ("A 路口測試時段的 SUMO 車流離線重播（與 training/events.py 相同的特徵與視窗），"
                     "三個模型各自的危險機率；純模型判斷（不含 TTC 規則）。"),
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "generated_by": "dashboard/make_fd_compare.py",
            "lookback_s": lookback, "after_tol_s": AFTER_TOL_S,
            "pre_s": PRE_S, "post_s": POST_S, "step": 0.1, "totals": totals,
        },
        "models": [{"key": k, "label": lab, "short": sh, "weights": f"models/{n}/{w}.pt",
                    "caution": th[k]["caution"], "danger": th[k]["danger"]} for k, n, w, lab, sh in MODELS],
        "fields": FIELDS,
        "events": events,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("-o", "--output", type=pathlib.Path, default=OUT)
    ap.add_argument("--check", action="store_true", help="只做一致性檢查，不寫檔")
    a = ap.parse_args(argv)
    try:
        data = build(a.check)
    except Mismatch as e:
        print("✘ 一致性檢查失敗：", e, file=sys.stderr)
        return 1
    if a.check:
        print("一致性檢查全部通過（--check，不寫檔）")
        return 0
    a.output.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"寫入 {a.output}（{a.output.stat().st_size / 1e6:.2f} MB）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
