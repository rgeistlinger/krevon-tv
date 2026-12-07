/* Krevon Weather — Channel 2
 *
 * Phase 1: ports the mockup's behavior verbatim — static demo data
 * for the four data slides + live RainViewer for radar. Later phases
 * replace the demo data with /weather/snapshot fetches and the
 * hardcoded city list with a server-filtered regional cities feed. */

const ROTATION_MS = 12000;
const SNAPSHOT_REFRESH_MS = 5 * 60 * 1000;  // 5 min, matches server cache TTL
const screens = ['screen-1', 'screen-5', 'screen-2', 'screen-3', 'screen-4'];
let cur = 0;
let lastSnapshot = null;

// The 1920×1080 stage (weather.css) scaled to fit left bands above and
// below it on screens narrower than 16:9: a 4:3 TV, a 16:10 laptop. There
// it stays 1920 wide and grows taller to the screen's shape, so the page
// fills the screen; the screens' content centres in the extra height. 16:9
// is unchanged, and a wider screen keeps a centred 16:9 stage (4:3 test,
// 2026-12-04). Runs before the radar map is made, so Leaflet sizes itself
// to the stage as it will be.
function fitStage() {
  const stage = document.querySelector('.stage');
  const w = window.innerWidth, h = window.innerHeight;
  if (!stage || !w || !h) return;
  const stageH = Math.max(1080, Math.round(1920 * h / w));
  stage.style.height = stageH + 'px';
  stage.style.transform = `translate(-50%, -50%) scale(${Math.min(w / 1920, h / stageH)})`;
}
fitStage();
window.addEventListener('resize', () => {
  fitStage();
  if (typeof radarMap !== 'undefined' && radarMap) radarMap.invalidateSize();
});

function showScreen(idx) {
  screens.forEach((id, i) => {
    const el = document.getElementById(id);
    el.classList.remove('active', 'leaving');
    if (i === idx) el.classList.add('active');
    else if (i === ((idx - 1 + screens.length) % screens.length)) el.classList.add('leaving');
  });
  if (screens[idx] === 'screen-5') {
    setTimeout(ensureRadarReady, 1400);
  }
}
showScreen(0);
setInterval(() => {
  cur = (cur + 1) % screens.length;
  showScreen(cur);
}, ROTATION_MS);

function updateClock() {
  const now = new Date();
  let h = now.getHours();
  const m = String(now.getMinutes()).padStart(2, '0');
  const s = String(now.getSeconds()).padStart(2, '0');
  const ampm = h >= 12 ? 'PM' : 'AM';
  h = h % 12 || 12;
  document.getElementById('clock-time').textContent = `${h}:${m}:${s} ${ampm}`;
  const days = ['Sunday','Monday','Tuesday','Wednesday','Thursday','Friday','Saturday'];
  const months = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
  document.getElementById('clock-date').textContent =
    `${days[now.getDay()]} · ${months[now.getMonth()]} ${now.getDate()}`;
}
updateClock();
setInterval(updateClock, 1000);

/* Marquee — measure actual track + content widths and feed them
   to the CSS keyframe via custom properties so the text travels
   the full track width regardless of how long the messages are.
   Pure CSS percentage-based math was unreliable under the parent's
   flex layout (text appeared to disappear before fully exiting). */
function sizeMarquee() {
  const track = document.querySelector('.marquee-track');
  const content = document.querySelector('.marquee-content');
  if (!track || !content) return;
  const trackW = track.clientWidth;
  const contentW = content.scrollWidth;
  // Start: content's left edge at track's right edge.
  // End: content's right edge at track's left edge.
  // Total distance = trackW + contentW.
  content.style.setProperty('--marquee-start', trackW + 'px');
  content.style.setProperty('--marquee-end', (-contentW) + 'px');
  // Restart animation so the new distances take effect.
  content.style.animation = 'none';
  // Force reflow so removing + reapplying actually restarts.
  void content.offsetWidth;
  content.style.animation = '';
}
sizeMarquee();
window.addEventListener('resize', sizeMarquee);

/* ============= Live snapshot ============= */
let firstSnapshotDone = false;
let steadyTimer = null;

/* A cold or provider-down build can return HTTP 200 with current=null
   and an empty daily[] (the snapshot stub). Treat that as "not ready
   yet" so the initial retry loop keeps polling instead of locking the
   channel into an empty render for the whole refresh interval. */
