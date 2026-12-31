async function api(url, opts={}){
  const o = {credentials:'same-origin', ...opts};
  if(o.json !== undefined){ o.headers={'Content-Type':'application/json', ...(o.headers||{})};
    o.body=JSON.stringify(o.json); delete o.json; }
  const r = await fetch(url, o);
  if(r.status===401){ parent.location.href='/login'; throw new Error('未登录'); }
  let d={};
  try{ d=await r.json(); }catch(e){ d={}; }
  if(!r.ok || d.ok===false) throw new Error(d.error || ('请求失败 '+r.status));
  return d;
}
function esc(s){ return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
function toast(msg, err=false){
  document.querySelectorAll('.toast').forEach(x=>x.remove());
  const t=document.createElement('div'); t.className='toast'+(err?' err':''); t.textContent=msg;
  document.body.appendChild(t); setTimeout(()=>t.remove(), 3500);
}
function fmtSec(s){ s=Math.max(0,Math.round(s||0)); const m=Math.floor(s/60), h=Math.floor(m/60);
  return h?`${h}时${m%60}分${s%60}秒`:m?`${m}分${s%60}秒`:`${s}秒`; }
function fmtTime(t){ return t ? String(t).replace('T',' ').slice(0,19) : '--'; }
function modal(id, show=true){ const el=document.getElementById(id); if(el) el.hidden=!show; }
function bindMask(id){ const el=document.getElementById(id); if(!el) return;
  el.addEventListener('click', e=>{ if(e.target===el) el.hidden=true; }); }
function statusBadge(s){
  const map={queued:['排队中','muted'],extracting:['正在提取音频','warn'],transcribing:['正在转录文字','warn'],
    refining:['正在整理内容','warn'],done:['已完成','ok'],cancelled:['已取消','muted'],failed:['失败','err']};
  const [txt,cls]=map[s]||[s,'muted'];
  return `<span class="badge ${cls}">${esc(txt)}</span>`;
}
