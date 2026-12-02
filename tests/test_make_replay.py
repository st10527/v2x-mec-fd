"""dashboard/make_replay.py 的測試：用合成的錄製資料夾確認格子、索引、統計與警示規則。

只用暫存資料夾，不碰 repo 的 data/、models/、logs/。
"""
from __future__ import annotations

import gzip
import json
import pathlib
import shutil
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import dashboard.make_replay as M                  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f"  — {detail}" if detail and not cond else ""))


def rec(seq, node, sim_time, vid, rp=0, rr=0, cw=None, rt=None, ts=1000.0):
    return {"seq": seq, "node": node, "msg_id": str(seq), "sim_time": sim_time, "vehicle_id": vid,
            "x": 200.04, "y": 150.06, "speed": 12.345, "heading": 90.0, "lane_id": "W2C_0",
            "risk_pred": rp, "risk_rule": rr, "probs": [1, 0, 0], "conflict_with": cw, "rule_target": rt,
            "rel_dist": 100.0 if cw is None else 12.34, "ttc_now": None, "model_path": "m.pt",
            "model_round": None, "ts_ue": ts, "ts_recv": ts, "ts_window_ready": ts, "ts_infer_done": ts,
            "ts_resp": ts, "t2_feature_ms": 0.1, "t3_infer_ms": 0.3}


def write(dirp, name, recs):
    with gzip.open(dirp / name, "wt", encoding="utf-8") as f:
        for r in recs:
            f.write(json.dumps(r) + "\n")


tmp = pathlib.Path(tempfile.mkdtemp())
try:
    # A：sim_time 10.0（不完整，會被去掉）、10.1、10.2、10.3、10.4（不完整，會被去掉）
    a, seq, ts = [], 1, 1000.0
    a.append(rec(seq, "A", 10.0, "c1")); seq += 1
    for k, st in enumerate((10.1, 10.2, 10.3)):
        lv = (0, 1, 2)[k]          # c1：0 → 1 → 2，應記 2 筆警示
        a.append(rec(seq, "A", st, "c1", rr=lv, cw="c2" if lv else None, rt="c2", ts=ts)); seq += 1
        a.append(rec(seq, "A", st, "c2", rp=1, ts=ts + 0.01)); seq += 1   # c2 一直是 1：只記第一次
        ts += 0.5
    a.append(rec(seq, "A", 10.4, "c1", ts=ts)); seq += 1
    # c3：在 ts+10（> 5 秒 TTL）之後再度出現，等級 1 → 視為新車再記一筆
    b = [rec(1, "B", 5.0, "b1"), rec(2, "B", 5.1, "b1", rp=1, ts=1000.0),
         rec(3, "B", 5.2, "b1", rp=1, ts=1010.0), rec(4, "B", 5.3, "b1", ts=1010.1)]
    write(tmp, "recent_a.jsonl.gz", a)
    write(tmp, "recent_b.jsonl.gz", b)
    (tmp / "meta.json").write_text(json.dumps({"started_at": 1795708528.17, "ended_at": 1795709128.27,
                                               "duration_s": 600.1}), encoding="utf-8")
    d = M.build(tmp)

    print("\n[make_replay] 格子與索引")
    A = d["nodes"]["A"]
    check("頭尾不完整的步去掉：t0 = 10.1、3 格", A["t0"] == 10.1 and len(A["frames"]) == 3, str(A["t0"]))
    check("duration = 0.2", A["duration"] == 0.2)
    check("每格 2 台車", [len(f) for f in A["frames"]] == [2, 2, 2])
    f0 = dict(zip(d["fields"], A["frames"][0][0]))
    check("車號、車道用索引", A["ids"][f0["vid"]] == "c1" and A["lanes"][f0["lane"]] == "W2C_0")
    check("四捨五入 0.1", f0["x"] == 200.0 and f0["y"] == 150.1 and f0["speed"] == 12.3)
    check("無衝突對象 → null、rel_dist 100", f0["conflict_with"] is None and f0["rel_dist"] == 100.0)
    f1 = dict(zip(d["fields"], A["frames"][1][0]))
    check("conflict_with／rule_target 是車號索引", A["ids"][f1["conflict_with"]] == "c2"
          and A["ids"][f1["rule_target"]] == "c2")
    check("stats 與 frames 一樣長", len(A["stats"]) == len(A["frames"]))
    st = dict(zip(d["stat_fields"], A["stats"][-1]))
    check("stats：車數、T2+T3、T3 中位數", st["vehicles"] == 2 and st["median_mec_ms"] == 0.4
          and st["median_t3_ms"] == 0.3, str(st))
    check("錄製 < 1 秒時每秒筆數為 null", A["stats"][0][3] is None)

    print("\n[make_replay] 警示（同 server.py 規則）")
    check("version 2、有 alerts_model／alerts_max、沒有舊的 alerts", d["version"] == 2
          and "alerts_model" in d and "alerts_max" in d and "alerts" not in d)
    al = [(x["node"], x["vehicle_id"], x["level"], x["t"]) for x in d["alerts_max"]]
    check("A：c2 第一次就 1 記一筆、c1 升到 1、升到 2 各記一筆",
          [x for x in al if x[0] == "A"] == [("A", "c2", 1, 0.0), ("A", "c1", 1, 0.1), ("A", "c1", 2, 0.2)],
          str(al))
    check("B：超過 5 秒沒看到 → 視為新車再記一筆",
          [x for x in al if x[0] == "B"] == [("B", "b1", 1, 0.0), ("B", "b1", 1, 0.1)], str(al))
    alm = [(x["node"], x["vehicle_id"], x["level"], x["t"]) for x in d["alerts_model"]]
    check("純模型：A 只有 c2（c1 的等級是規則給的，不算）",
          [x for x in alm if x[0] == "A"] == [("A", "c2", 1, 0.0)], str(alm))
    check("純模型：B 的 b1 是模型給的，跟 max 一樣兩筆",
          [x for x in alm if x[0] == "B"] == [("B", "b1", 1, 0.0), ("B", "b1", 1, 0.1)], str(alm))
    for k in ("alerts_model", "alerts_max"):
        check(f"{k} 依回放時間排序", [x["t"] for x in d[k]] == sorted(x["t"] for x in d[k]))
    check("警示 ts 是 ts_recv", d["alerts_max"][0]["ts"] >= 1000.0)
    check("meta 台北時間", d["meta"]["start"] == "2026-11-26 23:55" and d["meta"]["end"] == "00:05",
          str(d["meta"]))

    out = tmp / "replay_live_20990101.json"
    M.main([str(tmp), "-o", str(out)])
    check("CLI 寫出 JSON", json.loads(out.read_text(encoding="utf-8"))["version"] == 2)
finally:
    shutil.rmtree(tmp, ignore_errors=True)

print(f"\n{'='*58}\n通過 {len(PASS)} 項，失敗 {len(FAIL)} 項")
if FAIL:
    for f in FAIL:
        print(f"  FAILED: {f}")
    sys.exit(1)
print("全部通過")
