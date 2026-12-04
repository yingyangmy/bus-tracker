#!/usr/bin/env python3
"""
Headless bus tracker, built to run on GitHub Actions (no computer of yours needed).

  python tracker.py --check         test the setup: finds your route and stop, tries the live feed
  python tracker.py --minutes 275   record departures for N minutes, then rebuild timetable.md
  python tracker.py --report        only rebuild timetable.md from data/departures.csv

Which buses and stops to watch is set in watches.json.
"""
import argparse, csv, io, json, math, os, re, statistics, tempfile, time, urllib.request, zipfile
from datetime import datetime, timezone, timedelta
from google.transit import gtfs_realtime_pb2

API = "https://api.data.gov.my"
HERE = os.path.dirname(os.path.abspath(__file__))
CSV_PATH = os.path.join(HERE, "data", "departures.csv")
TZ = timezone(timedelta(hours=8))  # Malaysia time
POLL = 30
CACHE = os.path.join(tempfile.gettempdir(), "bus_static")
os.makedirs(CACHE, exist_ok=True)


def get(url, timeout=60, tries=3):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 bus-schedule-tracker"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(5)


def rows(cat, name):
    p = os.path.join(CACHE, cat + ".zip")
    if not os.path.exists(p):
        data = get("%s/gtfs-static/prasarana?category=%s" % (API, cat), 180)
        with open(p, "wb") as f:
            f.write(data)
    with zipfile.ZipFile(p) as z, z.open(name) as f:
        yield from csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig"))


def norm(s):
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).split()


def dist(lat1, lon1, lat2, lon2):
    p = math.pi / 180
    a = math.sin((lat2 - lat1) * p / 2) ** 2 + math.cos(lat1 * p) * math.cos(lat2 * p) * math.sin((lon2 - lon1) * p / 2) ** 2
    return 12742000 * math.asin(math.sqrt(a))


def resolve(w):
    """Turn a watches.json entry into a route id, trip ids and stop coordinates."""
    want = w["route"].lower()
    cats = ["rapid-bus-kl", "rapid-bus-mrtfeeder"] if w["cat"] == "auto" else [w["cat"]]
    listing = []
    for cat in cats:
        routes = list(rows(cat, "routes.txt"))
        # The route number (e.g. T780) may sit in route_short_name, route_long_name or route_id.
        hit = [r for r in routes if want in ([r["route_id"].lower()] + norm(r.get("route_short_name") or "")
                                             + norm(r.get("route_long_name") or ""))]
        if hit:
            break
        listing.append("-- %s (%d routes), first 30 as id | short name | long name:" % (cat, len(routes)))
        listing += ["%s | %s | %s" % (r["route_id"], r.get("route_short_name") or "", r.get("route_long_name") or "")
                    for r in routes[:30]]
    else:
        raise SystemExit("Route %r was not found. Categories searched:\n%s" % (w["route"], "\n".join(listing)))
    rid = hit[0]["route_id"]
    trips = {r["trip_id"] for r in rows(cat, "trips.txt") if r["route_id"] == rid}
    order, seen = [], set()
    for r in rows(cat, "stop_times.txt"):
        if r["trip_id"] in trips and r["stop_id"] not in seen:
            seen.add(r["stop_id"])
            order.append(r["stop_id"])
    info = {r["stop_id"]: r for r in rows(cat, "stops.txt") if r["stop_id"] in seen}
    stops = [info[i] for i in order if i in info]
    if w.get("stop_id"):  # optional exact choice, e.g. "stop_id": "1001234"
        cand = [s for s in stops if s["stop_id"] == str(w["stop_id"])]
    else:
        words = norm(w["stop"])
        cand = [s for s in stops if all(x in norm(s["stop_name"] + " " + (s.get("stop_code") or "")) for x in words)]
    if not cand:
        raise SystemExit("No stop matching %r on route %s. Stops on this route, as name [id]: %s"
                         % (w.get("stop_id") or w["stop"], w["route"], ["%s [%s]" % (s["stop_name"], s["stop_id"]) for s in stops]))
    s = cand[0]
    near = sorted([(round(dist(float(x["stop_lat"]), float(x["stop_lon"]), float(s["stop_lat"]), float(s["stop_lon"]))),
                    "%s [%s]" % (x["stop_name"], x["stop_id"])) for x in stops if x["stop_id"] != s["stop_id"]])
    return {"near": [n for n in near if n[0] <= 250], "name": w.get("name") or "%s - %s" % (w["route"], s["stop_name"]), "cat": cat, "rid": rid,
            "trips": trips, "stop": s["stop_name"], "stop_id": s["stop_id"], "lat": float(s["stop_lat"]),
            "lon": float(s["stop_lon"]), "radius": float(w.get("radius", 60)),
            "cands": ["%s [%s]" % (x["stop_name"], x["stop_id"]) for x in cand], "n": len(stops),
            "fcats": cats, "digits": re.sub(r"\D", "", w["route"]),
            "ids": ({rid.lower(), want, (hit[0].get("route_short_name") or "").lower()} - {""})
                   | {str(x).lower() for x in w.get("route_ids", [])}}


