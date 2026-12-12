"""Telegram notifications (HTML formatted). Silent no-op when not configured.

One digest per mining run instead of a ping per event: what ran, what it found,
where we rank, how deep the queue is, and whether today's streak day is safe.
"""
from __future__ import annotations

import html
import logging
import re
import time
from typing import Any, Dict, Iterable, List, Mapping, Optional

import requests

log = logging.getLogger("factory.notify")

ALPHA_URL = "https://platform.worldquantbrain.com/alpha/{}"
TG_LIMIT = 4000          # Telegram hard limit is 4096 chars
EXPR_MAX = 300           # long blends get truncated; the link has the full code
STREAK_TARGET = 75       # queue depth wanted before the streak starts (TAKEOVER.md)


# ------------------------------------------------------------------ format
def esc(s: Any) -> str:
    return html.escape(str(s), quote=False)


def link(alpha_id: str) -> str:
    return f'<a href="{ALPHA_URL.format(alpha_id)}">{esc(alpha_id)}</a>'


def expr_block(expr: str, n: int = EXPR_MAX) -> str:
    expr = " ".join((expr or "").split())
    if len(expr) > n:
        expr = expr[: n - 1] + "…"
    return f"<pre>{esc(expr)}</pre>"


def alpha_line(a: Mapping[str, Any]) -> str:
    """`ID · tag · S 1.46 · F 1.11 · TO 14%` + the expression."""
    tag = a.get("category") or a.get("dataset") or ""
    bits = [link(a["alpha_id"])] + ([esc(tag)] if tag else [])
    bits += [f"S <b>{a['sharpe']:.2f}</b>", f"F <b>{a['fitness']:.2f}</b>"]
    if a.get("turnover") is not None:
        bits.append(f"TO {a['turnover'] * 100:.0f}%")
    return " · ".join(bits) + "\n" + expr_block(a.get("expr", ""))


def duration(seconds: float) -> str:
    m = int(seconds // 60)
    return f"{m // 60}h{m % 60:02d}m" if m >= 60 else f"{m}m"


def rank_line(comp: Optional[Mapping[str, Any]], prev_rank: Optional[int] = None) -> str:
    if not comp:
        return ""
    rank = comp.get("rank")
    delta = ""
    if isinstance(rank, int) and prev_rank:
        d = prev_rank - rank
        delta = f" (▲{d})" if d > 0 else f" (▼{-d})" if d < 0 else " (=)"
    days = comp.get("days")
    return (f"🏆 {esc(comp.get('name') or 'Competition')}: rank <b>{esc(rank)}</b>{delta} · "
            f"score {esc(comp.get('score'))} · {esc(days)} day{'s' if days != 1 else ''}")


def queue_line(queued: List[Mapping[str, Any]], per_day: int) -> str:
    n = len(queued)
    cats: Dict[str, int] = {}
    for r in queued:
        cats[r["category"] or "?"] = cats.get(r["category"] or "?", 0) + 1
    mix = " · ".join(f"{esc(k)} {v}" for k, v in sorted(cats.items(), key=lambda kv: -kv[1]))
    flag = "🟢" if n >= STREAK_TARGET else "🟡" if n >= 20 else "🔴"
    out = (f"{flag} Queue: <b>{n}</b> uncorrelated / {STREAK_TARGET} target · "
           f"~{n // max(per_day, 1)} days of runway")
    return out + (f"\n      {mix}" if mix else "")


def run_digest(*, stats: Mapping[str, int], seconds: float, new_ready: Iterable[Mapping[str, Any]],
               queued: List[Mapping[str, Any]], per_day: int, picks: Iterable[Mapping[str, Any]],
               live: bool, submitted_today: int, comp: Optional[Mapping[str, Any]] = None,
               prev_rank: Optional[int] = None) -> str:
    sims = stats.get("sims", 0)
    new_ready, picks = list(new_ready), list(picks)
    per100 = 100 * len(new_ready) / sims if sims else 0.0
    parts = [
        f"⛏ <b>Mining run done</b> · {duration(seconds)}",
        f"{sims} sims · {stats.get('errors', 0)} errors · <b>{len(new_ready)}</b> new READY "
        f"({per100:.2f} / 100 sims)",
    ]
    if comp:
        parts.append(rank_line(comp, prev_rank))
    parts.append(queue_line(queued, per_day))

    if live:
        if submitted_today >= per_day:
            parts.append(f"✅ Streak: today's submission done ({submitted_today}/{per_day})")
        else:
            parts.append(f"⏳ Streak: <b>{submitted_today}/{per_day}</b> submitted today, still open")
    else:
        parts.append("💤 Auto-submit OFF (stockpiling until the streak starts)")

    if new_ready:
        parts.append("\n🟢 <b>New READY</b>")
        parts += [alpha_line(a) for a in new_ready[:5]]
        if len(new_ready) > 5:
            parts.append(f"…and {len(new_ready) - 5} more")
    if picks and not live:
        parts.append("\n🧪 <b>Would submit today</b> (dry run)")
        parts += [alpha_line(a) for a in picks]
    return "\n".join(parts)


def submitted_msg(a: Mapping[str, Any], left: int, per_day: int) -> str:
    return (f"✅ <b>Submitted</b> · streak day secured\n{alpha_line(a)}\n"
            f"Queue left: <b>{left}</b> (~{left // max(per_day, 1)} days)")


def stats_msg(comps: List[Mapping[str, Any]], prev: Mapping[str, int], cats: Mapping[str, int]) -> str:
    lines = ["📊 <b>Competition stats</b>"]
    for c in comps:
        lines.append(rank_line(c, prev.get(c.get("name") or "")))
        lines.append(f"      IS {esc(c.get('is'))} · uniqueness {esc(c.get('uniq'))}")
    if cats:
        lines.append("Submitted by category: " +
                     " · ".join(f"{esc(k)} {v}" for k, v in sorted(cats.items(), key=lambda kv: -kv[1])))
    return "\n".join(lines)


# ------------------------------------------------------------------- send
_TAG = re.compile(r"<[^>]+>")


class Notifier:
    def __init__(self, token: str = "", chat_id: str = ""):
        self.token, self.chat_id = token, chat_id

    def _post(self, payload: Dict[str, Any]) -> Optional[requests.Response]:
        for attempt in range(3):
            try:
                r = requests.post(f"https://api.telegram.org/bot{self.token}/sendMessage",
                                  json=payload, timeout=15)
            except requests.RequestException as e:
                log.warning("Telegram send failed: %s", e)
                time.sleep(2 * (attempt + 1))
                continue
            if r.status_code == 429:
                wait = (r.json().get("parameters") or {}).get("retry_after", 5)
                time.sleep(min(float(wait), 30))
                continue
            return r
        return None

    def send(self, text: str) -> None:
        """Send HTML; if Telegram rejects the markup, resend as plain text."""
        if not (self.token and self.chat_id):
            return
        if len(text) > TG_LIMIT:
            text = text[: TG_LIMIT - 1] + "…"
        base = {"chat_id": self.chat_id, "disable_web_page_preview": True}
        r = self._post({**base, "text": text, "parse_mode": "HTML"})
        if r is not None and r.status_code == 400:
            log.warning("Telegram rejected HTML (%s); sending plain text", r.text[:200])
            r = self._post({**base, "text": html.unescape(_TAG.sub("", text))})
        if r is not None and r.status_code != 200:
            log.warning("Telegram send failed: HTTP %s %s", r.status_code, r.text[:200])
