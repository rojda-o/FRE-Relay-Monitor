#!/usr/bin/env python3
"""relay_logger.py -- long-term logger for the FRE relay monitor (ESP32-S3).

Reads the ESP32's serial lines, stamps each with the Pi's UTC time, and
appends them to daily files in the data folder (outside the code folder):

    ~/FRE-Relay-Data/relays_YYYY-MM-DD.jsonl   one JSON document per line (MongoDB-ready)
    ~/FRE-Relay-Data/relays_YYYY-MM-DD.csv     same records as a table (Excel/pandas)

Built for unattended running:
  - ESP unplugged / reset / USB glitch -> logs it, reconnects automatically
  - ESP connected but silent           -> logs a "gap" record (heartbeat missing)
  - Pi clock not yet NTP-synced        -> every record carries clock_synced
  - disk nearly full                   -> logs a "disk_low" record
  - write error                        -> retries instead of crashing
  - power cut                          -> every line is flushed immediately
  - logger crash / Pi reboot           -> restarted by systemd (see deploy/)
Logger-side events (start, connect, disconnect, gap) are written into the same
files, so every hole in the data can be explained later.

Usage:
  python3 relay_logger.py --port /dev/serial/by-id/<esp-port> [--outdir data]
"""
import argparse
import csv
import datetime as dt
import json
import os
import shutil
import socket
import subprocess
import sys
import time

import serial

SCHEMA_VERSION = 1  # bump if the record layout changes
LEVEL_BY_RELAY = {"K1": 100, "K2": 60, "K3": 30, "K4": 0}  # Syna EK 393 sheet
CSV_FIELDS = ["ts_utc", "host", "schema_version", "clock_synced", "type", "esp_ms", "fw",
              "relay", "position", "level_pct", "K1", "K2", "K3", "K4",
              "detail", "raw"]

# Human-readable labels for the live console only (the saved files keep the raw
# machine format so MongoDB/matching are unaffected).
POS_MEANING = {"a": "a (active/on)", "b": "b (rest/off)"}
LEVEL_LABEL = {"K1": "100%", "K2": "60%", "K3": "30%", "K4": "0%"}


def format_console(rec, prev_evt_ms):
    """A friendly one-line view of a record for the terminal/journal.
    Returns (text, this_event's esp_ms or the previous one)."""
    t = rec["ts_utc"][11:23] + " UTC"
    typ = rec.get("type")
    if typ == "event":
        relay = rec.get("relay", "?")
        lvl = LEVEL_LABEL.get(relay, "?")
        pos = POS_MEANING.get(rec.get("position"), str(rec.get("position")))
        line = f"{t}  {relay} ({lvl})  ->  {pos}"
        ms = rec.get("esp_ms")
        # show the gap since the previous event when they're close (a switchover)
        if prev_evt_ms is not None and isinstance(ms, int) and 0 <= ms - prev_evt_ms <= 5000:
            line += f"   (+{ms - prev_evt_ms} ms since last)"
        return line, (ms if isinstance(ms, int) else prev_evt_ms)
    if typ == "boot":
        return f"{t}  ESP started (firmware {rec.get('fw', '?')})", prev_evt_ms
    return f"{t}  {typ}", prev_evt_ms


def utcnow():
    return dt.datetime.now(dt.timezone.utc)


def say(msg):
    print(f"{utcnow().isoformat(timespec='seconds')}  {msg}", flush=True)


def clock_synced():
    """True/False from systemd's NTP status, None if it can't be determined."""
    try:
        out = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                             capture_output=True, text=True, timeout=5)
        v = out.stdout.strip().lower()
        if v in ("yes", "no"):
            return v == "yes"
    except Exception:
        pass
    return None


def parse_esp_line(line):
    """ESP line -> record fields. Unknown/garbled lines become type 'other'."""
    p = line.split(",")
    try:
        if p[0] == "EVT" and len(p) == 4 and p[3] in ("a", "b"):
            return {"type": "event", "esp_ms": int(p[1]), "relay": p[2],
                    "position": p[3], "level_pct": LEVEL_BY_RELAY.get(p[2])}
        if p[0] == "STATE" and len(p) >= 3:
            rec = {"type": "state", "esp_ms": int(p[1])}
            for kv in p[2:]:
                k, v = kv.split("=", 1)
                rec[k] = v
            return rec
        if p[0] == "BOOT" and len(p) in (2, 3):
            rec = {"type": "boot", "esp_ms": int(p[1])}
            if len(p) == 3:
                rec["fw"] = p[2]
            return rec
    except (ValueError, IndexError):
        pass
    return {"type": "other"}


class DailyWriter:
    """Appends records to data/relays_<UTC day>.<fmt>, one file per day."""

    def __init__(self, outdir, formats):
        self.outdir = outdir
        self.formats = formats
        self.day = None
        self.files = {}

    def _open(self, day):
        self.close()
        os.makedirs(self.outdir, exist_ok=True)  # recreate data/ if it was removed
        for fmt in self.formats:
            path = os.path.join(self.outdir, f"relays_{day}.{fmt}")
            is_new = not os.path.exists(path) or os.path.getsize(path) == 0
            fh = open(path, "a", newline="")
            writer = None
            if fmt == "csv":
                writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS, extrasaction="ignore")
                if is_new:
                    writer.writeheader()
            self.files[fmt] = (fh, writer)
        self.day = day

    def write(self, rec):
        day = rec["ts_utc"][:10]
        if day != self.day:
            self._open(day)
        for fmt, (fh, writer) in self.files.items():
            if fmt == "csv":
                writer.writerow(rec)
            else:
                fh.write(json.dumps(rec) + "\n")
            fh.flush()

    def files_missing(self):
        """True if an open file was deleted or moved away (e.g. the folder was
        replaced during an update). Writing on would go to an invisible file."""
        for fmt, (fh, _) in self.files.items():
            try:
                expected = os.path.join(self.outdir, f"relays_{self.day}.{fmt}")
                if os.fstat(fh.fileno()).st_nlink == 0 or not os.path.exists(expected):
                    return True
            except OSError:
                return True
        return False

    def close(self):
        for fh, _ in self.files.values():
            try:
                fh.close()
            except Exception:
                pass
        self.files = {}
        self.day = None


