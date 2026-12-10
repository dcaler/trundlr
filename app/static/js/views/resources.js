// ── Resources view ────────────────────────────────────────────────────────

const DAY_LABELS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
const DAY_VALUES = [1, 2, 4, 8, 16, 32, 64];

// Why the default availability fields are not used, or null when they are.
// Weekly windows replace them (app/scheduling.py); a pool has no capacity of its own.
function defaultAvailabilityNote(r, windowCount) {
  if ((r.member_ids || []).length) return 'Not in use: a pool has no availability of its own';
  if (windowCount > 0) {
    return `Not in use: replaced by weekly windows (${windowCount})`;
  }
  return null;
}

function dayCheckboxes(selected = 31) {
  return DAY_LABELS.map((label, i) => {
    const checked = (selected & DAY_VALUES[i]) ? 'checked' : '';
    return `<label style="white-space:nowrap;font-size:0.85em">
      <input type="checkbox" name="day_${i}" value="${DAY_VALUES[i]}" ${checked}> ${label}
    </label>`;
  }).join(' ');
}

function availabilityFields(r = null) {
  const from = r?.available_from ?? '09:00';
  const to   = r?.available_to   ?? '17:00';
  const days = r?.available_days ?? 31;
  return `
    <div style="display:flex;gap:0.5rem;align-items:center;flex-wrap:wrap">
      <div>
        <label>From</label>
        <input type="text" name="available_from" value="${escHtml(from)}" placeholder="HH:MM" maxlength="5" required style="width:80px">
      </div>
      <div>
        <label>To</label>
        <input type="text" name="available_to" value="${escHtml(to)}" placeholder="HH:MM" maxlength="5" required style="width:80px">
      </div>
      <div style="display:flex;gap:0.3rem;flex-wrap:wrap;align-items:center">
        ${dayCheckboxes(days)}
      </div>
    </div>`;
}

function kindField(selected = 'human', includeLabel = true) {
  const opt = (val, label) =>
    `<option value="${val}"${selected === val ? ' selected' : ''}>${label}</option>`;
  return `<div>${includeLabel ? '<label>Kind</label>' : ''}
    <select name="kind">
      ${opt('human', 'Human')}
      ${opt('ai', 'AI')}
      ${opt('cpu', 'CPU')}
      ${opt('gpu', 'GPU')}
    </select>
  </div>`;
}

// Lanes this resource is built from (e.g. GPU 0+1 spans GPU 0 and GPU 1).
// Only resources that don't themselves span others can be spanned.
function spansField(resources, selfId = null, selected = []) {
  const options = resources.filter(r => r.id !== selfId && !(r.spans_ids || []).length
    && !(r.member_ids || []).length);
  if (!options.length) return '';
  const boxes = options.map(r => `<label style="white-space:nowrap;font-size:0.85em">
      <input type="checkbox" name="spans_ids" value="${r.id}"${selected.includes(r.id) ? ' checked' : ''}> ${escHtml(r.name)}
    </label>`).join(' ');
  return `<div><label title="Never runs at the same time as the lanes it spans">Spans</label>
    <div style="display:flex;gap:0.3rem;flex-wrap:wrap;align-items:center">${boxes}</div>
  </div>`;
}

// Lanes that serve this pool: its tasks run on whichever member is free first.
// Members are plain cpu/gpu lanes (not pools, not spanning lanes).
function membersField(resources, selfId = null, selected = []) {
  const options = resources.filter(r => r.id !== selfId && (r.kind === 'cpu' || r.kind === 'gpu')
    && !(r.spans_ids || []).length && !(r.member_ids || []).length);
  if (!options.length) return '';
  const boxes = options.map(r => `<label style="white-space:nowrap;font-size:0.85em">
      <input type="checkbox" name="member_ids" value="${r.id}"${selected.includes(r.id) ? ' checked' : ''}> ${escHtml(r.name)}
    </label>`).join(' ');
  return `<div><label title="A pool has no runner: tasks queued on it run on whichever of these lanes is free first">Pool of</label>
    <div style="display:flex;gap:0.3rem;flex-wrap:wrap;align-items:center">${boxes}</div>
  </div>`;
}

// Extra environment for this resource's runner, used by the Helper's commands.
function runnerEnvField(r = null) {
  return `<div><label title="One KEY=value per line, e.g. OLLAMA_URL=http://localhost:11435">Runner env</label>
    <textarea name="runner_env" rows="2" placeholder="KEY=value per line"
      style="width:260px;font-family:monospace;font-size:0.8em">${escHtml(r?.runner_env || '')}</textarea>
  </div>`;
}

