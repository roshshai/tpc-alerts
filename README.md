# TPC signal alerts → Telegram

Checks gold, silver, Bitcoin, Nifty 50 and Sensex every 5 minutes on the 5m, 15m and 1H
timeframes, using the TPC (Trend-Pullback Confluence) rules, and sends a Telegram message for every
new **BUY/SELL signal**, **TP1 hit** and **exit**. Runs free on GitHub Actions, so your PC can stay off.

| Timeframe | Mode | Trend checked on |
|---|---|---|
| 5m | Active | 1H |
| 15m | Intraday | 1H |
| 1H | Standard | Daily |

> Educational tool only, not financial advice. The backtest found no reliable edge in these rules.
> Use the alerts for paper trading and check `signals_log.csv` before risking money.

## One-time setup (about 15 minutes)

### 1. Create your Telegram bot
1. In Telegram, open **@BotFather**, send `/newbot`, pick a name and a username ending in `bot`.
2. BotFather replies with a **bot token** (looks like `123456789:ABC...`). Keep it private: it works like a password.
3. Open your new bot and press **Start** (the bot can only message you after this).
4. Open **@userinfobot** and press **Start**. It replies with your **Id** (a number). That is your chat ID.

### 2. Create the GitHub repository
1. Sign up at github.com with a **personal** email.
2. Click **+ → New repository**, name it `tpc-alerts`, choose **Public**, tick **Add a README**, click **Create**.
   (Public repositories get unlimited free Actions minutes. Your token stays private in Secrets.)
3. Click **Add file → Upload files** and upload `tpc_alerts.py`, `requirements.txt` and this `README.md`. Commit.
4. Click **Add file → Create new file**, type the name `.github/workflows/tpc-alerts.yml`,
   paste the contents of that file, and commit.

### 3. Add your two secrets
Repository **Settings → Secrets and variables → Actions → New repository secret**:
- `TELEGRAM_TOKEN` = the bot token from BotFather
- `TELEGRAM_CHAT_ID` = your Id from @userinfobot

### 4. Test it
**Actions** tab → if asked, click **I understand… enable workflows** → **TPC alerts → Run workflow**.
Within about a minute you should get "TPC alerts started" in Telegram, followed by a daily check-in after 09:00 IST.
From then on it runs on its own every 5 minutes.

## Options
- **Fewer timeframes:** Settings → Secrets and variables → Actions → **Variables** tab → new variable
  `TIMEFRAMES` = e.g. `15m,1h`.
- **Fewer assets / other settings:** edit `ASSETS`, `TIMEFRAMES` or `MODES` at the top of `tpc_alerts.py`.
- **Pause:** Actions → TPC alerts → **⋯ → Disable workflow**.

## Good to know
- **Delay:** alerts can arrive 5–20 minutes after the candle closes (Yahoo data delay + GitHub's
  scheduler running late). That is significant on 5m, minor on 1H.
- **Gold and silver use COMEX futures** (`GC=F`, `SI=F`), the free data Yahoo offers. Futures trade a few
  dollars above spot XAUUSD/XAGUSD, so levels will differ slightly from your TradingView chart.
- **Only new events are sent.** The first run just records the current time; old history is not replayed.
  Events older than about 3 candles (for example after an outage) are skipped, not sent.
- **Daily check-in message** after 09:00 IST confirms it is running and lists open positions.
  If it stops arriving, check the Actions tab for errors.
- GitHub pauses scheduled workflows in repositories with no activity for 60 days. The daily state
  update counts as activity, so this should not happen while alerts are running.
