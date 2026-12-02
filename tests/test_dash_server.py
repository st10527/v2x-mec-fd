"""匯聚服務 dashboard/server.py 的測試。

不開背景輪詢（DASH_POLL_S=0），直接把 /recent 的回應餵給 Aggregator.ingest()，
再用 TestClient 打 /api/live、/、/healthz。
最後一段把真正的 MEC App（TestClient）產生的 /recent 接進來，確認兩邊格式對得上。
"""
from __future__ import annotations

import os
import pathlib
import shutil
import sys
import tempfile
import time
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["DASH_POLL_S"] = "0"
os.environ.setdefault("MEC_NODE", "a")
os.environ.setdefault("MEC_LOG_LEVEL", "WARNING")
os.environ.setdefault("DASH_LOG_LEVEL", "ERROR")

from fastapi.testclient import TestClient          # noqa: E402
import dashboard.server as D                       # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f"  — {detail}" if detail and not cond else ""))


def rec(seq, vid, risk_pred=0, risk_rule=0, node="A", t3=0.3):
    return {"seq": seq, "node": node, "vehicle_id": vid, "x": 1.0 * seq, "y": 2.0, "speed": 10.0,
            "heading": 0.0, "lane_id": "e1_0", "risk_pred": risk_pred, "risk_rule": risk_rule,
            "probs": [0.9, 0.05, 0.05], "conflict_with": "lead", "rule_target": None,
            "rel_dist": 12.3, "ttc_now": None, "model_path": "models/a/current.pt",
            "model_round": None, "t2_feature_ms": 0.1, "t3_infer_ms": t3}


def resp(records, started=100.0, gap=0, latest=None):
    latest = latest if latest is not None else (records[-1]["seq"] if records else 0)
    return {"node": "A", "started": started, "latest_seq": latest,
            "oldest_seq": records[0]["seq"] if records else latest + 1, "gap": gap, "records": records}


print("\n[dash] Aggregator.ingest")
agg = D.Aggregator(["A", "B"])
now = 1000.0
# 11/29 累計從 0 開始：第一次連上時暫存區的舊紀錄（含危險）一律不算
agg.ingest("A", resp([rec(1, "v1"), rec(2, "v2", risk_pred=2, risk_rule=2)], gap=50), now=now)
st = agg.nodes["A"]
ZERO = {"model": {"caution": 0, "danger": 0}, "max": {"caution": 0, "danger": 0}}
check("第一次連上：since 移到最新 seq", st.since == 2 and st.latest_seq == 2, str(st.since))
check("第一次連上的 gap 不算漏", st.gap_total == 0, str(st.gap_total))
check("第一次連上：舊紀錄不算累計告警", agg.live(now=now)["nodes"]["A"]["alert_counts"] == ZERO,
      str(agg.live(now=now)["nodes"]["A"]["alert_counts"]))
check("第一次連上：兩份警示表空、沒有車輛、records_total 0",
      not agg.alerts_model and not agg.alerts_max and not agg.vehicles and st.records_total == 0)
check("第一次連上就算連線正常（ok）", agg.live(now=now)["nodes"]["A"]["ok"])
agg_big = D.Aggregator(["A"])
agg_big.ingest("A", resp([rec(1, "x", risk_pred=2)], latest=7000), now=now)
check("第一次連上：since 用 latest_seq（暫存區比 limit 多也一樣）", agg_big.nodes["A"].since == 7000)
agg.ingest("A", resp([rec(3, "v1", risk_pred=1)]), now=now + 0.5)
check("第二次輪詢的新紀錄才計數（v1 注意一筆）",
      agg.live(now=now + 0.5)["nodes"]["A"]["alert_counts"]["model"] == {"caution": 1, "danger": 0}
      and st.records_total == 1)
