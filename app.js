'use strict';
const $ = s => document.querySelector(s);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const STEP = { download: 'Tải', transcribe: 'Nhận lời', translate: 'Dịch', dub: 'Lồng tiếng', render: 'Xuất video' };
const open = new Set();
let langNames = {}, lastKey = '', queueFilter = 'all';

const post = body => ({ method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });

async function api(url, opts) {
  const r = await fetch(url, opts);
  const j = await r.json().catch(() => ({}));
  if (!r.ok) {
    const d = j.detail ?? j.message ?? j.error;
    const text = x => typeof x === 'string' ? x
      : Array.isArray(x) ? x.map(text).filter(Boolean).join('; ')
      : x && typeof x === 'object' ? text(x.msg || x.message || x.detail || x.error || '')
      : '';
    const msg = text(d) || 'Có lỗi xảy ra. Thử lại sau.';
    throw new Error(msg);
  }
  return j;
}

function toast(text,bad=false){const box=$('#toasts');while(box.children.length>=2)box.firstChild.remove();const t=document.createElement('div');t.className='toast'+(bad?' bad':'');t.textContent=text;box.append(t);setTimeout(()=>t.remove(),4500);}
function fieldError(id,text){const e=$(id);if(e)e.textContent=text||'';}
async function init() {
  const c = await api('/api/config');
  c.langs.forEach(l => { langNames[l.code] = l.name; });
  $('#langs').innerHTML = c.langs.map(l =>
    `<label><input type="checkbox" value="${l.code}"${l.code === 'vi' ? ' checked' : ''}><span>${esc(l.name)}<b>${esc(l.code.toUpperCase())}</b></span></label>`).join('');
  document.querySelectorAll('input[name=gender]').forEach(r=>r.checked=r.value===(c.voice_gender||'female'));
  restoreUiOptions();
  banner(c); updateCounts();
  poll();
  setInterval(poll, 2000);
  if (!c.ai_key) openSettings();
}

const PROVIDER_NAMES={gemini:'Google Gemini',anthropic:'Anthropic Claude',openai:'OpenAI',deepseek:'DeepSeek',openrouter:'OpenRouter',custom:'Custom'};
function providerLine(c){const el=$('#providerLine');if(!el)return;const m=c.model||c.provider_model||'';el.innerHTML=`Dịch phụ đề bằng ${esc(PROVIDER_NAMES[c.provider]||c.provider||'')} ${m?'· '+esc(m):''} — <button type="button" class="link" data-act="settings">đổi nhà cung cấp trong Cài đặt</button>.`;}
function banner(c) { providerLine(c);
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
    bg_volume: Number($('#bg').value) / 100, voice_profile: $('#voiceProfile').value, voice_rate: Number($('#voiceRate').value), voice_pitch: Number($('#voicePitch').value), voice_volume: Number($('#voiceVolume').value),
    sub_font: $('#subFont').value, sub_size: Number($('#subSize').value),
    sub_color: $('#subColor').value, sub_outline_color: $('#subOutlineColor').value,
    sub_outline: Number($('#subOutline').value), sub_bold: $('#subBold').checked,
    sub_italic: $('#subItalic').checked, sub_underline: $('#subUnderline').checked,
    sub_weight: Number($('#subWeight').value), sub_shadow: Number($('#subShadow').value),
    sub_shadow_color: $('#subShadowColor').value,
    sub_letter_spacing: Number($('#subLetterSpacing').value),
    sub_line_spacing: Number($('#subLineSpacing').value), sub_scale_x: Number($('#subScaleX').value),
    sub_box: $('#subBox').checked, sub_box_opacity: Number($('#subBoxOpacity').value) / 100,
    sub_position: $('#subPosition').value, sub_margin_v: Number($('#subMarginV').value),
    cover_mode: $('#coverMode').value, cover_region: $('#coverRegion').value,
    cover_x: Number($('#coverX').value), cover_y: Number($('#coverY').value),
    cover_width: Number($('#coverWidth').value), cover_height: Number($('#coverHeight').value),
    cover_opacity: Number($('#coverOpacity').value) / 100, cover_blur: Number($('#coverBlur').value),
    cover_strength: Number($('#coverStrength').value), cover_sensitivity: Number($('#coverSensitivity').value), cover_padding: Number($('#coverPadding').value),
    music_enabled: $('#musicEnabled').checked, music_id: window._musicId || null,
    music_volume: Number($('#musicVolume').value) / 100,
    music_fade_in: Number($('#musicFadeIn').value) || 0,
    music_fade_out: Number($('#musicFadeOut').value) || 0,
    music_ducking: $('#musicDucking').checked, export_speed: $('#exportSpeed').value,
    aspect_ratio: $('#aspectRatio').value, aspect_mode: $('#aspectMode').value,
    aspect_offset_x: Number($('#aspectOffsetX').value), aspect_offset_y: Number($('#aspectOffsetY').value)
  };
}

