// Yori: the page for both servers. home.js adds the controls (LAN); away.js adds sign-in and alerts (view only).
const $=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
// Each server's script fills these in, then calls start().
const site={statusUrl:'api/status?refresh=1', every:2000, camKeys:['camsrc','camoff'],
  camOpen:async src=>'cam.mjpeg?src='+src+'&t='+Date.now(), camClose(){},
  onStatus(d){}, onTab(name){}, onError(status){}, slotPicker:null, spoolTools:null};
function temps(c,t){c=c==null?'—':Math.round(c); t=t==null?0:Math.round(t);
  return t>0? c+' → '+t+'°C' : c+'°C';}
let last={};
async function tick(){
  if(document.hidden) return;
  let d; try{ const r=await fetch(site.statusUrl,{cache:'no-store'}); if(!r.ok) throw r.status; d=await r.json(); }
  catch(e){ $('link').className='dot off'; $('linktxt').textContent='no answer from the station'; site.onError(e); return; }
  last=d;
  const m=d.meta||{};
  $('link').className='dot '+(m.connected?'on':'off');
  $('linktxt').textContent=m.connected?('updated '+(m.age??'?')+'s ago'):('disconnected'+(m.error?': '+m.error:''));
  const st=d.state||'—';
  $('state').textContent=st; $('state').className='state '+st;
  $('file').textContent=d.file||'';
  $('stage').textContent=(m.connected && m.age!=null && m.age<=30)?(d.stage||''):'';
  const pct=d.percent==null?0:d.percent;
  $('barfill').style.width=pct+'%';
  $('pct').textContent=(d.percent==null?'—':pct+'%');
  $('eta').textContent=d.remaining?('~'+d.remaining+' min left'):'';
  $('layer').textContent=(d.layer!=null&&d.total_layer!=null)?('layer '+d.layer+'/'+d.total_layer):'';
  $('perr').textContent=(d.print_error&&d.print_error!==0)?('print_error '+d.print_error):'';
  $('noz').textContent=temps(d.nozzle,d.nozzle_target);
  $('bed').textContent=temps(d.bed,d.bed_target);
  $('nsz').textContent=d.nozzle_size?d.nozzle_size+' mm':'—';
  $('usb').textContent=!d.sdcard?'none':(d.usb_free_mb!=null?(d.usb_free_mb/1024).toFixed(1)+' GB free':'present')+(d.recording?' — video recording ON, fills the stick':'');
  $('slots').replaceChildren(...(d.ams||[]).map(a=>{const row=document.createElement('div'); row.className='slot'; const t=document.createElement('span');
    t.innerHTML='<b>slot '+esc(a.slot)+'</b> '+esc(slotName(a))+' <span class="muted">· '+(a.remain==null||a.remain<0?'?':a.remain+'%')+' left</span>';
    row.append(swatch(a),t); return row;}));
  site.onStatus(d,st);
}
function swatch(a){const s=document.createElement('span'); s.className='sw'+(a.clear?' clear':''); if(a.clear) s.title='clear'; else s.style.background=a.color||'#444'; return s;}
function slotName(a){return (a.name||'empty')+(a.clear&&!/translucent|clear|transparent/i.test(a.name||'')?' (clear)':'');}
// camera: an <img> on the MJPEG endpoint; toggle to spare CPU, show a hint if it won't load.
let camOn=false, camSrc='bambu', camGen=0;
const remember=(k,v)=>{try{localStorage.setItem(k,v);}catch(e){}}, recall=k=>{try{return localStorage.getItem(k);}catch(e){return null;}};
const camNames={bambu:'Printer camera',webcam:'Webcam'};
function setSrc(src,note){camSrc=src; remember(site.camKeys[0],src);
  document.querySelectorAll('#camsrc button').forEach(b=>b.classList.toggle('on',b.dataset.src===src));
  $('camlabel').textContent=note||camNames[src];}