// Most different projects a day (a person can't switch between many at once).
// Empty means no limit; on a new resource, empty leaves the server default
// (2 for a person, no limit for a machine).
function projectCapField(r = null) {
  const v = r ? (r.max_projects_per_day ?? '') : '';
  return `<div><label title="Re-flow moves a task from a further project to a later day. Empty = no limit.">Projects / day</label>
    <input name="max_projects_per_day" type="number" min="1" step="1" value="${v}"
      placeholder="${r ? 'no limit' : 'default'}" style="width:90px">
  </div>`;
}

function spansLabel(r, byId) {
  const name = id => byId[id]?.name || `#${id}`;
  if ((r.member_ids || []).length) return ` · pool of ${r.member_ids.map(name).join(', ')}`;
  const names = (r.spans_ids || []).map(name);
  return names.length ? ` · spans ${names.join(', ')}` : '';
}

function collectDaysFromForm(form) {
  let mask = 0;
  DAY_VALUES.forEach((v, i) => {
    if (form.querySelector(`[name="day_${i}"]`)?.checked) mask |= v;
  });
  return mask;
}

function buildPayload(fd, form) {
  return {
    name: fd.get('name'),
    kind: fd.get('kind'),
    available_from: fd.get('available_from'),
    available_to:   fd.get('available_to'),
    available_days: collectDaysFromForm(form),
    spans_ids: fd.getAll('spans_ids').map(Number),
    member_ids: fd.getAll('member_ids').map(Number),
    runner_env: fd.get('runner_env') || null,
    max_projects_per_day: fd.get('max_projects_per_day') ? Number(fd.get('max_projects_per_day')) : null,
  };
}

function fmtDate(iso) {
  if (!iso) return '—';
  const d = new Date(iso + 'T00:00:00');
  return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
}

function renderWindowsSection(windows, resourceId) {
  const sorted = [...windows].sort((a, b) => a.day_of_week - b.day_of_week || a.from_time.localeCompare(b.from_time));
  const dayOptions = DAY_LABELS.map((d, i) => `<option value="${i}">${d}</option>`).join('');

  const rows = sorted.map(w => `<tr>
    <td>${DAY_LABELS[w.day_of_week]}</td>
    <td>${escHtml(w.from_time)}</td>
    <td>${escHtml(w.to_time)}</td>
    <td style="text-align:right">
      <button class="btn btn-danger delete-window-btn" data-id="${w.id}">✕</button>
    </td>
  </tr>`).join('');

  const notice = windows.length === 0
    ? `<p style="color:var(--text-muted);font-size:0.85rem;margin:0 0 0.5rem">
        None — the default availability above is used for scheduling.
       </p>`
    : `<p style="color:var(--text-muted);font-size:0.85rem;margin:0 0 0.5rem">
        These windows replace the default availability for scheduling purposes.
       </p>`;

  return `
    <div style="margin-bottom:1.5rem">
      <h3 style="margin:0 0 0.25rem;font-size:1rem">Weekly windows</h3>
      ${notice}
      ${windows.length > 0 ? `<table style="margin-bottom:0.5rem">
        <thead><tr><th>Day</th><th>From</th><th>To</th><th></th></tr></thead>
        <tbody>${rows}</tbody>
      </table>` : ''}
      <form id="add-window-form" class="form-row" style="flex-wrap:wrap;gap:0.5rem;align-items:flex-end">
        <div>
          <label>Day</label>
          <select name="day_of_week">${dayOptions}</select>
        </div>
        <div>
          <label>From</label>
          <input name="from_time" type="text" value="09:00" placeholder="HH:MM" maxlength="5" style="width:70px" required>
        </div>
        <div>
          <label>To</label>
          <input name="to_time" type="text" value="17:00" placeholder="HH:MM" maxlength="5" style="width:70px" required>
        </div>
        <div style="align-self:flex-end">
          <button type="submit" class="btn btn-primary">+ Add window</button>
        </div>
      </form>
    </div>`;
}

