"""Spotter insights for the flight display: "interesting aircraft" tags, a permanent sightings log, records,
achievements and the stats page data. Python 3.8+, standard library only.

Everything here works from the same sqlite connection / lock as the history log (history.db). The raw position and
flight tables are pruned after a while; the "spotted" table (one row per aircraft, ever) is not, so "last spotted"
dates survive for years.
"""
import json, re, threading, time, urllib.parse, urllib.request
from collections import Counter

EMERG = {"7700": "General emergency", "7600": "Radio failure", "7500": "Hijack"}
# well-known big / unusual airframes: 747s, A380, Antonov, Beluga, Dreamlifter, C-5, bombers, E-4 / E-6
SPECIAL = {"A388", "B744", "B748", "B74S", "A225", "A124", "A3ST", "A337", "BLCF", "C5M", "C5", "B52", "B1", "B2",
           "E4", "E6", "CONC", "VC25", "K35R"}
PFX_RE = re.compile(r"^([A-Z]{3})\d{1,4}[A-Z]{0,2}$")       # airline-style callsign: UAL123, AAY389, EJA304
WARM_MIN = 150          # rarity / "new" tags only mean something once this many different aircraft are logged
RARE_MAX = 2            # a type seen on this many visits or fewer is "rare here"
REGULAR_MIN = 5         # visits before an airframe counts as a regular
EVENT_GAP = 6 * 3600    # same aircraft + same kind of event is logged at most this often
ROMAN = ["", "I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X", "XI", "XII"]
WX = {0: "Clear", 1: "Mostly clear", 2: "Partly cloudy", 3: "Overcast", 45: "Fog", 48: "Freezing fog", 51: "Light drizzle",
      53: "Drizzle", 55: "Heavy drizzle", 56: "Freezing drizzle", 57: "Freezing drizzle", 61: "Light rain", 63: "Rain",
      65: "Heavy rain", 66: "Freezing rain", 67: "Freezing rain", 71: "Light snow", 73: "Snow", 75: "Heavy snow",
      77: "Snow grains", 80: "Rain showers", 81: "Rain showers", 82: "Heavy showers", 85: "Snow showers",
      86: "Snow showers", 95: "Thunderstorm", 96: "Thunderstorm, hail", 99: "Thunderstorm, hail"}

