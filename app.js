'use strict';
const $ = s => document.querySelector(s);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const STEP = { download: 'Tải', transcribe: 'Nhận lời', translate: 'Dịch', dub: 'Lồng tiếng', render: 'Xuất video' };
const open = new Set();
let langNames = {}, lastKey = '';

const post = body => ({ method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });

async function api(url, opts) {
  const r = await fetch(url, opts);
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.detail || 'Có lỗi xảy ra.');
  return j;
}

async function init() {
  const c = await api('/api/config');
  c.langs.forEach(l => { langNames[l.code] = l.name; });
  $('#langs').innerHTML = c.langs.map(l =>
    `<label><input type="checkbox" value="${l.code}"${l.code === 'vi' ? ' checked' : ''}><span>${esc(l.name)}</span></label>`).join('');
  banner(c);
  poll();
  setInterval(poll, 2000);
  if (!c.ai_key) openSettings();
}

function banner(c) {
  const warn = [];
  if (!c.ffmpeg) warn.push('Không tìm thấy ffmpeg. Hãy cài lại ứng dụng.');
  if (!c.ai_key) warn.push('Chưa có khóa API dịch (' + (c.provider || 'anthropic') + ') nên chưa dịch được. <button class="ghost" data-act="settings">Mở Cài đặt</button>');
  $('#banner').innerHTML = warn.join('<br>');
  $('#banner').hidden = !warn.length;
}
async function refreshBanner() { try { banner(await api('/api/config')); } catch {} }

function options() {
  return {
    langs: [...document.querySelectorAll('#langs input:checked')].map(i => i.value),
    dub: $('#dub').checked, subs: $('#subs').checked,
    gender: document.querySelector('input[name=gender]:checked').value,
    bg_volume: Number($('#bg').value) / 100,
    sub_font: $('#subFont').value, sub_size: Number($('#subSize').value),
    sub_color: $('#subColor').value, sub_outline_color: $('#subOutlineColor').value,
    sub_outline: Number($('#subOutline').value), sub_bold: $('#subBold').checked,
    sub_box: $('#subBox').checked, sub_box_opacity: Number($('#subBoxOpacity').value) / 100,
    sub_position: $('#subPosition').value, sub_margin_v: Number($('#subMarginV').value),
    cover_mode: $('#coverMode').value, cover_region: $('#coverRegion').value,
    cover_y: Number($('#coverY').value), cover_height: Number($('#coverHeight').value),
    cover_opacity: Number($('#coverOpacity').value) / 100, cover_blur: Number($('#coverBlur').value),
    cover_strength: Number($('#coverStrength').value), cover_sensitivity: Number($('#coverSensitivity').value)
  };
}

$('#bg').addEventListener('input', () => { $('#bgOut').textContent = $('#bg').value + '%'; });
$('#files').addEventListener('change', () => {
  const n = $('#files').files.length;
  $('#fileNames').textContent = n ? `Đã chọn ${n} file` : '';
});

$('#go').addEventListener('click', async () => {
  const btn = $('#go'), msg = $('#msg');
  const urls = $('#links').value.split('\n').map(s => s.trim()).filter(Boolean);
  const files = [...$('#files').files];
  msg.className = 'small'; msg.textContent = '';
  if (!urls.length && !files.length) { msg.className = 'small bad'; msg.textContent = 'Hãy dán link hoặc chọn file video.'; return; }
  btn.disabled = true;
  try {
    let n = 0;
    if (urls.length) n += (await api('/api/jobs', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ urls, options: options() }) })).ids.length;
    if (files.length) {
      const fd = new FormData(); files.forEach(f => fd.append('files', f)); fd.append('options', JSON.stringify(options()));
      n += (await api('/api/upload', { method: 'POST', body: fd })).ids.length;
    }
    $('#links').value = ''; $('#files').value = ''; $('#fileNames').textContent = '';
    msg.className = 'small ok'; msg.textContent = `Đã thêm ${n} video vào hàng đợi.`;
    poll();
  } catch (e) { msg.className = 'small bad'; msg.textContent = e.message; }
  btn.disabled = false;
});

