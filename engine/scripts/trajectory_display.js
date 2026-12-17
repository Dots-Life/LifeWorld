// Trial display policy: collapsed by default; expanded state is user-owned.
function trajectoryView(){
  const eps=T.episodes||[];
  let h=viewHeading('具体轨迹','按时间顺序查看 Agent 输出、工具调用和返回的观测',`${eps.length} episodes · ${fmtInt(T.n_tool_calls)} tool calls`);
  h+=rawControls();
  if(trajectoryMode==='progress')return h+keyProgressView();
  if(trajectoryMode==='raw')return h+'<div id="raw-data-panel"></div>';
  if(!['rendered','interactions'].includes(trajectoryMode))return h+rawView();
  h+=trajectoryMetricsBlock();
  h+='<div class="tl">';
  eps.forEach(ep=>{
    if(trajectoryMode==='interactions'&&!(ep.incoming_user_messages||[]).length&&!ep.interaction?.turn_end&&ep.interaction?.resume_after==null&&!(ep.commands||[]).some(c=>c.background_requested||/AskUserQuestion|request_user_input|^(CronCreate|CronDelete|CronList|ScheduleWakeup)$/.test(c.function_name||'')))return;
    const done=ep.task_complete,open=false;
    h+=`<div class="ep ${done?'record-end':''}"><div class="dot"></div>`;
    h+=`<div class="ep-card ${open?'open':''}" data-step="${e(ep.idx)}" data-body-loaded="${open}"><div class="ep-h" onclick="toggleEpisode(this.parentElement)">`;
    h+=`<span class="n">episode ${ep.idx+1}${done?' · 记录终点':''}</span>`;
    h+=interactionBadges(ep);
    h+=receiptClock(ep);
    if(ep.tool)h+=`<span class="tool">${e(ep.tool)}</span>`;
    h+=`<span class="sum">${e(cmdSummary(ep))}</span>`;
    if(ep.images&&ep.images.length)h+=`<span class="shot-count">▧ ${ep.images.length}</span>`;
    h+=`<span class="chev">▶</span></div><div class="ep-b">${open?epBody(ep):''}</div></div></div>`;
  });
  h+='</div>';
  if(!eps.length)h+='<div class="view-empty"><strong>尚无轨迹</strong>agent 还没有写入当前 ATIF trajectory 或 live events。</div>';
  return h;
}