TYPES = {
    "B737": "Boeing 737", "B738": "Boeing 737-800", "B739": "Boeing 737-900", "B37M": "Boeing 737 MAX 7", "B38M": "Boeing 737 MAX 8",
    "B39M": "Boeing 737 MAX 9", "B3XM": "Boeing 737 MAX 10", "B734": "Boeing 737-400", "B733": "Boeing 737-300", "B752": "Boeing 757-200",
    "B753": "Boeing 757-300", "B762": "Boeing 767-200", "B763": "Boeing 767-300", "B764": "Boeing 767-400", "B772": "Boeing 777-200",
    "B77L": "Boeing 777-200LR", "B77W": "Boeing 777-300ER", "B773": "Boeing 777-300", "B788": "Boeing 787-8", "B789": "Boeing 787-9",
    "B78X": "Boeing 787-10", "B744": "Boeing 747-400", "B748": "Boeing 747-8", "B74S": "Boeing 747SP", "A318": "Airbus A318",
    "A319": "Airbus A319", "A320": "Airbus A320", "A321": "Airbus A321", "A20N": "Airbus A320neo", "A21N": "Airbus A321neo",
    "A19N": "Airbus A319neo", "A306": "Airbus A300-600", "A332": "Airbus A330-200", "A333": "Airbus A330-300", "A338": "Airbus A330-800",
    "A339": "Airbus A330-900", "A343": "Airbus A340-300", "A346": "Airbus A340-600", "A359": "Airbus A350-900", "A35K": "Airbus A350-1000",
    "A388": "Airbus A380-800", "BCS1": "Airbus A220-100", "BCS3": "Airbus A220-300", "CRJ2": "Bombardier CRJ-200", "CRJ7": "Bombardier CRJ-700",
    "CRJ9": "Bombardier CRJ-900", "CRJX": "Bombardier CRJ-1000", "E170": "Embraer 170", "E75L": "Embraer 175 (long wing)",
    "E75S": "Embraer 175", "E190": "Embraer 190", "E195": "Embraer 195", "E290": "Embraer E190-E2", "E295": "Embraer E195-E2",
    "E145": "Embraer ERJ-145", "E135": "Embraer ERJ-135", "DH8D": "Dash 8 Q400", "DH8C": "Dash 8-300", "AT76": "ATR 72-600",
    "AT75": "ATR 72-500", "AT72": "ATR 72", "MD11": "McDonnell Douglas MD-11", "MD88": "McDonnell Douglas MD-88",
    "MD82": "McDonnell Douglas MD-82", "MD83": "McDonnell Douglas MD-83", "DC10": "McDonnell Douglas DC-10", "C172": "Cessna 172",
    "C182": "Cessna 182", "C152": "Cessna 152", "C208": "Cessna Caravan", "C210": "Cessna 210", "PC12": "Pilatus PC-12",
    "SR20": "Cirrus SR20", "SR22": "Cirrus SR22", "P28A": "Piper Cherokee", "P28R": "Piper Arrow", "PA46": "Piper Malibu",
    "BE20": "King Air 200", "B350": "King Air 350", "BE35": "Beech Bonanza", "BE36": "Beech Bonanza A36", "BE58": "Beech Baron",
    "C25A": "Citation CJ2", "C25B": "Citation CJ3", "C25C": "Citation CJ4", "C510": "Citation Mustang", "C525": "Citation CJ1",
    "C550": "Citation II", "C560": "Citation V", "C56X": "Citation Excel", "C680": "Citation Sovereign", "C700": "Citation Longitude",
    "C750": "Citation X", "CL30": "Challenger 300", "CL35": "Challenger 350", "CL60": "Challenger 600", "GLF4": "Gulfstream IV",
    "GLF5": "Gulfstream V", "GLF6": "Gulfstream G650", "GLEX": "Bombardier Global Express", "FA7X": "Falcon 7X", "FA8X": "Falcon 8X",
    "F900": "Falcon 900", "E55P": "Embraer Phenom 300", "E50P": "Embraer Phenom 100", "H25B": "Hawker 800", "LJ45": "Learjet 45",
    "LJ60": "Learjet 60", "EC35": "Airbus EC135 helicopter", "EC45": "Airbus EC145 helicopter", "R44": "Robinson R44", "R22": "Robinson R22",
    "S76": "Sikorsky S-76", "B06": "Bell 206", "B407": "Bell 407", "A109": "Agusta A109", "C17": "Boeing C-17 Globemaster",
    "C5M": "Lockheed C-5M Galaxy", "C130": "Lockheed C-130 Hercules", "K35R": "Boeing KC-135", "KC10": "McDonnell Douglas KC-10",
    "B52": "Boeing B-52", "E3TF": "Boeing E-3 Sentry", "E6": "Boeing E-6 Mercury", "A225": "Antonov An-225", "A124": "Antonov An-124",
    "A3ST": "Airbus Beluga", "A337": "Airbus BelugaXL", "BLCF": "Boeing Dreamlifter", "DC3": "Douglas DC-3", "PA32": "Piper Cherokee Six",
    "PA34": "Piper Seneca", "TBM9": "Daher TBM 900", "TBM8": "Daher TBM 850", "M20P": "Mooney M20", "AA5": "Grumman Tiger",
}
AIRLINES = {
    "AAL": "American Airlines", "UAL": "United Airlines", "DAL": "Delta Air Lines", "SWA": "Southwest Airlines", "JBU": "JetBlue",
    "ASA": "Alaska Airlines", "NKS": "Spirit Airlines", "FFT": "Frontier Airlines", "AAY": "Allegiant Air", "HAL": "Hawaiian Airlines",
    "SKW": "SkyWest", "RPA": "Republic Airways", "ENY": "Envoy Air", "EDV": "Endeavor Air", "PDT": "Piedmont Airlines",
    "ASH": "Mesa Airlines", "GJS": "GoJet", "CPZ": "Compass Airlines", "JIA": "PSA Airlines", "QXE": "Horizon Air",
    "FDX": "FedEx Express", "UPS": "UPS Airlines", "GTI": "Atlas Air", "ABX": "ABX Air", "KFS": "Kalitta Air", "CLX": "Cargolux",
    "EJA": "NetJets", "LXJ": "Flexjet", "XOJ": "XOJET", "VJA": "VistaJet", "WWI": "Wheels Up", "TWY": "Wheels Up",
    "ACA": "Air Canada", "WJA": "WestJet", "BAW": "British Airways", "DLH": "Lufthansa", "AFR": "Air France", "KLM": "KLM",
    "UAE": "Emirates", "QTR": "Qatar Airways", "ETD": "Etihad", "KAL": "Korean Air", "AAR": "Asiana", "JAL": "Japan Airlines",
    "ANA": "All Nippon Airways", "CPA": "Cathay Pacific", "SIA": "Singapore Airlines", "QFA": "Qantas", "VIR": "Virgin Atlantic",
    "IBE": "Iberia", "AZA": "ITA Airways", "SAS": "SAS", "FIN": "Finnair", "EIN": "Aer Lingus", "ICE": "Icelandair",
    "TAP": "TAP Air Portugal", "THY": "Turkish Airlines", "AMX": "Aeromexico", "VOI": "Volaris", "AVA": "Avianca", "LAN": "LATAM",
    "CMP": "Copa Airlines", "RCH": "US Air Force (Air Mobility)", "CNV": "US Navy", "EXS": "Jet2",
}

