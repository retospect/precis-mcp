/* Shared environment bank. GETs read stored results and closed-form terms only.
 * A bracket is availability, never a fabricated interpolated kinetic rate. */
(function (root) {
  'use strict';
  const copy = value => JSON.parse(JSON.stringify(value));
  const finite = value => typeof value === 'number' && Number.isFinite(value);
  function gasAmount(value) {
    // Validated gas tables retain numeric strings, digit separators and
    // Unicode decimal digits accepted by Python float().
    if (typeof value === 'number') return value;
    if (typeof value !== 'string') return NaN;
    const digits = value.replace(/\p{Decimal_Number}/gu, digit => {
      const code = digit.codePointAt(0);
      let zero = code;
      while (zero > 0 && /\p{Decimal_Number}/u.test(String.fromCodePoint(zero - 1))) zero--;
      return String((code - zero) % 10);
    });
    return Number(digits.replace(/_/g, ''));
  }
  const ecKeys = {U: 'U_vs_RHE', pH: 'pH', ion_conc_M: 'ion_conc_M'};

  function coordinate(record, axis, value) {
    if (!finite(value) || (axis === 'pH' && (value < 0 || value > 14))
        || (['T', 'p_total', 'ion_conc_M'].includes(axis) && value <= 0)) return null;
    const next = copy(record);
    if (ecKeys[axis]) {
      next.electrochemical = next.electrochemical || {};
      next.electrochemical[ecKeys[axis]] = value;
      if (axis === 'U') delete next.electrochemical.U_vs_SHE;
    } else if (axis === 'T' || axis === 'p_total') next[axis] = value;
    else return null;
    // A total pressure has no meaning without a recorded composition.
    if (axis === 'p_total' && !Object.values(next.gases || {}).some(
      table => table && typeof table === 'object' && Object.values(table).some(p =>
        finite(gasAmount(p)) && gasAmount(p) > 0))) return null;
    return next;
  }

  function gasPressure(record, resolved, side, name, value) {
    if (!finite(value) || value < 0 || (side !== 'inerts' && value === 0)) return null;
    if (!resolved || !resolved[side] || typeof resolved[side] !== 'object'
        || !Object.hasOwn(resolved[side], name)) return null;
    const next = copy(record);
    next.gases = {...(next.gases || {}), ...copy(resolved)};
    next.gases[side][name] = value;
    delete next.p_total;
    return next;
  }

  function pointFromEvent(svg, event) {
    // CTM handles letterboxing and CSS scaling; clicks outside the plot do nothing.
    const matrix = svg.getScreenCTM();
    if (!matrix) return null;
    const point = svg.createSVGPoint();
    point.x = event.clientX; point.y = event.clientY;
    const local = point.matrixTransform(matrix.inverse());
    const d = svg.dataset;
    const x = (local.x - Number(d.x0)) / Number(d.pw);
    const y = (local.y - Number(d.y0)) / Number(d.ploth);
    if (![x, y].every(finite) || x < 0 || x > 1 || y < 0 || y > 1) return null;
    return [Number(d.ulo) + x * (Number(d.uhi) - Number(d.ulo)),
      Number(d.phhi) - y * (Number(d.phhi) - Number(d.phlo))];
  }

  function windowCentre(svg) {
    const spans = Array.from(svg.querySelectorAll('g.pbx-window rect'))
      .map(rect => ({x: Number(rect.getAttribute('x')), width: Number(rect.getAttribute('width'))}))
      .filter(span => finite(span.x) && finite(span.width) && span.width > 0)
      .sort((a, b) => b.width - a.width);
    if (!spans.length) return null;
    const d = svg.dataset;
    const fraction = (spans[0].x + spans[0].width / 2 - Number(d.x0)) / Number(d.pw);
    const u = Number(d.ulo) + fraction * (Number(d.uhi) - Number(d.ulo));
    return finite(u) ? u : null;
  }

  function mount(host, initial, options) {
    if (!host || !initial) return null;
    let record = copy(initial.record), data = initial, sequence = 0, timer;
    let resolved = copy(initial.resolved_gases || {}), changed = false;
    let displayPoint = {U: options.u, pH: options.ph};
    let mapSerial = 0, windowU = null;
    const byId = id => host.querySelector('#' + id);
    const error = byId('pw-env-error');
    const map = byId('pw-env-map'), mapNote = byId('pw-env-map-note');
    const scan = byId('pw-env-scan'), pointNote = byId('pw-env-point');
    const windowSnap = byId('pw-env-window-snap');

    function writeEnvironment(params) {
      // An unprojectable legacy run remains a stored view until an edit.
      // A missing coordinate is a display hint, never a solve coordinate.
      if (!initial.stored_view || changed) params.set('env', JSON.stringify(record));
      const ec = record.electrochemical || {};
      if (ec.U_vs_RHE == null) params.set('display_u', String(displayPoint.U));
      else if (!params.has('env')) params.set('u', String(ec.U_vs_RHE));
      if (ec.pH == null) params.set('display_ph', String(displayPoint.pH));
      else if (!params.has('env')) params.set('ph', String(ec.pH));
    }

    function sharedMapLink() {
      const link = byId('pw-env-map-link');
      if (!link) return;
      const params = new URLSearchParams({pathway: host.dataset.pathway});
      writeEnvironment(params);
      link.href = host.dataset.mapUrl + '?' + params;
    }

    function syncAxisInput(input) {
      const ec = record.electrochemical || {};
      const axis = input.dataset.envAxis;
      const value = ecKeys[axis] ? ec[ecKeys[axis]] ?? displayPoint[axis]
        : axis === 'p_total' ? record.p_total ?? data.p_total_value : record[axis];
      if (axis === 'p_total' && !(value > 0)) {
        input.disabled = true;
        if (input.type === 'number') input.value = '';
        return;
      }
      if (axis === 'p_total') input.disabled = false;
      if (finite(value)) {
        if (input.type === 'range') {
          input.min = String(Math.min(Number(input.min), value));
          input.max = String(Math.max(Number(input.max), value));
        }
        input.value = String(value);
      } else if (input.type === 'number') input.value = '';
    }

    function showControls() {
      host.querySelectorAll('[data-env-axis]').forEach(input => {
        // Input callbacks and late acknowledgements must preserve typed signs
        // and decimals until the user finishes this field.
        if (typeof document !== 'undefined' && document.activeElement === input) return;
        syncAxisInput(input);
      });
      // Keep surviving inputs in place: replacing them interrupts focus,
      // caret position and an in-progress slider drag or number edit.
      const gasHost = byId('pw-env-gases');
      if (gasHost && data.gases) {
        const rows = Array.from(gasHost.querySelectorAll('[data-gas-side]'));
        const retained = new Set();
        if (!rows.length) gasHost.textContent = '';
        data.gases.forEach(gas => {
          let row = rows.find(item => item.dataset.gasSide === gas.side && item.dataset.gasName === gas.name);
          if (!row) {
            row = document.createElement('div');
            row.className = 'pw-env-control';
            row.dataset.gasSide = gas.side; row.dataset.gasName = gas.name;
            const label = document.createElement('label');
            label.textContent = `${gas.name} (${gas.side}, bar) `;
            label.title = 'Absolute partial pressure. Editing clears total-pressure scaling. No pressure repricing of the profile is available yet.';
            ['range', 'number'].forEach(type => {
              const input = document.createElement('input');
              input.type = type; input.dataset.envGas = '';
              input.min = gas.side === 'inerts' ? '0' : '0.000000000001';
              input.max = String(Math.max(100, gas.value)); input.step = type === 'range' ? '0.01' : 'any';
              input.title = label.title;
              input.setAttribute('aria-label', `${gas.name} ${gas.side} pressure${type === 'range' ? ' slider' : ''}`);
              input.className = 'w-24 rounded border border-line-strong px-1';
              label.appendChild(input);
            });
            row.appendChild(label);
            const state = document.createElement('span');
            state.dataset.gasState = ''; state.className = 'block';
            state.textContent = `${gas.state} — ${gas.text}`; row.appendChild(state);
            const button = document.createElement('button');
            button.type = 'button'; button.disabled = true; button.dataset.gasJob = '';
            button.hidden = !gas.job; button.title = 'Compute cart is not built yet.';
            button.textContent = `Cart: ${gas.job || ''} — not built yet`; row.appendChild(button);
            gasHost.appendChild(row);
          }
          retained.add(row);
          row.dataset.envStatus = gas.state;
          row.querySelectorAll('[data-env-gas]').forEach(input => {
            input.disabled = resolved === null;
            const editing = document.activeElement === input;
            input.max = String(Math.max(100, gas.value, editing ? Number(input.value) || 0 : 0));
            if (!editing) input.value = String(gas.value);
          });
          row.querySelector('[data-gas-state]').textContent = `${gas.state} — ${gas.text}`;
          const job = row.querySelector('[data-gas-job]');
          job.hidden = !gas.job; job.textContent = `Cart: ${gas.job || ''} — not built yet`;
        });
        rows.filter(row => !retained.has(row)).forEach(row => row.remove());
        if (!data.gases.length) gasHost.textContent = 'No per-gas pressures recorded; unlisted reservoirs keep their reference setting.';
      }
      for (const [axis, control] of Object.entries(data.controls || {})) {
        const row = host.querySelector(`[data-env-control="${axis}"]`);
        if (row) row.dataset.envStatus = control.state;
        const state = host.querySelector(`[data-env-state="${axis}"]`);
        if (state) state.textContent = `${control.state} — ${control.text}`;
        const job = host.querySelector(`[data-env-job="${axis}"]`);
        if (job) { job.hidden = !control.job; job.textContent = `Cart: ${control.job || ''} — not built yet`; }
      }
      byId('pw-env-profile-note').textContent = data.profile_note || '';
      const found = data.lookup || {};
      byId('pw-env-availability').textContent = found.status === 'bracketed'
        ? 'Stored sweep brackets this point; no interpolated rate is displayed.'
        : found.status === 'exact' ? 'Stored kinetics available at this point; reload the shared link to display it.'
          : 'Kinetics not computed at this point. Kinetics has no U dependence.';
      sharedMapLink();
    }

    async function refreshMap(serial) {
      if (!host.dataset.mapUrl) return;
      const u = (record.electrochemical || {}).U_vs_RHE ?? displayPoint.U;
      const ph = (record.electrochemical || {}).pH ?? displayPoint.pH;
      const query = new URLSearchParams({pathway: host.dataset.pathway, u: String(u), ph: String(ph), w: '360', h: '240', legend: '0'});
      // The map endpoint predates env. Its point aliases are passed explicitly;
      // the full-page link always carries the complete canonical record.
      const stateQuery = new URLSearchParams({pathway: host.dataset.pathway});
      writeEnvironment(stateQuery);
      await Promise.allSettled([
        (async () => {
          try {
            const response = await fetch(host.dataset.mapUrl + '/map?' + query);
            if (!response.ok) throw new Error('No stored map for this pathway.');
            const svgText = await response.text();
            if (serial !== mapSerial) return;
            const parsed = new DOMParser().parseFromString(svgText, 'image/svg+xml');
            const svg = parsed.documentElement;
            if (svg.localName !== 'svg' || !svg.classList.contains('pbx-map')) throw new Error('Map unavailable.');
            map.replaceChildren(document.importNode(svg, true));
            const drawn = map.querySelector('svg');
            drawn.setAttribute('tabindex', '0');
            drawn.setAttribute('aria-label', 'Pourbaix map. Click to choose U and pH; use the sliders for keyboard input.');
            drawn.addEventListener('click', event => {
              const point = pointFromEvent(drawn, event);
              if (point) setPoint(point[0], point[1]);
            });
            windowU = windowCentre(drawn);
            windowSnap.disabled = windowU === null;
            windowSnap.textContent = windowU === null ? '→ staircase window centre (unavailable)' : `→ staircase window centre (${windowU.toFixed(3)} V, stored map)`;
            scan.hidden = true;
            mapNote.textContent = 'Surface map stays at its stored temperature and reservoirs; bulk ion-concentration overlay not computed here. Window snap uses the stored staircase footing.';
          } catch (failure) {
            if (serial !== mapSerial) return;
            map.replaceChildren(); scan.hidden = false; windowSnap.disabled = true; windowU = null;
            mapNote.textContent = 'Map not computed or unavailable for this pathway. Request surface_coverage_scan when the cart is available.';
          }
        })(),
        (async () => {
          try {
            const response = await fetch(host.dataset.mapUrl + '/states?' + stateQuery);
            if (!response.ok) throw new Error('Point unavailable.');
            const point = await response.json();
            if (serial !== mapSerial) return;
            // Never display a fallback pathway's verdict under the viewed pathway.
            if (point.pathway !== host.dataset.pathway || point.pathway_notice) throw new Error('Point belongs to another pathway.');
            pointNote.textContent = `Resting: ${point.termination || 'unknown'}; ${point.off_map_reason || (point.mapped ? 'starting surface matches' : 'starting surface unchecked')}. Staircase at stored footing: ${point.window}.`;
          } catch (failure) {
            if (serial === mapSerial) pointNote.textContent = 'Resting-state / coadsorbate verdict unavailable.';
          }
        })()
      ]);
    }

    async function refresh(version) {
      try {
        const response = await fetch(host.dataset.readUrl + '?' + new URLSearchParams({env: JSON.stringify(record)}));
        const body = await response.json();
        if (version !== sequence) return;
        if (!response.ok) throw new Error(body.error || 'Stored-result lookup unavailable.');
        data = body; record = copy(body.record); resolved = copy(data.resolved_gases || {});
        if (finite((record.electrochemical || {}).U_vs_RHE)) displayPoint.U = record.electrochemical.U_vs_RHE;
        error.textContent = '';
        showControls();
        options.onChange(copy(record), data, changed);
      } catch (failure) {
        if (version === sequence) error.textContent = failure.message || 'Stored-result lookup unavailable; no result is claimed at this point.';
      }
    }

    function select(next, gasBasis) {
      if (!next) { error.textContent = 'Enter a finite value in range; total pressure needs a recorded gas composition.'; return; }
      const pressureBasis = value => JSON.stringify([value.gases, value.p_total]);
      if (gasBasis) resolved = copy(gasBasis);
      else if (pressureBasis(next) !== pressureBasis(record)) resolved = null;
      record = copy(next); changed = true; sequence += 1; mapSerial += 1;
      if (finite((record.electrochemical || {}).U_vs_RHE)) {
        displayPoint.U = record.electrochemical.U_vs_RHE;
      }
      if (!Object.hasOwn(record.electrochemical || {}, 'pH')) displayPoint.pH = options.fallbackPh ?? options.ph;
      error.textContent = 'Looking up stored results…';
      // Pending lookups invalidate prior claims and profile shifts immediately.
      host.querySelectorAll('[data-env-state], [data-gas-state]').forEach(state => { state.textContent = 'not computed — checking stored availability'; });
      host.querySelectorAll('[data-env-control], [data-gas-side]').forEach(row => { row.dataset.envStatus = 'not-computed'; });
      byId('pw-env-availability').textContent = 'Selected point has changed; stored-result lookup pending.';
      // Resolved pressures belong to the last acknowledged point. Do not
      // allow an edit against stale pressures while a new total is pending.
      host.querySelectorAll('[data-env-gas]').forEach(input => { input.disabled = resolved === null; });
      windowSnap.disabled = true;
      pointNote.textContent = 'Checking the resting-state verdict…';
      options.onChange(copy(record), null, true);
      sharedMapLink();
      clearTimeout(timer);
      const version = sequence, serial = mapSerial;
      timer = setTimeout(() => { refresh(version); refreshMap(serial); }, 180);
    }

    function setCoordinate(axis, value) {
      const next = coordinate(record, axis, value);
      if (next && axis in displayPoint) displayPoint[axis] = value;
      select(next);
    }
    function setPoint(u, ph) {
      const next = coordinate(record, 'U', u);
      displayPoint = {U: u, pH: ph};
      select(next && coordinate(next, 'pH', ph));
    }
    host.addEventListener('input', event => {
      const input = event.target;
      if (input.id === 'pw-u-slider') return; // existing CHE lever owns this event
      if (input.dataset.envAxis) {
        const raw = input.value.trim();
        setCoordinate(input.dataset.envAxis, raw === '' ? NaN : Number(raw));
      }
    });
    // Native change fires after typing or dragging finishes. Input events
    // must not start a refresh in the middle of the same edit.
    host.addEventListener('change', event => {
      const input = event.target;
      if (input.dataset.envAxis) syncAxisInput(input);
      if (Object.hasOwn(input.dataset, 'envGas')) {
        const row = input.closest('[data-gas-side]');
        const raw = input.value.trim();
        const next = gasPressure(record, resolved, row.dataset.gasSide, row.dataset.gasName, raw === '' ? NaN : Number(raw));
        select(next, next && next.gases);
      }
    });
    host.addEventListener('focusout', event => {
      if (event.target.dataset.envAxis) syncAxisInput(event.target);
    });
    host.querySelectorAll('[data-env-snap]').forEach(button => button.addEventListener('click', () => select(JSON.parse(button.dataset.envSnap))));
    windowSnap.addEventListener('click', () => { if (finite(windowU)) setCoordinate('U', windowU); });
    function tab(key, focus) {
      const tabs = Array.from(host.querySelectorAll('[data-env-tab]'));
      if (!tabs.some(button => button.dataset.envTab === key)) key = 'pourbaix';
      tabs.forEach(button => {
        const active = button.dataset.envTab === key;
        button.setAttribute('aria-selected', String(active)); button.tabIndex = active ? 0 : -1;
        byId('pw-env-panel-' + button.dataset.envTab).hidden = !active;
        if (active && focus) button.focus();
      });
      host.dataset.tab = key;
      if (options.onTab) options.onTab();
    }
    host.querySelectorAll('[data-env-tab]').forEach(button => {
      button.addEventListener('click', () => tab(button.dataset.envTab, false));
      button.addEventListener('keydown', event => {
        const tabs = Array.from(host.querySelectorAll('[data-env-tab]'));
        let i = tabs.indexOf(button);
        if (event.key === 'ArrowRight') i = (i + 1) % tabs.length;
        else if (event.key === 'ArrowLeft') i = (i + tabs.length - 1) % tabs.length;
        else if (event.key === 'Home') i = 0;
        else if (event.key === 'End') i = tabs.length - 1;
        else return;
        event.preventDefault(); tab(tabs[i].dataset.envTab, true);
      });
    });
    tab(options.tab || 'pourbaix', false);
    showControls();
    if (options.refreshInitial) select(record);
    else refreshMap(mapSerial);
    return {record: () => copy(record), setCoordinate, setPoint, initialPending: !!options.refreshInitial,
      write: params => {
        writeEnvironment(params);
        if (host.dataset.tab !== 'pourbaix') params.set('envtab', host.dataset.tab);
      }};
  }
  root.PWEnvironment = {coordinate, gasPressure, pointFromEvent, windowCentre, mount};
})(typeof window === 'undefined' ? globalThis : window);