function snapshotUsable(data) {
  return !!(data && data.current && typeof data.current === 'object');
}

async function fetchSnapshot() {
  let usable = false;
  try {
    const res = await fetch('/weather/snapshot', { credentials: 'include' });
    if (!res.ok) throw new Error('snapshot ' + res.status);
    const data = await res.json();
    lastSnapshot = data;
    applySnapshot(data);
    usable = snapshotUsable(data);
  } catch (e) {
    console.warn('snapshot fetch failed:', e);
  } finally {
    // First-snapshot attempt (success or failure) reveals the page so
    // it never stays black indefinitely. We use the awaited-ready
    // pattern so the player webview holds black until the first attempt
    // resolves instead of flashing em-dash placeholders.
    if (!firstSnapshotDone) {
      firstSnapshotDone = true;
      if (typeof window.krevonPageReady === 'function') window.krevonPageReady();
    }
  }
  return usable;
}

function setText(id, txt) {
  const el = document.getElementById(id);
  if (el) el.textContent = (txt === null || txt === undefined || txt === '') ? '—' : txt;
}

/* Map a WMO weather code group → one of our inline SVG icons.
   Day/night variants for clear & partly-clear (moon vs sun); other
   conditions look the same regardless of time-of-day. */
function iconForCode(code, isDay) {
  const c = parseInt(code, 10);
  const night = isDay === false;  // explicit false; undefined → assume day
  if (isNaN(c)) return night ? 'moon' : 'sun';
  if (c <= 1) return night ? 'moon' : 'sun';
  if (c === 2) return night ? 'partly-moon' : 'partly';
  if (c === 3 || c === 45 || c === 48) return 'cloud';
  if ((c >= 51 && c <= 67) || (c >= 80 && c <= 82)) return 'showers';
  if ((c >= 71 && c <= 77) || c === 85 || c === 86) return 'snow';
  if (c >= 95) return 'storm';
  return 'cloud';
}

const ICON_SVG = {
  sun: '<circle cx="32" cy="32" r="14"/><path d="M32 6v8 M32 50v8 M6 32h8 M50 32h8 M14 14l5 5 M45 45l5 5 M14 50l5-5 M45 19l5-5"/>',
  // Crescent moon — the dark side faces lower-right so the lit
  // crescent reads as a left-leaning curve, mirroring how a waxing
  // moon appears in the northern-hemisphere sky.
  moon: '<path d="M40 14 a 20 20 0 1 0 12 36 a 16 16 0 1 1 -12 -36 z"/>',
  partly: '<path d="M18 38a10 10 0 0 1 6-19 14 14 0 0 1 26 6 8 8 0 0 1-2 16H22a6 6 0 0 1-4-3z"/><circle cx="44" cy="20" r="7"/>',
  // Partly cloudy at night: cloud + moon peeking behind upper-right.
  'partly-moon': '<path d="M18 38a10 10 0 0 1 6-19 14 14 0 0 1 26 6 8 8 0 0 1-2 16H22a6 6 0 0 1-4-3z"/><path d="M48 12 a 7 7 0 1 0 4 12 a 5.5 5.5 0 1 1 -4 -12 z"/>',
  cloud: '<path d="M16 38a10 10 0 0 1 8-19 14 14 0 0 1 28 6 8 8 0 0 1-2 16H20a6 6 0 0 1-4-3z"/>',
  showers: '<path d="M18 36a10 10 0 0 1 6-19 14 14 0 0 1 26 6 8 8 0 0 1-2 16H22a6 6 0 0 1-4-3z"/><path d="M22 46l-3 8 M32 46l-3 8 M42 46l-3 8"/>',
  snow: '<path d="M18 36a10 10 0 0 1 6-19 14 14 0 0 1 26 6 8 8 0 0 1-2 16H22a6 6 0 0 1-4-3z"/><path d="M22 48v6 M19 51h6 M32 48v6 M29 51h6 M42 48v6 M39 51h6"/>',
  storm: '<path d="M18 36a10 10 0 0 1 6-19 14 14 0 0 1 26 6 8 8 0 0 1-2 16H22a6 6 0 0 1-4-3z"/><path d="M32 44l-5 8h6l-3 8" fill="currentColor" stroke="none"/>',
};

