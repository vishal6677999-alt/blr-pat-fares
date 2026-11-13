#!/usr/bin/env python3
"""Personal BLR -> PAT one-way economy fare tracker (INR) with Telegram price-drop alerts.

Data source : SerpApi Google Flights (free plan: 250 searches/month)
Storage     : data/price_history.csv (append-only) + data/state.json
Runs on     : GitHub Actions cron (see .github/workflows/track.yml). Standard library only.

Alerts      : Telegram + email (Gmail app password), both optional but at least one required

Usage:
  python tracker.py                  normal run (checks whatever is due)
  python tracker.py --force          check all watched dates now (ignores intervals)
  python tracker.py --estimate       project monthly search usage for current config
  python tracker.py --test-notify    send a test message to Telegram and email
  python tracker.py --chat-id        print your Telegram chat id (message your bot first)
"""
import csv
import html
import json
import os
import re
import smtplib
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).parent
DATA = ROOT / "data"
STATE_FILE = DATA / "state.json"
HISTORY_FILE = DATA / "price_history.csv"
IST = ZoneInfo("Asia/Kolkata")
SLACK = timedelta(minutes=30)  # cron drift tolerance
HISTORY_COLS = ["checked_at_ist", "travel_date", "cheapest_inr", "airline", "flight_numbers",
                "depart", "arrive", "stops", "duration_min", "layovers", "options_seen", "google_price_level"]


class FareError(Exception):
    pass


class QuotaError(FareError):
    pass


# ---------- helpers ----------
def log(msg):
    print(f"[{datetime.now(IST):%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def inr(n):
    s = str(abs(int(n)))
    if len(s) > 3:
        head, tail, parts = s[:-3], s[-3:], []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        s = ",".join(parts + [tail])
    return "₹" + s


def http_json(url, payload=None, timeout=60):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers={
        "Content-Type": "application/json", "User-Agent": "personal-fare-tracker/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")[:300]
        try:
            body = json.loads(body).get("error", body)
        except Exception:
            pass
        if e.code == 429:
            raise QuotaError(f"HTTP 429: {body}")
        raise FareError(f"HTTP {e.code}: {body}")
    except (urllib.error.URLError, TimeoutError) as e:
        raise FareError(f"network error: {e}")


def load_config():
    cfg = json.loads((ROOT / "config.json").read_text())
    cfg["origin"], cfg["destination"] = cfg["origin"].upper(), cfg["destination"].upper()
    return cfg


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"dates": {}, "usage": {}}


def save_state(state):
    DATA.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2, sort_keys=True))


def append_history(row):
    DATA.mkdir(exist_ok=True)
    new = not HISTORY_FILE.exists()
    with HISTORY_FILE.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=HISTORY_COLS)
        if new:
            w.writeheader()
        w.writerow(row)


# ---------- scheduling ----------
def target_dates(cfg, today):
    out = set()
    for d in cfg.get("dates", []):
        out.add(datetime.strptime(d, "%Y-%m-%d").date())
    for r in cfg.get("date_ranges", []):
        a = datetime.strptime(r["from"], "%Y-%m-%d").date()
        b = datetime.strptime(r["to"], "%Y-%m-%d").date()
        while a <= b:
            out.add(a)
            a += timedelta(days=1)
    rw = cfg.get("rolling_window", {})
    if rw.get("enabled"):
        for n in range(rw["from_days"], rw["to_days"] + 1):
            out.add(today + timedelta(days=n))
    return sorted(d for d in out if d >= today)


def interval_hours(days_out, tiers):
    for t in sorted(tiers, key=lambda t: t["max_days_out"]):
        if days_out <= t["max_days_out"]:
            return t["every_hours"]
    return sorted(tiers, key=lambda t: t["max_days_out"])[-1]["every_hours"]


def is_due(rec, days_out, tiers, now, mult=1):
    last = rec.get("last_checked")
    if not last:
        return True
    return now - datetime.fromisoformat(last) >= timedelta(hours=interval_hours(days_out, tiers) * mult) - SLACK