# id, name, what is counted, tier thresholds, unit, lower-is-better
ACH = [
    ("aircraft", "Spotter", "Unique aircraft", [10, 50, 100, 250, 500, 1000, 2500, 5000, 10000], "n", False),
    ("types", "Type Collector", "Aircraft types", [5, 10, 20, 35, 50, 75, 100], "n", False),
    ("airlines", "Airline Buff", "Airlines & operators", [5, 10, 20, 35, 50, 75, 100], "n", False),
    ("mil", "Eyes on the Skies", "Military aircraft", [1, 10, 25, 100, 250], "n", False),
    ("rare", "Rare Bird", "Rare-type aircraft", [1, 5, 15, 40, 100], "n", False),
    ("regular", "Old Friend", "Visits by one aircraft", [3, 5, 10, 25, 50], "n", False),
    ("busy", "Busy Sky", "Flights in one day", [50, 100, 200, 400, 800], "n", False),
    ("high", "High Flyer", "Highest altitude", [30000, 35000, 40000, 43000, 45000], "ft", False),
    ("close", "Right Overhead", "Closest pass", [3, 1, 0.5, 0.25], "nm", True),
    ("mayday", "Mayday", "Emergency squawks", [1, 3, 10], "n", False),
    ("stay", "Long Stay", "Longest time on radar", [1800, 3600, 7200, 14400, 28800], "s", False),
]


def is_mil(p):
    if (p.get("dbflags") or 0) & 1:
        return True
    try:
        h = int(p["hex"], 16)
    except (KeyError, ValueError, TypeError):
        return False
    return 0xAE0000 <= h <= 0xAFFFFF          # US military block


def airline_prefix(cs):
    m = PFX_RE.match(cs or "")
    return m.group(1) if m else None


def local_midnight(now):
    t = time.localtime(now)
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))


class Spot(object):
    __slots__ = ("hex", "reg", "type", "desc", "cs", "pfx", "first", "last", "prev", "visits", "min_dist", "max_alt",
                 "max_gs", "tags", "dirty")

    def __init__(self, hexid, now):
        self.hex, self.reg, self.type, self.desc, self.cs, self.pfx = hexid, None, None, None, None, None
        self.first = self.last = now
        self.prev = None
        self.visits = 0
        self.min_dist = self.max_alt = self.max_gs = None
        self.tags = set()
        self.dirty = True


