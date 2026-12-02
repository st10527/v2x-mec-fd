"""產生面板「成果展示」模式的靜態資料 dashboard/showcase.json（待處理 #22，2026-11-28）。

只用標準函式庫，在專案根目錄執行：

    python3 dashboard/make_showcase.py

數字來源（不要自己重算或改數字）：
  ① 模型準確度：python -m analysis.final_numbers 的結果（附上的模型直接評估），寫死在下面
  ② 車數與延遲：12/01 經 5G 實測（tools/load_test.py）與 11/30 Raspberry Pi 5 實測，寫死在下面
  ③ MEC vs 公有雲：11/27 實測（VM2 經學校網路對 AWS 區域端點 TCP 連線，15 次中位數），寫死在下面

showcase.json 結構（version 1）：
{
  "version": 1, "generated_at": ISO 時間, "generated_by": "dashboard/make_showcase.py",
  "sections": [
    {"id": "accuracy", "title": …, "source": …,
     "recall": {"title", "unit": "%", "groups": [{"label", "events", "model", "rule"}…],
                "series": {"model": 說明, "rule": 說明}},
     "cards": [{"label", "value", "detail"}…]},
    {"id": "load", "title": …, "source": …, "note": 圖下說明,
     "x": {"label", "unit", "values": [1, 5, …]},
     "charts": [{"title", "y_label", "y_max", "series": [{"key", "label", "short"（線尾直接標的短名）, "style", "values": […]}]}…]},
    {"id": "cloud", "title": …, "source": …, "note": 圖下說明,
     "rows": [{"place", "rtt_ms", "e2e_ms", "e2e_estimated": bool, "e2e_text"}…]}
  ]
}
style：series 的畫法提示（"spread" 主角、"spread-p95"、"burst" 對照、"mec"），前端依此配色與線型。
"""
from __future__ import annotations

import argparse
import json
import pathlib
from datetime import datetime, timezone

HERE = pathlib.Path(__file__).resolve().parent

ACCURACY = {
    "id": "accuracy",
    "title": "① 模型準確度",
    "source": "來源：python -m analysis.final_numbers（附上的模型直接評估；實驗室主機 11/29 重算、乾淨 ubuntu:22.04 容器 11/30 逐字重現）",
    "recall": {
        "title": "危險事件召回（注意等級）：模型 vs 傳統 TTC 規則",
        "unit": "%",
        "series": {"model": "本系統模型", "rule": "傳統 TTC 規則"},
        "groups": [
            {"label": "號誌路口 A", "events": 336, "model": 97.9, "rule": 80.7},
            {"label": "無號誌路口 B", "events": 1017, "model": 94.9, "rule": 30.8},
        ],
    },
    "cards": [
        {"label": "比規則提早預警（號誌路口 A）", "value": "平均 2.0 秒", "detail": "規則平均在危險發生後約 0.1 秒才警示"},
        {"label": "紅燈精準度（A／B）", "value": "92.1%／47.3%", "detail": "紅燈警示中確實是危險的比例；B 以側向交叉衝突為主，較難預測"},
        {"label": "誤報（A／B）", "value": "0.02／0.40 次", "detail": "每台車通過路口，平均收到的誤報次數"},
        {"label": "協同訓練前後（B 紅燈召回）", "value": "73.1% → 83.8%", "detail": "B 的訓練資料只有 A 的約四分之一"},
        {"label": "協同訓練每輪交換量", "value": "24 KB", "detail": "2,000 筆公開參考路口資料 × 3 個機率（安全／注意／危險）"},
    ],
}

