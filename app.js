(() => {
  'use strict';

  const CONFIG = {
    timezone: 'Asia/Tehran',
    tempAlertDefault: 35,
    refreshMs: 5000,
    chartMaxPoints: 2500,
    publicSnapshotFreshSeconds: 8 * 60,
    publicSnapshotStaleSeconds: 15 * 60,
  };

  const state = {
    mode: 'detecting',
    board: 'esp32_1',
    range: 'daily',
    date: tehranDateISO(),
    chart: null,
    dashboard: null,
    outage: null,
    outageTick: null,
    lastData: [],
    requestSeq: 0,
    prevValues: {},
    files: [],
    sync: null,
    syncBusy: false,
    diagnostics: null,
    logs: [],
    logLastId: 0,
    logPaused: false,
    logClearedAt: 0,
    logFetchBusy: false,
    operationsBusy: false,
    publicFreshness: null,
    marketPublicHealth: null,
  };

  const THEMES = ['midnight','cyberpunk','ocean','aurora','forest','sunset','candy','retro','matrix','light'];

  const $ = (id) => document.getElementById(id);
  const qsa = (sel) => [...document.querySelectorAll(sel)];

  // ---- helpers ----
  function tehranFormatter(options = {}) {
    return new Intl.DateTimeFormat('en-US', { timeZone: CONFIG.timezone, ...options });
  }

  function tehranDateISO(date = new Date()) {
    const parts = new Intl.DateTimeFormat('en-CA', { timeZone: CONFIG.timezone, year: 'numeric', month: '2-digit', day: '2-digit' }).formatToParts(date);
    const obj = Object.fromEntries(parts.map(p => [p.type, p.value]));
    return `${obj.year}-${obj.month}-${obj.day}`;
  }

  function formatNumber(value, digits = 0) {
    if (value === null || value === undefined || Number.isNaN(Number(value))) return '--';
    return Number(value).toLocaleString('en-US', { minimumFractionDigits: digits, maximumFractionDigits: digits });
  }

  function formatDate(date, options = { year: 'numeric', month: 'short', day: 'numeric' }) {
    return tehranFormatter(options).format(date);
  }

  function formatJalali(date) {
    return new Intl.DateTimeFormat('en-US-u-ca-persian-nu-latn', { timeZone: CONFIG.timezone, year: 'numeric', month: 'long', day: 'numeric' }).format(date);
  }

  function parseLocalIran(dateISO, hhmmss = '00:00:00') {
    const [h, m, s] = hhmmss.split(':').map(Number);
    const base = new Date(`${dateISO}T00:00:00Z`);
    return new Date(base.getTime() + ((h * 60 + m) * 60000 + (s || 0) * 1000) - (3.5 * 3600000));
  }

  function localDateTime(dateISO, hhmm) {
    const [h, m] = hhmm.split(':').map(Number);
    const [y, mo, d] = dateISO.split('-').map(Number);
    const date = new Date(Date.UTC(y, mo - 1, d, h, m, 0));
    return date.getTime() - 210 * 60000;
  }

  function hhmmssFromSeconds(sec) {
    const total = Math.max(0, Math.floor(sec));
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    return `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
  }

  function formatBytes(value) {
    const bytes = Math.max(0, Number(value) || 0);
    if (bytes < 1024) return `${bytes} B`;
    const units = ['KB', 'MB', 'GB', 'TB'];
    let size = bytes / 1024, index = 0;
    while (size >= 1024 && index < units.length - 1) { size /= 1024; index += 1; }
    return `${size.toFixed(size >= 100 ? 0 : size >= 10 ? 1 : 2)} ${units[index]}`;
  }

  function normalizeVisualState(status) {
    return ({ warning: 'warn', error: 'bad' })[status] || status;
  }

  function setServiceState(id, label, status = 'neutral') {
    const element = $(id);
    if (!element) return;
    element.textContent = label;
    element.dataset.state = normalizeVisualState(status);
  }

  function setRuntimeDot(id, status = 'ok') {
    const element = $(id);
    if (element) element.dataset.state = normalizeVisualState(status);
  }

  function safeJson(response) {
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    return response.json();
  }

  async function fetchWithTimeout(url, options = {}, ms = 2500) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), ms);
    try {
      return await fetch(url, { cache: 'no-store', ...options, signal: controller.signal });
    } finally { clearTimeout(timer); }
  }

  async function detectMode() {
    try {
      const response = await fetchWithTimeout('/api/health', {}, 900);
      if (response.ok) return 'local';
    } catch (_) {}
    return 'public';
  }

  // GitHub Pages and intermediary CDNs may keep JSON/CSV files cached. A unique
  // query key guarantees that every polling cycle asks for the current repository copy.
  function dataURL(path) { return `data/${path}?_psh=${Date.now()}`; }

  async function loadDashboard() {
    if (state.mode === 'local') return safeJson(await fetchWithTimeout('/api/dashboard'));
    return safeJson(await fetchWithTimeout(dataURL('status.json'), {}, 3500));
  }

  async function loadOutage() {
    if (state.mode === 'local') return safeJson(await fetchWithTimeout('/api/outage'));
    return safeJson(await fetchWithTimeout(dataURL('outage_schedule.json'), {}, 3500)).then(schedule => ({ schedule, timezone: CONFIG.timezone }));
  }

  async function loadData(board, range, date) {
    if (state.mode === 'local') {
      const payload = await safeJson(await fetchWithTimeout(`/api/data?board=${encodeURIComponent(board)}&range=${encodeURIComponent(range)}&date=${encodeURIComponent(date)}`, {}, 4000));
      return payload.data || [];
    }
    const dates = datesForRange(range, date);
    const chunks = await Promise.all(dates.map(async d => {
      try {
        const resp = await fetchWithTimeout(dataURL(`${board}_${d}.csv`), {}, 3500);
        if (!resp.ok) return [];
        return parseCSV(await resp.text(), d);
      } catch (_) { return []; }
    }));
    return chunks.flat();
  }

  function datesForRange(range, endISO) {
    const end = new Date(`${endISO}T00:00:00Z`);
    const count = range === 'monthly' ? 30 : range === 'weekly' ? 7 : 1;
    const offset = range === 'yesterday' ? 1 : count - 1;
    const out = [];
    for (let i = offset; i >= 0; i--) {
      const d = new Date(end); d.setUTCDate(d.getUTCDate() - i); out.push(d.toISOString().slice(0, 10));
    }
    return out;
  }

  function parseCSV(text, date) {
    const lines = text.split(/\r?\n/).filter(Boolean);
    if (!lines.length) return [];
    const headers = lines[0].split(',').map(s => s.trim().toLowerCase());
    return lines.slice(1).map(line => {
      const parts = line.split(',').map(s => s.trim());
      const row = Object.fromEntries(headers.map((h, i) => [h, parts[i]]));
      const temperature = Number(row.temperature);
      const humidity = Number(row.humidity);
      if (!row.time || !Number.isFinite(temperature) || !Number.isFinite(humidity)) return null;
      return { date, time: row.time, temperature, humidity };
    }).filter(Boolean);
  }

  function nodeEntries() {
    return [
      ['esp32_1', state.dashboard?.nodes?.esp32_1],
      ['esp32_s3', state.dashboard?.nodes?.esp32_s3],
    ];
  }

  function setText(id, value) { const el = $(id); if (el) el.textContent = value; }
  function toggleClass(id, cls, on) { const el = $(id); if (el) el.classList.toggle(cls, on); }

  function nodeStats(data) {
    if (!data.length) return null;
    const temps = data.map(d => d.temperature).filter(Number.isFinite);
    const hums = data.map(d => d.humidity).filter(Number.isFinite);
    return {
      min: Math.min(...temps), max: Math.max(...temps), avg: temps.reduce((a,b) => a+b, 0) / temps.length,
      humMin: Math.min(...hums), humMax: Math.max(...hums), humAvg: hums.reduce((a,b) => a+b, 0) / hums.length,
      last: data[data.length - 1], first: data[0], count: data.length,
    };
  }

  // ---- dashboard refresh ----
  async function refreshDashboard() {
    try {
      const oldData = state.dashboard;
      state.dashboard = await loadDashboard();
      renderDashboard(oldData);
    } catch (error) {
      showToast(`Dashboard refresh failed: ${error.message}`, 'error');
      setText('system-note', 'Telemetry is temporarily unavailable. The dashboard will keep retrying automatically.');
      if (state.mode === 'public') {
        state.dashboard ||= { nodes: {}, server: {} };
        const freshness = getPublicSnapshotFreshness(state.dashboard);
        renderPublicFreshness(state.dashboard, freshness);
        setText('server-overall-state', freshness.state === 'clock-skew' ? 'SNAPSHOT CLOCK ERROR' : 'PUBLIC DATA UNVERIFIED');
        setText('server-overall-detail', `${freshness.message} The latest GitHub Pages refresh failed (${error.message}).`);
      }
    }
  }

  async function refreshOutage() {
    try {
      state.outage = await loadOutage();
      renderOutageDays();
      updateOutageCountdown();
    } catch (error) {
      showToast(`Outage schedule unavailable: ${error.message}`, 'error');
    }
  }

  function animateValue(elementId, newValue, prefix = '', suffix = '', duration = 400) {
    const el = $(elementId);
    if (!el) return;
    const old = parseFloat(el.textContent.replace(/[^0-9.-]/g, ''));
    if (Number.isNaN(old) || old === newValue) {
      el.textContent = prefix + formatNumber(newValue, 1) + suffix;
      return;
    }
    const startTime = performance.now();
    const startVal = old;
    const endVal = newValue;
    function update(now) {
      const progress = Math.min((now - startTime) / duration, 1);
      const eased = 1 - Math.pow(1 - progress, 3);
      const current = startVal + (endVal - startVal) * eased;
      el.textContent = prefix + formatNumber(current, 1) + suffix;
      if (progress < 1) requestAnimationFrame(update);
      else el.textContent = prefix + formatNumber(endVal, 1) + suffix;
    }
    requestAnimationFrame(update);
  }

  function renderDashboard(oldData) {
    const d = state.dashboard;
    const nodes = d?.nodes || {};
    const server = d?.server || {};
    const publicFreshness = state.mode === 'public' ? getPublicSnapshotFreshness(d) : null;
    if (publicFreshness) state.publicFreshness = publicFreshness;

    const displayNodes = {};
    for (const [board, sourceNode] of Object.entries(nodes)) {
      const node = { ...sourceNode };
      if (state.mode === 'public') {
        const sampleTime = Date.parse(node.last_seen || '');
        const sampleAge = Number.isFinite(sampleTime) ? (Date.now() - sampleTime) / 1000 : Infinity;
        node.public_stale = !Number.isFinite(sampleAge) || sampleAge < -60 || sampleAge > CONFIG.publicSnapshotStaleSeconds;
        node.online = Boolean(node.online) && !node.public_stale;
      }
      displayNodes[board] = node;
    }

    const onlineCount = Object.values(displayNodes).filter(n => n?.online).length;
    const allGood = onlineCount === Object.keys(displayNodes).length && Object.keys(displayNodes).length > 0;
    const publicStale = publicFreshness && publicFreshness.state !== 'fresh';
    setText('system-status', state.mode === 'public' && publicStale
      ? (publicFreshness.state === 'clock-skew' ? 'SNAPSHOT CLOCK ERROR' : 'PUBLIC DATA DELAYED')
      : allGood ? 'ALL SYSTEMS STABLE' : onlineCount ? `${onlineCount}/2 NODES ONLINE` : 'TELEMETRY DEGRADED');
    setText('connection-text', state.mode === 'local' ? 'LOCAL API' : `PUBLIC SNAPSHOT · ${publicFreshness?.label || 'CHECKING'}`);
    $('connection-pill')?.querySelector('.pulse-dot')?.style && ($('connection-pill').querySelector('.pulse-dot').style.background = state.mode === 'public' && publicStale ? 'var(--amber)' : allGood ? 'var(--green)' : 'var(--amber)');

    setText('hero-uptime', state.mode === 'public' ? 'STATIC' : formatDuration(server.uptime_seconds));
    setText('hero-poll', server.last_poll ? formatRelative(server.last_poll) : '--');
    setText('hero-sync', state.mode === 'public'
      ? (publicFreshness?.ageSeconds == null ? publicFreshness?.label || '--' : `${formatDuration(publicFreshness.ageSeconds)} ago`)
      : server.last_sync_success_at ? formatRelative(server.last_sync_success_at) : server.last_publish ? formatRelative(server.last_publish) : '--');
    setText('hero-samples', formatNumber(Object.values(displayNodes).reduce((a, n) => a + (Number(n?.samples) || 0), 0)));
    setText('health-worker', state.mode === 'local' ? (d.config ? 'Running' : 'Unknown') : 'Published snapshot');
    setText('health-github', state.mode === 'public'
      ? (publicFreshness?.label || 'Unknown')
      : server.publish_ok === true ? 'Synced' : server.publish_ok === false ? 'Degraded' : 'Waiting');
    setText('health-threshold', `${formatNumber(d?.thresholds?.temperature_alert_c ?? d?.config?.temperature_alert_c ?? CONFIG.tempAlertDefault, 0)} °C`);

    const powerStatus = state.mode === 'public' && publicStale
      ? 'Data delayed'
      : allGood ? 'Stable' : (onlineCount > 0 ? 'Partial' : 'Offline');
    setText('health-power', powerStatus);
    setText('system-note', state.mode === 'local'
      ? 'Local control plane is active. Sensor polling, market proxy and GitHub publication run independently.'
      : publicFreshness?.message || 'Public snapshot mode. Freshness will be checked against the snapshot timestamp.');
    $('health-orb')?.style && ($('health-orb').style.background = state.mode === 'public' && publicStale ? 'var(--amber)' : allGood ? 'var(--green)' : 'var(--amber)');

    renderPublicFreshness(d, publicFreshness);
    const threshold = d?.thresholds?.temperature_alert_c ?? d?.config?.temperature_alert_c ?? CONFIG.tempAlertDefault;
    for (const [board, node] of Object.entries(displayNodes)) {
      const oldNode = oldData?.nodes?.[board] || {};
      renderNode(board, node, threshold, oldNode);
    }
  }

  function getPublicSnapshotFreshness(payload) {
    const snapshotTimestamp = Date.parse(payload?.server?.publish_attempt_at || payload?.server?.snapshot_created_at || payload?.generated_at || '');
    if (!Number.isFinite(snapshotTimestamp)) {
      return { state: 'unknown', label: 'UNVERIFIED', ageSeconds: null, sampleAgeSeconds: null,
        message: 'No valid snapshot timestamp is available. The public data cannot be confirmed as current.' };
    }
    const now = Date.now();
    const rawAge = (now - snapshotTimestamp) / 1000;
    if (rawAge < -60) {
      const ahead = Math.abs(rawAge);
      return { state: 'clock-skew', label: 'CLOCK AHEAD', ageSeconds: null, sampleAgeSeconds: null,
        message: `The repository snapshot timestamp is ${formatDuration(ahead)} ahead of this browser clock. It is not marked as recently synchronized.` };
    }
    const ageSeconds = Math.max(0, rawAge);
    const nodeEntries = Object.entries(payload?.nodes || {});
    const sampleTimes = nodeEntries.map(([, node]) => Date.parse(node?.last_seen || '')).filter(Number.isFinite);
    const latestSample = sampleTimes.length ? Math.max(...sampleTimes) : NaN;
    const activeDay = payload?.server?.active_day;
    const activeDayFiles = payload?.server?.active_day_files;
    const hasFileInventory = Boolean(activeDay && activeDayFiles && typeof activeDayFiles === 'object' && !Array.isArray(activeDayFiles));
    const activeDayFileCount = hasFileInventory ? Object.keys(activeDayFiles).filter(name => Number(activeDayFiles[name]?.rows) > 0).length : null;
    const missingCurrentFiles = hasFileInventory ? nodeEntries.filter(([board, node]) => {
      const sampleAt = Date.parse(node?.last_seen || '');
      const recentlyOnline = Number.isFinite(sampleAt) && (now - sampleAt) >= -120000 && (now - sampleAt) <= 15 * 60 * 1000;
      return recentlyOnline && !(Number(activeDayFiles[`${board}_${activeDay}.csv`]?.rows) > 0);
    }).map(([board]) => board) : [];
    const rawSampleAge = Number.isFinite(latestSample) ? (now - latestSample) / 1000 : Infinity;
    if (Number.isFinite(rawSampleAge) && rawSampleAge < -60) {
      return { state: 'clock-skew', label: 'SENSOR CLOCK AHEAD', ageSeconds, sampleAgeSeconds: null,
        message: 'At least one sensor timestamp is in the future. The public telemetry is treated as unverified until the clock is corrected.' };
    }
    const sampleAgeSeconds = Number.isFinite(rawSampleAge) ? Math.max(0, rawSampleAge) : null;
    const staleNodeNames = nodeEntries.filter(([board, node]) => {
      const sampleAt = Date.parse(node?.last_seen || '');
      if (!Number.isFinite(sampleAt)) return true;
      const sampleAge = (now - sampleAt) / 1000;
      return node?.online === false || sampleAge < -60 || sampleAge > CONFIG.publicSnapshotStaleSeconds;
    }).map(([board]) => board);
    let stateName = ageSeconds <= CONFIG.publicSnapshotFreshSeconds ? 'fresh'
      : ageSeconds <= CONFIG.publicSnapshotStaleSeconds ? 'delayed' : 'stale';
    if (!hasFileInventory || activeDayFileCount == null || activeDayFileCount === 0 || missingCurrentFiles.length || staleNodeNames.length) stateName = 'stale';
    if (sampleAgeSeconds == null || sampleAgeSeconds > CONFIG.publicSnapshotStaleSeconds) stateName = 'stale';
    else if (sampleAgeSeconds > CONFIG.publicSnapshotFreshSeconds && stateName === 'fresh') stateName = 'delayed';
    const label = stateName === 'fresh' ? 'FRESH' : stateName === 'delayed' ? 'DELAYED' : 'STALE';
    const fileNote = activeDayFileCount == null
      ? 'Current-day CSV inventory is missing.'
      : `${activeDayFileCount} current-day CSV file(s) contain recorded samples.`;
    const missingNote = missingCurrentFiles.length
      ? ` Missing current-day files for: ${missingCurrentFiles.join(', ')}.`
      : '';
    const nodeNote = staleNodeNames.length
      ? ` Unavailable or stale sensors: ${staleNodeNames.join(', ')}.`
      : '';
    const sampleNote = sampleAgeSeconds == null ? 'latest sensor sample time is unknown' : `latest sensor sample is ${formatDuration(sampleAgeSeconds)} old`;
    const message = stateName === 'fresh'
      ? `Last confirmed GitHub publish was ${formatDuration(ageSeconds)} ago; ${sampleNote}. ${fileNote}`
      : stateName === 'delayed'
        ? `Public telemetry is delayed: last confirmed publish ${formatDuration(ageSeconds)} ago; ${sampleNote}. ${fileNote}${nodeNote}`
        : `Public telemetry is stale or incomplete: last confirmed publish ${formatDuration(ageSeconds)} ago; ${sampleNote}. ${fileNote}${missingNote}${nodeNote} Do not use these values as live readings.`;
    return { state: stateName, label, ageSeconds, sampleAgeSeconds, snapshotTimestamp, latestSample, activeDayFileCount, message };
  }

  function renderPublicFreshness(payload, freshness) {
    const panel = $('public-freshness');
    if (!panel) return;
    if (state.mode !== 'public') {
      panel.hidden = true;
      return;
    }
    panel.hidden = false;
    panel.dataset.state = freshness?.state || 'unknown';
    setText('public-freshness-state', freshness?.label || 'UNVERIFIED');
    setText('public-snapshot-age', freshness?.ageSeconds == null ? freshness?.label || '--' : `${formatDuration(freshness.ageSeconds)} ago`);
    setText('public-last-sensor', freshness?.sampleAgeSeconds == null ? 'Unknown / clock issue' : `${formatDuration(freshness.sampleAgeSeconds)} ago`);
    setText('public-day-files', freshness?.activeDayFileCount == null ? 'Unverified' : `${freshness.activeDayFileCount} file(s)`);
    setText('public-freshness-note', freshness?.message || 'Snapshot freshness is not available.');
  }


  async function renderNodeData(board) {
    try {
      const data = await loadData(board, 'daily', tehranDateISO());
      const stats = nodeStats(data);
      const node = state.dashboard?.nodes?.[board];
      if (stats && node) {
        animateValue(`temp-${board}`, stats.last.temperature, '', '°');
        animateValue(`hum-${board}`, stats.last.humidity, '', '%');
        const rangeText = `${formatNumber(stats.min,1)} / ${formatNumber(stats.max,1)}°`;
        const avgText = `${formatNumber(stats.avg,1)}°`;
        setText(`range-${board}`, rangeText);
        setText(`avg-${board}`, avgText);
        setText(`latency-${board}`, node.latency_ms == null ? '--' : `${formatNumber(node.latency_ms)} ms`);
        setText(`samples-${board}`, formatNumber(node.samples ?? stats.count));
        setText(`updated-${board}`, node.last_seen ? `Last sample ${formatRelative(node.last_seen)}` : 'No successful sample yet');
        toggleClass(`alert-${board}`, 'hidden', stats.max <= Number(state.dashboard?.thresholds?.temperature_alert_c ?? CONFIG.tempAlertDefault));
      }
    } catch (_) {}
  }

  function renderNode(board, node, threshold, oldNode) {
    const root = $(`room-${board}`);
    if (!root) return;
    const online = Boolean(node?.online);
    const stale = state.mode === 'public' && Boolean(node?.public_stale);
    const dot = root.querySelector('.status-dot');
    dot.style.background = online ? 'var(--green)' : stale ? 'var(--amber)' : 'var(--red)';
    dot.style.boxShadow = online ? '0 0 0 5px rgba(81,227,155,.2)' : stale ? '0 0 0 5px rgba(255,201,107,.18)' : '0 0 0 5px rgba(255,111,142,.2)';
    root.querySelector('.node-state-text').textContent = stale ? 'STALE DATA' : online ? 'ONLINE' : 'OFFLINE';

    const newTemp = node?.temperature;
    const newHum = node?.humidity;
    if (newTemp != null) animateValue(`temp-${board}`, newTemp, '', '°');
    else setText(`temp-${board}`, '--');
    if (newHum != null) animateValue(`hum-${board}`, newHum, '', '%');
    else setText(`hum-${board}`, '--');

    setText(`latency-${board}`, node?.latency_ms == null ? '--' : `${formatNumber(node.latency_ms)} ms`);
    setText(`samples-${board}`, formatNumber(node?.samples ?? 0));
    setText(`updated-${board}`, node?.last_seen ? `Last sample ${formatRelative(node.last_seen)}` : 'No successful sample yet');
    toggleClass(`alert-${board}`, 'hidden', !(Number(node?.temperature) > threshold));

    renderNodeData(board);
  }

  function formatDuration(seconds) {
    if (!Number.isFinite(Number(seconds))) return '--';
    const total = Math.max(0, Math.floor(Number(seconds)));
    const days = Math.floor(total / 86400); const hours = Math.floor((total % 86400) / 3600); const mins = Math.floor((total % 3600) / 60);
    return days ? `${days}d ${hours}h` : `${hours}h ${mins}m`;
  }

  function formatRelative(value) {
    const d = new Date(value);
    if (Number.isNaN(d.getTime())) return '--';
    const deltaMs = Date.now() - d.getTime();
    if (deltaMs < -60000) return `clock ahead by ${formatDuration(Math.abs(deltaMs) / 1000)}`;
    const minutes = Math.floor(deltaMs / 60000);
    if (minutes < 1) return 'just now';
    if (minutes < 60) return `${minutes}m ago`;
    const hours = Math.floor(minutes / 60);
    if (hours < 24) return `${hours}h ago`;
    return formatDate(d, {month:'short',day:'numeric',hour:'2-digit',minute:'2-digit'});
  }

  // ---- chart ----
  async function renderChart() {
    const seq = ++state.requestSeq;
    try {
      const data = state.board === 'combined'
        ? await loadCombinedData()
        : await loadData(state.board, state.range, state.date);
      if (seq !== state.requestSeq) return;
      state.lastData = data;
      const count = Array.isArray(data) ? data.length : (data.a.length + data.b.length);
      $('chart-empty').classList.toggle('hidden', count > 0);
      setText('chart-summary', count ? `${formatNumber(count)} samples • ${state.range}` : 'No data loaded');
      drawChart(data);
      updateInsights(data);
    } catch (error) {
      showToast(`Chart data failed: ${error.message}`, 'error');
      $('chart-empty').classList.remove('hidden');
    }
  }

  async function loadCombinedData() {
    const [a, b] = await Promise.all([
      loadData('esp32_1', state.range, state.date),
      loadData('esp32_s3', state.range, state.date),
    ]);
    return { a, b };
  }

  function drawChart(payload) {
    if (!window.Chart) {
      setText('chart-summary', 'Chart library unavailable — readings, tables, and CSV export remain available.');
      toggleClass('chart-empty', 'hidden', false);
      return;
    }
    const count = Array.isArray(payload) ? payload.length : (payload.a.length + payload.b.length);
    toggleClass('chart-empty', 'hidden', count > 0);
    const canvas = $('main-chart');
    if (state.chart) state.chart.destroy();

    const css = getComputedStyle(document.documentElement);
    const text = css.getPropertyValue('--muted').trim();
    const grid = css.getPropertyValue('--line').trim();
    const purple = css.getPropertyValue('--purple').trim();
    const cyan = css.getPropertyValue('--cyan').trim();
    const amber = css.getPropertyValue('--amber').trim();

    let labels = [];
    let datasets = [];
    if (state.board === 'combined') {
      const a = payload.a.slice(-CONFIG.chartMaxPoints), b = payload.b.slice(-CONFIG.chartMaxPoints);
      const maxLen = Math.max(a.length, b.length);
      labels = Array.from({length:maxLen}, (_,i) => i < a.length ? `${a[i].time}` : i < b.length ? `${b[i].time}` : '');
      datasets = [
        makeDataset('Room 1 • Temp', a.map(x=>x.temperature), purple, 'y'),
        makeDataset('Room 1 • Hum', a.map(x=>x.humidity), cyan, 'y1'),
        makeDataset('Room 2 • Temp', b.map(x=>x.temperature), amber, 'y'),
        makeDataset('Room 2 • Hum', b.map(x=>x.humidity), 'rgba(110, 255, 190, .95)', 'y1'),
      ];
    } else {
      const data = payload.slice(-CONFIG.chartMaxPoints);
      labels = data.map(d => data.length > 500 && d.date ? `${d.date.slice(5)} ${d.time.slice(0,5)}` : d.time.slice(0,5));
      datasets = [
        makeDataset('Temperature', data.map(x=>x.temperature), purple, 'y'),
        makeDataset('Humidity', data.map(x=>x.humidity), cyan, 'y1'),
      ];
    }

    state.chart = new Chart(canvas, {
      type:'line', data:{labels,datasets},
      options:{
        responsive:true, maintainAspectRatio:false, interaction:{mode:'index',intersect:false},
        plugins:{
          legend:{labels:{color:text,font:{size:11,weight:'600'},usePointStyle:true,boxWidth:8}},
          tooltip:{backgroundColor:'rgba(8,16,30,.92)',titleColor:'#fff',bodyColor:'#c1ccdd',borderColor:grid,borderWidth:1,padding:10},
          zoom:{pan:{enabled:true,mode:'x'},zoom:{wheel:{enabled:true},pinch:{enabled:true},mode:'x'}}
        },
        scales:{
          x:{ticks:{color:text,maxTicksLimit:9,font:{size:9}},grid:{color:'transparent'}},
          y:{position:'left',beginAtZero:false,ticks:{color:text,font:{size:9}},grid:{color:grid}},
          y1:{position:'right',beginAtZero:true,max:100,ticks:{color:text,font:{size:9}},grid:{drawOnChartArea:false}},
        },
        elements:{line:{tension:.32,borderWidth:2},point:{radius:0,hoverRadius:4}},
        animation:{duration:450},
      }
    });
  }

  function makeDataset(label, data, color, axis) { return {label, data, yAxisID:axis, borderColor:color, backgroundColor:'transparent', spanGaps:true, fill:false}; }

  function updateInsights(payload) {
    const data = state.board === 'combined' ? payload.a.concat(payload.b).sort((a,b)=>(a.date+a.time).localeCompare(b.date+b.time)) : payload;
    if (!data.length) { setText('insight-temp','--'); setText('insight-hum','--'); setText('insight-alert','All clear'); return; }
    const stats = nodeStats(data);
    const first = data[0], last = data[data.length - 1];
    const dt = Number(last.temperature) - Number(first.temperature);
    const dh = Number(last.humidity) - Number(first.humidity);
    setText('insight-temp', dt > .5 ? `Rising +${formatNumber(dt,1)}°C` : dt < -.5 ? `Falling ${formatNumber(dt,1)}°C` : 'Stable');
    setText('insight-hum', dh > 2 ? `Rising +${formatNumber(dh,0)}%` : dh < -2 ? `Falling ${formatNumber(dh,0)}%` : 'Stable');
    setText('insight-temp-note', `Range ${formatNumber(stats.min,1)}–${formatNumber(stats.max,1)}°C • average ${formatNumber(stats.avg,1)}°C.`);
    setText('insight-hum-note', `Average ${formatNumber(stats.humAvg,0)}% • range ${formatNumber(stats.humMin,0)}–${formatNumber(stats.humMax,0)}%.`);
    const threshold = state.dashboard?.thresholds?.temperature_alert_c ?? state.dashboard?.config?.temperature_alert_c ?? CONFIG.tempAlertDefault;
    const hot = stats.max > threshold;
    setText('insight-alert', hot ? 'Temperature alert active' : 'All clear');
    setText('insight-alert-note', hot ? `A sample exceeded ${formatNumber(threshold,0)} °C.` : `No sample exceeded ${formatNumber(threshold,0)} °C in this range.`);
  }

  // ---- outage ----
  function renderOutageDays() {
    const schedule = state.outage?.schedule || state.outage || {};
    const todayISO = tehranDateISO();
    const yesterdayISO = shiftISO(todayISO, -1);
    const tomorrowISO = shiftISO(todayISO, 1);
    setOutageDay('yesterday', yesterdayISO, schedule[yesterdayISO]);
    setOutageDay('today', todayISO, schedule[todayISO]);
    setOutageDay('tomorrow', tomorrowISO, schedule[tomorrowISO]);
    const ref = findReference(schedule, todayISO);
    if (ref) setText('reference-banner', `${formatHumanDate(ref.date)} • ${ref.start}–${ref.end}`);
  }

  function setOutageDay(prefix, dateISO, item) {
    setText(`${prefix}-date`, formatOutageDate(dateISO));
    const target = `${prefix}-outage`;
    if (!item) setText(target, dateIsFriday(dateISO) ? 'No outage • Friday' : 'No outage scheduled');
    else setText(target, `${item.start} – ${item.end}`);
  }

  function formatOutageDate(iso) {
    const date = parseISOAsUTCDate(iso);
    return `${formatDate(date, {weekday:'short',month:'short',day:'numeric'})} • ${formatJalali(date)}`;
  }

  function formatHumanDate(iso) {
    const date = parseISOAsUTCDate(iso);
    return formatDate(date, {weekday:'short',month:'short',day:'numeric'});
  }

  function parseISOAsUTCDate(iso) { return new Date(`${iso}T12:00:00Z`); }

  function shiftISO(iso, days) {
    const d = parseISOAsUTCDate(iso); d.setUTCDate(d.getUTCDate() + days); return d.toISOString().slice(0,10);
  }

  function dateIsFriday(iso) { return parseISOAsUTCDate(iso).getUTCDay() === 5; }

  function findReference(schedule, todayISO) {
    const keys = Object.keys(schedule).filter(validISO).sort();
    const current = keys.find(k => k === todayISO);
    if (current) return {date:current,start:schedule[current].start,end:schedule[current].end};
    const recent = keys[keys.length - 1];
    return recent ? {date:recent,start:schedule[recent].start,end:schedule[recent].end} : null;
  }

  function validISO(x) { return /^\d{4}-\d{2}-\d{2}$/.test(x); }

  function updateOutageCountdown() {
    if (state.outageTick) clearTimeout(state.outageTick);
    const schedule = state.outage?.schedule || state.outage || {};
    const now = Date.now();
    const todayISO = tehranDateISO();
    const todayItem = schedule[todayISO];
    const [hh,mm] = new Intl.DateTimeFormat('en-GB',{timeZone:CONFIG.timezone,hour:'2-digit',minute:'2-digit',hour12:false}).format(new Date()).split(':').map(Number);
    const minsNow = hh * 60 + mm;

    if (todayItem) {
      const startM = toMinutes(todayItem.start), endM = toMinutes(todayItem.end);
      const startEpoch = localDateTime(todayISO, todayItem.start), endEpoch = localDateTime(todayISO, todayItem.end);
      if (now >= startEpoch && now < endEpoch) {
        const remaining = Math.ceil((endEpoch - now) / 1000);
        setPowerState(false, 'POWER OFF', 'Time until power returns');
        setText('countdown-label', 'POWER CUT ACTIVE');
        setText('outage-countdown', hhmmssFromSeconds(remaining));
        setText('outage-message', `Power is currently OFF. It should return at ${todayItem.end}.`);
        setText('outage-start-time', todayItem.start);
        setText('outage-end-time', todayItem.end);
        const progress = ((minsNow - startM) / (endM - startM)) * 100;
        $('outage-progress').style.width = `${Math.max(0,Math.min(100,progress))}%`;
        const next = findNextOutage(schedule, todayISO, 1);
        setText('next-outage-time', next ? `${formatHumanDate(next.date)} • ${next.start}` : '--');
      } else if (now < startEpoch) {
        const remaining = Math.ceil((startEpoch - now) / 1000);
        setPowerState(true, 'POWER ON', 'Time until next outage');
        setText('countdown-label', 'UNTIL NEXT OUTAGE');
        setText('outage-countdown', hhmmssFromSeconds(remaining));
        setText('outage-message', `Next outage today: ${todayItem.start}–${todayItem.end}.`);
        setText('outage-start-time', todayItem.start); setText('outage-end-time', todayItem.end); $('outage-progress').style.width='0%';
        const next = {date:todayISO,start:todayItem.start,end:todayItem.end};
        setText('next-outage-time', `${formatHumanDate(next.date)} • ${next.start}`);
      } else {
        setPowerState(true, 'POWER ON', 'Next outage');
        const next = findNextOutage(schedule, todayISO, 1);
        if (next) {
          const remaining = Math.ceil((localDateTime(next.date, next.start) - now) / 1000);
          setText('countdown-label', 'UNTIL NEXT OUTAGE'); setText('outage-countdown', hhmmssFromSeconds(remaining));
          setText('outage-message', `Today's outage has ended. Next: ${formatHumanDate(next.date)} at ${next.start}.`);
          setText('outage-start-time', todayItem.start); setText('outage-end-time', todayItem.end); $('outage-progress').style.width='100%';
          setText('next-outage-time', `${formatHumanDate(next.date)} • ${next.start}`);
        } else { setText('outage-countdown','--:--:--'); setText('outage-message','No upcoming outage found in the current schedule window.'); }
      }
    } else {
      setPowerState(true, dateIsFriday(todayISO) ? 'POWER ON • FRIDAY' : 'POWER ON', 'Next scheduled outage');
      const next = findNextOutage(schedule, todayISO, 1);
      if (next) {
        const remaining = Math.ceil((localDateTime(next.date, next.start) - now) / 1000);
        setText('countdown-label', 'UNTIL NEXT OUTAGE'); setText('outage-countdown', hhmmssFromSeconds(remaining));
        setText('outage-message', dateIsFriday(todayISO) ? `No outage is scheduled on Friday. Next: ${formatHumanDate(next.date)} at ${next.start}.` : `No outage is scheduled today. Next: ${formatHumanDate(next.date)} at ${next.start}.`);
        setText('outage-start-time','--:--'); setText('outage-end-time','--:--'); setText('next-outage-time',`${formatHumanDate(next.date)} • ${next.start}`); $('outage-progress').style.width='0%';
      }
    }
    state.outageTick = setTimeout(updateOutageCountdown, 1000);
  }

  function toMinutes(v){const [h,m]=v.split(':').map(Number);return h*60+m;}

  function findNextOutage(schedule, fromISO, startOffset=1) {
    const candidates = Object.keys(schedule).filter(validISO).map(date => ({date,...schedule[date]})).filter(x => x.date >= fromISO && x.date !== fromISO).sort((a,b)=>a.date.localeCompare(b.date));
    return candidates[0] || null;
  }

  function setPowerState(on, title, sub) {
    const el = $('power-state'); if (!el) return; el.querySelector('.power-dot').style.background = on ? 'var(--green)' : 'var(--red)'; el.querySelector('strong').textContent = title; setText('countdown-label', sub);
  }

  function openOutageEditor() {
    if (state.mode !== 'local') { showToast('Schedule editing is available from the local server only.', 'error'); return; }
    const todayISO = tehranDateISO(); const schedule = state.outage?.schedule || {};
    const item = schedule[todayISO] || {start:'13:00',end:'15:00'};
    $('outage-date').value = todayISO; $('outage-start').value = item.start; updateEndPreview(); $('outage-modal').showModal();
  }

  function updateEndPreview() {
    const start = $('outage-start').value; if (!start) return;
    const end = hhmm(toMinutes(start) + 120); $('outage-end').value = end; setText('outage-preview', `${$('outage-date').value || '--'} • ${start}–${end}`);
  }

  async function saveOutage() {
    const date = $('outage-date').value, start = $('outage-start').value, end = $('outage-end').value;
    if (!date || !start || !end) return;
    try {
      const resp = await fetchWithTimeout('/api/outage/update', {method:'POST',headers:adminHeaders({'Content-Type':'application/json'}),body:JSON.stringify({date,start,end})}, 7000);
      const data = await safeJson(resp);
      state.outage = {schedule:data.schedule,timezone:CONFIG.timezone};
      $('outage-modal').close(); renderOutageDays(); updateOutageCountdown();
      showToast(data.published ? 'Outage cycle updated and published.' : 'Outage cycle updated locally. GitHub publish is unavailable.', data.published ? 'ok' : 'error');
    } catch (error) { showToast(`Could not update outage: ${error.message}`, 'error'); }
  }

  async function showTable() {
    try {
      const data = state.board === 'combined' ? await loadCombinedData() : await loadData(state.board,state.range,state.date);
      const rows = state.board === 'combined' ? [...data.a.map(x=>({...x,board:'Room 1'})),...data.b.map(x=>({...x,board:'Room 2'}))].sort((a,b)=>(a.date+a.time).localeCompare(b.date+b.time)) : data.map(x=>({...x,board:state.board==='esp32_1'?'Room 1':'Room 2'}));
      renderTable('data-table-body', rows.slice(-150)); renderTable('modal-table-body', rows.slice(-500)); $('data-modal').showModal();
    } catch (error) { showToast(`Table load failed: ${error.message}`, 'error'); }
  }

  function renderTable(id, rows) {
    const body = $(id); if (!body) return;
    body.innerHTML = rows.map(row => `<tr><td>${escapeHTML(row.date)}</td><td>${escapeHTML(row.time)}</td><td><strong>${escapeHTML(row.board)}</strong></td><td>${formatNumber(row.temperature,2)} °C</td><td>${formatNumber(row.humidity,1)} %</td></tr>`).join('');
    toggleClass('table-empty','hidden',rows.length>0);
  }

  function escapeHTML(value){return String(value).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}

  async function exportCSV() {
    try {
      const payload = state.board === 'combined' ? await loadCombinedData() : {data: await loadData(state.board,state.range,state.date)};
      const rows = state.board === 'combined' ? [...payload.a.map(x=>({...x,board:'Room 1'})),...payload.b.map(x=>({...x,board:'Room 2'}))] : payload.data.map(x=>({...x,board:state.board}));
      if (!rows.length) return showToast('There is no data to export.', 'error');
      const csv = ['date,time,board,temperature,humidity', ...rows.map(r=>[r.date,r.time,r.board,r.temperature,r.humidity].map(v=>`"${String(v).replaceAll('"','""')}"`).join(','))].join('\n');
      const blob = new Blob([csv],{type:'text/csv;charset=utf-8'}); const url=URL.createObjectURL(blob); const a=document.createElement('a'); a.href=url; a.download=`pysmarthome_${state.board}_${state.range}_${state.date}.csv`; a.click(); URL.revokeObjectURL(url);
      showToast('CSV export ready.', 'ok');
    } catch (error) { showToast(`Export failed: ${error.message}`, 'error'); }
  }

  function applyTheme(theme) {
    const selected = THEMES.includes(theme) ? theme : 'midnight';
    document.documentElement.dataset.theme = selected;
    localStorage.setItem('psh-theme', selected);
    if ($('theme-select')) $('theme-select').value = selected;
  }

  function adminHeaders(extra = {}) {
    const headers = { ...extra };
    const key = $('admin-key')?.value?.trim() || sessionStorage.getItem('psh-admin-key') || '';
    if (key) headers['X-Admin-Key'] = key;
    return headers;
  }

  function bytesLabel(bytes) {
    const value = Number(bytes) || 0;
    if (value < 1024) return `${value} B`;
    if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KiB`;
    return `${(value / (1024 * 1024)).toFixed(2)} MiB`;
  }

  async function refreshFiles() {
    if (state.mode !== 'local') return;
    setText('files-status', 'Refreshing the data directory…');
    try {
      const response = await fetchWithTimeout('/api/files', {}, 5000);
      const payload = await safeJson(response);
      state.files = Array.isArray(payload.files) ? payload.files : [];
      renderFiles();
      setText('files-status', `${state.files.length} permitted data file(s) • files are stored in the project's data/ folder.`);
    } catch (error) {
      setText('files-status', `Could not read files: ${error.message}`);
      showToast(`File list failed: ${error.message}`, 'error');
    }
  }

  function renderSyncStatus(payload) {
    const badge = $('sync-state-badge');
    const button = $('sync-now-btn');
    if (!badge) return;

    const syncPanel = $('sync-overview');
    if (state.mode !== 'local') {
      badge.textContent = 'PUBLIC MIRROR';
      badge.dataset.state = 'public';
      if (syncPanel) syncPanel.dataset.state = 'public';
      setText('sync-last-success', '--');
      setText('sync-files-count', '--');
      setText('sync-pending-count', '--');
      setText('sync-retry-state', 'Read only');
      setText('sync-detail-line', 'GitHub Pages is a read-only mirror. Start the local PC server to run repairs, download missing files, and publish queued sensor history.');
      if (button) button.hidden = true;
      return;
    }

    const data = payload || state.sync || {};
    state.sync = data;
    const enabled = Boolean(data.enabled);
    const failures = Number(data.consecutive_failures) || 0;
    const pending = Number(data.pending_local) || 0;
    const pendingKnown = data.pending_known === true;
    const hasError = Boolean(data.last_error);
    const authRequired = Boolean(data.auth_required);
    const authKind = data.auth_error_kind || data.last_error_kind || 'authentication';
    const authHttpStatus = Number(data.auth_http_status) || (authKind === 'permissions' ? 403 : 401);
    const stateName = !enabled ? 'local' : authRequired ? (authKind === 'permissions' ? 'permissions' : 'auth') : hasError ? 'retrying' : pending > 0 ? 'pending' : 'protected';
    const labels = { local: 'LOCAL ONLY', auth: 'TOKEN INVALID', permissions: 'PERMISSION', retrying: 'RETRYING', pending: 'PENDING', protected: 'PROTECTED' };
    badge.textContent = labels[stateName];
    badge.dataset.state = stateName;
    if (syncPanel) syncPanel.dataset.state = stateName;

    const lastSuccess = data.last_success_at ? new Date(data.last_success_at) : null;
    setText('sync-last-success', lastSuccess && !Number.isNaN(lastSuccess.getTime()) ? formatRelative(lastSuccess.toISOString()) : 'Not yet');
    setText('sync-files-count', formatNumber(data.local_files ?? data.remote_files ?? 0));
    setText('sync-pending-count', enabled ? (pendingKnown ? formatNumber(pending) : 'Unverified') : '—');
    setText('sync-retry-state', !enabled ? 'Token needed' : authRequired ? 'Restart required' : hasError ? `${formatNumber(failures)} failure(s)` : 'Automatic');

    let detail = '';
    if (!enabled) {
      detail = 'GitHub sync is disabled because no valid token is configured. Local sensor collection continues normally; configure PYSMART_GITHUB_TOKEN in .env or config.txt to enable recovery and cloud backup.';
    } else if (authRequired) {
      const permissionText = authKind === 'permissions' ? `GitHub denied repository access (HTTP ${authHttpStatus}). Check that the token targets mehrdadmb2/PySmartHome-PC and has Contents: Read and write permission.` : `GitHub rejected authentication (HTTP ${authHttpStatus}). The token is expired, revoked, incorrect, or temporarily blocked after repeated failed authentication attempts.`;
      detail = `${permissionText} Current source: ${data.credential_source || 'unknown'}. Update PYSMART_GITHUB_TOKEN in the project .env (or token in config.txt), then fully restart the local server. Sync is paused to avoid repeated 401 requests; local sensor polling and saved data continue normally.`;
    } else if (hasError) {
      detail = `Last sync error: ${data.last_error}. Local files are retained and automatic retry is active; the exact pending count is unverified until GitHub responds. Sensor polling is not blocked.`;
    } else if (data.last_success_at) {
      detail = `Two-way reconciliation is active • ${formatNumber(data.uploaded || 0)} uploaded • ${formatNumber(data.downloaded || 0)} downloaded • ${formatNumber(data.merged || 0)} merged • ${formatNumber(data.recovered || 0)} repaired in the last successful run.`;
    } else {
      detail = 'Waiting for the first complete reconciliation. Every local history file will be compared with the repository.';
    }
    setText('sync-detail-line', detail);
    if (button) {
      button.hidden = false;
      button.disabled = !enabled || authRequired || state.syncBusy;
      button.title = authRequired ? 'Update the GitHub token and restart the local server first.' : '';
      button.innerHTML = state.syncBusy ? '<span aria-hidden="true">◌</span> Reconciling…' : authRequired ? '<span aria-hidden="true">!</span> Update token & restart' : '<span aria-hidden="true">↻</span> Reconcile now';
    }
  }

  async function refreshSyncStatus() {
    if (state.mode !== 'local') {
      renderSyncStatus(null);
      return;
    }
    try {
      const response = await fetchWithTimeout('/api/sync/status', {}, 5500);
      const payload = await safeJson(response);
      renderSyncStatus(payload);
    } catch (error) {
      setText('sync-detail-line', `Sync status is temporarily unreachable (${error.message}). The server will retry automatically.`);
      const badge = $('sync-state-badge');
      if (badge) { badge.textContent = 'STATUS OFFLINE'; badge.dataset.state = 'retrying'; }
    }
  }

  async function runSyncNow() {
    if (state.mode !== 'local' || state.syncBusy) return;
    state.syncBusy = true;
    renderSyncStatus(state.sync);
    setText('sync-detail-line', 'Scanning local history and GitHub backups. Files are merged and committed as one atomic batch…');
    try {
      const response = await fetchWithTimeout('/api/sync/run', {
        method: 'POST', headers: adminHeaders(),
      }, 90000);
      const payload = await response.json();
      if (!response.ok || !payload.ok) throw new Error(payload.sync?.last_error || payload.error || 'Synchronization failed');
      renderSyncStatus(payload.sync);
      showToast('Local and GitHub data reconciliation completed.', 'ok');
      await refreshFiles();
    } catch (error) {
      showToast(`Sync will retry automatically: ${error.message}`, 'error');
      setText('sync-detail-line', `Manual reconciliation did not finish: ${error.message}. Your local files remain in place and the automatic retry queue is active.`);
    } finally {
      state.syncBusy = false;
      await refreshSyncStatus();
    }
  }

  function renderFiles() {
    const list = $('file-list');
    if (!list) return;
    if (!state.files.length) {
      list.innerHTML = '<div class="file-empty">No sensor CSV or published JSON files were found yet.</div>';
      return;
    }
    list.innerHTML = state.files.map(file => {
      const name = escapeHTML(file.name);
      const modified = escapeHTML(file.modified_at || 'Unknown date');
      const badge = file.kind === 'csv' ? 'CSV' : 'JSON';
      const deleteButton = file.deletable ? `<button class="file-action danger" data-file-action="delete" data-file-name="${name}" type="button">Delete</button>` : '';
      return `<article class="file-row"><span class="file-type">${badge}</span><div class="file-meta"><strong title="${name}">${name}</strong><small>${bytesLabel(file.size_bytes)} • ${modified}</small></div><div class="file-actions"><button class="file-action" data-file-action="download" data-file-name="${name}" type="button">Download</button>${deleteButton}</div></article>`;
    }).join('');
  }

  async function uploadDataFile() {
    const input = $('upload-file');
    const file = input?.files?.[0];
    if (!file) { showToast('Choose a sensor CSV file first.', 'error'); return; }
    if (file.size > 5 * 1024 * 1024) { showToast('File exceeds the 5 MiB upload limit.', 'error'); return; }
    const form = new FormData();
    form.append('file', file);
    if ($('overwrite-file')?.checked) form.append('overwrite', 'true');
    setText('files-status', `Validating and uploading ${file.name}…`);
    try {
      const response = await fetchWithTimeout('/api/upload', { method: 'POST', headers: adminHeaders(), body: form }, 12000);
      const payload = await response.json();
      if (!response.ok) throw new Error(payload.error || `HTTP ${response.status}`);
      showToast(`Uploaded ${payload.name}.`, 'ok');
      input.value = '';
      await refreshFiles();
    } catch (error) {
      setText('files-status', `Upload failed: ${error.message}`);
      showToast(`Upload failed: ${error.message}`, 'error');
    }
  }

  async function handleFileAction(action, filename) {
    if (action === 'download') {
      window.location.assign(`/api/download?name=${encodeURIComponent(filename)}`);
      return;
    }
    if (action !== 'delete' || !window.confirm(`Remove the local copy of ${filename}? If a GitHub backup exists, the next reconciliation will restore it. This action does not erase the cloud backup.`)) return;
    try {
      const response = await fetchWithTimeout(`/api/files/${encodeURIComponent(filename)}`, { method: 'DELETE', headers: adminHeaders() }, 7000);
      const payload = await response.json();
      if (!response.ok) throw new Error(payload.error || `HTTP ${response.status}`);
      showToast(`Removed local copy of ${filename}; GitHub backup is retained.`, 'ok');
      await refreshFiles();
    } catch (error) {
      showToast(`Delete failed: ${error.message}`, 'error');
    }
  }

  // ---- operations console / live server event stream ----
  async function refreshOperationsStatus() {
    if (state.operationsBusy) return;
    if (state.mode !== 'local') {
      const snapshot = state.dashboard || {};
      const freshness = getPublicSnapshotFreshness(snapshot);
      state.publicFreshness = freshness;
      renderPublicFreshness(snapshot, freshness);
      const stale = freshness.state !== 'fresh';
      setText('server-overall-state', freshness.state === 'fresh' ? 'PUBLIC SNAPSHOT FRESH' : freshness.state === 'clock-skew' ? 'SNAPSHOT CLOCK ERROR' : 'PUBLIC DATA STALE');
      setText('server-overall-detail', freshness.message);
      setText('runtime-uptime', 'STATIC');
      setText('runtime-http-state', 'GitHub Pages · read-only repository data');
      setText('runtime-poll-interval', '10 sec');
      setText('runtime-sensor-state', 'Local server polling cadence · published samples only');
      setText('runtime-sync-interval', '5 min');
      setText('runtime-sync-state', freshness.label === 'FRESH' ? 'Latest published snapshot is within the freshness window' : 'Last confirmed GitHub publication is delayed or unverified');
      setText('runtime-audit-due', '24 hours');
      setText('runtime-audit-state', 'Local server integrity audit · not live on Pages');
      setText('runtime-data-files', 'STATIC');
      setText('runtime-data-size', 'Repository CSV/JSON snapshot');
      setText('runtime-sync-duration', '--');
      setText('runtime-sync-last', freshness.ageSeconds == null ? freshness.label : `${formatDuration(freshness.ageSeconds)} since published snapshot`);
      setServiceState('service-http-state', 'PUBLIC', 'ok');
      setServiceState('service-sensors-state', stale ? 'STALE SNAPSHOT' : 'SNAPSHOT', stale ? 'warning' : 'ok');
      setServiceState('service-github-state', stale ? 'VERIFY AGE' : 'RECENT SNAPSHOT', stale ? 'warning' : 'ok');
      const marketPublic = state.marketPublicHealth;
      const marketPublicHealthy = Boolean(marketPublic && marketPublic.state === 'fresh');
      setServiceState('service-market-state', marketPublic ? (marketPublicHealthy ? 'FRESH' : 'STALE') : 'CHECKING', marketPublicHealthy ? 'ok' : 'warning');
      setText('runtime-service-count', `${(stale ? 1 : 3) + (marketPublicHealthy ? 1 : 0)} / 4 verified`);
      ['runtime-http-dot'].forEach(id => setRuntimeDot(id, 'ok'));
      ['runtime-sensor-dot','runtime-sync-dot'].forEach(id => setRuntimeDot(id, stale ? 'warning' : 'ok'));
      ['runtime-audit-dot','runtime-duration-dot'].forEach(id => setRuntimeDot(id, 'neutral'));
      setText('sidebar-home-state', stale ? 'Snapshot stale' : 'Snapshot');
      return;
    }

    state.operationsBusy = true;
    try {
      const response = await fetchWithTimeout('/api/diagnostics', {}, 4500);
      const diag = await safeJson(response);
      state.diagnostics = diag;
      const sync = diag.github_sync || {};
      const nodes = state.dashboard?.nodes || {};
      const nodeList = Object.values(nodes);
      const online = nodeList.filter(node => node?.online).length;
      const total = nodeList.length;
      const latestPoll = diag.last_poll ? Date.parse(diag.last_poll) : 0;
      const pollFresh = latestPoll > 0 && (Date.now() - latestPoll) < Math.max(15000, (Number(diag.poll_interval_seconds) || 10) * 3 * 1000);
      const syncEnabled = Boolean(diag.github_sync_enabled);
      const authProblem = Boolean(sync.auth_required) || /401|403|permission|credential|token/i.test(String(diag.publish_error || sync.last_error || ''));
      const syncProblem = Boolean(diag.publish_error || sync.last_error);
      const auditAt = diag.next_full_audit_at ? Date.parse(diag.next_full_audit_at) : 0;
      const auditRemaining = auditAt ? Math.max(0, Math.ceil((auditAt - Date.now()) / 1000)) : Number(diag.full_audit_interval_seconds) || 86400;
      const lastSuccessAt = diag.last_sync_success_at || sync.last_success_at;
      const lastAttemptAt = diag.last_sync_attempt_at || sync.last_attempt_at || diag.last_publish;
      const lastSuccessAge = lastSuccessAt ? Math.max(0, (Date.now() - Date.parse(lastSuccessAt)) / 1000) : Infinity;
      const syncFresh = Number.isFinite(lastSuccessAge) && lastSuccessAge <= (Number(diag.publish_interval_seconds) || 300) * 2;
      const lastSync = lastSuccessAt ? `${formatRelative(lastSuccessAt)}${syncFresh ? '' : ' · stale'}` : 'No confirmed success yet';
      const lastAudit = diag.last_full_audit_at ? formatRelative(diag.last_full_audit_at) : 'First full audit is scheduled 24 hours after startup';
      const fileCount = Number(diag.data_file_count) || 0;
      const dataBytes = Number(diag.data_bytes) || 0;

      setText('runtime-uptime', formatDuration(diag.uptime_seconds));
      setText('runtime-http-state', `HTTP API online · port ${diag.port || 5000}`);
      setRuntimeDot('runtime-http-dot', 'ok');

      setText('runtime-poll-interval', `${Number(diag.poll_interval_seconds) || 10} sec`);
      setText('runtime-sensor-state', `${Number(diag.poll_cycles) || 0} cycles · ${pollFresh ? 'last cycle ' + formatRelative(diag.last_poll) : 'waiting for fresh poll'}`);
      setRuntimeDot('runtime-sensor-dot', pollFresh ? (online === total && total > 0 ? 'ok' : 'warning') : 'error');

      setText('runtime-sync-interval', diag.sync_in_progress ? 'SYNCING' : `${Math.round((Number(diag.publish_interval_seconds) || 300) / 60)} min`);
      setText('runtime-sync-state', !syncEnabled
        ? 'Not configured · local telemetry remains active'
        : diag.sync_in_progress
          ? `Reconciliation in progress · started ${diag.sync_started_at ? formatRelative(diag.sync_started_at) : 'now'}`
          : `${lastSync}${syncProblem ? ' · last result needs attention' : syncFresh ? ' · verified success' : ' · verify GitHub credentials/network'}`);
      setRuntimeDot('runtime-sync-dot', !syncEnabled ? 'neutral' : diag.sync_in_progress ? 'warning' : syncProblem ? 'error' : syncFresh ? 'ok' : 'warning');

      setText('runtime-audit-due', diag.next_full_audit_at ? formatDuration(auditRemaining) : '24 hours');
      setText('runtime-audit-state', `${lastAudit}${sync.last_full_audit_files ? ` · ${formatNumber(sync.last_full_audit_files)} files checked` : ''}`);
      setRuntimeDot('runtime-audit-dot', sync.last_full_audit_error ? 'error' : auditRemaining <= 3600 ? 'warning' : 'ok');

      setText('runtime-data-files', `${formatNumber(fileCount)} files`);
      setText('runtime-data-size', `${formatBytes(dataBytes)} · local data directory`);
      setText('runtime-sync-duration', diag.last_sync_duration_seconds == null ? '--' : `${Number(diag.last_sync_duration_seconds).toFixed(1)}s`);
      const result = diag.last_sync_result || {};
      setText('runtime-sync-last', `${lastSync} · ↑${result.uploaded || 0} ↓${result.downloaded || 0} ∪${result.merged || 0}`);
      setText('runtime-sync-interval', diag.sync_in_progress ? 'SYNCING' : `${Math.round((Number(diag.publish_interval_seconds) || 300) / 60)} min`);
      setRuntimeDot('runtime-duration-dot', diag.last_sync_duration_seconds == null ? 'neutral' : syncProblem ? 'warning' : 'ok');

      const sensorState = !pollFresh ? 'STALE' : total === 0 ? 'POLLING' : online === total ? `${online}/${total} ONLINE` : `${online}/${total} ONLINE`;
      setServiceState('service-http-state', 'HEALTHY', 'ok');
      setServiceState('service-sensors-state', sensorState, !pollFresh || online < total ? 'warning' : 'ok');
      setServiceState('service-github-state', !syncEnabled ? 'LOCAL ONLY' : authProblem ? 'AUTH REQUIRED' : diag.sync_in_progress ? 'SYNCING' : syncProblem ? 'DEGRADED' : diag.publish_ok === true ? 'PROTECTED' : 'WAITING', !syncEnabled ? 'neutral' : authProblem || syncProblem ? 'warning' : diag.publish_ok === true ? 'ok' : 'neutral');
      const marketHealthy = Boolean(diag.market_proxy_ready) && diag.market_source_stale !== true
        && Number(diag.market_source_age_seconds ?? 999999) <= Number(diag.market_max_source_age_seconds || 1200)
        && Number(diag.market_proxy_age_seconds ?? 999999) <= Number(diag.market_max_age_seconds || 1200);
      setServiceState('service-market-state', marketHealthy ? 'HEALTHY' : diag.market_proxy_ready ? 'STALE' : 'WAITING', marketHealthy ? 'ok' : 'warning');
      const healthyCount = 1 + (pollFresh && total > 0 && online === total ? 1 : 0) + (syncEnabled && diag.publish_ok === true && !syncProblem ? 1 : 0) + (marketHealthy ? 1 : 0);
      setText('runtime-service-count', `${healthyCount} / 4 healthy`);

      const overall = !pollFresh || online < total ? 'TELEMETRY DEGRADED' : authProblem ? 'CLOUD SYNC NEEDS ATTENTION' : 'SYSTEM OPERATIONAL';
      setText('server-overall-state', overall);
      setText('server-overall-detail', `${online}/${Math.max(1,total)} sensor nodes online · polling every ${diag.poll_interval_seconds || 10}s`);
      setText('sidebar-home-state', !pollFresh || online < total ? 'Degraded' : 'Online');
      setText('sidebar-node-count', `${online}/${total || 2}`);
      setText('intro-updated', `Live · updated ${formatRelative(diag.generated_at)}`);
    } catch (error) {
      setText('server-overall-state', 'DIAGNOSTICS UNAVAILABLE');
      setText('server-overall-detail', error.message || 'Could not reach the local diagnostics endpoint.');
      setServiceState('service-http-state', 'OFFLINE', 'error');
      setRuntimeDot('runtime-http-dot', 'error');
      setText('runtime-http-state', 'Diagnostics endpoint unavailable');
    } finally {
      state.operationsBusy = false;
    }
  }

  async function refreshServerLogs() {
    if (state.mode !== 'local') {
      const root = $('server-log-list');
      if (root) root.innerHTML = '<div class="log-placeholder"><strong>Local server event stream</strong><small>Open the dashboard on the PC running PySmartHome to view live sensor polls and server activity.</small></div>';
      setText('log-status', 'Not available on the public static mirror');
      return;
    }
    if (state.logFetchBusy) return;
    state.logFetchBusy = true;
    try {
      const response = await fetchWithTimeout(`/api/logs?after=${state.logLastId}&limit=300`, {}, 4000);
      const payload = await safeJson(response);
      const incoming = Array.isArray(payload.logs) ? payload.logs : [];
      if (incoming.length) {
        state.logs.push(...incoming);
        state.logLastId = Math.max(state.logLastId, ...incoming.map(row => Number(row.id) || 0));
        if (state.logs.length > 600) state.logs.splice(0, state.logs.length - 600);
        if (!state.logPaused) renderServerLogs();
      } else if (state.logLastId === 0 && Number(payload.latest_id) > 0) {
        state.logLastId = Number(payload.latest_id);
      }
      if (!state.logs.length) renderServerLogs();
    } catch (error) {
      setText('log-status', `Log stream unavailable · ${error.message}`);
    } finally {
      state.logFetchBusy = false;
    }
  }

  function renderServerLogs() {
    const root = $('server-log-list');
    if (!root || state.mode !== 'local') return;
    const nearBottom = root.scrollHeight - root.scrollTop - root.clientHeight < 70;
    const query = String($('log-search')?.value || '').trim().toLowerCase();
    const level = $('log-level-filter')?.value || 'all';
    const category = $('log-category-filter')?.value || 'all';
    const rows = state.logs.filter(row => {
      if (Number(row.id) <= state.logClearedAt) return false;
      if (level !== 'all' && String(row.level).toUpperCase() !== level) return false;
      if (category !== 'all' && String(row.category).toUpperCase() !== category) return false;
      if (query && !`${row.message || ''} ${row.category || ''} ${row.level || ''}`.toLowerCase().includes(query)) return false;
      return true;
    });
    root.replaceChildren();
    const counts = { poll: 0, market: 0, sync: 0 };
    for (const row of state.logs) {
      const categoryKey = String(row.category || '').toLowerCase();
      if (categoryKey === 'poll') counts.poll++;
      else if (categoryKey === 'market' && /Market snapshot (served|unavailable)/i.test(String(row.message || ''))) counts.market++;
      else if (categoryKey === 'sync' || categoryKey === 'audit') counts.sync++;
    }
    setText('log-count-poll', formatNumber(counts.poll));
    setText('log-count-market', formatNumber(counts.market));
    setText('log-count-sync', formatNumber(counts.sync));
    if (!rows.length) {
      const placeholder = document.createElement('div');
      placeholder.className = 'log-placeholder';
      const title = document.createElement('strong');
      title.textContent = state.logs.length ? 'No events match these filters' : 'Waiting for server events';
      const detail = document.createElement('small');
      detail.textContent = state.logs.length ? 'Change the level, service, or search filters.' : 'Live sensor readings and server activity will appear here.';
      placeholder.append(title, detail);
      root.appendChild(placeholder);
    } else {
      for (const row of rows.slice(-300)) {
        const line = document.createElement('div');
        line.className = 'log-row';
        line.dataset.level = String(row.level || 'INFO').toUpperCase();
        line.dataset.category = String(row.category || 'SYS').toUpperCase();
        const time = document.createElement('span');
        time.className = 'log-time';
        time.textContent = String(row.timestamp || '').slice(11, 19) || '--:--:--';
        const levelNode = document.createElement('span');
        levelNode.className = 'log-level';
        levelNode.textContent = String(row.level || 'INFO').toUpperCase().slice(0, 8);
        const categoryNode = document.createElement('span');
        categoryNode.className = 'log-category';
        const categoryKey = String(row.category || 'SYS').toUpperCase();
        const categoryMeta = { POLL: '◉ SENSORS', MARKET: '↗ MARKET', SYNC: '⟳ SYNC', AUDIT: '⌕ AUDIT', SYS: '⌘ SYSTEM', CFG: '⚙ CONFIG', SEC: '◆ SECURITY' };
        categoryNode.textContent = categoryMeta[categoryKey] || `• ${categoryKey.slice(0, 7)}`;
        const message = document.createElement('span');
        message.className = 'log-message';
        message.textContent = String(row.message || '');
        line.append(time, levelNode, categoryNode, message);
        root.appendChild(line);
      }
    }
    if (nearBottom || state.logs.length <= 1) root.scrollTop = root.scrollHeight;
    setText('log-status', `${rows.length} shown · ${state.logs.length} buffered · latest #${state.logLastId}${state.logPaused ? ' · paused' : ''}`);
  }

  function exportServerLogs() {
    const rows = state.logs.filter(row => Number(row.id) > state.logClearedAt);
    if (!rows.length) {
      showToast('There are no buffered log events to export.', 'error');
      return;
    }
    const headers = ['timestamp', 'level', 'category', 'message'];
    const quoteCsv = value => `"${String(value ?? '').replace(/"/g, '""')}"`;
    const csv = [headers.join(','), ...rows.map(row => headers.map(key => quoteCsv(row[key])).join(','))].join('\r\n');
    const blob = new Blob([`\uFEFF${csv}`], { type: 'text/csv;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = `pysmarthome-server-logs-${tehranDateISO()}.csv`;
    document.body.appendChild(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(url);
    showToast(`Exported ${rows.length} log events.`, 'ok');
  }

  function initNavigation() {
    const shell = $('app-shell');
    const closeMobile = () => { document.body.classList.remove('nav-open'); $('sidebar-toggle')?.setAttribute('aria-expanded', 'false'); };
    $('sidebar-toggle')?.addEventListener('click', () => {
      document.body.classList.toggle('nav-open');
      $('sidebar-toggle')?.setAttribute('aria-expanded', document.body.classList.contains('nav-open') ? 'true' : 'false');
    });
    $('sidebar-backdrop')?.addEventListener('click', closeMobile);
    qsa('.nav-link[data-nav-target]').forEach(link => link.addEventListener('click', () => closeMobile()));
    $('global-search')?.addEventListener('input', event => {
      const query = event.target.value.trim().toLowerCase();
      const links = qsa('.nav-link[data-nav-target]');
      links.forEach(link => { link.hidden = Boolean(query) && !link.textContent.toLowerCase().includes(query); });
      if (!query) links.forEach(link => { link.hidden = false; });
    });
    $('global-search')?.addEventListener('keydown', event => {
      if (event.key !== 'Enter') return;
      const first = qsa('.nav-link[data-nav-target]').find(link => !link.hidden);
      if (first) { first.click(); $('global-search').blur(); }
    });
    document.addEventListener('keydown', event => {
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
        event.preventDefault();
        $('global-search')?.focus();
      }
      if (event.key === 'Escape' && document.body.classList.contains('nav-open')) closeMobile();
    });
    const sections = qsa('main.page-shell > section[id]');
    if ('IntersectionObserver' in window) {
      const observer = new IntersectionObserver(entries => {
        const visible = entries.filter(entry => entry.isIntersecting).sort((a,b) => b.intersectionRatio - a.intersectionRatio)[0];
        if (!visible) return;
        qsa('.nav-link[data-nav-target]').forEach(link => link.classList.toggle('active', link.dataset.navTarget === `#${visible.target.id}`));
      }, { rootMargin: '-18% 0px -65% 0px', threshold: [0, .1, .25, .5] });
      sections.forEach(section => observer.observe(section));
    }
  }

  function registerServiceWorker() {
    if (!('serviceWorker' in navigator)) return;
    if (location.protocol !== 'https:' && location.hostname !== 'localhost' && location.hostname !== '127.0.0.1') return;
    navigator.serviceWorker.register('./sw.js').catch(error => console.warn('Offline shell could not be enabled:', error));
  }

  function updateClock() {
    const now = new Date();
    setText('iran-clock', tehranFormatter({hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false}).format(now));
    setText('iran-date', `${formatDate(now,{weekday:'short',year:'numeric',month:'short',day:'numeric'})} • ${formatJalali(now)}`);
  }

  function showToast(message,type='ok') { const stack=$('toast-stack'); const el=document.createElement('div'); el.className=`toast ${type}`; el.textContent=message; stack.appendChild(el); setTimeout(()=>el.remove(),4200); }

  function hhmm(minutes) {
    const h = Math.floor(minutes / 60);
    const m = Math.round(minutes % 60);
    return `${String(h).padStart(2,'0')}:${String(m).padStart(2,'0')}`;
  }

  // ---- event binding ----
  function bindEvents() {
    $('theme-toggle')?.addEventListener('click',()=>{
      const current = document.documentElement.dataset.theme || 'midnight';
      applyTheme(THEMES[(THEMES.indexOf(current) + 1) % THEMES.length]);
    });
    $('theme-select')?.addEventListener('change', event => applyTheme(event.target.value));
    $('fullscreen-btn')?.addEventListener('click',()=>document.fullscreenElement ? document.exitFullscreen() : document.documentElement.requestFullscreen?.());
    $('board-select')?.addEventListener('change',e=>{state.board=e.target.value;renderChart();});
    $('chart-date')?.addEventListener('change',e=>{state.date=e.target.value||tehranDateISO();renderChart();});
    qsa('#range-buttons button').forEach(btn=>btn.addEventListener('click',()=>{qsa('#range-buttons button').forEach(x=>x.classList.remove('active'));btn.classList.add('active');state.range=btn.dataset.range;renderChart();}));
    $('reset-zoom')?.addEventListener('click',()=>state.chart?.resetZoom());
    $('export-chart-btn')?.addEventListener('click',exportCSV);
    $('view-table-btn')?.addEventListener('click',showTable);
    $('edit-outage-btn')?.addEventListener('click',openOutageEditor);
    $('close-outage-modal')?.addEventListener('click',()=> $('outage-modal').close());
    $('cancel-outage')?.addEventListener('click',()=> $('outage-modal').close());
    $('save-outage')?.addEventListener('click',saveOutage);
    $('outage-date')?.addEventListener('change',updateEndPreview); $('outage-start')?.addEventListener('change',updateEndPreview);
    $('close-data-modal')?.addEventListener('click',()=> $('data-modal').close());
    $('refresh-files-btn')?.addEventListener('click', refreshFiles);
    $('sync-now-btn')?.addEventListener('click', runSyncNow);
    $('upload-file-btn')?.addEventListener('click', uploadDataFile);
    $('admin-key')?.addEventListener('change', event => {
      const key = event.target.value.trim();
      if (key) sessionStorage.setItem('psh-admin-key', key);
      else sessionStorage.removeItem('psh-admin-key');
    });
    $('file-list')?.addEventListener('click', event => {
      const button = event.target.closest('[data-file-action]');
      if (button) handleFileAction(button.dataset.fileAction, button.dataset.fileName);
    });
    $('log-search')?.addEventListener('input', renderServerLogs);
    $('log-level-filter')?.addEventListener('change', renderServerLogs);
    $('log-category-filter')?.addEventListener('change', renderServerLogs);
    $('log-pause-btn')?.addEventListener('click', () => {
      state.logPaused = !state.logPaused;
      $('log-pause-btn').textContent = state.logPaused ? '▶ Resume' : 'Ⅱ Pause';
      if (!state.logPaused) renderServerLogs();
      else setText('log-status', `${state.logs.length} buffered · stream paused in view`);
    });
    $('log-export-btn')?.addEventListener('click', exportServerLogs);
    $('log-clear-btn')?.addEventListener('click', () => {
      state.logClearedAt = state.logLastId;
      state.logs = [];
      renderServerLogs();
    });
    $('log-bottom-btn')?.addEventListener('click', () => { const root = $('server-log-list'); if (root) root.scrollTop = root.scrollHeight; });
    initNavigation();
    window.addEventListener('resize',()=>state.chart?.resize());
  }

  // ---- boot ----
  let marketNextRefreshAt = 0;
  let marketPanelTimer = null;

  function formatCountdown(seconds) {
    const n = Math.max(0, Math.floor(Number(seconds) || 0));
    return `${String(Math.floor(n / 60)).padStart(2, '0')}:${String(n % 60).padStart(2, '0')}`;
  }

  async function refreshMarketPanel() {
    const badge = $('market-state-badge');
    try {
      if (state.mode !== 'local') {
        const stamp = Date.now();
        const [marketResponse, statusResponse] = await Promise.all([
          fetchWithTimeout(`market/esp32.json?cb=${stamp}`, { cache: 'no-store' }, 5000),
          fetchWithTimeout(`market/status.json?cb=${stamp}`, { cache: 'no-store' }, 5000),
        ]);
        if (!marketResponse.ok) throw new Error(`market/esp32.json HTTP ${marketResponse.status}`);
        const market = await marketResponse.json();
        const status = statusResponse.ok ? await statusResponse.json() : {};
        const sourceTime = market.source_timestamp || status.source_timestamp || market.updated_at || status.generated_at;
        const parsed = sourceTime ? Date.parse(sourceTime) : NaN;
        const age = Number.isFinite(parsed) ? Math.floor((Date.now() - parsed) / 1000) : Infinity;
        const clockSkew = age < -300;
        const stale = clockSkew || age < 0 || age > 1200 || market.usd_stale === true || market.gold_stale === true || status.ok === false;
        const health = { state: stale ? (clockSkew ? 'clock-skew' : 'stale') : 'fresh', ageSeconds: Number.isFinite(age) ? Math.max(0, age) : null };
        state.marketPublicHealth = health;
        if (badge) { badge.textContent = clockSkew ? 'CLOCK SKEW' : stale ? 'STALE / DEGRADED' : 'FRESH SNAPSHOT'; badge.dataset.state = stale ? 'stale' : 'live'; }
        setText('market-usd', market?.usd_toman != null ? formatNumber(market.usd_toman) + ' T' : '--');
        setText('market-gold', market?.gold18k_toman != null ? formatNumber(market.gold18k_toman) + ' T' : '--');
        setText('market-usd-state', market.usd_stale || stale ? 'Stale or unverified source' : 'Source timestamp validated');
        setText('market-gold-state', market.gold_stale || stale ? 'Stale or unverified source' : 'Source timestamp validated');
        setText('market-source', String(status.source || 'ArzPulse'));
        setText('market-age', `Source age: ${Number.isFinite(age) ? formatDuration(Math.max(0, age)) : '--'}`);
        marketNextRefreshAt = Date.now() + 300000;
        setText('market-next', '5-minute safety refresh');
        setText('market-last', `Published: ${status.generated_at ? formatRelative(status.generated_at) : market.updated_at ? formatRelative(market.updated_at) : '--'}`);
        setText('market-detail', `GitHub Pages read-only snapshot • source time: ${sourceTime || 'unknown'} • generated: ${status.generated_at || market.updated_at || 'unknown'} • ${stale ? 'Do not treat these prices as live.' : 'Source age is within the 20-minute acceptance window.'}`);
        return;
      }

      const [diagResponse, marketResponse] = await Promise.all([
        fetchWithTimeout('/api/diagnostics', {}, 4000),
        fetchWithTimeout('/api/market', {}, 4000),
      ]);
      const diag = await safeJson(diagResponse);
      const market = marketResponse.ok ? await marketResponse.json() : null;
      const ready = Boolean(diag.market_proxy_ready && market);
      const sourceTime = market?.source_timestamp || diag.market_source_timestamp || market?.updated_at;
      const parsed = sourceTime ? Date.parse(sourceTime) : NaN;
      const sourceAge = Number.isFinite(parsed) ? Math.floor((Date.now() - parsed) / 1000) : Infinity;
      const proxyAge = Number(diag.market_proxy_age_seconds);
      const stale = !ready || !Number.isFinite(sourceAge) || sourceAge < -300 || sourceAge > Number(diag.market_max_source_age_seconds || 1200) || market?.usd_stale || market?.gold_stale;
      if (badge) { badge.textContent = !ready ? 'NO SNAPSHOT' : stale ? 'STALE / DEGRADED' : 'LIVE CACHE'; badge.dataset.state = !ready ? 'error' : stale ? 'stale' : 'live'; }
      setText('market-usd', market?.usd_toman != null ? formatNumber(market.usd_toman) + ' T' : '--');
      setText('market-gold', market?.gold18k_toman != null ? formatNumber(market.gold18k_toman) + ' T' : '--');
      setText('market-usd-state', market?.usd_stale || stale ? 'Source value is stale' : 'Source value validated');
      setText('market-gold-state', market?.gold_stale || stale ? 'Source value is stale' : 'Source value validated');
      setText('market-source', String(diag.market_proxy_source || 'Unknown').replace(/^https?:\/\//, '').split('/')[0]);
      setText('market-age', `Source age: ${Number.isFinite(sourceAge) ? formatDuration(Math.max(0, sourceAge)) : '--'} • cache ${Number.isFinite(proxyAge) ? formatDuration(proxyAge) : '--'}`);
      marketNextRefreshAt = Date.now() + Math.max(0, Number(diag.market_next_refresh_in_seconds) || 0) * 1000;
      setText('market-next', formatCountdown(diag.market_next_refresh_in_seconds));
      setText('market-last', `Last attempt: ${diag.market_last_attempt_at ? formatRelative(diag.market_last_attempt_at) : '--'}`);
      setText('market-detail', ready
        ? `Server refresh every ${Math.round((diag.market_refresh_seconds || 300) / 60)} minutes • source timestamp: ${sourceTime || 'unknown'} • consecutive failures: ${diag.market_consecutive_failures || 0}`
        : `Market data is not ready. ${diag.market_proxy_error || market?.detail || 'The server will retry on its five-minute schedule.'}`);
    } catch (error) {
      if (badge) { badge.textContent = 'STATUS UNAVAILABLE'; badge.dataset.state = 'error'; }
      state.marketPublicHealth = { state: 'stale', ageSeconds: null };
      setText('market-usd-state', 'Unavailable');
      setText('market-gold-state', 'Unavailable');
      setText('market-detail', `Could not read market status: ${error.message}`);
    }
  }

  function tickMarketCountdown() {
    if (!marketNextRefreshAt) return;
    setText('market-next', formatCountdown(Math.max(0, Math.ceil((marketNextRefreshAt - Date.now()) / 1000))));
  }

  async function boot() {
    applyTheme(localStorage.getItem('psh-theme')||'midnight');
    $('chart-date').value = state.date;
    bindEvents(); updateClock(); setInterval(updateClock,1000);
    state.mode = await detectMode();
    setText('connection-text',state.mode==='local'?'LOCAL API':'PUBLIC SNAPSHOT');
    toggleClass('file-manager', 'hidden', state.mode !== 'local');
    if ($('admin-key')) $('admin-key').value = sessionStorage.getItem('psh-admin-key') || '';
    registerServiceWorker();
    await refreshDashboard();
    await Promise.all([refreshOutage(),renderChart(),refreshSyncStatus(),refreshMarketPanel(),refreshOperationsStatus(),refreshServerLogs()]);
    if (state.mode === 'local') await refreshFiles();
    setInterval(refreshDashboard,CONFIG.refreshMs);
    setInterval(refreshOutage,60000);
    setInterval(renderChart,30000);
    setInterval(refreshSyncStatus,30000);
    setInterval(refreshMarketPanel,15000);
    setInterval(refreshOperationsStatus,10000);
    setInterval(refreshServerLogs,3000);
    setInterval(tickMarketCountdown,1000);
  }

  boot();
})();
