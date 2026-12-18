// WFC Programs pages: forecast for each program's next session, drawn from
// the same data.json as the home page. Advisory only; never makes a call.
(() => {
const body = document.body;
const PID = body.dataset.program || null;
const DATA = body.dataset.data || '../data.json';
const app = document.getElementById('app');
const TZ = 'America/New_York';
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const R = v => v == null || isNaN(v) ? '–' : Math.round(v);
// "4–7", or just "4" when both ends round to the same number
const range = (a, b) => R(a) === R(b) ? `${R(b)}` : `${R(a)}–${R(b)}`;
const COMPASS = ['N','NNE','NE','ENE','E','ESE','SE','SSE','S','SSW','SW','WSW','W','WNW','NW','NNW'];
const cmp = d => d == null ? '–' : COMPASS[Math.round(((d % 360 + 360) % 360) / 22.5) % 16];
const fmt = (d, o) => new Intl.DateTimeFormat('en-US', Object.assign({timeZone: TZ}, o)).format(d);
const clock = d => fmt(d, {hour: 'numeric', minute: '2-digit'});
const sclock = d => clock(d).replace(':00', '');
const hr = d => fmt(d, {hour: 'numeric'}).replace(' AM', 'a').replace(' PM', 'p');
const dayName = d => fmt(d, {weekday: 'short', month: 'short', day: 'numeric'});
const longDay = d => fmt(d, {weekday: 'long', month: 'long', day: 'numeric'});
const hm = s => { if (!s) return ''; const [h, m] = s.split(':').map(Number); return `${h % 12 || 12}${m ? ':' + String(m).padStart(2, '0') : ''} ${h < 12 ? 'AM' : 'PM'}`; };

// NWS wind chill (F, mph). Equal to air temp when it does not apply.
const chill = (t, kn) => {
  if (t == null || kn == null) return null;
  const v = kn * 1.15078;
  return t <= 50 && v >= 3 ? 35.74 + 0.6215 * t - 35.75 * v ** 0.16 + 0.4275 * t * v ** 0.16 : t;
};
const sky = (code, snow) => {
  if (code == null) return '–';
  if (snow > 0 || [71, 73, 75, 77, 85, 86].includes(code)) return '🌨️';
  if (code >= 95) return '⛈️';
  if (code >= 51) return '🌧️';
  if (code === 45 || code === 48) return '🌫️';
  if (code === 3) return '☁️';
  if (code === 2) return '⛅';
  return code === 1 ? '🌤️' : '☀️';
};
const arrow = (deg, size = 18, color = '#004680') => deg == null ? '' :
  `<svg width="${size}" height="${size}" viewBox="0 0 20 20" aria-label="from ${cmp(deg)}" style="vertical-align:middle"><g transform="rotate(${deg} 10 10)"><line x1="10" y1="2" x2="10" y2="15" stroke="${color}" stroke-width="2.4" stroke-linecap="round"/><path d="M5 12 L10 19 L15 12 Z" fill="${color}"/></g></svg>`;

const limitsFor = (d, prog) => {
  const a = ((d.status && d.status.activities) || []).find(x => x.id === (prog && prog.activity));
  const L = (a && a.limits) || {};
  return {label: a ? a.label : 'Sailing', gust: L.gust_halt || 25, wind: L.wind_halt || 22};
};

// The forecast rows for one session: an hour either side for context.
function sessionRows(f, ses) {
  if (!f || !f.times) return null;
  const st = new Date(ses.start).getTime(), en = new Date(ses.end).getTime();
  const lo = Math.floor(st / 3600e3) * 3600e3 - 3600e3, hi = Math.ceil(en / 3600e3) * 3600e3 + 3600e3;
  const rows = [];
  f.times.forEach((t, i) => {
    const ms = new Date(t).getTime();
    if (ms < lo || ms > hi) return;
    const g = k => f[k] ? f[k][i] : null;
    rows.push({d: new Date(t), ms, inWin: ms >= Math.floor(st / 3600e3) * 3600e3 && ms <= en,
      wind: g('wind'), gust: g('gust'), lo: g('lo'), hi: g('hi'), dir: g('dir'), wave: g('wave'),
      temp: g('temp_f'), rain: g('rain_pct'), code: g('code'), precip: g('precip_in'), snow: g('snow_in')});
  });
  const win = rows.filter(r => r.inWin);
  return win.length ? {rows, win, st, en} : null;
}

function summary(S) {
  const v = k => S.win.map(r => r[k]).filter(x => x != null);
  const max = a => a.length ? Math.max(...a) : null, min = a => a.length ? Math.min(...a) : null;
  const pk = S.win.reduce((a, r) => (r.gust ?? -1) > (a ? a.gust ?? -1 : -1) ? r : a, null);
  const ch = S.win.map(r => chill(r.temp, r.wind)).filter(x => x != null);
  const dirs = v('dir');
  const mean = dirs.length ? (Math.atan2(dirs.reduce((a, d) => a + Math.sin(d * Math.PI / 180), 0), dirs.reduce((a, d) => a + Math.cos(d * Math.PI / 180), 0)) * 180 / Math.PI + 360) % 360 : null;
  return {wmin: min(v('wind')), wmax: max(v('wind')), gmax: pk && pk.gust, gat: pk && pk.d, dir: mean,
    tmin: min(v('temp')), tmax: max(v('temp')), chill: min(ch), wave: max(v('wave')),
    rain: max(v('rain')), precip: v('precip').reduce((a, x) => a + x, 0), snow: v('snow').reduce((a, x) => a + x, 0)};
}

function tilesPart(s, S, d, lim) {
  const codes = S.win.map(r => r.code).filter(c => c != null);
  const water = d.water && d.water.temp_f;
  const tile = (k, v, unit, sub, cls = '') => `<div class="tile ${cls}"><div class="k">${k}</div><div class="v n">${v}<small>${unit}</small></div><div class="s n">${sub}</div></div>`;
  const wet = s.snow > 0 ? `${s.snow.toFixed(1)}" snow` : s.precip >= 0.01 ? `${s.precip.toFixed(2)}" rain` : 'dry';
  return `<section><div class="tiles">
${tile('Wind ' + arrow(s.dir, 16), range(s.wmin, s.wmax), ' kn', `from ${cmp(s.dir)}`)}
${tile('Gusts', R(s.gmax), ' kn', s.gat ? 'peak ' + hr(s.gat) : '', s.gmax >= lim.gust ? 'hot' : '')}
${tile('Harbor waves', s.wave == null ? '–' : s.wave.toFixed(1), ' ft', 'max')}
${tile('Air', R(s.tmax), '°F', `low ${R(s.tmin)}°`)}
${tile('Wind chill', R(s.chill), '°F', 'coldest', s.chill != null && s.chill <= 32 ? 'cold' : '')}
${tile('Water', R(water), '°F', d.water ? esc(d.water.source) : '', water != null && water <= 45 ? 'cold' : '')}
<div class="tile wide"><span style="font-size:34px;line-height:1">${sky(codes.length ? Math.max(...codes) : null, s.snow)}</span><div><div class="k">Rain / snow chance</div><div class="v n">${R(s.rain)}<small>%</small></div></div><div class="s n" style="margin-left:auto;font-size:14px">${wet}</div></div>
</div></section>`;
}

function windChart(S, lim) {
  const W = 520, H = 230, L = 34, Rr = 12, T = 14, B = 54;
  const rows = S.rows;
  const t0 = rows[0].ms, t1 = rows[rows.length - 1].ms;
  const dmax = Math.max(...rows.map(r => Math.max(r.gust || 0, r.hi || 0)));
  const showLine = dmax >= lim.gust * 0.6;
  const top = Math.ceil(Math.max(showLine ? lim.gust + 4 : 0, 15, dmax * 1.2) / 5) * 5;
  const x = ms => L + (ms - t0) / (t1 - t0 || 1) * (W - L - Rr);
  const y = v => T + (1 - v / top) * (H - T - B);
  const line = k => rows.filter(r => r[k] != null).map((r, j) => `${j ? 'L' : 'M'}${x(r.ms).toFixed(1)} ${y(r[k]).toFixed(1)}`).join(' ');
  const band = rows.filter(r => r.lo != null && r.hi != null);
  const bandPath = band.length ? 'M' + band.map(r => `${x(r.ms).toFixed(1)} ${y(r.hi).toFixed(1)}`).join(' L') + ' L' + band.slice().reverse().map(r => `${x(r.ms).toFixed(1)} ${y(r.lo).toFixed(1)}`).join(' L') + ' Z' : '';
  const grid = [];
  for (let v = 0; v <= top; v += 5) grid.push(`<line x1="${L}" x2="${W - Rr}" y1="${y(v)}" y2="${y(v)}" stroke="#e6eef2"/><text x="${L - 6}" y="${y(v) + 4}" text-anchor="end" font-size="11" fill="#4a5d68">${v}</text>`);
  const xs = Math.max(t0, S.st), xe = Math.min(t1, S.en);
  const labels = rows.map(r => `<text x="${x(r.ms)}" y="${H - B + 16}" text-anchor="middle" font-size="12" fill="${r.inWin ? '#0b1f2a' : '#8a9aa3'}" font-weight="${r.inWin ? 600 : 400}">${hr(r.d)}</text>`).join('');
  const arrows = rows.map(r => r.dir == null ? '' : `<g transform="translate(${x(r.ms) - 10} ${H - B + 24})">${arrow(r.dir, 20, r.inWin ? '#004680' : '#9fb4bf').replace('<svg ', '<svg x="0" y="0" ')}</g>`).join('');
  const last = rows.filter(r => r.gust != null).slice(-1)[0], lastW = rows.filter(r => r.wind != null).slice(-1)[0];
  const dots = rows.map(r => r.gust == null ? '' : `<circle cx="${x(r.ms)}" cy="${y(r.gust)}" r="3.5" fill="${r.gust >= lim.gust ? '#c62828' : '#7fb6cf'}" stroke="#fff" stroke-width="2"/>`).join('')
    + rows.map(r => r.wind == null ? '' : `<circle cx="${x(r.ms)}" cy="${y(r.wind)}" r="3.5" fill="#004680" stroke="#fff" stroke-width="2"/>`).join('');
  const peak = S.win.reduce((a, r) => (r.gust ?? -1) > (a ? a.gust ?? -1 : -1) ? r : a, null);
  const hits = rows.map((r, j) => {
    const a = j ? (x(rows[j - 1].ms) + x(r.ms)) / 2 : L, b = j < rows.length - 1 ? (x(r.ms) + x(rows[j + 1].ms)) / 2 : W - Rr;
    return `<rect class="hit" data-j="${j}" x="${a}" y="${T}" width="${b - a}" height="${H - T - 2}" fill="transparent"/>`;
  }).join('');
  return `<svg class="chart" viewBox="0 0 ${W} ${H}" role="img" aria-label="Wind and gusts by hour, knots">
<rect x="${x(xs)}" y="${T}" width="${x(xe) - x(xs)}" height="${H - T - B}" fill="#fff6dc"/>
<text x="${(x(xs) + x(xe)) / 2}" y="${T + 12}" text-anchor="middle" font-size="11" font-weight="600" fill="#8a6d1a">ON THE WATER ${esc(sclock(new Date(S.st)))}–${esc(sclock(new Date(S.en)))}</text>
${grid.join('')}
${bandPath ? `<path d="${bandPath}" fill="#d6e8f0" opacity=".9"/>` : ''}
${showLine ? `<line x1="${L}" x2="${W - Rr}" y1="${y(lim.gust)}" y2="${y(lim.gust)}" stroke="#c62828" stroke-width="1.5" stroke-dasharray="5 4"/>
<text x="${W - Rr}" y="${y(lim.gust) - 5}" text-anchor="end" font-size="11" font-weight="600" fill="#c62828">${esc(lim.label.split(' ')[0])} limit: gusts ${lim.gust} kn</text>` : ''}
<path d="${line('gust')}" fill="none" stroke="#7fb6cf" stroke-width="2" stroke-dasharray="1 0"/>
<path d="${line('wind')}" fill="none" stroke="#004680" stroke-width="2.5"/>
${dots}
${peak && peak.gust != null ? `<text x="${x(peak.ms)}" y="${y(peak.gust) - 9}" text-anchor="middle" font-size="12" font-weight="700" fill="#0b1f2a">${R(peak.gust)}</text>` : ''}
${last ? `<text x="${x(last.ms) - 6}" y="${y(last.gust) - 9}" text-anchor="end" font-size="11" fill="#4a5d68">gusts</text>` : ''}
${lastW ? `<text x="${x(lastW.ms) - 6}" y="${y(lastW.wind) + 16}" text-anchor="end" font-size="11" fill="#4a5d68">wind</text>` : ''}
<line id="xh" x1="0" x2="0" y1="${T}" y2="${H - B}" stroke="#0b1f2a" stroke-width="1" opacity="0"/>
${labels}${arrows}${hits}</svg>`;
}

function hourGrid(S) {
  const cols = S.win;
  const n = cols.length;
  const cells = (lab, f) => `<div class="rl">${lab}</div>` + cols.map(r => `<div class="n">${f(r)}</div>`).join('');
  return `<div class="grid" style="grid-template-columns:72px repeat(${n},minmax(0,1fr))">
<div class="h rl"></div>${cols.map(r => `<div class="h n">${hr(r.d)}</div>`).join('')}
${cells('Sky', r => `<span class="sky">${sky(r.code, r.snow)}</span>`)}
${cells('Wind', r => `${arrow(r.dir, 14)} ${R(r.wind)}`)}
${cells('Gusts', r => R(r.gust))}
${cells('Air °F', r => R(r.temp))}
${cells('Chill °F', r => R(chill(r.temp, r.wind)))}
${cells('Rain %', r => R(r.rain))}
${cells('Waves ft', r => r.wave == null ? '–' : r.wave.toFixed(1))}
</div>`;
}

function wire(S) {
  const svg = app.querySelector('.chart'), out = app.querySelector('.readout'), xh = svg && svg.querySelector('#xh');
  if (!svg) return;
  const show = j => {
    const r = S.rows[j];
    if (!r) return;
    const x = r.ms; // crosshair at the hour
    const rect = svg.querySelector(`.hit[data-j="${j}"]`);
    const cx = j === 0 ? +rect.getAttribute('x') : j === S.rows.length - 1 ? +rect.getAttribute('x') + +rect.getAttribute('width') : +rect.getAttribute('x') + +rect.getAttribute('width') / 2;
    xh.setAttribute('x1', cx); xh.setAttribute('x2', cx); xh.setAttribute('opacity', '.35');
    out.innerHTML = `<b>${esc(hr(r.d))}</b> · wind <b>${R(r.wind)}</b> kn${r.lo != null && r.hi != null ? ` (models ${R(r.lo)}–${R(r.hi)})` : ""} · gusts <b>${R(r.gust)}</b> · from ${cmp(r.dir)} ${arrow(r.dir, 14)}`;
  };
  svg.querySelectorAll('.hit').forEach(h => {
    h.addEventListener('pointerenter', () => show(+h.dataset.j));
    h.addEventListener('click', () => show(+h.dataset.j));
  });
  const pk = S.rows.indexOf(S.win.reduce((a, r) => (r.gust ?? -1) > (a.gust ?? -1) ? r : a, S.win[0]));
  show(pk);
}

function programPage(d) {
  const prog = (d.programs || []).find(p => p.id === PID);
  if (!prog) { app.innerHTML = `<section><p>This program is not set up yet.</p></section>`; return; }
  const lim = limitsFor(d, prog);
  document.getElementById('name').textContent = prog.name;
  const f = d.forecast;
  let ses = null, S = null;
  for (const s of prog.sessions || []) { S = sessionRows(f, s); if (S) { ses = s; break; } }
  if (!S) {
    const nxt = (prog.sessions || [])[0];
    document.getElementById('when').textContent = nxt ? `${longDay(new Date(nxt.start))} · ${hm(prog.start)}–${hm(prog.end)}` : `${(prog.weekdays || []).join(', ')} · ${hm(prog.start)}–${hm(prog.end)}`;
    const opens = nxt ? new Date(new Date(nxt.start).getTime() - 72 * 3600e3) : null;
    app.innerHTML = `<section><div class="wait"><div style="font-size:30px">🗓️</div><b style="font-size:17px">${nxt ? 'Forecast opens ' + esc(dayName(opens)) : 'No session in the next week'}</b>
<div class="m">${nxt ? 'Three days before we sail.' : ''}</div></div></section>`;
    return;
  }
  document.getElementById('when').textContent = `${longDay(new Date(ses.start))} · ${sclock(new Date(ses.start))} – ${sclock(new Date(ses.end))}`;
  document.title = `${prog.name} forecast · ${dayName(new Date(ses.start))}`;
  const s = summary(S);
  const more = (prog.sessions || []).filter(x => x !== ses).slice(0, 2).map(x => {
    const T = sessionRows(f, x);
    if (!T) return `<div class="card soon" style="pointer-events:none;opacity:.6"><b>${esc(dayName(new Date(x.start)))}</b> <span class="m">forecast opens ${esc(dayName(new Date(new Date(x.start).getTime() - 72 * 3600e3)))}</span></div>`;
    const t = summary(T);
    return `<div class="card"><div class="hd"><b>${esc(dayName(new Date(x.start)))}</b><span class="m">${hm(prog.start)}–${hm(prog.end)}</span></div><div class="mini n"><span>${arrow(t.dir, 16)} <b>${range(t.wmin, t.wmax)}</b> kn</span><span>gusts <b class="${t.gmax >= lim.gust ? 'hot' : ''}">${R(t.gmax)}</b></span><span><b>${R(t.tmax)}°</b> air</span></div></div>`;
  }).join('');
  app.innerHTML = tilesPart(s, S, d, lim)
    + `<section><h2>Wind, knots</h2>${windChart(S, lim)}<div class="readout"></div>
<div class="key"><span><i style="background:#004680;height:3px"></i> wind (middle of ${f.models.length} models)</span><span><i style="background:#7fb6cf;height:3px"></i> gusts</span><span><i style="background:#d6e8f0"></i> model range</span><span>arrows: blowing toward</span></div></section>`
    + `<section><h2>Hour by hour</h2>${hourGrid(S)}</section>`
    + (more ? `<section><h2>Next sessions</h2><div class="cards">${more}</div></section>` : '');
  wire(S);
}

function listPage(d) {
  const f = d.forecast;
  const cards = (d.programs || []).map(p => {
    const lim = limitsFor(d, p);
    if (!p.sessions || !p.start) {
      return `<div class="card soon"><div class="hd"><b style="font-size:18px">${esc(p.name)}</b><span class="m">${esc(p.blurb || 'Coming soon')}</span></div></div>`;
    }
    const nxt = p.sessions[0];
    const T = nxt && sessionRows(f, nxt);
    const t = T && summary(T);
    const when = nxt ? `${dayName(new Date(nxt.start))} · ${hm(p.start)}–${hm(p.end)}` : 'No session this week';
    return `<a class="card" href="${esc(p.id)}/"><div class="hd"><b style="font-size:18px">${esc(p.name)}</b><span class="m">${esc(when)}</span></div>
${t ? `<div class="mini n"><span>${arrow(t.dir, 16)} <b>${range(t.wmin, t.wmax)}</b> kn</span><span>gusts <b class="${t.gmax >= lim.gust ? 'hot' : ''}">${R(t.gmax)}</b></span><span><b>${R(t.tmax)}°</b> air</span><span><b>${R(t.chill)}°</b> chill</span></div>` : `<div class="m" style="margin-top:6px">${nxt ? 'Forecast opens ' + esc(dayName(new Date(new Date(nxt.start).getTime() - 72 * 3600e3))) : ''}</div>`}</a>`;
  }).join('');
  app.innerHTML = `<section><div class="cards">${cards}</div></section>`;
}

function render(d) {
  const b = d.built_at ? new Date(d.built_at) : null, age = b ? (Date.now() - b) / 60000 : null;
  document.getElementById('dot').className = 'dot' + (!b || age > 30 ? ' stale' : '');
  document.getElementById('upd').textContent = b ? `Forecast updated ${clock(b)}, ${dayName(b)}` : '';
  (PID ? programPage : listPage)(d);
}

async function load() {
  try {
    const r = await fetch(DATA + '?t=' + Date.now(), {cache: 'no-store'});
    if (!r.ok) throw new Error('HTTP ' + r.status);
    render(await r.json());
  } catch (e) {
    if (!app.innerHTML) app.innerHTML = `<section><p>Could not load the forecast. Try again in a minute.</p></section>`;
    console.log('load failed', e);
  }
}
document.querySelectorAll('[data-year]').forEach(e => { e.textContent = new Date().getFullYear(); });
load();
setInterval(load, 300000);
document.addEventListener('visibilitychange', () => { if (!document.hidden) load(); });
})();
