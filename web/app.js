"use strict";
const $ = id => document.getElementById(id);
const cvs = $("radar"), ctx = cvs.getContext("2d");
const acv = $("alt"), actx = acv.getContext("2d");
let cfgVer = null, cfg = null, planes = [], fetchedAt = 0, err = null, src = "";
// HTML-escape anything that came from outside (callsigns are broadcast by the aircraft itself) before it goes into innerHTML
const esc = s => String(s).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const trails = {};                  // hex -> [{lat,lon,t}]; refilled from the server's history log after a reload
const histAt = {};                  // hex -> when its full server-side history was fetched
let lastTs = null, skewMs = 0, needSeed = true;
let lanes = null, laneAt = 0, laneCv = null, laneKey = "";
const TRAIL_MS = 10*60000;          // trail kept for ordinary planes (the featured plane keeps its whole visit)
const GAP_MS = 150000;              // a longer silence in a trail means the plane left the radar: break the line
const OFF_TAU = 1500;               // ms over which a position correction is eased out
const C_LANE = "#ff9f43";
let featHex = null, featSince = 0, manualUntil = 0;
const MANUAL_MS = 30000;            // after a manual pick, hold it this long before auto-rotation resumes
const DWELL = 12000;                // ms each plane stays featured
let airports = [], airTimer = null;
// ---- view rotation: live radar <-> top-routes page ----
let view = "live", viewSince = Date.now(), routes = null, routesAt = 0, routesBusy = false;
let airways = null, airwaysAt = 0;                  // FAA J / V / Q airways around home, drawn dashed on the live radar
let corr = null, corrAt = 0, corrBusy = false;       // busiest-lanes page: flights grouped by position + bearing
const C_ROUTE = ["#ff9f43","#4cc9f0","#7ee081","#ff7eb6","#b388ff","#ffd166","#5eead4","#f87171","#a3e635","#60a5fa","#f472b6","#fb923c"];
// ---- highlights: interesting-aircraft tags from the server ----
const TAGC = {emerg:"#ff5d5d", special:"#ffcf5a", int:"#b388ff", newtype:"#5eead4", rare:"#ff9f43", mil:"#7ee081"};
const TAGW = {emerg:100, special:60, int:50, newtype:45, rare:40, mil:20};          // how much each tag deserves the spotlight
const EMERG_TXT = {"7700":"Emergency", "7600":"Radio failure", "7500":"Hijack"};
const tagKey = t => t.split(":")[0];
const hlOn = () => !cfg || cfg.show_highlights !== false;
const hlScore = p => hlOn() ? Math.max(0, ...(p.tags||[]).map(t => TAGW[tagKey(t)] || 0)) : 0;
const hlColor = p => { let b = null, w = 0; for (const t of (p.tags||[])) { const k = tagKey(t); if ((TAGW[k]||0) > w) { w = TAGW[k]; b = k; } } return TAGC[b] || "#ffcf5a"; };
const hasTag = (p, k) => hlOn() && (p.tags||[]).some(t => tagKey(t) === k);
const announced = new Set();                 // notable planes already put in the spotlight once
function tagChips(f) {
  if (!hlOn()) return "";
  return (f.tags||[]).map(t => {
    const [k, v] = t.split(":");
    const c = k === "emerg" ? ["emerg", "⚠ Squawk "+v+" · "+(EMERG_TXT[v]||"")] : k === "mil" ? ["mil", "Military"] :
      k === "int" ? ["int", "Interesting"] : k === "special" ? ["special", "★ Special aircraft"] :
      k === "newtype" ? ["newtype", "★ New type for you"] : k === "rare" ? ["rare", "Rare here"] :
      k === "regular" ? ["reg", "Regular · "+v+" visits"] : null;
    return c ? '<span class="chip '+c[0]+'">'+esc(c[1])+'</span>' : "";
  }).join("");
}

// ---- trip: phase, progress and time to go, from the route and the plane's own position ----
const rad = x => x*Math.PI/180;
function gcNm(a, b, c, d) {
  const dl = rad(c-a), dn = rad(d-b), h = Math.sin(dl/2)**2 + Math.cos(rad(a))*Math.cos(rad(c))*Math.sin(dn/2)**2;
  return 2*3440.065*Math.asin(Math.min(1, Math.sqrt(h)));
}
function tripInfo(f) {
  const r = f.route;
  if (!(r && r.origin && r.destination && r.origin.lat != null && r.destination.lat != null)) return null;
  const dO = gcNm(f.lat, f.lon, r.origin.lat, r.origin.lon), dD = gcNm(f.lat, f.lon, r.destination.lat, r.destination.lon);
  const climbing = f.vrate > 300 && dO < 40;                                   // ground speed is still low: the estimate would be far too long
  const eta = f.gs_kt > 120 && !climbing ? dD / f.gs_kt * 60 : null;          // minutes
  return {dO, dD, pct: Math.max(0, Math.min(1, dO / Math.max(1, dO + dD))), eta};
}
const stayOf = p => p.since ? Math.max(0, (Date.now() - skewMs)/1000 - p.since) : null;       // seconds on the radar this visit
const fmtStay = s => s == null ? "—" : s < 60 ? "<1m" : s < 3600 ? Math.floor(s/60)+"m" : Math.floor(s/3600)+"h "+String(Math.floor(s%3600/60)).padStart(2, "0")+"m";
const stayCls = s => s == null ? "" : s >= 7200 ? " l3" : s >= 3600 ? " l2" : s >= 1800 ? " l1" : "";
const fmtDur = m => m < 1 ? "<1 min" : m < 60 ? Math.round(m)+" min" : Math.floor(m/60)+"h "+String(Math.round(m%60)).padStart(2, "0")+"m";
const fmtVr = v => imperial() ? Math.abs(Math.round(v/50)*50).toLocaleString()+" fpm" : Math.abs(v*0.00508).toFixed(1)+" m/s";
// "overhead" means flying over the display's spot. Near an airport (the display is at or beside one) low traffic within a
// couple of miles is just arriving / departing, so it isn't overhead and shouldn't pin the screen.
const overhead = p => !p.ground && p.dist_nm < 2.5 && !p.ap_near;
function phaseText(f, trip) {
  if (overhead(f)) return "Overhead now";
  if (f.dist_nm < 2.5 && f.ap_near) {
    const code = f.ap_near;
    if (f.vrate < -200) return "On final to "+code;
    if (f.vrate > 200) return "Departing "+code;
  }
  let s = f.vrate > 300 ? "Climbing" : f.vrate < -300 ? "Descending" : "Cruising";
  if (trip) {
    const o = f.route.origin, d = f.route.destination, code = a => a.iata || a.icao || "";
    if (f.vrate > 300 && trip.dO < 50 && (f.alt_ft||0) < 28000) s = "Departing "+code(o);
    else if (f.vrate < -300 && trip.dD < 90) s = ((f.alt_ft||0) < 4000 && trip.dD < 15) ? "On final to "+code(d) : "Arriving "+code(d);
  }
  return s + (Math.abs(f.vrate||0) >= 300 ? " · "+fmtVr(f.vrate) : "");
}

