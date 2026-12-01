#!/usr/bin/env python3
"""Edge gateway for the 3D-printer fleet (runs as a Greengrass component).

What it does, matching the "Edge Gateway" box in the architecture:
  * reads machine data       -> 3 simulated printers speaking 3 different formats
                                (MTConnect-style XML, OPC-UA-style JSON, PLC/CNC CSV)
  * normalises               -> one common JSON schema
  * filters / local alerts   -> dead-band filter, range checks, fault + over-temp alerts
  * local buffer             -> every message goes to an on-disk SQLite queue first
  * store and forward        -> a sender thread publishes oldest-first and only deletes
                                a row after the broker acknowledged it (QoS 1)
  * outbound only            -> MQTT over TLS to IoT Core, no listening ports

Run with --dry-run to test everything without AWS.
"""
import argparse
import json
import random
import sqlite3
import sys
import threading
import time
import xml.etree.ElementTree as ET

VALID_STATES = {"RUNNING", "IDLE", "STOPPED", "FAULT"}
OVER_TEMP = 240.0
HEARTBEAT_S = 10
DEADBAND_TEMP = 1.5  # degrees C; must sit above normal sensor noise (+-0.6 in the simulator)


# ----------------------------------------------------------------- simulators
class PrinterModel:
    """One simulated machine. The same internal truth is rendered in 3 vendor formats."""

    TARGET_TEMP = {"RUNNING": 212.0, "IDLE": 120.0, "STOPPED": 30.0, "FAULT": 180.0}

    def __init__(self, printer_id, vendor, rng):
        self.id, self.vendor, self.rng = printer_id, vendor, rng
        self.state, self.temp, self.speed = "RUNNING", 205.0, 95
        self.total, self.good, self._frac = 0, 0, 0.0
        self.fault_code, self.fault_ticks = 0, 0

    def step(self):
        r, s = self.rng.random(), self.state
        if s == "RUNNING":
            if r < 0.006:
                self.state, self.fault_code = "FAULT", self.rng.choice([102, 205, 301])
                self.fault_ticks = self.rng.randint(15, 30)
            elif r < 0.016:
                self.state = "IDLE"
            elif r < 0.018:
                self.state = "STOPPED"
        elif s == "IDLE" and r < 0.10:
            self.state = "RUNNING"
        elif s == "STOPPED" and r < 0.05:
            self.state = "RUNNING"
        elif s == "FAULT":
            self.fault_ticks -= 1
            if self.fault_ticks <= 0:
                self.state, self.fault_code = "IDLE", 0
        self.temp += (self.TARGET_TEMP[self.state] - self.temp) * 0.1 + self.rng.uniform(-0.6, 0.6)
        if self.state == "RUNNING" and self.rng.random() < 0.003:
            self.temp = 245 + self.rng.uniform(0, 5)  # occasional overheating spike
        self.speed = self.rng.randint(88, 100) if self.state == "RUNNING" else 0
        if self.state == "RUNNING":
            self._frac += self.speed / 100 * 0.2
            while self._frac >= 1:
                self._frac -= 1
                self.total += 1
                self.good += 0 if self.rng.random() < 0.03 else 1

    # --- three vendor "protocols" ---
    def raw_mtconnect(self):
        ex = {"RUNNING": "ACTIVE", "IDLE": "READY", "STOPPED": "STOPPED", "FAULT": "INTERRUPTED"}[self.state]
        cond = f'<Fault nativeCode="E{self.fault_code}"/>' if self.fault_code else "<Normal/>"
        return (
            f'<MTConnectStreams><Streams><DeviceStream name="{self.id}">'
            f'<ComponentStream component="Controller"><Events><Execution>{ex}</Execution></Events>'
            f"<Condition>{cond}</Condition></ComponentStream>"
            f'<ComponentStream component="Heater"><Samples><Temperature>{self.temp:.1f}</Temperature></Samples></ComponentStream>'
            f'<ComponentStream component="Path"><Samples><PathFeedrateOverride>{self.speed}</PathFeedrateOverride></Samples>'
            f"<Events><PartCount>{self.total}</PartCount><PartCountGood>{self.good}</PartCountGood></Events></ComponentStream>"
            f"</DeviceStream></Streams></MTConnectStreams>"
        )

    def raw_opcua(self):
        st = {"RUNNING": "Running", "IDLE": "Idle", "STOPPED": "Stopped", "FAULT": "Alarm"}[self.state]
        return json.dumps({
            "ns=2;s=Printer.Status": st,
            "ns=2;s=Printer.NozzleTemp": round(self.temp, 1),
            "ns=2;s=Printer.SpeedPct": self.speed,
            "ns=2;s=Printer.PartsTotal": self.total,
            "ns=2;s=Printer.PartsGood": self.good,
            "ns=2;s=Printer.AlarmCode": self.fault_code,
        })

    def raw_plc(self):
        mode = {"RUNNING": "RUN", "IDLE": "IDLE", "STOPPED": "STOP", "FAULT": "ALM"}[self.state]
        return f"{mode};{self.temp:.1f};{self.speed};{self.total};{self.good};{self.fault_code}"

    def read(self):
        return {"mtconnect": self.raw_mtconnect, "opcua": self.raw_opcua, "plc": self.raw_plc}[self.vendor]()