check("每台車留最新狀態（只有新紀錄的車）", set(agg.vehicles) == {("A", "v1")}, str(set(agg.vehicles)))
check("v1 更新成最新一筆", agg.vehicles[("A", "v1")]["seq"] == 3)
check("風險升到注意 → 記一筆警示", len(agg.alerts) == 1 and agg.alerts[0]["level"] == 1)
agg.ingest("A", resp([rec(4, "v1", risk_pred=1)]), now=now + 1.0)
check("同等級不重複記警示", len(agg.alerts) == 1, str(len(agg.alerts)))
agg.ingest("A", resp([rec(5, "v1", risk_pred=1, risk_rule=2)]), now=now + 1.5)
check("規則升到危險 → 再記一筆（模型與規則取高者）", len(agg.alerts) == 2 and agg.alerts[0]["level"] == 2)
check("警示帶 conflict_with 與位置", agg.alerts[0]["conflict_with"] == "lead" and agg.alerts[0]["x"] == 5.0)
check("兩份警示（#4a）：純模型清單只有 v1 注意一筆（規則升到危險不算）",
      [(x["vehicle_id"], x["level"]) for x in agg.alerts_model] == [("v1", 1)],
      str([(x["vehicle_id"], x["level"]) for x in agg.alerts_model]))
check("alerts 是 alerts_max 的別名", agg.alerts is agg.alerts_max)
check("車輛帶 level_model／level_max（level＝max）",
      agg.vehicles[("A", "v1")]["level_model"] == 1 and agg.vehicles[("A", "v1")]["level_max"] == 2
      and agg.vehicles[("A", "v1")]["level"] == 2)
agg.ingest("A", resp([rec(6, "v1", risk_pred=2, risk_rule=2)]), now=now + 1.6)
check("模型也升到危險 → 只有純模型清單多一筆（max 已是 2）",
      len(agg.alerts_model) == 2 and agg.alerts_model[0]["level"] == 2 and len(agg.alerts_max) == 2)
agg.ingest("A", resp([rec(7, "v3", risk_pred=-1, risk_rule=1)]), now=now + 1.7)
check("risk_pred=-1 當 0：純模型不記，max 記一筆",
      len(agg.alerts_model) == 2 and len(agg.alerts_max) == 3 and agg.vehicles[("A", "v3")]["level_model"] == 0)
cnt = agg.live(now=now + 1.8)["nodes"]["A"]["alert_counts"]
check("累計告警次數：model 注意 1 危險 1、max 注意 2 危險 1",
      cnt == {"model": {"caution": 1, "danger": 1}, "max": {"caution": 2, "danger": 1}}, str(cnt))
check("B 路口累計 0", agg.live(now=now + 1.8)["nodes"]["B"]["alert_counts"]
      == {"model": {"caution": 0, "danger": 0}, "max": {"caution": 0, "danger": 0}})
agg.ingest("A", resp([rec(20, "v1")], gap=14), now=now + 2.0)
check("之後的 gap 累計（漏 14 筆）", st.gap_total == 14, str(st.gap_total))
cnt_before = agg.live(now=now + 2.0)["nodes"]["A"]["alert_counts"]
agg.ingest("A", resp([rec(1, "v9", risk_pred=2), rec(2, "v9", risk_pred=2)], started=200.0), now=now + 2.5)
check("started 改變（MEC 重啟、序號重置）→ since 移到新的 latest_seq、這次不收",
      st.since == 2 and st.restarts == 1 and ("A", "v9") not in agg.vehicles, f"since={st.since}")
check("MEC 重啟時暫存區的紀錄不算累計告警",
      agg.live(now=now + 2.5)["nodes"]["A"]["alert_counts"] == cnt_before)
agg.ingest("A", resp([rec(3, "v9")], started=200.0), now=now + 3.0)
check("下一輪從新的序號接上", st.since == 3 and ("A", "v9") in agg.vehicles)
agg.fail("B", "ConnectError: x")
live = agg.live(now=now + 3.0)
check("/api/live：A ok、B 有錯誤訊息", live["nodes"]["A"]["ok"] and not live["nodes"]["B"]["ok"]
      and "ConnectError" in live["nodes"]["B"]["error"])
check("/api/live：MEC 處理時間中位數 = T2+T3", live["nodes"]["A"]["median_mec_ms"] == 0.4,
      str(live["nodes"]["A"]["median_mec_ms"]))
check("/api/live：危險的車排前面", live["vehicles"][0]["level"] >= live["vehicles"][-1]["level"])
check("/api/live：alerts_model、alerts_max、alerts（＝alerts_max）都有",
      len(live["alerts_model"]) == 2 and len(live["alerts_max"]) == 3 and live["alerts"] == live["alerts_max"])
