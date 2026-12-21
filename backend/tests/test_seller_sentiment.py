"""Seller sentiment tab: score maths and the 15-minute snapshot service with a fake Kite."""
import datetime as dt

from app.seller_sentiment import IST, SellerSentiment, compute, label, next_run_time, weights


class FakeKite:
    def __init__(self):
        self.spot, self.ce_oi, self.pe_oi, self.fut_oi, self.fut = 25800.0, 1000, 1000, 5000, 25850.0
        self.ce_px, self.pe_px = 200.0, 180.0

    def instruments(self, ex):
        exp = dt.date(2026, 12, 22)
        rows = [{"name": "NIFTY", "expiry": exp, "instrument_type": "FUT", "tradingsymbol": "NIFTYFUT", "strike": 0}]
        for k in range(25000, 26650, 50):
            for t in ("CE", "PE"):
                rows.append({"name": "NIFTY", "expiry": exp, "instrument_type": t, "strike": k,
                             "tradingsymbol": f"NIFTY{k}{t}"})
        return rows

    def ltp(self, keys):
        return {"NSE:NIFTY 50": {"last_price": self.spot}}

    def quote(self, keys):
        out = {}
        for k in keys:
            if k.startswith("NFO:NIFTY2") and k.endswith("CE") or k.startswith("NFO:NIFTY") and k[9:10].isdigit() and k.endswith("CE"):
                out[k] = {"last_price": self.ce_px, "oi": self.ce_oi}
            elif k.startswith("NFO:NIFTY") and k[9:10].isdigit() and k.endswith("PE"):
                out[k] = {"last_price": self.pe_px, "oi": self.pe_oi}
            elif k == "NFO:NIFTYFUT":
                out[k] = {"last_price": self.fut, "oi": self.fut_oi, "buy_quantity": 300, "sell_quantity": 100}
            elif k == "NSE:NIFTY 50":
                out[k] = {"last_price": self.spot}
            elif k == "NSE:INDIA VIX":
                out[k] = {"last_price": 12.0}
        return out


def test_put_writing_scores_bullish(tmp_path, monkeypatch):
    monkeypatch.setattr("app.seller_sentiment.time.sleep", lambda s: None)
    k = FakeKite()
    clock = [dt.datetime(2026, 12, 21, 9, 30, 10, tzinfo=IST)]
    svc = SellerSentiment(tmp_path, lambda: k, lambda: clock[0])
    first = svc.run_once()
    assert "baseline" in first["note"]
    # next 15 min: puts written (OI up, price down), calls covered, futures long build-up
    k.pe_oi, k.pe_px, k.ce_oi, k.ce_px = 3000, 170.0, 800, 210.0
    k.fut, k.fut_oi, k.spot = 25880.0, 5600, 25830.0
    clock[0] += dt.timedelta(minutes=15)
    row = svc.run_once()
    assert row["score"] > 40 and row["label"].startswith("STRONG BULLISH")
    assert row["fut_state"] == "long build-up"
    st = svc.status()
    assert len(st["today"]) == 2 and st["latest"]["score"] == str(row["score"])


def test_no_kite_is_reported(tmp_path):
    svc = SellerSentiment(tmp_path, lambda: None, lambda: dt.datetime(2026, 12, 21, 10, 0, tzinfo=IST))
    try:
        svc.run_once()
        assert False
    except RuntimeError as e:
        assert "Kite" in str(e)
    assert svc.status()["latest"] is None


def test_breadth_weight_shared_out_without_constituents():
    w = weights(False)
    assert "breadth" not in w and abs(sum(w.values()) - 1) < 1e-9
    assert abs(sum(weights(True).values()) - 1) < 1e-9


def test_labels_and_schedule():
    assert label(50).startswith("STRONG BULLISH") and label(0).startswith("NEUTRAL") and label(-50).startswith("STRONG BEARISH")
    t = next_run_time(dt.datetime(2026, 12, 21, 9, 31, tzinfo=IST))
    assert (t.hour, t.minute) == (9, 45)


def test_bundled_nifty50_list_gives_breadth(tmp_path, monkeypatch):
    import csv
    from app.seller_sentiment import BUNDLED_CONSTITUENTS
    monkeypatch.setattr("app.seller_sentiment.time.sleep", lambda s: None)
    syms = [r["Symbol"] for r in csv.DictReader(BUNDLED_CONSTITUENTS.open())]
    assert len(syms) == 50 and "BSE" in syms and "WIPRO" not in syms

    class K(FakeKite):
        up = True
        def instruments(self, ex):
            if ex == "NSE":
                return [{"tradingsymbol": x} for x in syms if x != "TMPV"]      # pretend one was renamed
            return super().instruments(ex)
        def quote(self, keys):
            out = super().quote(keys)
            for k in keys:
                if k.startswith("NSE:") and k not in out:
                    out[k] = {"last_price": 100.0 + (self.n if self.up else -self.n)}
            return out
    k = K(); k.n = 0
    clock = [dt.datetime(2026, 12, 21, 9, 30, 10, tzinfo=IST)]
    svc = SellerSentiment(tmp_path, lambda: k, lambda: clock[0])
    svc.run_once()
    k.n = 5
    clock[0] += dt.timedelta(minutes=15)
    row = svc.run_once()
    assert row["adv_dec"] == "49/0" and row["s_breadth"] == 1.0
    st = svc.status()
    assert st["breadth"] and st["stocks"] == 49 and st["missing"] == ["TMPV"] and "breadth" in st["weights"]
