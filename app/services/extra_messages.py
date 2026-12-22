"""Extra Telegram messages: one-way flights on fixed days, each sent as its own
message next to the normal summary.

They are listed under `extra_messages` in config.yaml: remove an entry there to stop
it. Each entry gets one SearchConfiguration and stops by itself once its last date
has passed. Sent by `python main.py cloud-run` (the GitHub Actions job)."""

from __future__ import annotations

import html
import logging
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.airlines import airline_name
from app.core.config import AppConfig, ExtraMessageConfig
from app.core.timeutils import utcnow
from app.models.db_models import Airport, FlightOffer, SearchConfiguration, SearchRun
from app.notifications.telegram import TELEGRAM_MAX_LEN, Notifier, money, place, stops_text
from app.services import reports, settings_service

log = logging.getLogger(__name__)


def active(config: AppConfig, today: date | None = None) -> list[ExtraMessageConfig]:
    today = today or date.today()
    return [m for m in config.extra_messages if m.date_to >= today]


def _is_search_for(m: ExtraMessageConfig, c: SearchConfiguration) -> bool:
    return (c.trip_type == "one_way" and c.origin == m.origin and c.destination == m.destination
            and c.date_from == m.date_from and c.date_to == m.date_to)


def find_search(session: Session, m: ExtraMessageConfig) -> SearchConfiguration | None:
    return next((c for c in session.scalars(select(SearchConfiguration)) if _is_search_for(m, c)), None)


def ensure_searches(session: Session, config: AppConfig, *, today: date | None = None) -> None:
    """Create/enable the search behind every message; switch off the ones in the past."""
    current = active(config, today)
    for m in config.extra_messages:
        c = find_search(session, m)
        if c is None:
            if m not in current:
                continue
            c = SearchConfiguration(
                origin=m.origin, destination=m.destination, trip_type="one_way",
                date_from=m.date_from, date_to=m.date_to, departure_weekdays="", return_weekdays="",
                passengers=m.passengers,
            )
            session.add(c)
        c.enabled = m in current
        c.passengers = m.passengers
        c.frequency_hours = config.routes.frequency_hours
    session.commit()


def _last_check(session: Session, config: AppConfig, c: SearchConfiguration,
                provider: str) -> tuple[datetime, datetime] | None:
    """(when prices were last really fetched, oldest offer time that belongs to that check).

    A search answered from the local cache does not refresh stored prices, so it
    only counts when there has been no real one yet."""
    runs = select(SearchRun).where(
        SearchRun.search_configuration_id == c.id, SearchRun.provider == provider, SearchRun.status == "success")
    fresh = session.scalars(runs.where(SearchRun.cache_hits == 0).order_by(SearchRun.started_at.desc())).first()
    if fresh:
        return fresh.started_at, fresh.started_at
    first = session.scalars(runs.order_by(SearchRun.started_at)).first()
    if first:
        return first.started_at, first.started_at - timedelta(minutes=config.provider(provider).cache_ttl_minutes)
    return None


def build_message(session: Session, config: AppConfig, m: ExtraMessageConfig, *, now: datetime | None = None) -> str:
    """Cheapest flight on each day. Ignores the budget: this is about one specific trip."""
    now = now or utcnow()
    c = find_search(session, m)
    checks = {p: chk for p in config.providers if c is not None and (chk := _last_check(session, config, c, p))}
    offers = [
        o for o in session.scalars(select(FlightOffer).where(
            FlightOffer.trip_type == "one_way", FlightOffer.origin == m.origin,
            FlightOffer.destination == m.destination, FlightOffer.passengers == m.passengers,
            FlightOffer.departure_at > now).order_by(FlightOffer.price))
        if m.date_from <= o.departure_at.date() <= m.date_to
        and o.provider in checks and o.collected_at >= checks[o.provider][1]
    ]
    best: dict[date, FlightOffer] = {}
    for o in offers:
        best.setdefault(o.departure_at.date(), o)

    e = html.escape
    origin, dest = session.get(Airport, m.origin), session.get(Airport, m.destination)
    lines = [f"💜 <b>{e(m.title)}</b>", f"{e(place(origin, m.origin))} → {e(place(dest, m.destination))}", ""]
    days = [m.date_from + timedelta(days=i) for i in range((m.date_to - m.date_from).days + 1)]
    days = [d for d in days if d >= now.date()]
    cheapest = min((o.price for o in best.values()), default=None)
    for d in days:
        o = best.get(d)
        if o is None:
            lines += [f"<b>{d:%a %d %b}</b> · {'no flights found' if checks else 'not checked yet'}", ""]
            continue
        star = " ⭐ cheapest" if len(best) > 1 and o.price == cheapest else ""
        arrival = ""
        if o.arrival_at:
            arrival = f" → {o.arrival_at:%H:%M}" + (" (+1 day)" if o.arrival_at.date() > d else "")
        link = f' · <a href="{e(o.booking_url, quote=True)}">open</a>' if o.booking_url else ""
        lines += [
            f"<b>{d:%a %d %b}</b> · <b>{money(o.price, o.currency)}</b>{star}",
            f"      🛫 {o.departure_at:%H:%M}{arrival}",
            f"      {e(airline_name(o.airline))} · {stops_text(o.stops)}{link}",
            "",
        ]
    checked = max((chk[0] for chk in checks.values()), default=None)
    lines += [f"Prices checked: {reports.fmt_time(checked)}",
              "<i>One-way, cheapest flight found per day, usually without cabin bag. Verify before booking.</i>"]
    return "\n".join(lines)[:TELEGRAM_MAX_LEN]


def send_all(session: Session, config: AppConfig, notifier: Notifier, *, now: datetime | None = None) -> list[str]:
    """Send every message that is not in the past yet. Call it right after a search."""
    now = now or utcnow()
    if not settings_service.telegram_enabled(session) or not getattr(notifier, "configured", True):
        return []
    statuses = []
    for m in active(config, now.date()):
        result = notifier.send(build_message(session, config, m, now=now))
        (log.info if result.status == "sent" else log.warning)(
            "Extra message %s: %s %s", m.title, result.status, result.error or "")
        statuses.append(result.status)
    return statuses