function applyForecast(daily) {
  if (!Array.isArray(daily) || daily.length === 0) return;
  const days = ['Sun','Mon','Tue','Wed','Thu','Fri','Sat'];
  const months = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
  // Today + next 4 days = 5 cards. Even though slide 1 already shows
  // today's current conditions, anchoring the forecast strip with
  // today keeps the date column readable as a continuous sequence.
  const tail = daily.slice(0, 5);
  const row = document.getElementById('forecast-row');
  if (!row) return;
  const now = new Date();
  const todayKey = now.getFullYear() + '-' + String(now.getMonth() + 1).padStart(2, '0') + '-' + String(now.getDate()).padStart(2, '0');
  // For "today" specifically we honor the current is_day flag so a
  // night reload picks the moon variant; future days are always
  // rendered with day icons since we're showing the daily summary.
  const todayIsNight = (lastSnapshot && lastSnapshot.current && lastSnapshot.current.is_day === false);
  row.innerHTML = tail.map(d => {
    const dt = new Date(d.date + 'T12:00:00');
    const isToday = d.date === todayKey;
    const dayName = isToday ? 'Today' : days[dt.getDay()];
    const dateLabel = months[dt.getMonth()] + ' ' + dt.getDate();
    const icon = iconForCode(d.weather_code, isToday ? !todayIsNight : true);
    // Every temperature on the channel carries its degree sign
    // (2026-12-06; the forecast cards had none).
    const hi = (d.temp_high ?? '—') + '°';
    const lo = (d.temp_low ?? '—') + '°';
    // Escape `cond` before innerHTML — provider-supplied string,
    // unlikely to be hostile but cheap defense in depth.
    // (Code review 2026-05-13 P1 #17.)
    const cond = escapeMarqueeText(d.conditions || '—');
    return `<div class="forecast-day">
      <div class="fd-day">${dayName}</div>
      <div class="fd-date">${dateLabel}</div>
      <svg class="fd-icon" viewBox="0 0 64 64">${ICON_SVG[icon]}</svg>
      <div class="fd-cond">${cond}</div>
      <div class="fd-temps"><span class="fd-hi">${hi}</span><span class="fd-lo">${lo}</span></div>
    </div>`;
  }).join('');
}

function fmtTime12(iso) {
  // Always returns {time, ampm} — never a bare string — so callers
  // can stop branching on `typeof === 'object'`. Failures surface as
  // {time: '—', ampm: ''}. (Code review 2026-05-13 P1 #20.)
  if (!iso) return { time: '—', ampm: '' };
  // iso is local-time-bearing per astral; new Date() handles offset suffix.
  const d = new Date(iso);
  if (isNaN(d.getTime())) return { time: '—', ampm: '' };
  let h = d.getHours();
  const m = String(d.getMinutes()).padStart(2, '0');
  const ampm = h >= 12 ? 'PM' : 'AM';
  h = h % 12 || 12;
  return { time: `${h}:${m}`, ampm };
}

function applyAlmanac(astro) {
  if (!astro || !astro.available) return;
  // Sunrise / Sunset — split time and AM/PM so the AM/PM stays small.
  const sr = fmtTime12(astro.sunrise_iso);
  const ss = fmtTime12(astro.sunset_iso);
  // fmtTime12 always returns {time, ampm} now (P1 #20) — no
  // more typeof-object dance.
  setText('alm-sunrise-time', sr.time);
  setText('alm-sunrise-ampm', sr.ampm);
  setText('alm-sunset-time', ss.time);
  setText('alm-sunset-ampm', ss.ampm);
  setText('alm-daylight', astro.daylight_label);
  setText('alm-moon-name', astro.moon_phase_name);
  if (astro.moon_illumination_pct !== null && astro.moon_illumination_pct !== undefined) {
    setText('alm-moon-illum', astro.moon_illumination_pct + '% illuminated');
  }
  // Redraw the moon SVG to match the actual illumination + waxing/waning.
  drawMoon(astro.moon_phase_age, astro.moon_illumination_pct);
}

/* Build the moon centerpiece SVG procedurally from phase age
   (0-28) + illumination %. The disk is dark navy with a cyan
   illuminated crescent/gibbous overlay. Phase age determines which
   limb is lit:
     0..14 = waxing (right side lit, left side dark)
     14..28 = waning (left side lit, right side dark)
   New (~0/28) = no overlay; Full (~14) = full disk overlay. */