function renderBlockoutsSection(blockouts) {
  const sorted = [...blockouts].sort((a, b) => a.start_date.localeCompare(b.start_date));

  const rows = sorted.map(b => {
    const dates = b.start_date === b.end_date
      ? fmtDate(b.start_date)
      : `${fmtDate(b.start_date)} – ${fmtDate(b.end_date)}`;
    const times = b.from_time
      ? `${b.from_time}–${b.to_time || '?'}`
      : 'all day';
    return `<tr>
      <td>${escHtml(dates)}</td>
      <td style="font-size:0.85rem;color:var(--text-muted)">${escHtml(times)}</td>
      <td style="font-size:0.85rem">${escHtml(b.note || '')}</td>
      <td style="text-align:right">
        <button class="btn btn-danger delete-blockout-btn" data-id="${b.id}">✕</button>
      </td>
    </tr>`;
  }).join('');

  return `
    <div>
      <h3 style="margin:0 0 0.25rem;font-size:1rem">Blockouts</h3>
      <p style="color:var(--text-muted);font-size:0.85rem;margin:0 0 0.5rem">
        Block specific date ranges regardless of windows (e.g. vacation, maintenance).
      </p>
      ${blockouts.length > 0 ? `<table style="margin-bottom:0.5rem">
        <thead><tr><th>Dates</th><th>Times</th><th>Note</th><th></th></tr></thead>
        <tbody>${rows}</tbody>
      </table>` : ''}
      <form id="add-blockout-form" class="form-row" style="flex-wrap:wrap;gap:0.5rem;align-items:flex-end">
        <div>
          <label>Start</label>
          <input name="start_date" type="date" required style="width:130px">
        </div>
        <div>
          <label>End</label>
          <input name="end_date" type="date" required style="width:130px">
        </div>
        <div>
          <label>From time <span style="font-weight:normal;color:var(--text-muted)">(optional)</span></label>
          <input name="from_time" type="text" placeholder="HH:MM" maxlength="5" style="width:70px">
        </div>
        <div>
          <label>To time <span style="font-weight:normal;color:var(--text-muted)">(optional)</span></label>
          <input name="to_time" type="text" placeholder="HH:MM" maxlength="5" style="width:70px">
        </div>
        <div>
          <label>Note <span style="font-weight:normal;color:var(--text-muted)">(optional)</span></label>
          <input name="note" type="text" placeholder="e.g. Vacation" style="width:140px">
        </div>
        <div style="align-self:flex-end">
          <button type="submit" class="btn btn-primary">+ Add blockout</button>
        </div>
      </form>
    </div>`;
}

function renderCalBlocksSection(calblocks) {
  const sorted = [...calblocks].sort((a, b) =>
    a.start_date.localeCompare(b.start_date) || (a.from_time || '').localeCompare(b.from_time || ''));
  const rows = sorted.map(c => {
    const dates = c.start_date === c.end_date
      ? fmtDate(c.start_date)
      : `${fmtDate(c.start_date)} – ${fmtDate(c.end_date)}`;
    const times = c.from_time ? `${c.from_time}–${c.to_time || '?'}` : 'all day';
    return `<tr><td>${escHtml(dates)}</td>
      <td style="font-size:0.85rem;color:var(--text-muted)">${escHtml(times)}</td></tr>`;
  }).join('');
  return `
    <div style="margin-top:1.5rem">
      <h3 style="margin:0 0 0.25rem;font-size:1rem">Calendar blocks</h3>
      <p style="color:var(--text-muted);font-size:0.85rem;margin:0 0 0.5rem">
        Busy times from this resource's calendar. Read-only here: edit them in the calendar.
      </p>
      ${calblocks.length > 0
        ? `<table><thead><tr><th>Dates</th><th>Times</th></tr></thead><tbody>${rows}</tbody></table>`
        : '<p style="color:var(--text-muted);font-size:0.85rem;margin:0">None.</p>'}
    </div>`;
}

