"""Extra Telegram messages for fixed-date one-way flights. All offers are TEST DATA."""

from datetime import date, timedelta

import pytest

from app.core.config import ExtraMessageConfig
from app.core.timeutils import utcnow
from app.models.db_models import SearchRun
from app.models.schemas import TripType
from app.services import extra_messages, settings_service, trips
from app.services.offer_store import save_offers
from tests.conftest import future, make_offer
from tests.test_search_service import FakeNotifier

D1, D2 = date.today() + timedelta(days=10), date.today() + timedelta(days=11)


@pytest.fixture
def msg(session, config):
    m = ExtraMessageConfig(title="Her <flight>", origin="OPO", destination="KRK", date_from=D1, date_to=D2)
    config.extra_messages = [m]
    extra_messages.ensure_searches(session, config)
    return m


def one_way(day, price, **kw):
    return make_offer(provider="ryanair", trip_type=TripType.ONE_WAY, departure_at=future(day, 9),
                      return_departure_at=None, return_stops=None, return_duration_minutes=None, price=price, **kw)


def add_run(session, m, started, cache_hits=0):
    session.add(SearchRun(provider="ryanair", search_configuration_id=extra_messages.find_search(session, m).id,
                          status="success", started_at=started, cache_hits=cache_hits))
    session.commit()


def test_shows_each_day_even_above_budget(session, config, msg):
    settings_service.set_budget(session, 50)
    add_run(session, msg, utcnow() - timedelta(minutes=1))
    save_offers(session, [one_way(10, 210), one_way(11, 160, flight_number="2"), one_way(12, 5, flight_number="3")])
    text = extra_messages.build_message(session, config, msg)
    assert "210" in text and "160.00</b> ⭐" in text and "€5.00" not in text
    assert "Her &lt;flight&gt;" in text


def test_flight_gone_from_latest_search_is_not_shown(session, config, msg):
    save_offers(session, [one_way(10, 99)])
    add_run(session, msg, utcnow() + timedelta(minutes=1))
    text = extra_messages.build_message(session, config, msg)
    assert "99" not in text and text.count("no flights found") == 2


def test_cached_search_keeps_last_real_prices(session, config, msg):
    add_run(session, msg, utcnow() - timedelta(minutes=1))
    save_offers(session, [one_way(10, 99)])
    add_run(session, msg, utcnow() + timedelta(hours=11), cache_hits=1)
    assert "99.00" in extra_messages.build_message(session, config, msg)


def test_sent_until_the_last_day_has_passed(session, config, msg):
    n, now = FakeNotifier(), utcnow()
    assert extra_messages.send_all(session, config, n, now=now) == ["sent"]
    assert extra_messages.send_all(session, config, n, now=now + timedelta(days=13)) == []


def test_search_survives_cloud_run_setup_and_ends_after_last_day(session, config, msg):
    for _ in range(2):  # every cloud run does this
        trips.disable_rolling_routes(session)
        trips.sync_trips_from_config(session, config)
        extra_messages.ensure_searches(session, config)
        assert [c.id for c in settings_service.enabled_configs(session)] == [extra_messages.find_search(session, msg).id]
    extra_messages.ensure_searches(session, config, today=D2 + timedelta(days=1))
    assert not extra_messages.find_search(session, msg).enabled
