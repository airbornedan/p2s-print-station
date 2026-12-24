// LAN only: printer controls, skip part, filament editing, settings. Never sent by the away-from-home server.
site.onStatus=(d,st)=>{
  const running=(st==='RUNNING'), paused=(st==='PAUSE');
  $('pause').disabled=!running; $('resume').disabled=!paused;
  $('stop').disabled=!(running||paused||st==='PREPARE'||st==='SLICING');
  if($('stop').disabled&&$('stopask').open) $('stopask').close();   // it ended while asking
  lightOn=(d.lights||[]).includes('on');
  const lb=$('light'); lb.classList.toggle('lit',lightOn);
  lb.textContent=lightOn?'Light: on':'Light: off';
  document.querySelectorAll('#speed button').forEach(b=>b.classList.toggle('on',+b.dataset.lvl===d.speed));
  showParts(d.parts);
};
site.onTab=name=>{if(name==='settings'){loadSettings();loadSetup();}else stopPreview();};
site.slotPicker=(k,v,d)=>{
  const opts=d.spools.filter(x=>x.slot===null&&(!v.type||x.material===v.type)).map(x=>`<option value="${x.id}">${esc(x.name)} (${Math.round(x.left_g)} g)</option>`).join('');
  return `<select data-slot="${k}" class="auto">${opts||'<option value="">add the spool below first</option>'}</select> <button data-assign="${k}">This one</button>`;};
site.spoolTools=s=>`<input type="text" data-left="${s.id}" placeholder="grams"> <button data-set="${s.id}">Set</button> <button data-gone="${s.id}">Used up</button>`;

// skip part: shown only while a multi-part job is running or paused (the server sends parts only then)
let partSig='', skipSel=new Set(), skipArm=null;
function showParts(parts){
  const card=$('partscard');
  if(!parts||parts.length<2){ card.hidden=true; partSig=''; skipSel.clear(); return; }
  card.hidden=false;
  const sig=parts.map(x=>x.id+(x.skipped?'s':'')).join(',');
  if(sig===partSig) return;            // unchanged: keep the user's ticks
  partSig=sig;
  parts.forEach(x=>{ if(x.skipped) skipSel.delete(x.id); });
  const map=$('partmap'), list=$('parts'); map.innerHTML=''; list.innerHTML='';
  const ns='http://www.w3.org/2000/svg';
  parts.forEach((x,n)=>{
    const num=n+1;
    if(x.bbox){ const [x0,y0,x1,y1]=x.bbox;
      const r=document.createElementNS(ns,'rect');
      r.setAttribute('x',x0); r.setAttribute('y',256-y1); r.setAttribute('width',Math.max(x1-x0,2)); r.setAttribute('height',Math.max(y1-y0,2));
      r.dataset.id=x.id; if(x.skipped) r.classList.add('gone');
      else r.addEventListener('click',()=>togglePart(x.id));
      map.appendChild(r);
      const t=document.createElementNS(ns,'text'); t.setAttribute('x',(x0+x1)/2); t.setAttribute('y',256-(y0+y1)/2); t.textContent=num;
      map.appendChild(t); }
    const row=document.createElement('label'); row.className='part'+(x.skipped?' gone':'');
    row.innerHTML='<input type="checkbox"'+(x.skipped?' disabled':'')+'> <b>'+num+'</b> '+esc(x.name)+(x.skipped?' · skipped':'');
    const cb=row.querySelector('input'); cb.checked=skipSel.has(x.id); cb.dataset.id=x.id;
    cb.addEventListener('change',()=>togglePart(x.id,cb.checked));
    list.appendChild(row);
  });
  map.style.display=parts.some(x=>x.bbox)?'':'none';
  syncSkip();
}
function togglePart(id,on){
  if(on===undefined) on=!skipSel.has(id);
  on?skipSel.add(id):skipSel.delete(id); syncSkip();
}
function syncSkip(){
  document.querySelectorAll('#parts input').forEach(cb=>cb.checked=skipSel.has(+cb.dataset.id));
  document.querySelectorAll('#partmap rect').forEach(r=>r.classList.toggle('sel',skipSel.has(+r.dataset.id)));
  const b=$('skipbtn'); clearTimeout(skipArm); skipArm=null;
  b.disabled=!skipSel.size; b.textContent=skipSel.size?('Skip '+skipSel.size+' part'+(skipSel.size>1?'s':'')):'Skip selected';
}
$('skipbtn').addEventListener('click',async()=>{
  const b=$('skipbtn'), n=skipSel.size; if(!n) return;
  if(!skipArm){ b.textContent='Confirm: skip '+n+' part'+(n>1?'s':'')+' (can\'t undo)';
    skipArm=setTimeout(syncSkip,6000); return; }
  clearTimeout(skipArm); skipArm=null; b.disabled=true; $('skipmsg').textContent='skipping…';
  try{ const r=await (await fetch('api/skip',{method:'POST',headers:{'Content-Type':'application/json'},
         body:JSON.stringify({ids:[...skipSel]})})).json();
    $('skipmsg').textContent=r.ok?'✓ skipped':'✗ '+(r.error||'failed');
    if(r.ok) skipSel.clear();
  }catch(e){ $('skipmsg').textContent='✗ skip failed: '+e; }
  partSig=''; syncSkip(); tick();
});
let lightOn=false;
async function send(cmd,btn){
  $('ctlmsg').textContent='…'; btn.disabled=true;
  try{ const r=await (await fetch('api/control/'+cmd,{method:'POST'})).json();
    $('ctlmsg').textContent=(r.ok?'✓ ':'✗ ')+cmd+' — '+JSON.stringify(r.reply);
  }catch(e){ $('ctlmsg').textContent='✗ '+cmd+' failed: '+e; }
  finally{ btn.disabled=false; }   // tick() re-applies the real enabled state on the next poll
  setTimeout(tick,600);
}
['pause','resume'].forEach(c=>$(c).addEventListener('click',e=>send(c,e.target)));
// STOP sits in the status bar on every tab and asks first
$('stop').addEventListener('click',()=>{$('stopmsg').textContent='';
  $('stopwhat').textContent=last.file?last.file+(last.percent==null?'.':', '+last.percent+'% done.'):''; $('stopask').showModal();});