function renderDetailsForm(resource, resources, windowCount) {
  const r = resource;
  const spanned = resources.some(o => (o.spans_ids || []).includes(r.id));
  const member  = resources.some(o => (o.member_ids || []).includes(r.id));
  const note = defaultAvailabilityNote(r, windowCount);
  return `
    <form id="edit-resource-form" class="form-row" style="flex-wrap:wrap;gap:0.5rem;align-items:flex-start;margin-bottom:1.5rem">
      <div><label>Name</label><input name="name" value="${escHtml(r.name)}" required style="width:180px"></div>
      ${kindField(r.kind)}
      ${spanned || (r.member_ids || []).length ? '' : spansField(resources, r.id, r.spans_ids || [])}
      ${spanned || member || (r.spans_ids || []).length ? '' : membersField(resources, r.id, r.member_ids || [])}
      ${runnerEnvField(r)}
      ${projectCapField(r)}
      <div class="avail-fields${note ? ' not-in-use' : ''}"${note ? ' style="opacity:0.55"' : ''}>
        <label>Default availability</label>
        ${note ? `<p class="avail-note" style="color:var(--text-muted);font-size:0.85rem;margin:0 0 0.25rem">${escHtml(note)}</p>` : ''}
        ${availabilityFields(r)}
      </div>
      <div style="align-self:flex-end">
        <button type="submit" class="btn btn-primary">Save</button>
      </div>
    </form>`;
}

async function showResourceDetail(el, resourceId) {
  el.innerHTML = '<p class="loading">Loading…</p>';
  const [resource, resources, tasks, windows, blockouts, calblocks] = await Promise.all([
    api.get(`/resources/${resourceId}`),
    api.get('/resources/'),
    api.get(`/tasks/?resource_id=${resourceId}`),
    api.get(`/resources/${resourceId}/windows`),
    api.get(`/resources/${resourceId}/blockouts`),
    api.get(`/resources/${resourceId}/calblocks`),
  ]);
  const byId = Object.fromEntries(resources.map(r => [r.id, r]));

  const kindLabel     = { human: 'Human', ai: 'AI', cpu: 'CPU', gpu: 'GPU' };
  const DONE_STATUSES = new Set(['done', 'error', 'failed']);
  const activeCount   = tasks.filter(t => !DONE_STATUSES.has(t.status)).length;

  const taskLink = tasks.length === 0
    ? '<p style="color:var(--text-muted)">No tasks assigned to this resource.</p>'
    : `<p style="margin-bottom:0.5rem">
        <a class="btn btn-ghost" href="#/tasks?resource=${resourceId}">
          View ${activeCount} active / ${tasks.length} total in Tasks ▸
        </a>
      </p>`;

  el.innerHTML = `
    <div style="margin-bottom:1rem">
      <button class="btn btn-ghost back-btn">← Resources</button>
    </div>
    <h1>${escHtml(resource.name)}</h1>
    <p style="color:var(--text-muted);margin-bottom:1.5rem">${escHtml((kindLabel[resource.kind] || resource.kind) + spansLabel(resource, byId))}</p>

    <h2 style="margin:0 0 0.5rem">Details</h2>
    ${renderDetailsForm(resource, resources, windows.length)}

    <div style="margin-top:2rem;border-top:1px solid var(--border);padding-top:1.5rem">
      <h2 style="margin:0 0 1rem">Schedule</h2>
      ${renderWindowsSection(windows, resourceId)}
      ${renderBlockoutsSection(blockouts)}
      ${renderCalBlocksSection(calblocks)}
    </div>

    <div style="margin-top:2rem;border-top:1px solid var(--border);padding-top:1.5rem">
      <h2 style="margin:0 0 0.5rem">Tasks</h2>
      ${taskLink}
    </div>
  `;

  el.querySelector('.back-btn').addEventListener('click', () => showResourcesList(el));

  el.querySelector('#edit-resource-form').addEventListener('submit', async e => {
    e.preventDefault();
    const payload = buildPayload(new FormData(e.target), e.target);
    try {
      await api.patch(`/resources/${resourceId}`, payload);
      await showResourceDetail(el, resourceId);
    } catch (err) { alert(`Error: ${err.message}`); }
  });

  el.querySelectorAll('.delete-window-btn').forEach(btn =>
    btn.addEventListener('click', async () => {
      try {
        await api.delete(`/resources/${resourceId}/windows/${btn.dataset.id}`);
        await showResourceDetail(el, resourceId);
      } catch (err) { alert(`Error: ${err.message}`); }
    })
  );

  el.querySelectorAll('.delete-blockout-btn').forEach(btn =>
    btn.addEventListener('click', async () => {
      try {
        await api.delete(`/resources/${resourceId}/blockouts/${btn.dataset.id}`);
        await showResourceDetail(el, resourceId);
      } catch (err) { alert(`Error: ${err.message}`); }
    })
  );

  el.querySelector('#add-window-form').addEventListener('submit', async e => {
    e.preventDefault();
    const fd = new FormData(e.target);
    const payload = {
      day_of_week: parseInt(fd.get('day_of_week')),
      from_time: fd.get('from_time'),
      to_time: fd.get('to_time'),
    };
    try {
      await api.post(`/resources/${resourceId}/windows`, payload);
      await showResourceDetail(el, resourceId);
    } catch (err) { alert(`Error: ${err.message}`); }
  });

  el.querySelector('#add-blockout-form').addEventListener('submit', async e => {
    e.preventDefault();
    const fd = new FormData(e.target);
    const payload = {
      start_date: fd.get('start_date'),
      end_date: fd.get('end_date'),
      from_time: fd.get('from_time') || null,
      to_time: fd.get('to_time') || null,
      note: fd.get('note') || null,
    };
    try {
      await api.post(`/resources/${resourceId}/blockouts`, payload);
      await showResourceDetail(el, resourceId);
    } catch (err) { alert(`Error: ${err.message}`); }
  });
}