# ---------- fare search ----------
def search_fare(cfg, travel_date):
    key = os.environ.get("SERPAPI_KEY")
    if not key:
        raise FareError("SERPAPI_KEY is not set")
    params = {
        "engine": "google_flights", "departure_id": cfg["origin"], "arrival_id": cfg["destination"],
        "outbound_date": travel_date, "type": "2",        # 2 = one-way
        "travel_class": "1",                              # 1 = economy
        "adults": "1", "currency": "INR", "hl": "en", "gl": "in", "api_key": key,
    }
    if cfg.get("nonstop_only"):
        params["stops"] = "1"                             # 1 = non-stop only
    data = http_json("https://serpapi.com/search.json?" + urllib.parse.urlencode(params))
    err = data.get("error")
    if err:
        if "hasn't returned any results" in err or "no results" in err.lower():
            return data, None, 0
        if "run out of searches" in err.lower() or "plan" in err.lower() and "limit" in err.lower():
            raise QuotaError(err)
        raise FareError(err)
    opts = [o for o in (data.get("best_flights") or []) + (data.get("other_flights") or [])
            if isinstance(o.get("price"), (int, float)) and o.get("flights")]
    if cfg.get("nonstop_only"):                           # safety net: keep single-segment flights only
        opts = [o for o in opts if len(o["flights"]) == 1 and not o.get("layovers")]
    if not opts:
        return data, None, 0
    opts.sort(key=lambda o: (o["price"], o["flights"][0].get("departure_airport", {}).get("time", "")))
    o = opts[0]
    segs = o["flights"]
    fare = {
        "price": int(o["price"]),
        "airline": " + ".join(dict.fromkeys(s.get("airline", "?") for s in segs)),
        "flight_numbers": ", ".join(s.get("flight_number", "") for s in segs),
        "depart": segs[0].get("departure_airport", {}).get("time", ""),
        "arrive": segs[-1].get("arrival_airport", {}).get("time", ""),
        "stops": len(segs) - 1,
        "duration_min": o.get("total_duration", ""),
        "layovers": ", ".join((l.get("id") or l.get("name", "")) for l in (o.get("layovers") or [])),
        "price_level": (data.get("price_insights") or {}).get("price_level", ""),
    }
    return data, fare, len(opts)


def google_flights_link(cfg, data, travel_date):
    url = ((data or {}).get("search_metadata") or {}).get("google_flights_url")
    if url:
        return url
    q = f"Flights to {cfg['destination']} from {cfg['origin']} on {travel_date} one way economy"
    return "https://www.google.com/travel/flights?" + urllib.parse.urlencode(
        {"q": q, "curr": "INR", "hl": "en", "gl": "IN"})


# ---------- telegram ----------
def telegram(text, button_url=None):
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        raise FareError("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set")
    payload = {"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    if button_url:
        payload["reply_markup"] = {"inline_keyboard": [[{"text": "Open in Google Flights", "url": button_url}]]}
    res = http_json(f"https://api.telegram.org/bot{token}/sendMessage", payload)
    if not res.get("ok"):
        raise FareError(f"Telegram rejected message: {res}")


def email_send(subject, text, link=None, urgent=False):
    """Gmail SMTP. Returns False (silently) if email is not configured."""
    user, pw, to = (os.environ.get(k) for k in ("EMAIL_USER", "EMAIL_APP_PASSWORD", "EMAIL_TO"))
    if not (user and pw and to):
        return False
    plain = html.unescape(re.sub(r"<[^>]+>", "", text)) + (f"\n\nOpen in Google Flights: {link}" if link else "")
    body = text.replace("\n", "<br>") + (
        f'<br><br><a href="{html.escape(link)}">Open in Google Flights</a>' if link else "")
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, user, to
    if urgent:
        msg["Importance"], msg["X-Priority"] = "high", "1"
    msg.set_content(plain)
    msg.add_alternative(f"<div style='font-family:sans-serif;font-size:15px'>{body}</div>", subtype="html")
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=30) as srv:
            srv.login(user, pw.replace(" ", ""))
            srv.send_message(msg)
    except (smtplib.SMTPException, OSError) as e:
        raise FareError(f"email failed: {e}")
    return True