$('stopno').addEventListener('click',()=>$('stopask').close());
$('stopyes').addEventListener('click',async()=>{$('stopask').close();
  try{ const r=await (await fetch('api/control/stop',{method:'POST'})).json();
    $('stopmsg').textContent=r.ok?'':'Stop failed: '+(typeof r.reply==='string'?r.reply:JSON.stringify(r.reply))+'. Use the printer\'s own screen.';
  }catch(e){ $('stopmsg').textContent="The station didn't answer. Use the printer's own screen."; }
  setTimeout(tick,600);});
$('light').addEventListener('click',e=>send(lightOn?'light_off':'light_on',e.target));

// speed: Silent/Normal/Sport/Ludicrous -> print_speed level
document.querySelectorAll('#speed button').forEach(b=>b.addEventListener('click',async()=>{
  const lvl=b.dataset.lvl; $('ctlmsg').textContent='setting speed…';
  document.querySelectorAll('#speed button').forEach(x=>x.disabled=true);
  try{ const r=await (await fetch('api/speed/'+lvl,{method:'POST'})).json();
    $('ctlmsg').textContent=(r.ok?'✓ speed ':'✗ speed ')+(r.speed||lvl);
  }catch(e){ $('ctlmsg').textContent='✗ speed failed: '+e; }
  finally{ document.querySelectorAll('#speed button').forEach(x=>x.disabled=false); setTimeout(tick,600); }
}));

