const names = [
  'Welcome', 'Customize installation', 'Installing', 'Installed',
  'Step 1 · Welcome', 'Step 2 · Media workspace', 'Step 3 · YouTube',
  'Step 4 · Gemini AI', 'Step 5 · Publishing', 'Step 6 · Performance',
  'Step 7 · Practice upload', 'Summary'
];
const jump = document.getElementById('jump');
const devState = document.getElementById('devState');
jump.innerHTML = names.map((n, i) => `<option value="${i}">${n}</option>`).join('');

const opts = [
  'Desktop shortcut', 'Start menu shortcut', 'Start with Windows',
  'Check for updates', 'Launch after installation'
];
const checks = [true, true, false, true, true];
const base = 'C:\\Users\\You\\AppData\\Local\\Programs\\DexPort';
let installPath = base;
let mediaPath = 'C:\\Users\\You\\Videos\\DexPort';
let mediaState = 'valid'; // valid | readonly | unavailable
let ytState = 'idle';     // idle | connected | failed | expired
let aiKey = '';
let aiReveal = false;
let aiStatus = 'idle';    // idle | verified | invalid
let limit = 10;
let privacy = 'Private';
let time = '18:00';
let mode = 0;
let done = false;
let timer = null;
let showcaseTimer = null;
let showcaseIdx = 0;
let step = 0;

const showcaseItems = [
  ['PREPARE', 'Turn raw clips into ready-to-publish Shorts with AI titles, descriptions and tags.'],
  ['SCHEDULE', 'Plan release windows cleanly with daily caps and smart conflict checks.'],
  ['TRACK', 'Monitor upload status, YouTube sync and local diagnostics from one dashboard.']
];

const svg = (d, s = 16) => `<svg width="${s}" height="${s}" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.8" fill="none" stroke-linecap="round" stroke-linejoin="round"><path d="${d}"/></svg>`;
const icoDownload = svg('M12 3v12m-5-5 5 5 5-5M4 15v5h16v-5');
const icoTune = svg('M3 7h6m4 0h8M3 17h12m4 0h2M9 5v4h4V5zM15 15v4h4v-4z');
const icoShield = svg('M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10zM9 12l2 2 4-4');
const icoFolder = svg('M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7z');
const icoLock = svg('M5 11h14v10H5zM8 11V7a4 4 0 0 1 8 0v4');
const icoLink = svg('M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71');
const icoGlobe = svg('M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20zM2 12h20M12 2a15 15 0 0 1 0 20M12 2a15 15 0 0 0 0 20');
const icoEye = svg('M2 12s4-7 10-7 10 7 10 7-4 7-10 7S2 12 2 12zM12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6z');
const icoEyeOff = svg('M17.94 17.94A10.94 10.94 0 0 1 12 19c-6 0-10-7-10-7a18.5 18.5 0 0 1 5.06-5.94M1 1l22 22');
const icoYT = `<svg width="20" height="20" viewBox="0 0 24 24" fill="#ff3440"><rect x="2" y="5" width="20" height="14" rx="4"/><polygon points="10,9 16,12 10,15" fill="#fff"/></svg>`;

/* --- Live 54-strand SVG wave animation (requestAnimationFrame) --- */
const reducedMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
let appVersion = '0.12.8-rc11-r22';
let wavePaused = reducedMotion;
let wavePhase = 0;
let rafId = null;

function buildWaveSvg() {
  const paths = [];
  for (let i = 0; i < 54; i++) {
    const w = i === 9 ? 2 : 0.72;
    const o = i === 9 ? 1 : (0.21 + 0.5 * Math.pow(Math.cos(i * 0.16), 4)).toFixed(3);
    paths.push(`<path id="wv${i}" fill="none" stroke="url(#g)" stroke-width="${w}" opacity="${o}"/>`);
  }
  return `<svg class="art" id="waveSvg" viewBox="0 0 820 500" preserveAspectRatio="none">
    <defs>
      <linearGradient id="g">
        <stop stop-color="#ff1624"/>
        <stop offset=".43" stop-color="#97000b" stop-opacity=".06"/>
        <stop offset=".57" stop-color="#97000b" stop-opacity=".06"/>
        <stop offset="1" stop-color="#ff1728"/>
      </linearGradient>
      <filter id="glow"><feGaussianBlur stdDeviation="14"/></filter>
    </defs>
    ${paths.join('')}
    <path id="wvGlow" stroke="url(#g)" fill="none" stroke-width="29" opacity=".48" filter="url(#glow)"/>
  </svg>`;
}

