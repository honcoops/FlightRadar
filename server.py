#!/usr/bin/env python3
"""Flight display backend. Python 3.8+, standard library only.

Polls free ADS-B aggregators for aircraft near a location, enriches them with
route / aircraft info from adsbdb.com, and serves JSON + the web UI.
"""
import csv, hashlib, hmac, io, ipaddress, json, platform, re, math, os, secrets, shutil, socket, sqlite3, subprocess, threading, time, urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler

import insights

BASE = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(BASE, "config.json")
CACHE_PATH = os.path.join(BASE, "cache.json")
UA = {"User-Agent": "personal-flight-display/1.0 (non-commercial hobby project)"}
ROUTE_TTL = 6 * 3600
MISS_TTL = 1800



def atomic_write(path, text):
    """Write via a temp file + rename so a power cut can never leave a half-written (corrupt) file behind."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def load_cfg():
    for p in (CFG_PATH, CFG_PATH + ".bak"):
        try:
            with open(p, encoding="utf-8") as f:
                c = json.load(f)
            if p != CFG_PATH:
                print("WARNING: config.json is unreadable; using the last good copy (config.json.bak)")
            return c
        except (OSError, ValueError) as e:
            print("config: cannot read %s: %s" % (os.path.basename(p), e))
    raise SystemExit("config.json is missing or corrupt and there is no usable config.json.bak")


cfg = load_cfg()
if not cfg.get("aviationstack_key") and cfg.get("aviationstackapi_key"):     # the example file used this name for a while
    cfg["aviationstack_key"] = cfg["aviationstackapi_key"]
lock = threading.Lock()
state = {"ts": 0, "planes": [], "source": None, "error": None}
cache = {"geo": {}, "route": {}, "aircraft": {}, "type_photo": {}, "logo_miss": {}}
if os.path.exists(CACHE_PATH):
    try:
        cache.update(json.load(open(CACHE_PATH, encoding="utf-8")))
    except Exception:
        pass
# Photos known to be wrong at the source (adsbdb / airport-data.com link some registrations to a picture of a different
# aircraft, and that picture would then be reused for every plane of the same type). Entries are matched as substrings of
# the photo URL; add your own to "photo_blocklist" in config.json, or to photo_blocklist.json.
PHOTO_BLOCK = set()
try:
    PHOTO_BLOCK.update(json.load(open(os.path.join(BASE, "photo_blocklist.json"), encoding="utf-8")))
except Exception:
    pass
PHOTO_BLOCK.update(str(x) for x in (cfg.get("photo_blocklist") or []))


def bad_photo(u):
    return bool(u) and any(b and b in u for b in PHOTO_BLOCK)


for _a in cache["aircraft"].values():
    if _a and bad_photo(_a.get("photo")):
        _a["photo"] = None
for _k in [k for k, v in cache["type_photo"].items() if bad_photo(v)]:
    del cache["type_photo"][_k]
# drop route entries cached before airline_iata existed so they refresh once
for _k in [k for k, e in cache["route"].items() if e.get("v") and "candidates" not in e["v"]]:
    del cache["route"][_k]
for _k in ("show_paths", "show_map", "show_table", "show_airports", "show_counter", "show_lanes", "show_routes", "show_airways",
           "show_stats", "show_weather", "show_highlights", "show_rain", "achievement_sound"):
    cfg.setdefault(_k, True)
cfg.setdefault("show_type", True)
cfg.setdefault("cycle_pages", True)     # rotate to the routes / stats pages automatically; False = stay on the live view
# Installs still on the original feed list move to the current one (airplanes.live now needs a key, adsb.lol allows 500 requests a day).
_ADSBFI = "https://opendata.adsb.fi/api/v3/lat/{lat}/lon/{lon}/dist/{radius}"
_ADSBLOL = "https://api.adsb.lol/v2/point/{lat}/{lon}/{radius}"
if cfg.get("sources") == [_ADSBLOL, "https://api.airplanes.live/v2/point/{lat}/{lon}/{radius}",
                          "https://opendata.adsb.fi/api/v2/lat/{lat}/lon/{lon}/dist/{radius}"]:
    cfg["sources"] = [_ADSBFI, _ADSBLOL]
cfg.setdefault("flip_minutes", 30)      # minutes between mirror-flips of the whole layout (burn-in protection); 0 = never
cfg.setdefault("routes_every_s", 90)     # seconds on the live view between visits to the top-routes page
cfg.setdefault("routes_dwell_s", 20)     # seconds the top-routes page stays up
cfg.setdefault("history_days", 14)       # how long raw position history is kept (flight log + lane counts are kept longer)
STATS_PATH = os.path.join(BASE, "stats.json")   # becomes stats-<location>.json in open_location()
seen = set()            # distinct flights (hex|callsign) seen airborne today
seen_date = time.strftime("%Y-%m-%d")
stats_dirty = False
stats_saved = 0


def track(planes):
    """Count each distinct airborne flight once per local calendar day; persisted so restarts don't reset it."""
    global seen, seen_date, stats_dirty, stats_saved
    today = time.strftime("%Y-%m-%d")
    if today != seen_date:
        seen, seen_date, stats_dirty = set(), today, True
    for p in planes:
        if p["ground"]:
            continue
        key = p["hex"] + "|" + p["callsign"]
        if key in seen:
            continue
        if p["callsign"] and (p["hex"] + "|") in seen:   # callsign arrived late: same flight, don't recount
            seen.discard(p["hex"] + "|")
        seen.add(key)
        stats_dirty = True
    if stats_dirty and time.time() - stats_saved > 30:
        try:
            atomic_write(STATS_PATH, json.dumps({"date": seen_date, "flights": sorted(seen)}))
            stats_dirty, stats_saved = False, time.time()
        except Exception:
            pass
cfg.setdefault("airport_radius_mi", 100)
AIRPORT_PATH = os.path.join(BASE, "airports.json")
airports = []
airports_state = {"ready": False}


def load_airports():
    """Cache a filtered OurAirports list (public domain): large airports plus any with an IATA code."""
    global airports
    try:
        stale = False
        if os.path.exists(AIRPORT_PATH):
            try:
                stale = "elev" not in json.load(open(AIRPORT_PATH, encoding="utf-8"))[0]     # older cache: no field elevations yet
            except Exception:
                stale = False
        have = os.path.exists(AIRPORT_PATH)
        if stale or not have:
          try:
            req = urllib.request.Request("https://davidmegginson.github.io/ourairports-data/airports.csv", headers=UA)
            with urllib.request.urlopen(req, timeout=60) as r:
                text = r.read().decode("utf-8")
            out = []
            for row in csv.DictReader(io.StringIO(text)):
                t = row["type"]
                if t not in ("large_airport", "medium_airport", "small_airport"):
                    continue
                iata = row.get("iata_code", "").strip()
                if not (t == "large_airport" or iata):
                    continue
                out.append({"icao": row.get("gps_code") or row["ident"], "iata": iata or None,
                            "name": row["name"], "city": row.get("municipality"), "type": t,
                            "lat": float(row["latitude_deg"]), "lon": float(row["longitude_deg"]),
                            "elev": int(float(row["elevation_ft"])) if row.get("elevation_ft") else None})
            atomic_write(AIRPORT_PATH, json.dumps(out))
          except Exception:
            if not have:
                raise                                   # no cache at all: report the error; otherwise keep using the old file
        airports = json.load(open(AIRPORT_PATH, encoding="utf-8"))
        airports_state["ready"] = True
    except Exception as e:
        airports_state["error"] = str(e)
TILE_DIR = os.path.join(BASE, "tiles")
LOGO_DIR = os.path.join(BASE, "logos")
PHOTO_DIR = os.path.join(BASE, "photos")
os.makedirs(LOGO_DIR, exist_ok=True)
os.makedirs(PHOTO_DIR, exist_ok=True)
LOGO_MISS_TTL = 14 * 86400
# airlines worth having on disk before the first plane shows up (IATA codes; missing ones are remembered and retried rarely)
COMMON_LOGOS = ("AA DL UA WN B6 AS NK F9 G4 HA SY MX OO 9E YV YX MQ OH QX ZW C5 G7 PT CP EV PD 5Y 5X FX 3S PO K4 GB KZ "
                "AC WS TS BA LH AF KL IB EK QR EY TK VS AM CM AV LA KE NH JL CX SQ QF NZ LX OS SN AZ TP SK AY EI LO "
                "BR CI AR UX VB VX FL XP U2 FR W6 LY SU ET MS SV SA AT TG MH GA AI VN Y4 Z0 QK RJ W8 DM 1I 2I").split()
photo_set = set()       # photo URLs we know about; only these may be fetched through /photo
types_dirty = False
pending = set()
wake = threading.Event()
cfg_ver = 1
pool = ThreadPoolExecutor(max_workers=3)


def http_json(url, timeout=10, headers=None):
    req = urllib.request.Request(url, headers=dict(UA, **(headers or {})))
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def save_cache():
    for _ in range(4):
        try:
            text = json.dumps(cache)            # other threads add entries as we go: retry if the dict changed under us
            break
        except RuntimeError:
            time.sleep(0.05)
    else:
        print("cache: could not snapshot cache.json this time")
        return
    try:
        atomic_write(CACHE_PATH, text)
    except Exception as e:
        print("cache: save failed:", e)


def _nominatim(q, limit):
    qs = urllib.parse.urlencode({"q": q, "format": "json", "limit": limit})
    return http_json("https://nominatim.openstreetmap.org/search?" + qs)


def geocode(addr, limit=1):
    """Exact match first; if the street isn't mapped, fall back to town/ZIP (approximate)."""
    res = _nominatim(addr, limit)
    if res:
        return res
    parts = [p.strip() for p in addr.split(",") if p.strip()]
    tried = set()
    for q in (", ".join(parts[1:]), ", ".join(parts[-2:])):
        if q and q not in tried and q != addr:
            tried.add(q)
            time.sleep(1.1)  # Nominatim asks for max 1 request/second
            res = _nominatim(q, limit)
            if res:
                for r in res:
                    r["display_name"] = "(approximate, street not found) " + r["display_name"]
                return res
    return []


def lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "localhost"


def save_cfg():
    text = json.dumps(cfg, indent=2)
    if os.path.exists(CFG_PATH):
        try:
            shutil.copyfile(CFG_PATH, CFG_PATH + ".bak")      # last known-good copy, used if config.json is ever unreadable
        except OSError:
            pass
    atomic_write(CFG_PATH, text)


def resolve_home():
    if cfg.get("lat") is not None and cfg.get("lon") is not None:
        return float(cfg["lat"]), float(cfg["lon"])
    addr = cfg.get("address", "").strip()
    if not addr:
        raise SystemExit("config.json needs either lat/lon or an address")
    if addr in cache["geo"]:
        return tuple(cache["geo"][addr])
    res = geocode(addr)
    if not res:
        raise SystemExit("Could not geocode address: " + addr)
    pos = (float(res[0]["lat"]), float(res[0]["lon"]))
    cache["geo"][addr] = pos
    save_cache()
    return pos


HOME = resolve_home()

# ---- time zone: set by the app (from the location, or "timezone" in config.json), not by whatever the Pi's OS is set to ----
TZ_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_+\-]*(/[A-Za-z0-9_+\-]+){0,2}$")
TZ_NAME = None


def detect_tz(lat, lon):
    """IANA zone name for a position, from open-meteo (the same service as the weather; the location is rounded to ~1 km)."""
    try:
        j = http_json("https://api.open-meteo.com/v1/forecast?latitude=%.2f&longitude=%.2f&current=temperature_2m&timezone=auto" % (lat, lon), timeout=6)
        z = j.get("timezone")
        return z if isinstance(z, str) and TZ_RE.match(z) else None
    except Exception:
        return None


def refresh_tz():
    """Work out the zone (explicit setting, else detected for HOME and remembered) and make the server's clock follow it."""
    global TZ_NAME
    want = str(cfg.get("timezone") or "").strip()
    if want and want.lower() != "auto" and TZ_RE.match(want):
        name = want
    else:
        key = "%.1f,%.1f" % HOME
        tzc = cache.setdefault("tz", {})
        name = tzc.get(key)
        if not name:
            name = detect_tz(*HOME)
            if name:
                tzc[key] = name
                save_cache()
    TZ_NAME = name
    if name and hasattr(time, "tzset"):            # Linux / macOS: this also drives sqlite's 'localtime'
        os.environ["TZ"] = name
        time.tzset()


refresh_tz()


def _tz_retry():
    """Offline at boot? Keep trying quietly until the zone is known."""
    while TZ_NAME is None and str(cfg.get("timezone") or "auto").lower() == "auto":
        time.sleep(60)
        refresh_tz()


