# CLAUDE.md — CryptoBot 專案入口指引

> **單一真實來源（SSOT）**：完整專案總覽、現行實盤設定、目錄結構、策略規格與研究脈絡皆集中維護於 **[AGENTS.md](AGENTS.md)**。為避免不同 AI 讀取到過期或矛盾的副本，本檔僅保留閱讀順序與不可違反的硬規則，不再複製長篇內文。

## 初次讀取順序（必讀）

1. **[AGENTS.md](AGENTS.md)** — 頂部「AI 快速導讀（2026-12-02 同步）」＋目錄結構＋目前實盤／SHADOW 狀態。
2. **[doc/live_data_spec.md](doc/live_data_spec.md)** — 現行實盤資料與策略規格（V14+R+V25-D＋N1＋Q20W30＋V96 SHADOW 隔離規格）。
3. **[doc/research_results/trial_ledger.md](doc/research_results/trial_ledger.md)** — V46～V97 跨輪試驗台帳與前瞻試驗（F0、F1）紀錄。
4. 若涉及網頁檢視介面：再讀 **[doc/vps_viewer.md](doc/vps_viewer.md)**。

## 現行狀態速覽（以 AGENTS.md 為準）

- **實盤**：VPS `srv1722575`（`cryptobot.service`），LIVE 正式盤，策略 `V14+R+V25-D`＋`N1`＋`Q20W30`（`CT5_ENABLED=N`），基礎設定 `MARGIN_PER_TRADE=200` × `LEVERAGE=20`，資料在 `data_live/`、`eth_state_live.json`。
- **唯讀 Viewer**：<https://neiltrade.duckdns.org>（`cryptoviewer.service`），純唯讀、不載入 `.env`、不下單。
- **前瞻 SHADOW（對實盤零影響）**：
  - **F0**：V44 三合一 shadow（2026-10-31 起）。
  - **F1**：**V96 短線＋波段多單（SHADOW）**（2026-12-02 起，`v96_shadow.py`，`$1500` 本金基準，Telegram `/v96`、CLI `check_v96_shadow.py`、Viewer `/api/v96shadow`）。
- **最新研究版本**：已完成至 **V97**（V96 10/10 PASS、V97 E1～E8 8/8 PASS + E9 分鐘級稽核）；下一個新研究版本請從 **V98** 起編。

## 不可違反的硬規則

1. **語言**：所有回覆、文件、Git commit 訊息與 PR 一律使用**繁體中文**。
2. **實盤安全**：未獲使用者明確授權，嚴禁修改實盤核心邏輯（`strategy.py`、`executor.py`、`binance_trade.py`、`main_eth.py`）或變更 VPS `.env`。
3. **詞彙規範**：面向使用者與新文件中，**禁用「雙腿／長腿／短腿／分腿／多單腿」等含「腿」字名詞**；請統一使用**「短線策略（L+S）」**與**「波段多單（金字塔）」**。
4. **研究紀律**：新研究先預登記計畫並推送 Git 再執行，結束後同步更新 `doc/research_results/trial_ledger.md` 與 `trial_ledger.csv`。
5. **執行環境**：Windows 本機 Python 在 `.venv/`（不在系統 PATH），請使用 `.venv\Scripts\python` 或先啟用 `.venv`。