def notify_all(subject, text, link=None, urgent=False):
    """Send via Telegram and email. Returns (delivered_on_at_least_one_channel, error_list)."""
    ok, errs = False, []
    for name, fn in (("Telegram", lambda: telegram(text, link) or True),
                     ("Email", lambda: email_send(subject, text, link, urgent))):
        try:
            ok = bool(fn()) or ok
        except FareError as e:
            errs.append(f"{name}: {e}")
            log(f"{name} send failed: {e}")
    return ok, errs


def fmt_time(ts):
    try:
        return datetime.strptime(ts, "%Y-%m-%d %H:%M").strftime("%d %b, %H:%M")
    except Exception:
        return ts


def drop_message(cfg, travel_date, fare, prev, prior_low, board=None, budget_max=None):
    e = html.escape
    d = datetime.strptime(travel_date, "%Y-%m-%d").strftime("%a, %d %b %Y")
    p = fare["price"]
    in_budget = budget_max is not None and p <= budget_max
    head = "🚨 <b>BUDGET DEAL" if in_budget else "✈️ <b>Fare drop"
    lines = [f"{head}: {cfg['origin']} → {cfg['destination']}</b>",
             f"📅 {d} · one-way · economy" + (" · non-stop" if cfg.get("nonstop_only") else ""), ""]
    if prev is None:
        lines.append(f"💰 <b>{inr(p)}</b>  (first fare seen · within your ≤ {inr(budget_max)} budget)")
    else:
        drop = prev - p
        lines.append(f"💰 <b>{inr(p)}</b>  (was {inr(prev)} · −{inr(drop)}, −{drop / prev * 100:.1f}%)")
        if in_budget:
            lines.append(f"✅ Within your ≤ {inr(budget_max)} budget")
    if prior_low is not None and p < prior_low:
        lines.append("🏆 New lowest fare recorded for this date")
    elif prior_low is not None and p == prior_low:
        lines.append("🏆 Matches the lowest fare recorded for this date")
    elif prior_low:
        lines.append(f"Lowest recorded so far: {inr(prior_low)}")
    stops = "non-stop" if fare["stops"] == 0 else f"{fare['stops']} stop" + ("s" if fare["stops"] > 1 else "") + \
        (f" ({e(fare['layovers'])})" if fare["layovers"] else "")
    dur = fare["duration_min"]
    dur_txt = f" · {dur // 60}h {dur % 60}m" if isinstance(dur, int) else ""
    lines += ["", f"🛫 {e(fare['airline'])} {e(fare['flight_numbers'])}",
              f"{fmt_time(fare['depart'])} → {fmt_time(fare['arrive'])}{dur_txt}", stops]
    if fare["price_level"]:
        lines.append(f"Google rates this fare: {e(fare['price_level'])}")
    if board and len(board) > 1:
        lines += ["", "📊 Cheapest dates in your window now:"] + best_dates_lines(board, 3)
    return "\n".join(lines)


# ---------- flexible-date helpers ----------
def price_board(state, targets):
    out = {}
    for t in targets:
        p = state["dates"].get(t.isoformat(), {}).get("last_price")
        if p is not None:
            out[t.isoformat()] = p
    return out


def best_dates_lines(board, n=3):
    items = sorted(board.items(), key=lambda kv: (kv[1], kv[0]))[:n]
    return [f"{datetime.strptime(d, '%Y-%m-%d').strftime('%a %d %b')}: {inr(p)}" for d, p in items]


def multiplier(ds, board, cfg):
    """Cheapest N dates are checked at the normal rate; the rest less often (saves search budget)."""
    n, mult = cfg.get("focus_top_n", 0), cfg.get("non_focus_multiplier", 1)
    if not n or mult <= 1 or len(board) <= n or ds not in board:
        return 1
    return 1 if ds in sorted(board, key=lambda d: (board[d], d))[:n] else mult


