// Random request tokens also work on the standard HTTP application origin.
// Keep the same token when retrying the same request.
function newRequestId() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('');
}
const base = location.pathname.includes('/gui/') ? './_api/' : './app-api/';
async function api(endpoint, body) {
  const response = await fetch(base + endpoint, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
  const value = await response.json();
  if (!response.ok || value.error) throw Error(value.error || '请求失败');
  return value;
}
function call(operation, inputs, request_id='') { return api('call', {operation, inputs, request_id}); }
async function refresh() {
  const result = await call('list_documents', {}), list = document.querySelector('#documents');
  list.replaceChildren();
  for (const row of result.documents) {
    const item = document.createElement('li'), save = document.createElement('button');
    item.append(document.createTextNode(row.name + '，已保存 ')); save.textContent = '保存文件';
    save.onclick = () => guarded(async () => {
      const file = await api('file-read', {document_id:row.document_handle});
      const bytes = Uint8Array.from(atob(file.content_base64), c=>c.charCodeAt(0));
      const url = URL.createObjectURL(new Blob([bytes], {type:file.mime})), link = document.createElement('a');
      link.href=url; link.download=file.display_name; link.click(); setTimeout(()=>URL.revokeObjectURL(url),60000);
    });
    item.append(save); list.append(item);
  }
}
async function guarded(action) { try {await action();document.querySelector('#message').textContent='已完成';} catch(error) {document.querySelector('#message').textContent=error.message;} }
document.querySelector('#upload').onclick = () => guarded(async () => {
  const file=document.querySelector('#file').files[0]; if(!file)throw Error('请选择文件');
  if(file.size>512*1024)throw Error('本客户端支持512 KiB以内的文件');
  const bytes=new Uint8Array(await file.arrayBuffer());let binary='';for(const byte of bytes)binary+=String.fromCharCode(byte);
  const uploaded=await api('file-upload',{name:file.name,mime:file.type||'application/octet-stream',content_base64:btoa(binary)});
  await call('register_document',{name:file.name,document_handle:uploaded.document_id},newRequestId());await refresh();
});
document.querySelector('#refresh').onclick=()=>guarded(refresh);guarded(refresh);