// filament editing
async function filPost(url,body){
  const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const d=await r.json().catch(()=>({}));
  $('filmsg').textContent=d.ok?(d.message||'Saved.'):(d.error||'Failed.');
  loadFilament();
}
$('panel-filament').addEventListener('click',e=>{
  const b=e.target.closest('button'); if(!b) return;
  if(b.dataset.assign!==undefined){const v=document.querySelector(`select[data-slot="${b.dataset.assign}"]`).value; if(v) filPost('/api/filament/assign',{slot:+b.dataset.assign,spool:+v});}
  else if(b.dataset.set){const v=document.querySelector(`input[data-left="${b.dataset.set}"]`).value; if(v) filPost('/api/filament/spools/'+b.dataset.set,{left_g:+v});}
  else if(b.dataset.gone){filPost('/api/filament/spools/'+b.dataset.gone,{gone:true});}
});
$('filadd').addEventListener('submit',e=>{
  e.preventDefault(); const f=new FormData(e.target);
  filPost('/api/filament/spools',{brand:f.get('brand'),material:f.get('material'),color:f.get('color'),grams:+f.get('grams'),count:+f.get('count')});
});
// settings tab
function setupProminence(configured){
  document.body.classList.toggle('needs-setup',!configured);
  document.querySelector('[data-tab="settings"]').textContent=configured?'Settings':'Set up printer';
}
async function loadSetup(){
  try{
    const r=await fetch('/api/setup');
    if(!r.ok) throw Error('Could not load setup settings.');
    const data=await r.json();
    setupProminence(data.configured);
    for(const form of document.querySelectorAll('[data-setup]')){
      for(const input of form.querySelectorAll('input')){
        if(input.type==='checkbox') input.checked=!!data[input.name];
        else if(input.type!=='password') input.value=data[input.name]??'';
      }
    }
  }catch(e){$('setmsg').textContent=e.message;}
}
async function setupAction(form,url,body){
  const output=form.querySelector('output');
  const buttons=form.querySelectorAll('button');
  buttons.forEach(button=>button.disabled=true);
  output.textContent='Working…';
  try{
    const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    const data=await r.json();
    if(!data.ok) throw Error(data.error||'Request failed.');
    if('configured' in data) setupProminence(data.configured);
    output.textContent=data.message||'Saved.';
    return true;
  }catch(e){output.textContent=e.message;return false;}
  finally{buttons.forEach(button=>button.disabled=false);}
}
document.querySelectorAll('[data-setup]').forEach(form=>form.addEventListener('submit',async event=>{
  event.preventDefault();
  const data={};
  for(const input of form.querySelectorAll('input')){
    data[input.name]=input.type==='checkbox'?input.checked:input.value;
  }
  if(await setupAction(form,'/api/setup/'+form.dataset.setup,data)){
    form.querySelectorAll('input[type="password"]').forEach(input=>input.value='');
  }
}));
document.querySelectorAll('[data-test]').forEach(button=>button.addEventListener('click',()=>{
  setupAction(button.form,'/api/setup-test/'+button.dataset.test,{});
}));
let previewTimer;
function stopPreview(){
  clearTimeout(previewTimer);
  $('setup-camera').removeAttribute('src');
  $('setup-camera').hidden=true;
}
$('setup-camera').addEventListener('error',()=>{
  if(!$('setup-camera').hasAttribute('src')) return;
  stopPreview();
  $('preview-camera').form.querySelector('output').textContent='Camera unavailable. Check the saved MJPEG URL.';
});
$('preview-camera').addEventListener('click',()=>{
  stopPreview();
  $('setup-camera').hidden=false;
  $('setup-camera').src='cam.mjpeg?src=webcam&t='+Date.now();
  previewTimer=setTimeout(stopPreview,60000);
});
async function loadSettings(){
  const r=await fetch('/api/settings'); if(!r.ok){$('setmsg').textContent='Not available here.';return;}
  showSettings(await r.json());
}
function showSettings(d){
  const box=$('setfields'); box.innerHTML='';
  for(const f of d.fields){
    const row=document.createElement('div'); row.className='setrow';
    const lab=document.createElement('label'); lab.textContent=f.label;
    const h=document.createElement('span'); h.className='muted'; h.textContent=f.help; lab.appendChild(h);
    const inp=document.createElement('input');
    if(f.type==='bool'){inp.type='checkbox'; inp.checked=!!f.value;}
    else{inp.type='number'; inp.min=f.min; inp.max=f.max; inp.value=f.value;}
    inp.addEventListener('change',()=>saveSetting(f.key, f.type==='bool'?inp.checked:inp.value));
    row.append(lab,inp); box.appendChild(row);
  }
}
async function saveSetting(key,value){
  $('setmsg').textContent='Saving…';
  const r=await fetch('/api/settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({[key]:value})});
  const d=await r.json();
  if(d.ok){showSettings(d); $('setmsg').textContent='Saved.';} else {$('setmsg').textContent=d.error; loadSettings();}
}

start();
