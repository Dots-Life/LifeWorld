"""Raw data panel: the trial page's readable view of sidecar/agent.jsonl.

Platform-owned and self-contained (no external templates). The portal injects
it into every trial page; it renders into ``#raw-data-panel`` whenever the
trajectory page creates that host, reading the authorized ``/raw`` endpoints
served by :mod:`harbor.trajectory_viewer.agent_view`. Model-written text is
only ever assigned through ``textContent``.
"""

RAW_PANEL_STYLE = """
#raw-data-panel{
  --rdp-mono:ui-monospace,"SF Mono","JetBrains Mono",Menlo,Consolas,monospace;
  --rdp-surface:var(--lw-surface,#fff);--rdp-raised:var(--lw-surface-muted,#f7f8f5);
  --rdp-line:var(--lw-border,#dfe3e9);--rdp-ink:var(--lw-text,#26312b);--rdp-muted:var(--lw-muted,#616e65);
  --rdp-agent:#146b52;--rdp-agent-soft:#dbefe7;
  --rdp-user:#1f5c93;--rdp-user-soft:#dce9f5;
  --rdp-think:#2f6fae;--rdp-think-soft:#e7f1fb;--rdp-think-line:#c9dcf0;
  --rdp-tool:#8a6418;--rdp-tool-soft:#fdf6e3;--rdp-tool-line:#ecdcae;
  --rdp-call:#555ca5;--rdp-call-soft:#efeffa;--rdp-call-line:#d7d8ed;
  --rdp-sys:#5f6670;--rdp-sys-soft:#eceee9;
  --rdp-warn:#9a4a17;
  --rdp-shadow:0 1px 2px rgba(20,26,34,.05),0 6px 18px -12px rgba(20,26,34,.18);
}
html[data-theme=dark] #raw-data-panel{
  --rdp-agent:#7fd3ae;--rdp-agent-soft:#173a2f;
  --rdp-user:#8fc0f0;--rdp-user-soft:#18304a;
  --rdp-think:#9cc6f2;--rdp-think-soft:#172a3d;--rdp-think-line:#28445f;
  --rdp-tool:#e7c078;--rdp-tool-soft:#33291a;--rdp-tool-line:#5a4a2c;
  --rdp-call:#b9bdf4;--rdp-call-soft:#2c3046;--rdp-call-line:#4d537a;
  --rdp-sys:#a9b2be;--rdp-sys-soft:#2b3233;
  --rdp-warn:#e89a62;
  --rdp-shadow:0 1px 2px rgba(0,0,0,.35),0 8px 22px -14px rgba(0,0,0,.6);
}
.rdp-eyebrow{font-family:var(--rdp-mono);font-size:10.5px;font-weight:600;letter-spacing:.12em;text-transform:uppercase;color:var(--rdp-muted)}
.rdp-bar{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:0 0 14px;padding:12px 16px;
  background:var(--rdp-surface);border:1px solid var(--rdp-line);border-radius:10px;box-shadow:var(--rdp-shadow)}
.rdp-meta{margin-right:auto;display:flex;flex-direction:column;gap:2px}
.rdp-meta b{font-size:14px;color:var(--rdp-ink)}
.rdp-tally{display:flex;gap:18px;flex-wrap:wrap;margin-top:4px}
.rdp-tally div{display:flex;flex-direction:column}
.rdp-tally b{font-family:var(--rdp-mono);font-size:15px;font-weight:600;font-variant-numeric:tabular-nums}
.rdp-tally span{font-size:11px;color:var(--rdp-muted)}
.rdp-bar a,.rdp-bar button{text-decoration:none}
.rdp{display:grid;grid-template-columns:270px minmax(0,1fr);gap:16px;align-items:start}
@media (max-width:900px){.rdp{grid-template-columns:1fr}}
.rdp-list{position:sticky;top:calc(var(--lw-topbar-height,78px) + 56px);max-height:calc(100vh - var(--lw-topbar-height,78px) - 80px);overflow:auto;
  border:1px solid var(--rdp-line);border-radius:10px;background:var(--rdp-surface);box-shadow:var(--rdp-shadow)}
.rdp-list>.rdp-eyebrow{display:block;padding:12px 14px 6px}
.rdp-conv{display:block;width:100%;text-align:left;padding:9px 14px;border:0;border-left:3px solid transparent;
  background:transparent;color:var(--rdp-ink);cursor:pointer;font:inherit}
.rdp-conv:hover{background:var(--rdp-raised)}
.rdp-conv[aria-current=true]{background:var(--lw-accent-soft,#e3f1e9);border-left-color:var(--lw-accent,#196b58)}
.rdp-conv b{display:block;font-family:var(--rdp-mono);font-size:12px;font-weight:600}
.rdp-conv span{display:block;color:var(--rdp-muted);font-size:11px;margin-top:2px}
.rdp-stream{display:flex;flex-direction:column;gap:10px;min-width:0}
.rdp-turn{display:grid;grid-template-columns:84px minmax(0,1fr);gap:14px;background:var(--rdp-surface);
  border:1px solid var(--rdp-line);border-left:3px solid var(--rdp-sys);border-radius:8px;padding:12px 14px;min-width:0}
.rdp-turn.assistant{border-left-color:var(--rdp-agent)}
.rdp-turn.user{border-left-color:var(--rdp-user)}
.rdp-turn.tool{border-left-color:var(--rdp-tool)}
.rdp-gutter{display:flex;flex-direction:column;gap:4px;align-items:flex-start}
.rdp-role{font-family:var(--rdp-mono);font-size:11px;font-weight:700;letter-spacing:.04em;color:var(--rdp-sys)}
.rdp-turn.assistant .rdp-role{color:var(--rdp-agent)}
.rdp-turn.user .rdp-role{color:var(--rdp-user)}
.rdp-turn.tool .rdp-role{color:var(--rdp-tool)}
.rdp-idx{font-family:var(--rdp-mono);font-size:10px;color:var(--rdp-muted)}
.rdp-body{min-width:0;display:flex;flex-direction:column;gap:8px}
.rdp-text{white-space:pre-wrap;overflow-wrap:anywhere;font-size:13.5px;line-height:1.6;margin:0;color:var(--rdp-ink)}
.rdp-block{border-radius:6px;padding:9px 11px;border:1px solid var(--rdp-line);background:var(--rdp-raised);min-width:0}
.rdp-block>.rdp-eyebrow,.rdp-block>summary .rdp-eyebrow{display:block;margin-bottom:6px}
.rdp-block pre{margin:0;font:12px/1.55 var(--rdp-mono);white-space:pre-wrap;overflow-wrap:anywhere;color:var(--rdp-ink);max-height:460px;overflow:auto}
.rdp-think{background:var(--rdp-think-soft);border-color:var(--rdp-think-line)}
.rdp-think .rdp-eyebrow{color:var(--rdp-think)}
.rdp-think pre{font-family:inherit;font-size:13px;line-height:1.6}
.rdp-result{background:var(--rdp-tool-soft);border-color:var(--rdp-tool-line)}
.rdp-result .rdp-eyebrow{color:var(--rdp-tool)}
.rdp-call{background:var(--rdp-call-soft);border-color:var(--rdp-call-line)}
.rdp-call .rdp-eyebrow{color:var(--rdp-call)}
.rdp-call .rdp-name{font-family:var(--rdp-mono);font-weight:700;font-size:12.5px;color:var(--rdp-call);letter-spacing:0;text-transform:none}
.rdp-system{background:var(--rdp-sys-soft);border-color:transparent}
details.rdp-block>summary{cursor:pointer;list-style:none}
details.rdp-block>summary::-webkit-details-marker{display:none}
details.rdp-block>summary .rdp-eyebrow{margin-bottom:0}
details.rdp-block[open]>summary .rdp-eyebrow{margin-bottom:6px}
details.rdp-block>summary .rdp-eyebrow::after{content:" ▸";opacity:.6}
details.rdp-block[open]>summary .rdp-eyebrow::after{content:" ▾"}
.rdp-cut{font-family:var(--rdp-mono);font-size:10.5px;color:var(--rdp-warn);margin-top:6px}
.rdp-images{display:flex;flex-wrap:wrap;gap:8px;margin-top:2px}
.rdp-images figure{margin:0;display:flex;flex-direction:column;gap:3px}
.rdp-images img{width:200px;max-width:100%;border:1px solid var(--rdp-line);border-radius:5px;cursor:zoom-in;background:#fff;display:block}
.rdp-images figcaption{font-family:var(--rdp-mono);font-size:10px;color:var(--rdp-muted)}
.rdp-tools{font-size:12px;color:var(--rdp-muted);line-height:1.7}
.rdp-tools code{font-family:var(--rdp-mono);font-size:11.5px;background:var(--rdp-raised);border:1px solid var(--rdp-line);border-radius:4px;padding:0 5px;margin:0 4px 4px 0;display:inline-block;color:var(--rdp-ink)}
.rdp-empty{color:var(--rdp-muted);font-size:13px;padding:14px 2px}
dialog.rdp-lightbox{border:0;padding:0;background:transparent;max-width:96vw;max-height:96vh}
dialog.rdp-lightbox::backdrop{background:rgba(10,12,16,.85)}
dialog.rdp-lightbox img{max-width:96vw;max-height:92vh;object-fit:contain;background:#fff;border-radius:6px;cursor:zoom-out}
"""