function updateWavePaths(phase) {
  const svgEl = document.getElementById('waveSvg');
  if (!svgEl) return;
  for (let i = 0; i < 54; i++) {
    const el = document.getElementById('wv' + i);
    if (!el) continue;
    const d1 = Math.sin(phase + i * 0.11) * 18;
    const d2 = Math.cos(phase * 0.75 - i * 0.09) * 14;
    const y0 = 134 + i * 3.6 + d1 * 0.35;
    const c1y = 480 - i * 2 + d1;
    const c2y = 295 + i * 2 + d2;
    const my = 277 + Math.sin(phase * 0.9 + i * 0.07) * 10;
    const ey = 108 + i * 4 + d2 * 0.4;
    el.setAttribute('d', `M-10 ${y0.toFixed(1)} C200 ${c1y.toFixed(1)} 245 ${c2y.toFixed(1)} 428 ${my.toFixed(1)} S690 ${(46 + i * 6 + d1 * 0.5).toFixed(1)} 836 ${ey.toFixed(1)}`);
  }
  const glowEl = document.getElementById('wvGlow');
  if (glowEl) {
    glowEl.setAttribute('d', `M-10 ${(170 + Math.sin(phase) * 14).toFixed(1)} Q130 ${(411 + Math.sin(phase * 0.7) * 16).toFixed(1)} 425 ${(278 + Math.cos(phase * 0.85) * 10).toFixed(1)} T840 ${(160 + Math.cos(phase * 0.9) * 14).toFixed(1)}`);
  }
}

function animateWaves() {
  if (wavePaused || document.hidden || !document.getElementById('waveSvg')) { rafId = null; return; }
  wavePhase += 0.018;
  updateWavePaths(wavePhase);
  rafId = requestAnimationFrame(animateWaves);
}

function startWaves() {
  updateWavePaths(wavePhase);
  if (!wavePaused && !document.hidden && rafId === null && document.getElementById('waveSvg')) {
    rafId = requestAnimationFrame(animateWaves);
  }
}

document.addEventListener('visibilitychange', () => {
  if (document.hidden && rafId !== null) { cancelAnimationFrame(rafId); rafId = null; }
  else if (!document.hidden) { startWaves(); }
});

/* --- External developer-only preview state selector --- */
function syncDevStateControl(i) {
  if (i === 5) {
    devState.style.display = '';
    devState.innerHTML = ['valid:Folder valid', 'readonly:Folder read-only', 'unavailable:Drive unavailable']
      .map(s => { const [v, l] = s.split(':'); return `<option value="${v}" ${mediaState === v ? 'selected' : ''}>${l}</option>`; }).join('');
  } else if (i === 6) {
    devState.style.display = '';
    devState.innerHTML = ['idle:YT disconnected', 'connected:YT connected', 'failed:YT failed', 'expired:YT expired']
      .map(s => { const [v, l] = s.split(':'); return `<option value="${v}" ${ytState === v ? 'selected' : ''}>${l}</option>`; }).join('');
  } else {
    devState.style.display = 'none';
  }
}

function setDevState(v) {
  if (step === 5) mediaState = v;
  if (step === 6) ytState = v;
  go(step);
}

/* --- Helpers --- */
const btn = (label, fn, primary = false, extra = '') =>
  `<button type="button" class="${primary ? 'primary' : ''}" onclick="${fn}" ${extra}>${label}</button>`;
const panel = s => `<div class="panel">${s}</div>`;
const line = (a, b) => `<div class="row split"><span class="muted">${a}</span><strong>${b}</strong></div>`;
function quit() { document.getElementById('box').showModal(); }

