# Raspberry Pi 5 量測程式（2026-11-30）

在小型邊緣主機（Raspberry Pi 5，4 核、2 GB）上量同一個模型、同一支 MEC App 的速度。只做評估，不訓練。

| 程式 | 量什麼 | 用法（在專案根目錄） |
|---|---|---|
| `bench_model.py` | 1D-CNN 單筆推論時間（1／2／4 條執行緒）、同一時間步 N 台車逐台 vs 批次推論 | `python tools/pi_bench/bench_model.py --out result_model.json` |
| `bench_memory.py` | MEC 每台車的記憶體用量、N 台車時找衝突車＋算特徵的時間 | `python tools/pi_bench/bench_memory.py --sweep 1,100,1000,10000 --states <路口 A 車流 states.jsonl.gz> --out result_memory.jsonl` |
| `../load_test.py` | 完整 MEC App 在 N 台車下的延遲（Pi 上用 `--interface lo --url http://127.0.0.1:5002/bsm`；VM2 上用 `--interface uesimtun0` 經 5G） | 見檔頭說明 |

注意：Pi 只有 2 GB 記憶體，`load_test.py` 不要直接讀整個一小時的 `states.jsonl.gz`（約 520 萬筆），先切一段車流再用 `--states` 指定。
實測結果：Pi 5 單筆推論約 0.46 ms；完整 MEC App 的 MEC 處理約 1.4～1.6 ms（1～150 台）；每台車約 5 KB 記憶體。建議 `OMP_NUM_THREADS=1`。
