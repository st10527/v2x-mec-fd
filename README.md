# 多路口 V2X 協同危險預警系統

**基於 MEC 邊緣軟標籤交換的跨路口風險預測**

2026 行動通訊實務競賽｜智慧數位應用組｜主軸一「智慧交通安全新生活」（5G-V2X 平台）

路口的碰撞常來自側面：支道車切出、左轉車穿越。競賽平台的範例規則只看同車道前車，在無號誌路口只抓到 30.8% 的危險。
本作品在 5G MEC 上部署路口危險預警服務：車輛每 0.1 秒經 5G 回報位置與速度，路口旁的邊緣節點預測每台車未來 3 秒的碰撞風險，
以「注意／危險」兩段式提醒；路口之間只交換每輪 24 KB 的預測結果共享經驗，不傳送原始車流。

---

## 主要結果

| 指標 | 結果 | 對照 |
|---|---|---|
| 無號誌路口危險事件召回（注意等級，1,017 件獨立事件） | **94.9%**，每次通過路口平均誤報 0.40 次 | 平台範例規則 30.8% |
| 號誌路口危險事件召回（注意等級，336 件） | 97.9%，每次通過路口平均誤報 0.02 次 | 平台範例規則 80.7% |
| 提前預警（號誌路口，規則與本作品都有警示的 259 件） | 平均早 2.0 秒（中位數 2.2 秒）；喊「危險」後 3 秒內真的出事 97.6% | 規則在危險發生後約 0.1 秒才警示 |
| 警示往返延遲（現場 SUMO 經 free5GC 核心網，含推論） | 中位數約 1.8 ms，p95 約 2.6–3.1 ms | 網路往返（TCP 連線）：路口 MEC 0.8 ms、台北公有雲 5.4 ms、東京 39.3 ms |
| 協同訓練（無號誌路口強烈警報召回） | 協同 5 輪後 83.8% | 單獨訓練 73.1% |
| 路口間協作通訊量 | 每輪 24 KB | 傳送整個模型 189 KB |

> 所有車流與危險標籤皆來自 SUMO 1.27.0 模擬，尚未以真實路口資料驗證。

## 資料來源與重現

- **資料**：全部由 SUMO 模擬產生（場景檔在 `sumo/`），以 SSM 逐步量測 TTC／PET；未使用任何真實路口影像或個人資料。
- **可重現**：場景檔、亂數種子與程式固定；在不同平台重新產生的資料，樣本數、標籤與事件數相同，特徵值可能有末位浮點差（約 1e-6），不影響本文件任何數字。以附上的模型重跑評估，正確性與提前預警數字逐字相同（11/30 於乾淨 ubuntu:22.04 容器實測）。
- **切分**：每個路口依時間切成 70%（訓練）／15%（校準警示門檻）／15%（測試）；無號誌路口另以 6 段不同亂數種子、從未用於訓練的車流評估。

從頭重現（不需 5G 環境；以 Ubuntu 22.04 為例）：

```bash
# 0. 系統套件（SUMO 的 netconvert／sumo 需要後面幾個函式庫）
sudo apt update
sudo apt install -y python3 python3-venv
sudo apt install -y --no-install-recommends libatomic1 libx11-6 libxext6 libxrender1 libgl1

# 1. Python 環境
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt -r requirements-student.txt
source .venv/bin/activate
bash deploy/run_tests.sh                                       # 自動化測試（不會改動附上的模型）

# 2. 以 SUMO 重新產生資料（約 22 分鐘、1.5 GB；資料不隨程式附上）
python sumo/build_networks.py                                  # 建路網與停止線
for s in a b proxy; do python -m training.build_dataset collect --scenario $s;                        python -m training.build_dataset build   --scenario $s; done
python -m training.make_proxy                                  # 公開參考資料（SHA-256 6e9a298e…）
for s in a b; do for sp in val test; do python -m training.events build --site $s --split $sp; done; done   # 驗證／測試時段重播快取
python -m analysis.final_numbers --collect                     # 錄 B 路口 6 段獨立車流（seed101–106）
for n in 101 102 103 104 105 106; do python -m training.events build --site b --split seed$n; done

# 3. 用附上的模型重現文件數字（逐字相同）
python -m analysis.final_numbers                               # 各路口召回、誤報、精準度、規則對照
python -m training.lead_time --node a                          # 提前預警 2.0 秒、97.6%

# 4.（參考，交件版不需執行）重新訓練：會覆蓋 models/ 裡附上的權重，且結果隨 CPU／PyTorch 版本變動；文件所有數字都用附上的模型直接評估
python -m training.train_local --node a && python -m training.train_local --node b   # 單獨訓練（round 0）
python -m training.tune_fd run --alpha 0.5 --lr 1e-3           # 協同訓練 5 輪（兩節點在同一程式內按輪同步）
python -m training.tune_fd select-events --split test --tags round0 alpha0.5_lr0.001   # 事件層級評估
```

正式結果是在 5G 平台上以 `training.distill` 經 MEP Gateway（Kong）交換軟標籤跑出；單機以 `tune_fd` 模擬同一算法，
因 CPU 與套件版本不同，數字會非常接近但不保證逐位元相同。