document.querySelectorAll('input[name=gender]').forEach(r=>r.addEventListener('change',()=>api('/api/voice-gender',post({gender:r.value})).catch(e=>toast(e.message,true))));
// Persist the whole UI setup so a restart does not forget style/cover/aspect.
const UI_OPTION_IDS=['dub','subs','bg','voiceProfile','voiceRate','voicePitch','voiceVolume','subFont','subSize','subColor','subOutlineColor','subOutline','subBold','subItalic','subUnderline','subWeight','subShadow','subShadowColor','subLetterSpacing','subLineSpacing','subScaleX','subBox','subBoxOpacity','subPosition','subMarginV','coverMode','coverRegion','coverX','coverY','coverWidth','coverHeight','coverOpacity','coverBlur','coverStrength','coverSensitivity','coverPadding','musicEnabled','musicVolume','musicFadeIn','musicFadeOut','musicDucking','exportSpeed','aspectRatio','aspectMode','aspectOffsetX','aspectOffsetY'];
function saveUiOptions(){try{const o={};UI_OPTION_IDS.forEach(id=>{const e=document.getElementById(id);if(e)o[id]=e.type==='checkbox'?e.checked:e.value;});o._langs=[...document.querySelectorAll('#langs input:checked')].map(i=>i.value);o._coreResetMigrated=true;o._subPresetV4=true;localStorage.setItem('vdt-ui-options-v4',JSON.stringify(o));}catch{}}
function restoreUiOptions(){try{let o=JSON.parse(localStorage.getItem('vdt-ui-options-v4')||localStorage.getItem('vdt-ui-options-v3')||'null');if(o&&!o._subPresetV4){if(Number(o.subSize)>0&&Number(o.subSize)<=15&&Number(o.subScaleX||82)<=82){o.subSize='19';o.subScaleX='90';o.subMarginV='14';}o._subPresetV4=true;}if(o&&!o._coreResetMigrated){/* Builds before the core reset could already write v3 with the rejected manual bottom-blur preset; migrate that stale v3 once. The flag preserves a deliberate blur choice made afterwards. */if(Number(o.subSize)>0&&Number(o.subSize)<=15&&Number(o.subScaleX||82)<=82){o.subSize='19';o.subScaleX='90';o.subMarginV='14';}if(o.coverMode==='blur'&&(!o.coverRegion||o.coverRegion==='bottom'))o.coverMode='ocr_bbox';if(Number(o.coverSensitivity)>60)o.coverSensitivity='50';o._coreResetMigrated=true;}if(!o){o=JSON.parse(localStorage.getItem('vdt-ui-options-v2')||'null');if(o){if(Number(o.subSize)>0&&Number(o.subSize)<=15&&Number(o.subScaleX||82)<=82){o.subSize='19';o.subScaleX='90';o.subMarginV='14';}if(o.coverMode==='blur'&&(!o.coverRegion||o.coverRegion==='bottom'))o.coverMode='ocr_bbox';if(Number(o.coverSensitivity)>60)o.coverSensitivity='50';o._coreResetMigrated=true;}}if(!o){o=JSON.parse(localStorage.getItem('vdt-ui-options-v1')||'null');if(o){/* v1 used a 768px render scale vs 288px preview; convert saved values */if(Number(o.subSize)>24)o.subSize=String(Math.round(Number(o.subSize)/2.4));if(Number(o.subOutline)>2)o.subOutline='2';if(Number(o.subMarginV)>30)o.subMarginV=String(Math.round(Number(o.subMarginV)/2.67));if(o.coverOpacity==='85')o.coverOpacity='100';}}if(!o)return;if(!['none','blur','ocr_bbox'].includes(o.coverMode))o.coverMode='ocr_bbox';UI_OPTION_IDS.forEach(id=>{const e=document.getElementById(id);if(e&&id in o){if(e.type==='checkbox')e.checked=!!o[id];else e.value=o[id];e.dispatchEvent(new Event('input',{bubbles:true}));e.dispatchEvent(new Event('change',{bubbles:true}));}});if(Array.isArray(o._langs)&&o._langs.length)document.querySelectorAll('#langs input').forEach(i=>i.checked=o._langs.includes(i.value));}catch{}}
document.addEventListener('change',saveUiOptions);document.addEventListener('input',saveUiOptions);
$('#bg').addEventListener('input', () => { $('#bgOut').textContent = $('#bg').value + '%'; });
$('#musicEnabled').addEventListener('change', () => { $('#musicFields').hidden = !$('#musicEnabled').checked; });
$('#musicVolume').addEventListener('input', () => { $('#musicVolumeOut').textContent = $('#musicVolume').value + '%'; });
$('#musicFile').addEventListener('change', () => {
  const f = $('#musicFile').files[0]; window._musicId = null;
  $('#musicName').textContent = f ? `Đã chọn: ${f.name} (${fmtSize(f.size)}). Nhạc sẽ lặp tới hết video.` : 'Chưa chọn file nhạc. Nhạc sẽ lặp tới hết video.';
});
let selectedFiles=[]; const linkState=new Map();
const fmtSize=b=>b<1024?b+' B':b<1048576?(b/1024).toFixed(1)+' KB':b<1073741824?(b/1048576).toFixed(1)+' MB':(b/1073741824).toFixed(2)+' GB';
const fmtDur=d=>!isFinite(d)?'--:--':`${Math.floor(d/60)}:${String(Math.floor(d%60)).padStart(2,'0')}`;
function linkThumb(u){try{const x=new URL(u);let id='';if(x.hostname.includes('youtu.be'))id=x.pathname.slice(1);else if(x.hostname.includes('youtube'))id=x.searchParams.get('v')||x.pathname.split('/').pop();return id?`https://i.ytimg.com/vi/${encodeURIComponent(id)}/hqdefault.jpg`:'';}catch{return '';}}
function renderFiles(){
 const links=$('#links').value.split('\n').map(x=>x.trim()).filter(Boolean);
 const lc=links.map((u,i)=>{if(!linkState.has(u))linkState.set(u,true);const t=linkThumb(u);return `<article class="videocard ${linkState.get(u)?'':'off'}"><label class="vcheck"><input type="checkbox" data-linkcheck="${esc(u)}" ${linkState.get(u)?'checked':''}><span>Chọn</span></label>${t?`<img class="vthumb" src="${esc(t)}" alt="">`:'<div class="vthumb vplaceholder">▶</div>'}<div class="vmeta"><b title="${esc(u)}">${esc(u)}</b><small>Link video · thumbnail ${t?'YouTube':'chưa có'}</small></div><a class="ghost vpreview" href="${esc(u)}" target="_blank" rel="noopener">Xem</a></article>`;}).join('');
 const fc=selectedFiles.map((x,i)=>`<article class="videocard ${x.selected?'':'off'}"><label class="vcheck"><input type="checkbox" data-filecheck="${i}" ${x.selected?'checked':''}><span>Chọn</span></label>${x.thumb?`<img class="vthumb" src="${x.thumb}" alt="">`:'<div class="vthumb vplaceholder">▶</div>'}<div class="vmeta"><b title="${esc(x.file.name)}">${esc(x.file.name)}</b><small>${fmtSize(x.file.size)} · ${fmtDur(x.duration)}${x.width?` · ${x.width}×${x.height}`:''}</small></div><button type="button" class="ghost vpreview" data-previewfile="${i}">Xem</button><button type="button" data-rmfile="${i}" aria-label="Bỏ file">✕</button></article>`).join('');
 $('#fileNames').innerHTML=(links.length||selectedFiles.length)?`<div class="vtools"><span>${links.filter(u=>linkState.get(u)).length+selectedFiles.filter(x=>x.selected).length}/${links.length+selectedFiles.length} video đã chọn</span><button type="button" class="ghost" data-selectall="1">Chọn tất cả</button><button type="button" class="ghost" data-selectall="0">Bỏ chọn</button></div>`+lc+fc:'';
 updateCounts();
 if (typeof updatePreview === 'function') updatePreview();
}
function canvasIsBlack(c){try{const d=c.getContext('2d').getImageData(0,0,c.width,c.height).data;let sum=0,n=0;for(let i=0;i<d.length;i+=64){sum+=d[i]+d[i+1]+d[i+2];n++;}return !n||sum/(n*3)<8;}catch{return false;}}
async function backendPreview(x){
 if(x.previewId||x.previewPending)return x.previewInfo||null;
 x.previewPending=true;
 try{
  const form=new FormData();form.append('file',x.file);
  const r=await fetch('/api/local-preview',{method:'POST',body:form});
  const info=await r.json().catch(()=>({}));
  if(!r.ok)throw new Error(info.detail||'Không tạo được bản xem trước.');
  x.previewId=info.id;x.previewInfo=info;
  if(info.thumb_url)x.thumb=info.thumb_url;
  if(info.duration)x.duration=info.duration;
  if(info.width){x.width=info.width;x.height=info.height;}
  renderFiles();
  return info;
 }catch(e){x.previewError=e.message;return null;}
 finally{x.previewPending=false;}
}
async function waitProxy(x,onStatus){
 let info=x.previewInfo||await backendPreview(x);
 while(info&&!info.video_url&&info.status!=='error'){
  if(onStatus)onStatus('Codec video không phát trực tiếp được, đang tạo bản xem trước H.264…');
  await new Promise(r=>setTimeout(r,1500));
  const r=await fetch('/api/local-preview/'+info.id);
  info=await r.json().catch(()=>null);
  x.previewInfo=info;
  if(info&&info.thumb_url&&x.thumb!==info.thumb_url){x.thumb=info.thumb_url;renderFiles();}
 }
 if(info&&info.status==='error')throw new Error(info.error||'Không tạo được bản xem trước.');
 return info;
}
async function probeFile(x){
 const v=document.createElement('video');v.muted=true;v.playsInline=true;v.preload='metadata';v.src=x.url;
 await new Promise(r=>{v.onloadedmetadata=r;v.onerror=r;setTimeout(r,4000);});
 x.duration=v.duration;x.width=v.videoWidth;x.height=v.videoHeight;
 let black=!v.videoWidth;
 if(v.videoWidth){
  for(const frac of [0.1,0.25,0.5]){
   try{
    v.currentTime=Math.min(Math.max(0.1,(v.duration||2)*frac),(v.duration||2)-0.05);
    await new Promise(r=>{v.onseeked=r;v.onerror=r;setTimeout(r,3000);});
    const c=document.createElement('canvas');c.width=320;c.height=Math.max(90,Math.round(320*(v.videoHeight||9)/(v.videoWidth||16)));
    c.getContext('2d').drawImage(v,0,0,c.width,c.height);
    if(!canvasIsBlack(c)){x.thumb=c.toDataURL('image/jpeg',.72);black=false;break;}
    black=true;
   }catch{black=true;}
  }
 }
 renderFiles();
 // HEVC & friends: metadata/audio load but picture stays black in WebView2.
 // Ask the backend (FFmpeg) for a real thumbnail + H.264 proxy instead.
 if(black){x.needsProxy=true;backendPreview(x);}
}
function addFiles(list){[...list].filter(f=>f.type.startsWith('video/')||/\.(mp4|mov|mkv|webm|avi)$/i.test(f.name)).forEach(f=>{if(!selectedFiles.some(x=>x.file.name===f.name&&x.file.size===f.size)){const x={file:f,selected:true,url:URL.createObjectURL(f),thumb:'',duration:NaN,width:0,height:0};selectedFiles.push(x);probeFile(x);}});renderFiles();}
$('#files').addEventListener('change',()=>{addFiles($('#files').files);$('#files').value='';});
document.addEventListener('click',e=>{
 const rm=e.target.closest('[data-rmfile]');if(rm){const x=selectedFiles.splice(Number(rm.dataset.rmfile),1)[0];
  if(x){if(previewingFile===x){const d=$('#videoPreview');stopVideoPreview();if(d&&d.open)d.close();}
   URL.revokeObjectURL(x.url);}renderFiles();return;}
 const all=e.target.closest('[data-selectall]');if(all){const v=all.dataset.selectall==='1';selectedFiles.forEach(x=>x.selected=v);linkState.forEach((_,k)=>linkState.set(k,v));renderFiles();return;}
 const pv=e.target.closest('[data-previewfile]');if(pv){const x=selectedFiles[Number(pv.dataset.previewfile)];if(x)openVideoPreview(x);}
});
document.addEventListener('change',e=>{
 const fc=e.target.closest('[data-filecheck]');if(fc){selectedFiles[Number(fc.dataset.filecheck)].selected=fc.checked;renderFiles();}
 const lc=e.target.closest('[data-linkcheck]');if(lc){linkState.set(lc.dataset.linkcheck,lc.checked);renderFiles();}
});

let previewingFile=null;
function stopVideoPreview(){
 const d=$('#videoPreview');if(!d)return;
 const v=d.querySelector('#vpVideo');
 if(v){try{v.pause();}catch{} v.onloadedmetadata=null;v.onerror=null;
  v.removeAttribute('src');v.removeAttribute('poster');v.load();}
 previewingFile=null;
}
function ensureVideoPreviewDialog(){
 let d=$('#videoPreview');
 if(d)return d;
 d=document.createElement('dialog');d.id='videoPreview';d.className='video-preview-dialog';
 d.innerHTML='<div class="vp-head"><b id="vpTitle"></b><button type="button" class="ghost" id="vpClose">Đóng</button></div>'
  +'<video id="vpVideo" controls playsinline preload="metadata"></video>'
  +'<p id="vpStatus" class="small muted" role="status"></p>';
 document.body.append(d);
 const stop=stopVideoPreview;
 d.querySelector('#vpClose').addEventListener('click',()=>d.close());
 d.addEventListener('close',stop);
 d.addEventListener('cancel',stop);
 d.addEventListener('click',e=>{if(e.target===d)d.close();});
 return d;
}
async function openVideoPreview(x){
 previewingFile=x;
 const d=ensureVideoPreviewDialog(),v=d.querySelector('#vpVideo'),st=d.querySelector('#vpStatus');
 d.querySelector('#vpTitle').textContent=x.file.name;
 st.textContent='';
 if(!d.open)d.showModal();
 const play=src=>{v.src=src;v.load();v.play().catch(()=>{});};
 if(x.needsProxy||x.previewId){
  st.textContent='Đang chuẩn bị bản xem trước…';
  try{const info=await waitProxy(x,m=>{st.textContent=m;});st.textContent='';play(info.video_url);}
  catch(e){st.textContent=e.message;}
  return;
 }
 let fellBack=false;
 v.onerror=async()=>{
  if(fellBack)return;fellBack=true;x.needsProxy=true;
  st.textContent='Trình phát không hỗ trợ codec này, đang tạo bản xem trước H.264…';
  try{const info=await waitProxy(x,m=>{st.textContent=m;});st.textContent='';play(info.video_url);}
  catch(e){st.textContent=e.message;}
 };
 v.onloadedmetadata=()=>{
  if(!v.videoWidth&&v.onerror)v.onerror();
 };
 play(x.url);
}