RAW_PANEL_SCRIPT = r"""
(function(){
const ROLE={system:'SYSTEM',user:'USER',assistant:'AGENT',tool:'TOOL'};
const STR={
  en:{
    trunc:(n)=>'Truncated · original '+n+' chars, see agent.jsonl for full text',
    shotAlt:'Original screenshot',
    chars:(n)=>n+' chars',
    sys:'System prompt · ',
    think:'Reasoning · ',
    toolOut:'Tool output · ',
    toolCall:'Tool call ',
    shot:'Screenshot ',
    empty:'(empty message)',
    refresh:'Refresh',
    dl:'Download agent.jsonl',
    reading:'Reading raw messages…',
    fail:'Load failed',
    none:'No raw messages',
    noneDesc:'This trial has no raw message log yet (sidecar/agent.jsonl).',
    heading:'Model raw I/O',
    convs:'conversations',
    turns:'turns',
    calls:'tool calls',
    shots:'screenshots',
    size:'file size',
    emptyFile:'Raw message file is empty.',
    convList:'Conversations',
    convTitle:'Conversations',
    convStat:(a,c,i)=>a+' turns · '+c+' calls'+(i?' · '+i+' img':''),
    loadingConv:'Loading conversation…',
    convFail:'Load failed: ',
    availTools:'Available tools · ',
  },
  zh:{
    trunc:(n)=>'已截断 · 原文 '+n+' 字符，完整内容见 agent.jsonl',
    shotAlt:'截图原图',
    chars:(n)=>n+' 字符',
    sys:'系统提示词 · ',
    think:'思考过程 · ',
    toolOut:'工具返回 · ',
    toolCall:'调用工具 ',
    shot:'截图 ',
    empty:'（空消息）',
    refresh:'刷新',
    dl:'下载 agent.jsonl',
    reading:'正在读取原始消息…',
    fail:'读取失败',
    none:'没有原始消息',
    noneDesc:'这个 Trial 还没有原始消息记录（sidecar/agent.jsonl）。',
    heading:'模型原始输入输出',
    convs:'段对话',
    turns:'轮回复',
    calls:'次工具调用',
    shots:'张截图',
    size:'文件大小',
    emptyFile:'原始消息文件为空。',
    convList:'对话列表',
    convTitle:'对话',
    convStat:(a,c,i)=>a+' 轮 · '+c+' 次调用'+(i?' · '+i+' 图':''),
    loadingConv:'正在加载对话…',
    convFail:'读取失败：',
    availTools:'可用工具 · ',
  },
};
const L=()=>STR[document.documentElement.getAttribute('data-lang')==='zh'?'zh':'en'];
const state={base:null,index:null,error:null,loading:false,selected:0,conversations:{},loadingConv:null};
function el(tag,cls,text){const n=document.createElement(tag);if(cls)n.className=cls;if(text!=null)n.textContent=text;return n}
function fmt(n){return n==null?'—':Number(n).toLocaleString()}
function when(s){if(!s)return '';const d=new Date(s);return isNaN(d)?s:d.toLocaleString()}
async function get(name){
  const r=await fetch(state.base+'/'+name,{cache:'no-store'});
  if(!r.ok){let m='HTTP '+r.status;try{m=(await r.json()).detail||m}catch{}throw Error(m)}
  return r.json();
}
function cut(box,text){if(text.full)box.appendChild(el('div','rdp-cut',L().trunc(fmt(text.full))))}
function block(cls,label,text,{open=true,mono=true,collapsible=false}={}){
  const box=el(collapsible?'details':'div','rdp-block '+cls);
  if(collapsible){box.open=open;const s=el('summary');s.appendChild(el('span','rdp-eyebrow',label));box.appendChild(s)}
  else box.appendChild(el('span','rdp-eyebrow',label));
  const body=el(mono?'pre':'p',mono?null:'rdp-text',text.t||'');box.appendChild(body);cut(box,text);return box;
}
function lightbox(src){
  const d=el('dialog','rdp-lightbox'),img=el('img');img.src=src;img.alt=L().shotAlt;
  d.appendChild(img);d.addEventListener('click',()=>{d.close();d.remove()});document.body.appendChild(d);d.showModal();
}
function chars(text){return L().chars(fmt(text.full||(text.t||'').length))}
function turnView(turn,i,shots){
  const t=L(),role=turn.role||'?',row=el('div','rdp-turn '+role),gutter=el('div','rdp-gutter'),body=el('div','rdp-body');
  gutter.appendChild(el('span','rdp-role',ROLE[role]||role.toUpperCase()));gutter.appendChild(el('span','rdp-idx','#'+(i+1)));
  row.appendChild(gutter);row.appendChild(body);
  const text=turn.text||{t:''};
  if(role==='system'){if(text.t)body.appendChild(block('rdp-system',t.sys+chars(text),text,{collapsible:true,open:false}))}
  else{
    if(turn.reasoning)body.appendChild(block('rdp-think',t.think+chars(turn.reasoning),turn.reasoning,{collapsible:true,open:false,mono:false}));
    if(text.t){
      if(role==='tool')body.appendChild(block('rdp-result',t.toolOut+chars(text),text,{collapsible:(text.full||text.t.length)>1200,open:true}));
      else{const p=el('p','rdp-text',text.t);body.appendChild(p);cut(body,text)}
    }
    for(const call of turn.calls||[]){
      const box=el('div','rdp-block rdp-call'),head=el('span','rdp-eyebrow',t.toolCall);
      head.appendChild(el('span','rdp-name',call.name));box.appendChild(head);
      box.appendChild(el('pre',null,call.args.t||''));cut(box,call.args);body.appendChild(box);
    }
  }
  if(turn.images?.length){
    const films=el('div','rdp-images');
    turn.images.forEach(name=>{const n=++shots.count,fig=el('figure'),img=el('img');img.loading='lazy';img.alt=t.shot+n;img.src=state.base+'/'+name;
      img.addEventListener('click',()=>lightbox(img.src));fig.appendChild(img);fig.appendChild(el('figcaption',null,t.shot+n));films.appendChild(fig)});
    body.appendChild(films);
  }
  if(!body.childNodes.length)body.appendChild(el('span','rdp-empty',t.empty));
  return row;
}
function render(host){
  const t=L();
  host.replaceChildren();
  const bar=el('div','rdp-bar'),meta=el('div','rdp-meta');bar.appendChild(meta);
  const refresh=el('button','theme-toggle',t.refresh);refresh.type='button';refresh.disabled=state.loading;
  refresh.addEventListener('click',()=>load(host,true));bar.appendChild(refresh);
  const dl=el('a','theme-toggle',t.dl);dl.href=state.base+'/agent.jsonl';dl.download='agent.jsonl';bar.appendChild(dl);
  host.appendChild(bar);
  meta.appendChild(el('span','rdp-eyebrow','Raw data · agent.jsonl'));
  if(state.loading&&!state.index){meta.appendChild(el('b',null,t.reading));return}
  if(state.error){meta.appendChild(el('b',null,t.fail));host.appendChild(el('p','rdp-empty',state.error));return}
  const index=state.index;
  if(!index?.available){meta.appendChild(el('b',null,t.none));host.appendChild(el('p','rdp-empty',t.noneDesc));dl.remove();return}
  const convs=index.conversations;
  meta.appendChild(el('b',null,t.heading));
  const tally=el('div','rdp-tally');
  const sum=k=>convs.reduce((n,c)=>n+(c[k]||0),0);
  for(const [v,l] of [[convs.length,t.convs],[sum('assistant_turns'),t.turns],[sum('tool_calls'),t.calls],[sum('images'),t.shots],[(index.bytes/1048576).toFixed(1)+' MB',t.size]]){
    const d=el('div');d.appendChild(el('b',null,typeof v==='number'?fmt(v):v));d.appendChild(el('span',null,l));tally.appendChild(d);
  }
  meta.appendChild(tally);
  if(!convs.length){host.appendChild(el('p','rdp-empty',t.emptyFile));return}
  const grid=el('div','rdp'),list=el('nav','rdp-list');list.setAttribute('aria-label',t.convList);
  list.appendChild(el('span','rdp-eyebrow',t.convTitle));
  convs.forEach((c,i)=>{
    const b=el('button','rdp-conv');b.type='button';b.setAttribute('aria-current',String(i===state.selected));
    const who=c.principal&&c.principal!=='agent'?c.principal:'agent';
    b.appendChild(el('b',null,(i+1)+'. '+who+(c.model?' · '+c.model:'')));
    b.appendChild(el('span',null,t.convStat(fmt(c.assistant_turns),fmt(c.tool_calls),c.images?fmt(c.images):'')));
    if(c.created_at)b.appendChild(el('span',null,when(c.created_at)));
    b.addEventListener('click',()=>selectConv(host,i));list.appendChild(b);
  });
  grid.appendChild(list);
  const stream=el('div','rdp-stream'),conv=state.conversations[state.selected];
  if(!conv)stream.appendChild(el('p','rdp-empty',t.loadingConv));
  else if(conv.error)stream.appendChild(el('p','rdp-empty',t.convFail+conv.error));
  else{
    if(conv.tools?.length){
      const d=el('details','rdp-block'),s=el('summary');s.appendChild(el('span','rdp-eyebrow',t.availTools+conv.tools.length));d.appendChild(s);
      const tl=el('div','rdp-tools');for(const name of conv.tools)tl.appendChild(el('code',null,name));d.appendChild(tl);stream.appendChild(d);
    }
    const shots={count:0};conv.turns.forEach((tr,i)=>stream.appendChild(turnView(tr,i,shots)));
  }
  grid.appendChild(stream);host.appendChild(grid);
}
async function selectConv(host,i){
  state.selected=i;render(host);
  if(state.conversations[i]||state.loadingConv===i)return;
  state.loadingConv=i;
  try{state.conversations[i]=await get('agent-view-'+i+'.json')}catch(e){state.conversations[i]={error:e.message}}
  state.loadingConv=null;render(host);
}
async function load(host,force){
  if(state.loading)return;
  if(force){state.index=null;state.conversations={};state.error=null}
  state.loading=true;render(host);
  try{state.index=await get('agent-view.json')}catch(e){state.error=e.message}
  state.loading=false;render(host);
  if(state.index?.conversations?.length&&!state.conversations[state.selected])selectConv(host,Math.min(state.selected,state.index.conversations.length-1));
}
window.LifeWorldRawPanel={mount(host,base){
  if(state.base!==base){state.base=base;state.index=null;state.conversations={};state.selected=0;state.error=null}
  if(state.index){render(host);return}
  load(host,false);
}};
})();
"""
