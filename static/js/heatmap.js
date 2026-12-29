/* Open-tee-time heat map for signed-in golfers. Reads the cached summary from /api/heatmap and
   one day and time block from /api/heatmap/cell. It never books; booking links
   go to the booking page, and an ended session goes to the sign-in page. All upstream text is set with textContent. */
(() => {
  'use strict';

  const PARTY_KEY = 'vf.heatmap.party';
  const POLL_REFRESHING_MS = 15000;
  const POLL_IDLE_MS = 300000;
  const STATUS_WORDS = {
    green: 'plenty of choice', yellow: 'limited choice', red: 'nothing fits your group',
    unknown: 'not loaded yet', past: 'already past',
  };
  const state = { data: null, party: 2, timer: null, loadedAt: 0, detailToken: 0 };

  const $ = (id) => document.getElementById(id);
  const el = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  };
  const plural = (count, one, many) => `${count} ${count === 1 ? one : many}`;
  const dayName = (day) => (day.relative ? `${day.relative}, ${day.label}` : day.label);

  function readParty() {
    try {
      const value = Number(localStorage.getItem(PARTY_KEY));
      return value >= 1 && value <= 4 ? value : null;
    } catch (e) {
      return null;
    }
  }

  function saveParty(value) {
    try { localStorage.setItem(PARTY_KEY, String(value)); } catch (e) { /* private mode */ }
  }

  function setParty(value) {
    state.party = value;
    document.querySelectorAll('.party-buttons button').forEach((button) => {
      button.setAttribute('aria-pressed', String(Number(button.dataset.party) === value));
    });
    render();
  }

  function schedule(ms) {
    clearTimeout(state.timer);
    state.timer = setTimeout(load, ms);
  }

  async function load() {
    try {
      const response = await fetch('/api/heatmap', { headers: { Accept: 'application/json' }, cache: 'no-store' });
      if (response.status === 401) { location.replace('/'); return; }
      const data = await response.json();
      if (!response.ok || !data.success) throw new Error('bad response');
      state.data = data;
      state.loadedAt = Date.now();
      render();
      schedule(data.refresh && data.refresh.running ? POLL_REFRESHING_MS : POLL_IDLE_MS);
    } catch (e) {
      if (!state.data) {
        renderNext('Open times', "Couldn't load open times", 'Check your connection, then reload the page.');
      }
      $('status').textContent = "Couldn't reach Village Fairways. Trying again shortly.";
      schedule(POLL_REFRESHING_MS * 2);
    }
  }

  function anyData(data) {
    return data.days.some((day) => day.has_data);
  }

  function render() {
    const data = state.data;
    if (!data) return;
    renderStatus(data);
    renderNextCard(data);
    renderGrid(data);
  }

  function renderStatus(data) {
    const parts = [];
    if (data.updated_label) {
      const age = data.age_minutes;
      const ago = age === null || age === undefined ? '' : age < 1 ? ' (just now)' : ` (${plural(age, 'minute', 'minutes')} ago)`;
      parts.push(`Updated ${data.updated_label}${ago}.`);
    }
    const refresh = data.refresh || {};
    if (refresh.running) {
      parts.push(refresh.total ? `Refreshing now: ${refresh.done} of ${refresh.total} loaded.` : 'Refreshing now.');
    } else if (refresh.note) {
      parts.push(refresh.note);
    }
    if (!data.configured && !anyData(data)) {
      parts.length = 0;
      parts.push("Open times aren't available yet.");
    }
    $('status').textContent = parts.join(' ');
  }

  function renderNext(kicker, title, sub, action) {
    const card = $('next-card');
    card.replaceChildren(el('p', 'next-kicker', kicker), el('p', 'next-title', title));
    if (sub) card.appendChild(el('p', 'next-sub', sub));
    if (action) card.appendChild(action);
  }

  function renderNextCard(data) {
    const party = state.party;
    const kicker = `Next green window for ${plural(party, 'golfer', 'golfers')}`;
    const next = data.next_green && data.next_green[String(party)];
    if (next) {
      const button = el('button', 'next-action', 'See courses');
      button.type = 'button';
      button.addEventListener('click', () => {
        const day = data.days.find((d) => d.date === next.date);
        const block = data.blocks.find((b) => b.key === next.block);
        if (day && block) openDetail(day, block);
      });
      const title = next.relative ? `${next.relative}, ${next.label}` : next.label;
      const sub = `${next.block_label}, ${next.hours}. ${plural(next.courses, 'course', 'courses')}, ${plural(next.times, 'tee time', 'tee times')}.`;
      renderNext(kicker, title, sub, button);
    } else if (anyData(data)) {
      renderNext(kicker, 'No green window in the days shown',
        `Nothing has 15 or more courses with room for ${plural(party, 'golfer', 'golfers')}. Yellow boxes still have 1 to 14 courses with room.`);
    } else if (!data.configured) {
      renderNext(kicker, "Open times aren't available yet", 'You can still search tee times on the booking page.');
    } else if (data.refresh && !data.refresh.running && data.refresh.note) {
      renderNext(kicker, "Open times aren't loaded yet", data.refresh.note);
    } else {
      renderNext(kicker, 'Open times are loading', 'The first update takes about two minutes. This page updates by itself.');
    }
  }

  function renderGrid(data) {
    const head = $('heat-head');
    head.replaceChildren(head.firstElementChild);
    data.days.forEach((day) => {
      const th = el('th', 'day');
      th.scope = 'col';
      // Two short lines fit a phone column: "Tomorrow" or "Wed", then "Nov 25".
      th.appendChild(el('span', day.relative ? 'day-rel' : 'day-top', day.relative || day.weekday));
      th.appendChild(el('span', 'day-label', day.month_day));
      if (day.has_data && !day.complete) th.appendChild(el('span', 'day-note', 'Partly loaded'));
      else if (day.as_of_label) th.appendChild(el('span', 'day-note', `as of ${day.as_of_label}`));
      head.appendChild(th);
    });

    const body = $('heat-body');
    body.replaceChildren();
    data.blocks.forEach((block) => {
      const row = el('tr');
      const rowHead = el('th', 'block');
      rowHead.scope = 'row';
      rowHead.appendChild(el('span', 'block-name', block.label));
      rowHead.appendChild(el('span', 'block-hours', block.short));
      row.appendChild(rowHead);
      data.days.forEach((day) => row.appendChild(renderCell(day, block)));
      body.appendChild(row);
    });
  }

  function renderCell(day, block) {
    const party = state.party;
    const cell = day.cells[block.key][String(party)];
    const td = el('td');
    const label = `${dayName(day)}, ${block.label} ${block.hours}: ${STATUS_WORDS[cell.status] || cell.status}.` +
      (cell.courses ? ` ${plural(cell.courses, 'course', 'courses')}, ${plural(cell.times, 'tee time', 'tee times')} for ${plural(party, 'golfer', 'golfers')}.` : '');
    const interactive = cell.courses > 0 && (cell.status === 'green' || cell.status === 'yellow');
    const box = el(interactive ? 'button' : 'div', `cell ${cell.status}`);
    box.setAttribute('aria-label', label);
    if (interactive) {
      box.type = 'button';
      box.appendChild(el('span', 'cell-count', String(cell.courses)));
      box.appendChild(el('span', 'cell-unit', cell.courses === 1 ? 'course' : 'courses'));
      box.appendChild(el('span', 'cell-times', plural(cell.times, 'time', 'times')));
      box.addEventListener('click', () => openDetail(day, block));
    } else if (cell.status === 'red') {
      box.appendChild(el('span', 'cell-word', 'None'));
      box.appendChild(el('span', 'cell-times', 'fits'));
    } else if (cell.status === 'past') {
      box.appendChild(el('span', 'cell-word', 'Past'));
    } else {
      box.appendChild(el('span', 'cell-word', 'Not loaded'));
    }
    td.appendChild(box);
    return td;
  }

  function showDialog(dialog) {
    if (typeof dialog.showModal === 'function') {
      if (!dialog.open) dialog.showModal();
    } else {
      dialog.setAttribute('open', '');
    }
  }

  async function openDetail(day, block) {
    const party = state.party;
    const token = ++state.detailToken;
    const dialog = $('detail');
    $('detail-kicker').textContent = `${dayName(day)} · ${block.label}, ${block.hours}`;
    $('detail-title').textContent = `Courses with room for ${plural(party, 'golfer', 'golfers')}`;
    $('detail-sub').textContent = 'Loading courses…';
    $('detail-list').replaceChildren();
    $('detail-map').href = `/heatmap/map?${new URLSearchParams({ date: day.date, block: block.key })}`;
    showDialog(dialog);
    try {
      const query = new URLSearchParams({ date: day.date, block: block.key, party: String(party) });
      const response = await fetch(`/api/heatmap/cell?${query}`, { headers: { Accept: 'application/json' }, cache: 'no-store' });
      if (response.status === 401) { location.replace('/'); return; }
      const data = await response.json();
      if (token !== state.detailToken) return;
      if (!response.ok || !data.success) {
        $('detail-sub').textContent = data.error || "Couldn't load these courses. Close this and try again.";
        return;
      }
      renderDetail(data);
    } catch (e) {
      if (token === state.detailToken) {
        $('detail-sub').textContent = "Couldn't load these courses. Check your connection and try again.";
      }
    }
  }

  function renderDetail(data) {
    const notes = [];
    if (data.as_of_label) notes.push(`Updated ${data.as_of_label}.`);
    if (data.has_data && !data.complete && data.missing.length) {
      notes.push(`${data.missing.join(' and ')} times haven't loaded for this day yet.`);
    }
    if (!data.courses.length) notes.push('No course has room for your group in this time block.');
    $('detail-sub').textContent = notes.join(' ');

    const list = $('detail-list');
    list.replaceChildren();
    data.courses.forEach((course, index) => {
      const item = el('li', 'course');
      const top = el('div', 'course-top');
      top.appendChild(el('span', 'course-rank', String(index + 1)));
      top.appendChild(el('strong', 'course-name', course.name));
      top.appendChild(el('span', 'course-type', course.course_type));
      item.appendChild(top);
      const meta = [course.band, plural(course.times.length, 'open time', 'open times')].filter(Boolean).join(' · ');
      item.appendChild(el('p', 'course-meta', meta));
      const times = el('ul', 'time-chips');
      course.times.forEach((slot) => {
        const chip = el('li', 'time-chip');
        chip.appendChild(el('span', 'chip-time', slot.display_time));
        chip.appendChild(el('span', 'chip-spots', `${slot.spots} open`));
        if (slot.detail) chip.appendChild(el('span', 'chip-detail', slot.detail));
        times.appendChild(chip);
      });
      item.appendChild(times);
      list.appendChild(item);
    });
  }

  function start() {
    const saved = readParty();
    state.party = saved || 2;
    document.querySelectorAll('.party-buttons button').forEach((button) => {
      button.setAttribute('aria-pressed', String(Number(button.dataset.party) === state.party));
      button.addEventListener('click', () => {
        const value = Number(button.dataset.party);
        saveParty(value);
        setParty(value);
      });
    });
    const dialog = $('detail');
    dialog.addEventListener('click', (event) => {
      if (event.target === dialog) dialog.close();  // tap outside the sheet closes it
    });
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'visible' && Date.now() - state.loadedAt > 60000) load();
    });
    load();
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
  else start();
})();