# No PIN configured: make one, so a fresh install isn't open to everyone on the network. It is printed here, kept in
# config.json, and shown on the display itself (never to other devices). Set "allow_open_setup": true to opt out.
if not str(cfg.get("setup_pin") or "") and not cfg.get("allow_open_setup"):
    cfg["setup_pin"] = cfg["setup_pin_auto"] = "%06d" % secrets.randbelow(10 ** 6)
    try:
        save_cfg()
    except OSError as e:
        print("could not save the generated setup PIN:", e)
    print("Setup PIN (generated): %s   (also in config.json and on the display when it is idle)" % cfg["setup_pin"])


def dist_bearing(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    d = 2 * 3440.065 * math.asin(min(1, math.sqrt(a)))
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return d, (math.degrees(math.atan2(y, x)) + 360) % 360


def _ap_vrs(a):
    return {"iata": a.get("iata"), "icao": a.get("icao"), "lat": a.get("lat"), "lon": a.get("lon"),
            "city": a.get("location"), "name": a.get("name"), "country": a.get("countryiso2")}


def lookup_route(callsign):
    """Collect candidate legs from two free route databases. The right one is picked per-plane in merge()
    by checking it against the plane's live position/heading."""
    ent = cache["route"].get(callsign)
    if ent and time.time() - ent["t"] < (ROUTE_TTL if ent["v"] else MISS_TTL):
        return
    info = {"airline": None, "airline_icao": None, "airline_iata": None}
    cands, errors = [], 0

    def add(c):
        key = (c["origin"].get("icao"), c["destination"].get("icao"))
        if all((x["origin"].get("icao"), x["destination"].get("icao")) != key for x in cands):
            cands.append(c)

    if re.match(r"^[A-Z]{3}\d", callsign):      # airline-style callsigns only
        try:   # 1) adsb.lol standing data (fresher; lists multi-leg routes)
            j = http_json("https://vrs-standing-data.adsb.lol/routes/%s/%s.json" % (callsign[:2], callsign))
            aps = j.get("_airports") or []
            info["airline_icao"] = j.get("airline_code")
            for a, b in zip(aps, aps[1:]):
                add({"origin": _ap_vrs(a), "destination": _ap_vrs(b), "src": "adsb.lol"})
        except urllib.error.HTTPError as e:
            errors += e.code != 404
        except Exception:
            errors += 1
    try:       # 2) adsbdb (static, can be stale) - also supplies airline name / IATA code
        j = http_json("https://api.adsbdb.com/v0/callsign/" + urllib.parse.quote(callsign))
        fr = j.get("response", {})
        fr = fr.get("flightroute") if isinstance(fr, dict) else None
        if fr:
            def ap(a):
                a = a or {}
                return {"iata": a.get("iata_code"), "icao": a.get("icao_code"),
                        "lat": a.get("latitude"), "lon": a.get("longitude"),
                        "city": a.get("municipality"), "name": a.get("name"), "country": a.get("country_name")}
            al = fr.get("airline") or {}
            info.update(airline=al.get("name"), airline_icao=al.get("icao") or info["airline_icao"],
                        airline_iata=al.get("iata"))
            add({"origin": ap(fr.get("origin")), "destination": ap(fr.get("destination")), "src": "adsbdb"})
    except urllib.error.HTTPError as e:
        errors += e.code != 404
    except Exception:
        errors += 1
    if cands or info["airline"]:
        cache["route"][callsign] = {"t": time.time(), "v": dict(info, candidates=cands)}
    elif errors:   # transient failure: retry in about a minute
        cache["route"][callsign] = {"t": time.time() - MISS_TTL + 60, "v": None}
    else:
        cache["route"][callsign] = {"t": time.time(), "v": None}


# ---- live schedule lookups (the free route tables are static and often stale) ----
# FlightAware AeroAPI ("aeroapi_key") is tried first, then Aviationstack ("aviationstack_key"). Both are metered, so each has a
# monthly cap (and Aviationstack a daily one), requests are paced by a single worker, and every answer is cached.
LIVE_TTL = 6 * 3600
live_pool = ThreadPoolExecutor(max_workers=1)
_ap_index = {}
_gate = {}


def airport_info(code):
    if not _ap_index and airports:
        for a in airports:
            for k in (a.get("iata"), a.get("icao")):
                if k:
                    _ap_index.setdefault(k, a)
    return _ap_index.get(code) if code else None


def _leg(src, o, d):
    """o / d are (iata, icao, name, city); coordinates come from airports.json so the position check can use them."""
    def ap(t):
        a = airport_info(t[0]) or airport_info(t[1]) or {}
        return {"iata": t[0] or a.get("iata"), "icao": t[1] or a.get("icao"), "lat": a.get("lat"), "lon": a.get("lon"),
                "city": t[3] or a.get("city"), "name": t[2] or a.get("name")}
    return {"origin": ap(o), "destination": ap(d), "src": src}


def usage_ok(name, monthly, daily=None):
    u = cache.setdefault("usage", {}).get(name) or {}
    mo, dy = time.strftime("%Y-%m"), time.strftime("%Y-%m-%d")
    if u.get("month") == mo and u.get("n", 0) >= monthly:
        return False
    return not (daily is not None and u.get("day") == dy and u.get("dn", 0) >= daily)


def usage_bump(name, exhausted=None):
    u = cache.setdefault("usage", {}).setdefault(name, {})
    mo, dy = time.strftime("%Y-%m"), time.strftime("%Y-%m-%d")
    if u.get("month") != mo:
        u.update(month=mo, n=0)
    if u.get("day") != dy:
        u.update(day=dy, dn=0)
    u["n"] = exhausted if exhausted is not None else u["n"] + 1
    u["dn"] = u.get("dn", 0) + 1


def _throttle(name, gap):
    now = time.time()
    slot = max(now, _gate.get(name, 0))
    _gate[name] = slot + gap
    if slot > now:
        time.sleep(slot - now)


def _aero_legs(callsign):
    req = urllib.request.Request("https://aeroapi.flightaware.com/aeroapi/flights/%s?max_pages=1" % urllib.parse.quote(callsign),
                                 headers=dict(UA, **{"x-apikey": cfg["aeroapi_key"]}))
    _throttle("aero", 7)                                  # free tier allows 10 result sets a minute
    usage_bump("aero")
    with urllib.request.urlopen(req, timeout=20) as r:
        j = json.loads(r.read().decode("utf-8"))
    legs = []
    for fl in j.get("flights", []):
        o, d = fl.get("origin") or {}, fl.get("destination") or {}
        if fl.get("actual_off") and not fl.get("actual_on") and o and d:        # in the air right now
            legs.append(_leg("FlightAware", (o.get("code_iata"), o.get("code_icao") or o.get("code"), o.get("name"), o.get("city")),
                             (d.get("code_iata"), d.get("code_icao") or d.get("code"), d.get("name"), d.get("city"))))
    return legs


def _avs_legs(callsign, hexid):
    qs = urllib.parse.urlencode({"access_key": cfg["aviationstack_key"], "flight_icao": callsign, "limit": 20})
    _throttle("avs", 2)
    usage_bump("avs")
    j = http_json("https://api.aviationstack.com/v1/flights?" + qs, timeout=20)
    if j.get("error"):
        if "limit" in json.dumps(j["error"]).lower():
            usage_bump("avs", exhausted=10 ** 6)          # their quota is gone: stop asking until next month
        raise RuntimeError(str(j["error"])[:200])
    legs = []
    for f in j.get("data", []):
        if f.get("flight_status") in ("landed", "cancelled"):
            continue
        h = ((f.get("aircraft") or {}).get("icao24") or "").lower()
        if h and hexid and h != hexid.lower():                  # codeshares / other aircraft sharing the number
            continue
        d, a = f.get("departure") or {}, f.get("arrival") or {}
        if d.get("iata") and a.get("iata"):
            leg = _leg("Aviationstack", (d.get("iata"), d.get("icao"), d.get("airport"), None), (a.get("iata"), a.get("icao"), a.get("airport"), None))
            if all((x["origin"]["iata"], x["destination"]["iata"]) != (leg["origin"]["iata"], leg["destination"]["iata"]) for x in legs):
                legs.append(leg)
    return legs


def lookup_live(callsign, hexid):
    try:
        if not any(q["callsign"] == callsign for q in raw_planes):      # plane left while this waited in the queue
            return
        legs, errs = None, []
        if cfg.get("aeroapi_key") and usage_ok("aero", cfg.get("aeroapi_monthly_limit", 800)):
            try:
                legs = _aero_legs(callsign)
            except Exception as e:
                legs = None
                errs.append("FlightAware: %s" % e)
        if not legs and cfg.get("aviationstack_key") and usage_ok("avs", cfg.get("aviationstack_monthly_limit", 85),
                                                                 cfg.get("aviationstack_daily_limit", 3)):
            try:
                legs = _avs_legs(callsign, hexid)
            except Exception as e:
                legs = None
                errs.append("Aviationstack: %s" % e)
        now = time.time()
        cache.setdefault("live", {})[callsign] = {"t": now, "v": legs} if legs is not None else \
            {"t": now - LIVE_TTL + 300, "v": None, "err": "; ".join(errs) or "no source available (budget or key)"}   # retry in ~5 min
        save_cache()
    finally:
        pending.discard(("live", callsign))


def live_enabled():
    return bool(cfg.get("aeroapi_key") or cfg.get("aviationstack_key"))


def pick_route(p):
    """(route-table entry, leg that fits this plane). Static tables first; if none fits, a metered live lookup is queued."""
    cs = p["callsign"]
    rt = (cache["route"].get(cs) or {}).get("v") if cs else None
    pick = next((c for c in rt["candidates"] if route_plausible(p, c)), None) if rt else None
    if not pick and cs and not p["ground"] and re.match(r"^[A-Z]{3}\d", cs):
        lv = cache.get("live", {}).get(cs)
        if lv and time.time() - lv["t"] < LIVE_TTL:
            pick = next((c for c in lv["v"] or [] if route_plausible(p, c, loose=True)), None)   # live answers: already "in the air now"
        elif live_enabled() and ("live", cs) not in pending:
            pending.add(("live", cs))
            live_pool.submit(lookup_live, cs, p["hex"])
    return rt, pick


def lookup_aircraft(hexid):
    if hexid in cache["aircraft"]:
        return
    try:
        j = http_json("https://api.adsbdb.com/v0/aircraft/" + hexid)
        ac = j.get("response", {})
        ac = ac.get("aircraft") if isinstance(ac, dict) else None
        val = None
        if ac:
            val = {"type": ac.get("type"), "manufacturer": ac.get("manufacturer"),
                   "owner": ac.get("registered_owner"), "reg": ac.get("registration"),
                   "photo": None if bad_photo(ac.get("url_photo_thumbnail") or ac.get("url_photo")) else (ac.get("url_photo_thumbnail") or ac.get("url_photo"))}
        cache["aircraft"][hexid] = val
        if val and val["photo"]:
            photo_set.add(val["photo"])
    except Exception as e:
        if "404" in str(e):
            cache["aircraft"][hexid] = None  # permanent miss; transient errors retry later


def enrich(hexid, callsign):
    try:
        if callsign:
            lookup_route(callsign)
        lookup_aircraft(hexid)
        save_cache()
    finally:
        pending.discard((hexid, callsign))


START = time.time()
feed_stats = {}         # feed host -> counters, shown on the status page
clients = {}            # client ip -> last time it asked for /api/state (is the kiosk browser alive?)


def backoff_s(err, fails):
    """How long to leave a feed alone after it fails, so a refusal or a rate limit isn't hammered every poll."""
    code = getattr(err, "code", None)
    if code in (401, 403):
        return 3600                                       # refused (needs a key / blocked): retrying soon won't help
    wait = str((getattr(err, "headers", None) or {}).get("Retry-After", ""))
    if wait.isdigit():
        return max(5, min(int(wait), 6 * 3600))           # the feed says when to come back
    return min((10 if code == 429 else 5) * 2 ** min(fails - 1, 6), 300)


def fetch_aircraft():
    last = None
    r = cfg["radius_nm"]
    for tpl in cfg["sources"]:
        url = tpl.format(lat=HOME[0], lon=HOME[1], radius=r)
        host = urllib.parse.urlparse(url).netloc
        fs = feed_stats.setdefault(host, {"ok": 0, "fail": 0, "last_ok": 0, "last_err": None, "streak": 0, "until": 0})
        if time.time() < fs["until"]:
            last = last or "%s: %s" % (host, fs["last_err"])
            continue
        try:
            hdr = {"x-api-key": cfg["adsblol_key"]} if host == "api.adsb.lol" and cfg.get("adsblol_key") else None
            j = http_json(url, headers=hdr)
            ac = j.get("ac") if "ac" in j else j.get("aircraft")
            fs["ok"] += 1
            fs.update(last_ok=time.time(), streak=0, until=0)
            return ac or [], host
        except Exception as e:
            last = "%s: %s" % (host, e)
            fs["fail"] += 1
            fs["streak"] += 1
            fs.update(last_err=str(e)[:160], until=time.time() + backoff_s(e, fs["streak"]))
    raise RuntimeError(last)


def nearest_ap(lat, lon, max_nm=3.0):
    """(distance nm, airport dict) of the closest airport within max_nm of a point, or None."""
    best = None
    for ap in airports:
        if abs(ap["lat"] - lat) > 0.1 or abs(ap["lon"] - lon) > 0.15:
            continue
        d = dist_bearing(lat, lon, ap["lat"], ap["lon"])[0]
        if d <= max_nm and (best is None or d < best[0]):
            best = (d, ap)
    return best


def nearest_airport(lat, lon, max_nm=3.0):
    """IATA/ICAO code of the airport within max_nm of a point, or None."""
    b = nearest_ap(lat, lon, max_nm)
    return (b[1].get("iata") or b[1].get("icao")) if b else None


def build(ac):
    out = []
    for a in ac:
        if a.get("lat") is None or a.get("lon") is None:
            continue
        hexid = (a.get("hex") or "").lower().strip()
        if not hexid or hexid.startswith("~"):
            continue
        cs = (a.get("flight") or "").strip()
        d, b = dist_bearing(HOME[0], HOME[1], a["lat"], a["lon"])
        alt = a.get("alt_baro")
        ground = alt == "ground"
        gs0, vr0 = a.get("gs"), a.get("baro_rate")
        if (not ground and isinstance(alt, (int, float)) and isinstance(gs0, (int, float)) and gs0 < 40
                and (not isinstance(vr0, (int, float)) or abs(vr0) < 300)
                and (alt < 1000 or nearest_airport(a["lat"], a["lon"]))):
            ground = True        # parked / taxiing but not flagged: slow and level, within 3 nm of an airport (any elevation) or under 1,000 ft
        near = None
        if not ground and isinstance(alt, (int, float)) and alt < 3500:
            near = nearest_ap(a["lat"], a["lon"], 3.0)           # low and close to an airport: arriving, departing or on the runway
            el = near[1].get("elev") if near else None
            # Landing roll / take-off roll is fast (100+ kt) so the slow-and-level test above misses it. Barometric altitude is
            # pressure altitude (off by a few hundred ft on a high or low pressure day), hence the generous 250 ft band.
            if (el is not None and -1500 <= alt - el <= 250 and near[0] <= 2.0
                    and (not isinstance(vr0, (int, float)) or abs(vr0) < 500)):
                ground = True
        alt = None if ground or not isinstance(alt, (int, float)) else int(alt)
        p = {"hex": hexid, "callsign": cs, "reg": a.get("r"), "type_code": a.get("t"),
             "type_desc": a.get("desc"), "category": a.get("category"), "lat": a["lat"], "lon": a["lon"],
             "alt_ft": alt, "ground": ground, "gs_kt": a.get("gs"), "track": a.get("track"),
             "vrate": a.get("baro_rate"), "squawk": a.get("squawk"), "dbflags": a.get("dbFlags") or 0,
             "seen_pos": a.get("seen_pos", 0) or 0,
             "dist_nm": round(d, 2), "bearing": round(b)}
        if ground:
            p["near_ap"] = nearest_airport(a["lat"], a["lon"])
        elif near:
            p["ap_near"] = near[1].get("iata") or near[1].get("icao")      # airborne but at / next to an airport
        if cs and (hexid, cs) not in pending:
            r = cache["route"].get(cs)
            need_r = not r or time.time() - r["t"] > (ROUTE_TTL if r["v"] else MISS_TTL)
            if need_r or hexid not in cache["aircraft"]:
                pending.add((hexid, cs))
                pool.submit(enrich, hexid, cs)
        elif not cs and hexid not in cache["aircraft"] and (hexid, cs) not in pending:
            pending.add((hexid, cs))
            pool.submit(enrich, hexid, cs)
        out.append(p)
    out.sort(key=lambda p: p["dist_nm"])
    return out


def route_plausible(p, r, loose=False):
    """The callsign->route table is static and often stale (flight numbers get reused). Reject a route
    if the plane's live position / heading can't fit flying from origin to destination."""
    o, d = r.get("origin") or {}, r.get("destination") or {}
    if p["ground"] or any(o.get(k) is None or d.get(k) is None for k in ("lat", "lon")):
        return True
    L, b_od = dist_bearing(o["lat"], o["lon"], d["lat"], d["lon"])
    dO, bO = dist_bearing(o["lat"], o["lon"], p["lat"], p["lon"])
    dD, bD = dist_bearing(p["lat"], p["lon"], d["lat"], d["lon"])
    if dO <= 30 or dD <= 30:                 # near either end: departures/arrivals turn a lot
        return True
    if dO > L + 60 or dD > L + 60:           # not even between the two airports
        return False
    xt = abs(math.asin(max(-1, min(1, math.sin(dO / 3440.065) * math.sin(math.radians(bO - b_od))))) * 3440.065)
    if xt > (max(120, 0.25 * L) if loose else max(60, 0.12 * L)):     # too far off the direct track (live sources: allow real detours)
        return False
    if p.get("track") is not None and (p.get("gs_kt") or 0) > 150:
        if abs((p["track"] - bD + 540) % 360 - 180) > (90 if loose else 50):   # not flying toward the destination
            return False
    return True


def merge(planes):
    res = []
    for p in planes:
        q = dict(p)
        rt, pick = pick_route(p)
        if rt or pick:
            base = {k: (rt or {}).get(k) for k in ("airline", "airline_icao", "airline_iata")}
            rt = dict(base, origin=pick["origin"], destination=pick["destination"], src=pick["src"]) if pick \
                else dict(base, origin=None, destination=None, rejected=True)
        q["route"] = rt
        ac, tc = cache["aircraft"].get(p["hex"]), p.get("type_code")
        if tc:
            tp = cache["type_photo"]
            if ac and ac.get("photo") and tc not in tp:      # remember one photo per aircraft type for planes without their own
                tp[tc] = ac["photo"]
                photo_set.add(ac["photo"])
                globals()["types_dirty"] = True
            elif not (ac and ac.get("photo")) and tp.get(tc):
                ac = dict(ac or {"type": None, "manufacturer": None, "owner": None, "reg": p.get("reg")},
                          photo=tp[tc], generic=True)
        q["aircraft"] = ac
        sv = sess.get(p["hex"])
        q["since"] = sv["first"] if sv and not p["ground"] else None       # when this visit began (server clock): "on the radar for ..."
        if ins:
            q["tags"] = ins.tags(p)
            q["seen"] = ins.seen_info(p["hex"])
        res.append(q)
    return res


# ---------------------------------------------------------------------------------------------
# History: every airborne position is logged to history.db (sqlite, stdlib) so trails survive page
# refreshes / restarts, each visit is logged as a row in "flights", and traffic is counted into a grid
# ("lanes") that the radar draws as highlighted corridors.
# ---------------------------------------------------------------------------------------------
LEGACY_DB = os.path.join(BASE, "history.db")   # from before history was kept per location
DB_PATH = LEGACY_DB                                 # becomes history-<location>.db in open_location()
CUR_LOC = None
SESSION_GAP = 1800      # a plane unseen this long and then returning counts as a new visit
LOG_MIN_S = 20          # log a position at least this often...
LOG_TURN = 10           # ...or sooner when the heading changed this many degrees (keeps loops accurate)
LAT_STEP = 0.004        # lane grid cell, about 0.24 nm
LON_STEP = 0.005
dblock = threading.RLock()
db = None
sess = {}               # hex -> current visit
buf = []                # position rows waiting for the next flush
lane_pend = {}          # (cy, cx, dir) -> flights counted since the last flush
hist = {"error": None, "flushed": 0, "pruned": 0}


def loc_key(home):
    """Locations within ~0.1 degree (about 7 miles) share one history, so a small nudge to the pin doesn't start over."""
    return ("%.1f_%.1f" % (home[0], home[1])).replace("-0.0", "0.0")


def _legacy_home():
    """Roughly where the old single history.db was recorded: the middle of its earliest logged positions (None if unknown)."""
    try:
        c = sqlite3.connect("file:%s?mode=ro" % LEGACY_DB.replace("\\", "/"), uri=True)
        try:
            r = c.execute("SELECT AVG(lat), AVG(lon), COUNT(*) FROM (SELECT lat, lon FROM pos ORDER BY ts LIMIT 2000)").fetchone()
        finally:
            c.close()
        return (r[0], r[1]) if r and r[2] else None
    except Exception:
        return None


def history_path(home):
    """history-<location>.db; the pre-existing history.db is adopted by the location it was recorded at."""
    p = os.path.join(BASE, "history-%s.db" % loc_key(home))
    if not os.path.exists(p) and os.path.exists(LEGACY_DB):
        lh = _legacy_home()
        if lh and dist_bearing(lh[0], lh[1], home[0], home[1])[0] <= cfg["radius_nm"] * 1.3 + 5:
            for suf in ("", "-wal", "-shm"):
                if os.path.exists(LEGACY_DB + suf):
                    os.replace(LEGACY_DB + suf, p + suf)
            print("history: adopted history.db as %s" % os.path.basename(p))
    return p


def init_db():
    global db, LON_STEP
    db = sqlite3.connect(DB_PATH, check_same_thread=False)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS pos(hex TEXT, ts REAL, lat REAL, lon REAL, alt INTEGER, trk INTEGER);
        CREATE INDEX IF NOT EXISTS pos_hex_ts ON pos(hex, ts);
        CREATE INDEX IF NOT EXISTS pos_ts ON pos(ts);
        CREATE TABLE IF NOT EXISTS flights(id INTEGER PRIMARY KEY AUTOINCREMENT, hex TEXT, callsign TEXT, reg TEXT,
            type TEXT, origin TEXT, dest TEXT, first_ts REAL, last_ts REAL, min_dist REAL, max_alt INTEGER, pts INTEGER);
        CREATE INDEX IF NOT EXISTS fl_hex ON flights(hex, last_ts);
        CREATE INDEX IF NOT EXISTS fl_ts ON flights(last_ts);
        CREATE TABLE IF NOT EXISTS lanes(cy INTEGER, cx INTEGER, d INTEGER, n INTEGER, PRIMARY KEY(cy, cx, d)) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
    """)
    row = db.execute("SELECT v FROM meta WHERE k='lon_step'").fetchone()
    if row:
        LON_STEP = float(row[0])        # fixed when the DB was created so old counts stay aligned
    else:
        LON_STEP = round(LAT_STEP / max(0.2, math.cos(math.radians(HOME[0]))), 6)
        db.execute("INSERT INTO meta VALUES ('lon_step', ?)", (str(LON_STEP),))
    db.execute("INSERT OR IGNORE INTO meta VALUES ('home', ?)", ("%.5f,%.5f" % HOME,))
    db.commit()


def airline_names():
    """ICAO airline code -> name, from the route lookups already cached."""
    out = {}
    for e in list(cache["route"].values()):
        v = e.get("v") if isinstance(e, dict) else None
        if v and v.get("airline_icao") and v.get("airline"):
            out[v["airline_icao"]] = v["airline"]
    return out


ins = None          # sightings log, highlight tags, achievements, stats (insights.py); needs the history database


def open_location():
    """(Re)open everything that belongs to one place - position history, lanes, sightings, achievements, records and the
    "flights today" count - for HOME. Each location keeps its own, so moving the display never mixes them."""
    global db, ins, DB_PATH, STATS_PATH, CUR_LOC, seen, seen_date, stats_dirty
    with dblock:
        if db:
            try:
                flush_db(True)
                db.close()
            except Exception:
                pass
            try:
                atomic_write(STATS_PATH, json.dumps({"date": seen_date, "flights": sorted(seen)}))
            except Exception:
                pass
        db, ins = None, None
        sess.clear()
        buf.clear()
        lane_pend.clear()
        hist["error"] = None
        CUR_LOC = loc_key(HOME)
        STATS_PATH = os.path.join(BASE, "stats-%s.json" % CUR_LOC)
        seen, seen_date, stats_dirty = set(), time.strftime("%Y-%m-%d"), False
        try:
            _s = json.load(open(STATS_PATH, encoding="utf-8"))
            if _s.get("date") == seen_date:
                seen = set(_s.get("flights", []))
        except Exception:
            pass
        for c in (_corr_cache, _routes_cache, _dbcount):
            c["t"] = 0
            c["v"] = None
        try:
            DB_PATH = history_path(HOME)
            init_db()
        except Exception as e:
            db = None
            hist["error"] = "history disabled: %s" % e
        if db:
            try:
                ins = insights.Insights(db, dblock, cfg, UA, names_fn=airline_names, home_fn=lambda: HOME,
                                        aircraft_fn=lambda: cache["aircraft"])
            except Exception as e:
                hist["error"] = "insights disabled: %s" % e


def reset_stats():
    """Start this location's sightings, achievements, records, flight log and today's count from zero.
    Map trails (recent positions) and the lane counts are kept."""
    global ins
    with dblock:
        if not db:
            raise ValueError("History is disabled on this device, so there is nothing to reset")
        flush_db(True)
        for t in ("spotted", "records", "achv", "events", "flights"):
            db.execute("DELETE FROM " + t)
        db.execute("DELETE FROM meta WHERE k IN ('spotted_v1', 'stay_v1')")
        db.commit()
        if ins:                                   # forget what is held in memory too, or the next flush would write it back
            ins.sp.clear(); ins.type_n.clear(); ins.rec.clear(); ins.rec_dirty.clear(); ins.tiers.clear()
            ins.toasts, ins.ev_pend, ins.n_emerg = [], [], 0
        seen.clear()                              # open_location() saves this set to the stats file, then reloads it
        open_location()


def _session(hexid, now):
    row = db.execute("SELECT id, first_ts, callsign, reg, type, origin, dest, min_dist, max_alt, pts FROM flights "
                     "WHERE hex=? AND last_ts>=? ORDER BY last_ts DESC LIMIT 1", (hexid, now - SESSION_GAP)).fetchone()
    if row:     # server restarted mid-visit: carry on with the same row
        s = {"new": False, "id": row[0], "first": row[1], "cs": row[2] or "", "reg": row[3], "type": row[4], "origin": row[5],
             "dest": row[6], "min_dist": row[7] if row[7] is not None else 1e9, "max_alt": row[8] or 0, "pts": row[9] or 0}
    else:
        cur = db.execute("INSERT INTO flights(hex, first_ts, last_ts, pts) VALUES (?,?,?,0)", (hexid, now, now))
        s = {"new": True, "id": cur.lastrowid, "first": now, "cs": "", "reg": None, "type": None, "origin": None, "dest": None,
             "min_dist": 1e9, "max_alt": 0, "pts": 0}
    s.update(last=now, lp=None, fx=None, cells=set(), dirty=True)
    return s


def _count_lane(s, lat, lon, trk, ft):
    """Count this flight once in every lane cell (per direction) it passes through, filling in the gap since the
    previous fix so fast planes don't skip cells. Counting per visit means a plane circling doesn't make a lane."""
    pts, d = [(lat, lon)], trk
    pf = s["fx"]
    if pf and ft - pf[0] < 30:
        dy, dx = (lat - pf[1]) / LAT_STEP, (lon - pf[2]) / LON_STEP
        n = min(300, int(max(abs(dx), abs(dy)) * 2) + 1)
        pts = [(pf[1] + (lat - pf[1]) * i / n, pf[2] + (lon - pf[2]) * i / n) for i in range(1, n + 1)]
        if abs(dx) + abs(dy) > 0.5:
            d = (math.degrees(math.atan2(dx, dy)) + 360) % 360
    if d is None:
        return
    b = int(round(d / 22.5)) % 16
    for la, lo in pts:
        k = (math.floor(la / LAT_STEP), math.floor(lo / LON_STEP), b)
        if k not in s["cells"]:
            s["cells"].add(k)
            lane_pend[k] = lane_pend.get(k, 0) + 1


def log_history(planes):
    if not db:
        return
    now = time.time()
    with dblock:
        for p in planes:
            if p["ground"] or p["seen_pos"] > 15:
                continue
            if dist_bearing(HOME[0], HOME[1], p["lat"], p["lon"])[0] > cfg["radius_nm"] * 1.3 + 5:
                continue                                  # leftover from before the location was changed
            hexid, ft = p["hex"], now - p["seen_pos"]
            s = sess.get(hexid)
            created = False
            if not s or now - s["last"] > SESSION_GAP:
                s = sess[hexid] = _session(hexid, now)
                created = True
            s["last"] = now
            if ins:
                ins.observe(p, created and s["new"], now, s["first"])
            if s["fx"] and s["fx"][1] == p["lat"] and s["fx"][2] == p["lon"]:
                continue                                  # same fix as last poll (receiver hasn't updated)
            trk = p["track"]
            _count_lane(s, p["lat"], p["lon"], trk, ft)
            s["fx"] = (ft, p["lat"], p["lon"])
            lp = s["lp"]
            turned = lp and trk is not None and lp[3] is not None and abs((trk - lp[3] + 540) % 360 - 180) >= LOG_TURN
            if not lp or ft - lp[0] >= LOG_MIN_S or (turned and ft - lp[0] >= 3):
                buf.append((hexid, ft, p["lat"], p["lon"], p["alt_ft"], None if trk is None else int(trk)))
                s["lp"] = (ft, p["lat"], p["lon"], trk)
                s["pts"] += 1
            s["min_dist"] = min(s["min_dist"], p["dist_nm"])
            s["max_alt"] = max(s["max_alt"], p["alt_ft"] or 0)
            if p["callsign"]:
                s["cs"] = p["callsign"]
            s["reg"] = p["reg"] or s["reg"]
            s["type"] = p["type_code"] or s["type"]
            if not s["origin"] and p["callsign"]:
                rt, pick = pick_route(p)
                if pick:
                    ap = lambda a: (a.get("iata") or a.get("icao") or None)
                    s["origin"], s["dest"] = ap(pick["origin"]), ap(pick["destination"])
            s["dirty"] = True


_last = {"flush": 0, "prune": 0}


def flush_db(force=False):
    if not db or (not force and time.time() - _last["flush"] < 30):
        return
    now = _last["flush"] = time.time()
    with dblock:
        if buf:
            db.executemany("INSERT INTO pos VALUES (?,?,?,?,?,?)", buf)
            hist["flushed"] += len(buf)
            buf.clear()
        if lane_pend:
            db.executemany("INSERT INTO lanes VALUES (?,?,?,?) ON CONFLICT(cy,cx,d) DO UPDATE SET n=n+excluded.n",
                           [(k[0], k[1], k[2], v) for k, v in lane_pend.items()])
            lane_pend.clear()
        for s in sess.values():
            if s["dirty"]:
                db.execute("UPDATE flights SET last_ts=?, callsign=?, reg=?, type=?, origin=?, dest=?, min_dist=?, "
                           "max_alt=?, pts=? WHERE id=?", (s["last"], s["cs"], s["reg"], s["type"], s["origin"], s["dest"],
                                                           None if s["min_dist"] > 1e8 else s["min_dist"], s["max_alt"], s["pts"], s["id"]))
                s["dirty"] = False
        for h in [h for h, s in sess.items() if now - s["last"] > SESSION_GAP]:
            del sess[h]
        if now - _last["prune"] > 3600:
            _last["prune"] = now
            cut = now - float(cfg.get("history_days", 14)) * 86400
            hist["pruned"] += db.execute("DELETE FROM pos WHERE ts < ?", (cut,)).rowcount
            db.execute("DELETE FROM flights WHERE last_ts < ?", (now - 400 * 86400,))
        if ins:
            ins.flush()
        db.commit()


def _pts(rows):
    if len(rows) > 1500:                      # keep payloads sane for very long visits
        step = -(-len(rows) // 1500)
        rows = rows[::step] + ([rows[-1]] if (len(rows) - 1) % step else [])
    return [[round(r[0], 1), round(r[1], 5), round(r[2], 5), r[3]] for r in rows]


def trail_json(hexid):
    """Whole visit of one aircraft (every logged position since it first appeared, up to 12 h)."""
    hexid = re.sub(r"[^0-9a-f]", "", (hexid or "").lower())[:8]
    if not db or not hexid:
        return {"hex": hexid, "pts": []}
    now = time.time()
    with dblock:
        s = sess.get(hexid)
        since = max(now - 12 * 3600, s["first"]) if s else now - 3 * 3600
        rows = db.execute("SELECT ts, lat, lon, alt FROM pos WHERE hex=? AND ts>=? ORDER BY ts", (hexid, since)).fetchall()
        rows += [r[1:5] for r in buf if r[0] == hexid and r[1] >= since]
    return {"hex": hexid, "since": since, "pts": _pts(rows)}


def trails_json(minutes):
    """Recent trail for every plane currently on the radar (used to refill trails after a page reload)."""
    hexes = list({p["hex"] for p in raw_planes if not p["ground"]})[:300]
    if not db or not hexes:
        return {"trails": {}}
    since = time.time() - max(1, min(180, minutes)) * 60
    out = {}
    with dblock:
        rows = db.execute("SELECT hex, ts, lat, lon, alt FROM pos WHERE ts>=? AND hex IN (%s) ORDER BY ts" %
                          ",".join("?" * len(hexes)), [since] + hexes).fetchall()
        rows += [r for r in buf if r[1] >= since and r[0] in hexes]
    for r in rows:
        out.setdefault(r[0], []).append(r[1:5])
    return {"trails": {h: _pts(v) for h, v in out.items()}}


def flights_json(hours):
    if not db:
        return {"flights": []}
    with dblock:
        rows = db.execute("SELECT hex, callsign, reg, type, origin, dest, first_ts, last_ts, min_dist, max_alt, pts FROM flights "
                          "WHERE last_ts>=? ORDER BY last_ts DESC LIMIT 2000", (time.time() - hours * 3600,)).fetchall()
    keys = ("hex", "callsign", "reg", "type", "origin", "dest", "first", "last", "min_dist_nm", "max_alt_ft", "points")
    return {"flights": [dict(zip(keys, r)) for r in rows]}



AIRWAY_PATH = os.path.join(BASE, "airways.json")
AIRWAY_URL = "https://services6.arcgis.com/ssFJjBXIUyZDrSYZ/arcgis/rest/services/ATS_Route/FeatureServer/0/query"
_airways = {"t": 0, "v": None, "tried": 0}


def load_airways():
    """J (jet), V (victor) and Q (high-altitude RNAV) airways around home, from the FAA's open ATS-route data.
    Fetched once and kept in airways.json (refreshed monthly); returns [] if it can't be fetched."""
    a = _airways
    if a["v"] is not None and time.time() - a["t"] < 86400:
        return a["v"]
    try:
        if os.path.exists(AIRWAY_PATH) and time.time() - os.path.getmtime(AIRWAY_PATH) < 28 * 86400:
            with open(AIRWAY_PATH, encoding="utf-8") as f:
                a.update(v=json.load(f), t=time.time())
            return a["v"]
    except Exception:
        pass
    if time.time() - a["tried"] < 600:
        return a["v"] or []
    a["tried"] = time.time()
    try:
        m = (cfg["radius_nm"] + 40) / 60
        mx = m / max(0.2, math.cos(math.radians(HOME[0])))
        q = urllib.parse.urlencode({"where": "1=1", "geometry": "%f,%f,%f,%f" % (HOME[1] - mx, HOME[0] - m, HOME[1] + mx, HOME[0] + m),
                                    "geometryType": "esriGeometryEnvelope", "inSR": "4326", "spatialRel": "esriSpatialRelIntersects",
                                    "outFields": "IDENT", "outSR": "4326", "f": "geojson"})
        j = http_json(AIRWAY_URL + "?" + q, 30)
        out = []
        for f in j.get("features", []):
            ident = (f.get("properties") or {}).get("IDENT") or ""
            g = f.get("geometry") or {}
            if re.match(r"^[JVQ]\d+$", ident) and g.get("type") == "LineString":
                out.append({"id": ident, "path": [[round(c[1], 4), round(c[0], 4)] for c in g["coordinates"]]})
        if out:
            atomic_write(AIRWAY_PATH, json.dumps(out))
            a.update(v=out, t=time.time())
    except Exception as e:
        print("airways: fetch failed:", e)
    return a["v"] or []


def match_airways(path, awys, coslat):
    """Airways that run along a corridor: within 3 nm of at least 75% of it, over the whole length."""
    xy = lambda p: ((p[1] - HOME[1]) * 60 * coslat, (p[0] - HOME[0]) * 60)
    def dense(pts):
        o = []
        for p, q in zip(pts, pts[1:]):
            k = max(1, int(math.hypot(q[0] - p[0], q[1] - p[1])))
            o += [(p[0] + (q[0] - p[0]) * i / k, p[1] + (q[1] - p[1]) * i / k) for i in range(k)]
        return o + [pts[-1]]
    mine = dense([xy(p) for p in path])
    hit = {}
    for a in awys:
        pts = dense([xy(p) for p in a["path"]])
        n = sum(1 for x, y in mine if min((x - px) ** 2 + (y - py) ** 2 for px, py in pts) < 9)
        if n / len(mine) >= 0.75:
            hit[a["id"]] = max(hit.get(a["id"], 0), n / len(mine))
    return [k for k, _ in sorted(hit.items(), key=lambda kv: -kv[1])[:2]]


_corr_cache = {"t": 0, "n": 0, "v": None}
_COMPASS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]


