"""
OI Sector Stock Picker (NSE India)
==================================

Elimination flow (JSON tree: sector -> FnO stocks):

    1. Fetch live % change of every sector index  -> drop sectors with change <= 0
    2. Keep only FnO stocks inside the positive sectors
    3. For each stock, read the nearest-expiry option chain and find the strike
       with the highest PUT open interest (Max PUT OI)
    4. Score = Max PUT OI strike - CMP, printed in descending order
       (only stocks within ±DIFF_PCT_BAND %, flagged ✔ if Max CALL OI is far above CMP)
    5. Print the refined list
    6. Send the refined list to a Telegram channel (credentials in .env)

Libraries: jugaad-data (live indices, constituents, option chain), nsepython (FnO list),
           python-telegram-bot, python-dotenv

Usage:
    python oi_sector_picker.py            # run the picker
    python oi_sector_picker.py --refresh  # rebuild sector_fno_stocks.json first
"""

import asyncio
import html
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime
from pathlib import Path

from dotenv import load_dotenv
from jugaad_data.nse import NSELive
from nsepython import fnolist
from telegram import Bot
from telegram.constants import ParseMode

load_dotenv(Path(__file__).with_name(".env"))

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
# Sector name as shown in NSE's index feed -> name NSE's constituents API expects
SECTORS = {
    "NIFTY AUTO":               "NIFTY AUTO",
    "NIFTY BANK":               "NIFTY BANK",
    "NIFTY CEMENT":             "NIFTY CEMENT",
    "NIFTY CHEMICALS":          "NIFTY CHEMICALS",
    "NIFTY CONSUMER DURABLES":  "NIFTY CONSR DURBL",
    "NIFTY FINANCIAL SERVICES": "NIFTY FIN SERVICE",
    "NIFTY FMCG":               "NIFTY FMCG",
    "NIFTY HEALTHCARE INDEX":   "NIFTY HEALTHCARE",
    "NIFTY IT":                 "NIFTY IT",
    "NIFTY MEDIA":              "NIFTY MEDIA",
    "NIFTY METAL":              "NIFTY METAL",
    "NIFTY OIL & GAS":          "NIFTY OIL AND GAS",
    "NIFTY PHARMA":             "NIFTY PHARMA",
    "NIFTY PRIVATE BANK":       "NIFTY PVT BANK",
    "NIFTY PSU BANK":           "NIFTY PSU BANK",
    "NIFTY REALTY":             "NIFTY REALTY",
}

DATA_FILE = Path(__file__).with_name("sector_fno_stocks.json")
MAX_WORKERS = 4  # keep low: NSE throttles aggressive clients
DIFF_PCT_BAND = 1.0  # print only stocks with -1% <= DIFF % <= +1%
CALL_FAR_PCT = 5.0   # Max CALL OI strike >= 5% above CMP => resistance is "far away"

RETRIES = 4          # NSE intermittently blocks bursts; back off and retry

nse = NSELive()


def nse_call(fn, *args, retries: int = RETRIES):
    """Call an NSE endpoint, retrying with linear backoff on a blocked/bad response."""
    for attempt in range(1, retries + 1):
        try:
            return fn(*args)
        except Exception:
            if attempt == retries:
                raise
            time.sleep(2 * attempt)


# --------------------------------------------------------------------------- #
# Sector -> FnO stock tree (cached in JSON)
# --------------------------------------------------------------------------- #
def build_sector_tree() -> dict:
    """Fetch constituents of each sector and keep only FnO stocks."""
    fno = set(fnolist())
    tree = {}
    for sector, api_name in SECTORS.items():
        constituents = nse_call(nse.live_index, api_name).get("data", [])
        if not constituents:
            print(f"  ! {sector}: no constituents returned (check its API name)")
        # the first row is the index itself; FnO membership filters it out
        tree[sector] = sorted(r["symbol"] for r in constituents if r["symbol"] in fno)
        print(f"  {sector:<28} {len(tree[sector]):>3} FnO stocks")

    payload = {"updated": date.today().isoformat(), "sectors": tree}
    DATA_FILE.write_text(json.dumps(payload, indent=2))
    print(f"  Saved -> {DATA_FILE.name}\n")
    return tree