const escapeHtml = v => String(v).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
function go(i) {
  if (!isPreviewMode && i > 3) return;
  clearInterval(timer);
  clearInterval(showcaseTimer);
  if (rafId !== null) { cancelAnimationFrame(rafId); rafId = null; }
  step = i;
  jump.value = i;
  syncDevStateControl(i);
  document.title = i < 4 ? 'DexPort Setup' : (i === 11 ? 'DexPort · Summary' : 'DexPort');

  let title = '', desc = '', body = '', actions = '';
  let tag = i < 4 ? 'Windows x64' : `Step ${i - 3} of 7`;
  let foot = i > 0 && i < 4 ? `Version ${escapeHtml(appVersion)}` : '';
  let center = false;
  const next = (label = 'Continue', fn = `go(${i + 1})`) => btn('Back', `go(${i - 1})`) + btn(label, fn, true);

  switch (i) {
    case 0:
      body = `${buildWaveSvg()}<div>
        <img class="logo" src="logo.png" alt="DexPort">
        <h1>Your content, on autopilot!</h1>
        <p>Prepare, schedule and publish YouTube Shorts from one desktop app.</p>
        ${btn(icoDownload + ' Install DexPort', 'go(2)', true)}
        <button type="button" class="link" onclick="go(1)">${icoTune} Customize installation</button>
        <div class="welcome-meta" id="welcomeMeta">Version ${escapeHtml(appVersion)} &nbsp;·&nbsp; Windows 64-bit</div>
      </div>`;
      actions = '';
      break;

    case 1:
      title = 'Customize installation';
      desc = 'Choose where DexPort installs and which shortcuts to create.';
      body = `<label>Installation folder
        <div class="field-row"><input value="${escapeHtml(installPath)}" oninput="installPath=this.value" aria-label="Installation folder"><button type="button" onclick="browseInstallFolder()">Browse</button></div></label>` +
        opts.map((x, j) => !isPreviewMode && [1,2,3].includes(j) ? '' : `<label class="row"><input type="checkbox" ${checks[j] ? 'checked' : ''} onchange="checks[${j}]=this.checked">${x}</label>`).join('');
      actions = next('Install DexPort');
      break;

    case 2:
      title = 'Installing DexPort';
      desc = escapeHtml(installPath);
      body = `<div class="row split"><span id="phase">Checking compatibility</span><span class="big" id="pct">0%</span></div>
        <div class="track"><div id="bar" style="width:0%"></div></div>
        <div class="showcase"><strong id="scTag">${showcaseItems[0][0]}</strong><div id="scText">${showcaseItems[0][1]}</div></div>`;
      actions = btn('Cancel', 'cancelRealInstall()');
      break;

    case 3:
      center = true;
      tag = 'Complete';
      title = 'DexPort is installed';
      desc = 'Launch DexPort to finish setting up your workspace.';
      actions = checks[4]
        ? btn('Launch DexPort', 'launchInstalledApp()', true)
        : btn('Finish', 'window.close()', true) + btn('Open DexPort', 'launchInstalledApp()');
      break;

    case 4:
      center = true;
      title = 'Welcome to DexPort';
      desc = 'Set up your media folders, connect your services and choose your publishing preferences.';
      body = `<div class="shield-note">${icoShield}<span>No videos are uploaded during setup.</span></div><br><small>Optional connections can be configured later in Settings.</small>`;
      actions = btn('Skip setup', 'go(11)') + btn('Get started', 'go(5)', true);
      break;

    case 5:
      title = 'Set up your media workspace';
      desc = 'Choose where DexPort will organize your clips. Four folders will be created inside this location.';
      body = `<div class="field-row">
          <input type="text" value="${escapeHtml(mediaPath)}" oninput="mediaPath=this.value" aria-label="Media workspace folder">
          <button type="button" onclick="browseMediaFolder()">Browse</button>
        </div>
        <small style="display:block;margin:6px 0 8px">Requires read and write access. Existing videos are never moved or deleted during setup.</small>
        <div class="folder-grid">
          <div class="folder-item">${icoFolder}<div><strong>Pending</strong><span>Add new clips here.</span></div></div>
          <div class="folder-item">${icoFolder}<div><strong>Uploaded</strong><span>Successfully uploaded clips.</span></div></div>
          <div class="folder-item">${icoFolder}<div><strong>Rejected</strong><span>Clips you choose not to publish.</span></div></div>
          <div class="folder-item">${icoFolder}<div><strong>Failed</strong><span>Clips that encountered errors.</span></div></div>
        </div>` +
        (mediaState === 'readonly' ? '<small class="danger">Permission denied: choose a folder where your Windows account can read and write.</small>'
          : mediaState === 'unavailable' ? '<small class="danger">Storage unavailable: reconnect the drive or choose another folder.</small>' : '');
      actions = next('Continue', `go(6)`);
      break;

    case 6: {
      title = 'Connect your YouTube channel';
      desc = 'Connect your channel to schedule and publish Shorts directly from DexPort.';
      const badge = ytState === 'connected' ? '<span class="badge badge-green">Connected</span>'
        : ytState === 'failed' ? '<span class="badge badge-red">Connection failed</span>'
        : ytState === 'expired' ? '<span class="badge badge-red">Session expired</span>'
        : '<span class="badge badge-muted">Not connected</span>';
      body = panel(`<div class="row split"><div class="row">${icoYT}<strong>${ytState === 'connected' ? 'Demo Studio' : 'YouTube account'}</strong></div>${badge}</div>
        <small style="display:block;margin:8px 0 12px">Permissions: upload videos, schedule publishing, and read basic channel identity.</small>
        ${ytState === 'connected'
          ? btn('Disconnect', "ytState='idle';go(6)")
          : btn(ytState === 'idle' ? 'Connect YouTube' : 'Reconnect YouTube', "ytState='connected';go(6)", true)}`) +
        '<small>Authorization uses Google’s official consent screen. DexPort never asks for your Google password, and you can disconnect anytime in Settings.</small>';
      actions = next(ytState === 'connected' ? 'Continue' : 'Skip for now');
      break;
    }

    case 7:
      title = 'Enable AI-powered preparation';
      desc = 'Use Gemini to automatically generate titles, descriptions and tags for your clips.';
      body = `<div class="field-row">
          <input type="${aiReveal ? 'text' : 'password'}" placeholder="Paste your Gemini API key" value="${escapeHtml(aiKey)}" oninput="aiKey=this.value" aria-label="Gemini API key">
          <button type="button" class="icon-btn" onclick="aiReveal=!aiReveal;go(7)" aria-label="${aiReveal ? 'Hide key' : 'Show key'}">${aiReveal ? icoEyeOff : icoEye}</button>
          <button type="button" class="primary" onclick="aiStatus=aiKey.trim()?'verified':'invalid';go(7)">Verify key</button>
        </div>` +
        (aiStatus === 'verified' ? '<small class="success" style="display:block;margin-top:6px">Key verified.</small>'
          : aiStatus === 'invalid' ? '<small class="danger" style="display:block;margin-top:6px">Enter an API key to verify.</small>' : '') +
        `<ol class="steps">
          <li>Create an API key in Google AI Studio.</li>
          <li>Paste your key above and verify it.</li>
        </ol>
        <a class="ext-link" href="https://aistudio.google.com/apikey" target="_blank" rel="noreferrer">Get an API key ↗</a>
        <small style="display:block">Gemini is optional. Clips may be sent to Google for analysis. Usage limits and charges depend on your Google account. You can change or remove your key anytime in Settings.</small>
        <details><summary>Troubleshooting</summary><p style="margin:6px 0 0">Check your internet connection, confirm quota in Google AI Studio, and make sure the key has no extra spaces.</p></details>`;
      actions = next(aiStatus === 'verified' ? 'Continue' : 'Skip for now');
      break;

    case 8:
      title = 'Publishing preferences';
      desc = 'Completing setup does not start uploading or assume Made for Kids status.';
      body = `<label class="row split" style="margin-bottom:8px">
          <span><strong>Daily upload limit</strong><br><small>DexPort’s local cap, not YouTube API quota.</small></span>
          <input id="cap" type="number" min="1" max="50" value="${limit}" style="width:88px">
        </label>
        <strong style="font-size:13px">Default visibility</strong>
        <div class="vis-grid">
          ${[
            ['Private', icoLock, 'Only you and invited viewers.'],
            ['Unlisted', icoLink, 'Anyone with the video link.'],
            ['Public', icoGlobe, 'Anyone on YouTube.']
          ].map(([v, ic, d]) => `<label class="option"><div class="vis-head"><input type="radio" name="priv" ${privacy === v ? 'checked' : ''} onchange="privacy='${v}'">${ic}<strong>${v}</strong></div><small>${d}</small></label>`).join('')}
        </div>
        <label class="row split">
          <span><strong>Preferred release time</strong><br><small>Timezone: IST (UTC+05:30)</small></span>
          <input id="slot" type="time" value="${time}" style="width:128px">
        </label>`;
      actions = next('Continue', 'saveDefaults()');
      break;

    case 9:
      title = 'Choose a performance mode';
      desc = 'Control how often DexPort refreshes while you work. You can change this anytime in Settings.';
      body = [
        ['Balanced', 'Recommended · Refresh every 3 seconds'],
        ['Low resource', 'Battery saver · Refresh every 8 seconds'],
        ['High responsiveness', 'Faster updates · Refresh every 1.5 seconds']
      ].map(([x, d], j) => `<label class="option"><input type="radio" name="power" ${mode === j ? 'checked' : ''} onchange="mode=${j}"><span><strong>${x}</strong><br><small>${d}</small></span></label>`).join('');
      actions = next();
      break;

    case 10:
      title = done ? 'Simulation complete' : 'Try a practice upload';
      desc = done
        ? 'Your sample clip completed the offline rehearsal. Nothing was sent to YouTube.'
        : 'See how a clip moves from preparation to scheduling without publishing anything.';
      body = panel(`<strong>Weekend highlights #Shorts</strong><p style="margin:4px 0 8px">Sample clip · 00:24</p>
        ${line('Channel', ytState === 'connected' ? 'Demo Studio' : 'Offline simulation')}
        ${line('Visibility', privacy)}
        ${line('Release', `${time} IST`)}`) +
        `<div role="status" id="result" style="margin-top:8px;font-weight:600">${done ? '<span class="success">✓ Prepared · ✓ Scheduled · ✓ Simulated</span>' : ''}</div>`;
      actions = next(done ? 'View summary' : 'Run simulation', done ? 'go(11)' : 'simulate(this)');
      break;

    case 11:
      tag = 'Summary';
      title = 'Your workspace is ready';
      desc = 'Review your choices below. You can update any setting later in DexPort.';
      body = panel(
        line('Media workspace', escapeHtml(mediaPath)) +
        line('YouTube', ytState === 'connected' ? 'Demo Studio' : 'Skipped') +
        line('Gemini AI', aiStatus === 'verified' ? 'Configured' : 'Skipped') +
        line('Daily upload limit', `${limit} clips / day`) +
        line('Defaults', `${time} IST · ${privacy}`) +
        line('Performance', ['Balanced', 'Low resource', 'High responsiveness'][mode]) +
        line('Practice upload', done ? 'Completed' : 'Skipped')
      );
      actions = btn('Review setup', 'go(4)') + btn('Open DexPort', 'location.reload()', true);
      break;
  }

  document.getElementById('screen').innerHTML =
    `<section class="${i === 0 ? 'hero' : ''}">${
      i === 0 ? body : `<div id="page" class="${center ? 'center' : ''}">${
        center ? '<img src="icon.png" alt="" class="symbol"><br>' : ''
      }<span class="eyebrow">${tag}</span><h1>${title}</h1><p>${desc}</p>${body}</div>`
    }</section>${i === 0 ? '' : `<footer><span>${foot}</span><div class="actions">${actions}</div></footer>`}`;

  if (i === 0) startWaves();
  if (i === 2) {
    if (!bridgeReady) { document.getElementById("phase").textContent = "Setup connection unavailable. Restart setup."; return; }
    if (!isPreviewMode) {
      startRealInstall();
    } else {
      let n = 0;
      timer = setInterval(() => {
        if (++n > 100) return go(3);
        document.getElementById('bar').style.width = document.getElementById('pct').textContent = n + '%';
        document.getElementById('phase').textContent = [
          'Checking compatibility', 'Preparing files', 'Installing components',
          'Configuring DexPort', 'Creating shortcuts', 'Finishing setup'
        ][Math.min(5, Math.floor(n / 17))];
      }, 55);
    }
    showcaseTimer = setInterval(() => {
      showcaseIdx = (showcaseIdx + 1) % showcaseItems.length;
      const t = document.getElementById('scTag');
      const tx = document.getElementById('scText');
      if (t && tx) { t.textContent = showcaseItems[showcaseIdx][0]; tx.textContent = showcaseItems[showcaseIdx][1]; }
    }, 2600);
  }
}

