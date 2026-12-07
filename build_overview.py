#!/usr/bin/env python3
"""
build_overview.py — tiny daily overview for management.

Produces overview.json with TODAY's:
  - inbound calls
  - instructs (= the report's deduped Hire & Repair claims)
  - total cost (today's Google Ads spend)
  - cost per instruct
…plus a per-section "last updated" timestamp, so managers can see how fresh
each number is (Connex builds on our schedule; Google Ads only refreshes hourly).

It pulls from the SAME Connex API and the SAME spend CSV as the main report, and
applies the SAME correction/dedup rules, so the figures reconcile with the report.

Publish overview.json to GitHub (like data.json); the page reads it from there.

  python build_overview.py            # today (UK)
  python build_overview.py --day 2026-07-22
"""
import argparse, json, os, re, sys, time, urllib.request, urllib.parse, urllib.error
from datetime import datetime, timezone, timedelta
try:
    from zoneinfo import ZoneInfo
except ImportError:
    sys.exit("Python 3.9+ needed (zoneinfo).")

UK = ZoneInfo("Europe/London")

# ===================== CONFIG (keep in step with build_report_api.py) =====================
CAMPAIGN_ID   = "5bf2bf42-222f-40e5-95d5-82ada3807ffb"     # UK Accident Management
PAGE_SIZE     = 100
MAX_PAGES     = 600
CACHE_FILE    = "customer_phone_cache.json"                 # shared with the report

SPEND_CSV_URL = ("https://docs.google.com/spreadsheets/d/e/2PACX-1vSEIOq_0n-xt5ownb0"
                 "G6rkMtcmeprrypsboXZ51HIwLnC8ml1qfkds5AMH6idkojgi1_nTHL-tmIkoD/pub"
                 "?gid=0&single=true&output=csv")

SALE_HIRE            = "Hire & Repair - UK"
SALE_TRANSFER        = "Transferred - UK"
SALE_TRANSFER_NUMBERS = {"447438475625", "447436471637"}
SALE_EXCLUDE_NUMBERS  = {"447423588163", "447340003433", "447827418179", "447415162223"}
SALE_EXCLUDE_DATED   = { "2026-12-01": {"447565082049"} }   # H&R sent in error on that date only; future days/occurrences count
ABANDON_ID    = "100aeb42-7c9a-443c-8aa9-d850f14fd1d1"   # "Inbound Abandon" (not in /selectable)
# in-shift windows for the dropped-call rate. Date-versioned via build_report_api.SHIFTS
# so each day uses the pattern in force then (history unaffected by later changes).
import build_report_api as _bra
def _dow(ds):
    y,m,d = map(int, ds.split("-")); return (datetime(y,m,d).weekday()+1)%7
def _open_window(ds):
    if ds in _bra.OPEN_OVERRIDES: return _bra.OPEN_OVERRIDES[ds]
    pick=None
    for sh in _bra.SHIFTS:
        if sh["from"] <= ds: pick=sh
    return pick["hours"][_dow(ds)] if pick else None
def on_shift(ds, hour):
    w=_open_window(ds); return bool(w) and w[0] <= hour < w[1]
FORCE_HR              = {"447432154233"}
DEDUP_EXEMPT          = {"447508635441"}
AGENT_REASSIGN        = {"447727606730": "James Bridgwood"}
# =========================================================================================


def env(n):
    v = os.environ.get(n)
    if not v: sys.exit(f"Missing env var {n}")
    return v

def get_token(E, cid, sec):
    body = urllib.parse.urlencode({"grant_type": "client_credentials",
        "client_id": cid, "client_secret": sec}).encode()
    req = urllib.request.Request(E + "/oauth2/token", data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)["access_token"]

def make_headers(tok, cxm):
    ct = cxm.strip(); xa = ct if ct.lower().startswith("basic ") else "Basic " + ct
    return {"Authorization": "Bearer " + tok, "X-Authorization": xa, "X-Timezone": "Europe/London"}

def api_get(E, H, path, params=None):
    url = E + path + ("?" + urllib.parse.urlencode(params) if params else "")
    last = None
    for attempt in range(4):                       # retry transient Connex drops within the cycle
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=H), timeout=90) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if 400 <= e.code < 500: raise          # client error will not fix on retry
            last = e
        except Exception as e:
            last = e                               # reset / timeout / DNS blip -> retry
        if attempt < 3: time.sleep(3 * (attempt + 1))
    raise last

def paged(E, H, path, base):
    page = 1
    while page <= MAX_PAGES:
        p = dict(base); p["page[number]"] = str(page); p["page[size]"] = str(PAGE_SIZE)
        j = api_get(E, H, path, p)
        data = j.get("data") or []
        for d in data: yield d
        last = (j.get("meta") or {}).get("page", {}).get("last-page", page)
        if page >= last or not data: break
        page += 1

