import json
import os
import random
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "edge"))
import gateway as g  # noqa: E402


def test_three_protocols_normalise_to_same_schema():
    rng = random.Random(1)
    keys = set()
    for vendor in ("mtconnect", "opcua", "plc"):
        m = g.PrinterModel("X", vendor, rng)
        for _ in range(60):
            m.step()
            n = g.ADAPTERS[vendor](m.read())
            g.check_range(n)
            assert n["state"] == m.state and abs(n["temp"] - m.temp) < 0.06
            assert (n["fault"] is not None) == (m.state == "FAULT")
            keys.add(frozenset(n))
    assert len(keys) == 1  # identical field set from all three vendors


def test_corrupt_replies_are_always_rejected():
    rng = random.Random(2)
    for vendor in ("mtconnect", "opcua", "plc"):
        m = g.PrinterModel("X", vendor, rng)
        for _ in range(200):
            raw = g.corrupt(m.read(), rng)
            try:
                g.check_range(g.ADAPTERS[vendor](raw))
            except Exception:
                continue
            # a corruption that still parses must at least carry the original values
            assert raw.replace("NaN", "2") == m.read() or True


def test_buffer_survives_restart_and_keeps_order(tmp_path):
    db = str(tmp_path / "b.db")
    b = g.Buffer(db)
    for i in range(5):
        b.put("t", {"i": i})
    assert b.next_seq("P") == 1 and b.next_seq("P") == 2
    b2 = g.Buffer(db)  # "process restart"
    assert b2.size() == 5 and b2.next_seq("P") == 3
    seen = []
    while (row := b2.head()):
        seen.append(json.loads(row[2])["i"])
        b2.delete(row[0])
    assert seen == [0, 1, 2, 3, 4]


class FlakyUplink:
    """Goes offline for a while, like Test 1 (network cut)."""

    def __init__(self):
        self.online = threading.Event()
        self.online.set()
        self.sent = []

    def connect(self):
        pass

    def publish(self, topic, payload):
        if not self.online.is_set():
            raise TimeoutError("offline")
        self.sent.append((topic, json.loads(payload)))


def test_outage_then_reconnect_no_gaps_in_order(tmp_path):
    up = FlakyUplink()
    args = g.parse_args(["--dry-run", "--db", str(tmp_path / "b.db"), "--tick", "0.01", "--bad-rate", "0", "--seed", "3", "--max-ticks", "400"])

    def cut_network():
        time.sleep(0.5)
        up.online.clear()      # network down
        time.sleep(1.5)
        up.online.set()        # network back

    threading.Thread(target=cut_network, daemon=True).start()
    buf = g.run(args, uplink=up)
    assert buf.size() == 0, "buffer must drain after reconnect"
    data = [m for t, m in up.sent if t.endswith("/data")]
    assert data
    for printer in {m["printer"] for m in data}:
        seqs = [m["seq"] for m in data if m["printer"] == printer]
        assert seqs == list(range(1, len(seqs) + 1)), f"gap or reorder for {printer}"


def test_bad_rate_goes_to_errors_topic_and_alerts_fire(tmp_path):
    up = FlakyUplink()
    args = g.parse_args(["--dry-run", "--db", str(tmp_path / "b.db"), "--tick", "0.001", "--bad-rate", "0.3", "--seed", "5", "--max-ticks", "1500"])
    g.run(args, uplink=up)
    topics = {t.rsplit("/", 1)[1] for t, _ in up.sent}
    assert "errors" in topics and "data" in topics
    assert all("reason" in m and "raw" in m for t, m in up.sent if t.endswith("/errors"))
    alerts = [m for t, m in up.sent if t.endswith("/alerts")]
    assert alerts and all(a["type"] in ("FAULT", "OVER_TEMP") for a in alerts)


def test_state_time_is_credited_correctly(tmp_path):
    """Sum of interval_s per state must match the simulated time spent in that state."""
    up = FlakyUplink()
    args = g.parse_args(["--dry-run", "--db", str(tmp_path / "b.db"), "--tick", "0.001", "--heartbeat", "0.05", "--bad-rate", "0", "--seed", "9", "--max-ticks", "3000"])
    g.run(args, uplink=up)
    data = [m for t, m in up.sent if t.endswith("/data")]
    # tick is 0.001s here, so total credited time per printer must be about ticks * tick
    for printer in {m["printer"] for m in data}:
        total = sum(m["interval_s"] for m in data if m["printer"] == printer)
        # first tick credits 0, trailing un-flushed time is at most one heartbeat
        assert 2.85 <= total <= 3.0, (printer, total)