完整 5G 環境（free5GC v4.1.0、UERANSIM v3.2.7、gtp5g v0.9.16、OAI-MEP）由 `deploy/` 腳本從原始碼建置於兩台 Ubuntu 22.04 VM，
步驟見 [docs/platform-notes.md](docs/platform-notes.md)。
`deploy/install_gtp5g.sh` 編譯完會以 `apt-mark hold` 鎖住目前核心：gtp5g 只對編譯時的核心有效，自動更新換核心後重開機 5G 會斷。
VM 帳號預設 `v2x`（`provision_vms.sh` 的 `VM_USER`），改用其他帳號時，`tools/` 的安裝腳本也要帶同一個 `VM_USER`。

## 決賽：作品設計與測試文件對照

| 文件項目 | 本專案位置 |
|---|---|
| 1. 程式簡介 | 本 README 開頭與「目錄」；系統設計見 [docs/SPEC.md](docs/SPEC.md)（架構、資料格式、模型、協同協定） |
| 2. 安裝說明與流程 | 「資料來源與重現」第 0、1 段（單機）；5G 平台見下方「5G 平台部署」與 [docs/platform-notes.md](docs/platform-notes.md) |
| 3. 相關套件與版本 | `requirements.txt`（最低版本）、`requirements-lock.txt`（展示環境逐一版本：Python 3.10.12、torch 2.14.1 CPU、fastapi 0.143.0…）、`requirements-student.txt`（SUMO 1.27.0）、`deploy/versions.env`（5G 元件版本） |
| 4. 執行方法說明 | 下方「執行方法」 |
| 5. 預期執行成果與範例 | 下方「範例」 |

### 執行方法

本作品不使用 `.env`；共用設定在 `config.yaml`（路口、連接埠、MEP Gateway 路由、模型與門檻路徑），執行期以環境變數調整：

| 程式 | 啟動 | 主要環境變數／參數 |
|---|---|---|
| MEC App（每路口一個） | `MEC_NODE=a python -m uvicorn mec_app.app:app --host 172.16.6.10 --port 5002`（B：`MEC_NODE=b`、5003） | `MEC_NODE`、`OMP_NUM_THREADS=1`（推論只用 1 條執行緒，兩路口同時運作不互搶）、`MEC_RECENT_MAXLEN` |
| UE 傳送（VM2） | `python ue/sumo_ue_sender.py --intersection A\|B --interface uesimtun0 [--replay 檔案 \| --sumocfg demo.sumocfg --scale 0.3] [--pace\|--realtime]` | `--target` 改送其他位址；`--no-report` 不回報端到端延遲給面板 |
| 匯聚服務＋面板 | `python -m uvicorn dashboard.server:app --host 172.16.6.10 --port 5010`，瀏覽 `http://<MEP Gateway>/mec/dash/` | `DASH_UPSTREAM`（預設經 Kong 的 `/mec/v2x/{node}`）、`DASH_NODES`、`SENDER_CTL_URL`、`SENDER_CTL_TOKEN` |
| sender 控制（VM2） | `SENDER_CTL_TOKEN=… python -m uvicorn ue.sender_ctl:app --host <VM2> --port 5020`（安裝：`tools/install_sender_ctl.sh`） | 面板按鈕啟動／停止現場 SUMO |
| Pico 2 W 展示 | 韌體 `pico/main.py` 燒進 Pico；筆電執行 `python pico/bridge.py`（`--mode auto --node A`、`--mode demo`） | `--port` 指定 USB 埠 |
| Raspberry Pi 5 量測 | 見 [tools/pi_bench/README.md](tools/pi_bench/README.md) | — |
| 自動化測試 | `bash deploy/run_tests.sh` | — |

MEC App 介面：`POST /bsm`（車輛訊息→風險與警示）、`GET /recent`（面板輪詢）、`GET /status`（目前模型與門檻）、
`POST /model/select?round=0|5`（切換協同前後模型）、`GET /logits`（協同訓練交換的軟標籤）、`GET /healthz`。

### 5G 平台部署

兩台 Ubuntu 22.04 VM（VM1：free5GC＋OAI-MEP／Kong＋MEC App；VM2：UERANSIM＋SUMO＋UE），由 `deploy/` 腳本從原始碼建置：

```bash
bash deploy/provision_vms.sh        # 實體主機以 KVM/libvirt 建兩台 VM（已有 VM 可略過）
bash deploy/setup_vm1.sh            # VM1：gtp5g、free5GC、OAI-MEP／Kong、DNAT（--check-only 只檢查）
bash deploy/setup_vm2.sh            # VM2：UERANSIM、SUMO
bash deploy/kong_routes.sh          # MEP Gateway 路由
bash deploy/install_services.sh     # 開機自動啟動：核心網、MEC App
bash deploy/install_mec_dash.sh     # 匯聚服務與面板
```

### 範例

繳交 ZIP 內附部署中的模型（`models/{a,b}`：協同後 `current.pt`＝`round_5.pt`、單獨訓練 `round_0.pt`、各自的警示門檻 `thresholds.json`），
以及兩路口測試時段 600 秒的重播車流（`examples/replay_{a,b}.jsonl.gz`，模擬時間 3068–3668 秒），不需要 SUMO 與 5G 就能跑範例一～三。

