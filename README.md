# Flight Display

Shows aircraft flying near a chosen address: a flight card (callsign, airline,
route, aircraft type, altitude, speed, photo) plus a live radar with trails.
Runs entirely on one Raspberry Pi per screen. Python standard library only; no pip installs.

## Configure
Edit `config.json`:
- `address` (geocoded once and cached) **or** `lat` / `lon` for exact coordinates
- `radius_nm`: how far out to look (nautical miles). 15-30 is good for a city.
- `units`: `imperial` or `metric`

## Try it on a PC
`python server.py` then open http://localhost:8080

## Install
See **[INSTALL.md](INSTALL.md)** for Raspberry Pi, ROCK64 and other Linux boards, plus automatic updates.

## Data sources (all free, non-commercial)
- Positions: adsb.lol -> airplanes.live -> adsb.fi (automatic fallback, see `sources`). adsb.lol data is licensed under the ODbL 1.0 (https://opendatacommons.org/licenses/odbl/1-0/); the display credits it on screen.
- Route / airline / aircraft type / photo: adsbdb.com (cached in `cache.json`)

## History, trails and lanes
Every airborne position is logged to a sqlite file (created automatically), so trails survive page reloads and
server restarts. Each location keeps its own history, sightings, achievements, records and "flights today" count
(`history-<lat>_<lon>.db`, locations within about 0.1° share one): change the home location in setup and the display switches
to that place's history, and switching back picks up where it left off. An older single `history.db` is adopted by whichever
location it was recorded at. The featured plane draws its whole logged visit (fading with age); other planes show the last 10 minutes.
`/api/flights?hours=24` lists logged flights (callsign, route, type, closest approach, max altitude).
Traffic is also counted into a grid; cells many separate flights have crossed are drawn as orange "lanes" (toggle in
setup). Lanes start empty and sharpen as data accumulates. `history_days` in `config.json` (default 14) sets how long
raw positions are kept; lane counts and the flight log are kept much longer.

## Top routes page
Every `routes_every_s` seconds (default 90) the live radar swaps for a "Top routes" page for `routes_dwell_s` seconds (default 20):
the most common airport pairs (both directions merged) ranked on the left, and on the map each pair's real logged track with its
origin (dot) and destination (arrowhead) named where it crosses the radar edge. The busy-lane overlay shows only on this page.
It stays on the live view while a plane is overhead or you're browsing with the arrow keys. Press `R` to flip views by hand.
Turn it off with "Top routes page" in setup (`show_routes`). Data comes from `/api/routes`.

Logos for common airlines are pre-downloaded, and aircraft photos are cached in `photos/`.

## Highlights: interesting aircraft
Planes worth a look get a coloured chip on the flight card, a pulsing ring and a ★ on the radar, and the card jumps to them
when they first appear (an emergency squawk pins the card until it leaves). Tags: **emergency** (squawk 7700 / 7600 / 7500),
**military**, **interesting** (flagged in the ADS-B database), **special aircraft** (747, A380, Antonov, Beluga, C-5, B-52 and a
few more), **new type for you** (first time that aircraft type was logged here), **rare here** (type seen twice or fewer) and
**regular** (an airframe that keeps coming back). "Rare" and "new type" switch on once 150 different aircraft are logged, so
they mean something. Turn it off with "Highlight interesting aircraft" in setup (`show_highlights`).

The card also shows the flight phase ("Departing DCA", "Arriving BNA · 1,500 fpm", "On final to LAS") with vertical rate, a
progress bar along the route and the time to go. These come from the route's airports and the plane's own position.

## Sky stats, achievements and rare finds
Each location's history file has a permanent "spotted" table: one row per aircraft ever seen (first / last seen, number of visits, closest pass,
highest altitude, tags). Unlike the raw positions it is never pruned, so "last spotted" dates last for years. The first start
after updating builds it from the existing flight log.
Two extra pages join the rotation (the other pages alternate with them so the live view still gets most of the screen):
- **Sky stats**: unique aircraft / types / airlines, flights today, most common aircraft and airline, the most frequent
  visitor, records (highest, closest, fastest, busiest day and hour) and current weather.
- **Achievements**: tiered badges (Spotter, Type Collector, Airline Buff, Eyes on the Skies, Rare Bird, Old Friend, Busy Sky,
  High Flyer, Right Overhead, Mayday) with progress to the next tier, plus **Rare finds** with the date each was last spotted.
  New tiers pop up as a toast on the radar. Existing history is credited silently the first time, with no toast flood.
**By airline** is a third page: each airline's visits and share, how many different aircraft and types it flew, its most common
type and when it was last seen. The stats pages use the **stats window** from setup (`stats_window_days`: all time, 24 hours,
7, 30, 90 days or a year; windows come from the flight log, which is kept about 400 days). Achievements, rare finds and the
speed record are always all-time.
The idle screen rotates facts from the same data (weather, today's count, most common aircraft, latest rare find).
Press `R` to step through live, routes, lanes, stats and achievements by hand. Settings: "Stats & achievements pages" (`show_stats`)
and "Weather" (`show_weather`). Weather comes from open-meteo.com (free, no key); only your location rounded to about 1 km is sent.
Data: `/api/stats`.

## Time on the radar
The flight list has an **On radar** column: how long each plane's current visit has been going (first seen to now, airborne
only). It ticks live and warms up from grey to yellow (30 min), orange (1 h) and red (2 h), which makes loopers, pattern work
and survey flights stand out. The flight card shows the same for the selected plane. The longest ever is the **Longest stay**
record on the Sky stats page. A plane that leaves and returns within 30 minutes counts as one visit.

## Clicking around
Click or tap any plane on the radar, or any dot in the altitude column, to put it on the flight card. The card holds that plane
for 30 seconds (Esc or Space returns to auto). Clicking from a stats or routes page jumps back to the live view. The mouse pointer
turns into a hand over anything clickable. Table rows and the arrow keys still work as before.

## Status page
`http://<device-ip>:8080/status` (also `/api/status` as JSON) shows whether the device is healthy: which feed is active and how
old its data is, per-feed success / failure counts, whether a browser is actually loading the display, how many routes are
resolved, route-lookup budgets, database size and last write, caches, CPU temperature, memory, disk space, the installed version
and the end of the update log. Problems are listed at the top (stale data, fallback feed in use, hot CPU, low disk, exhausted
budgets, no display polling). It contains no keys or PINs.

## Route accuracy
Routes come from adsb.lol's route database, then adsbdb. Airlines reuse flight numbers, so every candidate leg
is checked against the plane's live position and heading, and the first one that fits is shown. Flights where
nothing fits (Southwest is the usual case) show "Route not found".
For those, the server can ask a live schedule source. Both are metered, answers are cached for 6 hours, and the plane's own
position/heading is still used to pick the right leg (the same flight number often flies two legs a day):
- `"aeroapi_key"`: FlightAware AeroAPI, tried first. Paid per query after the free allowance, so `aeroapi_monthly_limit`
  (default 800) stops it; set it to match your plan. Requests are paced to stay under the free tier's 10 a minute.
- `"aviationstack_key"`: Aviationstack, used if FlightAware has no answer. The free plan is 100 requests a month, so it stops at
  `aviationstack_monthly_limit` (default 85) and `aviationstack_daily_limit` (default 3).
Usage counters live in `cache.json`. Nearest planes are looked up first.

## Own receiver (optional, no internet feed needed)
Install readsb or dump1090-fa with an RTL-SDR dongle and add its
`http://localhost:8080/data/aircraft.json`-style URL as the first entry in `sources`
(use a different port for the backend via `port` if they clash).
