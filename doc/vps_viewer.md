# VPS 唯讀交易視覺化

`vps_viewer.py` 與 `vps_viewer.html` 是獨立的唯讀服務，不會載入 `.env`，不會匯入策略、執行器或 Binance 下單模組，也不會提供任何寫入 API。

## V104 手機版監控（2026-12-18）

手機寬度 600px 以下使用底部五個分頁。總覽看實戰風控、持倉與篩選績效，健康度看現行版本、MaxHold、V29 和舊版月份，即時看開單條件與 N1 預估，交易提供 K 線、方向、損益、出場原因與分批顯示，分析提供 N1 同批試算及 SHADOW 研究。桌面保留長頁。分頁切換、展開與圖表操作都不會修改交易設定。

- 實戰預設 2026-12-01 起的現行策略。/api/data 與 /api/analysis 加 scope=current，依台北進場成交時間排除舊版跨月交易。一般區間仍按平倉日。全歷史 V29、現行策略健康度、N1 比較與即時風控獨立於區間及方向篩選。
- 月損使用率為本月淨損除以該方向門檻的絕對值，獲利時為零。75% 提醒、90% 紅色強調，僅改顯示。距門檻金額不是單筆最大損失。突破差距在 1% 內且僅缺突破才顯示接近，未改交易規則。
- MaxHold 排除 MH-ext。分母分別是所有平倉與虧損筆數，近 10、20、30 筆未滿只顯示累積進度。未建立歷史異常門檻。突破延續以 TP 除以 TP 加一般 MaxHold，未滿 5 筆標示不足。低於 6bp 的紀錄可點開核對。
- N1 只用現行實戰且可核對名目、倍率與佣金的交易。固定 300U 依每筆實際淨額乘 6000 除以當筆名目，差額為實際減試算，未重跑下單、風控與成交。資料缺漏列排除筆數，重複 ID 不提供比較。
- 交易清單手機初始 5 筆，每次增加 10 筆。K 線點標記後顯示摘要，點空白處取消，只有原紀錄有價位才畫 TP／SL。歷史快照缺少的條件不追推。V104 是介面工程版本，沒有新增策略試驗。

## 公開網址

目前 Viewer 以公開網址提供：<https://neiltrade.duckdns.org>（VPS `srv1722575`；原舊域名 `srv1722575.hstgr.cloud`）。服務本身仍綁
`127.0.0.1:8765`，對外 HTTPS 由 VPS 上的反向代理轉送，代理設定不在本 repo。

公開網址代表任何知道網址的人都能看到：

- 實戰逐筆交易、PnL、保證金、目前持倉與即時開單條件
- 策略健康度、證偽檢查與回測對照

頁面不顯示錢包餘額、API key 或 `.env` 內容，也沒有任何寫入／下單入口（非 GET 一律 405）。
若之後要限制觀看者，請在反向代理層加帳號密碼（例如 Basic Auth），Viewer 程式不需修改。

## 顯示內容

- ETHUSDT 1h OHLC K 線
- 已收盤／形成中的 K 線區分
- Long／Short 進場標記
- 平倉標記、出場原因、PnL、持倉時間與 regime
- 目前 `eth_state_live.json` 內的策略持倉
- 最近交易與服務／資料 freshness
- Asia/Taipei 顯示，API 同時提供 UTC 時間
- 實戰／回測資料模式切換
- 可自由選擇起訖日期，或使用 7／30／90／180（半年）／365 天快捷期間；快捷期間以資料來源最新日期往前計算。日期以 Asia/Taipei 計算，最早可選日依各資料來源可用 K 線／交易紀錄動態顯示，不能選到更早日期
- K 線縮放、拖曳平移與全覽復原（桌面滑鼠及手機觸控）；手機圖表允許頁面垂直滑動
- 績效分析：累積 PnL、月度 PnL、方向勝率、出場原因、regime、持倉時間勝率
- 交易品質分析：累積 PnL 對齊每筆 MAE／MFE、最大回撤、PF、連勝連敗
- 進場壓縮深度 → 結果：L／S 各一區，把進場 GK 依門檻三等分成深／中／淺壓縮，大字與柱子為該組平均每筆損益
  （換算 200U），下方標勝率與筆數，圓點為單筆（點擊開明細並聚焦 K 線）。卡片下方自動判讀「壓縮越深越好／深淺差不多」，
  任一組少於 3 筆會提示拉長日期。跟著上方日期與方向篩選
- 後端長區間的 GK 序列改為分桶（每桶保留最小／最大值與低於門檻根數，最多 1,500 桶），不再跳點抽樣漏掉短暫壓縮；
  區間壓縮比例與最新值另以 `gk_stats` 用完整資料計算
