#!/usr/bin/env python3
"""upload_to_mongo.py -- copy the relay logs (JSONL) into MongoDB Atlas.

DRY RUN BY DEFAULT: it only reports which settings it found and what it would
upload. Nothing is written until you add --commit. Agree the collection name
with Tarik first.

Aligned with the SDR platform (tarikbilla/FRE-Detection-Mitigation, checked
against commit ab2d7fd, 14 Nov 2026):

  Settings  -- read the same way the platform's main.py does: $FRE_ENV_FILE,
               else /etc/fre-platform/fre.env (readable by the platform user),
               else ~/Desktop/FRE-Detection-Mitigation/.env; real environment
               variables win over the file.
               Credentials: FRE_MONGODB_URI, or FRE_MONGODB_USERNAME + _PASSWORD
               + _HOST (same URI the platform builds). Database: FRE_MONGODB_DB.
  Documents -- carry the platform's common fields with the platform's defaults:
               schema_version, dataset_version, experiment_id, station_id,
               ts (UTC date), source. So relay events join with the
               telegrams collection on ts / station_id.
  Writes    -- same idempotent pattern as the platform (upsert by a
               deterministic _id with $setOnInsert): re-running never duplicates.
  Scope     -- writes only to its own collection (default relay_events); the
               platform's four collections are never touched.

Quota: only one heartbeat (state) per hour is uploaded by default (~4 MB/year).
Note that the platform's free-tier guard counts the whole database, so this
collection counts toward its 85 % soft limit too.

Usage:
  python3 upload_to_mongo.py              # dry run: settings + what would go up
  python3 upload_to_mongo.py --ping       # also test the Atlas login (writes nothing)
  python3 upload_to_mongo.py --since 2026-11-18 --commit
"""
import argparse
import datetime as dt
import glob
import hashlib
import json
import os
import socket
import sys
from urllib.parse import quote_plus

PLATFORM_ENV_FILES = ["/etc/fre-platform/fre.env",
                      os.path.expanduser("~/Desktop/FRE-Detection-Mitigation/.env")]
# The platform's own defaults (src/fre_platform/config.py), used when a setting is unset.
PLATFORM_DEFAULTS = {"FRE_MONGODB_DB": "fre_dataset",
                     "FRE_DATASET_VERSION": "2026.11-v1",
                     "FRE_EXPERIMENT_ID": "baseline-001"}
SCHEMA_VERSION = 1  # of the relay_events documents


def read_env_file(path):
    """(values, problem). problem is a text if the file exists but can't be read."""
    values = {}
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line.startswith("export "):
                    line = line[len("export "):]
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                v = v.strip()
                if v[:1] in ("'", '"') and v[-1:] == v[:1]:
                    v = v[1:-1]
                else:
                    v = v.split(" #")[0].strip()  # inline comment, as python-dotenv does
                values[k.strip()] = v
    except PermissionError:
        return {}, f"{path} exists but this user cannot read it"
    except OSError:
        return {}, None
    return values, None


def load_settings(env_file):
    candidates = [env_file] if env_file else (
        [os.environ["FRE_ENV_FILE"]] if os.environ.get("FRE_ENV_FILE") else PLATFORM_ENV_FILES)
    settings, source, problems = {}, None, []
    for path in candidates:
        values, problem = read_env_file(path)
        if problem:
            problems.append(problem)
        if values:
            settings, source = values, path
            break
    for k, v in os.environ.items():  # environment wins, like the platform
        if k.startswith("FRE_") and v.strip():
            settings[k] = v.strip()
    return settings, source, problems


def build_uri(settings):
    """Same logic as the platform's config.build_uri_from_parts."""
    if settings.get("FRE_MONGODB_URI"):
        return settings["FRE_MONGODB_URI"]
    user = settings.get("FRE_MONGODB_USERNAME", "").strip()
    pw = settings.get("FRE_MONGODB_PASSWORD", "").strip()
    host = settings.get("FRE_MONGODB_HOST", "").strip()
    if not (user or pw or host):
        return None
    if not (user and pw and host):
        sys.exit("incomplete MongoDB settings: need FRE_MONGODB_USERNAME, _PASSWORD and _HOST")
    host = host.removeprefix("mongodb+srv://").strip("/")
    return f"mongodb+srv://{quote_plus(user)}:{quote_plus(pw)}@{host}/?retryWrites=true&w=majority"


def setting(settings, name):
    return settings.get(name) or PLATFORM_DEFAULTS.get(name)