def corridors_json(n):
    """Busiest air corridors: logged flights are grouped by where they fly (2 nm grid cells) and which way (16 compass
    buckets). Touching cells of the same heading join into one corridor, ranked by how many separate flights fly it, so a
    heavily used airway tops the list even when its flights all have different origins and destinations."""
    if not db:
        return {"corridors": [], "flights": 0, "since": None}
    c = _corr_cache
    if c["v"] and c["n"] == n and time.time() - c["t"] < 120:
        return c["v"]
    CS, GAP = 2.0, 120
    coslat = max(0.2, math.cos(math.radians(HOME[0])))
    lim = cfg["radius_nm"] + 2
    with dblock:
        rows = db.execute("SELECT hex, ts, lat, lon, alt FROM pos ORDER BY hex, ts").fetchall()
        fl = db.execute("SELECT hex, first_ts, last_ts, origin, dest FROM flights").fetchall()
        since = db.execute("SELECT MIN(first_ts) FROM flights").fetchone()[0]
    fby = {}
    for f in fl:
        fby.setdefault(f[0], []).append(f)
    awys = load_airways()
    # published airways, indexed on a 3 nm grid so each logged point only checks the few airway points near it
    ax = {}
    for a in awys:
        pts = [((p[1] - HOME[1]) * 60 * coslat, (p[0] - HOME[0]) * 60) for p in a["path"]]
        for p0, p1 in zip(pts, pts[1:]):
            k = max(1, int(math.hypot(p1[0] - p0[0], p1[1] - p0[1])))
            crs = (math.degrees(math.atan2(p1[0] - p0[0], p1[1] - p0[1])) + 360) % 360
            for i in range(k + 1):
                px, py = p0[0] + (p1[0] - p0[0]) * i / k, p0[1] + (p1[1] - p0[1]) * i / k
                ax.setdefault((math.floor(px / 3), math.floor(py / 3)), []).append((a["id"], crs, px, py))
    ahit = {}           # (visit, airway) -> [samples on it, sum sin heading, sum cos heading]
    nodes = {}          # (cx, cy, bucket) -> set of visit ids
    visits = []         # visit id -> (hex, first ts, last ts)
    prev, vid = None, -1
    for hx, ts, lat, lon, alt in rows:
        e, nn = (lon - HOME[1]) * 60 * coslat, (lat - HOME[0]) * 60
        if prev and prev[0] == hx and ts - prev[1] <= GAP:
            de, dn = e - prev[2], nn - prev[3]
            L = math.hypot(de, dn)
            if L >= 0.3:
                fb = (math.degrees(math.atan2(de, dn)) + 360) % 360 / 22.5
                b = int(round(fb)) % 16
                bs = [b] + ([(b + (1 if fb > round(fb) else -1)) % 16] if abs(fb - round(fb)) > 0.3 else [])   # near a bucket edge: count in both
                visits[vid][2] = ts
                hdg = fb * 22.5
                alts = [v for v in (alt, prev[4]) if v is not None]
                aft = min(alts) if alts else None
                for i in range(int(L) + 1):
                    t = i / max(1, int(L))
                    x, y = prev[2] + de * t, prev[3] + dn * t
                    if x * x + y * y <= lim * lim:
                        got = set()
                        for gx in (-1, 0, 1):
                            for gy in (-1, 0, 1):
                                for ident, crs, px, py in ax.get((math.floor(x / 3) + gx, math.floor(y / 3) + gy), ()):
                                    if ident in got or abs((crs - hdg + 90) % 180 - 90) > 25 or (x - px) ** 2 + (y - py) ** 2 > 6.25:
                                        continue
                                    if aft is not None and (aft > 18500 if ident[0] == "V" else aft < 17000):    # V routes are low-altitude, J and Q high
                                        continue
                                    got.add(ident)
                                    h = ahit.setdefault((vid, ident), [0, 0.0, 0.0])
                                    h[0] += 1; h[1] += math.sin(math.radians(hdg)); h[2] += math.cos(math.radians(hdg))
                        for bb in bs:
                            nodes.setdefault((math.floor(x / CS), math.floor(y / CS), bb), set()).add(vid)
        elif not (prev and prev[0] == hx and ts - prev[1] <= GAP):
            vid += 1
            visits.append([hx, ts, ts])
        prev = (hx, ts, e, nn, alt)
    top_n = max((len(v) for v in nodes.values()), default=0)
    floor_n = max(5, top_n * 0.1)
    nodes = {k: v for k, v in nodes.items() if len(v) >= floor_n}      # faint scatter would otherwise chain every cell into one blob
    seen, comps = set(), []
    for k in nodes:
        if k in seen:
            continue
        seen.add(k)
        stack, comp = [k], []
        while stack:
            cx, cy, b = stack.pop()
            comp.append((cx, cy, b))
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    q = (cx + dx, cy + dy, b)
                    if q in nodes and q not in seen:
                        seen.add(q)
                        stack.append(q)
        comps.append(comp)
    scored = []
    for comp in comps:
        cells = {}
        for cx, cy, b in comp:
            cells.setdefault((cx, cy), set()).update(nodes[(cx, cy, b)])
        if len(cells) < 4:
            continue
        cnt = sorted(len(v) for v in cells.values())
        scored.append((cnt[int(0.75 * (len(cnt) - 1))], comp, cells))
    scored.sort(key=lambda s: -s[0])
    keep = []           # the same corridor can show up in two neighbouring buckets: keep only the stronger one
    for sc in scored:
        cs, bk = set(sc[2]), sc[1][0][2]
        if any(min((bk - k[1]) % 16, (k[1] - bk) % 16) <= 1 and len(cs & k[0]) > 0.5 * len(cs) for k in keep):
            continue
        keep.append((cs, bk, sc))
    out = []
    for score, comp, cells in [k[2] for k in keep][:n * 3]:
        sx = sy = 0.0
        for cx, cy, b in comp:
            w = len(nodes[(cx, cy, b)])
            sx += w * math.sin(math.radians(b * 22.5))
            sy += w * math.cos(math.radians(b * 22.5))
        brg = (math.degrees(math.atan2(sx, sy)) + 360) % 360
        ux, uy = math.sin(math.radians(brg)), math.cos(math.radians(brg))
        bins = {}
        for (cx, cy), v in cells.items():
            x, y = (cx + .5) * CS, (cy + .5) * CS
            a, o = x * ux + y * uy, x * uy - y * ux
            s = bins.setdefault(int(math.floor(a / CS)), [0.0, 0.0, 0.0])
            s[0] += len(v); s[1] += len(v) * o; s[2] += len(v) * a
        path = []
        for k in sorted(bins):
            w, so, sa = bins[k]
            a, o = sa / w, so / w
            path.append((a * ux + o * uy, a * uy - o * ux))
        pts = [(HOME[0] + y / 60, HOME[1] + x / (60 * coslat)) for x, y in path]
        if len(path) > 1:     # true heading of the drawn line (the 22.5-degree bucket average is too coarse to show)
            brg = (math.degrees(math.atan2(path[-1][0] - path[0][0], path[-1][1] - path[0][1])) + 360) % 360
        dmin = min(path, key=lambda p: p[0] ** 2 + p[1] ** 2)
        dist = math.hypot(*dmin)
        side = _COMPASS[int(round((math.degrees(math.atan2(dmin[0], dmin[1])) + 360) % 360 / 22.5)) % 16]
        ids = set().union(*cells.values())
        oc, dc = {}, {}
        for i in ids:
            hx, t0, t1 = visits[i]
            for f in fby.get(hx, []):
                if f[2] >= t0 - 60 and f[1] <= t1 + 60 and f[3] and f[4]:
                    oc[f[3]] = oc.get(f[3], 0) + 1
                    dc[f[4]] = dc.get(f[4], 0) + 1
                    break
        top = lambda d: [k for k, _ in sorted(d.items(), key=lambda kv: -kv[1])[:3]]
        out.append({"n": score, "brg": round(brg), "dir": _COMPASS[int(round(brg / 22.5)) % 16], "dist_nm": round(dist, 1),
                    "side": side, "o": top(oc), "d": top(dc), "path": [[round(a, 4), round(b, 4)] for a, b in pts]})
    # the two directions of one airway are the same lane: fold each weaker lane into the stronger opposite one beside it
    def near(p, q):
        xy = lambda r: [((a[1] - HOME[1]) * 60 * coslat, (a[0] - HOME[0]) * 60) for a in r]
        pp, qq = xy(p), xy(q)
        return sum(min(math.hypot(a - c, b - d) for c, d in qq) for a, b in pp) / max(1, len(pp))
    merged = []
    for o in sorted(out, key=lambda o: -o["n"]):
        o.update(n2=0, dir2=None, brg2=None)
        for m in merged:
            if m["n2"] == 0 and abs((o["brg"] - m["brg"]) % 360 - 180) <= 35 and near(o["path"], m["path"]) < 3.5:
                m.update(n2=o["n"], dir2=o["dir"], brg2=o["brg"], n=m["n"] + o["n"])
                break
        else:
            merged.append(o)
    out = sorted(merged, key=lambda o: -o["n"])[:n]
    # lanes along published airways: each flight counts for the one airway it spent longest on, both directions together
    best = {}
    for (v, ident), h in ahit.items():
        if h[0] >= 4 and (v not in best or h[0] > best[v][1]):
            best[v] = (ident, h[0], h[1], h[2])
    byid = {}
    for v, (ident, cnt, sn, cs) in best.items():
        byid.setdefault(ident, []).append((v, math.degrees(math.atan2(sn, cs)) % 360))
    segs = {}
    for a in awys:
        segs.setdefault(a["id"], []).append([((p[1] - HOME[1]) * 60 * coslat, (p[0] - HOME[0]) * 60) for p in a["path"]])
    alanes = []
    for ident, vs in sorted(byid.items(), key=lambda kv: -len(kv[1]))[:n * 2]:
        if len(vs) < 5:
            continue
        ref = vs[0][1]
        ga = [(v, h) for v, h in vs if abs((h - ref + 180) % 360 - 180) <= 90]
        gb = [(v, h) for v, h in vs if abs((h - ref + 180) % 360 - 180) > 90]
        if len(gb) > len(ga):
            ga, gb = gb, ga
        mh = lambda g: (math.degrees(math.atan2(sum(math.sin(math.radians(h)) for _, h in g), sum(math.cos(math.radians(h)) for _, h in g))) + 360) % 360
        brg = mh(ga)
        ux, uy = math.sin(math.radians(brg)), math.cos(math.radians(brg))
        pts = [p for s in segs.get(ident, []) for p0, p1 in zip(s, s[1:]) for p in
               [(p0[0] + (p1[0] - p0[0]) * i / 4, p0[1] + (p1[1] - p0[1]) * i / 4) for i in range(5)] if p[0] ** 2 + p[1] ** 2 <= lim ** 2]
        if len(pts) < 4:
            continue
        bins = {}
        for x, y in pts:
            bn = bins.setdefault(int(math.floor((x * ux + y * uy) / 1.5)), [0, 0.0, 0.0])
            bn[0] += 1; bn[1] += x; bn[2] += y
        path = [(b_[1] / b_[0], b_[2] / b_[0]) for _, b_ in sorted(bins.items())]
        dmin = min(path, key=lambda p: p[0] ** 2 + p[1] ** 2)
        oc, dc = {}, {}
        for v, _ in ga + gb:
            hx, t0, t1 = visits[v]
            for f in fby.get(hx, []):
                if f[2] >= t0 - 60 and f[1] <= t1 + 60 and f[3] and f[4]:
                    oc[f[3]] = oc.get(f[3], 0) + 1; dc[f[4]] = dc.get(f[4], 0) + 1
                    break
        top = lambda d: [k for k, _ in sorted(d.items(), key=lambda kv: -kv[1])[:3]]
        comp = lambda b_: _COMPASS[int(round(b_ / 22.5)) % 16]
        alanes.append({"n": len(vs), "brg": round(brg), "dir": comp(brg), "dist_nm": round(math.hypot(*dmin), 1),
                       "side": comp((math.degrees(math.atan2(dmin[0], dmin[1])) + 360) % 360), "o": top(oc), "d": top(dc),
                       "path": [[round(HOME[0] + y / 60, 4), round(HOME[1] + x / (60 * coslat), 4)] for x, y in path],
                       "n2": len(gb), "dir2": comp(mh(gb)) if gb else None, "brg2": round(mh(gb)) if gb else None, "awy": [ident]})
    # unpublished flows (vectored or direct-to tracks) join only if they are straight and not just an airway already listed
    def straight(p):
        xs = [((a[1] - HOME[1]) * 60 * coslat, (a[0] - HOME[0]) * 60) for a in p]
        if len(xs) < 3:
            return False
        (x0, y0), (x1, y1) = xs[0], xs[-1]
        L = math.hypot(x1 - x0, y1 - y0) or 1
        return L >= 10 and max(abs((x - x0) * (y1 - y0) - (y - y0) * (x1 - x0)) / L for x, y in xs) <= 1.5
    free = []
    for o in out:
        o["awy"] = []
        if straight(o["path"]) and not any(abs((o["brg"] - a["brg"]) % 180 - 90) > 60 and near(o["path"], a["path"]) < 3.5 for a in alanes):
            free.append(o)
    out = sorted(alanes + free, key=lambda o: -o["n"])[:n]
    for o in out:
        o.setdefault("n2", 0)
    res = {"corridors": out, "flights": len(visits), "since": since, "airways": awys}
    c.update(t=time.time(), n=n, v=res)
    return res