function saveDefaults() {
  const c = document.getElementById('cap');
  const s = document.getElementById('slot');
  if (c && s && c.reportValidity() && s.reportValidity()) {
    limit = +c.value;
    time = s.value;
    go(9);
  }
}

function simulate(b) {
  b.disabled = true;
  let n = 0;
  const r = document.getElementById('result');
  r.textContent = 'Preparing sample clip…';
  timer = setInterval(() => {
    if (++n === 3) { done = true; go(10); }
    else r.textContent = n === 1 ? 'Scheduling sample clip…' : 'Simulating upload…';
  }, 650);
}

let sessionToken = '';
let isPreviewMode = true;
let bridgeReady = false;
let installError = '';

async function initBridge() {
  try {
    const r = await fetch('/api/system-info');
    if (!r.ok) return;
    const info = await r.json();
    sessionToken = info.session_token || '';
    if (typeof info.preview !== "boolean" || !sessionToken) return;
    isPreviewMode = info.preview;
    bridgeReady = true;
    if (info.default_install_dir) installPath = info.default_install_dir;
    if (info.default_media_dir) mediaPath = info.default_media_dir;
    if (info.version) {
      appVersion = String(info.version);
      const wm = document.getElementById('welcomeMeta');
      if (wm) wm.innerHTML = `Version ${escapeHtml(appVersion)} &nbsp;·&nbsp; Windows 64-bit`;
    }
    if (info.frameless) {
      document.body.classList.add('is-frameless');
    }
    if (!isPreviewMode) {
      document.body.classList.add('is-production');
      const nav = document.querySelector('nav');
      if (nav) nav.style.display = 'none';
    } else {
      document.body.classList.remove('is-production');
    }
    if (step === 1 || step === 5) go(step);
  } catch (_) {}
}