- 若資料檔存在，顯示 GK 百分位與持倉生命週期未實現 PnL；缺資料時明確顯示資料不足
- 窄螢幕將分析圖表改為單欄，並在手機上加大篩選與刷新控件的觸控尺寸
- 快速切換篩選時會依序載入最新選項；載入失敗時標明頁面仍是上次成功資料
- 顯示統計日期範圍與目前 K 線涵蓋範圍，提醒長區間統計可能超出圖表 K 線範圍
- 未保存的 MAE／MFE／GK 值顯示為缺值，不會畫成 0；生命週期摘要列出首尾樣本數
- 持倉卡距離 TP／SafeNet 以同卡顯示的現價計算；浮動 PnL 明確標示為未計費用與資金費的估算
- **策略健康度（2026-10-08 新增）**：V29 健康度（實戰讀 `eth_state_live.json` 的 `edge_health.cusum`，
  曲線為依交易紀錄回放）、證偽檢查三項（Edge 強度／突破延續／尾部風險，判讀函式直接沿用
  `edge_falsify.py`，視窗為最近 30 筆）、近 6 個月的月度燈號與「連續非綠燈月數」，對應
  「連續兩個月 🟡 → 凍結加碼」規則。不受頁面日期／方向篩選影響。實盤貼合項需要回測引擎，
  Viewer 不執行，請看下方「實戰 vs 回測」卡片或 VPS 上的 `analyze.py`
- **金額基準切換（實際金額／200U 基準）**：200U 基準 = 實際 PnL × $4,000 ÷ 當筆名目，排除
  200→300→500U 保證金放大效果；總覽、圖表、月度、交易列表都跟著切換。交易列表新增「保證金」欄
- **近 20 筆滾動 MFE／MAE**：每點是到該筆為止最近 20 筆的平均（以全歷史計算，區間開頭也有完整窗口），
  虛線為全歷史中位數，用來提早看出突破延續轉弱
- **實戰 vs 回測（同期間）**：只在實戰模式顯示，與回測快照在相同日期／方向下比較累積 PnL、
  逐筆吻合數（方向＋進場成交時刻）、吻合交易的成交差與出場原因差異，並列出只出現在單邊的交易
- **回測模式 MAE／MFE／進場 GK**：由更新器另外輸出的逐筆指標檔補上，回測模式的交易風險圖不再空白
- **V96 短線＋波段多單（SHADOW，2026-12-02 新增）**：頁面最下方以預設收疊（`<details>`）方式呈現（頂部導覽列提供快捷跳轉），透過唯讀 `GET /api/v96shadow` 讀取 `data_live/v96_shadow_state.json` 與 `v96_shadow_trades.csv`，顯示模擬權益、報酬、MDD、Q20W30 排名、短線策略（L+S）與波段多單（金字塔）各自績效與持倉、最近 10 筆模擬平倉，以及**三欄逐條進場條件檢查**（短線做多／短線做空／波段多單，明確列出「還缺什麼條件所以沒進場」）。純唯讀顯示，不影響實盤。

實戰模式優先讀取 Binance Futures 公開端點；網路失敗時退回本機快取。回測模式優先讀取
`data/ETHUSDT_1h_latest730d.csv`，讓圖表可與回測使用的 K 線期間對齊。公開 K 線不需要 API key。

## 回測資料快照

Viewer 本身仍是唯讀：它不執行回測、不寫交易資料，也不會載入下單模組。獨立的
`cryptoviewer-backtest-refresh.timer` 每小時在新 K 線收盤後執行一次更新器；更新器先抓最新
730 天已收盤 K 線，再以現行回測引擎重算，驗證明細格式後以原子替換更新快照。失敗時保留
上一份可讀快照，不會留下半寫入檔案。頁面顯示回測快照更新時間；超過 90 分鐘會標示可能缺少
最近已收盤 K 線。

更新器在快照成功後，會用與 `run_backtest.py` 預設相同的參數（貼近實盤、0bp 滑價、保證金排程、
每筆額外成本 $5）重跑同一個引擎，輸出 `data/backtest_trade_metrics.csv`（每筆 MAE／MFE／進場 GK）。
筆數或進場時間與快照不一致時不寫檔、保留舊檔；這一步失敗不影響主快照。可用
`VIEWER_BACKTEST_METRICS_PATH` 指定其他路徑（Viewer 與更新服務需一致）。

手動更新或安裝排程：

