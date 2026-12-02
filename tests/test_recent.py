"""MEC App 第 ⑦ 步與 GET /recent 的測試。

驗證：seq 遞增、since 過濾、limit、gap 計算、緩衝滿了丟最舊、欄位齊全，
以及「回給 UE 的內容與原本完全相同」（第 ⑦ 步不能改到 ①～⑥）。
以 FastAPI TestClient 直接打端點，不需要 Kong / free5GC。
"""
from __future__ import annotations

import os
import pathlib
import shutil
import sys
import tempfile
import time
import uuid
from collections import deque

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("MEC_NODE", "a")
os.environ.setdefault("MEC_LOG_LEVEL", "WARNING")

from fastapi.testclient import TestClient          # noqa: E402
from mec_app import config                         # noqa: E402
import mec_app.app as A                            # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f"  — {detail}" if detail and not cond else ""))


def bsm(vid, x, y, speed, heading, t, lane="e1_0", inter="A"):
    return {
        "msg_id": str(uuid.uuid4()), "ts_ue": time.time(), "intersection": inter,
        "vehicle_id": vid, "position": {"x": x, "y": y}, "speed": speed,
        "accel": 0.0, "heading": heading, "lane_id": lane,
        "signal_phase": "G", "sim_time": t,
    }


cfg = config.load()
STEP = cfg["sumo"]["step_length"]

# inference log 寫到暫存目錄，不污染專案的 logs/
tmp = pathlib.Path(tempfile.mkdtemp())
(tmp / "logs").mkdir()
orig_logdir = cfg["logs"]["dir"]
cfg["logs"]["dir"] = str(tmp / "logs")

# 原本回給 UE 的欄位（第 ⑦ 步加進來後不能多也不能少）
UE_BODY_KEYS = ["msg_id", "node", "vehicle_id", "risk_pred", "risk_pred_name",
                "risk_rule", "risk_rule_name", "ttc_now", "probs", "conflict_with",
                "rule_target", "rel_dist", "sim_time", "model_ready",
                "ts_recv", "ts_window_ready", "ts_infer_done", "ts_resp"]
RECORD_KEYS = ["seq", "node", "sim_time", "vehicle_id", "x", "y", "speed", "heading",
               "lane_id", "risk_pred", "risk_rule", "probs", "conflict_with",
               "rule_target", "rel_dist", "ttc_now", "model_path", "model_round",
               "ts_ue", "ts_recv", "ts_window_ready", "ts_infer_done", "ts_resp",
               "t2_feature_ms", "t3_infer_ms"]

try:
    with TestClient(A.app) as client:
        print("\n[recent] 還沒有資料")
        r = client.get("/recent")
        j = r.json()
        check("GET /recent 回 200", r.status_code == 200, str(r.status_code))
        check("空的：latest_seq=0、records=[]、gap=0",
              j["latest_seq"] == 0 and j["records"] == [] and j["gap"] == 0, str(j))
        check("回應含 node、started、oldest_seq",
              j["node"] == "A" and "started" in j and j["oldest_seq"] == 1, str(j))

        print("\n[recent] 送 BSM 後 seq 遞增、欄位齊全")
        last = None
        for i in range(10):
            t = round(i * STEP, 2)
            client.post("/bsm", json=bsm("lead", 0, 40.0 - i, 10.0, 0.0, t))
            last = client.post("/bsm", json=bsm("ego", 0, 0, 20.0, 0.0, t))
        check("回給 UE 的欄位與原本完全相同（第 ⑦ 步沒有改到回應）",
              list(last.json()) == UE_BODY_KEYS, str(list(last.json())))
        j = client.get("/recent?since=0").json()
        seqs = [x["seq"] for x in j["records"]]
        check("20 筆 BSM → 20 筆紀錄", len(seqs) == 20, str(len(seqs)))
        check("seq 從 1 開始連續遞增", seqs == list(range(1, 21)), str(seqs))
        check("latest_seq = 20、oldest_seq = 1", j["latest_seq"] == 20 and j["oldest_seq"] == 1)
        rec = j["records"][-1]
        check("每筆欄位齊全", all(k in rec for k in RECORD_KEYS),
              str([k for k in RECORD_KEYS if k not in rec]))
        check("位置、車道從 ego 取", rec["vehicle_id"] == "ego" and rec["x"] == 0
              and rec["speed"] == 20.0 and rec["lane_id"] == "e1_0", str(rec))
        b = last.json()
        check("風險、對象、時間戳與回給 UE 的一致",
              all(rec[k] == b[k] for k in ["risk_pred", "risk_rule", "probs", "conflict_with",
                                           "rule_target", "rel_dist", "ttc_now", "ts_recv",
                                           "ts_window_ready", "ts_infer_done", "ts_resp"]))
        check("conflict_with 有值（lead）", rec["conflict_with"] == "lead", str(rec["conflict_with"]))
        check("t2/t3 為非負毫秒", rec["t2_feature_ms"] >= 0 and rec["t3_infer_ms"] >= 0)
        check("ts_ue 有帶過來（之後算 T1 用）", rec["ts_ue"] is not None)

        print("\n[recent] since 過濾與 limit")
        j = client.get("/recent?since=15").json()
        check("since=15 只回 16..20", [x["seq"] for x in j["records"]] == [16, 17, 18, 19, 20])
        check("since=15 沒有漏（gap=0）", j["gap"] == 0)
        j = client.get("/recent?since=20").json()
        check("since=最新 → 空清單", j["records"] == [] and j["latest_seq"] == 20)
        j = client.get("/recent?since=5&limit=3").json()
        check("limit=3 回 6,7,8（由舊到新）", [x["seq"] for x in j["records"]] == [6, 7, 8])
        j = client.get("/recent?since=999").json()
        check("since 比最新還大（例如 App 重啟後）→ 空清單、不報錯",
              j["records"] == [] and j["gap"] == 0)
        check("limit=0 被拒絕（422）", client.get("/recent?limit=0").status_code == 422)

        print("\n[recent] 緩衝滿了丟最舊、gap 計算")
        A.STATE.recent = deque(A.STATE.recent, maxlen=5)   # 測試用：縮小緩衝
        for i in range(10, 13):
            client.post("/bsm", json=bsm("ego", 0, 0, 20.0, 0.0, round(i * STEP, 2)))
        j = client.get("/recent?since=0").json()
        seqs = [x["seq"] for x in j["records"]]
        check("只剩最新 5 筆（19..23）", seqs == [19, 20, 21, 22, 23], str(seqs))
        check("oldest_seq = 19", j["oldest_seq"] == 19, str(j["oldest_seq"]))
        check("since=0 → gap = 18（1..18 已被擠掉）", j["gap"] == 18, str(j["gap"]))
        j = client.get("/recent?since=10").json()
        check("since=10 → gap = 8（11..18）", j["gap"] == 8, str(j["gap"]))
        j = client.get("/recent?since=18").json()
        check("since=18 剛好接上 → gap = 0", j["gap"] == 0 and j["records"][0]["seq"] == 19)

        print("\n[recent] 輪數推算")
        check("round_5.pt → 5", A._model_round("models/a/round_5.pt") == 5)
        check("current.pt → None", A._model_round("models/a/current.pt") is None)
        check("沒有權重 → None", A._model_round(None) is None)
finally:
    shutil.rmtree(tmp, ignore_errors=True)
    cfg["logs"]["dir"] = orig_logdir

print(f"\n{'='*58}\n通過 {len(PASS)} 項，失敗 {len(FAIL)} 項")
if FAIL:
    for f in FAIL:
        print(f"  FAILED: {f}")
    sys.exit(1)
print("全部通過")