**範例一：單機跑路口預警（約 1 分鐘）**

```bash
MEC_NODE=b .venv/bin/python -m uvicorn mec_app.app:app --host 127.0.0.1 --port 5003 &
.venv/bin/python ue/sumo_ue_sender.py --intersection B --target http://127.0.0.1:5003 \
    --replay examples/replay_b.jsonl.gz --limit 5000 --no-report
```

預期輸出（12/02 在筆電實測）：`送出 5,000 筆（失敗 0）`、端到端延遲中位數約 0.8 ms（本機，不經 5G）。
逐筆結果在 `logs/ue_b.jsonl`（`risk_pred`：0 安全、1 注意、2 危險；`t2_features_ms`、`t3_inference_ms` 為 MEC 內分段時間），
這 5,000 筆的判定為安全 4,954、注意 45、危險 1。

**範例二：協同前後的模型對照（接續範例一）**

```bash
curl -X POST "http://127.0.0.1:5003/model/select?round=0"    # 換成單獨訓練的模型（門檻 注意 0.61｜危險 0.97）
rm logs/ue_b.jsonl && .venv/bin/python ue/sumo_ue_sender.py --intersection B --target http://127.0.0.1:5003 \
    --replay examples/replay_b.jsonl.gz --limit 5000 --no-report
curl -X POST "http://127.0.0.1:5003/model/select?round=5"    # 換回協同 5 輪後的模型（門檻 注意 0.89｜危險 0.99）
```

同一段車流，單獨訓練的模型判定注意 153、危險 0；協同後為注意 45、危險 1：協同後的模型提醒更集中。

**範例三：單機看監控面板**

```bash
DASH_NODES=b DASH_UPSTREAM=http://127.0.0.1:5003 .venv/bin/python -m uvicorn dashboard.server:app --host 127.0.0.1 --port 5010 &
.venv/bin/python ue/sumo_ue_sender.py --intersection B --target http://127.0.0.1:5003 --replay examples/replay_b.jsonl.gz --realtime --no-report
```

瀏覽 `http://127.0.0.1:5010/`：「即時（MEC）」頁的路口 B 依真實時間顯示車輛、風險顏色、MEC 處理時間與累計告警（路口 A 未啟動，顯示沒有資料）。

**範例四：5G 平台上兩路口即時運作（VM2）**

```bash
python ue/sumo_ue_sender.py --intersection A --interface uesimtun0 --replay examples/replay_a.jsonl.gz --realtime &
python ue/sumo_ue_sender.py --intersection B --interface uesimtun0 --replay examples/replay_b.jsonl.gz --realtime
```

或在面板按「現場 SUMO」由 sender 控制服務啟動。車輛訊息經 free5GC 核心網送到 MEC，面板即時顯示端到端延遲；
實測警示往返中位數約 1.8 ms、p95 約 2.6–3.1 ms（見「主要結果」）。

## 目錄

| 路徑 | 內容 |
|---|---|
| `sumo/` | 三個場景的設定檔、路網建置與驗收工具 |
| `ue/` | UE 端傳送程式 |
| `mec_app/` | MEC App：特徵、預測模型、兩段式警示、規則基準線、經驗交換端點 |
| `dashboard/` | 匯聚服務 `server.py`（輪詢各路口 MEC、提供面板 API）與監控面板 `index.html`；回放與成果展示資料產生器 |
| `models/`、`examples/` | 部署中的模型與門檻、範例重播車流（繳交 ZIP 內附） |
| `training/` | 資料集建構、單獨訓練、協同訓練（軟標籤交換）、事件層級評估、新路口實驗（adapt.py，決賽未使用） |
| `analysis/` | 作圖腳本 |
| `pico/` | Pico 2 W 展示：`main.py`（LCD 1602＋LED 韌體）、`bridge.py`（筆電讀面板選的車，經 USB 送給 Pico） |
| `tools/` | sender 控制服務安裝（`install_sender_ctl.sh`）、教材健康檢查 App（`install_mec_health.sh`）、歷史回放錄製（`record_live.sh`）、車數壓力測試（`load_test.py`）、Raspberry Pi 5 量測（`pi_bench/`） |
| `deploy/` | 5G 平台與 MEC 部署腳本（VM 建置、free5GC、UERANSIM、OAI-MEP、Kong 路由） |
| `tests/` | 自動化測試（`bash deploy/run_tests.sh`） |
| `docs/` | 系統設計規格（SPEC.md）、平台建置紀錄、AI 使用揭露 |

## 揭露

開發過程使用 AI 輔助工具，使用範圍與方式記錄於 [docs/ai-disclosure.md](docs/ai-disclosure.md)；所有實驗數據皆為團隊實機量測。
`deploy/` 內的 SIM 金鑰與 webconsole 帳密為 free5GC／UERANSIM 官方文件的預設測試值，僅供模擬環境使用。

## 授權

MIT License，見 [LICENSE](LICENSE)。