window.addEventListener('pagehide',stopVideoPreview);
document.addEventListener('visibilitychange',()=>{if(document.hidden)stopVideoPreview();});
const dz=$('#dropzone');
['dragenter','dragover'].forEach(ev=>dz.addEventListener(ev,e=>{e.preventDefault();dz.classList.add('drag');}));
['dragleave','drop'].forEach(ev=>dz.addEventListener(ev,e=>{e.preventDefault();dz.classList.remove('drag');}));
dz.addEventListener('drop',e=>addFiles(e.dataTransfer.files));
function chosenLinks(){return $('#links').value.split('\n').map(s=>s.trim()).filter(Boolean).filter(u=>linkState.get(u)!==false);}
function updateCounts(){const all=$('#links').value.split('\n').map(s=>s.trim()).filter(Boolean).length,n=chosenLinks().length;
 $('#linkCount').textContent=all?`Đã chọn ${n}/${all} link.`:'Chưa có link nào.';
 const langs=document.querySelectorAll('#langs input:checked').length,src=n+selectedFiles.filter(x=>x.selected).length;
 const el=$('#taskSummary');if(el)el.textContent=src&&langs?`Sẽ tạo ${src*langs} tác vụ (${src} video × ${langs} ngôn ngữ).`:'';}
$('#links').addEventListener('input',renderFiles);
document.addEventListener('change',e=>{if(e.target.closest('#langs'))updateCounts();});

$('#go').addEventListener('click', async () => {
  const btn = $('#go'), msg = $('#msg');
  const urls = chosenLinks();
  const files = selectedFiles.filter(x=>x.selected).map(x=>x.file);
  msg.className = 'small'; msg.textContent = '';
  fieldError('#linkError','');fieldError('#langError','');fieldError('#musicError',''); if (!urls.length && !files.length) { fieldError('#linkError','Hãy dán ít nhất một link hoặc chọn file video.'); $('#links').focus(); toast('Chưa có video nguồn.',true); return; }
  if (!options().langs.length) { fieldError('#langError','Hãy chọn ít nhất một ngôn ngữ đầu ra.'); toast('Chưa chọn ngôn ngữ đầu ra.',true); return; }
  if (!$('#dub').checked && !$('#subs').checked) { msg.className='small bad'; msg.textContent='Hãy bật ít nhất một trong hai: Lồng tiếng AI hoặc Gắn phụ đề.'; return; }
  if ($('#musicEnabled').checked && !$('#musicFile').files.length && !window._musicId) {
    fieldError('#musicError','Đã bật nhạc nền nhưng chưa chọn file nhạc.'); toast('Chưa chọn file nhạc nền.',true); return;
  }
  btn.disabled = true;
  try {
    if ($('#musicEnabled').checked && $('#musicFile').files.length) {
      const mfd = new FormData(); mfd.append('file', $('#musicFile').files[0]);
      const mr = await api('/api/music', { method: 'POST', body: mfd });
      window._musicId = mr.music_id;
      $('#musicName').textContent = `Đã tải nhạc: ${mr.name} (${fmtSize(mr.size)}).`;
    }
    const snapshot = structuredClone(options()); snapshot.batch_id = [...crypto.getRandomValues(new Uint8Array(8))].map(b=>b.toString(16).padStart(2,'0')).join('');
    let n = 0;
    if (urls.length) n += (await api('/api/jobs', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ urls, options: structuredClone(snapshot) }) })).ids.length;
    if (files.length) {
      const fd = new FormData(); files.forEach(f => fd.append('files', f)); fd.append('options', JSON.stringify(structuredClone(snapshot)));
      n += (await api('/api/upload', { method: 'POST', body: fd })).ids.length;
    }
    $('#links').value = ''; linkState.clear(); selectedFiles.forEach(x=>URL.revokeObjectURL(x.url)); selectedFiles=[]; renderFiles();
    msg.className = 'small ok'; msg.textContent = `Đã thêm ${n} video vào hàng đợi.`; toast(`Đã thêm ${n} video vào hàng đợi.`);
    poll(); setView('render');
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
    if (['pause','resume','cancel'].includes(b.dataset.act)) await api(`/api/jobs/${b.dataset.id}/${b.dataset.act}`, { method: 'POST' });
    if (b.dataset.act === 'del') { if (!confirm('Xóa video này khỏi hàng đợi? Các file đã xuất trong thư mục video của bạn vẫn được giữ.')) return; await api(`/api/jobs/${b.dataset.id}`, { method: 'DELETE' }); }
    poll();
  } catch (err) { alert(err.message); }
});
document.addEventListener('toggle', e => {
  if (e.target.matches('details[data-id]')) e.target.open ? open.add(e.target.dataset.id) : open.delete(e.target.dataset.id);
}, true);

function track(j) {
  j={...j,steps:(j.steps&&j.steps.length===5)?j.steps:['download','transcribe','translate','dub','render']};
  const idx = j.steps.indexOf(j.step);
  const cls = k => j.status === 'done' ? 'done'
    : j.status === 'error' ? (idx >= 0 ? (k < idx ? 'done' : k === idx ? 'fail' : '') : '')
    : j.status === 'running' ? (k < idx ? 'done' : k === idx ? 'now' : '') : '';
  return `<div class="track">${j.steps.map((s,k)=>`<div class="${cls(k)}"><i style="width:${j.status==='done'||k<idx?100:k===idx?(j.stage_progress||0):0}%"></i></div>`).join('')}</div><div class="labels">${j.steps.map((s,k)=>`<span class="${cls(k)}">${STEP[s]}<b>${j.status==='done'||k<idx?'100%':k===idx?Math.round(j.stage_progress||0)+'%':'0%'}</b></span>`).join('')}</div>`;
}

function fmtEta(sec){sec=Math.max(0,Math.round(sec));return sec<60?sec+' giây':Math.floor(sec/60)+' phút '+(sec%60)+' giây';}
function logClass(line){
  // Fallback thành công là cảnh báo vàng, không phải lỗi đỏ (dù câu chữ nhắc Edge/gTTS).
  if(/đã chuyển sang gTTS|đã tạo giọng bằng gTTS/i.test(line))return 'warn';
  if(/^(?:\[[^\]]+\]\s*)?lỗi:|thất bại|không tạo được|dự phòng cũng lỗi/i.test(line))return 'err';
  if(/cảnh báo|dự phòng|tự xuất lại|đóng kết nối.*thử|chờ .* rồi thử lại/i.test(line))return 'warn';
  if(/hoàn thành|đã lưu|đã dùng/i.test(line))return 'ok';
  return 'info';
}
function isTechnicalLog(line){
  const text=String(line||'');
  return /Lệnh FFmpeg|filter_complex|\[0:v\]|\[vsrc\]|\[cmainocr\]|geq=|overlay=|boxblur=|STARTPTS|scale=[^ ]+flags=/i.test(text)||text.length>360;
}
function splitLogs(log){
  const normal=[],technical=[];
  (log||[]).forEach(line=>(isTechnicalLog(line)?technical:normal).push(line));
  return {normal,technical};
}
function logLinesHtml(lines){return lines.map(line=>`<span class="logline ${logClass(line)}">${esc(line)}</span>`).join('');}
function fmtClock(sec){if(sec==null||!isFinite(sec))return '—';sec=Math.max(0,Math.round(sec));const h=Math.floor(sec/3600),m=Math.floor(sec%3600/60),x=sec%60;return h?`${h}:${String(m).padStart(2,'0')}:${String(x).padStart(2,'0')}`:`${m}:${String(x).padStart(2,'0')}`;}
function elapsed(j){if(!j.started_at)return null;return ((j.finished_at||Date.now()/1000)-j.started_at);}
function jobMeta(j){const m=j.meta||{},o=j.options||{};const bits=[];
 if(m.encoder)bits.push(`Encoder <b>${esc(m.encoder)}</b>${m.fps?` · ${esc(m.fps)} fps`:''}${m.speed?` · ${esc(m.speed)}`:''}${m.frame!=null?` · khung ${esc(m.frame)}`:''}`);
 if(m.voice)bits.push(`Giọng <b>${esc(m.voice)}</b>`);
 bits.push(`Khung <b>${esc(m.aspect||((o.aspect_ratio||'original')+' · '+(o.aspect_mode||'fit')))}</b>`);
 if(m.output_name)bits.push(`Đầu ra <b title="${esc(m.output||'')}">${esc(m.output_name)}</b>`);
 return bits.length?`<div class="jobmeta">${bits.map(x=>`<span>${x}</span>`).join('')}</div>`:'';}
