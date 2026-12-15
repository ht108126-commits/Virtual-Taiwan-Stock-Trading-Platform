# Virtual-Taiwan-Stock-Trading-Platform

台股虛擬交易平台（Flask + Firebase Firestore / Auth + yfinance + TradingView Lightweight Charts）。

## 快速啟動

```bash
pip install -r requirements.txt
python app.py
```

1. 複製 `.env.example` 為 `.env` 並填入相關設定（如 `FIREBASE_WEB_API_KEY`）。
2. 若要連線至 Google Cloud Firestore，請將 Firebase Service Account 金鑰命名為 `serviceAccountKey.json` 放置於專案根目錄（未提供時會自動啟用本地模擬模式）。
3. 啟動後開啟瀏覽器前往 `http://127.0.0.1:5000`。
