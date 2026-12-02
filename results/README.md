# 實驗紀錄

本資料夾不放預先產生的紀錄：所有決賽數字都可以用附上的模型（`models/`）直接評估重新產生，每台電腦結果逐字相同（2026-11-30 於乾淨 ubuntu:22.04 容器驗證）。步驟見根目錄 README「從頭重現」第 2、3 段。

| 紀錄 | 產生方式 | 輸出位置 |
|---|---|---|
| 各路口事件召回、誤報、精準度、平台規則對照 | `python -m analysis.final_numbers` | `models/final_numbers.json` |
| 提前預警逐件比對 | `python -m training.lead_time --node a` | `models/a/lead_time_current.json`、`logs/events.jsonl` |
| 警示往返延遲（UE 經 5G 到 MEC，逐筆） | VM2 執行 `ue/sumo_ue_sender.py --interface uesimtun0` | VM2 `logs/ue_{a,b}.jsonl` |
| 協同訓練各輪傳輸量與分數 | 訓練時由 `training/distill.py` 寫入 | `models/{a,b}/distill_summary.json`（已附） |