def corrupt(raw, rng):
    """Simulate a flaky machine reply."""
    kind = rng.choice(["garbage", "truncate", "empty", "nan"])
    if kind == "garbage":
        return "###corrupt###"
    if kind == "truncate":
        return raw[: max(3, len(raw) // 2)]
    if kind == "empty":
        return ""
    return raw.replace("2", "NaN", 1) if kind == "nan" else raw


# -------------------------------------------------------------------- adapters
def _fault(code):
    return f"E{int(code)}" if str(code).strip() not in ("", "0", "None") else None


def adapt_mtconnect(raw):
    root = ET.fromstring(raw)
    ex = root.findtext(".//Execution")
    fault = root.find(".//Fault")
    code = fault.get("nativeCode") if fault is not None else None
    state = {"ACTIVE": "RUNNING", "READY": "IDLE", "STOPPED": "STOPPED", "INTERRUPTED": "FAULT"}[ex]
    return {
        "state": state, "temp": float(root.findtext(".//Temperature")),
        "speed_pct": int(root.findtext(".//PathFeedrateOverride")),
        "parts_total": int(root.findtext(".//PartCount")), "parts_good": int(root.findtext(".//PartCountGood")),
        "fault": code,
    }


def adapt_opcua(raw):
    d = json.loads(raw)
    p = "ns=2;s=Printer."
    state = {"Running": "RUNNING", "Idle": "IDLE", "Stopped": "STOPPED", "Alarm": "FAULT"}[d[p + "Status"]]
    return {
        "state": state, "temp": float(d[p + "NozzleTemp"]), "speed_pct": int(d[p + "SpeedPct"]),
        "parts_total": int(d[p + "PartsTotal"]), "parts_good": int(d[p + "PartsGood"]),
        "fault": _fault(d[p + "AlarmCode"]),
    }


def adapt_plc(raw):
    mode, temp, speed, total, good, alarm = raw.split(";")
    state = {"RUN": "RUNNING", "IDLE": "IDLE", "STOP": "STOPPED", "ALM": "FAULT"}[mode]
    return {"state": state, "temp": float(temp), "speed_pct": int(speed),
            "parts_total": int(total), "parts_good": int(good), "fault": _fault(alarm)}


ADAPTERS = {"mtconnect": adapt_mtconnect, "opcua": adapt_opcua, "plc": adapt_plc}


def check_range(n):
    """Edge-side sanity checks. NaN fails every comparison, so it is rejected too."""
    if n["state"] not in VALID_STATES:
        raise ValueError(f"unknown state {n['state']}")
    if not -20 <= n["temp"] <= 400:
        raise ValueError(f"temp {n['temp']} out of range")
    if not 0 <= n["speed_pct"] <= 150:
        raise ValueError(f"speed {n['speed_pct']} out of range")
    if n["parts_good"] > n["parts_total"] or n["parts_total"] < 0:
        raise ValueError("part counters inconsistent")


# ------------------------------------------------------------ buffer + sender
class Buffer:
    """On-disk FIFO. Rows are deleted only after the broker acknowledges them."""

    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.lock = threading.Lock()
        with self.lock:
            self.db.execute("CREATE TABLE IF NOT EXISTS q(id INTEGER PRIMARY KEY AUTOINCREMENT, topic TEXT, payload TEXT)")
            self.db.execute("CREATE TABLE IF NOT EXISTS seq(printer TEXT PRIMARY KEY, n INTEGER)")
            self.db.commit()

    def next_seq(self, printer):
        with self.lock:
            row = self.db.execute("SELECT n FROM seq WHERE printer=?", (printer,)).fetchone()
            n = (row[0] if row else 0) + 1
            self.db.execute("INSERT OR REPLACE INTO seq(printer,n) VALUES(?,?)", (printer, n))
            self.db.commit()
            return n

    def put(self, topic, payload):
        with self.lock:
            self.db.execute("INSERT INTO q(topic,payload) VALUES(?,?)", (topic, json.dumps(payload)))
            self.db.commit()

    def head(self):
        with self.lock:
            return self.db.execute("SELECT id,topic,payload FROM q ORDER BY id LIMIT 1").fetchone()

    def delete(self, row_id):
        with self.lock:
            self.db.execute("DELETE FROM q WHERE id=?", (row_id,))
            self.db.commit()

    def size(self):
        with self.lock:
            return self.db.execute("SELECT COUNT(*) FROM q").fetchone()[0]


class Uplink:
    """Outbound-only MQTT over TLS to IoT Core."""

    def __init__(self, endpoint, cert_dir, client_id):
        from awsiot import mqtt_connection_builder  # imported lazily so --dry-run needs no SDK
        self.online = threading.Event()
        self.conn = mqtt_connection_builder.mtls_from_path(
            endpoint=endpoint, client_id=client_id,
            cert_filepath=f"{cert_dir}/thingCert.crt", pri_key_filepath=f"{cert_dir}/privKey.key",
            ca_filepath=f"{cert_dir}/rootCA.pem", keep_alive_secs=10,
            on_connection_interrupted=lambda connection, error, **k: self._down(error),
            on_connection_resumed=lambda connection, return_code, session_present, **k: self._up(),
        )

    def _down(self, error):
        print(f"[uplink] connection lost: {error}", flush=True)
        self.online.clear()

    def _up(self):
        print("[uplink] connection restored", flush=True)
        self.online.set()

    def connect(self):
        while True:
            try:
                self.conn.connect().result(timeout=20)
                self.online.set()
                print("[uplink] connected to IoT Core", flush=True)
                return
            except Exception as exc:  # noqa: BLE001
                print(f"[uplink] connect failed ({exc}); retrying", flush=True)
                time.sleep(5)

    def publish(self, topic, payload):
        from awscrt import mqtt
        fut, _ = self.conn.publish(topic, payload, mqtt.QoS.AT_LEAST_ONCE)
        fut.result(timeout=5)


class DryUplink:
    online = threading.Event()

    def __init__(self):
        self.online.set()
        self.sent = []

    def connect(self):
        pass

    def publish(self, topic, payload):
        self.sent.append((topic, payload))
        print(f"[dry-run publish] {topic} {payload}", flush=True)


def sender_loop(buf, uplink, stop):
    while not stop.is_set():
        row = buf.head()
        if not row or not uplink.online.is_set():
            time.sleep(0.3)
            continue
        try:
            uplink.publish(row[1], row[2])
            buf.delete(row[0])  # only after the broker acknowledged
        except Exception:  # noqa: BLE001 - offline / timeout: row stays on disk, order preserved
            time.sleep(2)


# ---------------------------------------------------------------------- main
def run(args, uplink=None):
    rng = random.Random(args.seed)
    buf = Buffer(args.db)
    uplink = uplink or (DryUplink() if args.dry_run else Uplink(args.endpoint, args.cert_dir, "gateway-site1-app"))
    uplink.connect()
    stop = threading.Event()
    threading.Thread(target=sender_loop, args=(buf, uplink, stop), daemon=True).start()

    fleet = [PrinterModel("MTC-01", "mtconnect", rng), PrinterModel("OPC-02", "opcua", rng), PrinterModel("PLC-03", "plc", rng)]
    ctx = {m.id: {"last": None, "emitted": None, "pending": 0.0, "over": False} for m in fleet}
    base = f"printers/{args.site}"

    def emit(printer, norm, ts_ms, interval, closing=False):
        if not closing:
            ctx[printer]["emitted"] = norm  # dead-band reference = last value actually sent
        msg = dict(norm, site=args.site, printer=printer, ts=ts_ms, seq=buf.next_seq(printer), interval_s=round(interval, 3))
        buf.put(f"{base}/data", msg)

    def alert(printer, kind, detail, ts_ms):
        buf.put(f"{base}/alerts", {"site": args.site, "printer": printer, "type": kind, "detail": detail, "ts": ts_ms})

    ticks = 0
    print(f"[gateway] started, buffer={args.db}, pending={buf.size()}", flush=True)
    while args.max_ticks is None or ticks < args.max_ticks:
        ticks += 1
        now_ms = int(time.time() * 1000)
        for m in fleet:
            m.step()
            raw = m.read()
            if rng.random() < args.bad_rate:
                raw = corrupt(raw, rng)
            c = ctx[m.id]
            try:
                n = ADAPTERS[m.vendor](raw)
                check_range(n)
            except Exception as exc:  # noqa: BLE001 - anything unparseable is "bad data"
                buf.put(f"{base}/errors", {"site": args.site, "printer": m.id, "vendor": m.vendor,
                                          "raw": raw[:500], "reason": f"{type(exc).__name__}: {exc}",
                                          "ts": now_ms, "source": "edge-gateway"})
                continue
            n["vendor"] = m.vendor
            last = c["last"]

            # local alerts: decided at the edge, no cloud round trip needed
            if n["state"] == "FAULT" and (last is None or last["norm"]["state"] != "FAULT"):
                alert(m.id, "FAULT", f"fault code {n['fault']}", now_ms)
            if n["temp"] > OVER_TEMP and not c["over"]:
                c["over"] = True
                alert(m.id, "OVER_TEMP", f"temperature {n['temp']:.1f}C above {OVER_TEMP:.0f}C", now_ms)
            elif n["temp"] < OVER_TEMP - 10:
                c["over"] = False

            # dead-band filter: skip near-identical samples, but always send state changes + heartbeat
            if last is None:
                emit(m.id, n, now_ms, 0)
            elif n["state"] != last["norm"]["state"]:
                if c["pending"] > 0:  # close out the previous state so its time is credited correctly
                    emit(m.id, last["norm"], last["ts"], c["pending"], closing=True)
                emit(m.id, n, now_ms, args.tick)
                c["pending"] = 0.0
            else:
                c["pending"] += args.tick
                ref = c["emitted"] or last["norm"]
                moved = abs(n["temp"] - ref["temp"]) >= DEADBAND_TEMP or abs(n["speed_pct"] - ref["speed_pct"]) >= 2
                if moved or c["pending"] >= args.heartbeat:
                    emit(m.id, n, now_ms, c["pending"])
                    c["pending"] = 0.0
            c["last"] = {"norm": n, "ts": now_ms}
        time.sleep(args.tick)

    # let the sender drain in dry-run / bounded runs
    if args.max_ticks is not None:
        deadline = time.time() + 5
        while buf.size() and time.time() < deadline:
            time.sleep(0.2)
    stop.set()
    return buf


def parse_args(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--endpoint", default="")
    p.add_argument("--site", default="site1")
    p.add_argument("--db", default="/tmp/gw_buffer.db")
    p.add_argument("--cert-dir", default="/greengrass/v2")
    p.add_argument("--tick", type=float, default=1.0)
    p.add_argument("--bad-rate", type=float, default=0.02, help="share of readings corrupted on purpose")
    p.add_argument("--heartbeat", type=float, default=HEARTBEAT_S, help="max seconds between messages per printer")
    p.add_argument("--seed", type=int, default=None)
    p.add_argument("--max-ticks", type=int, default=None)
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args(argv)
    if not a.dry_run and not a.endpoint:
        p.error("--endpoint is required unless --dry-run")
    return a


if __name__ == "__main__":
    run(parse_args())