def maybe_digest(cfg, state, targets, now):
    if not cfg.get("daily_digest") or now.hour < 8 or state.get("digest_date") == now.date().isoformat():
        return
    board = price_board(state, targets)
    if len(board) < 1:
        return
    month = now.strftime("%Y-%m")
    text = ("📊 <b>BLR → PAT daily fare summary</b>\nCheapest dates now (one-way, economy" + (", non-stop" if cfg.get("nonstop_only") else "") + "):\n"
            + "\n".join(best_dates_lines(board, 5))
            + f"\n\nTracking {len(targets)} dates · {state['usage'].get(month, 0)}/{cfg['monthly_search_limit']} "
              "searches used this month")
    missing = [t for t in targets if t.isoformat() not in board]
    if missing and cfg.get("nonstop_only"):
        text += "\nNo non-stop fare found for: " + ", ".join(t.strftime("%d %b") for t in missing)
    cheapest = min(board, key=lambda d: (board[d], d))
    ok, _ = notify_all("BLR→PAT daily fare summary", text, google_flights_link(cfg, None, cheapest))
    if ok:
        state["digest_date"] = now.date().isoformat()


# ---------- main run ----------
def run(force=False):
    cfg, state = load_config(), load_state()
    now = datetime.now(IST)
    month = now.strftime("%Y-%m")
    used = state["usage"].get(month, 0)
    limit = cfg["monthly_search_limit"]
    tiers = cfg["check_interval_tiers"]
    errors, checked, alerts = [], 0, 0

    targets = target_dates(cfg, now.date())
    if not targets:
        log("No upcoming watched dates. Update config.json.")
        return
    sig = f"nonstop={bool(cfg.get('nonstop_only'))}"
    if state.get("filter_sig") != sig:        # search filters changed: old prices aren't comparable
        if state["dates"]:
            for r in state["dates"].values():
                r.clear()
            log("Search filters changed: price baselines reset.")
        state["filter_sig"] = sig
    for td in targets:
        ds = td.isoformat()
        rec = state["dates"].setdefault(ds, {})
        mult = multiplier(ds, price_board(state, targets), cfg)
        if not force and not is_due(rec, (td - now.date()).days, tiers, now, mult):
            continue
        if used >= limit:
            log(f"Monthly search budget reached ({used}/{limit}); skipping remaining dates.")
            if state.get("budget_alert_month") != month:
                ok, _ = notify_all("Fare tracker paused", f"⚠️ Fare tracker paused: used {used}/{limit} searches "
                                   "this month. Resumes next month, or trim dates in config.json.")
                if ok:
                    state["budget_alert_month"] = month
            break
        try:
            data, fare, n_opts = search_fare(cfg, ds)
        except QuotaError as e:
            errors.append(f"Search quota: {e}")
            break
        except FareError as e:
            errors.append(f"{ds}: {e}")
            log(f"{ds}: search failed: {e}")
            continue
        used += 1
        checked += 1
        state["usage"][month] = used
        rec["last_checked"] = now.isoformat(timespec="seconds")
        if not fare:
            log(f"{ds}: no economy fares returned (sold out / not yet on sale).")
            save_state(state)
            continue

        append_history({
            "checked_at_ist": now.strftime("%Y-%m-%d %H:%M"), "travel_date": ds, "cheapest_inr": fare["price"],
            "airline": fare["airline"], "flight_numbers": fare["flight_numbers"], "depart": fare["depart"],
            "arrive": fare["arrive"], "stops": fare["stops"], "duration_min": fare["duration_min"],
            "layovers": fare["layovers"], "options_seen": n_opts, "google_price_level": fare["price_level"]})

        prev, prior_low = rec.get("last_price"), rec.get("min_price")
        notified_ok = True
        bcfg = cfg.get("budget") or {}
        bmax = bcfg.get("max_inr") if bcfg.get("enabled") else None
        in_budget = bmax is not None and fare["price"] <= bmax
        is_drop = prev is not None and fare["price"] <= prev - cfg["min_drop_inr"]
        if is_drop or (prev is None and in_budget):
            board = price_board(state, targets)
            board[ds] = fare["price"]
            text = drop_message(cfg, ds, fare, prev, prior_low, board, bmax if in_budget else None)
            dtxt = datetime.strptime(ds, "%Y-%m-%d").strftime("%d %b")
            kind = " non-stop" if cfg.get("nonstop_only") else ""
            if in_budget:
                subject = f"🚨 BUDGET DEAL BLR→PAT {dtxt}{kind}: {inr(fare['price'])}"
            else:
                subject = f"Fare drop BLR→PAT {dtxt}{kind}: {inr(fare['price'])} (was {inr(prev)})"
            notified_ok, errs = notify_all(subject, text, google_flights_link(cfg, data, ds), urgent=in_budget)
            if notified_ok:
                alerts += 1
                log(f"{ds}: ALERT {prev} -> {fare['price']} (sent{', BUDGET DEAL' if in_budget else ''})")
            else:
                errors.extend(errs)
                log(f"{ds}: drop detected but no channel delivered it")
        else:
            log(f"{ds}: {fare['price']} (prev {prev})")
        if notified_ok:  # if the alert failed everywhere, keep old baseline so it retries next run
            rec["last_price"] = fare["price"]
            if prior_low is None or fare["price"] < prior_low:
                rec["min_price"], rec["min_price_at"] = fare["price"], now.isoformat(timespec="seconds")
        save_state(state)

    if errors and checked == 0:  # tracker is effectively down: tell the user, at most once a day
        last = state.get("last_error_alert")
        if not last or now - datetime.fromisoformat(last) > timedelta(hours=24):
            ok, _ = notify_all("Fare tracker problem",
                               "⚠️ Fare tracker problem:\n" + html.escape("\n".join(errors[:3])))
            if ok:
                state["last_error_alert"] = now.isoformat(timespec="seconds")
    maybe_digest(cfg, state, targets, now)
    save_state(state)
    log(f"Done. checked={checked} alerts={alerts} errors={len(errors)} usage={used}/{limit}")
    if errors and checked == 0:
        sys.exit(1)