// Streams end after 10 minutes (the station enforces it too) and pause while the tab is hidden.
const CAM_LIMIT=600000; let camTimer=null, camHidden=false;
function camPaused(off,again,why,retryIn){off.style.display='flex';off.textContent=(why||'Camera paused after 10 minutes.')+' ';
  const b=document.createElement('button');
  b.addEventListener('click',e=>{e.stopPropagation();again();});off.appendChild(b);camCooldown(b,retryIn||0);}
// The station allows one camera connect a minute, whoever asks; the button waits it out.
function camCooldown(b,left){const tick=()=>{b.disabled=left>0;b.textContent=left>0?`Reconnect in ${left} s`:'Reconnect camera';if(left--<=0)clearInterval(t);};const t=setInterval(tick,1000);tick();}
function camPause(){camStop();$('camtoggle').textContent='On';camPaused($('camoff'),camStart);}
async function camStart(){const gen=++camGen; camOn=true;camHidden=false;clearTimeout(camTimer);camTimer=setTimeout(camPause,CAM_LIMIT);
  site.camClose(); remember(site.camKeys[1],'0');
  $('camoff').style.display='none';$('cam').style.display='block';$('camtoggle').textContent='Off';
  setSrc(camSrc,$('camlabel').dataset.note); $('camlabel').dataset.note='';
  try{ const url=await site.camOpen(camSrc,()=>gen!==camGen); if(gen===camGen) $('cam').src=url; }
  catch(e){ if(gen===camGen){camStop(); $('camoff').textContent=e.message;} }}
document.querySelectorAll('#camsrc button').forEach(b=>b.addEventListener('click',()=>{camSrc=b.dataset.src;camStart();}));
function camStop(){camGen++;camOn=false;clearTimeout(camTimer);site.camClose();$('cam').removeAttribute('src');$('cam').style.display='none';
  $('camoff').style.display='flex';$('camoff').textContent='Camera off.';$('camtoggle').textContent='On';}
$('cam').addEventListener('error',()=>{if(!camOn||!$('cam').getAttribute('src'))return;
  if(site.camRetry){site.camRetry();return;}
  if(camSrc==='bambu'){$('camlabel').dataset.note='Webcam (printer camera unavailable)';camSrc='webcam';camStart();return;}
  $('cam').style.display='none';$('camoff').style.display='flex';
  $('camoff').textContent='Webcam unavailable or busy (another viewer).';});
$('cam').addEventListener('load',()=>{if(camOn){$('camoff').style.display='none';$('cam').style.display='block';}});
$('camtoggle').addEventListener('click',()=>{if(camOn){camStop();remember(site.camKeys[1],'1');}else camStart();});
// A stopped camera gets a manual reconnect; one still starting gets a note (the printer camera can take a minute).
const NOT_RESPONDING='Camera not responding.', STARTING='Starting camera (can take a minute)…';
function camWait(off,h){if(h.state!=='live'&&h.frame_age_seconds===null){off.style.display='flex';off.textContent=STARTING;}}
setInterval(async()=>{if(document.hidden||!camOn)return;
  try{const h=await (await fetch('api/camera-health')).json();
    if(camOn&&h[camSrc].state==='stopped'){camStop();$('camtoggle').textContent='On';camPaused($('camoff'),camStart,NOT_RESPONDING,h[camSrc].retry_in);}
    else if(camOn)camWait($('camoff'),h[camSrc]);
  }catch(e){}},5000);
document.addEventListener('visibilitychange',()=>{
  if(document.hidden&&camOn){camStop();camHidden=true;}
  else if(!document.hidden&&camHidden)camStart();});