// ---- sky stats / achievements ----
let stats = null, statsAt = 0, statsBusy = false;
let radarHits = [], altHits = [];           // clickable plane positions (CSS px on their canvas), refreshed every frame
// Times are shown in the display's own time zone (cfg.timezone, set from the location or in setup), not the Pi's or browser's.
let _tzOk = null;
const tzOpt = () => {
  const z = cfg && cfg.timezone;
  if (!z) return {};
  if (!_tzOk || _tzOk.z !== z) { let ok = true; try { new Intl.DateTimeFormat([], {timeZone: z}); } catch (e) { ok = false; } _tzOk = {z, ok}; }
  return _tzOk.ok ? {timeZone: z} : {};
};
const fdate = (ts, o) => new Date(ts*1000).toLocaleDateString([], {month:"short", day:"numeric", year:"numeric", ...(o || tzOpt())});
const fmtFt = ft => imperial() ? Math.round(ft).toLocaleString()+" ft" : Math.round(ft*0.3048).toLocaleString()+" m";
const TIERC = ["#3a4a56", "#c2793a", "#b9c3cc", "#ffcf5a", "#7fe0d0", "#b388ff"];
const tierColor = t => TIERC[Math.min(TIERC.length-1, Math.ceil(t/2))];
async function loadStats() {
  if (statsBusy) return;
  statsBusy = true;
  try {
    const j = await (await fetch("/api/stats",{cache:"no-store"})).json();
    stats = j.ready ? j : null; statsAt = Date.now();
    if (stats) { renderStatsPage(); renderAirlPage(); renderAchvPage(); }
  } catch(e) { statsAt = Date.now() - 45000; }
  statsBusy = false;
}
const unitVal = (a, v) => v == null ? "—" : a.unit === "ft" ? fmtFt(v) : a.unit === "s" ? fmtDur(v/60) : a.unit === "nm" ? fmtDist(v) : Math.round(v).toLocaleString();
function renderStatsPage() {
  if (!stats) return;
  const t = stats.totals, wx = stats.weather, tt = stats.top_types[0], ta = stats.top_airlines[0], fq = stats.frequent[0], R = stats.records;
  $("ss_sub").textContent = winText()+(wx ? "  ·  "+wxText(wx) : "");
  const tile = (l, v, s) => '<div class="tile"><label>'+l+'</label><b>'+v+'</b>'+(s ? '<small>'+s+'</small>' : '')+'</div>';
  const kv = (k, v, n) => '<div class="kv"><span class="k">'+k+'</span><span class="v">'+v+'</span><span class="n">'+(n||"")+'</span></div>';
  const rec = (r, fmt) => r ? fmt(r.value)+'<small>'+esc(r.label)+(r.type ? " · "+esc(r.type) : "")+' · '+fdate(r.ts)+'</small>' : "—";
  let h = '<div class="tiles">'+tile("Unique aircraft", t.aircraft.toLocaleString(), t.new && t.new < t.aircraft ? "+"+t.new.toLocaleString()+" new "+(stats.window_days ? "in this period" : "today") : "")
    + tile("Aircraft types", t.types.toLocaleString()) + tile("Airlines", t.airlines.toLocaleString()) + tile("Flights today", t.today.toLocaleString(), t.mil ? t.mil.toLocaleString()+" military seen" : "")+'</div>';
  h += '<div class="sec">Most common</div>';
  h += kv("Aircraft", tt ? esc(tt.desc || tt.type)+(tt.desc ? '<small>'+esc(tt.type)+'</small>' : '') : "—", tt ? tt.pct+"% · "+tt.n.toLocaleString()+" visits" : "");
  h += kv("Airline", ta ? esc(ta.name || ta.code) : "—", ta ? ta.pct+"% · "+ta.n.toLocaleString()+" visits" : "");
  h += kv("Frequent flier", fq ? esc(fq.reg || fq.hex.toUpperCase())+'<small>'+esc(fq.desc || fq.type || "")+'</small>' : "—", fq ? fq.n+" visits · last "+fdate(fq.last) : "");
  h += '<div class="sec">Records</div>';
  h += kv("Highest", rec(R.alt, fmtFt));
  h += kv("Closest", rec(R.near, fmtDist));
  if (R.speed) h += kv("Fastest", rec(R.speed, fmtSpd));
  if (R.stay) h += kv("Longest stay", rec(R.stay, v => fmtDur(v/60)));
  h += kv("Busiest day", stats.busiest_day ? stats.busiest_day.n.toLocaleString()+' flights<small>'+fdate(new Date(stats.busiest_day.date+"T12:00:00Z").getTime()/1000, {timeZone:"UTC"})+'</small>' : "—");
  h += kv("Busiest hour", stats.busiest_hour ? new Date(2000,0,1,stats.busiest_hour.hour).toLocaleTimeString([], {hour:"numeric"})+'<small>'+stats.busiest_hour.n.toLocaleString()+' flights</small>' : "—");
  if ($("ss_body").dataset.h !== h) { $("ss_body").innerHTML = h; $("ss_body").dataset.h = h; }
}
function renderAchvPage() {
  if (!stats) return;
  const A = stats.achievements;
  $("ac_sub").textContent = stats.unlocked+" of "+A.length+" unlocked  ·  all time"+(stats.warm ? "" : "  ·  rare-aircraft tracking starts after 150 aircraft");
  let h = '<div class="agrid">' + A.map(a => {
    const nx = a.next != null ? "next: "+unitVal(a, a.next) : "max tier";
    return '<div class="ach'+(a.tier ? "" : " lock")+'"><div class="tier" style="background:'+tierColor(a.tier)+'">'+(a.roman || "–")+'</div>'
      + '<div class="nm">'+esc(a.name)+'</div><div class="ds">'+esc(a.blurb)+' · '+unitVal(a, a.value)+' · '+nx+'</div>'
      + '<div class="pb"><i style="width:'+Math.round(a.progress*100)+'%;background:'+tierColor(Math.max(1, a.tier))+'"></i></div></div>';
  }).join("") + '</div>';
  h += '<div class="sec">Rare finds · last spotted</div>';
  const WHY = {emergency:"emergency squawk", special:"special aircraft", interesting:"flagged as interesting", rare:"rare type here"};
  const rows = stats.rare.slice(0, 4);
  h += rows.length ? rows.map(r => '<div class="rf"><span class="id">'+esc(r.reg || r.hex.toUpperCase())+'<small>'+esc(r.desc || r.type || "")+(r.desc && r.type && r.desc !== r.type ? " ("+esc(r.type)+")" : "")+'</small></span>'
      + '<span class="dt">'+(r.n > 1 ? "last spotted "+fdate(r.last)+" · ×"+r.n : "found "+fdate(r.last))+'</span>'
      + '<span class="why">'+(WHY[r.why] || r.why)+(r.why === "rare" ? " · seen "+r.type_n+(r.type_n === 1 ? " time" : " times")+" in total" : "")+'</span></div>').join("")
    : '<div class="kv"><span class="k">Nothing rare yet — they will show up here.</span></div>';
  if ($("ac_body").dataset.h !== h) { $("ac_body").innerHTML = h; $("ac_body").dataset.h = h; }
}
const winLabel = d => d === 1 ? "last 24 hours" : "last "+d+" days";
const winText = () => stats.window_days ? winLabel(stats.window_days) : "since "+fdate(stats.since);
function renderAirlPage() {
  if (!stats) return;
  const rs = stats.airlines, mx = Math.max(1, ...rs.map(r => r.n));
  $("al_sub").textContent = winText()+"  ·  "+stats.totals.airlines.toLocaleString()+" airlines & operators";
  const h = rs.map((r,i) => '<div class="rr"><i style="background:'+C_ROUTE[i%C_ROUTE.length]+'"></i>'
    + '<div class="code">'+esc(r.name || r.code)+(r.name ? '<em>'+esc(r.code)+'</em>' : '')+'</div>'
    + '<div class="cnt">'+r.n.toLocaleString()+'<small>VISITS · '+r.pct+'%</small></div>'
    + '<div class="city">'+r.aircraft.toLocaleString()+' aircraft · '+r.types+(r.types === 1 ? ' type' : ' types')
    + (r.top_type ? ' · mostly '+esc(r.top_desc || r.top_type) : '')+' · last '+fdate(r.last)+'</div>'
    + '<div class="bar" style="width:'+Math.round(r.n/mx*100)+'%;background:'+C_ROUTE[i%C_ROUTE.length]+'"></div></div>').join("");
  const out = h || '<div class="kv"><span class="k">No airline traffic in this period yet.</span></div>';
  if ($("al_list").dataset.h !== out) { $("al_list").innerHTML = out; $("al_list").dataset.h = out; }
}
const compassShort = b => ["N","NE","E","SE","S","SW","W","NW"][Math.round(b/45)%8];
function wxText(w) { return w.temp+"°"+w.unit+(w.text ? " · "+w.text : "")+(w.wind ? " · wind "+w.wind+" "+w.wind_unit+(w.wdir != null ? " "+compassShort(w.wdir) : "") : ""); }
function idleFact() {
  if (!stats || cfg.show_stats === false) return "";
  const f = [], t = stats.totals;
  if (stats.weather) f.push(wxText(stats.weather));
  f.push(t.today.toLocaleString()+" flights today"+(t.new && !stats.window_days ? " · "+t.new.toLocaleString()+" aircraft new to you" : ""));
  const tt = stats.top_types[0]; if (tt) f.push("Most common here: "+(tt.desc || tt.type)+" ("+tt.pct+"%)");
  f.push(t.aircraft.toLocaleString()+" unique aircraft spotted "+(stats.window_days ? "in the "+winLabel(stats.window_days) : "since "+fdate(stats.since)));
  const r = stats.rare[0]; if (r) f.push("Latest rare find: "+(r.reg || r.hex.toUpperCase())+(r.desc ? " · "+r.desc : "")+" · "+fdate(r.last));
  return f[Math.floor(Date.now()/8000) % f.length];
}

// achievement toasts
const shownToasts = new Set(), toastQ = []; let toastBusy = false;
function queueToasts(list) {
  for (const t of list || []) { const k = t.id+":"+t.tier; if (!shownToasts.has(k)) { shownToasts.add(k); toastQ.push(t); } }
  if (!toastBusy) nextToast();
}
// Chime synthesised with WebAudio (no sound files). The Pi kiosk launches Chromium with autoplay allowed; a browser tab
// only lets a page make sound after the viewer has clicked / tapped / pressed a key once, so we unlock on the first one.
let audioCtx = null;
function audio() {
  if (!audioCtx) { try { audioCtx = new (window.AudioContext || window.webkitAudioContext)(); } catch(e) {} }
  return audioCtx;
}
for (const ev of ["pointerdown", "keydown", "touchstart"]) addEventListener(ev, () => { const a = audio(); if (a && a.state === "suspended") a.resume(); }, {passive: true});
function chime(tier) {
  const a = audio(); if (!a || a.state !== "running") return;
  const notes = [523.25, 659.25, 783.99].concat(tier >= 3 ? [1046.5] : []).concat(tier >= 5 ? [1318.5] : []);   // C E G (+ C, E) - more notes for higher tiers
  const t0 = a.currentTime + 0.02;
  notes.forEach((f, i) => {
    const o = a.createOscillator(), g = a.createGain(), t = t0 + i*0.13;
    o.type = "triangle"; o.frequency.value = f;
    g.gain.setValueAtTime(0.0001, t); g.gain.exponentialRampToValueAtTime(0.22, t+0.02); g.gain.exponentialRampToValueAtTime(0.0001, t+(i === notes.length-1 ? 1.1 : 0.45));
    o.connect(g); g.connect(a.destination); o.start(t); o.stop(t+1.2);
  });
}
function nextToast() {
  const t = toastQ.shift(), el = $("toast");
  if (!t) { toastBusy = false; el.hidden = true; return; }
  toastBusy = true;
  const snd = !cfg || cfg.achievement_sound !== false;
  if (snd) chime(t.tier || 1);
  const a = {unit: t.unit};
  el.innerHTML = '<b>🏆</b><div><small>Achievement unlocked</small><b>'+esc(t.name)+' '+esc(t.roman)+'</b> <span>· '+esc(t.blurb)+': '+unitVal(a, t.thr)+'</span>'
    + (snd && audioCtx && audioCtx.state !== "running" ? '<br><span class="seen">🔇 click anywhere on the page to turn on sound</span>' : (snd && !audioCtx ? '<br><span class="seen">🔇 click anywhere on the page to turn on sound</span>' : ""))+'</div>';
  el.hidden = false;
  setTimeout(nextToast, 8000);
}

async function loadAirports() {
  clearTimeout(airTimer);
  if (!cfg || cfg.show_airports === false) { airports = []; return; }
  try {
    const j = await (await fetch("/api/airports")).json();
    airports = j.airports || [];
    if (!j.ready) airTimer = setTimeout(loadAirports, 5000);    // list is still downloading on first run
  } catch(e) { airTimer = setTimeout(loadAirports, 5000); }
}
let wxNow = null;
function applyFlags() {
  $("counter").hidden = $("active").hidden = cfg.show_counter === false;
  loadAirports();
  document.body.classList.toggle("notable", cfg.show_table === false);
}
const imperial = () => !cfg || cfg.units === "imperial";
const NM_PER_DEG = 60;

$("logo").onerror = () => { $("logo").removeAttribute("src"); };
const compass = b => ["N","NNE","NE","ENE","E","ESE","SE","SSE","S","SSW","SW","WSW","W","WNW","NW","NNW"][Math.round(b/22.5)%16];
const fmtDist = nm => imperial() ? (nm*1.15078).toFixed(1)+" mi" : (nm*1.852).toFixed(1)+" km";
const fmtSpd = kt => kt==null ? "—" : imperial() ? Math.round(kt*1.15078)+" mph" : Math.round(kt*1.852)+" km/h";
const fmtAlt = p => p.ground ? "On ground" : p.alt_ft==null ? "—" : imperial() ? p.alt_ft.toLocaleString()+" ft" : Math.round(p.alt_ft*0.3048).toLocaleString()+" m";
const vArrow = v => v==null ? "" : v>300 ? " ▲" : v<-300 ? " ▼" : "";

// Dead-reckon a plane forward from its last reported fix so motion is smooth between polls.
function livePos(p, now) {
  if (p.ground || !p.gs_kt || p.track==null) return {lat:p.lat, lon:p.lon};
  const dt = Math.min(30, (now - fetchedAt)/1000) + (p.seen_pos||0);
  const d = p.gs_kt/3600*dt/NM_PER_DEG, r = p.track*Math.PI/180;
  return {lat:p.lat + d*Math.cos(r), lon:p.lon + d*Math.sin(r)/Math.cos(p.lat*Math.PI/180)};
}

// Position to draw: dead-reckoned, plus the leftover of the last correction so a fresh fix eases in instead of jumping.
function shownPos(p, now) {
  const b = livePos(p, now);
  if (p._off) {
    const k = Math.exp(-(now - p._offT)/OFF_TAU);
    if (k > .01) return {lat:b.lat + p._off.lat*k, lon:b.lon + p._off.lon*k};
  }
  return b;
}

function mergeHist(hex, pts) {
  const h = pts.map(q => ({t:q[0]*1000 + skewMs, lat:q[1], lon:q[2], alt:q[3]}));
  const lastH = h.length ? h[h.length-1].t : -Infinity;
  trails[hex] = h.concat((trails[hex]||[]).filter(q => q.t > lastH + 1000));
}
async function seedTrails() {
  try {
    const j = await (await fetch("/api/trails?minutes=10",{cache:"no-store"})).json();
    for (const h in j.trails||{}) mergeHist(h, j.trails[h]);
  } catch(e) {}
}
function ensureHist(hex) {           // featured plane: pull its whole logged visit
  if (histAt[hex]) return;
  histAt[hex] = Date.now();
  fetch("/api/trail?hex="+hex,{cache:"no-store"}).then(r => r.json()).then(j => { if (j.pts && j.pts.length) mergeHist(hex, j.pts); })
    .catch(() => { delete histAt[hex]; });
}
async function loadAirways() {
  airwaysAt = Date.now();
  try { airways = (await (await fetch("/api/airways",{cache:"no-store"})).json()).airways || null; }
  catch(e) { airwaysAt = Date.now() - 240000; }
}
async function loadLanes() {
  laneAt = Date.now();
  try {
    const j = await (await fetch("/api/lanes",{cache:"no-store"})).json();
    lanes = j.ready && j.cells.length ? j : null;
  } catch(e) { laneAt = Date.now() - 240000; }      // retry in a minute
}