CLOUD = {
    "id": "cloud",
    "title": "③ MEC vs 公有雲",
    "source": "來源：VM2 建立 TCP 連線的時間；MEC 經 5G（11/30，20 次中位數），公有雲經學校網路對 AWS 區域端點（11/27，15 次中位數）",
    "note": ("雲端端到端 = 5G 來回 0.8 ＋ 網際網路來回 ＋ 處理約 0.5 ms 估計；"
             "5G 核心網未接網際網路，雲端網路來回經學校網路量測。"),
    "rows": [
        {"place": "MEC（本系統）", "rtt_ms": 0.8, "e2e_ms": 1.8, "e2e_estimated": False,
         "e2e_text": "1.8 ms（實測）"},
        {"place": "台北 AWS ap-east-2", "rtt_ms": 5.4, "e2e_ms": 6.7, "e2e_estimated": True,
         "e2e_text": "約 6.7 ms（估計）"},
        {"place": "東京 AWS ap-northeast-1", "rtt_ms": 39.3, "e2e_ms": 40.6, "e2e_estimated": True,
         "e2e_text": "約 40.6 ms（估計）"},
        {"place": "新加坡 AWS ap-southeast-1", "rtt_ms": 84.2, "e2e_ms": 85.5, "e2e_estimated": True,
         "e2e_text": "約 85.5 ms（估計）"},
    ],
}

CARS = [1, 20, 40, 77, 100, 120, 150]

LOAD = {
    "id": "load",
    "title": "② 車數與延遲（實驗室經 5G、Raspberry Pi 5）",
    "source": ("來源：實驗室 12/01 經 5G 實測（tools/load_test.py，3 個程式錯開送，每個車數 20 秒，共約 10 萬則、0 失敗；"
               "100 台以上用車最多的一段車流）；Raspberry Pi 5 為 11/30 同一模型、同一支 MEC App 實測"),
    "note": ("每台車每 0.1 秒送一則。MEC 處理（找衝突車＋特徵＋推論）每次只處理一台車，幾乎不隨車數變；"
             "120 台以上變慢的是傳輸與排隊。測試工具本身比一般 sender 多約 1.5 ms。"),
    "axis_note": "左圖 y 軸 0–70 ms、右圖 0–2 ms。Pi 5 的數字是在 Pi 本機量的 MEC 處理時間（不經 5G）。",
    "x": {"label": "同時在路口的車數", "unit": "台", "values": CARS},
    "charts": [
        {"title": "實驗室：經 5G 端到端與 MEC 處理", "y_label": "延遲", "y_unit": "ms", "y_max": 70,
         "series": [
             {"key": "spread_p95", "label": "端到端 p95", "short": "端到端 p95", "style": "spread-p95",
              "values": [3.64, 3.78, 3.97, 4.75, 8.35, 20.88, 66.8]},
             {"key": "spread_p50", "label": "端到端中位數", "short": "端到端中位數", "style": "spread",
              "values": [3.35, 2.95, 2.88, 3.19, 3.35, 7.77, 29.5]},
             {"key": "mec_p50", "label": "實驗室 MEC 處理中位數", "short": "MEC 處理中位數", "style": "mec",
              "values": [0.584, 0.489, 0.491, 0.551, 0.582, 0.618, 0.663]},
         ]},
        {"title": "MEC 處理時間：實驗室 VM vs Raspberry Pi 5", "y_label": "延遲", "y_unit": "ms", "y_max": 2,
         "series": [
             {"key": "mec_p50", "label": "實驗室 MEC 處理中位數", "short": "實驗室 VM", "style": "mec",
              "values": [0.584, 0.489, 0.491, 0.551, 0.582, 0.618, 0.663]},
             {"key": "pi_mec_p50", "label": "Raspberry Pi 5 MEC 處理中位數", "short": "Pi 5", "style": "burst",
              "values": [1.593, 1.482, 1.372, 1.405, 1.454, 1.459, 1.53]},
         ]},
    ],
}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=str(HERE / "showcase.json"))
    a = ap.parse_args(argv)
    data = {
        "version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "generated_by": "dashboard/make_showcase.py",
        "sections": [ACCURACY, LOAD, CLOUD],
    }
    pathlib.Path(a.out).write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n",
                                   encoding="utf-8")
    print(f"寫入 {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