def iter_docs(datadir, since, all_states, settings, experiment_id):
    station = settings.get("FRE_STATION_ID") or socket.gethostname()  # platform default
    seen_state_hours = set()
    for path in sorted(glob.glob(os.path.join(datadir, "relays_*.jsonl"))):
        day = os.path.basename(path)[len("relays_"):-len(".jsonl")]
        if since and day < since:
            continue
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue  # e.g. half-written last line after a power cut
                if rec.get("type") == "state" and not all_states:
                    hour = (rec.get("host"), rec["ts_utc"][:13])
                    if hour in seen_state_hours:
                        continue
                    seen_state_hours.add(hour)
                key = f'{rec.get("host")}|{rec["ts_utc"]}|{rec.get("type")}|{rec.get("raw", "")}'
                doc = {k: v for k, v in rec.items() if k not in ("ts_utc", "schema_version")}
                doc.update({
                    "_id": "relay:" + hashlib.sha1(key.encode()).hexdigest(),
                    "schema_version": SCHEMA_VERSION,
                    "dataset_version": setting(settings, "FRE_DATASET_VERSION"),
                    "experiment_id": experiment_id,
                    "station_id": station,
                    "ts": dt.datetime.fromisoformat(rec["ts_utc"]),
                    "source": "relay-monitor",
                })
                yield doc


def connect(uri):
    from pymongo import MongoClient
    return MongoClient(uri, appname="fre-relay-monitor", serverSelectionTimeoutMS=10000,
                       retryWrites=True, tz_aware=True, w="majority")


def upload(coll, docs):
    from pymongo import UpdateOne
    from pymongo.errors import BulkWriteError
    new = existing = 0
    for i in range(0, len(docs), 500):
        batch = docs[i:i + 500]
        ops = [UpdateOne({"_id": d["_id"]},
                         {"$setOnInsert": {k: v for k, v in d.items() if k != "_id"}},
                         upsert=True) for d in batch]
        try:
            r = coll.bulk_write(ops, ordered=False)
        except BulkWriteError as e:
            sys.exit(f"write errors, stopping: {e.details.get('writeErrors', [])[:1]}")
        new += r.upserted_count
        existing += len(batch) - r.upserted_count
    return new, existing


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--datadir", default=os.path.expanduser("~/FRE-Relay-Data"))
    ap.add_argument("--since", help="only files from this UTC day on (YYYY-MM-DD)")
    ap.add_argument("--env-file", help="settings file to use instead of the platform's")
    ap.add_argument("--collection", default="relay_events")
    ap.add_argument("--experiment-id", default="relay-switching-001",
                    help="experiment_id for the relay docs; keep it SEPARATE from the "
                         "platform's baseline-001 so relay data is not mixed into the baseline")
    ap.add_argument("--all-states", action="store_true",
                    help="upload every 60 s heartbeat instead of one per hour")
    ap.add_argument("--ping", action="store_true", help="test the Atlas login (writes nothing)")
    ap.add_argument("--commit", action="store_true", help="actually write to MongoDB")
    args = ap.parse_args()

    settings, source, problems = load_settings(args.env_file)
    uri = build_uri(settings)
    db_name = setting(settings, "FRE_MONGODB_DB")

    print(f"settings file : {source or 'none found'}")
    for p in problems:
        print(f"  note: {p}")
    print(f"credentials   : {'found' if uri else 'NOT found'}")
    print(f"target        : {db_name}.{args.collection}")
    print(f"station_id    : {settings.get('FRE_STATION_ID') or socket.gethostname()}")
    experiment_id = args.experiment_id
    print(f"experiment_id : {experiment_id}   "
          f"dataset_version: {setting(settings, 'FRE_DATASET_VERSION')}")
    if experiment_id == "baseline-001":
        print("  WARNING: 'baseline-001' is the platform's PASSIVE baseline experiment. "
              "Use a separate id (e.g. relay-switching-001) so relay data is not mixed in.")

    docs = list(iter_docs(args.datadir, args.since, args.all_states, settings, experiment_id))
    counts = {}
    for d in docs:
        counts[d["type"]] = counts.get(d["type"], 0) + 1
    print(f"documents     : {len(docs)} {counts}")

    if (args.ping or args.commit) and not uri:
        sys.exit("No MongoDB credentials found -- see the notes above.")
    if args.ping:
        client = connect(uri)
        client.admin.command("ping")
        print("ping          : OK (login works)")
    if not args.commit:
        print("DRY RUN -- nothing written. Add --commit to upload.")
        return
    new, existing = upload(connect(uri)[db_name][args.collection], docs)
    print(f"uploaded {new} new, {existing} were already there")


if __name__ == "__main__":
    main()