async function bridgePost(path, payload) {
  const r = await fetch(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-DexPort-Token': sessionToken },
    body: JSON.stringify(payload || {})
  });
  return { ok: r.ok, status: r.status, data: await r.json().catch(() => ({})) };
}

async function browseMediaFolder() {
  const res = await bridgePost('/api/browse-folder', { initial: mediaPath, for_install: false });
  if (res.ok && res.data && !res.data.cancelled && res.data.path) {
    mediaPath = res.data.path;
    mediaState = 'valid';
  } else if (!res.ok) {
    mediaState = 'readonly';
  }
  go(5);
}

async function browseInstallFolder() {
  if (!bridgeReady) return;
  try {
    const res = await bridgePost("/api/browse-folder", {initial: installPath, for_install: true});
    if (res.ok && res.data.path && !res.data.cancelled) { installPath = res.data.path; go(1); }
    else if (!res.ok) alert(res.data.error || "Folder unavailable.");
  } catch (_) { alert("Folder picker unavailable."); }
}

async function startRealInstall() {
  installError = '';
  if (isPreviewMode) return;
  let res;
  try { res = await bridgePost('/api/install/start', {
    dir: installPath,
    desktop_shortcut: checks[0],
    autostart: false
  }); } catch (_) { res = {ok:false,data:{error:"Installer connection lost."}}; }
  if (!res.ok) {
    installError = (res.data && res.data.error) || 'Installation could not start.';
    const ph = document.getElementById('phase');
    const pc = document.getElementById('pct');
    if (ph) ph.textContent = installError;
    if (pc) pc.textContent = '!';
    return;
  }
  clearInterval(timer);
  timer = setInterval(async () => {
    try {
      const r = await fetch('/api/install/status');
      const st = await r.json();
      const ph = document.getElementById('phase');
      const pc = document.getElementById('pct');
      const bar = document.getElementById('bar');
      if (ph && st.message) ph.textContent = st.message;
      if (st.state === 'succeeded') {
        clearInterval(timer);
        if (bar) bar.style.width = '100%';
        if (pc) pc.textContent = '100%';
        go(3);
      } else if (st.state === 'failed' || st.state === 'cancelled') {
        clearInterval(timer);
        installError = st.message || 'Installation failed.';
        if (pc) pc.textContent = '!';
      } else if (bar && pc) {
        const rawPct = Number(st.progress);
        const pct = Number.isFinite(rawPct) ? Math.max(0, Math.min(99, Math.round(rawPct))) : 0;
        pc.textContent = `${pct}%`;
        bar.style.width = `${pct}%`;
      }
    } catch (_) {}
  }, 400);
}

