"""Browser SDK request behavior without network calls or a browser dependency."""

from pathlib import Path
import shutil
import subprocess

import pytest


def test_basic_requests_skip_key_fetch_but_signed_pages_still_sign():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for the browser SDK request regression")
    source = Path(__file__).resolve().parents[1] / "lifeworld/gui/site_protection.js"
    script = r"""
const fs=require('fs'), vm=require('vm'), assert=require('assert');
const {webcrypto}=require('crypto');
const source=fs.readFileSync(process.argv[1],'utf8');
async function exercise(signed) {
  const requests=[];
  const window={isSecureContext:true,fetch:async(url,init)=>{
    requests.push({url:String(url),headers:new Headers(init.headers)});
    return {status:200,ok:true};
  }};
  const document={documentElement:{lang:'en'},readyState:'loading',addEventListener(){},
    querySelector(selector){return signed&&selector==='meta[name="request-token"]'
      ? {getAttribute(){return 'key123.secret456'}} : null;}};
  const location={href:'https://shop.test/',origin:'https://shop.test',host:'shop.test',pathname:'/',search:'',hash:''};
  const context={window,document,location,URL,Headers,Request,TextEncoder,Uint8Array,Uint32Array,
    ArrayBuffer,DataView,Blob,URLSearchParams,crypto:webcrypto,console,setTimeout,setInterval};
  vm.runInNewContext(source,context);
  await window.fetch('/app-api/shop/call',{method:'POST',body:'{}'});
  assert.equal(requests.length,1,'one product request, no unnecessary token request');
  assert.equal(requests[0].url,'https://shop.test/app-api/shop/call');
  assert.equal(requests[0].headers.has('X-S'),signed,'signed sites must still sign');
  if(signed)assert.match(requests[0].headers.get('X-S'),/^[a-f0-9]{64}$/);
}
exercise(false).then(()=>exercise(true)).catch(e=>{console.error(e);process.exit(1)});
"""
    subprocess.run([node, "-e", script, str(source)], check=True, timeout=30)