function card(j) {
  const status = j.paused&&j.status==='running'?'Đang tạm dừng':{ queued: 'Đang chờ', running: 'Đang xử lý', done: 'Hoàn thành', error: 'Lỗi', cancelled:'Đã hủy' }[j.status]||j.status;
  const outs = (j.outputs||[]).map(o => `<span class="o">${esc(langNames[o.lang] || o.lang)}
      <span class="muted small">${(o.size / 1048576).toFixed(1)} MB</span>
      <button class="ghost" data-act="open" data-id="${j.id}" data-name="${esc(o.name)}">Mở video</button>
      <button class="ghost" data-act="reveal" data-id="${j.id}" data-name="${esc(o.name)}">Hiện trong thư mục</button></span>`).join('');
  const thumb = j.url&&linkThumb(j.url)?linkThumb(j.url):`/api/jobs/${j.id}/thumbnail`;
  const active=['queued','running'].includes(j.status);
  return `<article class="job">
    <div class="jobhead"><img class="jobthumb" src="${esc(thumb)}" alt="" loading="lazy" onerror="this.classList.add('noimg');this.removeAttribute('src')">
    <div class="jobmain"><div class="top"><div class="jobtitlewrap"><div class="title">${esc(j.title)}</div>
      <div class="jobstatus"><span class="badge st-${j.paused?'paused':j.status}">${status}</span> <span class="progressnum">${Math.round(j.progress||0)}%</span>
      <span class="small muted">Đã chạy ${fmtClock(elapsed(j))}${j.status==='running'&&j.eta_seconds!=null?` · còn khoảng ${fmtEta(j.eta_seconds)}`:''}${j.status==='running'&&j.step?` · ${STEP[j.step]||j.step} ${Math.round(j.stage_progress||0)}%${j.detail?` · ${esc(j.detail.current??'')}/${esc(j.detail.total??'')} ${esc(j.detail.label||'')}`:''}`:''}</span></div></div>
      <div class="acts">
        ${active?`<button class="ghost" data-act="${j.paused?'resume':'pause'}" data-id="${j.id}">${j.paused?'Tiếp tục':'Tạm dừng'}</button><button class="ghost danger" data-act="cancel" data-id="${j.id}">Hủy</button>`:''}
        ${['error','done','cancelled'].includes(j.status)?`<button class="ghost" data-act="retry" data-id="${j.id}">${j.status==='done'?'Chạy lại':'Thử lại'}</button>`:''}
        ${j.status!=='running'?`<button class="ghost danger" data-act="del" data-id="${j.id}">Xóa</button>`:''}
      </div></div>
    ${track(j)}<div class="pbar"><div class="pfill ${j.status}" style="width:${j.progress||0}%"></div></div>
    ${jobMeta(j)}
    ${j.error ? `<p class="small bad">${esc(j.error)}</p>` : ''}
    ${outs ? `<div class="outs">${outs}</div>` : ''}
    ${(()=>{const logs=splitLogs(j.log);return `<details class="joblog" data-id="${j.id}"${open.has(j.id) ? ' open' : ''}><summary>Nhật ký <span class="muted">· ${logs.normal.length} dòng</span></summary><pre class="logpanel">${logLinesHtml(logs.normal)||'<span class="logline">Chưa có nhật ký.</span>'}</pre>${logs.technical.length?`<details class="techdetails" data-id="${j.id}:tech"${open.has(j.id+':tech')?' open':''}><summary>Chi tiết kỹ thuật · lệnh FFmpeg</summary><pre class="logpanel techlog">${logLinesHtml(logs.technical)}</pre></details>`:''}</details>`;})()}
    </div></div>
  </article>`;
}
async function poll() {
  let jobs;
  try { jobs = await api('/api/jobs'); lastJobs=jobs; } catch { return; }
  const key = JSON.stringify(jobs)+(jobs.some(j=>j.status==='running')?Math.floor(Date.now()/1000):'');
  if (key === lastKey) return;
  lastKey = key;
  const c = s => jobs.filter(j => j.status === s).length;
  $('#summary').textContent = jobs.length
    ? `${c('done')} hoàn thành, ${c('running') + c('queued')} đang chờ hoặc chạy, ${c('error')} lỗi`
    : '';
  const keepScroll = document.activeElement && document.activeElement.closest('pre');
  if (keepScroll) { lastKey = ''; return; }  // do not consume the update
  $('#queuePills').innerHTML=`<span class="pill">Tổng ${jobs.length}</span><span class="pill">Đang chạy ${c('running')}</span><span class="pill">Đang chờ ${c('queued')}</span><span class="pill">Xong ${c('done')}</span>${c('error')?`<span class="pill bad">Lỗi ${c('error')}</span>`:''}`;
  const run=jobs.find(j=>j.status==='running');
  $('#topupBody').innerHTML=`<div class="dash"><span>Chờ<b>${c('queued')}</b></span><span>Đang chạy<b>${c('running')}</b></span><span>Xong<b>${c('done')}</b></span><span>Lỗi<b>${c('error')}</b></span></div>`+
   (run?`<p class="topup-title" title="${esc(run.title)}">${esc(run.title)}</p><div class="pbar big"><div class="pfill" style="width:${run.progress||0}%"></div></div><p class="small topup-status"><b>${STEP[run.step]||'Đang xử lý'} ${Math.round(run.stage_progress||0)}%</b> · Tổng <b>${Math.round(run.progress||0)}%</b>${run.detail?` · ${esc(run.detail.current??'')}/${esc(run.detail.total??'')} ${esc(run.detail.label||'')}`:''}<br>Đã chạy ${fmtClock(elapsed(run))}${run.eta_seconds!=null?` · còn khoảng ${fmtEta(run.eta_seconds)}`:''}</p>${jobMeta(run)}`:`<p class="small muted topup-empty">Chưa có tác vụ đang chạy.</p><p class="small muted">${esc($('#taskSummary').textContent||'')} ${esc($('#providerLine').textContent||'')}</p>`);
  const activity=(run?splitLogs(run.log).normal.slice(-3):jobs.flatMap(j=>splitLogs(j.log).normal.slice(-1)).slice(-3));
  const logs=[...new Set(activity)].map(x=>esc(x));
  $('#activityLog').innerHTML=logs.length?logs.join('<br>'):'Chưa có hoạt động.';
  const shown = queueFilter==='all' ? jobs : jobs.filter(j=>j.status===queueFilter);
  $('#jobs').innerHTML = shown.length ? shown.map(card).join('') : jobs.length ? '<div class="empty"><strong>Không có mục nào ở bộ lọc này</strong></div>' : '<div class="empty"><strong>Hàng đợi đang trống</strong><p>Dán link hoặc chọn file, chọn ngôn ngữ rồi thêm vào hàng đợi.</p></div>'; document.querySelectorAll('.logpanel').forEach(el=>el.scrollTop=el.scrollHeight);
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
  $('#wm').value = s.whisper_model || 'large-v3-turbo'; syncAsrRecommend(); $('#cookieSource').value = s.cookie_source || 'none';
  $('#cookieProfile').innerHTML = (s.coccoc_profiles || [{id:'Default',name:'Default'}]).map(p => `<option value="${esc(p.id)}">${esc(p.name)} (${esc(p.id)})${p.has_cookie_db ? '' : ' — chưa thấy cookie DB'}</option>`).join('');
  $('#cookieProfile').value = s.cookie_profile || 'Default';
  if (!$('#cookieProfile').value) $('#cookieProfile').innerHTML += '<option value="Default">Default</option>', $('#cookieProfile').value = 'Default';
  syncCookieProfile();
  $('#cookieMsg').textContent = s.has_cookie_file ? 'Đã có cookies.txt trên máy.' : ''; $('#cm').value = s.claude_model; $('#outDir').value = s.output_dir;
  $('#ver').textContent = `Phiên bản ${s.version}. Dữ liệu và nhật ký: ${s.data_dir}`;
  $('#testMsg').textContent = ''; $('#setMsg').textContent = '';
  $('#pick').hidden = !desktopApi(); syncProvider();
  if (!$('#settings').open) $('#settings').showModal();
}
$('#provider').addEventListener('change', syncProvider);
function syncAsrRecommend() { $('#asrRecommend').hidden = $('#wm').value === 'large-v3-turbo'; }
$('#wm').addEventListener('change', syncAsrRecommend);
$('#useTurbo').addEventListener('click', () => { $('#wm').value = 'large-v3-turbo'; syncAsrRecommend(); });
$('#openSettings').addEventListener('click', openSettings);
$('#closeSet').addEventListener('click', () => $('#settings').close());
$('#closeSetX').addEventListener('click', () => $('#settings').close());
$('#providerCards').innerHTML=Object.entries(PROVIDER_NAMES).map(([k,v])=>`<button type="button" data-providercard="${k}"><strong>${v}</strong></button>`).join('');
document.addEventListener('click',e=>{const b=e.target.closest('[data-providercard]');if(b){$('#provider').value=b.dataset.providercard;syncProvider();}});
const _sync=syncProvider; syncProvider=function(){_sync();document.querySelectorAll('[data-providercard]').forEach(b=>b.classList.toggle('sel',b.dataset.providercard===$('#provider').value));};
document.querySelectorAll('dialog input[type=password]').forEach(inp=>{const b=document.createElement('button');b.type='button';b.className='ghost showkey';b.textContent='Hiện';b.addEventListener('click',()=>{inp.type=inp.type==='password'?'text':'password';b.textContent=inp.type==='password'?'Hiện':'Ẩn';});inp.after(b);});
$('#pick').addEventListener('click', async () => { const d = await desktopApi().choose_folder(); if (d) $('#outDir').value = d; });
$('#openOut').addEventListener('click', () => api('/api/open', post({ target: 'output' })).catch(e => alert(e.message)));
$('#openData').addEventListener('click', () => api('/api/open', post({ target: 'data' })).catch(e => alert(e.message)));
async function saveSettings() {
  const body = { provider: $('#provider').value || 'anthropic', whisper_model: $('#wm').value || 'large-v3-turbo',
    claude_model: $('#cm').value, custom_base_url: $('#customBaseUrl').value.trim(),
    output_dir: $('#outDir').value, cookie_source: $('#cookieSource').value || 'none', cookie_profile: $('#cookieProfile').value || 'Default' };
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

function syncCookieProfile() { const v = $('#cookieSource').value; $('#cookieProfileWrap').hidden = v !== 'coccoc'; $('#cookieFileWrap').hidden = v !== 'file'; $('#testCookies').hidden = v === 'none'; }
$('#cookieSource').addEventListener('change', syncCookieProfile);
$('#testCookies').addEventListener('click', async () => {
  const m = $('#cookieMsg'); m.className = 'small muted'; m.textContent = 'Đang kiểm tra nguồn cookie...';
  try {
    const r = await api('/api/cookies/test', post({ source: $('#cookieSource').value, profile: $('#cookieProfile').value }));
    m.className = 'small ' + (r.ok ? 'ok' : 'bad');
    m.textContent = `[${r.category}] ${r.message} (Douyin: ${r.douyin_cookies}, hết hạn: ${r.expired_douyin_cookies})`;
  } catch (e) { m.className = 'small bad'; m.textContent = e.message; }
});
$('#uploadCookies').addEventListener('click', async () => {
  const f = $('#cookieFile').files[0], m = $('#cookieMsg');
  if (!f) { m.className = 'small bad'; m.textContent = 'Hãy chọn file cookies.txt trước.'; return; }
  const fd = new FormData(); fd.append('file', f);
  try { await api('/api/cookies', { method: 'POST', body: fd }); $('#cookieSource').value = 'file'; syncCookieProfile();
    m.className = 'small ok'; m.textContent = 'Đã nhập cookies.txt. Bấm Thử lại ở job bị lỗi.'; }
  catch (e) { m.className = 'small bad'; m.textContent = e.message; }
});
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
const fmtPct = v => String(Math.round(Number(v) * 10) / 10).replace(/\.0$/, '');
function effectiveCoverRect(o) {
  if (o.cover_region === 'bottom') return {x:0, y:82, w:100, h:18};
  if (o.cover_region === 'top') return {x:0, y:0, w:100, h:15};
  const x = Math.max(0, Math.min(96, o.cover_x || 0));
  const y = Math.max(0, Math.min(96, o.cover_y || 0));
  return {x, y, w:Math.max(4, Math.min(100 - x, o.cover_width || 100)),
          h:Math.max(4, Math.min(100 - y, o.cover_height || 18))};
}
function syncCoverSections(mode = $('#coverMode').value) {
  document.querySelectorAll('[data-cover-section]').forEach(section => {
    section.hidden = section.dataset.coverSection !== mode;
  });
  document.querySelectorAll('[data-cover]').forEach(button => {
    const selected = button.dataset.cover === mode;
    button.classList.toggle('sel', selected);
    button.setAttribute('aria-pressed', String(selected));
  });
  const editing = mode === 'blur' && document.querySelector('.tab[data-tab="cover"]')?.classList.contains('active');
  $('#coverPreview')?.classList.toggle('editable', Boolean(editing));
}
function setCoverRect(rect) {
  const x = Math.max(0, Math.min(96, rect.x)), y = Math.max(0, Math.min(96, rect.y));
  $('#coverRegion').value = 'custom';
  $('#coverX').value = x; $('#coverY').value = y;
  $('#coverWidth').value = Math.max(4, Math.min(100 - x, rect.w));
  $('#coverHeight').value = Math.max(4, Math.min(100 - y, rect.h));
  updatePreview();
}
function initCoverDrag() {
  const cov = $('#coverPreview'), scene = $('#aspectScene');
  if (!cov || !scene || cov.dataset.dragReady) return;
  cov.dataset.dragReady = '1';
  let drag = null;
  cov.addEventListener('pointerdown', event => {
    if ($('#coverMode').value !== 'blur') return;
    event.preventDefault(); cov.focus();
    const start = effectiveCoverRect(options());
    drag = {handle:event.target.dataset?.coverHandle || 'move', start,
            px:event.clientX, py:event.clientY, rect:scene.getBoundingClientRect()};
    cov.setPointerCapture?.(event.pointerId);
    cov.classList.add('dragging');
  });
  cov.addEventListener('pointermove', event => {
    if (!drag) return;
    const dx = (event.clientX - drag.px) / Math.max(1, drag.rect.width) * 100;
    const dy = (event.clientY - drag.py) / Math.max(1, drag.rect.height) * 100;
    const r = {...drag.start}, hnd = drag.handle;
    if (hnd === 'move') { r.x += dx; r.y += dy; }
    if (hnd.includes('e')) r.w += dx;
    if (hnd.includes('s')) r.h += dy;
    if (hnd.includes('w')) { r.x += dx; r.w -= dx; }
    if (hnd.includes('n')) { r.y += dy; r.h -= dy; }
    if (r.w < 4) { if (hnd.includes('w')) r.x -= 4 - r.w; r.w = 4; }
    if (r.h < 4) { if (hnd.includes('n')) r.y -= 4 - r.h; r.h = 4; }
    r.x = Math.max(0, Math.min(100 - r.w, r.x));
    r.y = Math.max(0, Math.min(100 - r.h, r.y));
    setCoverRect(r);
  });
  const stop = () => { drag = null; cov.classList.remove('dragging'); };
  cov.addEventListener('pointerup', stop); cov.addEventListener('pointercancel', stop);
  cov.addEventListener('keydown', event => {
    if (!event.key.startsWith('Arrow')) return;
    event.preventDefault();
    const step = event.altKey ? 0.5 : 1, r = effectiveCoverRect(options());
    if (event.shiftKey) {
      if (event.key === 'ArrowLeft') r.w -= step;
      if (event.key === 'ArrowRight') r.w += step;
      if (event.key === 'ArrowUp') r.h -= step;
      if (event.key === 'ArrowDown') r.h += step;
    } else {
      if (event.key === 'ArrowLeft') r.x -= step;
      if (event.key === 'ArrowRight') r.x += step;
      if (event.key === 'ArrowUp') r.y -= step;
      if (event.key === 'ArrowDown') r.y += step;
    }
    setCoverRect(r);
  });
  $('#coverRegion').addEventListener('change', () => {
    const region = $('#coverRegion').value;
    if (region === 'bottom') Object.assign($('#coverX'), {value:0});
    if (region !== 'custom') {
      const r = effectiveCoverRect({...options(), cover_region:region});
      $('#coverX').value = r.x; $('#coverY').value = r.y;
      $('#coverWidth').value = r.w; $('#coverHeight').value = r.h;
    }
    updatePreview();
  });
  ['coverX','coverY','coverWidth','coverHeight'].forEach(id =>
    $('#'+id).addEventListener('input', () => { $('#coverRegion').value = 'custom'; }));
}
function updatePreview() {
  const pairs = [['subSize','subSizeOut',''],['subOutline','subOutlineOut',''],['subMarginV','subMarginVOut',''],
    ['subWeight','subWeightOut',''],['subShadow','subShadowOut',''],
    ['subLetterSpacing','subLetterSpacingOut',''],['subLineSpacing','subLineSpacingOut',''],['subScaleX','subScaleXOut','%'],
    ['subBoxOpacity','subBoxOpacityOut','%'],['coverX','coverXOut','%'],['coverY','coverYOut','%'],['coverWidth','coverWidthOut','%'],['coverHeight','coverHeightOut','%'],
    ['coverOpacity','coverOpacityOut','%'],['coverBlur','coverBlurOut',''],
    ['coverStrength','coverStrengthOut','%'],['coverSensitivity','coverSensitivityOut','%'],['coverPadding','coverPaddingOut','%'],
    ['aspectOffsetX','aspectOffsetXOut',''],['aspectOffsetY','aspectOffsetYOut','']];
  pairs.forEach(([i,o,s]) => { $('#'+o).textContent = $('#'+i).value + s; });
  const txt = $('#subPreviewText'), o = options();
  txt.style.fontFamily = o.sub_font; txt.style.maxWidth='88%'; txt.style.overflowWrap='break-word'; txt.style.textAlign='center'; txt.style.boxSizing='border-box';
  txt.style.color = o.sub_color; txt.style.fontWeight = String(o.sub_weight);
  txt.style.fontStyle = o.sub_italic ? 'italic' : 'normal';
  txt.style.textDecoration = o.sub_underline ? 'underline' : 'none';
  txt.style.letterSpacing = (o.sub_letter_spacing * 0.6) + 'px';
  txt.style.lineHeight = String(o.sub_line_spacing);
  // Viền dày nhiều hướng mô phỏng BorderStyle=1 của ASS: nền đen bo tròn ôm sát glyph.
  const outlinePx = o.sub_outline ? Math.max(2, o.sub_outline * 1.15) : 0;
  const outlineShadows = outlinePx ? [[-1,0],[1,0],[0,-1],[0,1],[-1,-1],[1,-1],[-1,1],[1,1]]
    .map(([x,y]) => `${x*outlinePx}px ${y*outlinePx}px 0 ${o.sub_outline_color}`).join(',') : '';
  const dropShadow = o.sub_shadow ? `${o.sub_shadow}px ${o.sub_shadow}px ${o.sub_shadow + 1}px ${o.sub_shadow_color}` : '';
  txt.style.textShadow = [outlineShadows, dropShadow].filter(Boolean).join(',') || 'none';
  txt.style.webkitTextStroke = outlinePx ? `${outlinePx}px ${o.sub_outline_color}` : '0';
  txt.style.paintOrder = 'stroke fill';
  txt.style.background = o.sub_box ? `rgba(0,0,0,${o.sub_box_opacity})` : 'transparent';
  txt.style.padding = o.sub_box ? '.08em .3em' : '.04em .18em';
  txt.style.borderRadius = '.38em';
  txt.style.transform = `translateX(-50%) scaleX(${o.sub_scale_x / 100})`;
  txt.style.transformOrigin = o.sub_position === 'top' ? 'center top' : 'center bottom';
  const box = $('#subPreview');
  if (txt.parentElement !== box) box.append(txt); // burned subtitle uses final canvas, not cropped source scene
  box.style.alignItems = o.sub_position === 'top' ? 'flex-start' : 'flex-end';
  txt.style.margin = '0';
  const cov = $('#coverPreview');
  const rect = effectiveCoverRect(o);
  // OCR must never preview as a full-width band: only its text boxes show.
  cov.style.display = o.cover_mode === 'blur' ? 'block' : 'none';
  cov.style.left = rect.x + '%'; cov.style.top = rect.y + '%';
  cov.style.width = rect.w + '%'; cov.style.height = rect.h + '%';
  cov.style.opacity = String(Math.max(.15, o.cover_opacity));
  cov.style.backdropFilter = o.cover_mode === 'blur' ? `blur(${Math.min(o.cover_blur, 24)}px)` : 'none';
  const coordText = `X ${fmtPct(rect.x)}% · Y ${fmtPct(rect.y)}% · Rộng ${fmtPct(rect.w)}% · Cao ${fmtPct(rect.h)}%`;
  $('#coverCoords').textContent = coordText;
  cov.setAttribute('aria-valuetext', coordText);
  syncCoverSections(o.cover_mode);
  const previewItem = selectedFiles.find(x => x.selected);
  const previewKey = previewItem ? previewItem.file.name + ':' + previewItem.file.size : '';
  if (window._ocrPreviewSensitivity !== undefined &&
      (window._ocrPreviewSensitivity !== o.cover_sensitivity || window._ocrPreviewFile !== previewKey)) {
    window._ocrPreviewSensitivity = undefined; window._ocrPreviewFile = undefined;
    renderOcrBoxes(OCR_SAMPLE_BOXES, false);
    const msg = $('#ocrPreviewMsg'); if (msg) msg.textContent = 'File hoặc độ nhạy đã đổi; bấm dò lại để xem khung OCR thật.';
  }
  $('#ocrBoxes').hidden=o.cover_mode!=='ocr_bbox';
  const names={none:'không che',blur:'làm mờ vùng thủ công',ocr_bbox:'OCR cao cấp tự dò chữ'};
  const ratios={'9:16':9/16,'16:9':16/9,'1:1':1,'4:5':4/5};
  const modes={fit:'Vừa khung',fill:'Lấp đầy/cắt',blur_pad:'Nền mờ'};
  const sr=(previewItem?.width && previewItem?.height) ? previewItem.width/previewItem.height : 16/9, tr=o.aspect_ratio==='original' ? sr : (ratios[o.aspect_ratio]||sr);
  box.style.aspectRatio=String(tr); box.style.width=`min(100%, calc(44vh * ${tr}))`; box.style.marginInline='auto';
  const previewW=box.clientWidth||384, previewH=box.clientHeight||previewW/tr;
  txt.style.fontSize=(o.sub_size*Math.sqrt(previewW*previewH)/288)+'px';
  const safeMargin=o.sub_margin_v*previewH/288;
  txt.style.top=o.sub_position==='top'?safeMargin+'px':'auto';
  txt.style.bottom=o.sub_position==='top'?'auto':safeMargin+'px';
  const scene=$('#aspectScene'), bg=$('#aspectBg');
  let sw,sh;
  if(o.aspect_ratio==='original'||o.aspect_mode==='fill'){ if(sr>tr){sh=100;sw=100*sr/tr;}else{sw=100;sh=100*tr/sr;} }
  else { if(sr>tr){sw=100;sh=100*tr/sr;}else{sh=100;sw=100*sr/tr;} }
  scene.style.width=sw+'%'; scene.style.height=sh+'%';
  scene.style.left=((100-sw)*(0.5+o.aspect_offset_x/100))+'%';
  scene.style.top=((100-sh)*(0.5+o.aspect_offset_y/100))+'%';
  bg.hidden=o.aspect_mode!=='blur_pad'||o.aspect_ratio==='original';
  const bars=(o.aspect_ratio==='original'||o.aspect_mode==='fill')?0:1-Math.min(sr/tr,tr/sr);
  const aw=$('#aspectWarning'); if(aw){aw.hidden=!(o.aspect_mode==='fit'&&bars>0.35); aw.textContent=aw.hidden?'':`Cảnh báo: Vừa khung tạo khoảng ${Math.round(bars*100)}% viền đen. Nên chọn Lấp đầy/cắt hoặc Nền mờ.`;}
  $('#aspectPreviewLabel').textContent=o.aspect_ratio==='original'?`Khung nguồn ${previewItem?.width ? previewItem.width+'×'+previewItem.height : 'mẫu 16:9'} — chỉnh ở các tab dưới, xem trước đổi ngay.`:`Xem trước ${o.aspect_ratio} · ${modes[o.aspect_mode]} · lệch ${o.aspect_offset_x}/${o.aspect_offset_y}`;
  $('#previewState').textContent='Đang xem: tỉ lệ '+(o.aspect_ratio==='original'?'gốc':o.aspect_ratio+' '+modes[o.aspect_mode])+'; che text gốc = '+names[o.cover_mode];
  $('#configSummary').textContent=`Tỉ lệ: ${o.aspect_ratio==='original'?'gốc':o.aspect_ratio+' ('+modes[o.aspect_mode]+', lệch '+o.aspect_offset_x+'/'+o.aspect_offset_y+')'}. Phụ đề: ${o.sub_font} ${o.sub_size}px, đậm ${o.sub_weight}${o.sub_italic?', nghiêng':''}${o.sub_underline?', gạch chân':''}, bóng ${o.sub_shadow}, giãn chữ ${o.sub_letter_spacing}, giãn dòng ${o.sub_line_spacing}, chữ ${o.sub_color.toUpperCase()}, viền ${o.sub_outline_color.toUpperCase()} ${o.sub_outline}px, ${o.sub_box?'có hộp nền':'không hộp nền'}, ${o.sub_position==='top'?'trên':'dưới'}. Che text gốc: ${names[o.cover_mode]}${o.cover_mode==='blur'?' ('+coordText+')':o.cover_mode==='ocr_bbox'?' (độ nhạy '+o.cover_sensitivity+'%, đệm '+o.cover_padding+'%)':''}.`;
}
const OCR_SAMPLE_BOXES = [
  {x:.18,y:.06,w:.64,h:.055,score:.82},
  {x:.14,y:.76,w:.72,h:.06,score:.97}
];
function renderOcrBoxes(boxes, actual=false) {
  const wrap = $('#ocrBoxes'); if (!wrap) return;
  wrap.replaceChildren(...(boxes || []).map(b => {
    const el = document.createElement('span'); el.className = 'bbox';
    el.style.left = (b.x * 100) + '%'; el.style.top = (b.y * 100) + '%';
    el.style.width = (b.w * 100) + '%'; el.style.height = (b.h * 100) + '%';
    const score = Number.isFinite(b.score) ? ' ' + Math.round(b.score * 100) + '%' : '';
    el.textContent = (b.warning || b.review ? '⚠ ' : '') +
      (actual ? 'OCR' : 'Mẫu OCR') + score +
      (b.review ? ' · xem lại' : '');
    if (b.warning) el.title = 'Vùng che rất rộng — kiểm tra có che mặt/thân người không.';
    else if (b.review) el.title = 'Vùng chữ chưa đủ bằng chứng theo dõi; hãy xem lại trong Before/After.';
    return el;
  }));
}
renderOcrBoxes(OCR_SAMPLE_BOXES, false);
async function previewOcrBoxes() {
  const btn = $('#ocrPreviewBtn'), msg = $('#ocrPreviewMsg');
  const item = selectedFiles.find(x => x.selected);
  if (!item) { msg.textContent = 'Hãy chọn một file video local trước; link chưa dò OCR xem trước được.'; return; }
  btn.disabled = true; msg.textContent = 'Đang lấy một khung hình và dò chữ...';
  try {
    const video = document.createElement('video');
    video.muted = true; video.playsInline = true; video.preload = 'auto'; video.src = item.url;
    await new Promise((resolve, reject) => { video.onloadedmetadata = resolve; video.onerror = reject; setTimeout(resolve, 4000); });
    video.currentTime = Math.min(1, Math.max(.1, (video.duration || 2) / 10));
    await new Promise(resolve => { video.onseeked = resolve; video.onerror = resolve; setTimeout(resolve, 3000); });
    const canvas = document.createElement('canvas');
    canvas.width = Math.min(960, video.videoWidth || 960);
    canvas.height = Math.max(2, Math.round(canvas.width * (video.videoHeight || 540) / (video.videoWidth || 960)));
    canvas.getContext('2d').drawImage(video, 0, 0, canvas.width, canvas.height);
    const blob = await new Promise(resolve => canvas.toBlob(resolve, 'image/jpeg', .88));
    if (!blob) throw new Error('Không lấy được khung hình từ file đã chọn.');
    const form = new FormData();
    form.append('file', blob, 'ocr-preview.jpg');
    form.append('sensitivity', $('#coverSensitivity').value);
    form.append('padding', $('#coverPadding').value);
    const response = await fetch('/api/ocr-preview', {method:'POST', body:form});
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.detail || 'Không dò được OCR trên khung này.');
    $('#coverMode').value = 'ocr_bbox'; syncCoverCards();
    window._ocrPreviewSensitivity = Number($('#coverSensitivity').value); window._ocrPreviewFile = item.file.name + ':' + item.file.size;
    renderOcrBoxes(data.boxes || [], true); updatePreview();
    const warns=[...new Set((data.boxes||[]).flatMap(b=>b.quality_warnings||[]))];
    msg.textContent = data.count ? `Đã dò thật: ${data.count} dòng chữ sẽ được che trên khung mẫu này.` + (warns.length ? ' ⚠ ' + warns.join(' ') : '') : 'Không thấy dòng chữ đủ tin cậy trên khung này; app sẽ không che cả dải.';
  } catch (e) {
    msg.textContent = e.message || 'Không dò được OCR trên khung này.';
  } finally { btn.disabled = false; }
}
$('#ocrPreviewBtn')?.addEventListener('click', previewOcrBoxes);

