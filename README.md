# BLR → PAT fare tracker (personal)

One-way, economy, INR. Watches every date from 14 to 31 Jan 2027 (edit `date_ranges` in config.json),
logs each fare to `data/price_history.csv`, and alerts you on Telegram AND email when the cheapest
fare for a date drops below the last recorded fare for that date. Each alert also shows the 3 cheapest
dates in your window, and a daily summary lists the 5 cheapest.

## Setup (about 20 minutes, once)
1. **Telegram**: @BotFather → `/newbot` → copy the token. Send any message to the bot.
   Chat id: open `https://api.telegram.org/bot<TOKEN>/getUpdates` and read `chat` → `id`.
2. **SerpApi**: free account at serpapi.com (250 searches/month) → copy the API key.
3. **Gmail app password** (for email): Google Account → Security → turn on 2-Step Verification →
   search "App passwords" → create one (16 characters). Use your Gmail address as sender.
4. **GitHub**: create a **private** repo, upload these files (keep `.github/workflows/track.yml`).
5. Repo → Settings → Secrets and variables → Actions → add secrets:
   `SERPAPI_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `EMAIL_USER`, `EMAIL_APP_PASSWORD`, `EMAIL_TO`
   (`EMAIL_TO` can be the same Gmail address; use commas for several recipients).
6. Actions tab → "Track BLR-PAT fares" → Run workflow. The first run records baselines for all dates;
   drop alerts start from the second check.

## Tuning
- `python tracker.py --estimate` projects searches/month (keep under ~240; free plan is 250).
- The cheapest `focus_top_n` dates are re-checked at the normal rate; the others `non_focus_multiplier`× less often.
- `min_drop_inr`: smallest drop that triggers an alert (1 = every drop). Raise it if alerts get noisy.
- `daily_digest`: set false to stop the daily summary.
- Email is optional: leave the EMAIL_* secrets unset and only Telegram is used (and vice versa).
