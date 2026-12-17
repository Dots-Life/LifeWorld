"""Shared page shell for the local LifeWorld platform: palette, theme, header.

The palette and header come from the LifeWorld operator portal; the local
platform keeps four workspaces (runs, experiment submission, evaluation board,
model configuration) and has no accounts.
"""

from .i18n import NAV_ITEMS, js_bundle, normalize_lang, t

THEME_SCRIPT = r"""<script>
(function(){
  const root=document.documentElement,key='lw-theme';
  function read(){try{return localStorage.getItem(key)==='dark'?'dark':'light'}catch(_){return 'light'}}
  function isZh(){return root.getAttribute('data-lang')==='zh'}
  function sync(){
    const dark=root.getAttribute('data-theme')==='dark',zh=isZh();
    const label=dark?(zh?'浅色':'Light'):(zh?'深色':'Dark');
    const tip=dark?(zh?'切换为浅色主题':'Switch to light theme'):(zh?'切换为深色主题':'Switch to dark theme');
    document.querySelectorAll('[data-theme-toggle]').forEach(button=>{
      button.textContent=label;
      button.setAttribute('aria-label',tip);
      button.setAttribute('title',tip);
      button.setAttribute('aria-pressed',String(dark));
    });
  }
  function apply(value,persist){
    const theme=value==='dark'?'dark':'light';root.setAttribute('data-theme',theme);
    if(persist){try{localStorage.setItem(key,theme)}catch(_){}}
    sync();
  }
  function toggle(){apply(root.getAttribute('data-theme')==='dark'?'light':'dark',true)}
  window.LifeWorldTheme=Object.freeze({set:value=>apply(value,true),toggle,sync});
  apply(read(),false);
  document.addEventListener('DOMContentLoaded',sync,{once:true});
  document.addEventListener('click',event=>{if(event.target.closest?.('[data-theme-toggle]'))toggle()});
  window.addEventListener('storage',event=>{if(event.key===key||event.key===null)apply(read(),false)});
})();
</script>"""

LANG_SCRIPT = r"""<script>
(function(){
  const root=document.documentElement,key='lw-lang',cookieName='lw_lang';
  function current(){return root.getAttribute('data-lang')==='zh'?'zh':'en'}
  function set(lang){
    const next=lang==='zh'?'zh':'en';
    document.cookie=cookieName+'='+next+'; path=/; max-age=31536000; SameSite=Lax';
    try{localStorage.setItem(key,next)}catch(_){}
    const url=new URL(location.href);
    url.searchParams.delete('lang');
    location.href=url.toString();
  }
  function toggle(){set(current()==='zh'?'en':'zh')}
  window.LifeWorldLang=Object.freeze({current,set,toggle});
  document.addEventListener('click',event=>{if(event.target.closest?.('[data-lang-toggle]'))toggle()});
})();
</script>"""