function drawMoon(age, illumPct) {
  const svg = document.getElementById('alm-moon-svg');
  if (!svg) return;
  age = (age ?? 0);
  const pct = (illumPct ?? 0) / 100;  // 0..1 illuminated fraction
  const waxing = age <= 14;
  // Outer disk (dark side)
  const parts = [
    '<circle cx="50" cy="50" r="42" fill="#1a2238" stroke="#79b8ff" stroke-width="1.5"/>',
  ];
  if (pct > 0.02 && pct < 0.98) {
    // Phase shape: a half-disk on the lit side + an ellipse along the
    // terminator. Ellipse width = |1 - 2*pct| * radius. When pct < 0.5
    // the ellipse subtracts from the half-disk (crescent); when pct > 0.5
    // it adds (gibbous).
    const r = 42;
    const ex = Math.abs(1 - 2 * pct) * r;
    const sweepHalf = waxing ? 1 : 0;
    if (pct < 0.5) {
      // Crescent
      parts.push(
        `<path d="M50 ${50-r} a ${r} ${r} 0 1 ${sweepHalf} 0 ${2*r} a ${ex} ${r} 0 1 ${1-sweepHalf} 0 ${-2*r}" fill="#79b8ff" opacity="0.9"/>`
      );
    } else {
      // Gibbous
      parts.push(
        `<path d="M50 ${50-r} a ${r} ${r} 0 1 ${sweepHalf} 0 ${2*r} a ${ex} ${r} 0 1 ${sweepHalf} 0 ${-2*r}" fill="#79b8ff" opacity="0.9"/>`
      );
    }
  } else if (pct >= 0.98) {
    parts.push('<circle cx="50" cy="50" r="42" fill="#79b8ff" opacity="0.9"/>');
  }
  svg.innerHTML = parts.join('');
}

function applySnapshot(s) {
  // Location label drives every slide's header.
  const label = (s.location && s.location.label) || '';
  document.querySelectorAll('[data-bind="location"]').forEach(el => {
    el.textContent = label;
  });

  const c = s.current || {};
  const units = s.units || {};
  // Apply temperature unit (°F / °C) to every stat that displays a
  // temperature so metric mode doesn't leak "°F" labels through.
  const tempUnit = units.temperature || '°F';
  document.querySelectorAll('.unit-temp').forEach(el => {
    el.textContent = tempUnit;
  });

  setText('cc-temp', c.temperature);
  setText('cc-unit', tempUnit);
  setText('cc-conditions', c.conditions);
  setText('cc-feels-like', c.apparent_temperature);
  setText('cc-humidity', c.humidity);
  // Wind: split into number + "mph DIR" so the unit stays small.
  setText('cc-wind', c.wind_speed);
  const windUnit = (units.wind_speed || 'mph') + (c.wind_dir_compass ? ' ' + c.wind_dir_compass : '');
  setText('cc-wind-unit', windUnit);
  setText('cc-pressure', c.pressure_in);
  setText('cc-pressure-unit', units.pressure || 'in');
  setText('cc-dewpoint', c.dew_point);
  // Visibility — Open-Meteo provides it globally, but it's "meaningful" mostly in clear-air
  // contexts. Hide the cell entirely if the provider didn't return one.
  const visCell = document.getElementById('cc-visibility-cell');
  if (visCell) {
    if (c.visibility === null || c.visibility === undefined) {
      visCell.style.display = 'none';
    } else {
      visCell.style.display = '';
      setText('cc-visibility', c.visibility);
      setText('cc-visibility-unit', units.visibility || 'mi');
    }
  }

  // Source attribution.
  const src = document.getElementById('clock-source-name');
  if (src) src.textContent = 'Open-Meteo';

  applyForecast(s.daily);
  applyRegional(s.regional, (s.units && s.units.wind_speed) || 'mph');
  applyAlmanac(s.astronomy);
  applyAlmanacForecast(s.daily, s.tonight);
  applyMarquee(s);
}

/* Bottom marquee: real NWS alerts (US locations) + forecast bites
   drawn from snapshot.daily. The prefix label flips between
   "Hazards · Forecast" when alerts are present and just
   "Forecast" when the area is clean, so the eye knows whether
   there's anything urgent to read.

   Severity gets a color tint:
     Extreme / Severe → warm (amber)  — currently --warm
     Moderate         → accent (cyan) — default
     Minor / Unknown  → muted        — currently --text-muted */