async function poll() {
  try {
    if (!cfg) { cfg = await (await fetch("/api/config")).json(); applyFlags(); }
    const j = await (await fetch("/api/state",{cache:"no-store"})).json();
    if (cfgVer !== null && j.cfg_ver !== cfgVer) {
      cfg = await (await fetch("/api/config")).json(); applyFlags();
      for (const h in trails) delete trails[h];
      for (const h in histAt) delete histAt[h];
      lastTs = null; needSeed = true; lanes = null; laneAt = 0; airways = null; airwaysAt = 0; routes = null; routesAt = 0; corr = null; corrAt = 0; stats = null; statsAt = 0;
    }
    cfgVer = j.cfg_ver;
    $("cnt_n").textContent = (j.flights_today ?? 0).toLocaleString();
    wxNow = j.weather || null;
    if (j.toasts && j.toasts.length) queueToasts(j.toasts);
    const now = Date.now();
    skewMs = now - j.server_now*1000;
    // The server only refreshes its data every few seconds but we ask more often. Positions are aged from the
    // moment the server received them, and a repeat of data we already have must not restart the extrapolation
    // clock - that reset is what made planes snap backwards.
    const fresh = j.ts !== lastTs;
    const old = new Map(planes.map(p => [p.hex, p]));
    const prev = new Map();
    if (fresh) for (const [h,p] of old) prev.set(h, shownPos(p, now));
    planes = j.planes; err = j.error; src = j.source||"";
    if (fresh) { lastTs = j.ts; fetchedAt = now - Math.max(0, j.server_now - j.ts)*1000; }
    const kLon = Math.cos((cfg.home.lat)*Math.PI/180);
    for (const p of planes) {
      const o = old.get(p.hex);
      if (fresh) {
        const pv = prev.get(p.hex);
        if (pv) {
          const n = livePos(p, now), dl = pv.lat - n.lat, dn = pv.lon - n.lon;
          if (Math.hypot(dl*60, dn*60*kLon) < 1.5) { p._off = {lat:dl, lon:dn}; p._offT = now; }   // else: a real jump, don't ease
        }
      } else if (o && o._off) { p._off = o._off; p._offT = o._offT; }
      const t = trails[p.hex] = trails[p.hex] || [];
      const last = t[t.length-1];
      if (!last || last.lat!==p.lat || last.lon!==p.lon) t.push({lat:p.lat,lon:p.lon,t:now,alt:p.alt_ft});
      if (p.hex === featHex) { if (t.length > 4000) t.splice(0, t.length-4000); }
      else {
        const cut = t[t.length-1].t - TRAIL_MS; let k = 0;
        while (k < t.length-1 && t[k].t < cut) k++;
        if (k) { t.splice(0, k); delete histAt[p.hex]; }
      }
    }
    const alive = new Set(planes.map(p=>p.hex));
    for (const h in trails) if (!alive.has(h)) { delete trails[h]; delete histAt[h]; }
    for (const h of announced) if (!alive.has(h)) announced.delete(h);
    if (needSeed) { needSeed = false; seedTrails(); }
    if (cfg.show_lanes !== false && now - laneAt > 300000) loadLanes();
    if (cfg.show_stats !== false && now - statsAt > 60000) loadStats();
    if (rainOn() && now - rainAt > 30000) loadRain();
    if (cfg.show_airways !== false && !(airways && airways.length) && now - airwaysAt > 300000) loadAirways();
  } catch(e) { err = String(e); }
  setTimeout(poll, 1500);
}

// airborne planes in the configured list order (server sends nearest-first)
function airList() {
  const l = planes.filter(p => !p.ground);
  if (cfg && cfg.table_sort === "altitude") l.sort((a,b) => (b.alt_ft ?? -1) - (a.alt_ft ?? -1) || a.dist_nm - b.dist_nm);
  return l;
}
let lastPickAt = 0;
function pickFeatured(now) {
  const dt = lastPickAt ? now - lastPickAt : 0; lastPickAt = now;
  if (view !== "live" || viewTarget !== "live") featSince += dt;          // the card isn't on screen: freeze its dwell timer so the "next flight" doesn't change behind a page
  const air = airList();
  const list = air.length ? air : [];
  if (!list.length) { featHex = null; return null; }
  if (manualUntil > now) {                              // user is browsing: keep their pick
    const m = list.find(p => p.hex === featHex);
    if (m) return m;
    manualUntil = 0;                                    // their plane left; go back to auto
  }
  const emg = list.find(p => hasTag(p, "emerg"));        // an emergency squawk pins the card
  if (emg) { if (featHex !== emg.hex) featSince = now; featHex = emg.hex; return emg; }
  const close = list.find(overhead);       // something overhead wins
  if (close) { featHex = close.hex; featSince = now; return close; }
  const fresh = list.find(p => hlScore(p) >= 40 && !announced.has(p.hex));      // a notable plane gets the spotlight when it first shows up
  if (fresh) { announced.add(fresh.hex); featHex = fresh.hex; featSince = now; return fresh; }
  let cur = list.find(p => p.hex === featHex);
  if (!cur || now - featSince > (cur && hlScore(cur) >= 40 ? DWELL*1.8 : DWELL)) {
    const i = cur ? (list.indexOf(cur)+1) % list.length : 0;
    cur = list[i]; featHex = cur.hex; featSince = now;
  }
  return cur;
}

function renderCard(now) {
  const f = pickFeatured(now);
  if (f) ensureHist(f.hex);
  $("idle").hidden = !!f; $("plane").hidden = !f;
  $("timebox").style.display = f ? "" : "none";           // the big idle clock covers it when nothing is flying
  if (f) $("cb_time").textContent = new Date().toLocaleTimeString([], {hour:"numeric",minute:"2-digit", ...tzOpt()});
  $("wxbox").style.display = wxNow ? "" : "none";
  if (wxNow) {
    $("wx_temp").textContent = wxNow.temp+"°"+wxNow.unit;
    $("wx_txt").textContent = [wxNow.text, wxNow.wind ? "wind "+wxNow.wind+" "+wxNow.wind_unit+(wxNow.wdir != null ? " "+compassShort(wxNow.wdir) : "") : ""].filter(Boolean).join(" · ");
  }
  if (!f) {
    const d = new Date();
    $("clock").textContent = d.toLocaleTimeString([], {hour:"numeric",minute:"2-digit", ...tzOpt()});
    $("idlemsg").textContent = planes.length ? planes.length+" aircraft on the ground nearby"+(planes.length===1 && planes[0].near_ap ? " ("+planes[0].near_ap+")" : "") : "Sky is quiet";
    $("idlefact").textContent = idleFact();
    $("idlesub").innerHTML = cfg ? "Watching within "+fmtDist(cfg.radius_nm)+" of home<br>Setup from your phone: "+esc(cfg.setup_url)+(cfg.setup_pin_hint ? "<br>Setup PIN: "+esc(cfg.setup_pin_hint) : "")+(cfg.status_url ? "<br>Status: "+esc(cfg.status_url) : "") : "";
    return;
  }
  const r = f.route, a = f.aircraft, hasRt = !!(r && r.origin && r.destination);
  const trip = tripInfo(f);
  $("badge").textContent = phaseText(f, trip);
  $("badge").className = f.dist_nm < 2.5 ? "over" : "";
  const th = tagChips(f); if ($("tags").dataset.h !== th) { $("tags").innerHTML = th; $("tags").dataset.h = th; }
  $("prog").hidden = !trip;
  if (trip) {
    $("prog_fill").style.width = Math.round(trip.pct*100)+"%";
    $("prog_txt").textContent = Math.round(trip.pct*100)+"%"+(trip.eta != null ? " · "+fmtDur(trip.eta)+" to go" : "");
  }
  $("callsign").textContent = f.callsign || f.reg || f.hex.toUpperCase();
  $("airline").textContent = (r && r.airline) || (a && a.owner) || "";
  const lg = r && r.airline_iata ? "/logo/"+r.airline_iata+".png" : "";
  if ($("logo").dataset.src !== lg) { $("logo").dataset.src = lg; lg ? $("logo").src = lg : $("logo").removeAttribute("src"); }
  $("route").classList.toggle("noroute", !hasRt);
  $("o_code").textContent = hasRt ? (r.origin.iata || r.origin.icao || "—") : "—";
  $("d_code").textContent = hasRt ? (r.destination.iata || r.destination.icao || "—") : "—";
  $("o_city").textContent = hasRt ? (r.origin.city || "") : "";
  $("d_city").textContent = hasRt ? (r.destination.city || "") : "";
  const sp = s => { const m = String(s).match(/^(\S+)\s(.*)$/); return m ? m[1]+"<small>"+m[2]+"</small>" : s; };
  $("s_alt").innerHTML = (f.ground ? "Ground" : sp(fmtAlt(f))) + vArrow(f.vrate);
  $("s_spd").innerHTML = sp(fmtSpd(f.gs_kt));
  $("s_dst").innerHTML = sp(fmtDist(f.dist_nm)) + "<small>"+compass(f.bearing)+"</small>";
  $("s_hdg").innerHTML = f.track==null ? "—" : Math.round(f.track)+"°<small>"+compass(f.track)+"</small>";
  const model = (a && a.type) || f.type_desc || f.type_code || "";
  const mfr = a && a.manufacturer ? a.manufacturer+" " : "";
  $("actext").innerHTML = "<strong>"+esc(model ? mfr+model : "Unknown aircraft")+"</strong>"+esc(f.reg||"")+(f.type_code?" · "+esc(f.type_code):"")
    + (stayOf(f) >= 120 ? '<br><span class="seen">On the radar for '+fmtStay(stayOf(f))+'</span>' : "")
    + (f.seen && hlOn() ? '<br><span class="seen">Seen '+f.seen.n+'× · last '+fdate(f.seen.prev)+'</span>' : "");
  const ph = a && a.photo ? "/photo?u=" + encodeURIComponent(a.photo) : "";      // served from the server's disk cache
  if ($("photo").getAttribute("src") !== ph) { ph ? $("photo").src = ph : $("photo").removeAttribute("src"); }
  $("photo").classList.toggle("generic", !!(a && a.generic));                     // same type, different airframe
  renderTable(f);
}

// ---- flight list table ----
let lastTbl = "";
function renderTable(f) {
  const wrap = $("tablewrap");
  if (cfg.show_table === false) return;
  const rows = airList();
  const alt = p => p.alt_ft==null ? "—" : imperial() ? p.alt_ft.toLocaleString()+" ft" : Math.round(p.alt_ft*0.3048).toLocaleString()+" m";
  let h = '<div class="tr h"><span></span><span>Flight</span><span>Route</span><span>Type</span><span class="num">Altitude</span><span class="num">Distance</span><span class="num" title="How long this plane has been on the radar">On radar</span></div>';
  for (const p of rows) {
    const ap = approaching(p), col = ap===false ? C_AWAY : C_APP;
    const r = p.route, iata = r && r.airline_iata;
    const rt = (r && r.origin && r.destination) ? (r.origin.iata||r.origin.icao||"?")+" → "+(r.destination.iata||r.destination.icao||"?") : "—";
    h += '<div class="tr'+(f && p.hex===f.hex?' f':'')+'" data-hex="'+esc(p.hex)+'"><i class="dot" style="background:'+col+'"></i>'
      + '<span class="fl">'+(iata?'<img src="/logo/'+encodeURIComponent(iata)+'.png" onerror="this.style.visibility=\'hidden\'">':'<img style="visibility:hidden">')
      + '<span>'+(hlScore(p) >= 40 ? '<b class="st" style="color:'+hlColor(p)+'">★</b>' : '')+esc(p.callsign||p.hex.toUpperCase())+'</span></span>'
      + '<span class="r">'+esc(rt)+'</span><span class="d">'+esc(p.type_code||"")+'</span>'
      + '<span class="num">'+alt(p)+(p.vrate>300?" ▲":p.vrate<-300?" ▼":"")+'</span><span class="num">'+fmtDist(p.dist_nm)+'</span>'
      + '<span class="num stay'+stayCls(stayOf(p))+'">'+fmtStay(stayOf(p))+'</span></div>';
  }
  if (h !== lastTbl) { $("tbl").innerHTML = h; lastTbl = h; }
  // paging: as many rows as fit per page; the page that holds the featured flight is the one shown,
  // so the list flips to the next page as the featured flight rotates past the bottom row.
  const tbl = $("tbl"), kids = tbl.children, n = rows.length;
  let pager = "";
  if (n) {
    for (const k of kids) k.style.display = "";        // measure at natural size
    const perPage = Math.max(1, Math.floor((tbl.clientHeight - kids[0].offsetHeight) / kids[1].offsetHeight));
    const pages = Math.ceil(n / perPage);
    const fi = f ? rows.findIndex(p => p.hex === f.hex) : -1;
    const page = Math.floor(Math.max(0, fi) / perPage);
    for (let i = 0; i < n; i++) kids[i+1].style.display = Math.floor(i / perPage) === page ? "" : "none";
    const a = page*perPage + 1, b = Math.min(n, (page+1)*perPage);
    let dots = "";
    if (pages > 1) dots = pages <= 10 ? Array.from({length:pages}, (_,i) => '<i class="'+(i===page?'on':'')+'"></i>').join("") : "page "+(page+1)+"/"+pages;
    pager = '<span>'+(pages > 1 ? a+"–"+b+" of "+n : n+(n===1?" flight":" flights"))+'</span><span class="pg">'+dots+'</span>';
  }
  if ($("pager").dataset.h !== pager) { $("pager").innerHTML = pager; $("pager").dataset.h = pager; }
}