async function cancelRealInstall() {
  if (!isPreviewMode) {
    try { const res = await bridgePost('/api/install/cancel', {});
      if (!res.ok || !res.data.ok) { alert(res.data.error || "Cannot cancel safely."); return; }
    } catch (_) { alert("Installer connection lost."); return; }
  }
  clearInterval(timer);
  go(1);
}

async function launchInstalledApp() {
  if (!isPreviewMode) {
    try { const res = await bridgePost('/api/launch-app', {});
      if (!res.ok || !res.data.ok) { alert(res.data.error || "Could not launch DexPort."); return; }
      window.close();
    } catch (_) { alert("Installer connection lost."); }
    return;
  }
  go(4);
}

async function startWinDrag(ev) {
  if (!ev || ev.button !== 0 || !bridgeReady) return;
  try { await bridgePost('/api/window/drag', {}); } catch (_) {}
}

async function winMinimize() {
  if (!bridgeReady) return;
  try { await bridgePost('/api/window/minimize', {}); } catch (_) {}
}

async function winClose() {
  if (!bridgeReady) { window.close(); return; }
  try {
    const res = await bridgePost('/api/window/close', {});
    if (!res.ok && res.data && res.data.error) {
      alert(res.data.error);
    }
  } catch (_) { window.close(); }
}

initBridge();

go(0);