```bash
cd ~/cryptoBot
mkdir -p data
.venv/bin/python refresh_viewer_backtest.py
sudo cp deploy/cryptoviewer-backtest-refresh.service /etc/systemd/system/
sudo cp deploy/cryptoviewer-backtest-refresh.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now cryptoviewer-backtest-refresh.timer
sudo systemctl start cryptoviewer-backtest-refresh.service
systemctl list-timers cryptoviewer-backtest-refresh.timer --no-pager
```

回測資料來源預設是 `data/backtest_trades.txt`；若 Viewer 設定了自訂
`VIEWER_BACKTEST_PATH`，更新服務也需使用相同路徑。若快照不存在或更新失敗，頁面不會把實戰
資料冒充成回測。回測模式沒有目前持倉狀態。

## 分析資料與限制

分析資料透過唯讀 `GET /api/analysis?source=live|backtest&start=YYYY-MM-DD&end=YYYY-MM-DD&side=ALL&basis=actual|200u` 提供，
頁面每次載入、切換來源／區間／方向、按重新整理，以及每 60 秒會同步更新。
起訖日為含首尾的台北日曆日期；交易統計、交易明細、GK／未開單原因、生命週期與 K 線都使用相同日期範圍。
已平倉績效依實際出場日歸屬；尚未平倉的交易依進場日顯示。
`live` 模式會讀取 `data_live/bar_snapshots.csv` 與 `data_live/position_lifecycle.csv`。
回測模式若要顯示 GK／breakout／生命週期圖，需另外產生與回測同一批資料對應的 CSV，
預設檔名為：

```text
data/backtest_bar_snapshots.csv
data/backtest_position_lifecycle.csv
```

也可以在 `cryptoviewer.service` 以 `VIEWER_BACKTEST_SNAPSHOTS_PATH`、
`VIEWER_BACKTEST_LIFECYCLE_PATH` 指向其他唯讀檔案。現有回測文字明細沒有逐根保存
TP／SafeNet／MaxHold 價格線，因此 viewer 不會自行推算或從策略程式重建這些線，避免把推測
當成實際紀錄。

實戰公開 K 線依所選日期向 Binance 分頁讀取；單次最多 30,000 根 1h K 線，超過時 API 會要求縮短區間。
回測日期受本機回測 K 線快取與交易資料可用範圍限制。頁面會顯示最早可選日期與實際 K 線涵蓋範圍；
若 K 線來源缺少部分區間，交易績效仍按所選日期計算，並明確提醒圖表可能缺少範圍外的成交標記。

## VPS 單實例啟用

以下指令應在 VPS 執行。Viewer 先綁定 localhost，不直接公開 port：

```bash
cd ~/cryptoBot
git pull
sudo cp deploy/cryptoviewer.service /etc/systemd/system/cryptoviewer.service
sudo systemctl daemon-reload
sudo systemctl enable --now cryptoviewer
sudo systemctl status cryptoviewer --no-pager
curl -fsS http://127.0.0.1:8765/api/health
```

若要從本機查看，使用 SSH tunnel：

```bash
ssh -L 8765:127.0.0.1:8765 cryptobot@<VPS_IP>
```

然後在本機瀏覽器開啟 `http://127.0.0.1:8765/`。

## 多實例

多實例時不要直接使用單實例 unit，應將 `VIEWER_INSTANCE_DIR` 改成目標實例目錄，例如：

```ini
Environment=VIEWER_INSTANCE_DIR=/home/cryptobot/instances/alice
```

Viewer 只需要讀取該目錄的 `data_live/`、`logs/` 與 `eth_state_live.json`。

## 策略健康度 API

`GET /api/edge?source=live|backtest` 回傳 V29 健康度、證偽檢查與月度燈號。常數來源：

- 保證金排程：`run_backtest.py` 的 `MARGIN_SCHEDULE`
- V29 門檻：`strategy.py` 的 `EDGE_CUSUM_K`、`EDGE_CUSUM_YELLOW`、`EDGE_CUSUM_RED`

回測模式另回傳 `full_window`（整段回測的證偽檢查，與 `run_backtest.py` 報告的總評一致），
以及 `v29.replay_level_since`（回放進入目前燈號的時間）與 `v29.replay_red_episodes`（回放期間進入紅燈次數）。
卡片上的「最近 30 筆」看近期是否轉弱，整段結果看兩年基準是否仍成立，兩者並列避免誤讀。

以上都用 `ast` 讀字面值，不執行也不匯入這兩個模組；`edge_falsify.py` 只使用其純計算函式。
實戰 trades.csv 沒有保證金欄，Viewer 以「毛損益 ÷ 價格變動」推回名目（與機器人 V29 用的
「qty × 進場價」等價），進出場同價無法推算時才退回保證金排程。