// ---- OCR Auto Scan & Smart Cover: one button, background scan ----
const OCR_SCAN_STAGE_ORDER = ['initializing', 'extracting', 'detecting', 'validating', 'tracking', 'masks', 'generating_preview', 'preview_ready'];
let ocrScanId = null, ocrScanTimer = null;
function renderOcrScanState(scan) {
  const box = $('#ocrScanStatus'), msg = $('#ocrScanMsg');
  box.hidden = false;
  const active = OCR_SCAN_STAGE_ORDER.indexOf(scan.stage);
  document.querySelectorAll('#ocrScanStages li').forEach(li => {
    const i = OCR_SCAN_STAGE_ORDER.indexOf(li.dataset.scanStage);
    li.classList.toggle('done', scan.status === 'done' || i < active);
    li.classList.toggle('active', scan.status === 'running' && i === active);
  });
  const pct = Math.max(0, Math.min(100, Number(scan.percent) || 0));
  $('#ocrScanBar').style.width = pct + '%';
  $('#ocrScanProgress').setAttribute('aria-valuenow', String(pct));
  msg.textContent = scan.status === 'error'
    ? (scan.error || 'Quét OCR chưa xong. Hãy bấm Quét lại.')
    : `${scan.stage_label || 'Initializing'} · ${pct}%${scan.message ? ' — ' + scan.message : ''}`;
  $('#ocrScanRetryBtn').hidden = scan.status === 'running';
  $('#ocrScanBtn').disabled = scan.status === 'running';
}
function renderOcrScanResults(scan) {
  const wrap = $('#ocrScanResults'), r = scan.result || {};
  const previews = r.previews || [];
  const warnings = (r.validation && r.validation.warnings) || [];
  wrap.hidden = false;
  wrap.innerHTML =
    `<p class="small"><strong>Preview Ready:</strong> ${esc(scan.name || '')} · ` +
    `${r.metadata ? `${r.metadata.width}×${r.metadata.height} · ${Math.round(r.metadata.duration)} giây · ` : ''}` +
    `${(r.boxes || []).length} vùng chữ được theo dõi trên ${r.frames_sampled || 0} khung mẫu` +
    `${r.diagnostics && r.diagnostics.review_boxes ? ` · ${r.diagnostics.review_boxes} vùng cần xem lại` : ''}.` +
    (warnings.length ? ` ⚠ ${esc(warnings.join(' '))}` : '') + `</p>` +
    (previews.length ? previews.map(p =>
      `<div class="ocr-beforeafter">
         <figure><img src="${esc(p.before_url)}" alt="Khung gốc tại ${p.t} giây"><figcaption>Original · ${p.t}s</figcaption></figure>
         <figure><img src="${esc(p.after_url)}" alt="Smart Cover tại ${p.t} giây"><figcaption>Smart Cover · ${p.t}s · ${p.box_count} vùng chữ${p.review_count ? ` · ${p.review_count} cần xem lại` : ''}${p.preview_fallback ? ' · preview dự phòng' : ''}</figcaption></figure>
       </div>`).join('')
      : '<p class="small muted">Không thấy dòng chữ đủ tin cậy; app sẽ không che cả dải.</p>');
  const first = previews.find(p => (p.boxes || []).length);
  if (first) {
    $('#coverMode').value = 'ocr_bbox'; syncCoverCards();
    renderOcrBoxes(first.boxes, true);
    updatePreview();
  }
}
async function pollOcrScan() {
  if (!ocrScanId) return;
  try {
    const scan = await api(`/api/ocr-scan/${ocrScanId}`);
    renderOcrScanState(scan);
    if (scan.status === 'done') {
      clearInterval(ocrScanTimer); ocrScanTimer = null;
      renderOcrScanResults(scan);
      toast('SCAN OCR xong: xem ảnh Before/After để kiểm tra vùng che.');
    } else if (scan.status === 'error') {
      clearInterval(ocrScanTimer); ocrScanTimer = null;
    }
  } catch (e) {
    clearInterval(ocrScanTimer); ocrScanTimer = null;
    renderOcrScanState({status: 'error', stage: 'initializing', percent: 0, error: e.message});
  }
}
async function startOcrScan() {
  const item = selectedFiles.find(x => x.selected);
  const msg = $('#ocrScanMsg');
  $('#ocrScanStatus').hidden = false;
  if (!item) {
    renderOcrScanState({status: 'error', stage: 'initializing', percent: 0,
      error: 'Hãy chọn một file video local trước, rồi bấm SCAN OCR.'});
    return;
  }
  $('#ocrScanBtn').disabled = true;
  $('#ocrScanResults').hidden = true;
  renderOcrScanState({status: 'running', stage: 'initializing', stage_label: 'Initializing', percent: 1, message: 'Đang gửi video vào tiến trình quét nền…'});
  try {
    const form = new FormData();
    form.append('file', item.file, item.file.name);
    form.append('sensitivity', $('#coverSensitivity').value);
    form.append('padding', $('#coverPadding').value);
    form.append('strength', $('#coverStrength').value);
    const scan = await api('/api/ocr-scan', {method: 'POST', body: form});
    ocrScanId = scan.id;
    renderOcrScanState(scan);
    clearInterval(ocrScanTimer);
    ocrScanTimer = setInterval(pollOcrScan, 1500);
    pollOcrScan();
  } catch (e) {
    renderOcrScanState({status: 'error', stage: 'initializing', percent: 0, error: e.message});
  }
}
$('#ocrScanBtn')?.addEventListener('click', startOcrScan);
$('#ocrScanRetryBtn')?.addEventListener('click', async () => {
  if (!ocrScanId) { startOcrScan(); return; }
  try {
    const scan = await api(`/api/ocr-scan/${ocrScanId}/retry`, {method: 'POST'});
    $('#ocrScanResults').hidden = true;
    renderOcrScanState(scan);
    clearInterval(ocrScanTimer);
    ocrScanTimer = setInterval(pollOcrScan, 1500);
    pollOcrScan();
  } catch (e) {
    renderOcrScanState({status: 'error', stage: 'initializing', percent: 0, error: e.message});
  }
});