function applyMarquee(s) {
  const content = document.getElementById('marquee-content');
  const prefix = document.getElementById('marquee-prefix');
  if (!content || !prefix) return;

  const alerts = Array.isArray(s.alerts) ? s.alerts : [];
  const daily = Array.isArray(s.daily) ? s.daily : [];
  const segments = [];

  if (alerts.length > 0) {
    prefix.textContent = 'Hazards · Forecast';
    for (const a of alerts) {
      const sev = (a.severity || '').toLowerCase();
      let tone = '';
      if (sev === 'extreme' || sev === 'severe') tone = 'alert-severe';
      else if (sev === 'minor' || sev === 'unknown') tone = 'alert-minor';
      const text = a.headline || a.event;
      segments.push(`<span class="alert ${tone}">⚠ ${escapeMarqueeText(text)}</span>`);
    }
  } else {
    prefix.textContent = 'Forecast';
    segments.push('<span>No active weather alerts for your area.</span>');
  }

  // Forecast bites: today's overnight low + next 3 days hi/cond.
  const days = ['Sun','Mon','Tue','Wed','Thu','Fri','Sat'];
  const today = tonightOf(daily, s.tonight);
  if (today && today.temp_low !== null && today.temp_low !== undefined) {
    segments.push(`<span>Tonight: ${escapeMarqueeText(today.conditions || '')}, low ${today.temp_low}°.</span>`);
  }
  for (let i = 1; i <= Math.min(3, daily.length - 1); i++) {
    const d = daily[i];
    if (!d || d.temp_high === null || d.temp_high === undefined) continue;
    const dt = new Date((d.date || '') + 'T12:00:00');
    const dayName = isNaN(dt.getTime()) ? '' : days[dt.getDay()];
    const label = (i === 1 ? 'Tomorrow' : dayName) || `Day ${i+1}`;
    segments.push(`<span>${label}: ${escapeMarqueeText(d.conditions || '')}, high ${d.temp_high}°.</span>`);
  }

  // Interleave separators between segments.
  const html = segments.join('<span class="sep">◆</span>');
  content.innerHTML = html;
  // Re-measure so the animation distance picks up the new content
  // width.
  sizeMarquee();
}