check("/api/live：車輛有 level_model、level_max", all("level_model" in v and "level_max" in v for v in live["vehicles"]))
live = agg.live(now=now + 3.0 + D.VEHICLE_TTL_S + 0.1)
check(f"{D.VEHICLE_TTL_S:.0f} 秒沒更新的車從畫面移除", live["vehicles"] == [], str(live["vehicles"]))


print("\n[dash] HTTP 端點")
D.AGG = agg
with TestClient(D.app) as c:
    r = c.get("/")
    check("GET / 回面板 HTML", r.status_code == 200 and "<html" in r.text.lower())
    check("塞了補結尾斜線的程式（Kong strip_path）", "location.replace" in r.text)
    check("GET /api/live 200", c.get("/api/live").status_code == 200)
    check("「歷史資料」模式已拿掉：/data.json 404（11/29）", c.get("/data.json").status_code == 404)
    check("GET /showcase.json 照舊提供", c.get("/showcase.json").status_code == 200)
    html = c.get("/").text
    import re as _re
    mode_btns = _re.findall(r'<button[^>]*id="([a-z]+)-mode-btn"', html)
    check("面板沒有「歷史資料」按鈕、也不讀 data.json",
          "history-mode-btn" not in html and "./data.json" not in html and "歷史資料</button>" not in html)
    check("面板只剩三個模式按鈕（即時、歷史回放、成果展示）", mode_btns == ["live", "playback", "showcase"],
          str(mode_btns))
    check("開頁預設即時模式", 'setDashboardMode("live")' in html)
    check("歷史回放沒有機率時隱藏「危險機率」列（不再顯示「錄製檔沒有機率」）",
          "錄製檔沒有機率" not in html and 'id="focus-prob-dt"' in html and "hideProb" in html)
    check("舊模式已拿掉：/live.json、/replay.json 404（#21）",
          c.get("/live.json").status_code == 404 and c.get("/replay.json").status_code == 404)
    check("其他 .json 不給（404）", c.get("/secret.json").status_code == 404)
    check("GET /healthz", c.get("/healthz").json()["status"] == "ok")

    # 歷史回放檔白名單：replay_live_YYYYMMDD（完整比對），檔案不存在 404
    pb = pathlib.Path(tempfile.mkdtemp())
    orig_here = D.HERE
    try:
        (pb / "replay_live_20990101.json").write_text('{"version":1}', encoding="utf-8")
        (pb / "server.json").write_text("{}", encoding="utf-8")
        D.HERE = pb
        r = c.get("/replay_live_20990101.json")
        check("GET /replay_live_YYYYMMDD.json 200", r.status_code == 200 and r.json() == {"version": 1})
        check("回放檔不存在 → 404", c.get("/replay_live_20990102.json").status_code == 404)
        check("協同對照檔不存在 → 404", c.get("/replay_fdcompare_a.json").status_code == 404)
        (pb / "replay_fdcompare_a.json").write_text('{"kind":"fd_compare"}', encoding="utf-8")
        (pb / "replay_fdcompare_b.json").write_text("{}", encoding="utf-8")
        r = c.get("/replay_fdcompare_a.json")
        check("GET /replay_fdcompare_a.json 200（協同對照，11/28）",
              r.status_code == 200 and r.json() == {"kind": "fd_compare"})
        bad = ["/replay_live_2099.json", "/replay_live_20990101x.json", "/xreplay_live_20990101.json",
               "/replay_fdcompare_b.json", "/replay_fdcompare_a1.json", "/replay_fdcompare.json",
               "/replay_fdcompare_a%2F..%2Fserver.json", "/replay_fdcompare_areplay_live_20990101.json",
               "/server.json", "/foo.json", "/..%2Fserver.json", "/replay_live_20990101%2F..%2Fserver.json"]
        codes = {u: c.get(u).status_code for u in bad}
        check("不合規則的名稱一律 404", all(v == 404 for v in codes.values()), str(codes))
    finally:
        D.HERE = orig_here
        shutil.rmtree(pb, ignore_errors=True)