def load_sector_tree(refresh: bool = False) -> dict:
    if refresh or not DATA_FILE.exists():
        print("Building sector -> FnO stock tree ...")
        return build_sector_tree()
    return json.loads(DATA_FILE.read_text())["sectors"]


# --------------------------------------------------------------------------- #
# Step 1: positive sectors
# --------------------------------------------------------------------------- #
def get_sector_changes() -> dict:
    """Return {sector: % change} for the configured sectors."""
    rows = nse_call(nse.all_indices)["data"]
    return {r["index"]: r["percentChange"] for r in rows if r["index"] in SECTORS}


def positive_sectors(changes: dict) -> list:
    print("STEP 1 | Sector filter (> 0%)")
    kept = []
    for sector, pct in sorted(changes.items(), key=lambda x: x[1], reverse=True):
        ok = pct > 0
        print(f"  {'✔' if ok else '✘'} {sector:<28} {pct:>+6.2f}%")
        if ok:
            kept.append(sector)
    print()
    return kept


# --------------------------------------------------------------------------- #
# Step 2: FnO stocks of positive sectors
# --------------------------------------------------------------------------- #
def collect_stocks(tree: dict, sectors: list) -> dict:
    """Return {symbol: [sectors it belongs to]} (a stock may sit in many sectors)."""
    stocks = {}
    for sector in sectors:
        for symbol in tree.get(sector, []):
            stocks.setdefault(symbol, []).append(sector)
    print(f"STEP 2 | {len(stocks)} unique FnO stocks across {len(sectors)} positive sectors\n")
    return stocks


# --------------------------------------------------------------------------- #
# Step 3: Max PUT / CALL OI strikes vs CMP
# --------------------------------------------------------------------------- #
def max_oi_strike(rows: list, side: str) -> tuple:
    """Return (strike, OI) of the contract with the highest OI on one side (PE/CE)."""
    legs = [row[side] for row in rows if row.get(side)]
    top = max(legs, key=lambda leg: leg["openInterest"])
    return float(top["strikePrice"]), top["openInterest"]


def analyse_chain(symbol: str) -> dict:
    """Nearest-expiry option chain -> Max PUT OI and Max CALL OI strikes vs CMP."""
    records = nse_call(nse.equities_option_chain, symbol)["records"]
    cmp_ = float(records["underlyingValue"])

    put_strike, put_oi = max_oi_strike(records["data"], "PE")
    call_strike, _ = max_oi_strike(records["data"], "CE")
    call_dist_pct = round((call_strike - cmp_) / cmp_ * 100, 2)

    return {
        "symbol": symbol,
        "cmp": cmp_,
        "strike": put_strike,
        "put_oi": put_oi,
        "diff": round(put_strike - cmp_, 2),
        "diff_pct": round((put_strike - cmp_) / cmp_ * 100, 2),
        "call_strike": call_strike,
        "call_dist_pct": call_dist_pct,
        "desirable": call_dist_pct >= CALL_FAR_PCT,
        "expiry": records["expiryDates"][0],
    }


def scan_stocks(stocks: dict) -> list:
    print("STEP 3 | Reading option chains ...")
    results, failed = [], []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {pool.submit(analyse_chain, s): s for s in stocks}
        for fut in as_completed(futures):
            symbol = futures[fut]
            try:
                row = fut.result()
                row["sectors"] = stocks[symbol]
                results.append(row)
            except Exception as exc:  # one bad symbol shouldn't stop the run
                failed.append(f"{symbol} ({type(exc).__name__})")
    if failed:
        print(f"  Skipped {len(failed)}: {', '.join(failed)}")
    print()
    return results


# --------------------------------------------------------------------------- #
# Step 4 & 5: Output
# --------------------------------------------------------------------------- #
def sector_label(sectors: list) -> str:
    return ", ".join(s.replace("NIFTY ", "") for s in sectors)