function escapeMarqueeText(s) {
  return String(s || '')
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

function applyRegional(rows, windUnit) {
  const grid = document.getElementById('regional-grid');
  if (!grid) return;
  if (!Array.isArray(rows) || rows.length === 0) {
    grid.innerHTML = '';
    return;
  }
  // XSS-safe: HTML-escape every operator-supplied string before
  // dropping into innerHTML. `r.name` flows from operator-editable
  // `regional_cities` in main_config.json; even though we trust the
  // operator, defense in depth keeps a malformed config from
  // breaking the channel page rather than just looking weird.
  // (Code review 2026-05-13 P1 #17.)
  grid.innerHTML = rows.slice(0, 4).map(r => {
    const t = (r.temperature ?? '—') + '°';
    const cond = escapeMarqueeText(r.conditions || '—');
    const dir = escapeMarqueeText(r.wind_dir_compass || '');
    const ws = r.wind_speed ?? '—';
    // The server's unit (km/h on a metric box; this said "mph" always
    // until 2026-12-06).
    const wind = (dir ? dir + ' · ' : '') + ws + ' ' + escapeMarqueeText(windUnit || 'mph');
    const cityName = escapeMarqueeText(r.name || '—');
    return `<div class="regional-card">
      <div class="rc-city">${cityName}</div>
      <div class="rc-cond">${cond}</div>
      <div class="rc-wind">${wind}</div>
      <div class="rc-temp">${t}</div>
    </div>`;
  }).join('');
}

/* Fill the almanac's right column (tonight + tomorrow). Tonight is the
   server's own overnight low and conditions (`tonight`, from the hourly
   forecast, 2026-12-06); an older server has only the daily rows, and
   then today's row stands in (its daytime conditions). Tomorrow is
   tomorrow's row's temp_high + conditions. */
function tonightOf(daily, tonight) {
  if (tonight && tonight.temp_low !== null && tonight.temp_low !== undefined) return tonight;
  return (Array.isArray(daily) && daily[0]) || null;
}

function applyAlmanacForecast(daily, tonight) {
  if (!Array.isArray(daily) || daily.length === 0) return;
  const today = tonightOf(daily, tonight) || {};
  const tomorrow = daily[1] || {};
  setText('alm-tonight-low', today.temp_low);
  setText('alm-tonight-cond', today.conditions);
  setText('alm-tomorrow-high', tomorrow.temp_high);
  setText('alm-tomorrow-cond', tomorrow.conditions);
}

/* The server's FIRST snapshot is a ~10s cold upstream build. On a fresh
   launch the channel would otherwise sit blank until it completed — and
   if the viewer tuned away during the build, real data only appeared on
   the SECOND visit (the bug seen on Linux/Mac/Windows). Master now
   prewarms the cache at startup; this is the client-side safety net that
   also covers the Mac player and any window where the cache is still
   cold. Poll on a SHORT cadence until the first usable snapshot lands,
   then settle into the normal 5-min refresh. Bounded so a sustained
   outage doesn't poll forever — after the initial window we fall back to
   the steady interval, which keeps retrying every refresh tick anyway. */
const INITIAL_RETRY_MS = 3000;
const INITIAL_RETRY_MAX = 20;  // ~1 min of fast polling, then settle

function startSteadyRefresh() {
  if (steadyTimer) return;
  steadyTimer = setInterval(fetchSnapshot, SNAPSHOT_REFRESH_MS);
}

let initialTries = 0;
async function primeSnapshot() {
  const usable = await fetchSnapshot();
  initialTries += 1;
  if (usable || initialTries >= INITIAL_RETRY_MAX) {
    startSteadyRefresh();
  } else {
    setTimeout(primeSnapshot, INITIAL_RETRY_MS);
  }
}
primeSnapshot();

/* ============= Live Radar ============= */
let radarMap = null;
let radarHost = null;
let radarFrames = [];
let radarIdx = 0;
let radarTimer = null;
let radarNowIndex = -1;
let radarRefreshTimer = null;
// RainViewer expires past frames after ~2h and the nowcast window
// rolls continuously. Krevon stations run for days — without a
// periodic re-fetch of weather-maps.json, every tile starts 404-ing
// somewhere around the 2h mark. 10-minute refresh interval matches
// RainViewer's 10-min frame cadence + their cache-buster pattern.
const RADAR_REFRESH_INTERVAL_MS = 10 * 60 * 1000;

async function ensureRadarReady() {
  if (radarMap) {
    radarMap.invalidateSize();
    return;
  }
  if (typeof L === 'undefined') {
    document.getElementById('radar-unavailable').classList.add('show');
    return;
  }
  try {
    radarMap = L.map('radar-map', {
      center: [39.7684, -86.1581],
      zoom: 7,
      zoomControl: false,
      attributionControl: false,
      dragging: false,
      scrollWheelZoom: false,
      doubleClickZoom: false,
      boxZoom: false,
      keyboard: false,
      touchZoom: false,
      inertia: false,
    });

    // Self-hosted Natural Earth vector outlines. Two layers:
    //   - countries.geojson: every country worldwide (50m simplified)
    //   - admin1.geojson: US states + major-country provinces (50m)
    // Together they give clean global coverage — the radar works
    // anywhere on Earth without per-region asset swaps.
    fetch('/static/weather/geo/countries.geojson')
      .then(r => r.json())
      .then(geo => {
        L.geoJSON(geo, {
          style: {
            color: 'rgba(121,184,255,0.85)',
            weight: 1.8,
            opacity: 1,
            fillColor: 'rgba(121,184,255,0.05)',
            fillOpacity: 1,
          },
          interactive: false,
        }).addTo(radarMap);
      })
      .catch(e => console.warn('countries fetch failed:', e));
    fetch('/static/weather/geo/admin1.geojson')
      .then(r => r.json())
      .then(geo => {
        L.geoJSON(geo, {
          style: {
            color: 'rgba(121,184,255,0.55)',
            weight: 1.1,
            opacity: 1,
            fill: false,
          },
          interactive: false,
        }).addTo(radarMap);
      })
      .catch(e => console.warn('admin1 fetch failed:', e));

    // Snapshot-resolved cities driven by the operator's lat/lon.
    // First entry is the home (primary) location; the rest are the
    // top regional cities by population within the radar view.
    // Fallback to a single home marker if snapshot hasn't arrived
    // yet — radar still renders, just with one label.
    let radarCities = (lastSnapshot && Array.isArray(lastSnapshot.radar_cities))
      ? lastSnapshot.radar_cities
      : [{ name: 'Home', lat: 39.7684, lon: -86.1581, primary: true }];
    if (lastSnapshot && lastSnapshot.location) {
      // Recenter map on operator location once we have it.
      radarMap.setView([lastSnapshot.location.latitude, lastSnapshot.location.longitude], 7);
    }
    // Tier-driven dot + label sizing. tier 1 = home (white, bold,
    // largest), tier 2 = major regional cities (cyan, bold), tier 3
    // = standard regional (smaller, lighter).
    const TIER = {
      1: { dot: 6, cls: 'city-label--primary', charW: 10, h: 22 },
      2: { dot: 5, cls: 'city-label--major',   charW: 9,  h: 20 },
      3: { dot: 3, cls: '',                    charW: 7,  h: 16 },
    };
    const placedLabels = [];  // for collision avoidance pass below
    radarCities.forEach(city => {
      const tier = TIER[city.tier] || TIER[3];
      const color = city.primary ? '#ffffff' : '#79b8ff';
      L.circleMarker([city.lat, city.lon], {
        radius: tier.dot,
        color,
        fillColor: color,
        fillOpacity: 1,
        weight: 0,
        interactive: false,
      }).addTo(radarMap);

      // Escape city.name before injecting into the divIcon html —
      // server-resolved from the global cities dataset, but defense
      // in depth is cheap. (Code review 2026-05-13 P1 #17.)
      const label = L.marker([city.lat, city.lon], {
        icon: L.divIcon({
          className: 'city-label-wrap',
          html: `<span class="city-label ${tier.cls}">${escapeMarqueeText(city.name)}</span>`,
          iconSize: [0, 0],
          iconAnchor: [-10, 8],
        }),
        interactive: false,
        keyboard: false,
      }).addTo(radarMap);
      placedLabels.push({ label, city, tier });
    });

    // Collision avoidance: after Leaflet finishes laying everything
    // out, walk labels in priority order (tier 1 first, then by
    // population) and hide any whose screen bbox overlaps a
    // higher-priority label already placed. Solves the residual
    // overlap cases that geographic min-separation can't handle —
    // long names placed far apart in lat/lon can still collide in
    // pixels at this zoom level.
    setTimeout(() => deconflictLabels(radarMap, placedLabels), 50);

    await refreshRadarFrames();
    startRadarAnimation();
    // Schedule the periodic refresh AFTER first successful init so
    // we don't accumulate timers on failed retries. clearTimeout
    // first in case ensureRadarReady is somehow called twice.
    if (radarRefreshTimer) { clearTimeout(radarRefreshTimer); }
    radarRefreshTimer = setInterval(() => {
      refreshRadarFrames().catch(e => console.warn('Radar refresh failed:', e));
    }, RADAR_REFRESH_INTERVAL_MS);
  } catch (e) {
    console.warn('Radar init failed:', e);
    document.getElementById('radar-unavailable').classList.add('show');
  }
}

// Re-fetch weather-maps.json + rebuild radarFrames. Called on first
// init and then every RADAR_REFRESH_INTERVAL_MS so long-running
// channel sessions don't decay into all-404 tiles. Animation keeps
// running off whatever's in radarFrames at any given moment — a
// successful refresh transparently replaces the timeline; a failed
// refresh leaves the old (eventually-stale) frames in place so the
// loop doesn't go blank.
async function refreshRadarFrames() {
  const res = await fetch('https://api.rainviewer.com/public/weather-maps.json');
  if (!res.ok) throw new Error('rainviewer fetch failed: ' + res.status);
  const data = await res.json();
  radarHost = data.host;
  // Past + nowcast in one timeline. All of the past (RainViewer keeps
  // ~2 hours, 10 min apart): the last three alone covered only 20
  // minutes, and the nowcast frames that were to follow them no longer
  // come (2026-12-06).
  const past = (data.radar && data.radar.past) || [];
  const future = (data.radar && data.radar.nowcast) || [];
  const nextFrames = past.concat(future);
  if (!nextFrames.length) throw new Error('no radar frames available');
  radarFrames = nextFrames;
  // Track where "now" sits in the combined timeline so the timeline
  // marker + label can call it out.
  radarNowIndex = past.length - 1;  // last past frame ≈ now
  // Keep radarIdx in-bounds if the new frame list is shorter than
  // the previous one (rare but possible if RainViewer trims past).
  if (radarIdx >= radarFrames.length) { radarIdx = 0; }
  buildRadarLayers();

  const fmt = ts => new Date(ts * 1000).toLocaleTimeString('en-US', {hour: 'numeric', minute: '2-digit'});
  const startEl = document.getElementById('radar-time-start');
  const endEl = document.getElementById('radar-time-end');
  if (startEl) { startEl.textContent = fmt(radarFrames[0].time); }
  if (endEl) {
    endEl.textContent = future.length
      ? fmt(radarFrames[radarFrames.length - 1].time) + ' · +' + Math.round((radarFrames[radarFrames.length - 1].time - past[past.length - 1].time) / 60) + 'm'
      : fmt(radarFrames[radarFrames.length - 1].time) + ' · NOW';
  }
}

function deconflictLabels(map, entries) {
  // entries: [{ label: L.Marker, city: {tier, primary, ...}, tier: {charW, h, ...} }, ...]
  // Sort priority: tier asc (primary first), then primary>others within tier.
  // We don't have pop data on the client to break ties precisely, but
  // the snapshot already returns cities sorted by population within
  // each tier, so original order is a sane secondary sort.
  const order = entries
    .map((e, i) => ({ e, i }))
    .sort((a, b) => (a.e.city.tier - b.e.city.tier) || (a.i - b.i));

  const placed = [];
  for (const { e } of order) {
    const el = e.label.getElement();
    if (!el) continue;
    const pt = map.latLngToContainerPoint(e.label.getLatLng());
    const nameLen = (e.city.name || '').length;
    // Bbox anchored from the dot using iconAnchor [-10, 8] = text
    // sits 10px to the right of and 8px below the dot. CharW + h
    // tuned per tier; padding adds a small visual breathing buffer
    // so labels don't kiss edge-to-edge.
    const pad = 10;
    const bbox = {
      x: pt.x + 10 - pad,
      y: pt.y + 4 - pad,
      w: nameLen * e.tier.charW + pad * 2,
      h: e.tier.h + pad * 2,
    };
    const overlaps = placed.some(p =>
      bbox.x < p.x + p.w &&
      bbox.x + bbox.w > p.x &&
      bbox.y < p.y + p.h &&
      bbox.y + bbox.h > p.y
    );
    if (overlaps) {
      el.style.display = 'none';
    } else {
      placed.push(bbox);
    }
  }
}

// One tile layer per picture, all loaded up front and shown one at a
// time by opacity, so a picture is on screen only once its tiles are
// here (adding a fresh layer each tick left the map blank while its
// tiles loaded; 2026-12-06).
let radarLayers = [];

function buildRadarLayers() {
  if (!radarMap) return;
  for (const layer of radarLayers) radarMap.removeLayer(layer);
  radarLayers = radarFrames.map(frame => L.tileLayer(
    `${radarHost}${frame.path}/256/{z}/{x}/{y}/4/1_1.png`,
    { opacity: 0 }
  ).addTo(radarMap));
}

// Frame timing: the two hours play at 0.7 s a picture and hold 2 s on
// the newest, so the whole loop (~10.4 s for 13 pictures) fits in the
// radar's 12-s turn; the marker glides between pictures and jumps
// back to the start instead of gliding backwards.
const RADAR_FRAME_MS = 700;
const RADAR_HOLD_MS = 2000;

function startRadarAnimation() {
  if (radarTimer) clearTimeout(radarTimer);
  if (!radarLayers.length) buildRadarLayers();
  radarIdx = 0;
  let shown = -1;
  function tick() {
    if (shown >= 0 && radarLayers[shown]) radarLayers[shown].setOpacity(0);
    if (radarIdx >= radarFrames.length) radarIdx = 0;
    if (radarLayers[radarIdx]) radarLayers[radarIdx].setOpacity(0.85);
    shown = radarIdx;

    const pct = radarFrames.length > 1
      ? (radarIdx / (radarFrames.length - 1)) * 100
      : 0;
    const progress = document.getElementById('radar-progress');
    const marker = document.getElementById('radar-marker');
    const wrap = radarIdx === 0;
    for (const el of [progress, marker]) el.style.transition = wrap ? 'none' : '';
    progress.style.width = pct + '%';
    marker.style.left = pct + '%';

    const last = radarIdx === radarFrames.length - 1;
    radarIdx = (radarIdx + 1) % radarFrames.length;
    radarTimer = setTimeout(tick, last ? RADAR_HOLD_MS : RADAR_FRAME_MS);
  }
  tick();
}
