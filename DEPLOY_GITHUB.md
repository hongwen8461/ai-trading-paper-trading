# 部署到 GitHub（Actions 每 5 分鐘自動更新版）

1. 在 GitHub 建立新的 repository（例如 `ai-trading-paper-trading`），不要勾選自動建立 README。
   注意：排程（schedule）只在**預設分支**上運作，公開 repo 的 Actions 免費額度較寬裕。
2. 解壓縮 zip，把 `ai-trading-paper-trading` 資料夾**裡面的檔案**上傳到 repo 根目錄
   （網頁版：Add file → Upload files，拖入全部檔案與資料夾，包含 `.github` 與 `data`；
   若網頁上傳看不到 `.github` 資料夾，改用 git push 上傳）。
3. 開啟 GitHub Pages：repo → Settings → Pages → Source 選「Deploy from a branch」
   → Branch 選 `main`、資料夾選 `/ (root)` → Save。
   網址會是 `https://<你的帳號>.github.io/<repo名稱>/`。
4. 確認 Actions 寫入權限：repo → Settings → Actions → General →
   Workflow permissions 選「Read and write permissions」→ Save。
   （workflow 檔案裡已宣告 `permissions: contents: write`，這步是保險。）
5. 到 Actions 分頁 → 「Paper Trading (every 5 minutes)」→ Run workflow，先手動跑一輪確認成功。
   之後每 5 分鐘自動跑：掃描 → 安全檢查 → 雙帳戶模擬進出場 → 把 `data/state.json` commit 回 repo，
   Pages 網頁讀最新 state.json 顯示，約每分鐘自動重新抓取。

## 選幣模式（AI 自選 / 我選幣）

`data/settings.json` 是 Actions 每輪開始前先看的「指令單」，預設是 AI 自選：

```json
{ "mode": "auto", "watchlist": [] }
```

- **AI 自選（auto）**：自動掃描 SOL / ETH 鏈熱門與新代幣。期末報告 PPT 的數據就是這種模式。
- **我選幣（manual）**：只跑 watchlist 裡的幣。可以混著放主流幣本身（填代號，如 BTC、LTC）、
  SOL 鏈代幣（貼 mint）、ETH 鏈代幣（貼 contract）。手選的幣仍要過安全檢查與進場門檻
  （鏈上代幣 55 分、主流幣 35 分），不保證進場。

GitHub Pages 網頁只能看、不能把設定寫回 repo，所以在網頁上改完選幣後，要按「下載 settings.json」，
再上傳覆蓋 repo 的 `data/settings.json`（Add file → Upload files → Commit changes），
Actions 下一輪（5 分鐘內）就會照新設定跑。也可以在 Actions 分頁 Run workflow 時填
`mode=manual`、`tokens=COIN:BTC,COIN:LTC`，但那只跑那一輪，之後的排程仍照 `data/settings.json`。

不想自己編輯 JSON 的話，`settings-presets/` 裡有現成的範例：
`settings-presets/BTC-LTC/settings.json`（只跑 BTC + LTC）和
`settings-presets/AI-auto/settings.json`（切回 AI 自選）。把選好的那個 `settings.json`
上傳覆蓋 `data/settings.json` 即可，檔名不要改。

本機執行時沒有這個限制：雙擊「點我啟動」開啟後，網頁上按「儲存設定」就直接寫回
`data/settings.json` 並立即生效。

## 注意事項

- GitHub 排程可能延遲幾分鐘、高負載時甚至跳過，屬正常現象；出場檢查也是每 5 分鐘一次，
  沒有每 1 分鐘監控，停損可能穿價（這點報告裡要誠實講）。
- 兩個帳戶（原版 Whale +20／對照版 +10）從各 $1,000 重新起跑、看同一份候選名單，
  是獨立帳戶，不會和 Muse 上運行的模擬盤數字同步。
- 公開 repo 若 60 天沒有活動，GitHub 會自動停用排程，到 Actions 分頁重新啟用即可。
- 純模擬：不接錢包、無私鑰、不下真單；不需要任何 API key 或 Secrets。
