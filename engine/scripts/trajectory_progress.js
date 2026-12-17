// A separate, derived display format. It never rewrites ATIF or native logs.
const progressOpenGroups=new Set(),progressOpenTexts=new Set();
function progressAttr(value){return e(value).replaceAll(String.fromCharCode(39),'&#39;').replaceAll(String.fromCharCode(34),'&quot;')}
function progressClock(item){
  if(!item.time)return '';
  return `<time>${e(item.time_basis==='world'?'世界时间':'原记录时间')} ${e(fmtWorldTime(item.time))}</time>`;
}
function progressSource(item){
  return `<span class='progress-source'>ATIF step ${e(item.source_step_id)}${item.native_line?` · native 行 ${e(item.native_line)}`:''}</span>`;
}
function progressMessage(item){
  const labels={user:'用户',assistant:item.phase==='final_answer'?'最终回复':item.phase==='commentary'?'Agent 进展':'Agent',native_thought:'行动说明',reasoning:'思考过程'};
  const folded=item.kind==='reasoning'||item.text.length>1100,open=progressOpenTexts.has(item.key);
  let h=`<article class='progress-message ${e(item.kind)}${item.phase==='final_answer'?' final':''}' data-progress-message='${progressAttr(item.key)}'><header><strong>${e(labels[item.kind]||'消息')}</strong>${progressClock(item)}${progressSource(item)}</header>`;
  if(folded)h+=`<button type='button' class='progress-text-toggle' aria-expanded='${open}' onclick='toggleProgressText(this)'>${open?'收起正文':'展开正文'} · ${fmtInt(item.characters)} 字符</button>`;
  h+=`<div class='progress-message-text ${folded&&!open?'bounded':''}'>${e(item.text)}</div>`;
  if(item.attachments)h+=`<p class='progress-warning'>本条消息包含 ${fmtInt(item.attachments)} 个附件，请在 ATIF / Raw data 查看原内容。</p>`;
  if(item.truncated)h+=`<p class='progress-warning'>长文本已截断，请按源 step 在 ATIF / Raw data 查看原文。</p>`;
  return h+'</article>';
}
function progressGroupOpen(item){return progressOpenGroups.has(item.key)}
function progressAction(tool){
  const action=tool.action;if(!action)return '';
  const detail=action.url||action.detail||'';
  let crossing='';
  if(action.kind==='navigation_request'&&action.previous_requested_url){try{const apps=T.task_explanation?.apps||[],from=apps.find(app=>app.domain===new URL(action.previous_requested_url).hostname),to=apps.find(app=>app.domain===new URL(action.url).hostname);if(from&&to&&from.app_id!==to.app_id)crossing=`<p>跨App导航请求：${e(from.display_name||from.app_id)} → ${e(to.display_name||to.app_id)}</p>`}catch{}}
  const previous=action.previous_requested_url?`<small>上次记录的导航请求：${e(action.previous_requested_url)}</small>`:'';
  return `<p class="progress-action"><b>${e(action.label)}</b>${detail?` · ${e(detail)}`:''}</p>${crossing}${previous}${action.kind==='navigation_request'?'<small>这是已记录的导航请求；是否加载成功请核对后续桌面或浏览器回执。</small>':''}`;
}
function progressToolRows(item){
  return item.tools.map(tool=>{
    const label=tool.status==='error'?'步骤报错':tool.status==='returned'?'已返回':T.status==='running'?'等待返回':'结果未记录';
    return `<article class='progress-tool ${tool.status}'><header><strong>${e(tool.name)}</strong><span class='progress-tool-state'>${label}</span></header>${progressAction(tool)}${tool.error_excerpt?`<pre class='progress-error-excerpt'>${e(tool.error_excerpt)}</pre><small>工具原始返回节选${tool.error_excerpt_truncated?' · 已截断，完整内容见源步骤':''}</small>`:''}${tool.summary?`<p>${e(tool.summary)}</p><small>原生动作摘要${tool.summary_truncated?' · 已截断':''}</small>`:''}${tool.thought?`<details class='progress-native-note'><summary>原生行动说明${tool.thought_truncated?' · 已截断':''}</summary><p>${e(tool.thought)}</p></details>`:''}<footer>${progressClock(tool)}${progressSource(tool)}<button type='button' class='theme-toggle' onclick='openProgressStep(${Number(tool.source_step_id)})'>查看源步骤</button></footer><details class='progress-identity'><summary>来源标识</summary><code>${e(tool.call_id)}</code>${tool.native_event_id?`<p>native event：${e(tool.native_event_id)}</p>`:''}</details></article>`;
  }).join('');
}
function progressActivity(item){
  const count=item.tools.length,open=progressGroupOpen(item),counts=item.counts;
  const categories=item.categories.length<=2?item.categories.join(' / '):'多种工具';
  let h=`<section class='progress-activity ${counts.error?'has-error':''}' data-progress-key='${progressAttr(item.key)}' data-progress-loaded='${open}'><button type='button' class='progress-group-toggle' aria-expanded='${open}' onclick='toggleProgressGroup(this)'><span class='progress-arrow'>${open?'▾':'▸'}</span><strong>${e(categories)}</strong><span>${fmtInt(count)} 次调用</span><span class='progress-group-state'>${counts.returned?`${fmtInt(counts.returned)} 已返回`:''}${counts.error?` <b class='progress-error'>${fmtInt(counts.error)} 项错误标记</b>`:''}${counts.pending?` · ${fmtInt(counts.pending)} ${T.status==='running'?'等待返回':'结果未记录'}`:''}</span><span class='progress-range'>step ${item.first_step_id}${item.last_step_id!==item.first_step_id?'–'+item.last_step_id:''}</span></button>`;
  const latest=item.tools.at(-1);
  if(latest&&(counts.pending||latest.summary))h+=`<p class='progress-current'>${counts.pending?'最近动作':'末条动作摘要'}：${e(latest.summary||latest.name)}</p>`;
  h+=`<div class='progress-group-body' ${open?'':'hidden'}>${open?progressToolRows(item):''}</div></section>`;
  return h;
}
function keyProgressView(){
  const model=T.progress;
  let h=`<section class='progress-format'>`;
  if(!model?.available)return h+`<p class='view-empty'>${e(model?.warnings?.join(' ')||'当前快照没有关键进展投影，请使用其他显示格式。')}</p></section>`;
  for(const warning of model.warnings||[])h+=`<p class='progress-warning' role='status'>${e(warning)}</p>`;
  h+=`<div class='progress-timeline'>`;
  for(const item of model.items||[])h+=item.kind==='activity'?progressActivity(item):progressMessage(item);
  h+='</div>';
  if(!(model.items||[]).length)h+=`<p class='view-empty'>尚无对话或工具记录。</p>`;
  if(model.run_complete)h+=`<p class='progress-ended'>运行记录已报告结束；业务是否完成请查看评分与业务证据。</p>`;
  else if(['cancelled','error','stale'].includes(T.status))h+=`<p class='progress-warning'>运行已中断或异常；未返回的调用保留“结果未记录”状态。</p>`;
  return h+'</section>';
}
function toggleProgressGroup(button){
  const card=button.closest('[data-progress-key]'),key=card.dataset.progressKey;
  const item=(T.progress?.items||[]).find(row=>row.key===key);if(!item)return;
  const open=button.getAttribute('aria-expanded')!=='true';
  if(open)progressOpenGroups.add(key);else progressOpenGroups.delete(key);
  button.setAttribute('aria-expanded',String(open));button.querySelector('.progress-arrow').textContent=open?'▾':'▸';
  const body=card.querySelector('.progress-group-body');
  if(open&&card.dataset.progressLoaded!=='true'){body.innerHTML=progressToolRows(item);card.dataset.progressLoaded='true'}
  body.hidden=!open;
}
function toggleProgressText(button){
  const card=button.closest('[data-progress-message]'),key=card.dataset.progressMessage;
  const item=T.progress?.items.find(row=>row.key===key);if(!item)return;
  const open=button.getAttribute('aria-expanded')!=='true';
  if(open)progressOpenTexts.add(key);else progressOpenTexts.delete(key);
  button.setAttribute('aria-expanded',String(open));button.textContent=(open?'收起正文':'展开正文')+' · '+fmtInt(item.characters)+' 字符';
  card.querySelector('.progress-message-text').classList.toggle('bounded',!open);
}
function openProgressStep(stepId){
  const ep=(T.episodes||[]).find(row=>row.source_step_id===stepId||(row.source_step_ids||[]).includes(stepId)||(row.incoming_user_messages||[]).some(message=>message.source_step_id===stepId));
  if(!ep){setTrajectoryMode('atif');return}
  setTrajectoryMode('rendered');
  const card=[...document.querySelectorAll('.ep-card')].find(row=>row.dataset.step===String(ep.idx));if(!card)return;
  card.classList.add('open');loadEpisodeBody(card);card.scrollIntoView({block:'center'});
}