def parse_uk(ts):
    if not ts: return None
    try:
        s = ts.replace("Z", "+00:00")
        m = re.search(r"([+-]\d{2})$", s)
        if m: s = s + ":00"
        return datetime.fromisoformat(s).astimezone(UK)
    except Exception:
        return None

def norm_phone(s):
    return re.sub(r"\D", "", s or "")

def outcome_map(E, H):
    j = api_get(E, H, f"/campaign/{CAMPAIGN_ID}/outcome/selectable")
    return {o["id"]: o.get("name", "") for o in (j.get("data") or [])}

def load_cache():
    try:
        with open(CACHE_FILE, encoding="utf-8") as f: return json.load(f)
    except Exception:
        return {}

def fetch_spend(url):
    """Return ({date: spend}, stamp) from the published CSV; ({}, None) on failure.
    Retries once, because the sheet occasionally drops the connection transiently."""
    text = None
    for attempt in range(2):
        try:
            with urllib.request.urlopen(url, timeout=60) as r:
                text = r.read().decode("utf-8-sig", "replace")
            break
        except Exception as e:
            if attempt == 0:
                time.sleep(3)          # transient blip — wait and retry once
                continue
            print(f"  (spend fetch failed: {e})")
            return {}, None            # NOTE: two values, matching the success path
    out = {}
    stamp = None
    stamp_col = None
    rows = [[p.strip() for p in line.split(",")] for line in text.splitlines()]
    for parts in rows:
        # Layout A: a "spend_updated" label with the time in the NEXT cell, same row.
        for i, cell in enumerate(parts):
            if cell.lower() == "spend_updated":
                if i + 1 < len(parts) and parts[i + 1]:
                    stamp = parts[i + 1]        # value sits beside the label
                stamp_col = i                    # or it's a header for this column
        if len(parts) < 2:
            continue
        d, raw = parts[0], parts[1]
        if not re.match(r"\d{4}-\d{2}-\d{2}", d):
            continue
        try:
            out[d] = round(float(re.sub(r"[£,\s]", "", raw)), 2)
        except Exception:
            pass
    # Layout B: "spend_updated" was a header column — grab the first non-empty value
    # in that column from the data rows.
    if stamp is None and stamp_col is not None:
        for parts in rows:
            if len(parts) > stamp_col:
                v = parts[stamp_col]
                if v and v.lower() != "spend_updated" and re.search(r"\d{4}-\d{2}-\d{2}T", v):
                    stamp = v
                    break
    # Layout C (last resort): any ISO timestamp anywhere in the sheet.
    if stamp is None:
        for parts in rows:
            for cell in parts:
                if re.match(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", cell):
                    stamp = cell
                    break
            if stamp:
                break
    return out, stamp


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", help="YYYY-MM-DD (default: today UK)")
    ap.add_argument("--history-days", type=int, default=60,
                    help="how many days of history to include for the date picker (default 60)")
    ap.add_argument("--out", default="overview.json")
    ap.add_argument("--debug", action="store_true",
                    help="print scan diagnostics (how many records seen, date spread)")
    args = ap.parse_args()

    now_uk = datetime.now(UK)
    day = datetime.strptime(args.day, "%Y-%m-%d").date() if args.day else now_uk.date()
    day_str = day.isoformat()

    E = env("CXM_ENDPOINT").rstrip("/")
    H = make_headers(get_token(E, env("CXM_CLIENT_ID"), env("CXM_SECRET")), env("CXM_TOKEN"))
    outcomes = outcome_map(E, H)
    cache = load_cache()

    # ---- pull interactions across the history window ----
    # The API has no start_time range filter and the feed isn't reliably newest-first,
    # so we scan pages, keep records within [win_from, day], and bucket per day.
    HISTORY_DAYS = max(1, args.history_days)
    win_from = day - timedelta(days=HISTORY_DAYS - 1)
    win_from_s = win_from.isoformat()

    recs = []
    seen = 0
    older = 0
    date_counts = {}
    for it in paged(E, H, "/interaction", {"filter[campaign_id]": CAMPAIGN_ID, "sort": "-start_time"}):
        dt = parse_uk(it.get("start_time"))
        if dt is None:
            continue
        seen += 1
        d = dt.date()
        if args.debug:
            dk = d.isoformat()
            date_counts[dk] = date_counts.get(dk, 0) + 1
        if d < win_from:
            older += 1
            if older >= 500:               # well past the window -> done
                break
            continue
        if d > day:
            continue
        outcome = outcomes.get(it.get("outcome_id"), "")
        tels = cache.get(it.get("customer_id"), [])
        ph = next((t for t in tels if t), "")
        recs.append({
            "date": d.isoformat(),
            "ms": dt.timestamp(),
            "hour": dt.hour, "wd": dt.weekday(),
            "aband": 1 if it.get("outcome_id") == ABANDON_ID else 0,
            "inbound": 1 if it.get("direction") == "inbound" else 0,
            "outcome": outcome,
            "ph": ph,
            "match": next((t for t in tels if t in SALE_TRANSFER_NUMBERS), None),
            "excl": any(t in SALE_EXCLUDE_NUMBERS for t in tels) or any(t in SALE_EXCLUDE_DATED.get(d.isoformat(), ()) for t in tels),
            "sale": 0, "hrdup": 0,
        })

    # ---- apply the SAME instruct logic as the report ----
    # force-HR
    for x in recs:
        if x["ph"] in FORCE_HR and x["outcome"] != "No Answer - UK":
            x["outcome"] = SALE_HIRE
    # H&R sales
    for x in recs:
        if x["outcome"] == SALE_HIRE and not x["excl"]:
            x["sale"] = 1
    # transferred sales (matched numbers)
    for x in recs:
        if x["outcome"] == SALE_TRANSFER and x["match"]:
            x["sale"] = 1
    # dedup same-day H&R by phone (keep earliest) -- keyed per DAY so each day stands alone
    hk = {}
    for x in recs:
        if x["sale"] == 1 and x["outcome"] == SALE_HIRE and x["ph"] and x["ph"] not in DEDUP_EXEMPT:
            hk.setdefault(x["date"] + "|" + x["ph"], []).append(x)
    for lst in hk.values():
        lst.sort(key=lambda a: a["ms"])
        for x in lst[1:]: x["hrdup"] = 1

    # ---- spend ----
    spend_map, spend_stamp = fetch_spend(SPEND_CSV_URL)

    # ---- per-day aggregation (calls = inbound; instructs = deduped sales) ----
    days = {}
    for x in recs:
        b = days.setdefault(x["date"], {"calls": 0, "instructs": 0, "inbShift": 0, "dropShift": 0})
        if x["inbound"]:
            b["calls"] += 1
            if on_shift(x["date"], x["hour"]): b["inbShift"] += 1
        if x["aband"] and on_shift(x["date"], x["hour"]):
            b["dropShift"] += 1
        if x["sale"] == 1 and not x["hrdup"]:
            b["instructs"] += 1
    days.setdefault(day_str, {"calls": 0, "instructs": 0, "inbShift": 0, "dropShift": 0})   # today always present

    # ---- per-hour counts (calls + leads) for the "vs yesterday" tracker; last 8 days ----
    hcut = (day - timedelta(days=7)).isoformat()
    hourly = {}
    for x in recs:
        if x["date"] < hcut: continue
        hr = hourly.setdefault(x["date"], {"calls":[0]*24, "leads":[0]*24})
        if x["inbound"]: hr["calls"][x["hour"]] += 1
        if x["sale"] == 1 and not x["hrdup"]: hr["leads"][x["hour"]] += 1

    history = {}
    for d_s in sorted(days):
        c = days[d_s]["calls"]; ins = days[d_s]["instructs"]
        dsh = days[d_s]["dropShift"]; insh = days[d_s]["inbShift"]
        sp = round(spend_map.get(d_s, 0.0), 2)
        history[d_s] = {"calls": c, "instructs": ins, "spend": sp,
                        "cpi": round(sp / ins, 2) if ins else None,
                        "dropped": dsh, "droppedPct": (round(dsh / insh * 100, 2) if insh else None)}

    today_row = history[day_str]
    calls, instructs = today_row["calls"], today_row["instructs"]
    spend, cpi = today_row["spend"], today_row["cpi"]

    if args.debug:
        print(f"\n  [debug] scanned {seen} interactions total; window from {win_from_s}")
        active = len([d for d in history if history[d]["calls"] or history[d]["instructs"]])
        print(f"  [debug] days with data: {active} of {len(history)}")
        for dk, n in sorted(date_counts.items(), reverse=True)[:8]:
            mark = "  <-- today" if dk == day_str else ""
            print(f"           {dk}: {n}{mark}")
        print()

    now_iso = now_uk.replace(microsecond=0).isoformat()
    out = {
        "day": day_str,
        "calls": calls,
        "instructs": instructs,
        "dropped": today_row["dropped"],
        "droppedPct": today_row["droppedPct"],
        "spend": spend,
        "cpi": cpi,
        # history for the date picker: {date: {calls, instructs, spend, cpi}}
        "history": history,
        # per-hour calls+leads for the "vs yesterday" hourly tracker (last 8 days)
        "hourly": hourly,
        # per-section freshness. Connex reflects THIS build; spend reflects the CSV's latest date.
        "updated": {
            "connex": now_iso,               # calls + instructs are as fresh as this run
            "spend_asof": now_iso,           # when we last READ the sheet
            "spend_updated": spend_stamp,    # when the Ads script last WROTE it (if stamped)
            "spend_latest_day": (max(spend_map) if spend_map else None),
        },
        "built": now_iso,
    }
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2)

    print(f"{day_str}: calls {calls} · instructs {instructs} · "
          f"spend £{spend:,.2f} · CPI {('£%.2f' % cpi) if cpi else '—'}  "
          f"(+{len(history)} days of history)")
    print(f"  wrote {args.out}")


if __name__ == "__main__":
    main()