async function showResourcesList(el) {
  el.innerHTML = '<p class="loading">Loading…</p>';
  const resources = await api.get('/resources/');

  const kindLabel = { human: 'Human', ai: 'AI', cpu: 'CPU', gpu: 'GPU' };
  const byId = Object.fromEntries(resources.map(r => [r.id, r]));

  const rows = resources.map(r => {
    return `<tr>
      <td><button class="btn btn-ghost view-resource-btn" data-id="${r.id}" style="font-weight:600;padding:0;text-align:left">${escHtml(r.name)}</button></td>
      <td>${escHtml((kindLabel[r.kind] || r.kind) + spansLabel(r, byId))}</td>
      <td style="text-align:right;white-space:nowrap">
        <a href="/api/resources/${r.id}/calendar.ics" title="Subscribe (iCal)"
           style="margin-right:0.4rem;text-decoration:none;font-size:1rem">&#128197;</a>
        <button class="btn btn-ghost edit-resource-btn" data-id="${r.id}" title="Edit">✎</button>
        <button class="btn btn-danger delete-resource-btn" data-id="${r.id}">✕</button>
      </td>
    </tr>`;
  }).join('');

  el.innerHTML = `
    <h1>Resources</h1>

    <form id="create-resource-form" class="form-row" style="margin-bottom:1.5rem;flex-wrap:wrap;gap:0.5rem;align-items:flex-start">
      <div>
        <label>Name</label>
        <input name="name" required placeholder="Resource name" style="width:180px">
      </div>
      ${kindField('human')}
      <div class="avail-fields">
        ${availabilityFields()}
      </div>
      ${spansField(resources)}
      ${membersField(resources)}
      ${runnerEnvField()}
      ${projectCapField()}
      <div style="align-self:flex-end">
        <button type="submit" class="btn btn-primary">+ Add Resource</button>
      </div>
    </form>

    ${resources.length === 0
      ? '<p style="color:var(--text-muted)">No resources yet — add one above.</p>'
      : `<table>
          <thead><tr>
            <th>Name</th><th>Kind</th><th style="width:120px"></th>
          </tr></thead>
          <tbody>${rows}</tbody>
        </table>`}
  `;

  const createForm = el.querySelector('#create-resource-form');
  createForm.addEventListener('submit', async e => {
    e.preventDefault();
    const fd = new FormData(e.target);
    const payload = buildPayload(fd, e.target);
    if (payload.max_projects_per_day === null) delete payload.max_projects_per_day;  // server default
    try {
      await api.post('/resources/', payload);
      await showResourcesList(el);
    } catch (err) { alert(`Error: ${err.message}`); }
  });

  el.querySelectorAll('.view-resource-btn').forEach(btn =>
    btn.addEventListener('click', () => showResourceDetail(el, parseInt(btn.dataset.id)))
  );

  el.querySelectorAll('.edit-resource-btn').forEach(btn =>
    btn.addEventListener('click', () => showResourceDetail(el, parseInt(btn.dataset.id)))
  );

  el.querySelectorAll('.delete-resource-btn').forEach(btn =>
    btn.addEventListener('click', async () => {
      if (!confirm('Delete this resource? Assigned tasks will be unassigned.')) return;
      try {
        await api.delete(`/resources/${btn.dataset.id}`);
        await showResourcesList(el);
      } catch (err) { alert(`Error: ${err.message}`); }
    })
  );
}

registerView('/resources', async (el) => {
  await showResourcesList(el);
});
