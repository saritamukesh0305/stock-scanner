# ORB Bald Candle F&O Scanner + Pine Script Indicator (v2)

Automated GitHub Actions scanner jo **ORB Bald Candle Strategy** (15-min Opening Range -> 5-min confirmed close breakout) ko har **5 minute** me NSE F&O stocks par run karke **HTML Email + CSV** bhejta hai. Saath me TradingView / SAHI app compatible **Pine Script v6 `indicator()`** bhi included hai.

## Strategy Rules
1. **First 15 Min Candle (`09:15-09:30` IST):** Pehli teen closed 5-min candles (`09:15`, `09:20`, `09:25`) se High, Low, Open, Close calculate hota hai.
2. **Bald Candle Filter (`BALD_TOL = 2.0 pts`):**
   - **Bald Bull:** `Close > Open` aur `High - Close <= 2.0 pts` (Long only by default)
   - **Bald Bear:** `Close < Open` aur `Close - Low <= 2.0 pts` (Short only by default)
3. **Entry:** Confirmed 5-min candle close beyond the zone (`close > OR High` ya `close < OR Low`).
4. **Stop Loss (Closing Basis):**
   - Long: 5-min candle close `< entry_candle_low - 2.0 pts`
   - Short: 5-min candle close `> entry_candle_high + 2.0 pts`
5. **Targets:** `T1 = 1:1`, `T2 = 1:2`, `T3 = 1:3` (env vars se customizable).
6. **EOD Exit:** `15:15` IST par auto square-off (default ON).

## Folder Structure
```text
orb-bald-scanner/
├── orb_bald_scanner.py                  # Main Python scanner + emailer (DRY_RUN supported)
├── requirements.txt                     # Python dependencies
├── fno_symbols.txt                      # Optional custom F&O symbol override
├── .env.example                         # Local run config template
├── .gitignore
├── README.md
├── .github/
│   └── workflows/
│       └── orb_scanner.yml              # GitHub Actions 5-min scheduler
└── tradingview/
    └── orb_bald_candle.pine             # Latest Pine Script v6 indicator (SAHI / TradingView)
```

## GitHub Actions Setup
1. **Zip extract karein** aur saari files (hidden `.github/workflows/orb_scanner.yml` samet!) apne GitHub repository me push/upload karein.
2. **Gmail App Password banayein:**
   - Google Account -> **Security** -> **2-Step Verification** ON karein.
   - **App passwords** se 16-digit password generate karein (normal Gmail password SMTP login me kaam nahi karta).
3. **GitHub Secrets add karein:**
   - Repo -> **Settings** -> **Secrets and variables** -> **Actions** -> **New repository secret**
   - `SENDER_EMAIL`: jis Gmail ID se email jayega
   - `EMAIL_APP_PASSWORD`: upar wala 16-digit App Password
   - `RECEIVER_EMAIL`: jis email par list chahiye (multiple ke liye comma-separated)
4. **Full F&O List (Recommended):**
   - `fno_symbols.txt` abhi commented hai, isliye script NSE API / CSV se live list fetch karne ki koshish karegi.
   - Cloud IP block (`403`) hone par fallback starter list (40 liquid stocks) use hoti hai; guaranteed full scan ke liye `fno_symbols.txt` me current NSE F&O symbols (1 symbol per line, bina `.NS` / `-EQ` ke) paste kar dein.
5. **Manual Test Run:**
   - Repo -> **Actions** tab -> **ORB Bald Candle F&O Scanner** -> **Run workflow** (`force_run: true`).

## Local Dry-Run Test (Bina Email Secrets ke)
```bash
pip install -r requirements.txt
FORCE_RUN=true DRY_RUN=true python orb_bald_scanner.py
```
Ye latest trading day scan karke console summary, `orb_bald_YYYY-MM-DD.csv`, aur `orb_report_YYYY-MM-DD.html` locally save kar dega.

## Important Notes
- `v2` me per-stock `WATCH` dedup added hai (late-arriving `09:25` candles miss nahi hongi), `ALLOW_BOTH_DIRS=true` watchlist trigger text fix hua hai, aur `state.json` cache sirf tab save hota hai jab state change ho.
- GitHub Actions `*/5` cron schedule server load ke hisab se kuch minute delay ho sakta hai.
- Free Yahoo Finance (`.NS`) 5-min data live market me delayed ya incomplete ho sakta hai; live order lene se pehle broker chart par levels verify karein.
- Pine Script (`tradingview/orb_bald_candle.pine`) ko **5-minute chart** par lagayein (`indicator()` format me hai, isliye `"Custom strategies are not available"` error nahi aata).