document.querySelectorAll('.stylebox input, .stylebox select').forEach(el => el.addEventListener('input', updatePreview));
initCoverDrag(); updatePreview();

let lastJobs=[];
const _poll=poll;
$('#clearDone').addEventListener('click',async()=>{for(const jb of lastJobs.filter(x=>x.status==='done'||x.status==='error'))await api(`/api/jobs/${jb.id}`,{method:'DELETE'}).catch(()=>{});lastKey='';poll();});
$('#clearAll').addEventListener('click',async()=>{if(!confirm('Xóa tất cả mục không đang chạy khỏi hàng đợi?'))return;for(const jb of lastJobs.filter(x=>x.status!=='running'))await api(`/api/jobs/${jb.id}`,{method:'DELETE'}).catch(()=>{});lastKey='';poll();});
init();

function syncCoverCards(){syncCoverSections();}
document.addEventListener('click',e=>{const b=e.target.closest('[data-cover]');if(b){$('#coverMode').value=b.dataset.cover;syncCoverCards();updatePreview();}});
$('#coverMode').addEventListener('change',syncCoverCards); syncCoverCards();
$('#sampleText').addEventListener('input',()=>{$('#subPreviewText').textContent=$('#sampleText').value||' ';});
const PRESETS={reference:{sampleText:'TE SIMȚI ÎMPINS DE LA SPATE DE GRIJI?',subFont:'Arial Narrow',subSize:19,subColor:'#ffffff',subPosition:'bottom',subOutlineColor:'#000000',subOutline:2,subMarginV:14,subBold:true,subItalic:true,subUnderline:false,subWeight:900,subShadow:0,subShadowColor:'#000000',subLetterSpacing:0,subLineSpacing:1.05,subScaleX:90,subBox:false,subBoxOpacity:100},
old:{subFont:'Arial',subSize:9,subColor:'#ffffff',subOutline:1,subBold:false,subItalic:false,subWeight:400,subScaleX:100,subBox:false,coverMode:'none'},
yellow:{subSize:16,subColor:'#ffe600',subOutline:1,subBold:true,subItalic:false,subScaleX:100,subBox:false,coverMode:'none'},
box:{subSize:15,subColor:'#ffffff',subOutline:0,subBold:true,subItalic:false,subScaleX:100,subBox:true,subBoxOpacity:100,coverMode:'none'},
blur:{subSize:15,subBold:true,coverMode:'blur',coverRegion:'bottom',coverX:0,coverY:82,coverWidth:100,coverHeight:18},
ocr:{subSize:15,subBold:true,coverMode:'ocr_bbox',coverSensitivity:70},
reset:{sampleText:'TE SIMȚI ÎMPINS DE LA SPATE DE GRIJI?',subFont:'Arial Narrow',subSize:19,subColor:'#ffffff',subPosition:'bottom',subOutlineColor:'#000000',subOutline:2,subMarginV:14,subBold:true,subItalic:true,subUnderline:false,subWeight:900,subShadow:0,subShadowColor:'#000000',subLetterSpacing:0,subLineSpacing:1.05,subScaleX:90,subBox:false,subBoxOpacity:100,coverMode:'ocr_bbox',coverRegion:'bottom',coverStrength:60,coverSensitivity:50,coverPadding:100,coverX:0,coverY:82,coverWidth:100,coverHeight:18,coverBlur:20,coverOpacity:100,aspectRatio:'original',aspectMode:'blur_pad',aspectOffsetX:0,aspectOffsetY:0,safeZoneToggle:false}};
document.addEventListener('click',e=>{const sw=e.target.closest('[data-color-target]');if(sw){const el=$('#'+sw.dataset.colorTarget);if(el){el.value=sw.dataset.colorValue;updatePreview();}return;}
 const b=e.target.closest('[data-preset]');if(!b)return;const pr=PRESETS[b.dataset.preset];
 Object.entries(pr).forEach(([k,v])=>{const el=$('#'+k);if(!el)return;if(el.type==='checkbox')el.checked=v;else el.value=v;});
 if(b.dataset.preset==='reset'||b.dataset.preset==='reference'){$('#subPreviewText').textContent=$('#sampleText').value;if(b.dataset.preset==='reset')$('#safeZone').hidden=true;}
 document.querySelectorAll('[data-preset]').forEach(x=>{const on=x===b;x.classList.toggle('sel',on);x.setAttribute('aria-pressed',on);});
 syncCoverCards();updatePreview();
 const tab=(b.dataset.preset==='reset'||b.dataset.preset==='reference'||pr.coverMode==='none')?'sub':'cover';
 document.querySelector(`.tab[data-tab="${tab}"]`).click();});
