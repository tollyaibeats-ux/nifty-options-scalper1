"""₹50,000 paper challenge account: balance = capital + net P&L since the start date, no refills."""
import datetime as dt

from app.broker.paper import PaperBroker
from app.models import TradeRecord
from app.paper_account import PaperAccount
from app.store import Store

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


def tr(day, net, mode="paper"):
    t = dt.datetime.combine(day, dt.time(9, 20), IST)
    return TradeRecord("NIFTY26JAN25500CE", "SCALP", "CE", 195, t, 100.0, t, 100 + net / 195, "target",
                       net + 115, 115, net, 95, 110, mode)


def test_balance_grows_from_start_date_only(tmp_path):
    st = Store(f"sqlite:///{tmp_path}/a.db")
    acc = PaperAccount(st, days=20, holidays={"2027-01-26"})
    st.after_trade = acc.on_trade
    acc.reset(50000, dt.date(2026, 12, 30))
    st.add_trade(tr(dt.date(2026, 12, 29), 5000))            # before the start: ignored
    st.add_trade(tr(dt.date(2026, 12, 30), 1800))
    st.add_trade(tr(dt.date(2026, 12, 31), -1000))
    st.add_trade(tr(dt.date(2026, 12, 31), 900, mode="live"))  # never counted
    s = acc.summary(dt.date(2026, 12, 31))
    assert s["balance"] == 50800 and s["trades"] == 2 and s["wins"] == 1 and s["win_pct"] == 50
    assert s["max_dd"] == 1000 and s["day"] == 2 and s["end"] == "2027-01-27" and not s["finished"]
    assert s["daily"] == {"2026-12-30": 1800, "2026-12-31": -1000}


def test_broker_spends_only_the_balance(tmp_path):
    st = Store(f"sqlite:///{tmp_path}/b.db")
    acc = PaperAccount(st)
    st.after_trade = acc.on_trade
    acc.reset(50000, dt.date(2026, 12, 30))
    b = PaperBroker(cash=200000)
    b.cash_fn = acc.balance
    assert b.available_cash() == 50000
    st.add_trade(tr(dt.date(2026, 12, 30), -3000))
    assert b.available_cash() == 47000                    # no refill


def test_delete_all_paper_keeps_live(tmp_path):
    st = Store(f"sqlite:///{tmp_path}/c.db")
    st.add_trade(tr(dt.date(2026, 12, 20), 100))
    st.add_trade(tr(dt.date(2026, 12, 20), 100, mode="live"))
    assert st.delete_all_paper() == 1 and len(st.trades(mode="live")) == 1


def test_trading_days_skip_weekends_and_holidays(tmp_path):
    acc = PaperAccount(Store(f"sqlite:///{tmp_path}/d.db"), days=20, holidays={"2027-01-26"})
    assert acc.end_date(dt.date(2026, 12, 30)) == dt.date(2027, 1, 27)
    assert acc.trading_day_no(dt.date(2026, 12, 30), dt.date(2027, 1, 4)) == 4     # Wed, Thu, Fri, Mon