SHELL_STYLE = r"""
:root,[data-theme="light"]{
  color-scheme:light;--lw-topbar-height:78px;
  --lw-bg:#f3f2ee;--lw-surface:#ffffff;--lw-surface-muted:#eeefeb;--lw-border:#d5d9d2;
  --lw-text:#26312b;--lw-muted:#616e65;--lw-subtle:#6b776f;
  --lw-accent:#196b58;--lw-accent-soft:#e3f1e9;--lw-accent-strong:#145744;--lw-on-accent:#ffffff;
  --lw-primary:#196b58;--lw-primary-hover:#115442;--lw-focus:#67a992;
  --lw-success:#22774f;--lw-success-bg:#edf7f1;--lw-success-border:#bbdac8;
  --lw-warning:#8c611e;--lw-warning-bg:#fff7e6;--lw-warning-border:#e6d1a8;
  --lw-danger:#b13732;--lw-danger-bg:#fff0ee;--lw-danger-border:#e5bdb9;
  --lw-task:#715592;--lw-task-bg:#f6f3fb;--lw-task-border:#dbd1ea;
  --lw-code-bg:#f7f8f5;--lw-code-text:#293b31;--lw-header-bg:#ffffffef;
  --lw-library-bg:#e7ebe4;--lw-library-selected:#ffffff;
  --lw-software:#555ca5;--lw-software-bg:#efeffa;--lw-software-border:#d7d8ed;
  --lw-records:#8b632d;--lw-records-bg:#faf2e4;--lw-records-border:#e6d6b8;
  --lw-shadow:0 5px 18px #26312b0a,0 1px 3px #26312b08;--lw-backdrop:#16251d60;
  --bg:var(--lw-bg);--panel:var(--lw-surface);--panel-2:var(--lw-surface-muted);--line:var(--lw-border);
  --ink:var(--lw-text);--text:var(--lw-text);--muted:var(--lw-muted);--dim:var(--lw-subtle);
  --accent:var(--lw-accent);--mint:var(--lw-accent);--mint-dim:var(--lw-accent-strong);
  --amber:var(--lw-warning);--red:var(--lw-danger);--blue:var(--lw-accent);--radius:12px;
}
:root[data-theme="dark"]{
  color-scheme:dark;
  --lw-bg:#181b1d;--lw-surface:#282e30;--lw-surface-muted:#343d3e;--lw-border:#515d5d;
  --lw-text:#edf1eb;--lw-muted:#b7c4b9;--lw-subtle:#9fad9f;
  --lw-accent:#94d8b6;--lw-accent-soft:#304d3e;--lw-accent-strong:#b3e8c9;--lw-on-accent:#ffffff;
  --lw-primary:#227653;--lw-primary-hover:#2c8b64;--lw-focus:#8bc9aa;
  --lw-success:#8bd6ad;--lw-success-bg:#19352d;--lw-success-border:#33594a;
  --lw-warning:#e7c078;--lw-warning-bg:#392e1c;--lw-warning-border:#635133;
  --lw-danger:#ffaca3;--lw-danger-bg:#3d272a;--lw-danger-border:#6c4549;
  --lw-task:#c4b0e3;--lw-task-bg:#25243c;--lw-task-border:#484160;
  --lw-code-bg:#141a1b;--lw-code-text:#e0e9df;--lw-header-bg:#202729ef;
  --lw-library-bg:#202929;--lw-library-selected:#3d4d49;
  --lw-software:#b9bdf4;--lw-software-bg:#303449;--lw-software-border:#555b7b;
  --lw-records:#e8c085;--lw-records-bg:#393123;--lw-records-border:#645439;
  --lw-shadow:0 5px 22px #00000030,0 1px 3px #00000025;--lw-backdrop:#050a0799;
}
.lw-topbar{display:flex;align-items:center;gap:20px;flex-wrap:wrap;padding:15px 24px;border-bottom:1px solid var(--lw-border);background:var(--lw-header-bg);color:var(--lw-text);position:sticky;top:0;z-index:200;backdrop-filter:blur(10px);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",sans-serif}
.lw-brand{display:flex;align-items:center;gap:10px;text-decoration:none;color:var(--lw-text);font-size:18px;font-weight:750;letter-spacing:.2px;white-space:nowrap}.lw-dot{width:10px;height:10px;border-radius:50%;background:var(--lw-accent)}
.lw-nav{display:flex;align-items:center;gap:8px;min-width:0;overflow:visible;scrollbar-width:thin}.lw-nav-group{position:relative;display:flex;align-items:center;flex:none}.lw-nav-children{display:none;position:absolute;top:100%;left:-1px;z-index:30;min-width:max-content;flex-direction:column;align-items:stretch;gap:2px;padding:6px;border:1px solid var(--lw-border);border-top:0;border-radius:0 0 10px 10px;background:var(--lw-surface);box-shadow:var(--lw-shadow)}.lw-nav-group:hover>.lw-nav-children,.lw-nav-group:focus-within>.lw-nav-children{display:flex}.lw-nav a{color:var(--lw-muted);text-decoration:none;padding:6px 10px;border-radius:7px;font-size:13px;white-space:nowrap;transition:background .15s,color .15s}.lw-nav-children a{text-align:left}.lw-nav a:hover,.lw-nav a[aria-current="page"]{background:var(--lw-accent-soft);color:var(--lw-accent)}
[data-admin-link][hidden]{display:none!important}.lw-spacer{flex:1}.lw-topbar .who{font-size:13px;color:var(--lw-muted)}
.lw-topbar .btn{display:inline-flex;align-items:center;justify-content:center;margin:0;text-decoration:none;font:500 12px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",sans-serif;padding:6px 10px;color:var(--lw-text);border:1px solid var(--lw-border);border-radius:7px;background:transparent;cursor:pointer;white-space:nowrap;transform:none}
.lw-topbar .btn:hover{background:var(--lw-surface-muted);border-color:var(--lw-accent)}
.lw-topbar .chip{font-size:11px;color:var(--lw-muted);border:1px solid var(--lw-border);background:var(--lw-surface-muted);border-radius:999px;padding:2px 8px;white-space:nowrap}.lw-topbar .hidden{display:none!important}
button:focus-visible,a:focus-visible,input:focus-visible,input[type=text]:focus-visible,select:focus-visible,summary:focus-visible,textarea:focus-visible{outline:3px solid var(--lw-focus);outline-offset:3px}
@media(max-width:900px){.lw-topbar{gap:10px}.lw-nav{order:4;width:100%;padding-bottom:2px;flex-wrap:wrap}.lw-nav-group{flex:none}.lw-topbar .who{max-width:140px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.lw-topbar .lw-spacer{display:none}.lw-lang-toggle{margin-left:auto}}

/* Operator workspaces share a neutral canvas; color marks purpose, not every surface. */
.lw-topbar{box-shadow:0 2px 12px #18291d08;min-height:72px;gap:16px;padding:14px 28px}
.lw-brand{font-size:19px;letter-spacing:.25px}.lw-dot{width:24px;height:24px;border-radius:7px;background:var(--lw-primary);box-shadow:inset 0 0 0 5px var(--lw-accent-soft)}
.lw-nav{gap:5px;margin-left:5px;padding:4px;border:1px solid var(--lw-border);border-radius:10px;background:var(--lw-surface-muted)}
.lw-nav a{padding:7px 13px;font-size:13px;font-weight:550;border:1px solid transparent}
.lw-nav a[aria-current=page],.lw-nav-group[data-section-current]>a{background:var(--lw-surface);border-color:var(--lw-border);box-shadow:0 1px 4px #1b2b2010;color:var(--lw-text)}
.lw-topbar .chip{display:none}.lw-topbar .who{font-size:12px}.lw-topbar .btn{border-color:transparent;color:var(--lw-muted)}
body[data-workspace] main{padding-top:30px}body[data-workspace] h1{font-size:29px;letter-spacing:-.6px;font-weight:700}
body[data-workspace] :is(input[type=text],input[type=password],input[type=search],select,textarea){background:var(--lw-code-bg);border-color:var(--lw-border);accent-color:var(--lw-primary)}
body[data-workspace] :is(input[type=text],input[type=password],input[type=search],select,textarea):focus{background:var(--lw-surface)}
body[data-workspace] :is(.panel,.mode-section,.claimed-panel){box-shadow:var(--lw-shadow)}
body[data-workspace] :is(.primary,.btn.primary){box-shadow:0 2px 3px #1a372c14;font-weight:600}
body[data-workspace] :is(.hint,.sub,.muted){line-height:1.75}
body[data-workspace=software] .page-heading{border-bottom:1px solid var(--lw-border);padding-bottom:22px;margin-bottom:22px}
body[data-workspace=software] .library{border:1px solid var(--lw-border);border-radius:12px;box-shadow:none}
body[data-workspace=software] .library-head{border-bottom:1px solid var(--lw-border);padding-bottom:12px;margin-bottom:9px}
body[data-workspace=software] .package.selected{background:var(--lw-library-selected);border-color:var(--lw-software-border);box-shadow:inset 3px 0 var(--lw-software),0 2px 5px #23352608}
body[data-workspace=software] .package-context{border-top:4px solid var(--lw-software);background:var(--lw-surface);padding:24px}
body[data-workspace=software] .package-heading .badge{background:var(--lw-software-bg);color:var(--lw-software)}
body[data-workspace=software] .workspace-tabs{margin-top:18px;padding:0;gap:8px;border:0}
body[data-workspace=software] .workspace-tabs button{border:1px solid var(--lw-border);border-radius:7px;padding:9px 17px;background:var(--lw-surface-muted)}
body[data-workspace=software] .workspace-tabs button[aria-selected=true]{background:var(--lw-surface);color:var(--lw-software);border-color:var(--lw-software-border);box-shadow:inset 0 -2px var(--lw-software)}
body[data-workspace=software] .work-pane{margin-top:14px}body[data-workspace=software] .version-summary{border-left:3px solid var(--lw-software-border);background:var(--lw-code-bg)}
body[data-workspace=software] .pane-heading .section-icon{background:var(--lw-software-bg);color:var(--lw-software)}
body[data-workspace=software] #sourcePromotion{border-top:3px solid var(--lw-warning);box-shadow:none}
body[data-workspace=task] main{max-width:1450px}
body[data-workspace=task] :is(.task-select,.task-compose,.task-results){box-shadow:var(--lw-shadow);margin:24px 0;border-radius:13px}
body[data-workspace=task] .task-select{border-top:4px solid var(--lw-task);background:var(--lw-task-bg)}
body[data-workspace=task] .task-select h2{color:var(--lw-task);font-size:18px}
body[data-workspace=task] .task-select select{min-width:min(360px,100%);flex:1;background:var(--lw-surface)}
body[data-workspace=task] .task-select input[type=file]{font-size:12px;max-width:255px}
body[data-workspace=task] .task-compose{border-top:4px solid var(--lw-task);background:var(--lw-surface);padding:28px}
body[data-workspace=task] .task-compose>.row:first-child{padding-bottom:14px;margin-bottom:14px;border-bottom:1px solid var(--lw-border)}
body[data-workspace=task] .task-compose h2{font-size:20px;margin:0}
body[data-workspace=task] .task-compose>.grid>div{background:var(--lw-surface-muted);border:1px solid var(--lw-border);padding:6px 16px 12px;border-radius:9px}
body[data-workspace=task] #instruction{border-left:3px solid var(--lw-task);background:var(--lw-code-bg);padding:16px;line-height:1.8;min-height:180px}
body[data-workspace=task] #composition{background:var(--lw-code-bg);border:1px solid var(--lw-border);border-radius:10px;padding:18px 20px;margin:25px 0}
body[data-workspace=task] #composition>summary{color:var(--lw-task);font-size:15px}
body[data-workspace=task] #composition h3{border-top:1px solid var(--lw-border);padding-top:20px;margin-top:20px}
body[data-workspace=task] #composition table{background:var(--lw-surface);border:1px solid var(--lw-border);border-radius:7px;font-size:12px;margin:16px 0}
body[data-workspace=task] #composition th{background:var(--lw-surface-muted);font-weight:550;color:var(--lw-muted)}
body[data-workspace=task] #composition td{padding:13px 10px}body[data-workspace=task] #composition tr:last-child td{border-bottom:0}
body[data-workspace=task] #composition>details{background:var(--lw-surface);border:1px solid var(--lw-border);border-radius:8px;padding:13px}
body[data-workspace=task] .actions{border-color:var(--lw-task-border);border-left:4px solid var(--lw-task);bottom:12px;box-shadow:0 6px 24px #111b2420;padding:13px 18px;z-index:4}
body[data-workspace=task] #dirty{font-size:12px;color:var(--lw-task)}
body[data-workspace=task] .task-results{border-top:4px solid var(--lw-success);background:var(--lw-surface)}
body[data-workspace=task] .task-results>h2{color:var(--lw-success);font-size:18px}
body[data-workspace=task] .run{border:1px solid var(--lw-border);border-left:3px solid var(--lw-success-border);border-radius:8px;padding:16px;margin:12px 0;background:var(--lw-code-bg)}
body[data-workspace=task] .run button{font-size:12px;margin-right:7px}
body[data-workspace=evaluate] .evaluation-heading{padding:0 0 22px;border-bottom:1px solid var(--lw-border)}
body[data-workspace=evaluate] .eyebrow{color:var(--lw-accent);font-size:10px;letter-spacing:1.4px}
body[data-workspace=evaluate] .mode-heading h2{color:var(--lw-text);font-size:21px}
body[data-workspace=evaluate] .agent-zone{border-top:4px solid var(--lw-task);background:var(--lw-task-bg)}
body[data-workspace=evaluate] .manual-zone{border-top:4px solid var(--lw-success);background:var(--lw-success-bg)}
body[data-workspace=evaluate] .agent-icon{background:var(--lw-task);color:var(--lw-on-accent)}
body[data-workspace=evaluate] .manual-icon{background:var(--lw-success);color:var(--lw-on-accent)}
body[data-workspace=evaluate] .mode-section>.sub{margin:12px 0 18px}
body[data-workspace=evaluate] .claimed-panel{border-top:4px solid var(--lw-records);background:var(--lw-records-bg)}
body[data-workspace=evaluate] .claimed-panel .mode-heading h2{font-size:17px;color:var(--lw-records)}
body[data-workspace=evaluate] :is(.card,.pod-item){background:var(--lw-surface);border:1px solid var(--lw-border);box-shadow:0 2px 8px #1e292006}
body[data-workspace=evaluate] .card::before{background:var(--lw-border)}
body[data-workspace=evaluate] .mode-empty{background:var(--lw-surface);color:var(--lw-muted);padding:26px;border-color:var(--lw-border);font-size:12px}
body[data-workspace=evaluate] .claimable-section{border-color:var(--lw-success-border)}
body[data-workspace=evaluate] .run-filters{margin:0 0 14px}
body[data-workspace=evaluate] #viewLogin .panel{border-top:4px solid var(--lw-accent);box-shadow:var(--lw-shadow)}
body[data-workspace=records] .lw-topbar{border-bottom:3px solid var(--lw-records-border)}
body[data-workspace=records] :is(.sidebar,.side){border-right:1px solid var(--lw-border)}
/* Learning panels separate directory, source, and commentary even in dark mode. */
body[data-workspace] .ae{border-color:var(--lw-border);box-shadow:var(--lw-shadow);background:var(--lw-surface)}
body[data-workspace] .ae-summary{background:var(--lw-code-bg)}
body[data-workspace=software] .ae-mark{background:var(--lw-software-bg);color:var(--lw-software);border-color:var(--lw-software-border)}
body[data-workspace=task] .ae-mark{background:var(--lw-task-bg);color:var(--lw-task);border-color:var(--lw-task-border)}
body[data-workspace] .ae-sidebar{background:var(--lw-library-bg)}
body[data-workspace] .ae-explanation{background:var(--lw-records-bg)}
body[data-workspace] .ae-edit{background:var(--lw-surface);border-left:2px solid var(--lw-records-border)}
body[data-workspace] .ae-note{background:var(--lw-surface);border-color:var(--lw-records-border)}
body[data-workspace] .ae-note[aria-pressed=true]{background:var(--lw-surface);border-color:var(--lw-records);box-shadow:inset 3px 0 var(--lw-records)}
body[data-workspace] .ae-node-role{font-size:11px}body[data-workspace] .ae-side-head{padding-top:14px}
@media(max-width:760px){.lw-topbar{padding:12px 14px;gap:10px}.lw-topbar .who{display:none}.lw-nav{order:3;width:100%;margin:0;overflow:auto}.lw-nav a{flex:1;text-align:center;padding:6px;font-size:12px}body[data-workspace] main{padding-top:22px}body[data-workspace] h1{font-size:25px}body[data-workspace=task] .task-compose{padding:18px}body[data-workspace=task] #composition{padding:13px}.ae-links{gap:7px}}
@media(prefers-reduced-motion:reduce){.lw-nav a,body[data-workspace] .btn,body[data-workspace] .card{transition:none}body[data-workspace] .btn:hover,body[data-workspace] .card:hover{transform:none}}
.lw-topbar .lw-help-link{padding:7px 10px;border:1px dashed var(--lw-border);border-radius:7px}.lw-topbar .lw-help-link:hover{background:var(--lw-records-bg);border-color:var(--lw-records-border)}
body[data-workspace] .ae-step[aria-current=step] b{background:var(--lw-primary);color:var(--lw-on-accent)}
[data-theme=dark] body[data-workspace=evaluate] .agent-icon{background:var(--lw-task-bg);color:var(--lw-task);border:1px solid var(--lw-task-border)}
[data-theme=dark] body[data-workspace=evaluate] .manual-icon{background:var(--lw-success-bg);color:var(--lw-success);border:1px solid var(--lw-success-border)}
body[data-workspace=records] .stats-bar{border-top:3px solid var(--lw-records);background:var(--lw-surface);box-shadow:var(--lw-shadow)}
body[data-workspace=records] .topnav{background:var(--lw-records-bg);box-shadow:none;border-bottom:1px solid var(--lw-records-border)}
body[data-workspace=records] .topnav::after{display:none}body[data-workspace=records] .topnav .title{background:none;-webkit-text-fill-color:var(--lw-records);color:var(--lw-records)}
@media(max-width:700px){body[data-workspace=records] .content{padding:16px;max-width:100%}body[data-workspace=records] .grid{grid-template-columns:minmax(0,1fr)}body[data-workspace=records] .card{min-width:0;overflow-wrap:anywhere}body[data-workspace=records] .folder-c{margin-left:10px;padding-left:8px}body[data-workspace=records] .stats-bar{padding:14px;gap:18px}body[data-workspace=records] .topnav{padding:12px 14px;gap:8px;flex-wrap:wrap}body[data-workspace=records] .folder-h{min-width:0;flex-wrap:wrap}body[data-workspace=records] .folder-h .fname{overflow-wrap:anywhere;max-width:calc(100% - 55px)}}
/* The source example and the production workspace are separate sibling panels. */
body[data-workspace] .authoring-workspace{padding:24px;margin:24px 0 32px;border:1px solid var(--lw-border);border-radius:14px;background:var(--lw-surface-muted);box-shadow:var(--lw-shadow)}
body[data-workspace] .authoring-workspace-head{display:flex;justify-content:space-between;align-items:center;gap:20px;padding:0 0 20px;border-bottom:1px solid var(--lw-border);margin-bottom:22px}
body[data-workspace] .authoring-workspace-head h2{margin:0;font-size:20px;color:var(--lw-text)}
body[data-workspace] .authoring-workspace-head p{margin:5px 0 0;color:var(--lw-muted);font-size:12px}
body[data-workspace=software] #softwareWorkspace{border-top:4px solid var(--lw-software)}
body[data-workspace=task] #taskWorkspace{border-top:4px solid var(--lw-task)}
body[data-workspace=task] #taskWorkspace>.task-select{margin-top:0}
body[data-workspace=task] .run-history{border:1px solid var(--lw-border);background:var(--lw-code-bg);border-radius:9px;padding:14px 16px;margin:18px 0 0}
body[data-workspace=task] .run-history>summary{display:flex;align-items:center;gap:10px;font-size:14px}
body[data-workspace=task] .run-history>summary:before{content:'▸';color:var(--lw-muted)}
body[data-workspace=task] .run-history[open]>summary:before{content:'▾'}
body[data-workspace=task] .run-heading{display:flex;justify-content:space-between;align-items:start;gap:12px}
body[data-workspace=task] .run-heading strong{overflow-wrap:anywhere}
body[data-workspace=task] .run-fields{display:flex;flex-wrap:wrap;gap:14px 28px;margin:14px 0;font-size:12px}
body[data-workspace=task] .run-field{min-width:100px;max-width:100%}
body[data-workspace=task] .run-field dt{color:var(--lw-muted);font-size:11px;margin-bottom:3px}
body[data-workspace=task] .run-field dd{margin:0;color:var(--lw-text);overflow-wrap:anywhere}
body[data-workspace=task] .task-run-entry{border:1px solid var(--lw-border);border-left:3px solid var(--lw-task-border);background:var(--lw-surface);padding:16px;border-radius:7px;margin-top:16px}
body[data-workspace=task] .task-run-entry h4{font-size:14px;margin:0;overflow-wrap:anywhere}
body[data-workspace=task] #currentRun>p{color:var(--lw-muted);font-size:12px;margin:8px 0}
body[data-workspace=evaluate] .preview-card-heading{display:flex;align-items:start;gap:10px}
body[data-workspace=evaluate] .preview-card-heading .preview-title{flex:1}
body[data-workspace=evaluate] .run-dismiss{padding:0 8px;min-width:29px;min-height:29px;line-height:27px;flex-shrink:0;margin:-4px -5px 0 0;font-size:17px;color:var(--lw-muted)}
body[data-workspace=evaluate] .run-dismiss[hidden]{display:none}
body[data-workspace=evaluate] .dashboard-hidden{border-style:dashed}
body[data-workspace=evaluate] .dashboard-hidden .run-dismiss{font-size:12px}
body[data-workspace=evaluate] .run-filters{justify-content:space-between;gap:10px}
@media(max-width:760px){body[data-workspace] .authoring-workspace{padding:16px 12px}body[data-workspace] .authoring-workspace-head{flex-direction:column;align-items:stretch;gap:14px}body[data-workspace=task] .run-fields{gap:12px 18px}body[data-workspace=task] .run-heading{flex-wrap:wrap}}
body[data-workspace=evaluate] .archived-reviews{border-top:1px solid var(--lw-success-border);margin-top:24px;padding-top:16px}
body[data-workspace=evaluate] .archived-review-row{background:var(--lw-surface);border:1px solid var(--lw-border);border-radius:8px;padding:15px;margin-top:10px;display:flex;gap:10px;align-items:center;flex-wrap:wrap}
body[data-workspace=evaluate] .archived-review-row strong{flex:1;min-width:200px;overflow-wrap:anywhere}
body[data-workspace=evaluate] .archived-review-row .hint{flex-basis:100%}
body[data-workspace=evaluate] #reviewState{padding:12px;background:var(--lw-surface-muted);border-radius:8px;color:var(--lw-muted)}
body[data-workspace=evaluate] #viewReview fieldset{background:var(--lw-surface);padding:20px}
body[data-workspace=evaluate] #completionReport{width:100%;min-height:115px;line-height:1.7}
.vm-embedded .lw-topbar,.vm-embedded #btnLeave,.vm-embedded #btnLogout{display:none!important}.vm-embedded main{max-width:none;margin:0;padding:12px!important}.vm-embedded #viewConsole{width:100%}.vm-embedded .reviewwrap{max-width:960px}.vm-readonly #keyboardSink,.vm-readonly #focusHint,.vm-readonly #stageKeys,.vm-readonly .console>.side,.vm-readonly #consoleGrid>div:nth-child(2){display:none!important}.vm-readonly #stageWrap{pointer-events:none}.vm-readonly #consoleGrid{grid-template-columns:1fr}.vm-embedded #reviewTools,.vm-embedded #btnReview,.vm-embedded #btnSkipReview{display:none!important}
.vm-review-editing #btnReview{display:block!important}.vm-review-editing #reviewTools{display:flex!important}.vm-review-editing #btnReviewReturn{display:none!important}
.vm-embedded #btnPreviewConsoleLogs{display:none!important}.vm-embedded #vmTools{justify-content:flex-end;margin-bottom:10px}.vm-embedded #vmDiagnostics{margin:8px 0 15px}.vm-embedded #vmLogText{max-height:240px}
"""