function resize() {
  const dpr = Math.min(window.devicePixelRatio||1, 2);
  cvs.width = cvs.clientWidth*dpr; cvs.height = cvs.clientHeight*dpr;
  ctx.setTransform(dpr,0,0,dpr,0,0);
  acv.width = acv.clientWidth*dpr; acv.height = acv.clientHeight*dpr;
  actx.setTransform(dpr,0,0,dpr,0,0);
}
window.addEventListener("resize", resize);

// Top-down airliner silhouette, nose up, ~24 units long.
const JET = new Path2D("M0,-12 C1.3,-12 1.9,-9 1.9,-6 L1.9,-2 L11.5,3 L11.5,5.2 L1.9,3 L1.6,8 L4.8,10.6 L4.8,12.2 L0,10.9 L-4.8,12.2 L-4.8,10.6 L-1.6,8 L-1.9,3 L-11.5,5.2 L-11.5,3 L-1.9,-2 L-1.9,-6 C-1.9,-9 -1.3,-12 0,-12 Z");
const HELI = new Path2D("M-1.6,-7 L1.6,-7 L2,3 L.8,10 L2.8,10.8 L2.8,12 L-2.8,12 L-2.8,10.8 L-.8,10 L-2,3 Z M-11,-1 L11,-1 L11,0.6 L-11,0.6 Z");
// light single-engine plane (straight wing, propeller bar) and a swept-wing military jet
const PROP = new Path2D("M0,-10.4 C1,-10.4 1.4,-8.6 1.4,-7 L1.4,-3 L11,-3 L11,0 L1.4,0.5 L1.2,8 L5,8.5 L5,10.5 L1,10 L0,12 L-1,10 L-5,10.5 L-5,8.5 L-1.2,8 L-1.4,0.5 L-11,0 L-11,-3 L-1.4,-3 L-1.4,-7 C-1.4,-8.6 -1,-10.4 0,-10.4 Z M-3.6,-12 L3.6,-12 L3.6,-11 L-3.6,-11 Z");
const MIL = new Path2D("M0,-13 L1.5,-6 L10,4 L10,7 L2.2,5 L1.8,10 L4,12 L4,13 L0,12 L-4,13 L-4,12 L-1.8,10 L-2.2,5 L-10,7 L-10,4 L-1.5,-6 Z");
const C_APP = "#4cc9f0", C_AWAY = "#b388ff", C_GND = "#51606a", C_FEAT = "#ffcf5a";

// is the plane flying toward home? (velocity vector dotted with direction to home)
function approaching(p) {
  if (p.track == null) return p.vrate != null ? null : null;
  const diff = Math.abs(((p.track - ((p.bearing + 180) % 360)) + 540) % 360 - 180);
  return diff < 90;
}
// icon by kind of aircraft: helicopter, military / government, light private plane, or airliner / jet
function isMil(p) {
  if (p.dbflags & 1) return true;                                          // ADS-B database "military" flag
  const h = parseInt(p.hex, 16);
  return h >= 0xAE0000 && h <= 0xAFFFFF;                                   // US military hex block
}
function shapeFor(p) {
  if (p.category === "A7") return HELI;
  if (isMil(p)) return MIL;
  const c = p.category || "";
  if (c === "A1" || (!c && !/^[A-Z]{3}\d/.test(p.callsign||""))) return PROP;
  return JET;
}
function sizeFor(p) {
  const c = p.category || "";
  if (c === "A7") return 0.85;
  if (c === "A5") return 1.3;                 // heavy
  if (c === "A1" || c === "A2") return 0.7;   // light / small
  if (/^(B74|B77|B78|A33|A34|A35|A38|B76|MD11|C5M|C17)/.test(p.type_code||"")) return 1.25;
  return 1;
}

// ---- dark map background (tiles proxied + cached by the server) ----
const tileImgs = new Map();
function tileImg(z,x,y) {
  const k = z+"/"+x+"/"+y;
  let im = tileImgs.get(k);
  if (im && im._err && Date.now() - im._err > 6000) { tileImgs.delete(k); im = null; }       // retry tiles that failed to load
  if (!im) { im = new Image(); im.onerror = () => { im._err = Date.now(); }; im.src = "/tiles/"+k+".png"; tileImgs.set(k, im); if (tileImgs.size > 400) tileImgs.delete(tileImgs.keys().next().value); }
  return im;
}
const mercY = (lat,z) => { const r = lat*Math.PI/180; return (1 - Math.log(Math.tan(r)+1/Math.cos(r))/Math.PI)/2*2**z; };
const tileLat = (y,z) => Math.atan(Math.sinh(Math.PI*(1-2*y/2**z)))*180/Math.PI;
const tileLon = (x,z) => x/2**z*360-180;
// ---- rain layer: latest NEXRAD frame (Iowa Mesonet), proxied + cached by the server, drawn between the map and the planes ----
let rainValid = null, rainAt = 0, rainCv = null, rainKey = "", rainLoaded = -1;
const rainImgs = new Map();
const rainOn = () => cfg && cfg.show_rain !== false;
async function loadRain() {
  rainAt = Date.now();
  try { rainValid = (await (await fetch("/api/rain", {cache:"no-store"})).json()).valid || null; } catch(e) { rainValid = null; }
}
function rainImg(z,x,y) {
  const k = z+"/"+x+"/"+y+"@"+rainValid;                 // a new frame time = new URL, so the browser refetches
  let im = rainImgs.get(k);
  if (im && im._err && Date.now() - im._err > 6000) { rainImgs.delete(k); im = null; }   // a tile that failed to load is retried
  if (!im) {
    im = new Image(); im.onerror = () => { im._err = Date.now(); };
    im.src = "/rain/"+z+"/"+x+"/"+y+".png?v="+encodeURIComponent(rainValid); rainImgs.set(k, im);
    if (rainImgs.size > 120) rainImgs.delete(rainImgs.keys().next().value);
  }
  return im;
}
function drawRain(W,H,cx,cy,R,scale,toXY) {
  if (!rainOn() || !rainValid) return;
  const dpr = Math.min(window.devicePixelRatio||1, 2);
  const lat0 = cfg.home.lat, lon0 = cfg.home.lon, k = Math.cos(lat0*Math.PI/180)*NM_PER_DEG*scale;
  let z = Math.round(Math.log2(156543.03*Math.cos(lat0*Math.PI/180)/(1852/scale)));
  z = Math.max(3, Math.min(9, z));                         // radar is ~1 km resolution: no point asking for finer tiles
  const lonA = lon0 + (0-cx)/k, lonB = lon0 + (W-cx)/k, latA = lat0 - (0-cy)/(NM_PER_DEG*scale), latB = lat0 - (H-cy)/(NM_PER_DEG*scale);
  const x0 = Math.floor((lonA+180)/360*2**z), x1 = Math.floor((lonB+180)/360*2**z);
  const y0 = Math.floor(mercY(latA,z)), y1 = Math.floor(mercY(latB,z));
  if ((x1-x0+1)*(y1-y0+1) > 40) return;
  const tiles = [];
  for (let ty=y0; ty<=y1; ty++) for (let tx=x0; tx<=x1; tx++) tiles.push([tx,ty,rainImg(z,tx,ty)]);
  const loaded = tiles.filter(t => t[2].complete && t[2].naturalWidth).length;
  const key = [W,H,dpr,lat0,lon0,cfg.radius_nm,rainValid].join();
  if (!rainCv || key !== rainKey || loaded !== rainLoaded) {
    rainKey = key; rainLoaded = loaded;
    rainCv = document.createElement("canvas"); rainCv.width = W*dpr; rainCv.height = H*dpr;
    const m = rainCv.getContext("2d"); m.setTransform(dpr,0,0,dpr,0,0);
    for (const [tx,ty,im] of tiles) {
      if (!im.complete || !im.naturalWidth) continue;
      const a = toXY(tileLat(ty,z), tileLon(tx,z)), b = toXY(tileLat(ty+1,z), tileLon(tx+1,z));
      m.drawImage(im, a.x, a.y, b.x-a.x+0.6, b.y-a.y+0.6);
    }
  }
  if (!rainLoaded) return;                                 // feed down / nothing arrived: show no layer and no stamp
  ctx.globalAlpha = 0.42; ctx.drawImage(rainCv, 0, 0, W, H); ctx.globalAlpha = 1;
  const t = new Date(rainValid).toLocaleTimeString([], {hour:"numeric", minute:"2-digit", ...tzOpt()});
  ctx.font = "11px sans-serif"; ctx.textAlign = "left"; ctx.fillStyle = "rgba(160,180,195,.7)";
  // frames come about every 5 minutes: count down to the next one (we re-check every 30 s; "updating" once it is due)
  const left = Math.round((Date.parse(rainValid) + 300000 - (Date.now() - skewMs)) / 1000);
  const nxt = left > 0 ? "next in "+Math.floor(left/60)+":"+String(left%60).padStart(2,"0") : "updating…";
  ctx.fillText("Radar "+t+" · "+nxt, 8, H-22);   // above the status line at the bottom-left
}
let mapCv = null, mapKey = "", mapLoaded = -1;
function drawMap(W,H,cx,cy,R,scale,toXY) {
  const dpr = Math.min(window.devicePixelRatio||1, 2);
  const lat0 = cfg.home.lat, lon0 = cfg.home.lon, k = Math.cos(lat0*Math.PI/180)*NM_PER_DEG*scale;
  let z = Math.round(Math.log2(156543.03*Math.cos(lat0*Math.PI/180)/(1852/scale)));
  z = Math.max(3, Math.min(16, z));
  const lonA = lon0 + (0-cx)/k, lonB = lon0 + (W-cx)/k, latA = lat0 - (0-cy)/(NM_PER_DEG*scale), latB = lat0 - (H-cy)/(NM_PER_DEG*scale);
  const x0 = Math.floor((lonA+180)/360*2**z), x1 = Math.floor((lonB+180)/360*2**z);
  const y0 = Math.floor(mercY(latA,z)), y1 = Math.floor(mercY(latB,z));
  if ((x1-x0+1)*(y1-y0+1) > 80) return;
  const tiles = [];
  for (let ty=y0; ty<=y1; ty++) for (let tx=x0; tx<=x1; tx++) tiles.push([tx,ty,tileImg(z,tx,ty)]);
  const loaded = tiles.filter(t => t[2].complete && t[2].naturalWidth).length;
  const key = [W,H,dpr,lat0,lon0,cfg.radius_nm].join();
  if (!mapCv || key !== mapKey || loaded !== mapLoaded) {     // rebuild the cached map only when something changed
    mapKey = key; mapLoaded = loaded;
    mapCv = document.createElement("canvas"); mapCv.width = W*dpr; mapCv.height = H*dpr;
    const m = mapCv.getContext("2d"); m.setTransform(dpr,0,0,dpr,0,0);
    for (const [tx,ty,im] of tiles) {
      if (!im.complete || !im.naturalWidth) continue;
      const a = toXY(tileLat(ty,z), tileLon(tx,z)), b = toXY(tileLat(ty+1,z), tileLon(tx+1,z));
      m.drawImage(im, a.x, a.y, b.x-a.x+0.6, b.y-a.y+0.6);
    }
    m.fillStyle = "rgba(5,9,13,.5)"; m.beginPath(); m.rect(0,0,W,H); m.arc(cx,cy,R,0,Math.PI*2,true); m.fill("evenodd");  // dim outside the scope
    m.fillStyle = "rgba(5,9,13,.32)"; m.beginPath(); m.arc(cx,cy,R,0,Math.PI*2); m.fill();   // darken inside a touch so icons/labels pop
    m.fillStyle = "rgba(160,180,195,.6)"; m.font = "11px sans-serif"; m.textAlign = "right";
    m.fillText(cfg.tile_credit || "", W-8, H-4);   // bottom, so the top-right corner is free for the Active counter
  }
  ctx.drawImage(mapCv, 0, 0, W, H);
}