_routes_cache = {"t": 0, "n": 0, "v": None}


def routes_json(n):
    """Most frequent airport pairs (both directions merged), each with one real logged track through the radar.
    The track is taken from a flight in the pair's commonest direction, so its first point is the origin end."""
    if not db:
        return {"routes": [], "flights": 0, "logged": 0, "since": None}
    c = _routes_cache
    if c["v"] and c["n"] == n and time.time() - c["t"] < 120:
        return c["v"]
    with dblock:
        rows = db.execute("SELECT hex, origin, dest, first_ts, last_ts, pts FROM flights "
                          "WHERE origin IS NOT NULL AND dest IS NOT NULL AND origin != dest").fetchall()
        logged, since = db.execute("SELECT COUNT(*), MIN(first_ts) FROM flights").fetchone()
    pairs = {}
    for r in rows:
        p = pairs.setdefault(frozenset((r[1], r[2])), {"dir": {}, "fl": []})
        p["dir"][(r[1], r[2])] = p["dir"].get((r[1], r[2]), 0) + 1
        p["fl"].append(r)
    info = {}
    for a in airports:
        for k in (a.get("iata"), a.get("icao")):
            if k:
                info.setdefault(k, a)
    out = []
    for p in sorted(pairs.values(), key=lambda p: -len(p["fl"]))[:n]:
        (o, d), fwd = max(p["dir"].items(), key=lambda kv: kv[1])
        # draw the *typical* track: of the recent flights on this route, the one whose entry and exit points sit closest
        # to all the others (a medoid). "Most points" picked odd ones - holds, vectors, or flights with a wrong route label.
        cands = []
        with dblock:
            for r in sorted((r for r in p["fl"] if (r[1], r[2]) == (o, d)), key=lambda r: -r[4])[:15]:
                pos = db.execute("SELECT ts, lat, lon, alt FROM pos WHERE hex=? AND ts BETWEEN ? AND ? ORDER BY ts",
                                 (r[0], r[3] - 60, r[4] + 60)).fetchall()
                if len(pos) >= 5:
                    cands.append(pos)
        path = []
        if cands:
            sig = [(c[0][1], c[0][2], c[-1][1], c[-1][2]) for c in cands]
            far = lambda a, b: sum(abs(x - y) for x, y in zip(a, b))
            best = min(range(len(cands)), key=lambda i: sum(far(sig[i], s) for s in sig))
            path = _pts(cands[best])
        city = lambda k: (info.get(k) or {}).get("city") or ""
        out.append({"o": o, "d": d, "n": len(p["fl"]), "fwd": fwd, "rev": len(p["fl"]) - fwd,
                    "o_city": city(o), "d_city": city(d), "path": [q[1:3] for q in path]})
    res = {"routes": out, "flights": len(rows), "logged": logged, "since": since}
    c.update(t=time.time(), n=n, v=res)
    return res