// tabs share the status bar above; the camera rests while another tab is open
let tab='monitor';
function showTab(name){
  tab=name;
  document.querySelectorAll('.tab-btn').forEach(b=>b.classList.toggle('on',b.dataset.tab===name));
  document.querySelectorAll('.panel').forEach(p=>p.classList.toggle('hidden',p.id!=='panel-'+name));
  if(name==='monitor') camResume(); else camStop();
  if(name==='plates') loadPlates(); else if(name==='filament') loadFilament();
  site.onTab(name);
}
function camResume(){if(recall(site.camKeys[1])==='1') camStop(); else camStart();}   // Off stays off until you turn it on
document.querySelectorAll('.tab-btn').forEach(b=>b.addEventListener('click',()=>showTab(b.dataset.tab)));
// plates tab: one wear map per plate side
async function loadPlates(){
  const box=$('platemaps');
  try{
    const r=await fetch('/api/platemap');
    if(!r.ok) throw Error('Could not load the plate map.');
    const d=await r.json(), t=Date.now();
    box.innerHTML=d.sides.map(s=>`<figure><img src="/api/platemap/${s.side}.png?t=${t}" alt="side ${s.side} wear"><figcaption>Side ${s.side}${d.no_print[s.side]?' · do not print ('+d.no_print[s.side]+')':''}<br><span class="muted">${s.jobs} prints · ${s.used_pct}% of the plate used</span></figcaption></figure>`).join('');
  }catch(e){box.textContent=e.message;}
}
// filament tab: the inventory; home.js adds the editing
async function loadFilament(){
  try{
    const r=await fetch('/api/filament'); if(!r.ok) throw Error('Not available here.');
    const d=await r.json();
    $('filsum').textContent=d.summary;
    const byId=Object.fromEntries(d.spools.map(s=>[s.id,s]));
    $('filslots').innerHTML=Object.entries(d.slots).filter(([k,v])=>v.loaded).sort((a,b)=>a[0]-b[0]).map(([k,v])=>{
      const s=byId[v.spool];
      if(s) return `<div>Slot ${+k+1}: ${esc(s.name)} <span class="muted">· ${Math.round(s.left_g)} g${v.tag?' · tagged':''}</span></div>`;
      return `<div>Slot ${+k+1}: unknown ${esc(v.type||'')}${v.tag?' (new tag)':''} ${site.slotPicker?site.slotPicker(k,v,d):''}</div>`;
    }).join('');
    $('filspools').innerHTML=d.spools.map(s=>`<tr><td>${esc(s.name)}</td><td>${Math.round(s.left_g)} g</td><td>${s.slot===null?'shelf':'slot '+(s.slot+1)}</td>
      <td>${site.spoolTools?site.spoolTools(s):''}</td></tr>`).join('')||'<tr><td colspan="4" class="muted">No spools yet.</td></tr>';
  }catch(e){$('filsum').textContent=e.message;}
}
// click a camera to fill the window; Esc or click again to return
let zoomed=null, zoomHome=null;
function zoomOpen(img){zoomClose(); zoomHome=img.parentNode; zoomed=img;
  $('zoom').insertBefore(img,$('zoom').firstChild); $('zoom').classList.add('on');}
function zoomClose(){if(!zoomed)return; zoomHome.insertBefore(zoomed,zoomHome.firstChild);
  zoomed=null; $('zoom').classList.remove('on');}
document.querySelectorAll('.zoomable').forEach(i=>i.addEventListener('click',()=>zoomed===i?zoomClose():zoomOpen(i)));
$('zclose').addEventListener('click',zoomClose);
document.addEventListener('keydown',e=>{if(e.key==='Escape')zoomClose();});
$('zswitch').addEventListener('click',()=>{
  camSrc=camSrc==='bambu'?'webcam':'bambu'; camStart();});

let ticker=null;
function start(){camSrc=recall(site.camKeys[0])==='webcam'?'webcam':'bambu'; showTab(tab); clearInterval(ticker); tick(); ticker=setInterval(tick,site.every);}
document.addEventListener('visibilitychange',()=>{if(!document.hidden&&ticker) tick();});