// ---- airports: marks on the map; beyond the radar they sit on the edge with "+distance" ----
const C_AIR = "#e6edf2";
function airMark(x,y,s) {
  ctx.strokeStyle = C_AIR; ctx.lineWidth = Math.max(1.5, s*.28); ctx.fillStyle = "rgba(5,9,13,.75)";
  ctx.beginPath(); ctx.arc(x,y,s,0,Math.PI*2); ctx.fill(); ctx.stroke();
  ctx.lineWidth = Math.max(1.2, s*.22);               // crossed runways
  ctx.beginPath(); ctx.moveTo(x-s*.65,y-s*.65); ctx.lineTo(x+s*.65,y+s*.65); ctx.moveTo(x+s*.65,y-s*.65); ctx.lineTo(x-s*.65,y+s*.65); ctx.stroke();
}
function shortName(n) { return n.replace(/\b(International|Regional|Municipal|Memorial|County|Metropolitan|Airport|Airfield|Field)\b/g,"").replace(/\s+/g," ").trim(); }
function drawAirports(cx,cy,R,scale,toXY,px) {
  const placed = [], s = 7*px;
  for (const a of airports) {                       // sorted nearest-first, so near ones win label space
    const inside = a.dist_nm <= cfg.radius_nm*0.97;
    const br = a.bearing*Math.PI/180, sx = Math.sin(br), sy = -Math.cos(br);
    let x, y;
    if (inside) { const p = toXY(a.lat,a.lon); x = p.x; y = p.y; } else { x = cx + sx*R; y = cy + sy*R; }
    if (!inside) {                                    // outward chevron beyond the circle
      ctx.save(); ctx.translate(cx+sx*(R+s*2.1), cy+sy*(R+s*2.1)); ctx.rotate(br);
      ctx.fillStyle = C_AIR; ctx.globalAlpha = .85; ctx.beginPath(); ctx.moveTo(0,-s*.9); ctx.lineTo(s*.8,s*.5); ctx.lineTo(-s*.8,s*.5); ctx.closePath(); ctx.fill(); ctx.restore();
    }
    airMark(x,y,s);
    const code = a.iata || a.icao;
    const line2 = inside ? shortName(a.name).slice(0,22) : "+"+fmtDist(a.dist_nm - cfg.radius_nm);
    // label sits on the inner side for edge airports (so it stays on screen), to the right for inside ones
    const right = inside ? true : sx < 0;           // edge on left half -> label extends right/inward
    const lx = inside ? x+s*1.7 : x + (sx<0 ? s*1.7 : -s*1.7);
    const ly = inside ? y : y + sy*s*-1.2*0 + (sy>0.6 ? -s*2.6 : sy<-0.6 ? s*1.6 : 0);
    if (placed.some(q => Math.abs(q.x-lx) < 90*px && Math.abs(q.y-ly) < 30*px)) continue;
    placed.push({x:lx,y:ly});
    ctx.textAlign = (inside || sx<0) ? "left" : "right";
    ctx.font = "bold "+13*px+"px sans-serif"; ctx.fillStyle = C_AIR; ctx.shadowColor = "#000"; ctx.shadowBlur = 4;
    ctx.fillText(code, lx, ly-1*px);
    ctx.font = 11*px+"px sans-serif"; ctx.fillStyle = inside ? "#9fb5c4" : "#c9d6df";
    ctx.fillText(line2, lx, ly+12*px);
    ctx.shadowBlur = 0;
  }
}

// polyline through a trail, lifting the pen where the plane was out of range for a while
function trailPath(t, toXY, tip) {
  for (let i=0; i<t.length; i++) {
    const s = toXY(t[i].lat, t[i].lon);
    if (i === 0 || t[i].t - t[i-1].t > GAP_MS) ctx.moveTo(s.x,s.y); else ctx.lineTo(s.x,s.y);
  }
  if (tip && t.length) ctx.lineTo(tip.x, tip.y);
}

// ---- lanes: corridors many separate flights have flown, built from the server's history log ----
function drawLanes(W,H,cx,cy,R,scale,toXY) {
  const dpr = Math.min(window.devicePixelRatio||1, 2);
  const key = [W,H,dpr,cfg.home.lat,cfg.home.lon,cfg.radius_nm,laneAt].join();
  if (key !== laneKey) {
    laneKey = key;
    const mk = () => { const c = document.createElement("canvas"); c.width = W*dpr; c.height = H*dpr; const g = c.getContext("2d"); g.setTransform(dpr,0,0,dpr,0,0); return [c,g]; };
    const [tc, t] = mk();
    t.globalCompositeOperation = "lighter"; t.lineCap = "round";
    const cell = Math.max(3, lanes.lat_step*NM_PER_DEG*scale);                 // one grid cell in pixels
    for (const [yy,xx,dd,n] of lanes.cells) {
      const s = toXY((yy+.5)*lanes.lat_step, (xx+.5)*lanes.lon_step);
      const w = Math.sqrt(n/lanes.nmax), a = dd*Math.PI/8, hl = cell*.8;       // dd is in 22.5 degree steps
      t.strokeStyle = "rgba(255,159,67,"+(.07+.3*w).toFixed(3)+")"; t.lineWidth = cell*(1.2+1.2*w);
      t.beginPath(); t.moveTo(s.x - Math.sin(a)*hl, s.y + Math.cos(a)*hl); t.lineTo(s.x + Math.sin(a)*hl, s.y - Math.cos(a)*hl); t.stroke();
    }
    const [lc, l] = mk();
    l.beginPath(); l.arc(cx,cy,R,0,Math.PI*2); l.clip();
    l.filter = "blur("+Math.max(1, cell*.45)+"px)"; l.drawImage(tc, 0, 0, W, H);
    laneCv = lc;
  }
  ctx.drawImage(laneCv, 0, 0, W, H);
}

