"""Daily Telegram digest for the shoe sold-tracker, next to the Vestiaire one.

Runs in the apply job, after the cycle's verdicts are folded into the state and
before the state is saved. Sends once a day, on the first cycle at or after
10:00 Europe/Rome; the guard is the DATE, not the hour, so a late or missed
cycle still reports instead of skipping the day. --force sends now.

Same bot and recipients as the Vestiaire digest (vintedwatch.notify.send).
The repository and its logs are public, so this prints counts only.

Time to sale comes from the listing id (ids are a site-wide upload clock):
sold_h_max = from upload to the check that found it sold, an upper bound, so
"entro 24 ore" below is a sure statement, never an optimistic one.
"""
from __future__ import annotations

import argparse
import html
import os
import statistics
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "scripts"))
import vinted_track as vt                       # noqa: E402  state load/save
from vintedwatch.notify import send             # noqa: E402

REPORT_HOUR = 10
TZ = "Europe/Rome"


def due(st: dict, now: float) -> bool:
    local = datetime.fromtimestamp(now, ZoneInfo(TZ))
    return local.hour >= REPORT_HOUR and st.get("daily_report_date") != local.date().isoformat()


def _e(v) -> str:
    return html.escape(str(v)) if v is not None else "—"


def _price(r: dict) -> float | None:
    try:
        return float(r.get("price"))
    except (TypeError, ValueError):
        return None


def _within(h: float) -> str:
    if h < 1.5:
        return "1 ora"
    return f"{round(h)} ore" if h < 48 else f"{h / 24:.1f} giorni"


def _link(iid: str, r: dict, n: int = 34) -> str:
    name = (r.get("slug") or "").replace("-", " ")[:n] or iid
    return f'<a href="https://www.vinted.it/items/{iid}">{_e(name)}</a>'


def sales_since(st: dict, since: float) -> list:
    return [(iid, r) for iid, r in st.get("sold", {}).items()
            if (r.get("sold_seen") or 0) > since]


def digest(st: dict, now: float) -> tuple[str, dict]:
    since = st.get("daily_report_at") or now - 86400
    hours = max(1, round((now - since) / 3600))
    sales = sales_since(st, since)
    cycles = sum(1 for ev in st.get("events", []) if (ev.get("at") or 0) > since)
    stats = {"hours": hours, "sales": len(sales), "cycles": cycles,
             "tracked": len(st.get("tracked", {}))}
    if not sales:
        return (f"👟 <b>Vinted scarpe</b> — nessuna vendita confermata nelle ultime {hours}h "
                f"({cycles} scansioni). Da controllare."), stats

    hmax = lambda r: r.get("sold_h_max") if r.get("sold_h_max") is not None else 1e9
    within = {lim: sum(1 for _, r in sales if hmax(r) <= lim) for lim in (6, 24, 72, 168)}
    stats.update({f"le{k}h": v for k, v in within.items()})
    prices = [p for _, r in sales if (p := _price(r))]
    promo = sum(1 for _, r in sales if r.get("promo_at"))

    head = [f"👟 <b>Vinted scarpe — ultime {hours}h</b>",
            f"<b>{len(sales)}</b> vendite confermate"
            + (f" · mediana <b>{statistics.median(prices):.0f} €</b>" if prices else ""),
            f"Venduti entro 6 ore: <b>{within[6]}</b> · entro 24 ore: <b>{within[24]}</b>",
            f"entro 3 giorni: <b>{within[72]}</b> · entro 7 giorni: <b>{within[168]}</b>"]
    if promo:
        head.append(f"di cui sponsorizzati: {promo}")

    fast3 = [(iid, r) for iid, r in sales if hmax(r) <= 72]
    by: dict[str, list] = {}
    for iid, r in fast3:
        by.setdefault(r.get("brand") or "?", []).append(r)
    rows = []
    for brand, rs in sorted(by.items(), key=lambda kv: -len(kv[1])):
        ps = [p for r in rs if (p := _price(r))]
        rows.append(f"  {_e(brand)} — <b>{len(rs)}</b> · mediana "
                    + (f"{statistics.median(ps):.0f} €" if ps else "—"))

    # Under 30 EUR is mostly laces, insoles and boxes - not what "fast" means here.
    fastest = sorted((x for x in sales if x[1].get("sold_h_max") is not None
                      and (_price(x[1]) or 0) >= 30),
                     key=lambda x: x[1]["sold_h_max"])[:8]
    fast = [f"  • {_link(iid, r)} — {_e(r.get('brand'))} — {(_price(r) or 0):.0f} € "
            f"— entro {_within(r['sold_h_max'])}" for iid, r in fastest]

    dear = sorted(fast3, key=lambda x: -(_price(x[1]) or 0))[:5]
    top = [f"  • {_link(iid, r)} — {_e(r.get('brand'))} — <b>{(_price(r) or 0):.0f} €</b> "
           f"— entro {_within(r['sold_h_max'])}" for iid, r in dear]

    parts = ["\n".join(head), "", "<b>Per marchio</b> (venduti entro 3 giorni)", "\n".join(rows)]
    if fast:
        parts += ["", "⚡ <b>Più veloci</b>", "\n".join(fast)]
    if top:
        parts += ["", "💎 <b>Più cari venduti entro 3 giorni</b>", "\n".join(top)]
    health = f"🩺 {cycles} scansioni · {stats['tracked']:,} scarpe seguite".replace(",", ".")
    if cycles < 0.8 * hours * 2:            # one cycle every 30 minutes expected
        health = "⚠️ " + health + f" (attese ~{hours * 2})"
    evs = [ev for ev in st.get("events", [])
           if (ev.get("at") or 0) > since and ev.get("requests")]
    if evs:
        sent, ref = sum(e["requests"] for e in evs), sum(e["refused"] for e in evs)
        health += (f"\n🚦 {sent:,} richieste · {ref:,} rifiutate ({100 * ref / sent:.0f}%)"
                   f" · livello {100 * evs[-1]['level']:.0f}%").replace(",", ".")
    parts += ["", health]
    return "\n".join(parts), stats


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="send now, whatever the clock says")
    ap.add_argument("--dry-run", action="store_true", help="build it, send nothing, save nothing")
    a = ap.parse_args()
    now = time.time()
    st = vt.load_state()
    if not (a.force or due(st, now)):
        print("daily digest: not due", flush=True)
        return 0
    text, stats = digest(st, now)
    print("daily digest:", stats, f"{len(text)} chars", flush=True)
    if a.dry_run:
        return 0
    if send(text):
        st["daily_report_date"] = datetime.fromtimestamp(now, ZoneInfo(TZ)).date().isoformat()
        st["daily_report_at"] = now
        vt.save_state(st)
        print("daily digest: sent", flush=True)
    else:
        print("daily digest: NOT delivered - will retry next cycle", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