NAV = NAV_ITEMS["zh"]


def header(current: str, lang: str = "en", *, root_prefix: str = "") -> str:
    norm = normalize_lang(lang) or "en"
    links = "".join(
        f'<a href="{root_prefix}{href.lstrip("/")}"{' aria-current="page"' if key == current else ''}>{label}</a>'
        for href, label, key in NAV_ITEMS[norm]
    )
    return (
        f'<header class="lw-topbar"><a class="lw-brand" href="{root_prefix}runs"><span class="lw-dot"></span>LifeWorld</a>'
        f'<nav class="lw-nav" aria-label="{t(norm, "nav_aria")}">{links}</nav>'
        f'<div class="lw-spacer"></div><span class="who">{t(norm, "local_machine")}</span>'
        f'<button type="button" class="btn ghost lw-lang-toggle" data-lang-toggle data-next-lang="{t(norm, "lang_next")}" '
        f'title="{t(norm, "lang_toggle_title")}" aria-label="{t(norm, "lang_toggle_title")}">{t(norm, "lang_toggle_label")}</button>'
        f'<button type="button" class="btn ghost lw-theme-toggle" data-theme-toggle aria-pressed="false">{t(norm, "theme_dark")}</button>'
        "</header>"
    )


def page(
    title: str,
    current: str,
    body: str,
    *,
    lang: str = "en",
    root_prefix: str = "",
    i18n_keys: tuple[str, ...] = (),
    style: str = "",
    script: str = "",
) -> str:
    norm = normalize_lang(lang) or "en"
    bundle = js_bundle(norm, i18n_keys)
    import json
    root_js = json.dumps(root_prefix)
    return (
        f'<!doctype html><html lang="{t(norm, "html_lang")}" data-lang="{norm}"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{title} · LifeWorld</title>{THEME_SCRIPT}{LANG_SCRIPT}"
        f"<style>{SHELL_STYLE}{BASE_STYLE}{style}</style></head>"
        f'<body data-workspace="{current}">{header(current, norm, root_prefix=root_prefix)}{body}'
        f"<script>const LW_ROOT={root_js},LW_I18N={bundle};const STATUS=LW_I18N.status,CELL=LW_I18N.cell,T=LW_I18N.t;{COMMON_SCRIPT}{script}</script></body></html>"
    )