def print_report(results: list) -> list:
    """Print the ±DIFF_PCT_BAND table and return the rows it printed."""
    total = len(results)
    results = [r for r in results if abs(r["diff_pct"]) <= DIFF_PCT_BAND]
    results.sort(key=lambda r: r["diff"], reverse=True)
    print(f"STEP 4 | DIFF % within ±{DIFF_PCT_BAND:g}%: {len(results)} of {total} stocks")
    print("         Ranked by (Max PUT OI strike - CMP), descending\n")
    header = (
        f"{'#':>3}  {'SYMBOL':<12}{'CMP':>10}{'PUT STRIKE':>12}{'PUT OI':>10}"
        f"{'DIFF':>10}{'DIFF %':>9}{'CALL STRIKE':>13}{'CALL DIST %':>13}"
        f"{'DESIRABLE':>11}  SECTOR(S)"
    )
    print(header)
    print("-" * len(header))
    for i, r in enumerate(results, 1):
        mark = "✔" if r["desirable"] else ""
        print(
            f"{i:>3}  {r['symbol']:<12}{r['cmp']:>10.2f}{r['strike']:>12.2f}"
            f"{r['put_oi']:>10,}{r['diff']:>10.2f}{r['diff_pct']:>8.2f}%"
            f"{r['call_strike']:>13.2f}{r['call_dist_pct']:>+12.2f}%"
            f"{mark:>11}  {sector_label(r['sectors'])}"
        )
    if results:
        print(f"\nExpiry used: nearest ({results[0]['expiry']})")
        print(f"DESIRABLE ✔ = Max CALL OI strike is at least {CALL_FAR_PCT:g}% above CMP")
    print()
    return results


def refined_table(results: list) -> str:
    """Compact table of the Step 4 stocks (same ranking), shared by console and Telegram."""
    header = f"{'SL NO':>5}  {'SYMBOL':<12}{'CMP':>10}  {'DESIRABLE':^11}  SECTOR"
    lines = [header, "-" * (len(header) + 16)]
    for i, r in enumerate(results, 1):
        mark = "✔" if r["desirable"] else ""
        lines.append(f"{i:>5}  {r['symbol']:<12}{r['cmp']:>10.2f}  {mark:^11}  {sector_label(r['sectors'])}")
    return "\n".join(lines)


def print_refined(results: list) -> None:
    print(f"STEP 5 | Refined list: {len(results)} stocks\n")
    print(refined_table(results) if results else "  No stock passed the filters.")
    print()


# --------------------------------------------------------------------------- #
# Step 6: Telegram
# --------------------------------------------------------------------------- #
async def _send(token: str, chat_id: str, text: str) -> None:
    async with Bot(token) as bot:
        await bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.HTML)


def send_to_telegram(results: list) -> None:
    """Post the refined list to the Telegram channel configured in .env."""
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHANNEL_ID")
    if not token or not chat_id:
        print("STEP 6 | Telegram skipped: set TELEGRAM_BOT_TOKEN and TELEGRAM_CHANNEL_ID in .env")
        return

    stamp = datetime.now().strftime("%d-%b-%Y %H:%M")
    if results:
        body = (
            f"Expiry: {results[0]['expiry']} | DIFF within ±{DIFF_PCT_BAND:g}%\n"
            f"✔ = Max CALL OI ≥ {CALL_FAR_PCT:g}% above CMP\n\n"
            f"<pre>{html.escape(refined_table(results))}</pre>"
        )
    else:
        body = "No stock passed the filters."
    text = f"<b>📊 OI Sector Picker\n{stamp}</b>\n\n{body}"

    try:
        asyncio.run(_send(token, chat_id, text))
        print("STEP 6 | Refined list sent to Telegram ✔")
    except Exception as exc:  # a Telegram failure shouldn't hide the console report
        print(f"STEP 6 | Telegram send failed: {type(exc).__name__}: {exc}")


# --------------------------------------------------------------------------- #
def main() -> None:
    tree = load_sector_tree(refresh="--refresh" in sys.argv)

    sectors = positive_sectors(get_sector_changes())
    if not sectors:
        print("No sector is positive right now. Nothing to pick.")
        return

    stocks = collect_stocks(tree, sectors)
    if not stocks:
        print("No FnO stocks in the positive sectors.")
        return

    refined = print_report(scan_stocks(stocks))
    print_refined(refined)
    send_to_telegram(refined)


if __name__ == "__main__":
    main()
