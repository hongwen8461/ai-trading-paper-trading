# AI Trading Paper MVP

多智能體 AI 交易的**模擬盤**第一版。不接錢包、沒有私鑰、不下真單。

## 流程

```
Scout 掃描 → RugCheck 硬否決 → Whale 加減分 → Risk 最終否決+倉位
→ Paper 模擬進場 → Exit 停損/分批止盈/保本/移動停利/時間停損 → Journal
```

核心原則：**規則負責交易，AI 負責分析；風控是 veto 制，不是投票制。**

## 執行

```bash
cd ~/workspace/ai-trading-paper-mvp
python3 app.py                  # demo 合成市場（固定 seed，可重現）
python3 app.py --seed 7 --ticks 480 --capital 1000
python3 app.py --live-scan SOL  # DexScreener 唯讀觀察清單（不會交易）
```

輸出在 `output/`：

- `dashboard.html` — 儀表板（權益曲線、交易、智能體日誌）
- `summary.json` — 績效統計 + 已平倉交易 + 參數
- `journal.csv` — 每個智能體的每次判斷

## 風控參數（app.py 的 Config）

| 參數 | 預設 | 意義 |
|---|---|---|
| max_position_pct | 8% | 單筆倉位上限 |
| max_concurrent | 3 | 同時持倉上限 |
| max_session_loss_pct | 5% | 單場虧損達標停止開新倉 |
| stop_loss_pct | -18% | 停損 |
| take_profit_1/2 | +35% / +80% | 各賣 50%，TP1 後啟動保本 |
| trailing_stop_pct | 22% | TP1 後從高點回落出場 |
| min_liquidity_usd | $30,000 | 流動性門檻 |
| max_top10_holder_pct | 45% | 籌碼集中度上限 |
| min_lp_locked_pct | 50% | LP 鎖定下限 |

另外：mint/freeze authority 未放棄直接 BLOCKED；5 分鐘已漲 >60% 不追價；
倉位同時受流動性 1% 上限約束；進出場都扣滑點與手續費。

## 即時模擬盤（真實鏈上資料）

```bash
python3 live.py --once                 # 跑一輪：發現→RugCheck→Risk→模擬進出場
python3 live.py --loop --interval 300  # 每 5 分鐘一輪（Ctrl-C 停止）
python3 live.py --once --reset         # 重置模擬帳戶
```

資料來源（全部公開唯讀、免 API key）：

- **GeckoTerminal**：Solana 新池/熱門池、價格、流動性、成交量、買賣筆數
- **DexScreener**：備援發現與持倉價格更新
- **RugCheck**：mint/freeze authority、top holders（排除池子 vault 後計算）、
  LP locked %、風險分數（>30 直接擋）
- **Solana RPC**：獨立驗證 mint/freeze authority，與 RugCheck 不一致就擋

**Fail-closed 原則**：任何必要風控資料缺失、API 失敗或驗證逾時，
代幣直接 BLOCKED，絕不把「未知」當安全。

狀態持久化在 `output/live_state.json`，日誌 `output/live_journal.csv`，
儀表板 `output/live_dashboard.html`。Whale 訊號目前是買賣筆數推估的
net buy pressure，不是真實大戶錢包追蹤。

## GitHub Actions 版與選幣模式

部署到 GitHub 後，Actions 每 5 分鐘跑 `engine.py`，原版（Whale 上限 +20）與對照版（+10）
兩個獨立帳戶看同一份候選名單，狀態寫回 `data/state.json`，Pages 網頁（`index.html`）讀取顯示。
部署步驟見 `DEPLOY_GITHUB.md`；本機執行雙擊「點我啟動-Windows.bat」或「點我啟動-Mac.command」。

選幣由 `data/settings.json` 決定，預設 AI 自選（`mode: auto`，掃描 SOL / ETH 鏈代幣）。
改成 `mode: manual` 後只跑 watchlist 裡的幣，可混放主流幣本身（代號如 BTC、LTC，
獨立參數：門檻 35 分、停損 -4%、止盈 +6% / +12%、移動停利 3%、只做多）、
SOL 鏈代幣（mint）與 ETH 鏈代幣（contract）；手選仍要過安全檢查與門檻，不保證進場。
現成範例在 `settings-presets/`（BTC+LTC、AI 自選），上傳覆蓋 `data/settings.json` 即可切換；
Pages 網頁改的設定也要下載 `settings.json` 再上傳覆蓋，網頁本身不能寫回 repo。

## 重要限制

1. **Demo 是合成市場**，含人造的 pump/dump/rug，只用來驗證流程與風控，
   結果不代表真實市場，更不是收益保證。
2. **即時模擬成交是估算**：用池子價格加滑點/手續費模型，未包含真實
   MEV、優先費、交易失敗與極端行情賣不掉的情況。
3. 實盤前至少要：真實資料模擬數週、驗證滑點與賣不掉的情況、
   專用小額錢包、一鍵熔斷。

## 下一步（建議順序）

1. 定時自動運行即時模擬盤，累積數週真實訊號與結果
2. 真實大戶錢包追蹤（Helius 等）取代買賣筆數推估
3. 參數回測與敏感度分析（避免過擬合）
4. AI 日誌復盤：總結失敗原因、提出參數建議（不直接下單）
5. 小額實盤 + 熔斷