def similar(r, vs):
    """Route ids in a live feed that contain the route's number, for troubleshooting."""
    return sorted({v[0] for v in vs if r["digits"] and r["digits"] in v[0]})[:10]


def fetch(cat):
    fm = gtfs_realtime_pb2.FeedMessage()
    fm.ParseFromString(get("%s/gtfs-realtime/vehicle-position/prasarana?category=%s" % (API, cat), 30))
    out = []
    for e in fm.entity:
        if e.HasField("vehicle") and e.vehicle.HasField("position"):
            v = e.vehicle
            out.append((v.trip.route_id, v.trip.trip_id, v.vehicle.id or v.vehicle.label or e.id,
                        v.position.latitude, v.position.longitude, v.timestamp or int(time.time())))
    return out


def svc_map(r):
    return {t["trip_id"]: (t.get("service_id") or t["trip_id"].split("_")[0])
            for t in rows(r["cat"], "trips.txt") if t["route_id"] == r["rid"]}


def frequencies(r):
    """Official time bands and gaps between buses, if the timetable file gives them (frequencies.txt)."""
    svc, out = svc_map(r), {}
    try:
        for row in rows(r["cat"], "frequencies.txt"):
            if row["trip_id"] in svc:
                out.setdefault(svc[row["trip_id"]], set()).add(
                    (row["start_time"][:5], row["end_time"][:5], round(int(row["headway_secs"]) / 60)))
    except KeyError:  # the file is not in this timetable
        return {}
    return {k: sorted(v) for k, v in out.items()}


def scheduled(r):
    """Official scheduled departure times at the watched stop, from Prasarana's timetable file."""
    svc = svc_map(r)
    best = {}
    for row in rows(r["cat"], "stop_times.txt"):
        tid = row["trip_id"]
        if tid in svc and row["stop_id"] == r["stop_id"]:
            seq = int(row.get("stop_sequence") or 0)
            if tid not in best or seq < best[tid][0]:  # a loop passes its start stop twice; keep the start
                best[tid] = (seq, (row.get("departure_time") or row.get("arrival_time") or "")[:5])
    out = {}
    for tid, (_, tm) in best.items():
        out.setdefault(svc[tid], []).append(tm)
    return {k: sorted(v) for k, v in out.items()}


def fetch_raw(cat):
    """Every vehicle in a live feed with all the names it might go by."""
    fm = gtfs_realtime_pb2.FeedMessage()
    fm.ParseFromString(get("%s/gtfs-realtime/vehicle-position/prasarana?category=%s" % (API, cat), 30))
    out = []
    for e in fm.entity:
        if e.HasField("vehicle"):
            v = e.vehicle
            out.append({"names": [x for x in (e.id, v.vehicle.id, v.vehicle.label, v.vehicle.license_plate) if x],
                        "route": v.trip.route_id, "trip": v.trip.trip_id,
                        "lat": v.position.latitude, "lon": v.position.longitude, "ts": v.timestamp})
    return out


def find_vehicles(w, r):
    """Look for specific buses (names from the bus kiosk) in the live feeds, whatever route they are on."""
    terms = [str(x).lower() for x in w.get("find_vehicles", [])]
    if not terms:
        return
    print("Looking for these buses in the live feeds, under any route:", terms)
    for c in r["fcats"]:
        try:
            vs = fetch_raw(c)
        except Exception as e:
            print("Feed %s: ERROR %s" % (c, e))
            continue
        hits = [v for v in vs if any(t in n.lower() for n in v["names"] for t in terms)]
        print("Feed %s: %d vehicles, %d match." % (c, len(vs), len(hits)))
        for v in hits:
            print("  %s | route id %r | trip id %r | %d m from the stop | position %d s old"
                  % (" / ".join(v["names"]), v["route"], v["trip"],
                     dist(v["lat"], v["lon"], r["lat"], r["lon"]), time.time() - v["ts"]))
        if not hits:
            names = sorted({n for v in vs for n in v["names"]})
            print("  Not found. Names used in this feed: " + " ".join(names[:400]))