def estimate():
    cfg, now = load_config(), datetime.now(IST)
    targets = target_dates(cfg, now.date())
    base = 0.0
    for td in targets:
        h = interval_hours((td - now.date()).days, cfg["check_interval_tiers"])
        base += 720 / h
        print(f"{td}  every {h:>3}h  ≈ {720 / h:5.1f} searches/month (if it is among the cheapest)")
    n, mult = cfg.get("focus_top_n", 0), cfg.get("non_focus_multiplier", 1)
    N = max(len(targets), 1)
    focused = base * (min(n, N) + (N - min(n, N)) / max(mult, 1)) / N if n and mult > 1 else base
    print(f"\n{len(targets)} dates. Worst case ≈ {base:.0f}/month; with cheapest-{n} focus ≈ {focused:.0f}/month "
          f"(cap {cfg['monthly_search_limit']}, free plan 250).")
    print("Intervals shorten as departure nears, so usage rises in the weeks before travel.")


def chat_id():
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        sys.exit("Set TELEGRAM_BOT_TOKEN first.")
    res = http_json(f"https://api.telegram.org/bot{token}/getUpdates")
    seen = {m["message"]["chat"]["id"]: m["message"]["chat"].get("first_name", "") for m in res.get("result", [])
            if "message" in m}
    print(seen or "No messages found. Send any message to your bot in Telegram, then retry.")


if __name__ == "__main__":
    a = sys.argv[1:]
    if "--estimate" in a:
        estimate()
    elif "--test-notify" in a or "--test-telegram" in a:
        ok, errs = notify_all("BLR→PAT tracker test", "✅ BLR → PAT fare tracker is connected.")
        print("Delivered." if ok else "NOT delivered.", errs or "")
    elif "--chat-id" in a:
        chat_id()
    else:
        run(force="--force" in a)