function renderRadar(now) {
  const W = cvs.clientWidth, H = cvs.clientHeight;
  ctx.clearRect(0,0,W,H);
  if (!cfg) return;
  const cx = W/2, cy = H/2, R = Math.min(W,H)/2 - 24, scale = R/cfg.radius_nm;
  const toXY = (lat,lon) => ({
    x: cx + (lon-cfg.home.lon)*Math.cos(cfg.home.lat*Math.PI/180)*NM_PER_DEG*scale,
    y: cy - (lat-cfg.home.lat)*NM_PER_DEG*scale });
  const px = Math.max(1, R/380);   // scale all marks with screen size
  if (cfg.show_map !== false) drawMap(W,H,cx,cy,R,scale,toXY);
  drawRain(W,H,cx,cy,R,scale,toXY);
  const rv = view === "routes" && routes && routes.routes.length;
  const cvw = view === "corr" && corr && corr.corridors.length;
  if ((rv || cvw) && cfg.show_lanes !== false && lanes) drawLanes(W,H,cx,cy,R,scale,toXY);   // frequency lanes live on the routes page only
  // range rings
  ctx.lineWidth = 1; ctx.strokeStyle = cfg.show_map!==false ? "#2a5068" : "#16303f"; ctx.fillStyle = "#86adc2";
  ctx.font = (13*px)+"px sans-serif"; ctx.textAlign = "left";
  for (let i=1;i<=3;i++) {
    ctx.beginPath(); ctx.arc(cx,cy,R*i/3,0,Math.PI*2); ctx.stroke();
    ctx.fillText(fmtDist(cfg.radius_nm*i/3), cx+4, cy-R*i/3+14*px);
  }
  ctx.beginPath(); ctx.moveTo(cx-R,cy); ctx.lineTo(cx+R,cy); ctx.moveTo(cx,cy-R); ctx.lineTo(cx,cy+R); ctx.stroke();
  ctx.textAlign = "center"; ctx.fillStyle = "#6fb6d9";
  ctx.fillText("N",cx,cy-R-8); ctx.fillText("S",cx,cy+R+16*px); ctx.fillText("E",cx+R+12*px,cy+4); ctx.fillText("W",cx-R-12*px,cy+4);
  // subtle sweep
  const ang = (now/5000 % 1)*Math.PI*2;
  if (ctx.createConicGradient) {
    const g = ctx.createConicGradient(ang-Math.PI/2-1.0, cx, cy);
    g.addColorStop(0,"rgba(60,200,140,0)"); g.addColorStop(0.15,"rgba(60,200,140,0.09)"); g.addColorStop(0.16,"rgba(60,200,140,0)"); g.addColorStop(1,"rgba(60,200,140,0)");
    ctx.fillStyle = g; ctx.beginPath(); ctx.arc(cx,cy,R,0,Math.PI*2); ctx.fill();
  }
  // "overhead" zone
  const oz = 2.5*scale;
  ctx.setLineDash([4*px,5*px]); ctx.strokeStyle = "rgba(255,179,71,.55)"; ctx.lineWidth = 1.5;
  ctx.beginPath(); ctx.arc(cx,cy,oz,0,Math.PI*2); ctx.stroke(); ctx.setLineDash([]);
  // home marker
  ctx.fillStyle = C_FEAT; ctx.beginPath(); ctx.arc(cx,cy,5*px,0,Math.PI*2); ctx.fill();
  ctx.strokeStyle = "rgba(255,207,90,.4)"; ctx.lineWidth = 2; ctx.beginPath(); ctx.arc(cx,cy,9*px,0,Math.PI*2); ctx.stroke();

  if (rv) { drawRoutes(W,H,cx,cy,R,scale,toXY,px); return; }
  if (cvw) { drawCorridors(W,H,cx,cy,R,scale,toXY,px); return; }
  if (cfg.show_airways !== false) drawAirways(airways, null, true, W,H,cx,cy,R,px,toXY);
  if (cfg.show_airports !== false && airports.length) drawAirports(cx,cy,R,scale,toXY,px);
  const air = planes.filter(p=>!p.ground);
  const labelSet = new Set(air.slice(0,5).map(p=>p.hex));   // nearest 5 get labels
  const items = planes.map(p => {
    const pos = shownPos(p, now), xy = toXY(pos.lat,pos.lon);
    return {p, xy, app: approaching(p), isF: p.hex===featHex};
  }).filter(o => Math.hypot(o.xy.x-cx, o.xy.y-cy) <= R+10);
  items.sort((a,b)=>(a.isF-b.isF) || (b.p.dist_nm-a.p.dist_nm));  // featured on top
  radarHits = items.filter(o => !o.p.ground).map(o => ({hex: o.p.hex, x: o.xy.x, y: o.xy.y}));

  for (const {p,xy,app,isF} of items) {
    const col = p.ground ? C_GND : app===false ? C_AWAY : C_APP;
    const t = trails[p.hex];
    const showPath = cfg.show_paths !== false || isF;
    if (showPath && !p.ground) {
      ctx.save(); ctx.beginPath(); ctx.arc(cx,cy,R,0,Math.PI*2); ctx.clip();   // keep paths inside the scope
      if (t && t.length>1) {            // trail behind, tinted by direction
        ctx.strokeStyle = col; ctx.lineWidth = (isF?3:2)*px;
        if (isF && t.length > 30) {     // featured plane's long history: older stretches fade out
          const n = 8, per = Math.ceil(t.length/n);
          for (let c=0; c<n; c++) {
            const a0 = c*per, b0 = Math.min(t.length, (c+1)*per + 1);
            if (b0 - a0 < 2) break;
            ctx.globalAlpha = .22 + .55*(c+1)/n; ctx.beginPath(); trailPath(t.slice(a0,b0), toXY, b0 >= t.length ? xy : null); ctx.stroke();
          }
        } else { ctx.globalAlpha = isF ? .75 : .4; ctx.beginPath(); trailPath(t, toXY, xy); ctx.stroke(); }
        ctx.globalAlpha = 1;
      }
      if (p.track!=null) {              // projected path ahead (next ~6 min)
        const nm = (p.gs_kt||0)/60*6, r = p.track*Math.PI/180;
        const e = {x: xy.x + Math.sin(r)*nm*scale, y: xy.y - Math.cos(r)*nm*scale};
        ctx.setLineDash([3*px,6*px]); ctx.strokeStyle = isF ? "rgba(255,207,90,.8)" : col; ctx.globalAlpha = isF ? 1 : .5; ctx.lineWidth = (isF?2:1.5)*px;
        ctx.beginPath(); ctx.moveTo(xy.x,xy.y); ctx.lineTo(e.x,e.y); ctx.stroke(); ctx.globalAlpha = 1;
        if (isF) { ctx.strokeStyle = "rgba(255,207,90,.28)"; ctx.lineWidth = 1; ctx.beginPath(); ctx.moveTo(xy.x,xy.y); ctx.lineTo(cx,cy); ctx.stroke(); }
        ctx.setLineDash([]);
      }
      ctx.restore();
    }
    const sz = sizeFor(p) * (isF ? 1.35 : 1) * px;
    const hs = p.ground ? 0 : hlScore(p);
    if (hs >= 40) {   // pulsing ring around anything notable
      const pu = 0.5 + 0.5*Math.sin(now/(hs >= 100 ? 140 : 350));
      ctx.strokeStyle = hlColor(p); ctx.lineWidth = 2*px; ctx.globalAlpha = .45 + .55*pu;
      ctx.beginPath(); ctx.arc(xy.x, xy.y, (17 + 5*pu)*sz, 0, Math.PI*2); ctx.stroke(); ctx.globalAlpha = 1;
    }
    if (isF) {   // soft halo
      ctx.fillStyle = "rgba(255,207,90,.16)"; ctx.beginPath(); ctx.arc(xy.x,xy.y,20*sz,0,Math.PI*2); ctx.fill();
    }
    ctx.save(); ctx.translate(xy.x,xy.y); ctx.rotate((p.track||0)*Math.PI/180); ctx.scale(sz,sz);
    const shp = shapeFor(p);
    ctx.fillStyle = col; ctx.fill(shp);
    if (isF) { ctx.lineWidth = 1.6/sz; ctx.strokeStyle = C_FEAT; ctx.stroke(shp); }
    ctx.restore();
  }
  // labels: featured first, then nearest; skip any that would collide with one already drawn
  const placed = [];
  const lab = items.filter(o => !o.p.ground && (o.isF || labelSet.has(o.p.hex) || hlScore(o.p) >= 40)).sort((a,b)=>(b.isF-a.isF)||(a.p.dist_nm-b.p.dist_nm));
  for (const {p,xy,isF} of lab) {
    const sz = sizeFor(p) * (isF ? 1.35 : 1) * px;
    const lx0 = xy.x+16*sz, ly0 = xy.y;
    const name = (hlScore(p) >= 40 ? "★ " : "") + (p.callsign || p.hex);
    const estW = Math.max(80, (name.length + (cfg.show_type && p.type_code ? p.type_code.length+1 : 0)) * 7) * px;   // widest label this plane will draw
    if (!isF && placed.some(q => Math.abs(q.x-lx0) < Math.max(q.w, estW) && Math.abs(q.y-ly0) < 30*px)) continue;
    placed.push({x:lx0,y:ly0,w:estW});
    const ar = p.vrate>300 ? " ▲" : p.vrate<-300 ? " ▼" : "";
    const alt = p.alt_ft!=null ? (p.alt_ft>=18000 ? "FL"+Math.round(p.alt_ft/100) : Math.round(p.alt_ft/100)*100/1000+"k ft") : "";
    ctx.textAlign = "left";
    ctx.font = (isF?"bold ":"")+(isF?16:12)*px+"px sans-serif"; ctx.fillStyle = isF ? C_FEAT : "#cfe3ee";
    ctx.fillText(name, lx0, ly0-2*px);
    if (cfg.show_type && p.type_code) {
      const nw = ctx.measureText(name+" ").width;
      ctx.font = (isF?13:10)*px+"px sans-serif"; ctx.fillStyle = isF ? "#e8cf8a" : "#7f98a8";
      ctx.fillText(p.type_code, lx0+nw, ly0-2*px);
    }
    ctx.font = (isF?13:11)*px+"px sans-serif"; ctx.fillStyle = isF ? "#e8cf8a" : "#7f98a8";
    ctx.fillText(alt+ar, lx0, ly0+(isF?15:12)*px);
    const tt = isF && trails[p.hex];
    if (tt && tt.length > 1) {                     // how long this plane has been logged
      const m = Math.round((tt[tt.length-1].t - tt[0].t)/60000);
      if (m >= 5) { ctx.font = 11*px+"px sans-serif"; ctx.fillStyle = "#9c8a55"; ctx.fillText("tracked "+(m >= 60 ? Math.floor(m/60)+"h "+(m%60)+"m" : m+"m"), lx0, ly0+29*px); }
    }
  }
  // legend
  // sits in the empty corner triangle just under the weather box (mirrored side when the layout is flipped)
  const flipped = document.body.classList.contains("flip"), ab = $("wxbox");
  const lx = flipped ? 30*px : W-12*px, ly = ((ab.offsetHeight ? ab.offsetTop+ab.offsetHeight : 0)+22)*px;
  ctx.textAlign = flipped ? "left" : "right"; ctx.font = 12*px+"px sans-serif";
  [["approaching",C_APP],["moving away",C_AWAY],["on ground",C_GND]].concat(cfg.show_airports!==false?[["airport",C_AIR]]:[]).forEach(([t,c],i)=>{
    const y = ly+i*18*px; ctx.fillStyle = "#7f98a8"; ctx.fillText(t, flipped ? lx+6*px : lx-18*px, y);
    ctx.fillStyle = c; ctx.beginPath(); ctx.arc(flipped ? lx-12*px : lx-6*px,y-4*px,5*px,0,Math.PI*2); ctx.fill();
  });
  const ordered = airList(), idx = ordered.findIndex(p => p.hex === featHex);
  const an = String(air.length); if ($("act_n").textContent !== an) $("act_n").textContent = an;
  $("status").textContent = err ? "⚠ "+err : "live · "+src+" · "+air.length+" airborne"
    + (manualUntil > Date.now() && idx >= 0 ? "  ·  browsing "+(idx+1)+"/"+air.length+" (Esc = auto)" : "")
    + (halted ? "  ·  cycling halted (H = resume)" : "")
    + "  ·  aircraft data: " + (src.includes("adsb.lol") || !src ? "adsb.lol (ODbL)" : src.replace(/^opendata\./, ""));
}

// ---- altitude column: height only, coloured by heading (eastbound / westbound) ----
// US cruise levels follow the semicircular rule (eastbound odd FLs, westbound even), so this shows as banding.
const C_E = "#7ee081", C_W = "#ff7eb6";
function renderAlt(now) {
  const W = acv.clientWidth, H = acv.clientHeight;
  actx.clearRect(0,0,W,H);
  if (!cfg || !W) return;
  const px = Math.max(1, H/900), top = 34*px, bot = 44*px, gut = 46*px;
  const dt = Math.min(10, (now - fetchedAt)/1000);
  const list = planes.filter(p => !p.ground && p.alt_ft != null)
    .map(p => ({p, a: Math.max(0, p.alt_ft + (p.vrate||0)/60*dt)}))
    .sort((u,v) => u.a - v.a || (u.p.hex < v.p.hex ? -1 : 1));
  const maxA = Math.max(45000, Math.ceil(Math.max(0, ...list.map(o => o.a))/5000)*5000);
  const yOf = a => H - bot - a/maxA*(H - top - bot);
  const imp = imperial();
  // axis
  actx.font = 11*px+"px sans-serif"; actx.textAlign = "right"; actx.lineWidth = 1;
  for (let a = 0; a <= maxA; a += 5000) {
    const y = yOf(a);
    actx.strokeStyle = a % 10000 ? "#0f222d" : "#1a3646";
    actx.beginPath(); actx.moveTo(gut, y); actx.lineTo(W, y); actx.stroke();
    if (a % 10000 === 0) { actx.fillStyle = "#6f8a9b"; actx.fillText(imp ? (a/1000)+"k" : Math.round(a*0.3048/1000), gut-6*px, y+4*px); }
  }
  actx.textAlign = "left"; actx.fillStyle = "#5f7b8c"; actx.font = 11*px+"px sans-serif";
  actx.fillText("ALTITUDE · "+(imp ? "ft" : "km"), 8*px, 20*px);
  // spread planes sharing an altitude sideways into lanes
  const r0 = 5*px, step = 13*px, x0 = gut + 8*px, x1 = W - 8*px, cx = (x0+x1)/2;
  const maxLane = Math.max(1, Math.floor((x1-x0)/2/step)), placed = [];
  for (const o of list) {
    o.y = yOf(o.a);
    let lane = 0;
    for (let k = 0; k <= 2*maxLane; k++) {
      lane = k === 0 ? 0 : (k % 2 ? (k+1)/2 : -k/2);
      if (!placed.some(q => q.lane === lane && Math.abs(q.y - o.y) < 2.3*r0)) break;
    }
    placed.push({lane, y:o.y}); o.x = cx + lane*step;
  }
  altHits = list.map(o => ({hex: o.p.hex, x: o.x, y: o.y}));
  const hcol = p => p.track == null ? C_GND : p.track < 180 ? C_E : C_W;
  list.sort((u,v) => (u.p.hex === featHex) - (v.p.hex === featHex));      // featured on top
  for (const {p,x,y,a} of list) {
    const isF = p.hex === featHex, col = hcol(p);
    if (isF) {
      actx.strokeStyle = "rgba(255,207,90,.45)"; actx.lineWidth = 1.2; actx.beginPath(); actx.moveTo(gut-4*px, y); actx.lineTo(x, y); actx.stroke();
      actx.fillStyle = "rgba(255,207,90,.2)"; actx.beginPath(); actx.arc(x, y, r0*2.4, 0, Math.PI*2); actx.fill();
    }
    actx.fillStyle = col; actx.beginPath(); actx.arc(x, y, r0, 0, Math.PI*2); actx.fill();
    if (isF) { actx.strokeStyle = C_FEAT; actx.lineWidth = 2*px; actx.beginPath(); actx.arc(x, y, r0+2.5*px, 0, Math.PI*2); actx.stroke(); }
    if (p.vrate > 300 || p.vrate < -300) {                                // climb / descent tick
      const up = p.vrate > 0, ty = y + (up ? -1 : 1)*(r0 + 4*px), s = 3*px;
      actx.beginPath(); actx.moveTo(x, ty + (up ? -s : s)); actx.lineTo(x - s, ty + (up ? s : -s)); actx.lineTo(x + s, ty + (up ? s : -s)); actx.closePath(); actx.fill();
    }
    if (isF) {                                                            // altitude tag in the gutter
      const t = a >= 18000 ? "FL"+Math.round(a/100) : (Math.round(a/100)*100/1000)+"k";
      actx.font = "bold "+11*px+"px sans-serif"; const tw = actx.measureText(t).width + 8*px;
      actx.fillStyle = "#05090d"; actx.fillRect(gut-tw-2*px, y-8*px, tw, 16*px);
      actx.strokeStyle = C_FEAT; actx.lineWidth = 1; actx.strokeRect(gut-tw-2*px, y-8*px, tw, 16*px);
      actx.fillStyle = C_FEAT; actx.textAlign = "right"; actx.fillText(t, gut-6*px, y+4*px);
    }
  }
  // legend
  actx.font = 11*px+"px sans-serif"; actx.textAlign = "left";
  [["eastbound",C_E],["westbound",C_W]].forEach(([t,c],i) => {
    const y = H - 24*px + i*16*px;
    actx.fillStyle = c; actx.beginPath(); actx.arc(14*px, y-4*px, 4.5*px, 0, Math.PI*2); actx.fill();
    actx.fillStyle = "#7f98a8"; actx.fillText(t, 25*px, y);
  });
}