document.addEventListener('click', async e => {
  const b = e.target.closest('[data-act]'); if (!b) return;
  try {
    if (b.dataset.act === 'settings') { openSettings(); return; }
    if (b.dataset.act === 'open') await api('/api/open', post({ job_id: b.dataset.id, name: b.dataset.name }));
    if (b.dataset.act === 'reveal') await api('/api/open', post({ job_id: b.dataset.id, name: b.dataset.name, reveal: true }));
    if (b.dataset.act === 'retry') await api(`/api/jobs/${b.dataset.id}/retry`, { method: 'POST' });
    if (b.dataset.act === 'del') { if (!confirm('Xóa video này khỏi hàng đợi? Các file đã xuất trong thư mục video của bạn vẫn được giữ.')) return; await api(`/api/jobs/${b.dataset.id}`, { method: 'DELETE' }); }
    poll();
  } catch (err) { alert(err.message); }
});
document.addEventListener('toggle', e => {
  if (e.target.matches('details[data-id]')) e.target.open ? open.add(e.target.dataset.id) : open.delete(e.target.dataset.id);
}, true);

function track(j) {
  const idx = j.steps.indexOf(j.step);
  const cls = k => j.status === 'done' ? 'done'
    : j.status === 'error' ? (idx >= 0 ? (k < idx ? 'done' : k === idx ? 'fail' : '') : '')
    : j.status === 'running' ? (k < idx ? 'done' : k === idx ? 'now' : '') : '';
  return `<div class="track" aria-hidden="true">${j.steps.map((_, k) => `<div class="${cls(k)}"></div>`).join('')}</div>
    <div class="labels">${j.steps.map((s, k) => `<span class="${cls(k)}">${STEP[s]}</span>`).join('')}</div>`;
}

function card(j) {
  const status = { queued: 'Đang chờ', running: `Đang chạy, ${j.progress}%`, done: 'Hoàn thành', error: 'Lỗi' }[j.status];
  const stCls = j.status === 'error' ? 'bad' : j.status === 'done' ? 'ok' : 'muted';
  const outs = j.outputs.map(o => `<span class="o">${esc(langNames[o.lang] || o.lang)}
      <span class="muted small">${(o.size / 1048576).toFixed(1)} MB</span>
      <button class="ghost" data-act="open" data-id="${j.id}" data-name="${esc(o.name)}">Mở video</button>
      <button class="ghost" data-act="reveal" data-id="${j.id}" data-name="${esc(o.name)}">Hiện trong thư mục</button></span>`).join('');
  return `<article class="job">
    <div class="top"><div><div class="title">${esc(j.title)}</div><div class="small ${stCls}">${status}</div></div>
      <div class="acts">${j.status === 'error' || j.status === 'done' ? `<button class="ghost" data-act="retry" data-id="${j.id}">${j.status === 'done' ? 'Chạy lại' : 'Thử lại'}</button>` : ''}
        ${j.status !== 'running' ? `<button class="ghost danger" data-act="del" data-id="${j.id}">Xóa</button>` : ''}</div></div>
    ${j.steps.length ? track(j) : ''}
    ${j.error ? `<p class="small bad">${esc(j.error)}</p>` : ''}
    ${outs ? `<div class="outs">${outs}</div>` : ''}
    <details data-id="${j.id}"${open.has(j.id) ? ' open' : ''}><summary>Nhật ký</summary><pre>${esc(j.log.join('\n'))}</pre></details>
  </article>`;
}

async function poll() {
  let jobs;
  try { jobs = await api('/api/jobs'); } catch { return; }
  const key = JSON.stringify(jobs);
  if (key === lastKey) return;
  lastKey = key;
  const c = s => jobs.filter(j => j.status === s).length;
  $('#summary').textContent = jobs.length
    ? `${c('done')} hoàn thành, ${c('running') + c('queued')} đang chờ hoặc chạy, ${c('error')} lỗi`
    : '';
  const keepScroll = document.activeElement && document.activeElement.closest('pre');
  if (keepScroll) return;
  $('#jobs').innerHTML = jobs.length ? jobs.map(card).join('') : '<p class="empty">Chưa có video nào. Dán link hoặc chọn file ở trên để bắt đầu.</p>';
}