document.querySelectorAll('.stylebox input,.stylebox select').forEach(el=>el.addEventListener('input',()=>document.querySelectorAll('[data-preset].sel').forEach(x=>{x.classList.remove('sel');x.setAttribute('aria-pressed','false');})));
/* Font hệ thống: nạp từ backend, giữ font đang chọn; mỗi mục hiện bằng chính font đó */
async function loadFonts(){
  try{
    const d=await api('/api/fonts'); const sel=$('#subFont'); const cur=sel.value;
    const curated=d.fonts.filter(f=>f.source==='curated'), system=d.fonts.filter(f=>f.source!=='curated');
    const mk=f=>{const o=document.createElement('option');o.value=f.name;o.textContent=f.name;o.style.fontFamily=`'${f.name}',sans-serif`;return o;};
    sel.replaceChildren();
    const g1=document.createElement('optgroup');g1.label='Gợi ý — có dấu Romania + tiếng Việt';curated.forEach(f=>g1.append(mk(f)));sel.append(g1);
    if(system.length){const g2=document.createElement('optgroup');g2.label='Font trên máy này';system.forEach(f=>g2.append(mk(f)));sel.append(g2);}
    if([...sel.options].some(o=>o.value===cur))sel.value=cur;
    const hint=$('#fontHint');if(hint)hint.textContent=`${d.fonts.length} font khả dụng; nhóm gợi ý đều có dấu Romania ăâîșț + tiếng Việt.`;
    updatePreview();
  }catch{}
}
loadFonts();
/* Nút Đậm và thanh độ đậm đồng bộ hai chiều */
$('#subBold').addEventListener('change',()=>{$('#subWeight').value=$('#subBold').checked?700:400;updatePreview();});
$('#subWeight').addEventListener('input',()=>{$('#subBold').checked=Number($('#subWeight').value)>=600;});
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
document.addEventListener('click',e=>{const b=e.target.closest('[data-qfilter]');if(!b)return;queueFilter=b.dataset.qfilter;document.querySelectorAll('[data-qfilter]').forEach(x=>x.classList.toggle('sel',x===b));lastKey='';poll();});
$('#retryFailed').addEventListener('click',async()=>{for(const jb of lastJobs.filter(x=>x.status==='error'))await api(`/api/jobs/${jb.id}/retry`,{method:'POST'}).catch(()=>{});lastKey='';poll();});
$('#safeZoneToggle').addEventListener('change',e=>{$('#safeZone').hidden=!e.target.checked;});

