# Flight Display

An always-on screen that shows the aircraft flying over your house: callsign, airline, route, aircraft type, altitude, speed and a photo, next to a live radar with trails.
It runs on a single Raspberry Pi per screen. Python standard library only, no pip installs.

![Live view](docs/screenshots/live.jpg)
*Live view: flight card on the left, radar with weather overlay in the middle, altitude column on the right.*

## Quick start
- **Install on a Pi:** see **[INSTALL.md](INSTALL.md)** (Raspberry Pi, ROCK64 and other Linux boards, plus automatic nightly updates).
- **Try it on a PC:** `python server.py`, then open http://localhost:8080
- **Configure:** copy `config.example.json` to `config.json` and edit it, or use the setup page at `http://<device-ip>:8080/setup.html` (it asks for the PIN shown on the display). The setup page has a satellite map: search an address, paste coordinates or a Google Maps link, then drag the map so the ring sits on the house. The map tiles load straight from Esri into the browser you use for setup. The same page has a **Reset** button that clears the achievements, rare finds, records, stats and flight log for the current location (map trails and busy lanes are kept).
  - `address` (geocoded once and cached) **or** `lat` / `lon`
  - `radius_nm`: how far out to look. 15-30 is good for a city.
  - `units`: `imperial` or `metric`
  - `timezone`: `"auto"` (default: found from the location) or a zone name such as `"America/Chicago"`. The clock, "flights today" and the date on the stats pages all use it, whatever the Pi's own clock is set to.

## The radar
![Radar close-up](docs/screenshots/radar.jpg)

- Planes are coloured by direction (approaching, moving away, on the ground), with callsign, type, altitude and a trail of where they have been.
- Nearby airports are marked with their distance, and jet, Victor and Q airways are drawn underneath.
- A live **weather radar** layer shows rain and snow moving through (`show_rain`).
- The dark map comes from Esri and map tiles are cached on the Pi after the first view.
- The column on the right plots every plane by altitude. Click a dot to put that plane on the flight card.

## Burn-in protection
![Mirrored layout](docs/screenshots/flipped.jpg)

A screen that shows the same thing all day can burn in. Every `flip_minutes` (default 30) the display fades out, mirrors the whole layout left to right, and fades back in. The card and radar swap sides, as above. Press `F` to flip by hand, or set `flip_minutes` to 0 to turn it off.

## Pages
The display rotates through these automatically. Press `R` to step through them by hand, or `H` to halt on the current screen (and again to resume). To stop cycling altogether, turn off **Cycle screens** on the setup page.

| | |
|---|---|
| ![Top routes](docs/screenshots/routes.jpg) **Top routes**: the most common airport pairs, with each pair's real logged track on the map. | ![Busiest lanes](docs/screenshots/lanes.jpg) **Busiest lanes**: where traffic really flies, matched to airways (jet, Victor and Q routes). |
| ![Sky stats](docs/screenshots/stats.jpg) **Sky stats**: unique aircraft, types, airlines, records and weather. | ![By airline](docs/screenshots/airlines.jpg) **By airline**: visits, share, fleet and last seen. |
| ![Achievements](docs/screenshots/achievements.jpg) **Achievements**: tiered badges and rare finds. | |

## Features
- **Live card and radar.** The card follows the most interesting plane. Click or tap any plane on the radar, or any dot in the altitude column, to hold it for 30 seconds (`Esc` or `Space` returns to auto).
- **Flight phase.** "Departing DCA", "Arriving BNA · 1,500 fpm" or "On final to LAS", with a progress bar along the route and the time to go.
- **Highlights.** Emergency squawks (7700 / 7600 / 7500), military, flagged "interesting", special aircraft (747, A380, Antonov, Beluga, C-5, B-52 and more), new type for you, rare here and regular visitors get a chip on the card and a ★ on the radar. Rare and new-type tags switch on once 150 different aircraft are logged. Setting: `show_highlights`.
- **Time on radar.** The flight list shows how long each plane has been around, warming from grey to yellow (30 min), orange (1 h) and red (2 h), which makes loopers and survey flights stand out.
- **History and trails.** Every airborne position is logged to a local sqlite file, so trails survive reloads and restarts. Each location keeps its own history; change the home location and the display switches to that place's history. `history_days` (default 14) sets how long raw positions are kept. Lane counts and the flight log are kept far longer.
- **Stats and achievements.** A permanent "spotted" table (one row per aircraft ever seen) feeds the stats, achievements and rare-finds pages. The stats window is a setup option (`stats_window_days`). Settings: `show_stats`, `show_weather`.
- **Status page.** `http://<device-ip>:8080/status` (JSON at `/api/status`) shows feed health, display polling, database size, CPU temperature, memory, disk, API budgets and the update log, with problems listed first. It contains no keys or PINs.

Routes page timing: `routes_every_s` (default 90) and `routes_dwell_s` (default 20); turn it off with `show_routes`. The live view stays up while a plane is overhead or you are browsing with the arrow keys.

## Data sources (all free, non-commercial)
- **Positions:** [adsb.fi](https://adsb.fi), with adsb.lol as the fallback (see `sources`). A feed that refuses or rate-limits is paused before it is tried again. adsb.lol allows 500 requests a day without a key (set `adsblol_key` for more). adsb.lol data is licensed under the [ODbL 1.0](https://opendatacommons.org/licenses/odbl/1-0/) and the display credits it on screen.
- **Route, airline, aircraft type, photo:** adsb.lol route database and adsbdb.com, cached in `cache.json` and `photos/`.
- **Weather:** open-meteo.com (no key). Only your location, rounded to about 1 km, is sent.
- **Map and radar tiles:** Esri World Dark Gray basemap and Iowa Mesonet weather radar, fetched on demand and cached.

## Route accuracy
Airlines reuse flight numbers, so every candidate route is checked against the plane's live position and heading, and the first leg that fits is shown. Flights where nothing fits (Southwest is the usual case) show "Route not found". For those you can add an optional live schedule source. Both are metered, answers are cached for 6 hours, and the plane's position is still used to pick the right leg:
- `aeroapi_key`: FlightAware AeroAPI, tried first. `aeroapi_monthly_limit` (default 800) stops it, so set it to match your plan.
- `aviationstack_key`: used if FlightAware has no answer. The free plan is 100 requests a month; it stops at `aviationstack_monthly_limit` (default 85) and `aviationstack_daily_limit` (default 3).

## Own receiver (optional, no internet feed needed)
Install readsb or dump1090-fa with an RTL-SDR dongle and add its `http://localhost:8080/data/aircraft.json`-style URL as the first entry in `sources`. Use a different `port` for this backend if they clash.

## Files that stay on the device
`config.json`, `cache.json`, `history-*.db`, `stats-*.json`, `photos/`, `tiles/` and `logos/` are git-ignored, so nightly updates never overwrite them.
