"""終端機查詢／管理 V96 SHADOW 前瞻觀察狀態。

用法：
  .venv\\Scripts\\python.exe check_v96_shadow.py              # 查看報表（含最近 10 筆交易）
  .venv\\Scripts\\python.exe check_v96_shadow.py -t 30        # 顯示最近 30 筆交易
  .venv\\Scripts\\python.exe check_v96_shadow.py --reset      # 清空重設 Shadow 並重新套用 .env 本金
"""
import argparse
import os
import sys

import paths  # 必須最先載入（含多實例 .env 覆寫）
import v96_shadow


def main():
    parser = argparse.ArgumentParser(description="查詢或重設 V96 SHADOW 模擬觀察紀錄")
    parser.add_argument("-t", "--trades", type=int, default=10, help="顯示最近幾筆平倉明細（預設 10）")
    parser.add_argument("--paper", action="store_true", help="強制讀取 paper 目錄（預設依 .env PAPER_TRADING）")
    parser.add_argument("--live", action="store_true", help="強制讀取 live 目錄（預設依 .env PAPER_TRADING）")
    parser.add_argument("--reset", action="store_true", help="清空 Shadow 交易與狀態並以 .env V96_SHADOW_CAPITAL 重新開始")
    args = parser.parse_args()

    if args.paper:
        paper = True
    elif args.live:
        paper = False
    else:
        paper = os.getenv("PAPER_TRADING", "true").strip().lower() == "true"

    if args.reset:
        sp = v96_shadow.shadow_paths(paper)
        cap = v96_shadow.configured_capital()
        eng = v96_shadow.V96ShadowEngine(sp["state"], sp["trades"], sp["bars"], capital=cap)
        eng.reset(capital=cap)
        print(f"✅ 已清空並重設 V96 SHADOW（模式={'PAPER' if paper else 'LIVE'}，模擬本金=${cap:.2f}）")
        return

    print(v96_shadow.format_status_report(paper=paper, html=False, recent_trades=args.trades))


if __name__ == "__main__":
    main()