print("\n[dash] 端到端延遲回報 POST /api/ue_report（#5）")
agg3 = D.Aggregator(["A", "B"])
D.AGG = agg3
with TestClient(D.app) as c:
    n0 = c.get("/api/live").json()["nodes"]["A"]
    check("沒收過回報：中位數 null、age null、count 0",
          n0["median_e2e_ms"] is None and n0["e2e_age_s"] is None and n0["e2e_count"] == 0, str(n0))
    r = c.post("/api/ue_report", json={"node": "a", "values": [1.0, 2.0, 3.0, 4.0, 100.0],
                                       "errors": 2, "sim_time": 12.3, "ts": time.time()})
    check("合法回報 → 200（node 小寫也可）", r.status_code == 200 and r.json()["accepted"] == 5, r.text)
    n = c.get("/api/live").json()["nodes"]["A"]
    check("/api/live 中位數正確（1,2,3,4,100 → 3）", n["median_e2e_ms"] == 3.0, str(n))
    check("/api/live p95 = 排序後第 int(n×0.95) 個（100）", n["p95_e2e_ms"] == 100.0, str(n))
    check("e2e_count、e2e_errors_total", n["e2e_count"] == 5 and n["e2e_errors_total"] == 2, str(n))
    check("剛回報 → e2e_age_s 很小", 0 <= n["e2e_age_s"] < 2, str(n["e2e_age_s"]))
    check("B 沒回報不受影響", c.get("/api/live").json()["nodes"]["B"]["e2e_count"] == 0)
    check("空陣列也算合法（只累計失敗數）",
          c.post("/api/ue_report", json={"node": "B", "values": [], "errors": 1}).status_code == 200)
    nb = c.get("/api/live").json()["nodes"]["B"]
    check("只有失敗的回報不更新時間（面板會顯示未回報）",
          nb["e2e_errors_total"] == 1 and nb["e2e_age_s"] is None, str(nb))

    bad = {
        "未知 node": {"node": "c", "values": [1.0]},
        "沒有 node": {"values": [1.0]},
        "太多筆（2001）": {"node": "a", "values": [1.0] * 2001},
        "負值": {"node": "a", "values": [1.0, -0.1]},
        "≥ 10000": {"node": "a", "values": [10000]},
        "非數字字串": {"node": "a", "values": ["1.5"]},
        "布林": {"node": "a", "values": [True]},
        "null": {"node": "a", "values": [None]},
        "values 不是陣列": {"node": "a", "values": 1.0},
        "errors 負數": {"node": "a", "values": [1.0], "errors": -1},
        "不是物件": [1, 2],
    }
    codes = {k: c.post("/api/ue_report", json=v).status_code for k, v in bad.items()}
    check("不合法 → 422", all(v == 422 for v in codes.values()), str(codes))
    r = c.post("/api/ue_report", content=b"not json", headers={"content-type": "application/json"})
    check("不是 JSON → 422", r.status_code == 422, str(r.status_code))
    check("不合法的回報沒被收進去", c.get("/api/live").json()["nodes"]["A"]["e2e_count"] == 5)
    check("2000 筆剛好合法", c.post("/api/ue_report",
                                  json={"node": "a", "values": [9999.999] * 2000}).status_code == 200)

    # 超過 1000 筆只留最新
    c.post("/api/ue_report", json={"node": "a", "values": [5.0] * 600})
    c.post("/api/ue_report", json={"node": "a", "values": [7.0] * 500})
    n = c.get("/api/live").json()["nodes"]["A"]
    check("超過 1000 筆只留最新 1000（500×5 + 500×7 → 中位數 6）",
          n["e2e_count"] == 1000 and n["median_e2e_ms"] == 6.0, str(n))

agg4 = D.Aggregator(["A"])
agg4.ue_report("A", [1.5], now=2000.0)
check("age 計算：7.25 秒前回報 → 7.25",
      agg4.live(now=2007.25)["nodes"]["A"]["e2e_age_s"] == 7.25)
D.AGG = agg


print("\n[dash] 成果展示 /showcase.json（#22）")
with TestClient(D.app) as c:
    r = c.get("/showcase.json")
    check("GET /showcase.json 200", r.status_code == 200 and "sections" in r.json(), str(r.status_code))
    codes = {u: c.get(u).status_code for u in ("/showcase2.json", "/Showcase.json", "/make_showcase.json")}
    check("其他名稱仍 404", all(v == 404 for v in codes.values()), str(codes))