EXTRA_FEEDS = ["rapid-bus-lrtfeeder", "rapid-bus-lrt", "rapid-bus-feeder"]  # not in the official documentation


def probe_extra(r):
    """Try feed names the documentation does not list, in case one carries this route."""
    print("Trying live feed names that are not in the official documentation:")
    for c in EXTRA_FEEDS:
        try:
            vs = fetch_raw(c)
        except Exception as e:
            print("  %s: not available (%s)" % (c, str(e)[:100]))
            continue
        mine = [v for v in vs if v["route"].lower() in r["ids"] or v["trip"] in r["trips"]]
        print("  %s: %d vehicles, %d on this route. Route ids: %s"
              % (c, len(vs), len(mine), sorted({v["route"] for v in vs})[:12]))


def check(ws):
    for w in ws:
        r = resolve(w)
        print("== %s ==" % r["name"])
        print("Found in feed category %s. Route id %s, %d stops." % (r["cat"], r["rid"], r["n"]))
        print("Watching stop: %s [id %s] (%.5f, %.5f), radius %d m"
              % (r["stop"], r["stop_id"], r["lat"], r["lon"], r["radius"]))
        if len(r["cands"]) > 1:
            print("Other stops also matched (the first is used):", r["cands"][1:])
        for d, n in r["near"]:
            print("  Other stop on this route %d m away: %s" % (d, n))
        try:
            for k, v in sorted(scheduled(r).items()):
                print("  Official schedule at this stop, service %s (%d departures): %s" % (k, len(v), " ".join(v)))
            fr = frequencies(r)
            for k, v in sorted(fr.items()):
                print("  Official time bands, service %s: %s" % (k, "; ".join("%s to %s every %d min" % x for x in v)))
            if not fr:
                print("  This timetable file has no time bands (no frequencies.txt for this route).")
        except Exception as e:
            print("  Could not read the official schedule:", e)
        now = time.time()
        for c in r["fcats"]:
            try:
                vs = fetch(c)
            except Exception as e:
                print("Live feed %s: ERROR %s" % (c, e))
                continue
            mine = [v for v in vs if v[0].lower() in r["ids"] or v[1] in r["trips"]]
            print("Live feed %s: %d vehicles in total, %d on this route right now." % (c, len(vs), len(mine)))
            for v in mine:
                print("  bus %s is %d m from the stop (position is %d s old)" % (v[2], dist(v[3], v[4], r["lat"], r["lon"]), now - v[5]))
            if not mine:
                print("  No buses matched here. Zero is normal outside service hours (about 6 am to 11 pm).")
                print("  Route ids in this feed that contain %r: %s" % (r["digits"], similar(r, vs)))
                cnt = {}
                for v in vs:
                    cnt[v[0]] = cnt.get(v[0], 0) + 1
                print("  All route ids in this feed, with vehicle counts:",
                      ", ".join("%s(%d)" % (k or "<blank>", n) for k, n in sorted(cnt.items())))
                print("  Timetable route id is %s; sample trip ids from the timetable: %s" % (r["rid"], sorted(r["trips"])[:3]))
                print("  Sample live (route id, trip id) pairs:", [(v[0], v[1]) for v in vs[:4]])
            close = sorted((round(dist(v[3], v[4], r["lat"], r["lon"])), v[2], v[0], v[1]) for v in vs)
            close = [x for x in close if x[0] <= 400]
            print("  Vehicles within 400 m of the stop, any route (metres, bus id, route id, trip id): %s" % close)
        find_vehicles(w, r)
        probe_extra(r)


