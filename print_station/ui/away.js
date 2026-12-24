// Away from home: sign-in, phone alerts and the camera lease. This server has no printer controls.
let csrf='', viewer=null, beat=null;
async function api(path,body){
  const post=body!==undefined;
  const r=await fetch(path,{method:post?'POST':'GET',credentials:'same-origin',cache:'no-store',keepalive:post,
    headers:post?{'Content-Type':'application/json','X-CSRF-Token':csrf}:{},body:post?JSON.stringify(body):undefined});
  const d=await r.json().catch(()=>({}));
  if(!r.ok) throw Object.assign(Error((d&&d.error)||'Request failed'),{status:r.status});
  return d;
}
Object.assign(site,{statusUrl:'api/view',every:5000,camKeys:['print-camera','print-camera-off'],
  onError(status){if(status===401) enrolling(true);},
  async camOpen(source,stale){
    const d=await api('/api/viewer',{source});
    if(stale()){api(`/api/viewer/${d.viewer}/release`,{}).catch(()=>{}); return '';}
    viewer=d.viewer; const mine=viewer;
    beat=setInterval(()=>api(`/api/viewer/${mine}/renew`,{}).catch(e=>{if(viewer===mine&&e.status===410) site.camRetry();}),5000);
    return '/api/camera/'+viewer;
  },
  camClose(){clearInterval(beat); const old=viewer; viewer=null; if(old&&csrf) api(`/api/viewer/${old}/release`,{}).catch(()=>{});},
  // Rejoin a camera that is still running; never start a stopped one without a tap.
  camRetry(){const gen=camGen; setTimeout(async()=>{
    if(gen!==camGen||!camOn||document.hidden) return;
    let h; try{h=(await api('/api/camera-health'))[camSrc];}catch(e){}
    if(gen!==camGen||!camOn||document.hidden) return;
    if(h&&(h.state==='live'||h.state==='connecting')) camStart();
    else{camStop(); $('camtoggle').textContent='On'; camPaused($('camoff'),camStart,NOT_RESPONDING,h?h.retry_in:0);}
  },3000);}
});
function enrolling(on){document.body.classList.toggle('enrolling',on); $('enrollment').hidden=!on;
  if(on){clearInterval(ticker); ticker=null; camStop(); $('linktxt').textContent='not connected';}}
let bootGen=0;
async function boot(){
  if(document.hidden) return;
  const gen=++bootGen;
  try{const d=await api('/api/session'); if(gen!==bootGen) return; csrf=d.csrf;}
  catch(e){if(gen!==bootGen) return; if(e.status===401) enrolling(true); else{$('link').className='dot off'; $('linktxt').textContent='no answer from the station';} return;}
  enrolling(false); start(); setupPush(); showEvent();
}
$('enroll').addEventListener('submit',async e=>{e.preventDefault(); $('enrollerr').textContent='';
  try{await api('/api/enroll',{code:$('code').value.trim(),name:$('devname').value}); $('code').value=''; await boot();}
  catch(err){$('enrollerr').textContent=err.message;}});
$('logout').addEventListener('click',async()=>{camStop(); try{await api('/api/logout',{});}catch(e){} csrf=''; enrolling(true);});
window.addEventListener('pagehide',()=>{if(camOn){camStop(); camHidden=true;}});
window.addEventListener('pageshow',e=>{if(e.persisted) boot();});
window.addEventListener('online',boot);
document.addEventListener('visibilitychange',()=>{if(!document.hidden){if(!ticker) boot(); else showEvent();}});

// alerts
let pushKey=null, shownEvent=null;
function decodeKey(v){const raw=atob(v.replace(/-/g,'+').replace(/_/g,'/')+'='.repeat((4-v.length%4)%4)); return Uint8Array.from(raw,c=>c.charCodeAt(0));}
async function setupPush(){
  if(!('serviceWorker' in navigator)||!('PushManager' in window)||!('Notification' in window)){$('pushstatus').textContent='For iPhone alerts, add this page to your Home Screen and open it there.'; return;}
  try{
    const reg=await navigator.serviceWorker.register('/sw.js',{scope:'/',updateViaCache:'none'}); await navigator.serviceWorker.ready;
    const info=await api('/api/push'); pushKey=decodeKey(info.public_key);
    const on=info.enabled&&!!(await reg.pushManager.getSubscription())&&Notification.permission==='granted', denied=Notification.permission==='denied';
    $('pushon').hidden=on; $('pushon').disabled=denied; $('pushtest').hidden=!on; $('pushoff').hidden=!info.enabled;
    $('pushstatus').textContent=on?'Error and finish alerts are on for this device.':denied?"Alerts are blocked. Allow them in the phone's notification settings.":'Turn on error and finish alerts for this device. On iPhone, open the Home Screen app first.';
  }catch(e){$('pushstatus').textContent=e.message;}
}
$('pushon').addEventListener('click',async()=>{
  const permission=await Notification.requestPermission();   // must come straight from the tap
  if(permission!=='granted'){await setupPush(); return;}
  $('pushon').disabled=true;
  try{const reg=await navigator.serviceWorker.ready;
    const sub=await reg.pushManager.getSubscription()||await reg.pushManager.subscribe({userVisibleOnly:true,applicationServerKey:pushKey});
    await api('/api/push/subscribe',sub.toJSON()); await setupPush();
  }catch(e){$('pushstatus').textContent=e.message; $('pushon').disabled=false;}
});
$('pushoff').addEventListener('click',async()=>{
  try{await api('/api/push/unsubscribe',{}); const sub=await (await navigator.serviceWorker.ready).pushManager.getSubscription(); if(sub) await sub.unsubscribe(); await setupPush();}
  catch(e){$('pushstatus').textContent=e.message;}
});
$('pushtest').addEventListener('click',async()=>{
  $('pushtest').disabled=true; setTimeout(()=>$('pushtest').disabled=false,60000);
  try{await api('/api/push/test',{}); $('pushstatus').textContent='Test sent. It should arrive shortly, with a photo of the bed here.';}
  catch(e){$('pushstatus').textContent=e.message;}
});
async function showEvent(){
  const wanted=new URLSearchParams(location.search).get('event'), valid=wanted&&/^[a-f0-9]{32}$/.test(wanted);
  try{
    const v=await api(valid?'/api/notifications/'+wanted:'/api/notifications/latest');
    if(!v){$('event').hidden=true; return;}
    if(shownEvent===v.id) return; shownEvent=v.id;
    $('event').hidden=false; $('eventtitle').textContent=v.title; $('eventbody').textContent=v.body;
    $('eventtime').textContent=new Date(v.created*1000).toLocaleString(); $('eventphoto').hidden=!v.image;
    if(v.image) $('eventphoto').src='/api/notifications/'+v.id+'/photo'; else $('eventphoto').removeAttribute('src');
    if(valid){$('event').open=true; $('event').scrollIntoView({block:'center'});}
  }catch(e){if(valid&&e.status===404){$('event').hidden=false; $('eventtitle').textContent='Alert no longer available'; $('eventbody').textContent='Alerts and photos are kept for up to 24 hours.';}}
}
boot();