print("\n[dash] 單車視角 /api/focus（#24）")
with TestClient(D.app) as c:
    D._focus, D._focus_at = None, None
    r = c.get("/api/focus")
    check("初始值 level -1、vid null、age_s null",
          r.status_code == 200 and r.json() == {"level": -1, "vid": None, "age_s": None}, r.text)
    good = {"node": "A", "vid": "E_straight.833", "level": 2, "mode": "live", "basis": "model", "auto": True}
    r = c.post("/api/focus", json=good)
    check("POST 合法 → 200", r.status_code == 200 and r.json()["ok"] is True, r.text)
    g = c.get("/api/focus").json()
    check("GET 往返：欄位相同", all(g[k] == v for k, v in good.items()), str(g))
    check("age_s 剛收到 ≈ 0", isinstance(g["age_s"], float) and 0 <= g["age_s"] < 1.0, str(g))
    D._focus_at -= 3.5
    g = c.get("/api/focus").json()
    check("age_s 隨時間增加（3.5 秒前 → ≈3.5）", 3.4 <= g["age_s"] < 4.5, str(g))
    check("GET 不快取", c.get("/api/focus").headers.get("cache-control") == "no-store")
    r = c.post("/api/focus", json={"node": None, "vid": None, "level": -1, "mode": "replay",
                                   "basis": "max", "auto": False})
    g = c.get("/api/focus").json()
    check("取消選取 → level -1、vid null", r.status_code == 200 and g["level"] == -1 and g["vid"] is None, str(g))
    r = c.post("/api/focus", json={"node": "B", "vid": None, "level": 2, "mode": "live", "basis": "model"})
    check("vid null 時 level 一律存 -1", c.get("/api/focus").json()["level"] == -1, r.text)
    r = c.post("/api/focus", json={"node": "B", "vid": "x", "level": 0, "mode": "fdcompare", "basis": "model"})
    check("fdcompare、auto 省略 → 200、auto false", r.status_code == 200 and c.get("/api/focus").json()["auto"] is False)
    before = c.get("/api/focus").json()
    bads = {
        "node C": {**good, "node": "C"}, "node 小寫 a": {**good, "node": "a"}, "node 數字": {**good, "node": 1},
        "vid 數字": {**good, "vid": 833}, "vid 空字串": {**good, "vid": ""}, "vid 65 字": {**good, "vid": "x" * 65},
        "level 3": {**good, "level": 3}, "level -2": {**good, "level": -2}, "level 1.0": {**good, "level": 1.0},
        "level 字串": {**good, "level": "2"}, "level true": {**good, "level": True}, "level 缺": {k: v for k, v in good.items() if k != "level"},
        "mode 錯": {**good, "mode": "showcase"}, "basis 錯": {**good, "basis": "rule"}, "auto 字串": {**good, "auto": "yes"},
        "不是物件": [1, 2],
    }
    for name, b in bads.items():
        r = c.post("/api/focus", json=b)
        check(f"不合法 {name} → 400", r.status_code == 400, f"{r.status_code} {r.text}")
    check("vid 64 字可以", c.post("/api/focus", json={**good, "vid": "x" * 64}).status_code == 200)
    r = c.post("/api/focus", content=b"{not json", headers={"content-type": "application/json"})
    check("不是 JSON → 400", r.status_code == 400, str(r.status_code))
    big = {**good, "pad": "x" * 1100}
    r = c.post("/api/focus", json=big)
    check("body 超過 1 KB → 400", r.status_code == 400 and "1024" in r.json()["detail"], r.text)
    check("不合法的不會蓋掉最後一筆", c.get("/api/focus").json()["vid"] == "x" * 64)
    check("/api/focus 不影響 /api/live", c.get("/api/live").status_code == 200 and "focus" not in c.get("/api/live").json())
    D._focus, D._focus_at = None, None


print("\n[dash] 代轉 sender 控制服務 /api/sender/...（#23）")
import httpx                                          # noqa: E402
seen = []


def _sender_handler(request: httpx.Request) -> httpx.Response:
    seen.append((request.method, str(request.url), request.headers.get("x-token")))
    if request.headers.get("x-token") != "tok-abc":
        return httpx.Response(401, json={"detail": "權杖錯誤或未設定"})
    if request.url.path == "/status":
        return httpx.Response(200, json={"preset": None, "running": False, "manual": []})
    if request.url.path.startswith("/start/"):
        return httpx.Response(200, json={"preset": request.url.path.rsplit("/", 1)[1], "running": True})
    if request.url.path == "/stop":
        return httpx.Response(200, json={"preset": None, "running": False})
    return httpx.Response(404, json={"detail": "?"})