// ---- top routes page ----
async function loadRoutes() {
  if (routesBusy) return;
  routesBusy = true;
  try {
    const j = await (await fetch("/api/routes?n=8",{cache:"no-store"})).json();
    routes = j.routes ? j : null; routesAt = Date.now();
    renderRoutesList();
  } catch(e) { routesAt = Date.now() - 240000; }
  routesBusy = false;
}
function renderRoutesList() {
  if (!routes) return;
  const rs = routes.routes, mx = Math.max(1, ...rs.map(r => r.n));
  const since = routes.since ? new Date(routes.since*1000).toLocaleDateString([], {month:"short", day:"numeric", ...tzOpt()}) : "";
  $("rt_sub").textContent = routes.flights.toLocaleString()+" flights with a known route"+(since ? " since "+since : "");
  $("rt_list").innerHTML = rs.map((r,i) => '<div class="rr"><i style="background:'+C_ROUTE[i%C_ROUTE.length]+'"></i>'
    + '<div class="code">'+esc(r.o)+'<em>'+(r.rev ? "⇄" : "→")+'</em>'+esc(r.d)+'</div>'
    + '<div class="cnt">'+r.n+'<small>FLIGHTS</small></div>'
    + '<div class="city">'+esc(r.o_city)+(r.o_city && r.d_city ? " · " : "")+esc(r.d_city)+'</div>'
    + '<div class="bar" style="width:'+Math.round(r.n/mx*100)+'%;background:'+C_ROUTE[i%C_ROUTE.length]+'"></div></div>').join("");
}
// each route's real logged track through the radar, with its origin / destination named at the two ends
function drawRoutes(W,H,cx,cy,R,scale,toXY,px) {
  const placed = [], labels = [];
  ctx.save(); ctx.lineJoin = "round"; ctx.lineCap = "round";
  routes.routes.forEach((r, i) => {
    const col = C_ROUTE[i%C_ROUTE.length], pts = r.path.map(q => toXY(q[0], q[1]));
    if (pts.length < 2) return;
    ctx.save(); ctx.beginPath(); ctx.arc(cx,cy,R+2,0,Math.PI*2); ctx.clip();
    ctx.strokeStyle = "rgba(5,9,13,.7)"; ctx.lineWidth = 7*px; ctx.beginPath(); pts.forEach((s,k) => k ? ctx.lineTo(s.x,s.y) : ctx.moveTo(s.x,s.y)); ctx.stroke();
    ctx.strokeStyle = col; ctx.lineWidth = 3.4*px; ctx.stroke();
    ctx.restore();
    const ends = [[pts[0], pts[Math.min(3,pts.length-1)], r.o, false], [pts[pts.length-1], pts[Math.max(0,pts.length-4)], r.d, true]];
    for (const [e, inner, code, isDest] of ends) {
      let ux = e.x - cx, uy = e.y - cy; const L = Math.hypot(ux,uy) || 1; ux /= L; uy /= L;
      if (L > R) { e.x = cx + ux*R; e.y = cy + uy*R; }          // a track that ended past the rim: pin it to the rim
      if (isDest) {                                               // arrowhead where it leaves
        const a = Math.atan2(e.y - inner.y, e.x - inner.x), s = 9*px;
        ctx.fillStyle = col; ctx.strokeStyle = "#05090d"; ctx.lineWidth = 2*px; ctx.beginPath();
        ctx.moveTo(e.x + Math.cos(a)*s, e.y + Math.sin(a)*s); ctx.lineTo(e.x + Math.cos(a+2.4)*s, e.y + Math.sin(a+2.4)*s); ctx.lineTo(e.x + Math.cos(a-2.4)*s, e.y + Math.sin(a-2.4)*s); ctx.closePath(); ctx.stroke(); ctx.fill();
      } else {                                                    // dot where it enters
        ctx.fillStyle = col; ctx.strokeStyle = "#05090d"; ctx.lineWidth = 2*px; ctx.beginPath(); ctx.arc(e.x, e.y, 5*px, 0, Math.PI*2); ctx.stroke(); ctx.fill();
      }
      // label just outside the rim; same-named neighbours share one label, different ones are nudged apart
      const w = (code.length*12+16)*px;
      let sgn = 1; if (e.x + ux*(16*px + w) > W - 4 || e.x + ux*(16*px + w) < 4) sgn = -1;   // no room outside the rim (screen edge): label goes inside
      let lx, ly;
      for (let k = 0; k < 9; k++) {            // slide along the rim until clear of other labels
        const t = (k % 2 ? 1 : -1) * Math.ceil(k/2) * 16*px;
        lx = e.x + sgn*ux*16*px - uy*t; ly = e.y + sgn*uy*16*px + ux*t;
        if (!placed.some(q => Math.abs(q.x-lx) < w && Math.abs(q.y-ly) < 19*px && q.code !== code)) break;
      }
      if (placed.some(q => q.code === code && Math.hypot(q.x-lx, q.y-ly) < 70*px)) continue;
      placed.push({x:lx, y:ly, code});
      const sx = sgn*ux; labels.push([code, lx, ly, sx > .35 ? "left" : sx < -.35 ? "right" : "center"]);
    }
  });
  ctx.font = "bold "+15*px+"px sans-serif"; ctx.shadowColor = "#000"; ctx.shadowBlur = 5; ctx.fillStyle = "#fff";     // names go on top of every line
  for (const [t, x, y, al] of labels) { ctx.textAlign = al; ctx.fillText(t, x, y + 5*px); }
  ctx.shadowBlur = 0;
  ctx.restore();
  const lx = W-12*px, ly = H-24*px; ctx.textAlign = "right"; ctx.font = 12*px+"px sans-serif";
  [["enters radar",null],["leaves radar",null]].concat(cfg.show_lanes!==false && lanes ? [["busy lane ("+lanes.flights+" flights logged)",C_LANE]] : []).forEach(([t,c],i,arr) => {
    const y = ly-(arr.length-1-i)*18*px; ctx.fillStyle = "#7f98a8"; ctx.fillText(t, lx-18*px, y);
    ctx.fillStyle = c || "#9fb5c4"; ctx.beginPath();
    if (c) ctx.arc(lx-6*px,y-4*px,5*px,0,Math.PI*2);
    else if (i === 0) ctx.arc(lx-6*px,y-4*px,4*px,0,Math.PI*2);
    else { ctx.moveTo(lx-1*px,y-4*px); ctx.lineTo(lx-10*px,y-9*px); ctx.lineTo(lx-10*px,y+1*px); ctx.closePath(); }
    ctx.fill();
  });
  $("status").textContent = "top routes · "+routes.flights.toLocaleString()+" flights with a known route";
}

// ---- busiest lanes page: flights counted per map position + compass bearing, ranked ----
async function loadCorr() {
  if (corrBusy) return;
  corrBusy = true;
  try {
    const j = await (await fetch("/api/corridors?n=8",{cache:"no-store"})).json();
    corr = j.corridors ? j : null; corrAt = Date.now();
    renderCorrList();
  } catch(e) { corrAt = Date.now() - 240000; }
  corrBusy = false;
}
function renderCorrList() {
  if (!corr) return;
  const rs = corr.corridors, mx = Math.max(1, ...rs.map(r => r.n));
  const since = corr.since ? new Date(corr.since*1000).toLocaleDateString([], {month:"short", day:"numeric", ...tzOpt()}) : "";
  $("co_sub").textContent = "flights grouped by position and heading"+(since ? " since "+since : "");
  $("co_list").innerHTML = rs.map((r,i) => '<div class="rr"><i style="background:'+C_ROUTE[i%C_ROUTE.length]+'"></i>'
    + '<div class="code">'+(i+1)+'<em>·</em>'+esc(r.dir)+(r.n2 ? '<em>⇄</em>'+esc(r.dir2) : '<em>'+r.brg+'°</em>')+(r.awy && r.awy.length ? '<em class="aw">'+esc(r.awy.join(" / "))+'</em>' : '')+'</div>'
    + '<div class="cnt">'+r.n+'<small>FLIGHTS</small></div>'
    + '<div class="city">'+esc(r.o.join(" · "))+(r.o.length && r.d.length ? (r.n2 ? " ⇄ " : " → ") : "")+esc(r.d.join(" · "))+" · "+fmtDist(r.dist_nm)+" "+esc(r.side)+" of home"+(r.n2 ? " · "+(r.n-r.n2)+" "+esc(r.dir)+" + "+r.n2+" "+esc(r.dir2) : "")+"</div>"
    + '<div class="bar" style="width:'+Math.round(r.n/mx*100)+'%;background:'+C_ROUTE[i%C_ROUTE.length]+'"></div></div>').join("");
}
const C_AWY = {J:"#7fd6ff", V:"#9fb0bd", Q:"#d0aaff"};          // jet, victor, high-altitude RNAV
// published airways (FAA data): thin dashed lines, brighter where a ranked lane runs along one
function drawAirways(list, on, live, W,H,cx,cy,R,px,toXY) {
  if (!list || !list.length) return;
  const labels = [];
  ctx.save(); ctx.beginPath(); ctx.arc(cx,cy,R,0,Math.PI*2); ctx.clip();
  ctx.setLineDash([7*px,5*px]); ctx.lineWidth = 1.4*px;
  for (const a of list) {
    const col = C_AWY[a.id[0]], pts = a.path.map(q => toXY(q[0], q[1]));
    ctx.globalAlpha = live ? .38 : (on && on.has(a.id)) ? .95 : .5; ctx.strokeStyle = col;
    ctx.beginPath(); pts.forEach((s,k) => k ? ctx.lineTo(s.x,s.y) : ctx.moveTo(s.x,s.y)); ctx.stroke();
    let best = null;                                       // label where the airway meets the rim (its farthest point still inside)
    for (const s of pts) { const d = Math.hypot(s.x-cx, s.y-cy); if (d < R-6*px && (!best || d > best.d)) best = {x:s.x, y:s.y, d}; }
    if (best) labels.push([a.id, best.x, best.y, col, (on && on.has(a.id))]);
  }
  ctx.restore();
  ctx.setLineDash([]); ctx.font = "bold "+(live ? 10 : 11)*px+"px sans-serif"; ctx.textAlign = "center"; ctx.shadowColor = "#000"; ctx.shadowBlur = 4;
  const placed = [];
  for (const [t, x, y, col, hot] of labels) {
    if (placed.some(q => Math.abs(q.x-x) < 34*px && Math.abs(q.y-y) < 13*px)) continue;
    placed.push({x, y}); ctx.globalAlpha = live ? .6 : hot ? 1 : .8; ctx.fillStyle = col; ctx.fillText(t, x, y + 4*px);
  }
  ctx.globalAlpha = 1; ctx.shadowBlur = 0;
  if (live) return;
  ctx.textAlign = "right"; ctx.font = 12*px+"px sans-serif";
  [["J jet route","J"],["V victor route","V"],["Q high-altitude RNAV","Q"]].forEach(([t,k],i) => {
    const y = H - 24*px - (2-i)*18*px, lx = W - 12*px;
    ctx.fillStyle = "#7f98a8"; ctx.fillText(t, lx-34*px, y);
    ctx.strokeStyle = C_AWY[k]; ctx.lineWidth = 2*px; ctx.setLineDash([6*px,4*px]); ctx.beginPath(); ctx.moveTo(lx-28*px, y-4*px); ctx.lineTo(lx-2*px, y-4*px); ctx.stroke(); ctx.setLineDash([]);
  });
}
function drawCorridors(W,H,cx,cy,R,scale,toXY,px) {
  drawAirways(corr.airways, new Set(corr.corridors.flatMap(r => r.awy || [])), false, W,H,cx,cy,R,px,toXY);
  ctx.save(); ctx.lineJoin = "round"; ctx.lineCap = "round";
  const badges = [];
  corr.corridors.forEach((r, i) => {
    const col = C_ROUTE[i%C_ROUTE.length], pts = r.path.map(q => toXY(q[0], q[1]));
    if (pts.length < 2) return;
    const wd = (2.6 + 3.4*r.n/corr.corridors[0].n)*px;                    // busier lane, thicker line
    ctx.save(); ctx.beginPath(); ctx.arc(cx,cy,R+2,0,Math.PI*2); ctx.clip();
    ctx.strokeStyle = "rgba(5,9,13,.7)"; ctx.lineWidth = wd+3.6*px; ctx.beginPath(); pts.forEach((s,k) => k ? ctx.lineTo(s.x,s.y) : ctx.moveTo(s.x,s.y)); ctx.stroke();
    ctx.strokeStyle = col; ctx.lineWidth = wd; ctx.stroke();
    ctx.restore();
    for (const [e, q] of [[pts[pts.length-1], pts[Math.max(0,pts.length-4)]]].concat(r.n2 ? [[pts[0], pts[Math.min(3,pts.length-1)]]] : [])) {   // arrowhead at each end that traffic leaves from
      const a = Math.atan2(e.y - q.y, e.x - q.x), s = 10*px;
      ctx.fillStyle = col; ctx.strokeStyle = "#05090d"; ctx.lineWidth = 2*px; ctx.beginPath();
      ctx.moveTo(e.x + Math.cos(a)*s, e.y + Math.sin(a)*s); ctx.lineTo(e.x + Math.cos(a+2.4)*s, e.y + Math.sin(a+2.4)*s); ctx.lineTo(e.x + Math.cos(a-2.4)*s, e.y + Math.sin(a-2.4)*s); ctx.closePath(); ctx.stroke(); ctx.fill();
    }
    badges.push([pts[Math.floor(pts.length/2)], i+1, col]);
  });
  ctx.font = "bold "+14*px+"px sans-serif"; ctx.textAlign = "center";
  for (const [p, t, col] of badges) {                                      // rank badge on each lane
    ctx.fillStyle = col; ctx.strokeStyle = "#05090d"; ctx.lineWidth = 2*px; ctx.beginPath(); ctx.arc(p.x, p.y, 11*px, 0, Math.PI*2); ctx.stroke(); ctx.fill();
    ctx.fillStyle = "#05090d"; ctx.fillText(t, p.x, p.y + 5*px);
  }
  ctx.restore();
  $("status").textContent = "busiest lanes · "+corr.flights.toLocaleString()+" flights logged";
}