/* ---------- Cài đặt ---------- */
const desktopApi = () => window.pywebview && window.pywebview.api;
const PROVIDERS = ['gemini', 'openai', 'deepseek', 'openrouter', 'custom'];
function syncProvider() {
  const cur = $('#provider').value;
  document.querySelectorAll('.providerFields').forEach(el => { el.hidden = el.dataset.provider !== cur; });
}
async function openSettings() {
  const s = await api('/api/settings');
  $('#apiKey').value = '';
  PROVIDERS.forEach(k => { $('#' + k + 'ApiKey').value = ''; });
  $('#provider').value = s.provider || 'anthropic';
  $('#keyState').textContent = s.has_anthropic_key ? `Đã lưu khóa Anthropic (${s.anthropic_key_hint}). Để trống nếu không muốn đổi.` : 'Chưa có khóa Anthropic. Lấy khóa tại console.anthropic.com.';
  PROVIDERS.forEach(k => {
    const has = s['has_' + k + '_key'], hint = s[k + '_key_hint'];
    $('#' + k + 'KeyState').textContent = has ? `Đã lưu khóa (${hint}). Để trống nếu không muốn đổi.` : 'Chưa có khóa cho nhà cung cấp này.';
    $('#' + k + 'Model').value = s[k + '_model'] || '';
  });
  $('#customBaseUrl').value = s.custom_base_url || '';
  $('#wm').value = s.whisper_model; $('#cm').value = s.claude_model; $('#outDir').value = s.output_dir;
  $('#ver').textContent = `Phiên bản ${s.version}. Dữ liệu và nhật ký: ${s.data_dir}`;
  $('#testMsg').textContent = ''; $('#setMsg').textContent = '';
  $('#pick').hidden = !desktopApi(); syncProvider();
  if (!$('#settings').open) $('#settings').showModal();
}
$('#provider').addEventListener('change', syncProvider);
$('#openSettings').addEventListener('click', openSettings);
$('#closeSet').addEventListener('click', () => $('#settings').close());
$('#pick').addEventListener('click', async () => { const d = await desktopApi().choose_folder(); if (d) $('#outDir').value = d; });
$('#openOut').addEventListener('click', () => api('/api/open', post({ target: 'output' })).catch(e => alert(e.message)));
$('#openData').addEventListener('click', () => api('/api/open', post({ target: 'data' })).catch(e => alert(e.message)));
async function saveSettings() {
  const body = { provider: $('#provider').value, whisper_model: $('#wm').value,
    claude_model: $('#cm').value, custom_base_url: $('#customBaseUrl').value.trim(),
    output_dir: $('#outDir').value };
  PROVIDERS.forEach(k => { body[k + '_model'] = $('#' + k + 'Model').value.trim(); });
  if ($('#apiKey').value.trim()) body.api_key = $('#apiKey').value.trim();
  PROVIDERS.forEach(k => {
    const v = $('#' + k + 'ApiKey').value.trim();
    if (v) body[k + '_api_key'] = v;
  });
  await api('/api/settings', post(body));
  $('#apiKey').value = ''; PROVIDERS.forEach(k => { $('#' + k + 'ApiKey').value = ''; });
  await refreshBanner();
  const s = await api('/api/settings');
  $('#keyState').textContent = s.has_anthropic_key ? `Đã lưu khóa Anthropic (${s.anthropic_key_hint}). Để trống nếu không muốn đổi.` : 'Chưa có khóa Anthropic.';
  PROVIDERS.forEach(k => {
    $('#' + k + 'KeyState').textContent = s['has_' + k + '_key']
      ? `Đã lưu khóa (${s[k + '_key_hint']}). Để trống nếu không muốn đổi.` : 'Chưa có khóa cho nhà cung cấp này.';
  });
}
$('#saveSet').addEventListener('click', async () => {
  const m = $('#setMsg'); m.className = 'small';
  try { await saveSettings(); m.className = 'small ok'; m.textContent = 'Đã lưu.'; }
  catch (e) { m.className = 'small bad'; m.textContent = e.message; }
});
$('#testKey').addEventListener('click', async () => {
  const m = $('#testMsg'); m.className = 'small muted'; m.textContent = 'Đang kiểm tra...';
  try {
    await saveSettings();
    const r = await api('/api/settings/test-key', { method: 'POST' });
    m.className = 'small ' + (r.ok ? 'ok' : 'bad'); m.textContent = r.message;
  } catch (e) { m.className = 'small bad'; m.textContent = e.message; }
});