orig_transport = D._sender_transport
os.environ.pop("SENDER_CTL_TOKEN", None)
with TestClient(D.app) as c:
    r = c.get("/api/sender/status")
    check("沒設權杖 → 503 且說明", r.status_code == 503 and "SENDER_CTL_TOKEN" in r.json()["detail"], r.text)
    os.environ["SENDER_CTL_TOKEN"] = "tok-abc"
    D._sender_transport = httpx.MockTransport(_sender_handler)
    r = c.get("/api/sender/status")
    check("status 代轉 200", r.status_code == 200 and r.json()["running"] is False, r.text)
    check("有帶 X-Token、打到 VM2 5020", seen and seen[-1] == ("GET", "http://192.168.113.132:5020/status", "tok-abc"),
          str(seen[-1:]))
    # 11/29：start 成功 → 累計告警、兩份警示表、車輛歸零；失敗不歸零
    def _agg_with_alerts():
        a = D.Aggregator(["A", "B"])
        a.ingest("A", resp([], latest=0), now=1.0)
        a.ingest("A", resp([rec(1, "v1", risk_pred=2), rec(2, "v2", risk_rule=1)]), now=1.5)
        return a
    D.AGG = _agg_with_alerts()
    check("（準備）歸零前有累計與警示", D.AGG.alert_counts["max"]["A"][2] == 1 and len(D.AGG.alerts_max) == 2)
    since_before = D.AGG.nodes["A"].since
    r = c.post("/api/sender/start/live03")
    live = c.get("/api/live").json()
    check("start 成功 → 累計告警歸零", r.status_code == 200 and all(
        live["nodes"][n]["alert_counts"] == {"model": {"caution": 0, "danger": 0}, "max": {"caution": 0, "danger": 0}}
        for n in ("A", "B")), str(live["nodes"]["A"]["alert_counts"]))
    check("start 成功 → 兩份警示表、車輛清空",
          live["alerts_model"] == [] and live["alerts_max"] == [] and live["alerts"] == [] and live["vehicles"] == [])
    check("start 成功 → 輪詢位置不動", D.AGG.nodes["A"].since == since_before)
    D.AGG.ingest("A", resp([rec(3, "v1", risk_pred=2)]), now=2.0)
    check("歸零後新紀錄從 0 開始算（同車號的新車也會記）",
          D.AGG.alert_counts["model"]["A"][2] == 1 and len(D.AGG.alerts_model) == 1)
    D.AGG = _agg_with_alerts()
    r = c.post("/api/sender/stop")
    check("stop 不歸零", r.status_code == 200 and D.AGG.alert_counts["max"]["A"][2] == 1)
    for pid in ("live03", "live10"):
        r = c.post(f"/api/sender/start/{pid}")
        check(f"start {pid} 代轉", r.status_code == 200 and r.json()["preset"] == pid
              and seen[-1][:2] == ("POST", f"http://192.168.113.132:5020/start/{pid}"), r.text)
    n = len(seen)
    for bad in ("replay", "live3", "replay2", "live03x", "..%2Fstop", "LIVE03", "rm%20-rf"):
        r = c.post(f"/api/sender/start/{bad}")
        check(f"白名單外 {bad!r} → 404", r.status_code == 404, str(r.status_code))
    check("白名單外的 id 沒有被轉出去", len(seen) == n, str(seen[n:]))
    check("GET start 不允許", c.get("/api/sender/start/live03").status_code == 405)
    r = c.post("/api/sender/stop")
    check("stop 代轉", r.status_code == 200 and seen[-1][:2] == ("POST", "http://192.168.113.132:5020/stop"), r.text)
    os.environ["SENDER_CTL_TOKEN"] = "wrong"
    r = c.get("/api/sender/status")
    check("VM2 回 401 → 502 權杖不符", r.status_code == 502 and "權杖" in r.json()["detail"], r.text)
    os.environ["SENDER_CTL_TOKEN"] = "tok-abc"

    def _down(request):
        raise httpx.ConnectError("Connection refused", request=request)
    D._sender_transport = httpx.MockTransport(_down)
    D.AGG = _agg_with_alerts()
    r = c.post("/api/sender/start/live03")
    check("VM2 連不上 → 502「連不上」", r.status_code == 502 and "連不上" in r.json()["detail"], r.text)
    check("start 失敗（502）不歸零", D.AGG.alert_counts["max"]["A"][2] == 1 and len(D.AGG.alerts_max) == 2)

    def _fail500(request):
        return httpx.Response(500, json={"detail": "sender 啟動後馬上結束"})
    D._sender_transport = httpx.MockTransport(_fail500)
    r = c.post("/api/sender/start/live03")
    check("start 失敗（VM2 回 500）不歸零", r.status_code == 500 and D.AGG.alert_counts["max"]["A"][2] == 1)

    def _slow(request):
        raise httpx.ReadTimeout("timed out", request=request)
    D._sender_transport = httpx.MockTransport(_slow)
    r = c.get("/api/sender/status")
    check("逾時 → 502「沒有回應」", r.status_code == 502 and "沒有回應" in r.json()["detail"], r.text)
    check("sender 控制壞掉不影響 /api/live", c.get("/api/live").status_code == 200)
    check("逾時設定：status 2 秒、stop 15 秒", D.SENDER_TIMEOUT["status"] == 2.0 and D.SENDER_TIMEOUT["stop"] == 15.0)
