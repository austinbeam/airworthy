from datetime import date

from app import due


def test_annual_end_of_month():
    it = dict(last_done_date="2026-03-10", interval_months=12, end_of_month=1, warn_days=45)
    d = due.item_due(it, date(2027, 3, 1), {})
    assert d.due_date == date(2027, 3, 31)
    assert d.status == due.DUE_SOON


def test_oil_change_hours_or_months_whichever_first():
    it = dict(last_done_date="2026-10-01", last_done_hours=1000.0, interval_hours=50, interval_months=4,
              meter="tach", warn_hours=5, warn_days=14)
    assert due.item_due(it, date(2026, 11, 1), {"tach": 1020.0}).status == due.OK
    assert due.item_due(it, date(2026, 11, 1), {"tach": 1047.0}).status == due.DUE_SOON
    assert due.item_due(it, date(2026, 11, 1), {"tach": 1051.0}).status == due.OVERDUE
    assert due.item_due(it, date(2027, 2, 2), {"tach": 1010.0}).status == due.OVERDUE


def test_never_done_is_unknown():
    assert due.item_due(dict(interval_months=12), date(2026, 1, 1), {}).status == due.UNKNOWN


def test_fixed_date():
    d = due.item_due(dict(due_date_fixed="2027-06-01", warn_days=30), date(2027, 5, 15), {})
    assert d.status == due.DUE_SOON and d.days_left == 17


def test_vor_30_days():
    assert due.vor_status(date(2026, 12, 1), date(2026, 12, 31)).status == due.DUE_SOON
    assert due.vor_status(date(2026, 12, 1), date(2027, 1, 1)).status == due.OVERDUE
    assert due.vor_status(None, date(2027, 1, 1)).status == due.OVERDUE
    assert due.vor_status(date(2026, 12, 1), date(2026, 12, 5)).status == due.OK


def test_vor_limits():
    assert due.vor_within_limits("VOT", 3.5) is True
    assert due.vor_within_limits("VOT", -4.5) is False
    assert due.vor_within_limits("airborne checkpoint", 5.0) is True
    assert due.vor_within_limits("dual VOR", 1.0, 4.5) is True
    assert due.vor_within_limits("dual VOR", -1.0, 4.5) is False


def test_oil_intervals_reset_on_change():
    ev = [
        dict(date="2026-01-01", hours=100.0, quarts=8, oil_change=True),
        dict(date="2026-01-10", hours=110.0, quarts=1, oil_change=False),
        dict(date="2026-01-20", hours=118.0, quarts=1, oil_change=False),
        dict(date="2026-02-01", hours=150.0, quarts=8, oil_change=True),
        dict(date="2026-02-10", hours=162.0, quarts=1, oil_change=False),
    ]
    iv = due.oil_intervals(ev)
    assert [(i.hours, i.quarts) for i in iv] == [(10.0, 1), (8.0, 1), (12.0, 1)]
    assert iv[1].qt_per_hr == 0.125


def test_oil_trend_rising():
    iv = [due.OilInterval("a", "b", 10, 1)] * 4 + [due.OilInterval("a", "b", 5, 1)] * 3
    t = due.oil_trend(iv)
    assert t["rising"] and t["recent"] == 0.2


def test_nav_cycles_follow_the_published_dates():
    c = due.nav_cycle(date(2026, 12, 25))
    assert (c.number, c.effective, c.expires) == ("2613", date(2026, 12, 24), date(2027, 1, 21))
    assert due.nav_cycle(date(2027, 1, 20)) == c
    assert due.nav_cycle(date(2027, 1, 21)).number == "2701"
    assert due.nav_cycle(date(2025, 12, 25)).number == "2513"
    assert due.nav_cycle(date(2020, 12, 31)).number == "2014"  # a year with 14 cycles
    # Loaded late in a cycle, it still expires with the cycle.
    it = {"schedule": "nav", "last_done_date": "2027-01-15", "warn_days": 7}
    assert due.item_due(it, date(2027, 1, 16), {}).due_date == date(2027, 1, 21)
    assert due.item_due(it, date(2027, 1, 20), {}).status == due.DUE_SOON
    assert due.item_due(it, date(2027, 1, 21), {}).status == due.OVERDUE
    # The next cycle was loaded early.
    assert due.item_due({**it, "due_date_fixed": "2027-02-18"}, date(2027, 1, 21), {}).status == due.OK