def track(ws, minutes):
    rs = [resolve(w) for w in ws]
    os.makedirs(os.path.dirname(CSV_PATH), exist_ok=True)
    new = not os.path.exists(CSV_PATH)
    f = open(CSV_PATH, "a", newline="")
    wr = csv.writer(f)
    if new:
        wr.writerow(["watch", "departed_at_myt", "vehicle", "ts"])
    state, end, cats = {}, time.time() + minutes * 60, {c for r in rs for c in r["fcats"]}
    last_beat, logged = 0, 0
    print("Tracking %d watch(es) for %d minutes" % (len(rs), minutes), flush=True)
    while time.time() < end:
        t0, feeds = time.time(), {}
        for c in cats:
            try:
                feeds[c] = fetch(c)
            except Exception as e:
                print("feed error", c, e, flush=True)
        now = time.time()
        beat = now - last_beat >= 600
        if beat:
            last_beat = now
        near = {}
        for r in rs:
            near[r["name"]] = []
            for rid, tid, vid, la, lo, ts in [v for c in r["fcats"] for v in feeds.get(c, [])]:
                if rid.lower() not in r["ids"] and tid not in r["trips"]:
                    continue
                if now - ts > 180:  # stale position
                    continue
                d = dist(la, lo, r["lat"], r["lon"])
                near[r["name"]].append(d)
                st = state.setdefault((r["name"], vid), {"in": False, "last": 0})
                if d <= r["radius"]:
                    st["in"] = True
                elif d > r["radius"] * 1.5 and st["in"]:  # bus has left the stop area
                    st["in"] = False
                    if ts - st["last"] > 300:
                        st["last"] = ts
                        wr.writerow([r["name"], datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d %H:%M:%S"), vid, ts])
                        f.flush()
                        logged += 1
                        print("%s DEPARTURE logged: bus %s left %s" % (datetime.now(TZ).strftime("%H:%M"), vid, r["name"]), flush=True)
        if beat:
            for r in rs:
                ds = near[r["name"]]
                allv = [v for c in r["fcats"] for v in feeds.get(c, [])]
                print("%s %s: %d bus(es) on route now, closest %s from the stop; %d departure(s) logged this run; "
                      "%d vehicles in feed%s"
                      % (datetime.now(TZ).strftime("%H:%M"), r["name"], len(ds),
                         ("%d m" % min(ds)) if ds else "n/a", logged, len(allv),
                         "" if ds else "; similar route ids in feed: %s" % similar(r, allv)), flush=True)
        time.sleep(max(1, POLL - (time.time() - t0)))
    f.close()


def sched(dd):
    """dd: {date: [minutes since midnight]} -> (typical times, per-hour stats)."""
    n = len(dd)
    pts = sorted((m, day) for day, ms in dd.items() for m in ms)
    cl = []
    for m, day in pts:
        if cl and m - cl[-1][-1][0] <= 6 and m - cl[-1][0][0] <= 12:
            cl[-1].append((m, day))
        else:
            cl.append([(m, day)])
    need, times = max(1, math.ceil(n * 0.4)), []
    for c in cl:
        seen = len({d for _, d in c})
        if seen >= need:
            times.append(("%02d:%02d" % divmod(int(statistics.median(m for m, _ in c)), 60), seen))
    gaps, cnt = {}, {}
    for ms in dd.values():
        ms.sort()
        for i, m in enumerate(ms):
            cnt[m // 60] = cnt.get(m // 60, 0) + 1
            if i and 0 < m - ms[i - 1] <= 120:
                gaps.setdefault(m // 60, []).append(m - ms[i - 1])
    return times, [(h, round(cnt[h] / n, 1), round(statistics.median(gaps[h])) if h in gaps else None) for h in sorted(cnt)]


def report():
    if not os.path.exists(CSV_PATH):
        return
    data = {}
    with open(CSV_PATH, newline="") as f:
        for r in csv.DictReader(f):
            data.setdefault(r["watch"], set()).add((r["vehicle"], int(r["ts"])))
    out = ["# Observed bus timetable", "",
           "Built from live GPS data. Times are Malaysia time and can lag the real departure by up to a minute.", ""]
    for name, items in sorted(data.items()):
        by = {}
        for _, t in sorted(items, key=lambda x: x[1]):
            d = datetime.fromtimestamp(t, TZ)
            k = "Weekday" if d.weekday() < 5 else ("Saturday", "Sunday")[d.weekday() - 5]
            by.setdefault(k, {}).setdefault(d.date().isoformat(), []).append(d.hour * 60 + d.minute)
        out += ["## " + name, ""]
        for k in ("Weekday", "Saturday", "Sunday"):
            if k not in by:
                continue
            n = len(by[k])
            times, hours = sched(by[k])
            out.append("### %s (%d day%s of data)" % (k, n, "" if n == 1 else "s"))
            out.append("")
            out.append("Typical departures: " + (", ".join("%s (%d/%d days)" % (t, s, n) for t, s in times) or "not enough repeat data yet"))
            out += ["", "| Hour | Buses per day | Typical gap |", "|---|---|---|"]
            out += ["| %02d:00 | %s | %s |" % (h, c, ("%d min" % g) if g else "-") for h, c, g in hours]
            out.append("")
    with open(os.path.join(HERE, "timetable.md"), "w") as f:
        f.write("\n".join(out))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--minutes", type=int, default=0)
    a = ap.parse_args()
    with open(os.path.join(HERE, "watches.json")) as f:
        watches = json.load(f)
    if a.check:
        check(watches)
    elif a.minutes:
        try:
            track(watches, a.minutes)
        finally:
            report()
    else:
        report()