class Insights(object):
    def __init__(self, db, dblock, cfg, ua, names_fn=None, home_fn=None, aircraft_fn=None):
        self.db, self.lock, self.cfg, self.ua = db, dblock, cfg, ua
        self.names_fn = names_fn or (lambda: {})
        self.aircraft_fn = aircraft_fn or (lambda: {})
        self.home_fn = home_fn or (lambda: (0.0, 0.0))
        self.sp = {}                    # hex -> Spot (whole table, kept in memory)
        self.type_n = Counter()         # visits per aircraft type
        self.tdesc = {}                 # type code -> description
        self.rec = {}                   # key -> [value, hex, label, type, ts]
        self.rec_dirty = set()
        self.tiers = {}                 # achievement id -> (tier, ts)
        self.toasts = []                # recent unlocks: dicts
        self.ev_last = {}
        self.ev_pend = []
        self.n_emerg = 0
        self.error = None
        self._cache = {}
        self._wx = None
        self._wx_t = self._wx_try = 0
        self._wx_busy = False
        self.init()

    # ---------------------------------------------------------------- storage
    def init(self):
        with self.lock:
            db = self.db
            db.executescript("""
                CREATE TABLE IF NOT EXISTS spotted(hex TEXT PRIMARY KEY, reg TEXT, type TEXT, desc TEXT, cs TEXT, pfx TEXT,
                    first_ts REAL, last_ts REAL, prev_ts REAL, visits INTEGER, min_dist REAL, max_alt INTEGER, max_gs INTEGER,
                    tags TEXT) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS records(k TEXT PRIMARY KEY, val REAL, hex TEXT, label TEXT, type TEXT, ts REAL);
                CREATE TABLE IF NOT EXISTS achv(id TEXT PRIMARY KEY, tier INTEGER, ts REAL);
                CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, hex TEXT, reg TEXT, type TEXT,
                    cs TEXT, kind TEXT, note TEXT);
                CREATE INDEX IF NOT EXISTS ev_ts ON events(ts);
            """)
            if not db.execute("SELECT 1 FROM meta WHERE k='spotted_v1'").fetchone():
                self._backfill()
            for r in db.execute("SELECT hex, reg, type, desc, cs, pfx, first_ts, last_ts, prev_ts, visits, min_dist, max_alt, "
                                "max_gs, tags FROM spotted"):
                s = Spot(r[0], r[6])
                (s.reg, s.type, s.desc, s.cs, s.pfx, s.first, s.last, s.prev, s.visits, s.min_dist, s.max_alt, s.max_gs) = \
                    (r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8], r[9] or 0, r[10], r[11], r[12])
                s.tags = set(t for t in (r[13] or "").split(",") if t)
                s.dirty = False
                self.sp[s.hex] = s
                if s.type:
                    self.type_n[s.type] += s.visits
                    if s.desc:
                        self.tdesc[s.type] = s.desc
            if not db.execute("SELECT 1 FROM meta WHERE k='stay_v1'").fetchone():       # longest stay, from the existing flight log
                r = db.execute("SELECT hex, COALESCE(NULLIF(callsign,''), reg, hex), type, last_ts-first_ts, last_ts FROM flights "
                               "WHERE last_ts>first_ts ORDER BY last_ts-first_ts DESC LIMIT 1").fetchone()
                if r:
                    db.execute("INSERT OR IGNORE INTO records VALUES ('stay', ?, ?, ?, ?, ?)", (r[3], r[0], r[1], r[2], r[4]))
                db.execute("INSERT OR REPLACE INTO meta VALUES ('stay_v1', ?)", (str(time.time()),))
            for r in db.execute("SELECT k, val, hex, label, type, ts FROM records"):
                self.rec[r[0]] = [r[1], r[2], r[3], r[4], r[5]]
            self.n_emerg = db.execute("SELECT COUNT(*) FROM events WHERE kind='emerg'").fetchone()[0]
            first_run = db.execute("SELECT COUNT(*) FROM achv").fetchone()[0] == 0
            for r in db.execute("SELECT id, tier, ts FROM achv"):
                self.tiers[r[0]] = (r[1], r[2])
            # existing history must not announce a pile of "unlocked" toasts: not on the first run, nor for achievements added later
            self.evaluate(silent=first_run, silent_ids=set(a[0] for a in ACH if a[0] not in self.tiers))
            db.commit()

    def _backfill(self):
        """First start after this feature arrived: build the sightings table from the flight log that already exists."""
        db = self.db
        rows = db.execute("SELECT hex, MAX(reg), MAX(type), MAX(callsign), MIN(first_ts), MAX(last_ts), COUNT(*), MIN(min_dist), "
                          "MAX(max_alt) FROM flights GROUP BY hex").fetchall()
        db.executemany("INSERT OR IGNORE INTO spotted(hex, reg, type, desc, cs, pfx, first_ts, last_ts, prev_ts, visits, min_dist, "
                       "max_alt, max_gs, tags) VALUES (?,?,?,NULL,?,?,?,?,NULL,?,?,?,NULL,'')",
                       [(r[0], r[1], r[2], r[3], airline_prefix(r[3]), r[4], r[5], r[6], r[7], r[8]) for r in rows])
        hi = db.execute("SELECT hex, callsign, type, max_alt, last_ts FROM flights WHERE max_alt>0 AND max_alt<=60000 "
                        "ORDER BY max_alt DESC LIMIT 1").fetchone()
        if hi:
            db.execute("INSERT OR REPLACE INTO records VALUES ('alt', ?, ?, ?, ?, ?)", (hi[3], hi[0], hi[1], hi[2], hi[4]))
        lo = db.execute("SELECT hex, callsign, type, min_dist, last_ts FROM flights WHERE min_dist IS NOT NULL "
                        "ORDER BY min_dist ASC LIMIT 1").fetchone()
        if lo:
            db.execute("INSERT OR REPLACE INTO records VALUES ('near', ?, ?, ?, ?, ?)", (lo[3], lo[0], lo[1], lo[2], lo[4]))
        db.execute("INSERT OR REPLACE INTO meta VALUES ('spotted_v1', ?)", (str(time.time()),))

    def flush(self):
        """Write changed rows. Called from the history flush (lock already held) and before stats are built."""
        try:
            with self.lock:
                rows = [(s.hex, s.reg, s.type, s.desc, s.cs, s.pfx, s.first, s.last, s.prev, s.visits, s.min_dist, s.max_alt,
                         s.max_gs, ",".join(sorted(s.tags))) for s in self.sp.values() if s.dirty]
                if rows:
                    self.db.executemany("INSERT OR REPLACE INTO spotted VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
                    for s in self.sp.values():
                        s.dirty = False
                if self.rec_dirty:
                    for k in self.rec_dirty:
                        v = self.rec[k]
                        self.db.execute("INSERT OR REPLACE INTO records VALUES (?,?,?,?,?,?)", (k, v[0], v[1], v[2], v[3], v[4]))
                    self.rec_dirty.clear()
                if self.ev_pend:
                    self.db.executemany("INSERT INTO events(ts, hex, reg, type, cs, kind, note) VALUES (?,?,?,?,?,?,?)", self.ev_pend)
                    self.ev_pend = []
                self.evaluate()
                self.db.commit()
        except Exception as e:
            self.error = str(e)

    # ---------------------------------------------------------------- live observation
    @property
    def warm(self):
        return len(self.sp) >= WARM_MIN

    def _event(self, now, s, kind, note=""):
        k = (s.hex, kind)
        if now - self.ev_last.get(k, 0) < EVENT_GAP:
            return
        self.ev_last[k] = now
        self.ev_pend.append((now, s.hex, s.reg, s.type, s.cs, kind, note))
        if kind == "emerg":
            self.n_emerg += 1

    def _record(self, k, val, high, s, now):
        cur = self.rec.get(k)
        if cur is None or (val > cur[0] if high else val < cur[0]):
            self.rec[k] = [val, s.hex, s.cs or s.reg or s.hex.upper(), s.type, now]
            self.rec_dirty.add(k)

    def observe(self, p, new_visit, now=None, visit_start=None):
        """One airborne plane seen this poll. new_visit is True the first time in a fresh visit (not after a restart)."""
        try:
            now = now or time.time()
            h = p["hex"]
            s = self.sp.get(h)
            if s is None:
                s = self.sp[h] = Spot(h, now)
            if new_visit:
                s.prev = s.last if s.visits else None
                s.visits += 1
                if s.type:
                    self.type_n[s.type] += 1
            s.last = now
            t = p.get("type_code")
            if t and not s.type:
                s.type = t
                self.type_n[t] += s.visits
            if t and p.get("type_desc") and p["type_desc"] != s.desc and t == s.type:
                s.desc = self.tdesc[t] = p["type_desc"]
            s.reg = p.get("reg") or s.reg
            if p.get("callsign"):
                s.cs = p["callsign"]
                s.pfx = airline_prefix(s.cs) or s.pfx
            d, alt, gs = p.get("dist_nm"), p.get("alt_ft"), p.get("gs_kt")
            if d is not None and (s.min_dist is None or d < s.min_dist):
                s.min_dist = d
            if alt is not None and 0 < alt <= 60000:
                if s.max_alt is None or alt > s.max_alt:
                    s.max_alt = alt
                self._record("alt", alt, True, s, now)
            if isinstance(gs, (int, float)) and 40 < gs < 800:
                if s.max_gs is None or gs > s.max_gs:
                    s.max_gs = int(gs)
                self._record("speed", gs, True, s, now)
            if d is not None and alt is not None:
                self._record("near", d, False, s, now)
            if visit_start and now > visit_start:
                self._record("stay", now - visit_start, True, s, now)       # seconds on the radar this visit, first seen to last seen
            sq = str(p.get("squawk") or "")
            if sq in EMERG:
                s.tags.add("emerg")
                self._event(now, s, "emerg", sq)
            if is_mil(p):
                s.tags.add("mil")
            if (p.get("dbflags") or 0) & 2:
                s.tags.add("int")
                self._event(now, s, "int")
            if new_visit and self.warm and s.type:
                if s.type in SPECIAL:
                    self._event(now, s, "special")
                elif 0 < self.type_n.get(s.type, 0) <= RARE_MAX:
                    self._event(now, s, "rare")
            s.dirty = True
        except Exception as e:
            self.error = str(e)

    def tags(self, p, now=None):
        """Highlight tags for a live plane, computed from memory only (called for every plane on every state request)."""
        now = now or time.time()
        out = []
        sq = str(p.get("squawk") or "")
        if sq in EMERG:
            out.append("emerg:" + sq)
        if is_mil(p):
            out.append("mil")
        if (p.get("dbflags") or 0) & 2:
            out.append("int")
        s = self.sp.get(p["hex"])
        t = p.get("type_code") or (s.type if s else None)
        if t in SPECIAL:
            out.append("special")
        elif self.warm and t and 0 < self.type_n.get(t, 0) <= RARE_MAX:
            out.append("newtype" if self.type_n[t] == 1 and s and s.visits == 1 else "rare")
        if s and self.warm and s.visits >= REGULAR_MIN:
            out.append("regular:%d" % s.visits)
        return out

    def seen_info(self, hexid):
        s = self.sp.get(hexid)
        if s and s.visits > 1 and s.prev:
            return {"n": s.visits, "prev": s.prev}
        return None

    # ---------------------------------------------------------------- achievements
    def _day_counts(self):
        c = self._cache.get("busy")
        if c and time.time() - c[0] < 300:
            return c[1]
        with self.lock:
            day = self.db.execute("SELECT date(first_ts,'unixepoch','localtime') d, COUNT(*) n FROM flights GROUP BY d "
                                  "ORDER BY n DESC LIMIT 1").fetchone()
            hour = self.db.execute("SELECT strftime('%H', first_ts,'unixepoch','localtime') h, COUNT(*) n FROM flights GROUP BY h "
                                   "ORDER BY n DESC LIMIT 1").fetchone()
        v = ({"date": day[0], "n": day[1]} if day else None, {"hour": int(hour[0]), "n": hour[1]} if hour else None)
        self._cache["busy"] = (time.time(), v)
        return v

    def values(self):
        sp = list(self.sp.values())
        rare_types = set(t for t, n in self.type_n.items() if 0 < n <= RARE_MAX)
        day, _ = self._day_counts()
        rec = self.rec
        return {
            "aircraft": len(sp),
            "types": len(set(s.type for s in sp if s.type)),
            "airlines": len(set(s.pfx for s in sp if s.pfx)),
            "mil": sum(1 for s in sp if "mil" in s.tags),
            "rare": sum(1 for s in sp if s.type in rare_types) if self.warm else 0,
            "regular": max([s.visits for s in sp] or [0]),
            "busy": day["n"] if day else 0,
            "high": rec["alt"][0] if "alt" in rec else None,
            "close": rec["near"][0] if "near" in rec else None,
            "mayday": self.n_emerg,
            "stay": rec["stay"][0] if "stay" in rec else None,
        }

    @staticmethod
    def _tier(thr, val, lower):
        if val is None:
            return 0
        return sum(1 for t in thr if (val <= t if lower else val >= t))

    def evaluate(self, silent=False, silent_ids=()):
        try:
            vals = self.values()
            now = time.time()
            for aid, name, blurb, thr, unit, lower in ACH:
                t = self._tier(thr, vals.get(aid), lower)
                old = self.tiers.get(aid, (0, None))[0]
                if t > old:
                    quiet = silent or aid in silent_ids
                    self.tiers[aid] = (t, None if quiet else now)
                    self.db.execute("INSERT OR REPLACE INTO achv VALUES (?,?,?)", (aid, t, None if quiet else now))
                    if not quiet:
                        self.toasts.append({"id": aid, "name": name, "tier": t, "roman": ROMAN[min(t, len(ROMAN) - 1)],
                                            "thr": thr[t - 1], "unit": unit, "blurb": blurb, "ts": now})
            self.toasts = [x for x in self.toasts if now - x["ts"] < 600]
        except Exception as e:
            self.error = str(e)

    def recent_toasts(self, within=120):
        now = time.time()
        return [x for x in self.toasts if now - x["ts"] < within]

    # ---------------------------------------------------------------- weather (Open-Meteo, no key)
    def weather(self, imperial=True):
        if self.cfg.get("show_weather") is False:
            return None
        now = time.time()
        if now - self._wx_t > 900 and not self._wx_busy and now - self._wx_try > 120:
            self._wx_busy, self._wx_try = True, now
            threading.Thread(target=self._fetch_wx, args=(imperial,), daemon=True).start()
        return self._wx

    def _fetch_wx(self, imperial):
        try:
            lat, lon = self.home_fn()
            qs = urllib.parse.urlencode({"latitude": round(lat, 2), "longitude": round(lon, 2),     # ~1 km is plenty for weather
                                         "current": "temperature_2m,weather_code,wind_speed_10m,wind_direction_10m",
                                         "temperature_unit": "fahrenheit" if imperial else "celsius",
                                         "wind_speed_unit": "mph" if imperial else "kmh"})
            req = urllib.request.Request("https://api.open-meteo.com/v1/forecast?" + qs, headers=self.ua)
            with urllib.request.urlopen(req, timeout=10) as r:
                c = json.loads(r.read().decode("utf-8")).get("current") or {}
            if c.get("temperature_2m") is not None:
                code = int(c.get("weather_code") or 0)
                self._wx = {"temp": round(c["temperature_2m"]), "unit": "F" if imperial else "C", "code": code,
                            "text": WX.get(code, ""), "wind": round(c.get("wind_speed_10m") or 0),
                            "wind_unit": "mph" if imperial else "km/h", "wdir": c.get("wind_direction_10m"),
                            "imperial": imperial}
                self._wx_t = time.time()
        except Exception:
            pass
        finally:
            self._wx_busy = False

    # ---------------------------------------------------------------- stats page
    def _window(self, days, now):
        """Aircraft aggregated over the last N days, from the flight log (kept ~400 days). days <= 0: everything ever seen."""
        if days <= 0:
            return list(self.sp.values()), None
        cut = now - days * 86400
        with self.lock:
            rows = self.db.execute("SELECT hex, callsign, reg, type, first_ts, last_ts, min_dist, max_alt FROM flights "
                                   "WHERE last_ts>=?", (cut,)).fetchall()
        agg = {}
        for hx, cs, reg, ty, f, l, md, ma in rows:
            s = agg.get(hx)
            if s is None:
                s = agg[hx] = Spot(hx, f)
                s.visits, s.dirty, s.last = 0, False, l
            s.visits += 1
            s.first, s.last = min(s.first, f), max(s.last, l)
            s.cs, s.reg, s.type = cs or s.cs, reg or s.reg, ty or s.type
            if md is not None and (s.min_dist is None or md < s.min_dist):
                s.min_dist = md
            if ma and (s.max_alt is None or ma > s.max_alt):
                s.max_alt = ma
        for s in agg.values():
            s.pfx = airline_prefix(s.cs)
            o = self.sp.get(s.hex)
            if o:
                s.tags, s.desc = o.tags, o.desc
        return list(agg.values()), rows

    def stats(self, today_n=0, imperial=True, force=False, days=0):
        days = int(days or 0)
        key = (imperial, days)
        c = self._cache.setdefault("stats", {}).get(key)
        if c and not force and time.time() - c[0] < (20 if days <= 0 else 60):
            return c[1]
        self.flush()
        now = time.time()
        mid = local_midnight(now)
        names = {}
        try:
            names = self.names_fn() or {}
        except Exception:
            pass
        spots, wrows = self._window(days, now)
        allsp = list(self.sp.values())
        vals = self.values()
        total_visits = sum(s.visits for s in spots) or 1
        guess = {}
        try:
            for hx, ac in list(self.aircraft_fn().items()):        # registry lookups: "Manufacturer model" for codes we don't know
                s = self.sp.get(hx)
                if s and s.type and ac and ac.get("type") and s.type not in guess:
                    guess[s.type] = ((ac.get("manufacturer") or "").title() + " " + ac["type"]).strip()
        except Exception:
            pass
        tname = lambda t: TYPES.get(t) or guess.get(t) or self.tdesc.get(t)
        aname = lambda c_: names.get(c_) or AIRLINES.get(c_)
        types = Counter()
        per = {}
        for s in spots:
            if s.type:
                types[s.type] += s.visits
            if s.pfx:
                e = per.setdefault(s.pfx, {"n": 0, "ac": 0, "types": Counter(), "last": 0})
                e["n"] += s.visits
                e["ac"] += 1
                e["last"] = max(e["last"], s.last)
                if s.type:
                    e["types"][s.type] += s.visits
        top_types = [{"type": t, "desc": tname(t), "n": n, "pct": round(100.0 * n / total_visits, 1)} for t, n in types.most_common(5)]
        by_air = sorted(per.items(), key=lambda kv: -kv[1]["n"])
        top_air = [{"code": c_, "name": aname(c_), "n": e["n"], "pct": round(100.0 * e["n"] / total_visits, 1)} for c_, e in by_air[:5]]
        airlines = []
        for c_, e in by_air[:8]:
            tt = e["types"].most_common(1)
            airlines.append({"code": c_, "name": aname(c_), "n": e["n"], "pct": round(100.0 * e["n"] / total_visits, 1),
                             "aircraft": e["ac"], "types": len(e["types"]), "top_type": tt[0][0] if tt else None,
                             "top_desc": tname(tt[0][0]) if tt else None, "last": e["last"]})
        freq = sorted(spots, key=lambda s: (-s.visits, -s.last))[:3]
        freq = [{"hex": s.hex, "reg": s.reg, "type": s.type, "desc": tname(s.type), "cs": s.cs, "n": s.visits, "last": s.last}
                for s in freq if s.visits > 1]
        if days <= 0:
            day, hour = self._day_counts()
            rec = {k: {"value": v[0], "label": v[2], "type": v[3], "ts": v[4], "hex": v[1]} for k, v in self.rec.items()}
        else:
            dc, hc = Counter(), Counter()
            for r in wrows:
                lt = time.localtime(r[4])
                dc[time.strftime("%Y-%m-%d", lt)] += 1
                hc[lt.tm_hour] += 1
            day = {"date": dc.most_common(1)[0][0], "n": dc.most_common(1)[0][1]} if dc else None
            hour = {"hour": hc.most_common(1)[0][0], "n": hc.most_common(1)[0][1]} if hc else None
            rec = {}
            hi = max((s for s in spots if s.max_alt and s.max_alt <= 60000), key=lambda s: s.max_alt, default=None)
            lo = min((s for s in spots if s.min_dist is not None), key=lambda s: s.min_dist, default=None)
            for k, s, v in (("alt", hi, hi and hi.max_alt), ("near", lo, lo and lo.min_dist)):
                if s:
                    rec[k] = {"value": v, "label": s.cs or s.reg or s.hex.upper(), "type": s.type, "ts": s.last, "hex": s.hex}
            if wrows:
                lg = max(wrows, key=lambda r: r[5] - r[4])
                if lg[5] > lg[4]:
                    rec["stay"] = {"value": lg[5] - lg[4], "label": lg[1] or lg[2] or lg[0].upper(), "type": lg[3], "ts": lg[4], "hex": lg[0]}
        with self.lock:
            tn = self.db.execute("SELECT COUNT(*) FROM flights WHERE first_ts>=?", (mid,)).fetchone()
            ev = [dict(zip(("ts", "hex", "reg", "type", "cs", "kind", "note"), r)) for r in self.db.execute(
                "SELECT ts, hex, reg, type, cs, kind, note FROM events ORDER BY ts DESC LIMIT 8")]
        cut = now - days * 86400 if days > 0 else mid
        rare_types = set(t for t, n in self.type_n.items() if 0 < n <= RARE_MAX)
        rare = []
        if self.warm:
            for s in allsp:
                why = ("emergency" if "emerg" in s.tags else "special" if s.type in SPECIAL else
                       "rare" if s.type in rare_types else "interesting" if "int" in s.tags else None)
                if why:
                    rare.append((s.last, why, s))
            order = {"emergency": 0, "special": 1, "interesting": 2, "rare": 3}
            rare.sort(key=lambda x: (order[x[1]], self.type_n.get(x[2].type, 0) if x[1] == "rare" else 0, -x[0]))
        rare = [{"hex": s.hex, "reg": s.reg, "type": s.type, "desc": tname(s.type), "cs": s.cs, "why": why,
                 "n": s.visits, "first": s.first, "last": s.last, "type_n": self.type_n.get(s.type, 0)}
                for _, why, s in rare[:8]]
        ach = []
        for aid, name, blurb, thr, unit, lower in ACH:
            v = vals.get(aid)
            tier, ts = self.tiers.get(aid, (0, None))
            tier = max(tier, self._tier(thr, v, lower))
            nxt = thr[tier] if tier < len(thr) else None
            if v is None or nxt is None:
                prog = 1.0 if nxt is None and tier else 0.0
            elif lower:
                prog = min(1.0, nxt / v) if v > 0 else 1.0
            else:
                lo_ = thr[tier - 1] if tier else 0
                prog = max(0.0, min(1.0, (v - lo_) / float(nxt - lo_)))
            ach.append({"id": aid, "name": name, "blurb": blurb, "unit": unit, "tier": tier, "tiers": len(thr),
                        "roman": ROMAN[min(tier, len(ROMAN) - 1)], "value": v, "next": nxt, "progress": round(prog, 3),
                        "ts": ts})
        out = {
            "ready": bool(allsp), "warm": self.warm, "now": now, "window_days": days,
            "since": (now - days * 86400) if days > 0 else min([s.first for s in allsp] or [now]),
            "totals": {"aircraft": len(spots), "types": len(set(s.type for s in spots if s.type)),
                       "airlines": len(set(s.pfx for s in spots if s.pfx)), "visits": total_visits,
                       "today": today_n, "today_visits": tn[0],
                       "new": sum(1 for s in allsp if s.first >= cut), "mil": sum(1 for s in spots if "mil" in s.tags)},
            "top_types": top_types, "top_airlines": top_air, "airlines": airlines, "frequent": freq,
            "records": rec, "busiest_day": day, "busiest_hour": hour,
            "achievements": ach, "unlocked": sum(1 for a in ach if a["tier"] > 0), "rare": rare, "highlights": ev,
            "weather": self.weather(imperial),
        }
        self._cache["stats"][key] = (time.time(), out)
        return out