## 唯讀驗證

```bash
curl -fsS http://127.0.0.1:8765/api/health
curl -fsS http://127.0.0.1:8765/api/meta
curl -fsS 'http://127.0.0.1:8765/api/data?source=live&days=30&side=ALL' | head -c 500
curl -fsS 'http://127.0.0.1:8765/api/data?source=backtest&days=30&side=ALL' | head -c 500
curl -fsS 'http://127.0.0.1:8765/api/analysis?source=live&days=30&side=ALL' | head -c 500
curl -fsS 'http://127.0.0.1:8765/api/analysis?source=backtest&days=30&side=ALL' | head -c 500
curl -fsS 'http://127.0.0.1:8765/api/analysis?source=live&days=90&side=ALL&basis=200u' | head -c 500
curl -fsS 'http://127.0.0.1:8765/api/edge?source=live' | head -c 500
curl -fsS 'http://127.0.0.1:8765/api/v96shadow' | head -c 500
curl -i -X POST http://127.0.0.1:8765/api/data
systemctl is-active cryptobot
```

最後一個 POST 應回傳 HTTP 405；`cryptobot` 應維持 active。

## 更新既有 VPS（2026-10-08 版）

Viewer 與更新器是獨立服務，更新不需要重啟交易機器人：

```bash
cd ~/cryptoBot
git pull
.venv/bin/python refresh_viewer_backtest.py      # 立即產生回測快照與逐筆指標檔
sudo systemctl restart cryptoviewer
curl -fsS 'http://127.0.0.1:8765/api/edge?source=live' | head -c 300
systemctl is-active cryptobot                     # 應維持 active，未被重啟
```

## 停用與回滾

```bash
sudo systemctl disable --now cryptoviewer
sudo rm /etc/systemd/system/cryptoviewer.service
sudo systemctl daemon-reload
```

這些操作不會停止或修改 `cryptobot.service`，也不會刪除交易資料。

## V103 實戰版本監控

現行政策從台北成交時間 2026/12/01 00:00 起算。全歷史 V29 讀機器人狀態，保留原警戒，不回寫狀態或更改 Telegram。現行版多空分開列實際損益。滿 30 筆才顯示原刻度評分，TP 加普通 MaxHold 不滿五筆跳過延續評分。近 20 筆 MFE、MAE 不跨版。月份以平倉歸屬，當月只預覽，無新增平倉時不增加也不解除連續警戒。低於 6bp 為佣金覆核提示，沒有自動改帳。

### 手機版健康度

實戰摘要使用現行版本累計淨額與多空平倉筆數。虧損說明只算淨損益小於零的普通 MaxHold，另在「策略與費用」保留所有 MaxHold 的淨額。交易品質和 V29 曲線可分別展開，V29 警示不隨切版重置。滿 30 筆且通過核對後才顯示現行月度區塊。

實戰 /api/edge 的 legacy_monthly 固定顯示切換前六個完整月（2026 年 6 至 11 月）。每月底回看最多 30 筆，至少 10 筆且當月有平倉才評燈。當月筆數與回看筆數分列。點開月份可見強度、突破延續、尾部風險，最低有效分數決定燈號，60 分起為綠，25 至未滿 60 分為黃，低於 25 分為紅。舊版不加入現行連續警戒月數。回測模式不顯示實戰歷史。

### 回測快照

每小時由既有 cryptoviewer-backtest-refresh.service 更新。保留 12 月前舊快照，Viewer 將十二月起的資料改由 data/viewer_current_policy.json 讀入。viewer_snapshot.py 使用實盤狀態檔、預掛開關、切版前連敗及冷卻、連續 18,254 根小時 K 暖機和 15 分鐘價格重播。政策與經確認的 300U ×20、N1、Q20W30、CT5 關、預掛 TP 設定不符就拒發新快照，原子更新保留最後成功資料。舊的 backtest_trades.txt 仍為歷史用途，不可單獨拿來評估改版後績效。

重播以小時收盤進場，預掛穿越 1bp 視為按目標成交，15 分同棒先停損，雙邊手續費按目標名目合計 10bp，無額外 5U 緩衝，不含資金費。實際部分成交、排隊與滑價及小時內波動先後仍可能造成偏差。政策、暖機、費用、配對、名目或出場待核時保留配對資訊，暫停損益差額。新策略上線前須另建版本邊界及設定，避免把新舊紀錄混用。

部署後只重啟 cryptoviewer，執行 cryptoviewer-backtest-refresh.service。由本機 /api/edge?source=live 核對 policy 及 v29，並查 /api/analysis 的 comparison。原本服務與計時器不需更改。