def lanes_json():
    """Busy corridors: grid cells (per direction) that many separate flights have crossed."""
    if not db:
        return {"ready": False, "cells": []}
    dl = cfg["radius_nm"] / 60 + 0.05
    dlon = dl / max(0.2, math.cos(math.radians(HOME[0])))
    y0, y1 = math.floor((HOME[0] - dl) / LAT_STEP), math.floor((HOME[0] + dl) / LAT_STEP)
    x0, x1 = math.floor((HOME[1] - dlon) / LON_STEP), math.floor((HOME[1] + dlon) / LON_STEP)
    with dblock:
        acc = {(r[0], r[1], r[2]): r[3] for r in db.execute(
            "SELECT cy, cx, d, n FROM lanes WHERE cy BETWEEN ? AND ? AND cx BETWEEN ? AND ?", (y0, y1, x0, x1))}
        for k, v in lane_pend.items():
            if y0 <= k[0] <= y1 and x0 <= k[1] <= x1:
                acc[k] = acc.get(k, 0) + v
        nfl = db.execute("SELECT COUNT(*) FROM flights").fetchone()[0]
    nmax = max(acc.values(), default=0)
    min_n = max(2, math.ceil(nmax * 0.05))
    return {"ready": True, "lat_step": LAT_STEP, "lon_step": LON_STEP, "nmax": nmax, "flights": nfl,
            "cells": [[k[0], k[1], k[2], v] for k, v in acc.items() if v >= min_n]}