D._sender_transport = orig_transport
D.AGG = agg
os.environ.pop("SENDER_CTL_TOKEN", None)

print("\n[dash] 接真正的 MEC App /recent")
from mec_app import config                         # noqa: E402
import mec_app.app as A                            # noqa: E402
cfg = config.load()
tmp = pathlib.Path(tempfile.mkdtemp())
orig_logdir = cfg["logs"]["dir"]
cfg["logs"]["dir"] = str(tmp)
try:
    with TestClient(A.app) as mc:
        for i in range(5):
            t = round(i * cfg["sumo"]["step_length"], 2)
            for vid, y, v in (("lead", 30.0 - i, 10.0), ("ego", 0.0, 20.0)):
                mc.post("/bsm", json={"msg_id": str(uuid.uuid4()), "ts_ue": time.time(),
                                      "intersection": "A", "vehicle_id": vid,
                                      "position": {"x": 0, "y": y}, "speed": v, "accel": 0.0,
                                      "heading": 0.0, "lane_id": "e1_0", "sim_time": t})
        agg2 = D.Aggregator(["A"])
        agg2.ingest("A", mc.get("/recent", params={"since": 0}).json())
        check("第一次連上：MEC 暫存區 10 筆不收、since 移到最新",
              agg2.nodes["A"].records_total == 0 and agg2.nodes["A"].since == 10, str(agg2.nodes["A"].since))
        for i in range(5, 10):
            t = round(i * cfg["sumo"]["step_length"], 2)
            for vid, y, v in (("lead", 30.0 - i, 10.0), ("ego", 0.0, 20.0)):
                mc.post("/bsm", json={"msg_id": str(uuid.uuid4()), "ts_ue": time.time(),
                                      "intersection": "A", "vehicle_id": vid,
                                      "position": {"x": 0, "y": y}, "speed": v, "accel": 0.0,
                                      "heading": 0.0, "lane_id": "e1_0", "sim_time": t})
        agg2.ingest("A", mc.get("/recent", params={"since": agg2.nodes["A"].since}).json())
        live = agg2.live()
        check("之後的 10 筆全收到", live["nodes"]["A"]["records_total"] == 10, str(live["nodes"]["A"]))
        ego = next(v for v in live["vehicles"] if v["vehicle_id"] == "ego")
        check("ego 有位置、風險、conflict_with", ego["y"] == 0.0 and "risk_rule" in ego
              and ego["conflict_with"] == "lead", str(ego))
        check("MEC 處理時間有數字", live["nodes"]["A"]["median_mec_ms"] is not None)
finally:
    shutil.rmtree(tmp, ignore_errors=True)
    cfg["logs"]["dir"] = orig_logdir

print(f"\n{'='*58}\n通過 {len(PASS)} 項，失敗 {len(FAIL)} 項")
if FAIL:
    for f in FAIL:
        print(f"  FAILED: {f}")
    sys.exit(1)
print("全部通過")
