"""Self-contained operator page for a human LifeWorld CUA session."""

MANUAL_UI_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>LifeWorld 人工操作台</title>
<style>
:root{color-scheme:dark;--bg:#07110f;--surface:#0d1916;--surface-2:#12231f;--line:#28433c;--text:#eef8f5;--muted:#9db6af;--mint:#77e0c1;--red:#ff8f87;--terminal:#030807}
*{box-sizing:border-box}
body{margin:0;min-width:320px;background:radial-gradient(circle at top,#163029 0,#07110f 42%);color:var(--text);font:14px/1.45 system-ui,sans-serif}
header{min-height:64px;display:flex;align-items:center;gap:18px;padding:12px 22px;border-bottom:1px solid var(--line);background:#091512f2}
.brand{font-size:18px;font-weight:700}.status{color:var(--mint)}#steps{color:var(--muted)}
main{display:grid;grid-template-columns:minmax(600px,1fr) minmax(360px,440px);gap:18px;padding:18px;min-height:calc(100vh - 64px)}
.stage{min-width:0;display:flex;flex-direction:column}.task{margin:0 0 12px;padding:12px 14px;background:var(--surface);border:1px solid var(--line);color:var(--text);white-space:pre-wrap;max-height:100px;overflow:auto}
.screen-wrap{position:relative;line-height:0;background:#000;border:1px solid var(--line);box-shadow:0 18px 60px #0008;user-select:none}
#screen{display:block;width:100%;aspect-ratio:16/9;object-fit:contain;cursor:crosshair}
#busy{position:absolute;inset:0;display:none;place-items:center;background:#07110f99;line-height:1.4;font-size:16px}
.caption{color:var(--muted);font-size:12px;margin:9px 0 0}
.desktop-controls{margin-top:12px}
.side{min-width:0;display:flex;flex-direction:column;gap:12px}
.panel{background:var(--surface);border:1px solid var(--line);padding:14px}
h2{font-size:14px;margin:0 0 10px;color:var(--muted)}
button,input{font:inherit}
button{border:1px solid var(--line);background:#182925;color:var(--text);padding:9px 12px;cursor:pointer}
button:hover{border-color:var(--mint)}button:disabled,input:disabled{opacity:.45;cursor:not-allowed}
.danger{background:#3c1c1a;border-color:#81433e;color:#ffd8d4}
.row{display:flex;gap:8px;flex-wrap:wrap}.row>*{flex:1}.keys button{min-width:58px}
.text-row{display:grid;grid-template-columns:1fr auto;gap:8px;margin-bottom:9px}
input{width:100%;min-width:0;background:#091512;color:var(--text);border:1px solid var(--line);padding:9px}
.terminal-panel{display:flex;flex:1;min-height:340px;flex-direction:column;background:var(--terminal);border:1px solid var(--line)}
.terminal-head{display:flex;align-items:center;justify-content:space-between;padding:10px 12px;border-bottom:1px solid var(--line);color:var(--muted)}
.terminal-output{flex:1;min-height:220px;max-height:52vh;overflow:auto;padding:12px;margin:0;color:#c9e6dd;font:12px/1.55 ui-monospace,SFMono-Regular,Consolas,monospace;white-space:pre-wrap;overflow-wrap:anywhere}
.command-form{display:grid;grid-template-columns:auto 1fr auto;align-items:center;gap:8px;padding:10px 12px;border-top:1px solid var(--line)}
.prompt{color:var(--mint);font:12px ui-monospace,SFMono-Regular,Consolas,monospace}
#command{font:12px ui-monospace,SFMono-Regular,Consolas,monospace;background:#07110f}
.terminal-help{padding:0 12px 10px;color:var(--muted);font-size:12px}
.error{color:var(--red)}.console-command{color:var(--mint)}.console-result{color:#c9e6dd}
.finish-row{display:grid;grid-template-columns:1fr auto;gap:8px}
@media(max-width:1080px){main{grid-template-columns:1fr}.side{display:grid;grid-template-columns:1fr 1fr}.terminal-panel{grid-column:1/-1;min-height:360px}.finish-row{grid-column:1/-1}}
@media(max-width:660px){header{padding:10px 12px;flex-wrap:wrap}main{padding:10px;display:block}.side{display:flex;margin-top:12px}.task{max-height:130px}.terminal-output{max-height:46vh}.finish-row{grid-template-columns:1fr}}
</style>
</head>
<body>
<header>
<div class="brand">LifeWorld · 人工操作台</div>
<div id="state" class="status" aria-live="polite">正在连接</div>
<div id="steps"></div>
</header>
<main>
<section class="stage" aria-label="CUA 桌面">
<pre id="task" class="task"></pre>
<div id="screenWrap" class="screen-wrap">
<img id="screen" alt="CUA 实时桌面" draggable="false">
<div id="busy">正在执行动作…</div>
</div>
<p class="caption">直接单击、双击、右键、拖拽或滚动；坐标映射到与 agent 相同的 1280×720 动作空间。</p>
<section class="panel desktop-controls">
<h2>桌面键盘</h2>
<div class="text-row"><input id="text" autocomplete="off" placeholder="输入到桌面当前焦点"><button id="typeBtn">输入</button></div>
<div class="row keys">
<button data-keys='["enter"]'>Enter</button>
<button data-keys='["esc"]'>Esc</button>
<button data-keys='["tab"]'>Tab</button>
<button data-keys='["ctrl","l"]'>Ctrl+L</button>
<button data-keys='["ctrl","c"]'>Ctrl+C</button>
<button data-keys='["ctrl","v"]'>Ctrl+V</button>
</div>
<div class="finish-row" style="margin-top:9px">
<button id="capture">捕获下一组键盘按键</button>
<button id="refresh">立即刷新</button>
</div>
</section>
</section>
<aside class="side" aria-label="Linux 命令终端与任务提交">
<section class="panel" aria-label="与用户交谈">
<h2>与用户交谈</h2><pre id="userInbox" style="white-space:pre-wrap"></pre>
<form id="userMessageForm" class="text-row"><input id="userMessage" aria-label="发给用户的消息" placeholder="向用户提问或说明进展"><button type="submit">发送</button></form>
</section>
<section class="terminal-panel" aria-label="Linux 命令终端">
<div class="terminal-head"><span>Bash 命令 · 与 agent 同用户、同文件系统</span><span id="terminalState">ready</span></div>
<pre id="terminalOutput" class="terminal-output" aria-live="polite"></pre>
<form id="commandForm" class="command-form">
<span id="shellPrompt" class="prompt">$</span>
<input id="command" autocomplete="off" spellcheck="false" aria-label="Linux 命令" placeholder="输入普通 Linux 命令，例如：pwd 或 ls -la">
<button type="submit">执行</button>
</form>
<div class="terminal-help">每条命令都从任务工作目录独立启动；文件改动会保留，但 cd、变量和 alias 不会延续到下一条。用户、文件系统与网络边界和 agent 相同；交互式 TUI 不受支持。</div>
</section>
<section class="finish-row">
<button id="finish" class="danger">完成并提交任务</button>
<div id="error" class="error" role="alert"></div>
</section>
</aside>
</main>
<script>
(function(){
"use strict";
var screen=document.getElementById("screen"),busy=document.getElementById("busy");
var output=document.getElementById("terminalOutput"),error=document.getElementById("error");
var state=document.getElementById("state"),steps=document.getElementById("steps");
var commandInput=document.getElementById("command"),terminalState=document.getElementById("terminalState");
var locked=false,down=null,clickTimer=null,currentUrl=null,history=[],historyIndex=0;
var streaming=false,framePending=null,acknowledged=0,lastFrame=0,repaintNow=false;
function setBusy(value){
locked=value;busy.style.display=value?"grid":"none";terminalState.textContent=value?"working":"ready";
document.querySelectorAll("button,input").forEach(function(el){el.disabled=value;});
}
function xy(event){
var r=screen.getBoundingClientRect();
return [Math.max(0,Math.min(1279,Math.round((event.clientX-r.left)*1280/r.width))),Math.max(0,Math.min(719,Math.round((event.clientY-r.top)*720/r.height)))];
}
function writeConsole(text,kind){
var line=document.createElement("span");line.className=kind||"console-result";line.textContent=String(text||"")+"\n";output.appendChild(line);output.scrollTop=output.scrollHeight;
}
async function request(path,body){
var response=await fetch(path,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body||{})});
var data=await response.json().catch(function(){return {};});
if(!response.ok)throw new Error(data.error||("HTTP "+response.status));
return data;
}
function screenshot(){
if(framePending)return framePending;
framePending=captureFrame().finally(function(){framePending=null;});
return framePending;
}
async function captureFrame(){
var response=await fetch("/api/screenshot",{method:"POST"});
if(!response.ok){var data=await response.json().catch(function(){return {};});throw new Error(data.error||("HTTP "+response.status));}
var frame=Number(response.headers.get("X-Frame-Id")),seq=Number(response.headers.get("X-Action-Sequence"));
var blob=await response.blob(),url=URL.createObjectURL(blob),decoded=new Image();decoded.src=url;
try{await decoded.decode();}catch(e){URL.revokeObjectURL(url);throw e;}
if(frame<=lastFrame||seq<acknowledged){URL.revokeObjectURL(url);return;}
var old=currentUrl;currentUrl=url;screen.src=url;lastFrame=frame;if(old)URL.revokeObjectURL(old);
var count=response.headers.get("X-Trajectory-Steps");if(count)steps.textContent=count+" steps";
}
function acceptAction(data){acknowledged=Math.max(acknowledged,data.acknowledged_action_seq||0);repaintNow=true;}
async function streamLoop(){
var lastCaptureAt=-Infinity;
while(streaming){
if(document.hidden){await new Promise(r=>setTimeout(r,1000));continue;}
if(locked&&performance.now()-lastCaptureAt<500){await new Promise(r=>setTimeout(r,25));continue;}
var started=performance.now(),interval=200;lastCaptureAt=started;
try{await screenshot();}catch(e){interval=1000;error.textContent=e.message;}
while(streaming&&!repaintNow&&performance.now()-started<interval)await new Promise(r=>setTimeout(r,25));
repaintNow=false;
}
}
async function guiAction(name,args,refreshAfter){
if(locked)return;setBusy(true);error.textContent="";
try{
var data=await request("/api/action",{name:name,arguments:args||{}});
acceptAction(data);
}catch(e){error.textContent=String(e.message||e);}
finally{setBusy(false);}
}
async function runShell(raw){
raw=raw.trim();if(!raw||locked)return;
history.push(raw);historyIndex=history.length;writeConsole(document.getElementById("shellPrompt").textContent+" "+raw,"console-command");setBusy(true);error.textContent="";
try{
var data=await request("/api/shell",{command:raw});
if(data.stdout)writeConsole(data.stdout);
if(data.stderr)writeConsole(data.stderr,"error");
if(!data.stdout&&!data.stderr)writeConsole("[exit "+data.return_code+"]");
steps.textContent=data.step_count+" steps";
acceptAction(data);
}catch(e){error.textContent=String(e.message||e);writeConsole("Error: "+String(e.message||e),"error");}
finally{if(state.textContent!=="已完成"){setBusy(false);commandInput.focus();}}
}
async function load(){
var response=await fetch("/api/state");if(!response.ok){state.textContent="未授权";return;}
var data=await response.json();document.getElementById("task").textContent=data.instruction;state.textContent=data.complete?"已完成":"运行中";
var cwd=data.shell_working_directory||"~";document.getElementById("shellPrompt").textContent=data.shell_user+":"+cwd+"$";
steps.textContent=data.step_count+" steps";
writeConsole("Shell ready as "+data.shell_user+" in "+cwd+".");
setBusy(true);try{await screenshot();}finally{setBusy(data.complete);}
if(!data.complete){streaming=true;streamLoop();}
}
screen.addEventListener("pointerdown",function(e){if(locked)return;down={p:xy(e),id:e.pointerId};screen.setPointerCapture(e.pointerId);});
screen.addEventListener("pointerup",function(e){
if(!down||locked)return;var start=down.p,end=xy(e);down=null;
if(Math.hypot(end[0]-start[0],end[1]-start[1])>5){guiAction("drag",{start_coordinate:start,coordinate:end,button:"left"});return;}
clearTimeout(clickTimer);clickTimer=setTimeout(function(){guiAction("click",{coordinate:end,button:"left",clicks:1});},230);
});
screen.addEventListener("dblclick",function(e){e.preventDefault();clearTimeout(clickTimer);guiAction("click",{coordinate:xy(e),button:"left",clicks:2});});
screen.addEventListener("contextmenu",function(e){e.preventDefault();clearTimeout(clickTimer);guiAction("click",{coordinate:xy(e),button:"right",clicks:1});});
screen.addEventListener("wheel",function(e){
e.preventDefault();var horizontal=Math.abs(e.deltaX)>Math.abs(e.deltaY),delta=horizontal?e.deltaX:e.deltaY;
var direction=horizontal?(delta>0?"right":"left"):(delta>0?"down":"up");
guiAction("scroll",{direction:direction,amount:Math.max(1,Math.round(Math.abs(delta)/100)),coordinate:xy(e)});
},{passive:false});
document.getElementById("typeBtn").onclick=function(){var input=document.getElementById("text");guiAction("type",{text:input.value});input.value="";};
document.getElementById("text").addEventListener("keydown",function(e){if(e.key==="Enter"){e.preventDefault();document.getElementById("typeBtn").click();}});
document.querySelectorAll("[data-keys]").forEach(function(button){button.onclick=function(){guiAction("key",{keys:JSON.parse(button.dataset.keys)});};});
document.getElementById("capture").onclick=function(){
var button=this;button.textContent="请按键…";
function captured(e){
e.preventDefault();e.stopPropagation();document.removeEventListener("keydown",captured,true);button.textContent="捕获下一组键盘按键";
var keys=[];if(e.ctrlKey)keys.push("ctrl");if(e.shiftKey)keys.push("shift");if(e.altKey)keys.push("alt");if(e.metaKey)keys.push("cmd");
if(!["Control","Shift","Alt","Meta"].includes(e.key))keys.push(e.key);if(keys.length)guiAction("key",{keys:keys});
}
document.addEventListener("keydown",captured,true);
};
document.getElementById("refresh").onclick=function(){if(locked)return;setBusy(true);screenshot().catch(function(e){error.textContent=e.message;}).finally(function(){setBusy(false);});};
document.getElementById("commandForm").addEventListener("submit",function(e){e.preventDefault();var raw=commandInput.value;commandInput.value="";runShell(raw);});
document.getElementById("userMessageForm").addEventListener("submit",async function(e){
e.preventDefault();var input=document.getElementById("userMessage"),text=input.value.trim();if(!text)return;
var button=this.querySelector("button");button.disabled=true;
try{var identity=Array.from(crypto.getRandomValues(new Uint8Array(16)),function(x){return x.toString(16).padStart(2,"0");}).join("");var reply=await request("/api/user-message",{message:text,request_id:identity});document.getElementById("userInbox").textContent+="我："+text+"\n用户："+reply.reply+"\n";input.value="";}
catch(e){error.textContent=e.message;}finally{button.disabled=false;}
});
var seenUserInputs=new Set();
setInterval(async function(){if(document.hidden)return;try{var response=await fetch("/api/state");if(!response.ok)return;var snapshot=await response.json();(snapshot.inbox||[]).forEach(function(message){if(!seenUserInputs.has(message.message_id)){seenUserInputs.add(message.message_id);document.getElementById("userInbox").textContent+="用户："+message.text+"\n";}});}catch(e){}},1000);
commandInput.addEventListener("keydown",function(e){
if(e.key==="ArrowUp"&&history.length){e.preventDefault();historyIndex=Math.max(0,historyIndex-1);commandInput.value=history[historyIndex];}
if(e.key==="ArrowDown"&&history.length){e.preventDefault();historyIndex=Math.min(history.length,historyIndex+1);commandInput.value=historyIndex===history.length?"":history[historyIndex];}
});
document.getElementById("finish").onclick=async function(){
if(!confirm("确认结束人工操作并运行 verifier？"))return;setBusy(true);
try{var data=await request("/api/finish",{});state.textContent="已完成";streaming=false;steps.textContent=data.step_count+" steps";writeConsole("[task submitted]");terminalState.textContent="complete";}
catch(e){error.textContent=e.message;setBusy(false);}
};
load().catch(function(e){state.textContent="连接失败";error.textContent=e.message;writeConsole("Error: "+e.message,"error");});
})();
</script>
</body>
</html>
"""