raw_planes = []


def poll_loop():
    global raw_planes
    while True:
        try:
            ac, src = fetch_aircraft()
            raw_planes = build(ac)
            track(raw_planes)
            try:
                log_history(raw_planes)
                flush_db()
                if types_dirty:
                    globals()["types_dirty"] = False
                    save_cache()
            except Exception as e:
                hist["error"] = str(e)
            with lock:
                state.update(ts=time.time(), source=src, error=None)
        except Exception as e:
            with lock:
                if time.time() - state["ts"] > 30:        # one missed poll while a feed rests isn't worth an alarm
                    state["error"] = str(e)
        wake.wait(max(2, cfg.get("poll_seconds", 5)))
        wake.clear()



_dirinfo = {"t": 0, "v": None}
_dbcount = {"t": 0, "v": None}
_gitrev = {"t": 0, "v": None}
open_location()


def _photo_info():
    if time.time() - _dirinfo["t"] > 120:
        n = b = 0
        try:
            with os.scandir(PHOTO_DIR) as it:
                for e in it:
                    if e.is_file():
                        n += 1
                        b += e.stat().st_size
        except OSError:
            pass
        _dirinfo.update(t=time.time(), v={"files": n, "bytes": b})
    return _dirinfo["v"]


def _git_rev():
    if time.time() - _gitrev["t"] > 300:
        v = None
        try:
            v = subprocess.check_output(["git", "-C", BASE, "log", "-1", "--format=%h  %cs  %s"], stderr=subprocess.DEVNULL,
                                        timeout=3).decode("utf-8", "replace").strip()[:120]
        except Exception:
            pass
        _gitrev.update(t=time.time(), v=v)
    return _gitrev["v"]


def _sys_info():
    out = {"python": platform.python_version(), "os": platform.system()}
    try:
        out["load"] = [round(x, 2) for x in os.getloadavg()]
    except (AttributeError, OSError):
        pass
    try:
        out["cpu_c"] = round(int(open("/sys/class/thermal/thermal_zone0/temp").read()) / 1000.0, 1)
    except (OSError, ValueError):
        pass
    try:
        out["board"] = open("/proc/device-tree/model", "rb").read().decode("utf-8", "replace").strip("\x00 \n")
    except OSError:
        pass
    try:
        mi = dict(l.split(":", 1) for l in open("/proc/meminfo").read().splitlines() if ":" in l)
        out["mem_total_mb"] = int(mi["MemTotal"].split()[0]) // 1024
        out["mem_avail_mb"] = int(mi["MemAvailable"].split()[0]) // 1024
    except (OSError, KeyError, ValueError):
        pass
    try:
        out["host_uptime_s"] = int(float(open("/proc/uptime").read().split()[0]))
    except (OSError, ValueError):
        pass
    return out


def _budget(name, monthly, daily=None):
    u = cache.get("usage", {}).get(name) or {}
    mo, dy = time.strftime("%Y-%m"), time.strftime("%Y-%m-%d")
    n = u.get("n", 0) if u.get("month") == mo else 0
    return {"month_used": min(n, monthly), "month_limit": monthly, "exhausted": n >= monthly,
            "day_used": u.get("dn", 0) if u.get("day") == dy else 0, "day_limit": daily}