const VOICE_PRESETS={natural:[0,0,0],warm:[-5,-5,5],energetic:[7,5,8],calm:[-12,-8,0],cinematic:[-8,-12,8],news:[5,-3,8],youthful:[8,15,5],mature:[-6,-15,8]};
function syncVoiceOut(){$('#voiceRateOut').textContent=$('#voiceRate').value+'%';$('#voicePitchOut').textContent=$('#voicePitch').value+' Hz';$('#voiceVolumeOut').textContent=$('#voiceVolume').value+'%';}
$('#voiceProfile').addEventListener('change',()=>{const v=VOICE_PRESETS[$('#voiceProfile').value];[$('#voiceRate'),$('#voicePitch'),$('#voiceVolume')].forEach((el,i)=>el.value=v[i]);syncVoiceOut();});
['voiceRate','voicePitch','voiceVolume'].forEach(id=>$('#'+id).addEventListener('input',syncVoiceOut));syncVoiceOut();
$('#voicePreviewBtn').addEventListener('click',async()=>{const m=$('#voicePreviewMsg');m.textContent='Đang tạo giọng mẫu...';
 try{const lang=document.querySelector('#langs input:checked')?.value||'vi';
 const r=await fetch('/api/voice-preview',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({lang,gender:document.querySelector('input[name=gender]:checked').value,voice_profile:$('#voiceProfile').value,voice_rate:Number($('#voiceRate').value),voice_pitch:Number($('#voicePitch').value),voice_volume:Number($('#voiceVolume').value)})});
 if(!r.ok)throw new Error((await r.json().catch(()=>({}))).detail||'Không tạo được giọng mẫu.');
 const a=$('#voicePreviewAudio');a.src=URL.createObjectURL(await r.blob());a.hidden=false;await a.play();m.textContent=`Đang phát giọng mẫu ${document.querySelector('input[name=gender]:checked').value==='male'?'nam':'nữ'}: ${r.headers.get('X-Actual-Voice')||''}`;}
 catch(e){m.textContent=e.message;}});

// Final demo layout: vertical nav, per-section panels, smooth no-overlap transitions
let currentView='source'; const viewScroll={};
function setView(v){
 if(v==='settings'){openSettings();return;}
 viewScroll[currentView]=window.scrollY; currentView=v; document.body.dataset.view=v;
 document.querySelectorAll('[data-view]').forEach(b=>{const on=b.dataset.view===v;b.classList.toggle('active',on);if(b.hasAttribute('aria-pressed'))b.setAttribute('aria-pressed',on);});
 document.querySelectorAll('[data-panel-view]').forEach(el=>{const show=el.dataset.panelView.split(' ').includes(v);el.hidden=!show;if(show){el.classList.remove('view-enter');void el.offsetWidth;el.classList.add('view-enter');}});
 if(v==='rendered'||v==='render'){queueFilter=v==='rendered'?'done':'all';document.querySelectorAll('[data-qfilter]').forEach(x=>x.classList.toggle('sel',x.dataset.qfilter===queueFilter));$('#qTitle').textContent=v==='rendered'?'Đã render':'Hàng đợi';lastKey='';poll();}
 requestAnimationFrame(()=>window.scrollTo({top:viewScroll[v]||0,behavior:'instant'}));
}
document.querySelectorAll('[data-view]').forEach(b=>b.addEventListener('click',()=>setView(b.dataset.view)));
// One-open accordions without viewport jump: restore the clicked summary position
document.querySelectorAll('details.accordion>summary').forEach(sum=>sum.addEventListener('click',e=>{
 const d=sum.parentElement; if(d.open)return;
 e.preventDefault(); const before=sum.getBoundingClientRect().top;
 document.querySelectorAll('details.accordion').forEach(x=>{if(x!==d)x.open=false;});
 d.open=true;
 requestAnimationFrame(()=>{const delta=sum.getBoundingClientRect().top-before;if(delta)window.scrollBy(0,delta);});
}));
$('#ctaDetails').addEventListener('click',()=>{const d=$('#ctaDetail'),on=d.hidden;d.hidden=!on;$('#ctaDetails').setAttribute('aria-expanded',on);});
setView('source');