class Logger:
    def __init__(self, args):
        self.args = args
        self.host = socket.gethostname()
        self.writer = DailyWriter(args.outdir, args.formats)
        self.synced = clock_synced()
        self.last_clock_check = time.monotonic()
        self.last_disk_check = 0.0
        self.last_file_check = time.monotonic()

    def record(self, **fields):
        rec = {"ts_utc": utcnow().isoformat(timespec="milliseconds"),
               "host": self.host, "schema_version": SCHEMA_VERSION, "clock_synced": self.synced}
        rec.update(fields)
        for attempt in range(3):
            try:
                self.writer.write(rec)
                return rec
            except OSError as e:
                say(f"[logger] write failed ({e}); retrying")
                self.writer.close()
                time.sleep(5)
        say("[logger] giving up on this record after 3 write errors")
        return rec

    def housekeeping(self):
        now = time.monotonic()
        if now - self.last_file_check > 5:
            self.last_file_check = now
            if self.writer.files_missing():
                say("[logger] WARNING data file was deleted or moved; starting a new one")
                self.writer.close()  # next record() reopens (and recreates data/)
                self.record(type="file_reopened",
                            detail="previous file was deleted or moved while open")
        if now - self.last_clock_check > 60:
            self.synced = clock_synced()
            self.last_clock_check = now
        if now - self.last_disk_check > 600:
            self.last_disk_check = now
            free_mb = shutil.disk_usage(self.args.outdir).free // (1024 * 1024)
            if free_mb < self.args.min_free_mb:
                self.record(type="disk_low", detail=f"{free_mb} MB free")
                say(f"[logger] WARNING disk low: {free_mb} MB free")

    def connect(self):
        warned = False
        while True:
            try:
                ser = serial.Serial()
                ser.port = self.args.port
                ser.baudrate = self.args.baud
                ser.timeout = 1
                # keep DTR/RTS released so opening the port doesn't hold the
                # ESP32 in reset/bootloader mode
                ser.dtr = False
                ser.rts = False
                ser.open()
                self.record(type="serial_connected", detail=self.args.port)
                say(f"[logger] connected to {self.args.port}")
                return ser
            except (serial.SerialException, OSError) as e:
                if not warned:
                    self.record(type="serial_unavailable", detail=str(e))
                    say(f"[logger] cannot open {self.args.port} ({e}); retrying every 5 s")
                    warned = True
                time.sleep(5)

    def run(self):
        os.makedirs(self.args.outdir, exist_ok=True)
        self.record(type="logger_start", detail=f"port={self.args.port}")
        say(f"[logger] writing to {os.path.abspath(self.args.outdir)} "
            f"({', '.join(self.args.formats)}); clock_synced={self.synced}")
        say("[logger] legend: relays K1=100% K2=60% K3=30% K4=0%; "
            "position a=active/on, b=rest/off (meaning per manual - confirm with a real command)")
        ser = self.connect()
        last_rx = time.monotonic()
        prev_evt_ms = None
        in_gap = False
        while True:
            self.housekeeping()
            try:
                raw = ser.readline()
            except (serial.SerialException, OSError) as e:
                self.record(type="serial_lost", detail=str(e))
                say(f"[logger] serial lost ({e}); reconnecting")
                try:
                    ser.close()
                except Exception:
                    pass
                time.sleep(2)
                ser = self.connect()
                last_rx, in_gap = time.monotonic(), False
                continue

            if not raw:
                silent = time.monotonic() - last_rx
                if not in_gap and silent > self.args.gap_warn:
                    self.record(type="gap", detail=f"no data from ESP for {int(silent)} s")
                    say(f"[logger] WARNING no data from ESP for {int(silent)} s")
                    in_gap = True
                continue

            last_rx = time.monotonic()
            if in_gap:
                self.record(type="data_resumed")
                say("[logger] data resumed")
                in_gap = False

            # drop control/garbage characters (boot noise) so CSV stays readable
            line = "".join(ch for ch in raw.decode("ascii", errors="ignore")
                           if ch.isprintable()).strip()
            if not line:
                continue
            rec = self.record(**parse_esp_line(line), raw=line)
            if rec["type"] in ("event", "boot"):
                text, prev_evt_ms = format_console(rec, prev_evt_ms)
                say(text)


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", required=True,
                    help="ESP serial port, ideally /dev/serial/by-id/... (stable name)")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--outdir", default=os.path.expanduser("~/FRE-Relay-Data"),
                    help="where the daily files go (default ~/FRE-Relay-Data, outside the code folder)")
    ap.add_argument("--formats", default="jsonl,csv",
                    help="comma list of jsonl and/or csv (default: both)")
    ap.add_argument("--gap-warn", type=int, default=180,
                    help="seconds without any ESP line before a 'gap' record (default 180)")
    ap.add_argument("--min-free-mb", type=int, default=500,
                    help="write a 'disk_low' record below this free space (default 500)")
    args = ap.parse_args()
    args.formats = [f.strip() for f in args.formats.split(",") if f.strip() in ("jsonl", "csv")]
    if not args.formats:
        sys.exit("--formats must include jsonl and/or csv")
    try:
        Logger(args).run()
    except KeyboardInterrupt:
        say("[logger] stopped by user")


if __name__ == "__main__":
    main()