def status_json():
    """Everything worth knowing when the screen looks wrong, in one place. No secrets: keys are only reported as set / unset."""
    now = time.time()
    poll = max(2, cfg.get("poll_seconds", 5))
    with lock:
        st = dict(state)
    issues = []
    age = now - st["ts"] if st["ts"] else None
    if st["error"]:
        issues.append(["bad", "Aircraft feed error: %s" % st["error"][:160]])
    elif age is None:
        issues.append(["warn", "No aircraft data received yet"])
    elif age > max(60, poll * 8):
        issues.append(["bad", "No fresh aircraft data for %d s" % age])
    elif age > poll * 3 + 5:
        issues.append(["warn", "Aircraft data is %d s old" % age])
    first = urllib.parse.urlparse(cfg["sources"][0]).netloc if cfg.get("sources") else None
    if st["source"] and first and st["source"] != first:
        issues.append(["warn", "Using fallback feed %s (primary %s is failing)" % (st["source"], first)])
    planes = merge(raw_planes)
    air = [p for p in planes if not p["ground"]]
    with_rt = [p for p in air if p.get("route") and p["route"].get("origin")]
    rejected = [p for p in air if p.get("route") and p["route"].get("rejected")]
    recent = {ip: round(now - t) for ip, t in clients.items() if now - t < 600}
    if not any(a < 30 for a in recent.values()):
        issues.append(["warn", "No browser has loaded the display in the last 30 s (is the kiosk running?)"])
    sysi = _sys_info()
    if sysi.get("cpu_c") is not None and sysi["cpu_c"] >= 80:
        issues.append(["bad" if sysi["cpu_c"] >= 85 else "warn", "CPU temperature %.0f C" % sysi["cpu_c"]])
    try:
        du = shutil.disk_usage(BASE)
        disk = {"free_mb": du.free // 1048576, "total_mb": du.total // 1048576}
        if du.free < 300 * 1048576:
            issues.append(["bad", "Only %d MB of disk space left" % (du.free // 1048576)])
        elif du.free < 1024 * 1048576:
            issues.append(["warn", "Disk space is getting low (%d MB free)" % (du.free // 1048576)])
    except OSError:
        disk = None
    budgets = {}
    if cfg.get("aeroapi_key"):
        budgets["flightaware"] = _budget("aero", cfg.get("aeroapi_monthly_limit", 800))
    if cfg.get("aviationstack_key"):
        budgets["aviationstack"] = _budget("avs", cfg.get("aviationstack_monthly_limit", 85), cfg.get("aviationstack_daily_limit", 3))
    for k, b in budgets.items():
        if b["exhausted"]:
            issues.append(["warn", "%s monthly route budget is used up" % k])
        elif b["month_limit"] and b["month_used"] >= 0.9 * b["month_limit"]:
            issues.append(["warn", "%s route budget is at %d%%" % (k, 100 * b["month_used"] // b["month_limit"])])
    dbi = {"enabled": bool(db), "error": hist.get("error")}
    if db:
        if time.time() - _dbcount["t"] > 60:
            with dblock:
                _dbcount.update(t=time.time(), v={
                    "positions": db.execute("SELECT COUNT(*) FROM pos").fetchone()[0],
                    "flights": db.execute("SELECT COUNT(*) FROM flights").fetchone()[0],
                    "aircraft": db.execute("SELECT COUNT(*) FROM spotted").fetchone()[0] if ins else None})
        dbi.update(_dbcount["v"])
        try:
            dbi["bytes"] = os.path.getsize(DB_PATH) + (os.path.getsize(DB_PATH + "-wal") if os.path.exists(DB_PATH + "-wal") else 0)
        except OSError:
            pass
        dbi["flushed_rows"] = hist["flushed"]
        dbi["pruned_rows"] = hist["pruned"]
        dbi["last_flush_s"] = round(now - _last["flush"]) if _last["flush"] else None
        dbi["history_days"] = cfg.get("history_days", 14)
        if hist.get("error"):
            issues.append(["warn", "History: %s" % hist["error"][:140]])
    if ins and ins.error:
        issues.append(["warn", "Insights: %s" % ins.error[:140]])
    upd = None
    try:
        with open(os.path.join(BASE, "update.log"), "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 1500))
            upd = [l[:200] for l in f.read().decode("utf-8", "replace").splitlines()[-4:]]
    except OSError:
        pass
    level = "bad" if any(i[0] == "bad" for i in issues) else "warn" if issues else "ok"
    return {
        "level": level, "issues": issues, "now": now, "uptime_s": round(now - START), "version": _git_rev(), "update_log": upd,
        "feed": {"source": st["source"], "age_s": None if age is None else round(age, 1), "poll_s": poll, "error": st["error"],
                 "hosts": {h: dict(v, last_ok_s=round(now - v["last_ok"]) if v["last_ok"] else None,
                                 retry_s=max(0, round(v["until"] - now))) for h, v in feed_stats.items()}},
        "planes": {"total": len(planes), "airborne": len(air), "with_route": len(with_rt), "route_rejected": len(rejected),
                   "flights_today": len(seen)},
        "cache": {"routes": len(cache["route"]), "aircraft": len(cache["aircraft"]), "airports": len(airports),
                  "pending_lookups": len(pending), "photos": _photo_info()},
        "budgets": budgets, "db": dbi, "disk": disk, "system": sysi,
        "displays": recent, "setup": {"pin_required": bool(cfg.get("setup_pin"))},
    }


STATS_WINDOWS = (0, 1, 7, 30, 90, 365)         # days; 0 = all time


def stats_days(v):
    try:
        v = int(v)
    except (TypeError, ValueError):
        return 0
    return v if v in STATS_WINDOWS else 0


def current_config():
    return {"home": {"lat": HOME[0], "lon": HOME[1]}, "radius_nm": cfg["radius_nm"],
            "units": cfg.get("units", "imperial"), "address": cfg.get("address", ""),
            "timezone": TZ_NAME, "timezone_setting": str(cfg.get("timezone") or "auto"),
            "pin_required": bool(cfg.get("setup_pin")),
            "show_paths": bool(cfg.get("show_paths", True)), "show_map": bool(cfg.get("show_map", True)),
            "show_table": bool(cfg.get("show_table", True)),
            "show_airports": bool(cfg.get("show_airports", True)),
            "show_counter": bool(cfg.get("show_counter", True)),
            "show_lanes": bool(cfg.get("show_lanes", True)),
            "show_routes": bool(cfg.get("show_routes", True)),
            "show_airways": bool(cfg.get("show_airways", True)),
            "show_type": bool(cfg.get("show_type", True)),
            "show_stats": bool(cfg.get("show_stats", True)),
            "stats_window_days": stats_days(cfg.get("stats_window_days", 0)),
            "show_weather": bool(cfg.get("show_weather", True)),
            "show_rain": bool(cfg.get("show_rain", True)),
            "cycle_pages": bool(cfg.get("cycle_pages", True)),
            "achievement_sound": bool(cfg.get("achievement_sound", True)),
            "show_highlights": bool(cfg.get("show_highlights", True)),
            "flip_minutes": max(0, float(cfg.get("flip_minutes", 30))),
            "routes_every_s": max(10, float(cfg.get("routes_every_s", 90))),
            "routes_dwell_s": max(5, float(cfg.get("routes_dwell_s", 20))),
            "table_sort": cfg.get("table_sort", "distance") if cfg.get("table_sort") in ("distance", "altitude") else "distance",
            "airport_radius_mi": cfg.get("airport_radius_mi", 100),
            "tile_credit": str(cfg.get("tile_credit") or "") if tile_url() != DEFAULT_TILE_URL else DEFAULT_TILE_CREDIT,
            "setup_url": "http://%s:%d/setup" % (lan_ip(), int(cfg.get("port", 8080))),
            "status_url": "http://%s:%d/status" % (lan_ip(), int(cfg.get("port", 8080)))}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


KIWI_PLACEHOLDERS = {"3b23fdaa86724b98fd2cec9ea465a3fd"}      # kiwi.com's own "K" logo
AVS_PLACEHOLDERS = {"76658a421c4294c0c37a10b03fa5b356"}


def fetch_logo(code):
    """Path of the cached airline logo, downloading it once if needed. Definitive misses are remembered on disk."""
    code = code.upper()
    fp = os.path.join(LOGO_DIR, code + ".png")
    if os.path.exists(fp):
        return fp
    miss = cache.setdefault("logo_miss", {})
    if time.time() - miss.get(code, 0) < LOGO_MISS_TTL:
        return None
    # kiwi.com answers 200 with its OWN logo for airlines it doesn't have (that put a green "K" on Southwest), and the
    # backup source has a generic image for unknowns too: recognise those by hash and treat them as misses.
    sources = [("https://images.kiwi.com/airlines/128x128/%s.png" % code, KIWI_PLACEHOLDERS),
               ("https://pics.avs.io/al_square/128/128/%s.png" % code, AVS_PLACEHOLDERS)]
    retry = False
    for url, fake in sources:
        try:
            with urllib.request.build_opener(_NoRedirect).open(urllib.request.Request(url, headers=UA), timeout=10) as r:
                data = r.read()
                if r.status == 200 and data[:4] == b"\x89PNG" and hashlib.md5(data).hexdigest() not in fake:
                    with open(fp, "wb") as f:
                        f.write(data)
                    return fp
        except Exception as e:
            if not ("30" in str(e)[:12] or "404" in str(e)):
                retry = True                      # network error: try again next time rather than remember a miss
    if retry:
        return None
    miss[code] = time.time()
    if len(miss) > 2000:                          # bounded: forget the oldest misses
        for k, _t in sorted(miss.items(), key=lambda kv: kv[1])[:len(miss) - 1500]:
            del miss[k]
    save_cache()
    return None


def prefetch_assets():
    """Once at startup: pull logos for common airlines and trim the photo cache."""
    time.sleep(5)
    for code in COMMON_LOGOS:
        try:
            if not os.path.exists(os.path.join(LOGO_DIR, code + ".png")):
                fetch_logo(code)
                time.sleep(0.4)
        except Exception:
            pass
    try:
        files = sorted((os.path.getmtime(os.path.join(PHOTO_DIR, f)), f) for f in os.listdir(PHOTO_DIR))
        for _, f in files[:-1500]:
            os.remove(os.path.join(PHOTO_DIR, f))
    except Exception:
        pass


class RateLimiter:
    """Sliding window: at most `limit` events per `window` seconds for each key (a client IP, or "" for one global bucket)."""

    def __init__(self, limit, window):
        self.limit, self.window, self.hits, self.lock = limit, window, {}, threading.Lock()

    def _recent(self, key, now):
        return [t for t in self.hits.get(key, ()) if now - t < self.window]

    def over(self, key=""):
        with self.lock:
            return len(self._recent(key, time.time())) >= self.limit

    def hit(self, key=""):
        now = time.time()
        with self.lock:
            q = self._recent(key, now)
            q.append(now)
            self.hits[key] = q
            if len(self.hits) > 2000:                     # don't let the table itself grow without bound
                for k in [k for k, v in self.hits.items() if now - v[-1] >= self.window]:
                    del self.hits[k]

    def reset(self, key=""):
        with self.lock:
            self.hits.pop(key, None)

    def allow(self, key=""):
        if self.over(key):
            return False
        self.hit(key)
        return True


SETUP_RL = RateLimiter(10, 60)       # saves per client per minute
PIN_RL = RateLimiter(5, 300)         # wrong PINs per client; then locked out for the rest of the 5 minutes
GEO_RL = RateLimiter(10, 60)         # address searches per client per minute (they go out to Nominatim)
TILE_RL = RateLimiter(150, 10)       # new map tiles fetched from Esri, all clients together
RAIN_RL = RateLimiter(150, 300)       # new weather-radar tiles fetched from the Iowa Mesonet, all clients together
LOGO_RL = RateLimiter(30, 60)        # new airline logos fetched from kiwi.com, all clients together
MAX_POST = 16384
LOCAL_SUFFIXES = (".local", ".lan", ".home", ".home.arpa", ".localdomain", ".internal")


DEFAULT_TILE_URL = "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}"
DEFAULT_TILE_CREDIT = "Tiles © Esri — Esri, HERE, Garmin, © OpenStreetMap contributors"


def tile_url():
    """Map tile source; set "tile_url" (with {z} {x} {y}) in config.json to use a provider whose terms suit you."""
    u = str(cfg.get("tile_url") or DEFAULT_TILE_URL)
    return u if u.startswith("https://") and all(k in u for k in ("{z}", "{x}", "{y}")) else DEFAULT_TILE_URL


def tile_dir():
    u = tile_url()
    return TILE_DIR if u == DEFAULT_TILE_URL else os.path.join(TILE_DIR, "src-" + hashlib.sha1(u.encode()).hexdigest()[:8])


def tile_allowed(z, x, y):
    """Only tiles near the radar are fetched from Esri (the map fills the screen: up to ~4x the radar radius out)."""
    if z < 3:
        return False
    n = 2 ** z
    span = cfg["radius_nm"] * 4 / 60.0
    dlon = span / max(0.2, math.cos(math.radians(HOME[0])))
    lat_of = lambda yy: math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * yy / n))))
    w, e = x / n * 360 - 180, (x + 1) / n * 360 - 180
    return (e >= HOME[1] - dlon and w <= HOME[1] + dlon
            and lat_of(y) >= HOME[0] - span and lat_of(y + 1) <= HOME[0] + span)


RAIN_URL = "https://mesonet.agron.iastate.edu/cache/tile.py/1.0.0/nexrad-n0q-900913/{z}/{x}/{y}.png"
# A fixed-time frame (ridge::USCOMP-N0Q-YYYYMMDDHHMM) so every tile on screen is the same radar frame. The plain "current"
# layer is cached per tile by the Mesonet, so tiles fetched a moment apart can come from different frames and show a
# visible step (older rain sits southwest of newer rain).
RAIN_TS_URL = "https://mesonet.agron.iastate.edu/cache/tile.py/1.0.0/ridge::USCOMP-N0Q-{stamp}/{z}/{x}/{y}.png"
RAIN_META_URL = "https://mesonet.agron.iastate.edu/data/gis/images/4326/USCOMP/n0q_0.json"
RAIN_TTL = 300                    # NEXRAD composite refreshes about every 5 minutes
rain_tiles = {}                   # (z, x, y) -> (fetched_at, png bytes)
rain_meta = {"at": 0, "valid": None}
rain_lock = threading.Lock()


def rain_frame(valid):
    """The frame time the display asked for (its own ?v=), if it looks sane and is recent; otherwise the newest frame."""
    if valid and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", valid):
        import calendar
        try:
            if 0 <= time.time() - calendar.timegm(time.strptime(valid, "%Y-%m-%dT%H:%M:%SZ")) <= 60 * 60:
                return valid
        except ValueError:
            pass
    return rain_valid()


def rain_tile(z, x, y, valid=None):
    """NEXRAD composite tile (transparent PNG) for one specific radar frame, so a whole screen is one consistent frame.
    Memory-cached per frame; None if the feed is down."""
    now = time.time()
    cur = rain_frame(valid)                       # frame time (UTC ISO) or None when the feed is unreachable
    k = (z, x, y, cur)
    with rain_lock:
        e = rain_tiles.get(k)
        if e and (cur or now - e[0] < RAIN_TTL):  # a frame's tiles never change; without a frame time fall back to a 5 min TTL
            return e[1]
    data = None
    if tile_allowed(z, x, y) and RAIN_RL.allow():
        sx, sy = 0, 0
        demo = cfg.get("rain_demo")               # testing aid: [dx, dy] in z5 tiles - show rain from somewhere else, e.g. [0, -1] = one z5 tile north
        if isinstance(demo, list) and len(demo) == 2:
            sx, sy = [int(round(float(v) * 2 ** (z - 5))) for v in demo]
        tx, ty = (x + sx) % 2 ** z, min(max(y + sy, 0), 2 ** z - 1)
        url = RAIN_TS_URL.format(stamp=re.sub(r"\D", "", cur)[:12], z=z, x=tx, y=ty) if cur else RAIN_URL.format(z=z, x=tx, y=ty)
        for attempt in range(3):                  # the Mesonet drops the odd TLS / TCP connection: retry before giving up
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=8) as r:
                    data = r.read()
                if data[:4] == b"\x89PNG":
                    break
                data = None
            except Exception:
                data = None
            time.sleep(0.3)
    with rain_lock:
        if data:
            rain_tiles[k] = (now, data, cur)
            if len(rain_tiles) > 200:
                for old in sorted(rain_tiles, key=lambda q: rain_tiles[q][0])[:50]:
                    del rain_tiles[old]
            return data
        e = rain_tiles.get(k)
        return e[1] if e and now - e[0] < 3 * RAIN_TTL else None      # serve slightly stale rather than blank


def rain_valid():
    """Valid time (UTC ISO string) of the newest radar frame, or None when the feed is unreachable / stale."""
    now = time.time()
    with rain_lock:
        if now - rain_meta["at"] < 30:
            return rain_meta["valid"]
        rain_meta["at"] = now                 # throttle retries while the feed is down
    valid = None
    try:
        req = urllib.request.Request(RAIN_META_URL, headers=UA)
        with urllib.request.urlopen(req, timeout=8) as r:
            valid = json.loads(r.read().decode())["meta"]["valid"]
        import calendar
        if now - calendar.timegm(time.strptime(valid, "%Y-%m-%dT%H:%M:%SZ")) > 45 * 60:
            valid = None                      # feed is up but frozen: hide the layer rather than show old rain
    except Exception:
        valid = None
    with rain_lock:
        # A new frame is announced a minute after it first appears: for the first seconds the Mesonet hands out a
        # placeholder for its tiles, and a screen that cached those would show holes until the next frame.
        if valid and valid != rain_meta.get("latest"):
            rain_meta["prev"], rain_meta["latest"], rain_meta["since"] = rain_meta.get("latest"), valid, now
        if valid and rain_meta.get("prev") and now - rain_meta["since"] < 60:
            valid = rain_meta["prev"]
        rain_meta["valid"] = valid
    return valid


class BoundedServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with a cap on simultaneous connections (extra ones get a quick 503) and daemon threads."""
    daemon_threads = True
    request_queue_size = 64
    max_conns = 48

    def __init__(self, *a, **k):
        self.slots = threading.BoundedSemaphore(self.max_conns)
        super().__init__(*a, **k)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            try:
                request.sendall(b"HTTP/1.0 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class Handler(SimpleHTTPRequestHandler):
    timeout = 15                    # drop connections that stall (slow-loris) instead of holding a slot forever

    def host_ok(self):
        """Refuse requests whose Host header is a public DNS name: that is what a DNS-rebinding page sends."""
        try:
            name = urllib.parse.urlsplit("//" + (self.headers.get("Host") or "")).hostname
        except ValueError:
            return False
        if not name:
            return True
        try:
            ipaddress.ip_address(name)
            return True
        except ValueError:
            pass
        if "." not in name or name.endswith(LOCAL_SUFFIXES):
            return True
        return name in [str(h).lower() for h in cfg.get("allowed_hosts", [])]

    def deny(self, code, msg):
        self.send_json({"error": msg}, code)

    def __init__(self, *a, **k):
        super().__init__(*a, directory=os.path.join(BASE, "web"), **k)

    def log_message(self, *a):
        pass

    def do_GET(self):
        if not self.host_ok():
            return self.deny(403, "Unrecognised host name. Add it to allowed_hosts in config.json.")
        path = self.path.split("?")[0]
        if path in ("/api/state", "/api/config"):
            if path == "/api/state":
                with lock:
                    body = dict(state)
                body["planes"] = merge(raw_planes)
                body["server_now"] = time.time()      # lets the browser work out how old the positions are
                body["cfg_ver"] = cfg_ver
                body["flights_today"] = len(seen)
                body["stats_date"] = seen_date
                body["toasts"] = ins.recent_toasts() if ins else []
                body["weather"] = ins.weather(cfg.get("units", "imperial") == "imperial") if ins else None
                clients[self.client_address[0]] = time.time()
            else:
                body = current_config()
                if self.client_address[0] in ("127.0.0.1", "::1") and cfg.get("setup_pin") and cfg.get("setup_pin") == cfg.get("setup_pin_auto"):
                    body["setup_pin_hint"] = cfg["setup_pin"]        # only the display itself (localhost) is told the generated PIN
            self.send_json(body)
        elif path in ("/api/stats", "/api/status"):
            try:
                if path == "/api/stats":
                    qd = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("days", [None])[0]
                    days = stats_days(qd if qd is not None else cfg.get("stats_window_days", 0))
                    self.send_json(ins.stats(today_n=len(seen), imperial=cfg.get("units", "imperial") == "imperial", days=days)
                                   if ins else {"ready": False})
                else:
                    self.send_json(status_json())
            except Exception as e:
                self.send_json({"error": str(e)}, 500)
        elif path in ("/api/trail", "/api/trails", "/api/lanes", "/api/flights", "/api/routes", "/api/corridors", "/api/airways", "/photo"):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            arg = lambda k, dflt="": qs.get(k, [dflt])[0]
            try:
                if path == "/api/trail":
                    self.send_json(trail_json(arg("hex")))
                elif path == "/api/trails":
                    self.send_json(trails_json(float(arg("minutes", "10"))))
                elif path == "/api/lanes":
                    self.send_json(lanes_json())
                elif path == "/api/routes":
                    self.send_json(routes_json(max(1, min(12, int(arg("n", "8"))))))
                elif path == "/api/airways":
                    self.send_json({"airways": load_airways()})
                elif path == "/api/corridors":
                    self.send_json(corridors_json(max(1, min(12, int(arg("n", "8"))))))
                elif path == "/api/flights":
                    self.send_json(flights_json(float(arg("hours", "24"))))
                else:
                    self.send_photo(arg("u"))
            except Exception as e:
                self.send_json({"error": str(e)}, 500)
        elif path == "/api/geocode":
            if not GEO_RL.allow(self.client_address[0]):
                return self.send_json({"results": [], "error": "Too many searches. Wait a minute and try again."}, 429)
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("q", [""])[0].strip()
            try:
                res = geocode(q, 3) if q else []
                self.send_json({"results": [{"name": r["display_name"], "lat": float(r["lat"]),
                                             "lon": float(r["lon"])} for r in res]})
            except Exception as e:
                self.send_json({"results": [], "error": str(e)})
        elif path == "/api/airports":
            if not airports_state["ready"]:
                return self.send_json({"ready": False, "airports": [], "error": airports_state.get("error")})
            lim = float(cfg.get("airport_radius_mi", 100)) / 1.15078
            res = []
            for a in airports:
                if abs(a["lat"] - HOME[0]) > lim / 60 + 0.5:
                    continue                      # cheap latitude prefilter
                d, b = dist_bearing(HOME[0], HOME[1], a["lat"], a["lon"])
                if d <= lim:
                    res.append(dict(a, dist_nm=round(d, 1), bearing=round(b)))
            res.sort(key=lambda a: a["dist_nm"])
            self.send_json({"ready": True, "airports": res[:80]})
        elif path.startswith("/tiles/"):
            self.send_tile(path[7:])
        elif path == "/api/rain":
            self.send_json({"valid": rain_valid() if cfg.get("show_rain", True) else None})
        elif path.startswith("/rain/"):
            self.send_rain(path[6:])
        elif path.startswith("/logo/"):
            self.send_logo(path[6:].split(".")[0].upper())
        elif path == "/setup":
            self.path = "/setup.html"
            super().do_GET()
        elif path == "/status":
            self.path = "/status.html"
            super().do_GET()
        else:
            super().do_GET()

    def send_rain(self, rest):
        # /rain/{z}/{x}/{y}.png -> latest NEXRAD radar tile via the Iowa State Mesonet (no key, US coverage)
        data = None
        try:
            z, x, y = [int(v) for v in rest.replace(".png", "").split("/")]
            if 3 <= z <= 12 and 0 <= x < 2 ** z and 0 <= y < 2 ** z and cfg.get("show_rain", True):
                data = rain_tile(z, x, y, urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("v", [None])[0])
        except Exception:
            data = None
        if data:
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def send_tile(self, rest):
        # /tiles/{z}/{x}/{y}.png -> proxied from Esri's World Dark Gray basemap, cached on disk forever
        try:
            z, x, y = [int(v) for v in rest.replace(".png", "").split("/")]
            if not (0 <= z <= 16 and 0 <= x < 2 ** z and 0 <= y < 2 ** z):
                raise ValueError
        except Exception:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        fp = os.path.join(tile_dir(), str(z), str(x), "%d.png" % y)
        if not os.path.exists(fp) and tile_allowed(z, x, y) and TILE_RL.allow():
            try:
                req = urllib.request.Request(tile_url().format(z=z, x=x, y=y), headers=UA)
                with urllib.request.urlopen(req, timeout=10) as r:
                    data = r.read()
                os.makedirs(os.path.dirname(fp), exist_ok=True)
                with open(fp, "wb") as f:
                    f.write(data)
            except Exception:
                pass
        if os.path.exists(fp):
            data = open(fp, "rb").read()
            self.send_response(200)
            self.send_header("Content-Type", "image/png" if data[:4] == b"\x89PNG" else "image/jpeg")
            self.send_header("Cache-Control", "max-age=604800")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def serve_file(self, fp, ctype=None):
        data = open(fp, "rb").read()
        self.send_response(200)
        self.send_header("Content-Type", ctype or ("image/png" if data[:4] == b"\x89PNG" else "image/jpeg"))
        self.send_header("Cache-Control", "max-age=604800")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_logo(self, code):
        fp = None
        if len(code) in (2, 3) and code.isascii() and code.isalnum():
            if os.path.exists(os.path.join(LOGO_DIR, code + ".png")) or LOGO_RL.allow():
                fp = fetch_logo(code)
        if fp:
            self.serve_file(fp, "image/png")
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def send_photo(self, url):
        """Aircraft photos are fetched once and kept on disk; only URLs the aircraft lookup returned are allowed."""
        if url not in photo_set:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        fp = os.path.join(PHOTO_DIR, hashlib.sha1(url.encode()).hexdigest() + ".jpg")
        if not os.path.exists(fp):
            try:
                req = urllib.request.Request(url, headers=UA)
                with urllib.request.urlopen(req, timeout=10) as r:
                    data = r.read(3_000_000)
                if len(data) > 500:
                    with open(fp, "wb") as f:
                        f.write(data)
            except Exception:
                pass
        if os.path.exists(fp):
            self.serve_file(fp)
        else:                                   # couldn't cache it: let the browser fetch the original directly
            self.send_response(302)
            self.send_header("Location", url)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def send_json(self, body, code=200):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        global HOME, raw_planes, cfg_ver
        if not self.host_ok():
            return self.deny(403, "Unrecognised host name. Add it to allowed_hosts in config.json.")
        if self.path.split("?")[0] not in ("/api/setup", "/api/reset"):
            return self.send_json({"error": "not found"}, 404)
        # a page on another site can't set this header, and a JSON content type forces a CORS preflight that we never approve
        origin = self.headers.get("Origin")
        if origin and urllib.parse.urlsplit(origin).netloc.lower() != (self.headers.get("Host") or "").lower():
            return self.deny(403, "Cross-site request refused")
        if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
            return self.deny(415, "Content-Type must be application/json")
        try:
            n = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self.deny(411, "Content-Length required")
        if not 0 < n <= MAX_POST:
            return self.deny(413, "Request body too large")
        ip = self.client_address[0]
        if not SETUP_RL.allow(ip):
            return self.deny(429, "Too many saves. Wait a minute and try again.")
        try:
            b = json.loads(self.rfile.read(n).decode("utf-8"))
            pin = str(cfg.get("setup_pin") or "")
            if pin:
                if PIN_RL.over(ip):
                    return self.deny(429, "Too many wrong PINs. Try again in a few minutes.")
                if not hmac.compare_digest(str(b.get("pin", "")).encode(), pin.encode()):
                    PIN_RL.hit(ip)
                    return self.deny(403, "Wrong PIN")
                PIN_RL.reset(ip)
            if self.path.split("?")[0] == "/api/reset":
                if b.get("confirm") is not True:
                    raise ValueError("Confirmation missing")
                reset_stats()
                return self.send_json({"ok": True})
            lat, lon = float(b["lat"]), float(b["lon"])
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                raise ValueError("coordinates out of range")
            radius = max(3, min(150, float(b.get("radius_nm", cfg["radius_nm"]))))
            units = b.get("units") if b.get("units") in ("imperial", "metric") else cfg.get("units", "imperial")
            for k in ("show_paths", "show_map", "show_table", "show_airports", "show_counter", "show_lanes", "show_routes", "show_airways", "show_type", "show_stats", "show_weather", "show_highlights", "show_rain", "achievement_sound", "cycle_pages"):
                if k in b:
                    cfg[k] = bool(b[k])
            if "stats_window_days" in b:
                cfg["stats_window_days"] = stats_days(b["stats_window_days"])
            if b.get("table_sort") in ("distance", "altitude"):
                cfg["table_sort"] = b["table_sort"]
            if "airport_radius_mi" in b:
                cfg["airport_radius_mi"] = max(10, min(500, float(b["airport_radius_mi"])))
            cfg.update(lat=lat, lon=lon, address=str(b.get("address", ""))[:200], radius_nm=radius, units=units)
            if "timezone" in b:
                tzv = str(b["timezone"] or "auto").strip()
                cfg["timezone"] = tzv if tzv.lower() == "auto" or TZ_RE.match(tzv) else "auto"
            save_cfg()
            HOME = (lat, lon)
            refresh_tz()
            raw_planes = []
            if loc_key(HOME) != CUR_LOC:
                open_location()                           # separate history / achievements / today's count per place
            cfg_ver += 1
            wake.set()
            self.send_json({"ok": True, "config": current_config()})
        except Exception as e:
            self.send_json({"error": str(e)}, 400)


if __name__ == "__main__":
    print("Home: %.5f, %.5f  radius %s nm" % (HOME[0], HOME[1], cfg["radius_nm"]))
    if not cfg.get("setup_pin"):
        print('WARNING: "allow_open_setup" is on and "setup_pin" is empty: anyone on your network can change the settings.')
    threading.Thread(target=_tz_retry, daemon=True).start()
    threading.Thread(target=poll_loop, daemon=True).start()
    threading.Thread(target=load_airports, daemon=True).start()
    threading.Thread(target=prefetch_assets, daemon=True).start()
    for _a in cache["aircraft"].values():
        if _a and _a.get("photo"):
            photo_set.add(_a["photo"])
    photo_set.update(cache["type_photo"].values())
    port = int(cfg.get("port", 8080))
    print("Serving on http://localhost:%d   setup: http://%s:%d/setup" % (port, lan_ip(), port))
    BoundedServer(("0.0.0.0", port), Handler).serve_forever()