/* ---------- Xem trước style phụ đề + vùng che ---------- */
function updatePreview() {
  const pairs = [['subSize','subSizeOut',''],['subOutline','subOutlineOut',''],['subMarginV','subMarginVOut',''],
    ['subBoxOpacity','subBoxOpacityOut','%'],['coverY','coverYOut','%'],['coverHeight','coverHeightOut','%'],
    ['coverOpacity','coverOpacityOut','%'],['coverBlur','coverBlurOut',''],
    ['coverStrength','coverStrengthOut','%'],['coverSensitivity','coverSensitivityOut','%']];
  pairs.forEach(([i,o,s]) => { $('#'+o).textContent = $('#'+i).value + s; });
  const txt = $('#subPreviewText'), o = options();
  txt.style.fontFamily = o.sub_font; txt.style.fontSize = (o.sub_size * 1.4) + 'px';
  txt.style.color = o.sub_color; txt.style.fontWeight = o.sub_bold ? '700' : '400';
  txt.style.webkitTextStroke = o.sub_outline ? `${Math.max(1, o.sub_outline / 2)}px ${o.sub_outline_color}` : '0';
  txt.style.background = o.sub_box ? `rgba(0,0,0,${o.sub_box_opacity})` : 'transparent';
  txt.style.padding = o.sub_box ? '2px 10px' : '0';
  const box = $('#subPreview');
  box.style.alignItems = o.sub_position === 'top' ? 'flex-start' : 'flex-end';
  txt.style.margin = `${Math.min(o.sub_margin_v, 80)}px 0`;
  const cov = $('#coverPreview');
  let y = o.cover_y, h = o.cover_height;
  if (o.cover_region === 'bottom') { y = 82; h = 18; }
  if (o.cover_region === 'top') { y = 0; h = 15; }
  cov.style.display = o.cover_mode === 'none' ? 'none' : 'block';
  cov.style.top = y + '%'; cov.style.height = Math.min(h, 100 - y) + '%';
  cov.style.background = o.cover_mode === 'black' ? `rgba(0,0,0,${o.cover_opacity})`
    : o.cover_mode === 'noise_inpaint' ? 'repeating-conic-gradient(rgba(255,255,255,.35) 0 .0001turn, rgba(0,0,0,.18) .0002turn)'
    : o.cover_mode === 'ocr_bbox' ? 'rgba(255,230,0,.18)' : 'rgba(255,255,255,.25)';
  cov.style.border = o.cover_mode === 'ocr_bbox' ? '2px dashed #ffe600' : 'none';
  cov.style.backdropFilter = (o.cover_mode === 'blur' || o.cover_mode === 'noise_inpaint' || o.cover_mode === 'ocr_bbox')
    ? `blur(${Math.min(o.cover_mode === 'blur' ? o.cover_blur : o.cover_strength / 4, 24)}px)` : 'none';
}
document.querySelectorAll('.stylebox input, .stylebox select').forEach(el => el.addEventListener('input', updatePreview));
updatePreview();

init();

/* Tabs gọn cho hộp Phụ đề & che text gốc */
document.querySelectorAll('.tab[data-tab]').forEach(btn => btn.addEventListener('click', () => {
  document.querySelectorAll('.tab[data-tab]').forEach(b => {
    const on = b === btn; b.classList.toggle('active', on); b.setAttribute('aria-selected', on);
  });
  document.querySelectorAll('.tabpanel[data-panel]').forEach(panel => {
    panel.hidden = panel.dataset.panel !== btn.dataset.tab;
  });
  if (typeof updatePreview === 'function') updatePreview();
}));