let viewTimer = null, viewTarget = "live", holdUntil = 0;   // viewTarget = where the fade is heading; holdUntil = a page picked with R stays up until then
function setView(v) {
  if (v === viewTarget) return;
  viewTarget = v;
  const app = $("app");
  app.classList.add("fade");
  clearTimeout(viewTimer);                    // quick repeated R presses: only the last one lands
  viewTimer = setTimeout(() => {
    view = v; viewSince = Date.now();
    document.body.classList.toggle("routesview", v === "routes" || v === "corr");
    document.body.classList.toggle("pageview", v === "stats" || v === "achv" || v === "airl");
    $("routes").hidden = v !== "routes";
    $("corr").hidden = v !== "corr";
    $("skystats").hidden = v !== "stats";
    $("airl").hidden = v !== "airl";
    $("achv").hidden = v !== "achv";
    app.classList.remove("fade");
  }, 350);
  viewSince = Date.now() + 1e9;               // hold the timer until the swap has happened
}
// pages that can take over the screen, in manual (R key) order. The automatic cycle alternates two groups so the
// display isn't away from the live view most of the time: [routes, lanes] one round, [stats, achievements] the next.
function pageAvail(v) {
  if (!cfg) return false;
  if (v === "routes") return cfg.show_routes !== false && !!(routes && routes.routes.length);
  if (v === "corr") return cfg.show_routes !== false && !!(corr && corr.corridors.length);
  return cfg.show_stats !== false && !!stats && stats.totals.aircraft > 0;      // "stats", "airl" and "achv"
}
const PAGE_GROUPS = [["routes", "corr"], ["stats", "airl", "achv"]];
let groupIdx = 0, pageSeq = [];
function nextGroup() {
  for (let k = 0; k < PAGE_GROUPS.length; k++) {
    const g = PAGE_GROUPS[(groupIdx + k) % PAGE_GROUPS.length].filter(pageAvail);
    if (g.length) { groupIdx = (groupIdx + k + 1) % PAGE_GROUPS.length; return g; }
  }
  return [];
}
let halted = false;                             // H: stay on this screen until H is pressed again
function rotateView() {
  if (!cfg || halted) return;
  if (cfg.cycle_pages === false) pageSeq = [];
  const now = Date.now();
  const hot = planes.some(p => overhead(p) || !p.ground && hasTag(p, "emerg"));     // something overhead / an emergency: live view
  if (viewTarget !== view || now < holdUntil && view !== "live") return;   // mid-fade, or the viewer picked this page with R: leave it alone
  if (view === "live") {
    if (cfg.show_routes !== false) {
      if (now - routesAt > 300000) loadRoutes();
      if (now - corrAt > 300000) loadCorr();
    }
    const busy = hot || manualUntil > now;                                // overhead or being browsed: stay live
    if (cfg.cycle_pages !== false && now - viewSince > cfg.routes_every_s*1000 && !busy) {
      const g = nextGroup();
      if (g.length) { pageSeq = g.slice(1); setView(g[0]); }
    }
  } else if (hot) { pageSeq = []; setView("live"); }
  else if (now - viewSince > cfg.routes_dwell_s*1000) {
    while (pageSeq.length && !pageAvail(pageSeq[0])) pageSeq.shift();
    setView(pageSeq.length ? pageSeq.shift() : "live");
  }
}
setInterval(rotateView, 1000);

// The radar is redrawn in full each frame, which is heavy on a Pi's CPU. 20 fps looks smooth enough and cuts the load about 3x.
const FRAME_MS = 1000 / 20; let lastFrame = 0;
function frame(now) {
  requestAnimationFrame(frame);
  if (now - lastFrame < FRAME_MS - 2) return;
  lastFrame = now;
  renderRadar(Date.now()); renderAlt(Date.now());
}
// ---- manual browsing: arrows / click a table row; Esc or Space returns to auto ----
function browse(step) {
  const list = airList();
  if (!list.length) return;
  const i = list.findIndex(p => p.hex === featHex);
  const n = i < 0 ? (step > 0 ? 0 : list.length-1) : (i + step + list.length) % list.length;
  featHex = list[n].hex; featSince = Date.now(); manualUntil = Date.now() + MANUAL_MS;
  renderCard(Date.now());
}
// click / tap a plane on the radar or a dot on the altitude column to select it (Esc or Space = back to auto)
function pickAt(hits, ev, cv, maxR) {
  const r = cv.getBoundingClientRect(), x = ev.clientX - r.left, y = ev.clientY - r.top;
  let best = null, bd = maxR;
  for (const h of hits) { const d = Math.hypot(h.x - x, h.y - y); if (d < bd) { bd = d; best = h; } }
  return best;
}
function selectPlane(hex) {
  featHex = hex; featSince = Date.now(); manualUntil = Date.now() + MANUAL_MS;
  if (view !== "live") { pageSeq = []; setView("live"); }              // the card is only on the live view
  renderCard(Date.now());
}
for (const [cv, hits, rad] of [[cvs, () => radarHits, () => Math.max(22, Math.min(cvs.clientWidth, cvs.clientHeight)/36)],
                               [acv, () => altHits, () => Math.max(14, acv.clientHeight/55)]]) {
  cv.addEventListener("click", ev => { const h = pickAt(hits(), ev, cv, rad()); if (h) selectPlane(h.hex); });
  cv.addEventListener("mousemove", ev => cv.classList.toggle("hit", !!pickAt(hits(), ev, cv, rad())));
  cv.addEventListener("mouseleave", () => cv.classList.remove("hit"));
}
document.addEventListener("keydown", e => {
  if (e.ctrlKey || e.altKey || e.metaKey) return;
  if (e.key === "ArrowRight" || e.key === "ArrowDown") browse(1);
  else if (e.key === "ArrowLeft" || e.key === "ArrowUp") browse(-1);
  else if (e.key === "r" || e.key === "R") {                          // cycle: live -> routes -> lanes -> stats -> achievements -> live
    if (!routes) loadRoutes(); if (!corr) loadCorr(); if (!stats) loadStats();
    const order = ["live", "routes", "corr", "stats", "airl", "achv"].filter(v => v === "live" || pageAvail(v));
    const nv = order[(order.indexOf(viewTarget) + 1) % order.length];
    pageSeq = []; holdUntil = nv === "live" ? 0 : Date.now() + 45000; setView(nv);
  }
  else if (e.key === "h" || e.key === "H") {                          // halt / resume screen cycling
    halted = !halted;
    if (!halted) { holdUntil = 0; viewSince = Date.now(); }
    renderCard(Date.now());
  }
  else if ((e.key === "p" || e.key === "P") && cfg && cfg.setup_pin_hint) {       // the generated setup PIN, on the device's own screen only
    let b = $("pinbox");
    if (!b) { b = document.createElement("div"); b.id = "pinbox"; b.style.cssText = "position:fixed;left:50%;bottom:24px;transform:translateX(-50%);background:#0b141bee;border:1px solid #ffcf5a;color:#ffcf5a;padding:14px 22px;border-radius:12px;font:600 22px system-ui,sans-serif;z-index:99"; document.body.appendChild(b); }
    b.textContent = "Setup PIN: "+cfg.setup_pin_hint; b.hidden = false; clearTimeout(b._t); b._t = setTimeout(() => { b.hidden = true; }, 15000);
  }
  else if (e.key === "Escape" || e.key === " ") { manualUntil = 0; featSince = 0; renderCard(Date.now()); }
  else return;
  e.preventDefault();
});
$("tbl").addEventListener("click", e => {
  const row = e.target.closest(".tr[data-hex]");
  if (!row) return;
  featHex = row.dataset.hex; featSince = Date.now(); manualUntil = Date.now() + MANUAL_MS; renderCard(Date.now());
});

// hide the mouse pointer after 3s of inactivity (kiosk), show it again on movement
let curT; const hideCur = () => document.body.classList.add("hidecursor");
document.addEventListener("mousemove", () => { document.body.classList.remove("hidecursor"); clearTimeout(curT); curT = setTimeout(hideCur, 3000); });
curT = setTimeout(hideCur, 3000);
resize(); poll(); requestAnimationFrame(frame);
setInterval(()=>renderCard(Date.now()), 1000);

// burn-in protection: every flip_minutes, fade out, mirror the layout, fade back in (F flips it by hand)
function flipLayout() {
  const app = $("app"); app.classList.add("fade");
  setTimeout(() => { document.body.classList.toggle("flip"); resize(); app.classList.remove("fade"); }, 400);
}
let flipAt = Date.now();
setInterval(() => {
  const m = cfg && cfg.flip_minutes;
  if (m > 0 && Date.now() - flipAt > m*60000) { flipAt = Date.now(); flipLayout(); }
}, 10000);
document.addEventListener("keydown", e => { if (e.key === "f" || e.key === "F") { flipAt = Date.now(); flipLayout(); } });
