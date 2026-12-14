"""SELL advisor: who to offload and at what price.

Safe rule: only proposes selling players NOT in your optimal XI (so it doesn't
break your lineup) and only for a clear reason:
  1) Transfer risk: valuable but outside the probable lineup (the ⚠ Etta types) →
     sell him before he leaves LaLiga and his value collapses.
  2) Falling value: his trend is clearly negative → cash in before losing more.

It does NOT touch a cheap backup whose value is rising or stable (an appreciating
asset or useful rotation).
"""

import time

from ..matching import match_name, POS
from .lineup import payload_ids

FALLING_THRESHOLD = -20  # trend (from futbolfantasy) below which it's "falling"


def sell_candidates(team, best, trends_index, falling_threshold=FALLING_THRESHOLD):
    """Players recommended to sell, with reason, priority and suggested price.

    `best` may be None when the squad can't field a valid XI yet (e.g. no goalkeeper).
    A missing lineup shouldn't silence the sell advice — there are simply no protected
    starters, so we fall back to flagging clearly-falling-value players.
    """
    xi_ids = payload_ids(best) if best else set()
    watch_ids = {w["playerTeamId"] for w in best.get("watch", [])} if best else set()

    out = []
    for p in team["players"]:
        pm = p["playerMaster"]
        ptid = p.get("playerTeamId") or pm["id"]
        if ptid in xi_ids:
            continue  # he's a starter → don't sell

        valor = pm.get("marketValue") or 0
        trend = match_name(pm.get("nickname", ""), pm.get("name", ""), trends_index)
        tendencia = trend.get("tendencia") if trend else None

        if ptid in watch_ids:
            reason, prio = "transfer risk (out of the lineup, valuable)", 1
        elif tendencia is not None and tendencia <= falling_threshold:
            reason, prio = f"falling value (trend {tendencia})", 2
        else:
            continue  # stable/rising backup → keep

        out.append({
            "nombre": pm.get("nickname") or pm.get("name"),
            "player_id": pm.get("id"),
            "player_team_id": ptid,  # the id the sell endpoint expects
            "pos": POS.get(pm.get("positionId"), "?"),
            "valor": valor,
            "sale_price": round(valor),  # fair price for a quick sale
            "tendencia": tendencia,
            "reason": reason,
            "priority": prio,
        })
    out.sort(key=lambda c: (c["priority"], -c["valor"]))
    return out


FLIP_MAX_HOLD_DAYS = 7  # = flip.DEFAULT_HORIZON: the projection the buy was based on


def flip_exits(team, best, flips, now=None):
    """Flips to close: bought to resell, so sell once the target margin is reached, or
    after FLIP_MAX_HOLD_DAYS if it never got there (the projection failed; dead money
    and a wasted squad slot). A flip that made it into the optimal XI is kept for now.
    """
    now = time.time() if now is None else now
    xi_ids = payload_ids(best) if best else set()
    out = []
    for p in team["players"]:
        pm = p["playerMaster"]
        f = flips.get(str(pm.get("id")))
        if not f or (p.get("playerTeamId") or pm["id"]) in xi_ids:
            continue
        valor = pm.get("marketValue") or 0
        buy = f.get("buy_price") or 0
        gain_pct = round((valor / buy - 1) * 100, 1) if buy else 0.0
        held_days = (now - (f.get("bought_at") or now)) / 86400
        if gain_pct >= f.get("target_pct", 0):
            reason = f"flip closed: target reached ({gain_pct:+.1f}%)"
        elif held_days >= FLIP_MAX_HOLD_DAYS:
            reason = f"flip expired: {int(held_days)} days, {gain_pct:+.1f}%"
        else:
            continue
        out.append({
            "nombre": pm.get("nickname") or pm.get("name"),
            "player_id": pm.get("id"),
            "player_team_id": p.get("playerTeamId") or pm["id"],
            "pos": POS.get(pm.get("positionId"), "?"),
            "valor": valor,
            "sale_price": round(valor),
            "tendencia": None,
            "reason": reason,
            "priority": 0,
        })
    return out


# --- accepting offers on our listings -------------------------------------------
# LaLiga makes one market offer a day per listing, scattered around the player's value
# (first sample: -9%..+3%, mean about -2%), and each one expires in 24 h. Rejecting it
# means drawing a new offer tomorrow on tomorrow's value. So accept when today's offer
# beats what we expect tomorrow:  value * (1 + daily_change) * (1 + mean_offer_gap).
DEFAULT_OFFER_GAP = -0.02     # mean (offer / value - 1) until we've seen enough offers
MIN_OFFER_SAMPLES = 20        # offers needed before trusting the learned mean
OFFER_GAP_BOUNDS = (-0.06, 0.03)
MAX_DAILY_CHANGE = 0.05       # clamp noisy trend data to +-5 %/day
STALE_LISTING_DAYS = 3        # listed this long and still falling ->
STALE_FLOOR = 0.93            # take the best offer at >= 93 % of value


def daily_change(trend) -> float:
    """Average daily % change of value (as a fraction), from the 1/3/7-day windows."""
    if not trend or not trend.get("valor"):
        return 0.0
    v, rates = trend["valor"], []
    for key, days in (("valor1", 1), ("valor3", 3), ("valor7", 7)):
        old = trend.get(key)
        if old:
            rates.append((v / old) ** (1 / days) - 1)
    if not rates:
        return 0.0
    r = sum(rates) / len(rates)
    return max(-MAX_DAILY_CHANGE, min(MAX_DAILY_CHANGE, r))


def offer_gap(offer_log) -> float:
    """Mean gap between LaLiga's offers and the player's value, learned from the offers
    we've received; the default until there are enough of them."""
    gaps = [o["money"] / o["value"] - 1 for o in offer_log or []
            if o.get("value") and o.get("money")]
    if len(gaps) < MIN_OFFER_SAMPLES:
        return DEFAULT_OFFER_GAP
    lo, hi = OFFER_GAP_BOUNDS
    return max(lo, min(hi, sum(gaps) / len(gaps)))


def offer_threshold(value, daily, days_listed, gap=DEFAULT_OFFER_GAP):
    """Minimum offer worth accepting: the offer we expect tomorrow if we wait. After
    STALE_LISTING_DAYS on sale while still falling, settle for STALE_FLOOR of value so a
    sinking player doesn't sit on the market bleeding value forever."""
    expected_tomorrow = value * (1 + daily) * (1 + gap)
    if days_listed >= STALE_LISTING_DAYS and daily < 0:
        return min(expected_tomorrow, value * STALE_FLOOR)
    return expected_tomorrow