BASE_STYLE = r"""
body{margin:0;background:var(--lw-bg);color:var(--lw-text);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
.lp{max-width:1380px;margin:0 auto;padding:26px 28px 64px}
.lp-head{display:flex;align-items:flex-end;justify-content:space-between;gap:20px;border-bottom:1px solid var(--lw-border);padding-bottom:22px;margin-bottom:24px}
.lp-head h1{font-size:29px;letter-spacing:-.6px;font-weight:700;margin:0 0 8px}
.lp-head p{margin:0;color:var(--lw-muted);font-size:13.5px;line-height:1.75;max-width:780px}
.lp-eyebrow{font:600 11px/1 ui-monospace,"SF Mono",Menlo,monospace;letter-spacing:.14em;text-transform:uppercase;color:var(--lw-accent)}
.lp-card{background:var(--lw-surface);border:1px solid var(--lw-border);border-radius:13px;box-shadow:var(--lw-shadow);padding:22px 24px;margin-bottom:20px;border-top:4px solid var(--lw-accent)}
.lp-card h2{display:flex;align-items:center;gap:10px;font-size:17px;margin:0 0 4px}
.lp-card>.lead{color:var(--lw-muted);font-size:12.5px;margin:0 0 16px;line-height:1.7}
.lp table{width:100%;border-collapse:collapse;font-size:13px}
.lp th,.lp td{border-bottom:1px solid var(--lw-border);padding:10px 8px;text-align:left;vertical-align:top}
.lp th{color:var(--lw-muted);font-weight:600;font-size:12px;white-space:nowrap}
.lp a{color:var(--lw-accent)}
.lp code{font:12px ui-monospace,Menlo,monospace;background:var(--lw-code-bg);border:1px solid var(--lw-border);border-radius:5px;padding:0 5px}
.lp pre{white-space:pre-wrap;word-break:break-word;font:12px/1.6 ui-monospace,Menlo,monospace;background:var(--lw-code-bg);color:var(--lw-code-text);border:1px solid var(--lw-border);border-radius:9px;padding:12px 14px;max-height:440px;overflow:auto;margin:10px 0 0}
.lp button,.lp .button{display:inline-flex;align-items:center;justify-content:center;padding:9px 16px;border-radius:9px;border:1px solid transparent;background:var(--lw-primary);color:var(--lw-on-accent);font:inherit;font-weight:600;cursor:pointer;text-decoration:none;box-shadow:0 2px 3px #1a372c14}
.lp button:hover{background:var(--lw-primary-hover)}
.lp button.secondary,.lp .button.secondary{background:var(--lw-surface);color:var(--lw-text);border-color:var(--lw-border);box-shadow:none;font-weight:550}
.lp button.secondary:hover,.lp .button.secondary:hover{border-color:var(--lw-accent);background:var(--lw-surface-muted)}
.lp button.danger,.lp .button.danger{background:var(--lw-danger-bg);color:var(--lw-danger);border-color:var(--lw-danger-border);box-shadow:none;font-weight:550}
.lp button.danger:hover,.lp .button.danger:hover{background:var(--lw-danger);color:#fff;border-color:var(--lw-danger)}
.lp button.sm,.lp .button.sm{padding:5px 11px;font-size:12px;border-radius:7px}
.lp button:disabled{opacity:.48;cursor:not-allowed}
.lp :is(input[type=text],input[type=number],input[type=password],input[type=url],select,textarea){padding:9px 11px;font:inherit;font-weight:400;border:1px solid var(--lw-border);border-radius:8px;background:var(--lw-code-bg);color:var(--lw-text)}
.lp :is(input,select,textarea):focus{outline:2px solid var(--lw-focus);outline-offset:0;background:var(--lw-surface)}
.lp .msg{font-size:13px;margin-top:10px;white-space:pre-wrap;line-height:1.7}.lp .err{color:var(--lw-danger)}.lp .hint{color:var(--lw-muted);font-size:12px;line-height:1.6}
.lp .state{display:inline-block;padding:2px 9px;border-radius:999px;font-size:12px;font-weight:600;border:1px solid;white-space:nowrap}
.lp .state.running,.lp .state.queued{color:var(--lw-accent);background:var(--lw-accent-soft);border-color:var(--lw-focus)}
.lp .state.compiling{color:var(--lw-task);background:var(--lw-task-bg);border-color:var(--lw-task-border)}
.lp .state.SCORED,.lp .state.succeeded,.lp .state.done{color:var(--lw-success);background:var(--lw-success-bg);border-color:var(--lw-success-border)}
.lp .state.AGENT_FAILED,.lp .state.UNSCORED{color:var(--lw-warning);background:var(--lw-warning-bg);border-color:var(--lw-warning-border)}
.lp .state.failed,.lp .state.cancelled,.lp .state.interrupted,.lp .state[class*=FAULTED]{color:var(--lw-danger);background:var(--lw-danger-bg);border-color:var(--lw-danger-border)}
.lp .empty{color:var(--lw-muted);padding:24px 4px;text-align:center}
"""

COMMON_SCRIPT = r"""
const $ = id => document.getElementById(id);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const lwUrl = p => LW_ROOT + String(p ?? '').replace(/^\/+/, '');
async function api(path, body, method) {
  const init = body === undefined ? {cache: 'no-store', method: method || 'GET'} : {method: method || 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)};
  const r = await fetch(lwUrl(path), init);
  let data = null; try { data = await r.json(); } catch {}
  if (!r.ok) throw Error((data && (data.detail || data.error)) || ('HTTP ' + r.status));
  return data;
}
const fmtTime = s => { if (!s) return '—'; const d = new Date(typeof s === 'number' ? s * 1000 : s); return isNaN(d) ? String(s) : d.toLocaleString(); };
"""
