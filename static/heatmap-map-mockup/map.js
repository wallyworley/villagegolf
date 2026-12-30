/* MOCKUP for review: the heat map on a real map, linked from /heatmap.
   Reads the signed-in /api/heatmap summary and /api/heatmap/cell for the chosen
   day, time block, and group size, then places each course on The Villages'
   public map using the app's course catalog from /api/courses. All upstream
   text is set with textContent. */
(() => {
  'use strict';

  const PARTY_KEY = 'vf.heatmap.party';
  const RES0 = 0.0012182840349851034;  // PUBLICMAP26 resolution at zoom 0 (see experience.js)
  const TILE_URL = 'https://arc7.thevillages.com/arcgis/rest/services/PUBLICMAP26/MapServer/tile/{z}/{y}/{x}';
  const AREA_ZOOM_MAX = 2.5;   // at or below this zoom, show area bubbles
  const LABEL_ZOOM = 4;        // at or above this zoom, show course names
  const SAME_SPOT_DEGREES = 0.0006;  // about 60 meters: courses that share a starter building
  const SAME_SPOT_GAP = 34;    // pixels between the pins of courses that share a spot
  const COURSE_GREEN_MIN_TIMES = 3;
  const AREA_GREEN_SHARE = 0.5;
  const SHORT_BLOCK = {
    'early-morning': '7-9 AM', 'mid-morning': '9-11 AM', 'late-morning': '11 AM-1 PM',
    'early-afternoon': '1-3 PM', 'late-afternoon': '3-5 PM',
  };

  const state = {
    summary: null, courses: [], party: 2, date: null, block: null,
    cells: new Map(), current: null, token: 0, map: null, layer: null, me: null,
  };

  const $ = (id) => document.getElementById(id);
  const el = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  };
  const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;

  function norm(value) {
    return String(value || '').toLowerCase()
      .replace(/&/g, ' and ')
      .replace(/\b(the|golf|course|country|club|executive|championship)\b/g, ' ')
      .replace(/[^a-z0-9]+/g, ' ').trim().replace(/\s+/g, ' ');
  }

  // The tee sheet has two lists: Championship, and Executive with Pitch & Putt.
  const sheetType = (course) => (course.course_type === 'Championship' ? 'Championship' : 'Executive');

  function matchCourse(name, type) {
    const n = norm(name);
    const pool = state.courses.filter((c) => sheetType(c) === type);
    const exact = pool.filter((c) => norm(c.name) === n || c.aliases.some((a) => norm(a) === n));
    if (exact.length === 1) return exact[0];
    if (n.length < 4) return null;
    let best = null;
    let bestLen = -1;
    pool.forEach((c) => {
      [c.name, ...c.aliases].map(norm).forEach((candidate) => {
        if ((candidate.includes(n) || n.includes(candidate)) && candidate.length > bestLen) {
          best = c;
          bestLen = candidate.length;
        }
      });
    });
    return best;
  }

  // ── Map ──────────────────────────────────────────────────────────────────
  function makeMap() {
    const crs = L.extend({}, L.CRS.Earth, {
      code: 'ESRI:PUBLICMAP26',
      projection: L.Projection.LonLat,
      transformation: new L.Transformation(1, 400, -1, 400),
      scale: (zoom) => Math.pow(2, zoom) / RES0,
      zoom: (scale) => Math.log(scale * RES0) / Math.LN2,
      infinite: false,
      wrapLng: undefined,
    });
    const map = L.map('map', {
      crs, minZoom: 0.5, maxZoom: 9, zoomSnap: 0.5, zoomControl: true,
      maxBounds: [[28.40, -82.60], [29.25, -81.40]], maxBoundsViscosity: 0.8,
    });
    L.tileLayer(TILE_URL, {
      tileSize: 256, minZoom: 0, maxZoom: 10, noWrap: true, keepBuffer: 4,
      bounds: [[28.445, -82.326], [29.185, -81.625]], attribution: 'Map: The Villages',
    }).addTo(map);
    map.fitBounds(L.latLngBounds(state.courses.map((c) => [c.latitude, c.longitude])), { padding: [16, 16] });
    map.on('zoomend', draw);
    state.map = map;
  }

  function courseStatus(fits, loaded, past) {
    if (past || !loaded) return past ? 'past' : 'unknown';
    if (fits >= COURSE_GREEN_MIN_TIMES) return 'green';
    if (fits >= 1) return 'yellow';
    return 'red';
  }

  // Joins the cell detail to course locations: every course gets a status.
  function placed() {
    const cell = state.current;
    if (!cell) return { courses: [], unmatched: [] };
    const missing = new Set(cell.missing || []);
    const past = cell.status === 'past';
    const byId = new Map();
    const unmatched = [];
    (cell.courses || []).forEach((group) => {
      const course = matchCourse(group.name, group.course_type);
      if (!course) { unmatched.push(group); return; }
      const entry = byId.get(course.id) || { course, times: [] };
      entry.times = entry.times.concat(group.times);
      byId.set(course.id, entry);
    });
    const courses = state.courses.map((course) => {
      const entry = byId.get(course.id) || { course, times: [] };
      const loaded = cell.has_data && !missing.has(sheetType(course));
      return { ...entry, fits: entry.times.length, status: courseStatus(entry.times.length, loaded, past) };
    });
    return { courses, unmatched };
  }

  function areaSummaries(courses) {
    const areas = new Map();
    courses.forEach((entry) => {
      const key = entry.course.band || 'Other';
      if (!areas.has(key)) areas.set(key, []);
      areas.get(key).push(entry);
    });
    return [...areas].map(([name, list]) => {
      const loaded = list.filter((e) => e.status !== 'unknown' && e.status !== 'past');
      const withRoom = list.filter((e) => e.fits > 0).length;
      const past = list.every((e) => e.status === 'past');
      let status = 'unknown';
      if (past) status = 'past';
      else if (loaded.length) {
        if (withRoom >= Math.max(1, Math.ceil(loaded.length * AREA_GREEN_SHARE))) status = 'green';
        else if (withRoom > 0) status = 'yellow';
        else status = loaded.length === list.length ? 'red' : 'unknown';
      }
      const lat = list.reduce((s, e) => s + e.course.latitude, 0) / list.length;
      const lon = list.reduce((s, e) => s + e.course.longitude, 0) / list.length;
      return { name, list, withRoom, status, lat, lon };
    });
  }

  // Courses that share a starter building sit side by side, never stacked.
  function pinOffsets(courses) {
    const spots = [];
    courses.forEach(({ course }) => {
      const spot = spots.find((s) => Math.abs(s[0].latitude - course.latitude) < SAME_SPOT_DEGREES
        && Math.abs(s[0].longitude - course.longitude) < SAME_SPOT_DEGREES);
      if (spot) spot.push(course); else spots.push([course]);
    });
    const offsets = new Map();
    spots.forEach((spot) => spot.forEach((course, i) => offsets.set(course.id, (i - (spot.length - 1) / 2) * SAME_SPOT_GAP)));
    return offsets;
  }

  function draw() {
    if (!state.map) return;
    if (state.layer) state.layer.remove();
    const group = L.layerGroup();
    const { courses, unmatched } = placed();
    const zoom = state.map.getZoom();
    if (zoom <= AREA_ZOOM_MAX) {
      areaSummaries(courses).forEach((area) => {
        const box = el('div', `area ${area.status}`);
        const count = el('span', 'area-count');
        count.appendChild(el('b', null, String(area.withRoom)));
        count.appendChild(document.createTextNode(` of ${area.list.length} courses`));
        box.appendChild(count);
        box.appendChild(el('span', 'area-name', area.name));
        const marker = L.marker([area.lat, area.lon], {
          icon: L.divIcon({ className: 'area-icon', html: box, iconSize: [0, 0], iconAnchor: [0, 0] }),
          title: `${area.name}: ${area.withRoom} of ${area.list.length} courses have room`, keyboard: true,
        });
        marker.on('click', () => {
          // An area's courses can span more than one screen, so always zoom
          // past the bubble level even when the whole area no longer fits.
          const bounds = L.latLngBounds(area.list.map((e) => [e.course.latitude, e.course.longitude]));
          const fit = state.map.getBoundsZoom(bounds, false, L.point(40, 40));
          state.map.setView(bounds.getCenter(), Math.min(5, Math.max(fit, AREA_ZOOM_MAX + 0.5)));
        });
        group.addLayer(marker);
      });
      $('map-key').textContent = 'Courses with room in each area';
      $('map-hint').textContent = 'Tap an area or zoom in to see each course.';
    } else {
      // Gray pins first so colored pins sit on top where they overlap.
      const offsets = pinOffsets(courses);
      const order = { unknown: 0, past: 0, red: 1, yellow: 2, green: 3 };
      courses.slice().sort((a, b) => order[a.status] - order[b.status]).forEach((entry) => {
        const pin = el('div', `pin ${entry.status} ${sheetType(entry.course).toLowerCase()}`, entry.fits ? String(entry.fits) : '');
        const shift = offsets.get(entry.course.id);
        if (zoom >= LABEL_ZOOM) {
          const label = entry.fits ? `${entry.course.name}: ${plural(entry.fits, 'time', 'times')}` : entry.course.name;
          pin.appendChild(el('span', `pin-label${shift < 0 ? ' left' : ''}`, label));
        }
        const marker = L.marker([entry.course.latitude, entry.course.longitude], {
          icon: L.divIcon({ className: 'pin-icon', html: pin, iconSize: [0, 0], iconAnchor: [-shift, 0] }),
          title: `${entry.course.name} (${entry.course.course_type}): ${plural(entry.fits, 'time fits', 'times fit')}`,
          keyboard: true, riseOnHover: true,
        });
        marker.on('click', () => openCourse(entry));
        group.addLayer(marker);
      });
      $('map-key').textContent = 'Open tee times at each course';
      $('map-hint').textContent = (zoom >= LABEL_ZOOM ? '' : 'Zoom in more to see course names. ')
        + 'Round pins are Executive and Pitch & Putt courses, square pins are Championship.';
    }
    if (state.me) group.addLayer(state.me);
    group.addTo(state.map);
    state.layer = group;
    renderUnmatched(unmatched);
  }

  function renderUnmatched(list) {
    const box = $('unmatched');
    const ul = $('unmatched-list');
    ul.replaceChildren();
    list.forEach((g) => ul.appendChild(el('li', null, `${g.name} (${g.course_type}): ${plural(g.times.length, 'time', 'times')}`)));
    box.hidden = !list.length;
    const total = state.current ? (state.current.courses || []).length : 0;
    $('map-total').textContent = list.length
      ? `${total - list.length} of the ${plural(total, 'course', 'courses')} with room are on the map. Not on the map: ${list.map((g) => g.name).join(', ')}.`
      : '';
  }

  function openCourse(entry) {
    const day = state.summary.days.find((d) => d.date === state.date);
    const block = state.summary.blocks.find((b) => b.key === state.block);
    $('detail-kicker').textContent = `${day.relative ? `${day.relative}, ` : ''}${day.label} · ${block.label}, ${block.hours}`;
    $('detail-title').textContent = `${entry.course.name} (${entry.course.course_type})`;
    const sub = [entry.course.band];
    if (entry.status === 'unknown') sub.push(`${entry.course.course_type} times haven't loaded for this day yet.`);
    else if (entry.status === 'past') sub.push('This time block has already passed.');
    else if (!entry.fits) sub.push(`No time here fits ${plural(state.party, 'golfer', 'golfers')} in this block.`);
    else sub.push(`${plural(entry.fits, 'time fits', 'times fit')} ${plural(state.party, 'golfer', 'golfers')}.`);
    $('detail-sub').textContent = sub.filter(Boolean).join(' · ');
    const list = $('detail-times');
    list.replaceChildren();
    entry.times.slice().sort((a, b) => a.time.localeCompare(b.time)).forEach((slot) => {
      const chip = el('li', 'time-chip');
      chip.appendChild(el('span', 'chip-time', slot.display_time));
      chip.appendChild(el('span', 'chip-spots', `${slot.spots} open`));
      if (slot.detail) chip.appendChild(el('span', 'chip-detail', slot.detail));
      list.appendChild(chip);
    });
    const dialog = $('detail');
    if (typeof dialog.showModal === 'function') { if (!dialog.open) dialog.showModal(); } else dialog.setAttribute('open', '');
  }

  // ── Picker and data ──────────────────────────────────────────────────────
  function renderPicker() {
    const data = state.summary;
    const picker = $('picker');
    picker.replaceChildren(el('div'));
    data.days.forEach((day) => {
      const head = el('div', 'picker-head');
      head.appendChild(el('span', day.relative ? 'rel' : null, day.relative || day.weekday));
      head.appendChild(el('span', null, day.month_day));
      picker.appendChild(head);
    });
    data.blocks.forEach((block) => {
      picker.appendChild(el('div', 'picker-row', SHORT_BLOCK[block.key] || block.short));
      data.days.forEach((day) => {
        const cell = day.cells[block.key][String(state.party)];
        const text = cell.status === 'past' ? 'Past' : cell.status === 'unknown' ? '–' : cell.status === 'red' ? '0' : String(cell.courses);
        const chip = el('button', `chip ${cell.status}`, text);
        chip.type = 'button';
        chip.setAttribute('role', 'gridcell');
        chip.setAttribute('aria-selected', String(day.date === state.date && block.key === state.block));
        chip.setAttribute('aria-label', `${day.relative || day.weekday} ${day.month_day}, ${block.label} ${block.hours}: ${plural(cell.courses, 'course', 'courses')} with room`);
        chip.addEventListener('click', () => select(day.date, block.key));
        picker.appendChild(chip);
      });
    });
  }

  function defaultSelection() {
    const data = state.summary;
    // A day and time chosen on the grid (/heatmap/map?date=...&block=...).
    const params = new URLSearchParams(window.location.search);
    const askedDate = params.get('date');
    const askedBlock = params.get('block');
    if (data.days.some((d) => d.date === askedDate) && data.blocks.some((b) => b.key === askedBlock)) {
      return [askedDate, askedBlock];
    }
    const next = data.next_green && data.next_green[String(state.party)];
    if (next) return [next.date, next.block];
    for (const day of data.days) {
      for (const block of data.blocks) {
        if (day.cells[block.key][String(state.party)].courses > 0) return [day.date, block.key];
      }
    }
    return [data.days[0].date, data.blocks[0].key];
  }

  async function select(date, block) {
    state.date = date;
    state.block = block;
    renderPicker();
    const day = state.summary.days.find((d) => d.date === date);
    const blockInfo = state.summary.blocks.find((b) => b.key === block);
    const summaryCell = day.cells[block][String(state.party)];
    const caption = $('caption');
    caption.replaceChildren(
      document.createTextNode(`${day.relative || day.weekday}, ${day.month_day} · ${blockInfo.label}, ${blockInfo.hours}`),
      el('span', 'muted', summaryCell.status === 'past' ? ' · already past'
        : ` · ${plural(summaryCell.courses, 'course has', 'courses have')} room for ${plural(state.party, 'golfer', 'golfers')}`
          + (day.has_data && !day.complete ? ' (partly loaded)' : '')),
    );
    const key = `${date}|${block}|${state.party}`;
    const token = ++state.token;
    let cell = state.cells.get(key);
    if (!cell) {
      try {
        const query = new URLSearchParams({ date, block, party: String(state.party) });
        const response = await fetch(`/api/heatmap/cell?${query}`, { headers: { Accept: 'application/json' }, cache: 'no-store' });
        if (response.status === 401) { location.replace('/'); return; }
        cell = await response.json();
        if (!response.ok || !cell.success) throw new Error(cell.error || 'bad response');
        state.cells.set(key, cell);
      } catch (e) {
        if (token === state.token) $('map-hint').textContent = "Couldn't load these courses. Pick the time again.";
        return;
      }
    }
    if (token !== state.token) return;
    state.current = { ...cell, status: summaryCell.status };
    draw();
  }

  function setParty(value) {
    state.party = value;
    try { localStorage.setItem(PARTY_KEY, String(value)); } catch (e) { /* private mode */ }
    document.querySelectorAll('.party-buttons button').forEach((b) => b.setAttribute('aria-pressed', String(Number(b.dataset.party) === value)));
    select(state.date, state.block);
  }

  function locate() {
    if (!navigator.geolocation) { $('map-hint').textContent = "This browser can't share your location."; return; }
    $('map-hint').textContent = 'Finding you. Your location stays on this phone.';
    navigator.geolocation.getCurrentPosition((pos) => {
      const here = [pos.coords.latitude, pos.coords.longitude];
      if (state.me) state.me.remove();
      state.me = L.marker(here, { icon: L.divIcon({ className: '', html: '<div class="me-dot"></div>', iconSize: [18, 18] }), title: 'You are here', interactive: false });
      state.map.setView(here, Math.max(state.map.getZoom(), 4.5));
      draw();
    }, () => { $('map-hint').textContent = "Couldn't get your location. Check that location is allowed for this site."; },
    { enableHighAccuracy: false, timeout: 10000, maximumAge: 300000 });
  }

  async function start() {
    try {
      const saved = Number(localStorage.getItem(PARTY_KEY));
      if (saved >= 1 && saved <= 4) state.party = saved;
    } catch (e) { /* private mode */ }
    document.querySelectorAll('.party-buttons button').forEach((b) => {
      b.setAttribute('aria-pressed', String(Number(b.dataset.party) === state.party));
      b.addEventListener('click', () => setParty(Number(b.dataset.party)));
    });
    $('locate').addEventListener('click', locate);
    const dialog = $('detail');
    dialog.addEventListener('click', (event) => { if (event.target === dialog) dialog.close(); });
    try {
      const response = await fetch('/api/heatmap', { cache: 'no-store' });
      if (response.status === 401) { location.replace('/'); return; }
      const [summary, courses] = await Promise.all([
        response.json(),
        fetch('/api/courses', { cache: 'no-store' }).then((r) => r.json()),
      ]);
      if (!summary.success || !courses.success) throw new Error('bad summary');
      state.summary = summary;
      state.courses = courses.courses;
    } catch (e) {
      $('caption').textContent = "Couldn't load open times. Reload the page.";
      return;
    }
    makeMap();
    const [date, block] = defaultSelection();
    select(date, block);
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
  else start();
})();
