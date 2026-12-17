import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createInterface } from "node:readline";
import { fileURLToPath } from "node:url";
import test from "node:test";

async function deadline(promise, stage, timeoutMs = 30000) {
  let timer;
  try {
    return await Promise.race([
      promise,
      new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error("MCP lifecycle timed out: " + stage)), timeoutMs);
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

test("MCP stdin EOF releases an initialized persistent desktop worker", async () => {
  const directory = await mkdtemp(join(tmpdir(), "mcp-eof-"));
  let child;
  let stderr = "";
  try {
    const worker = join(directory, "worker.mjs");
    await writeFile(worker, `
      import {createInterface} from 'node:readline';
      createInterface({input:process.stdin}).on('line', () => {
        console.log(JSON.stringify({success:false,error:'no test display'}));
      });
    `);
    const hook = join(directory, "hook.mjs");
    // Substitute only the desktop worker. Exercise the actual MCP entrypoint,
    // transport and child lifecycle without needing X11 or persona system files.
    await writeFile(hook, `
      import cp from 'node:child_process';
      import {syncBuiltinESMExports} from 'node:module';
      const spawn=cp.spawn;
      cp.spawn=(file,args,options) => file==='/usr/bin/python3'
        && args.includes('/usr/local/lib/xdg-desktop-bridge/bridge.py')
        ? spawn(process.execPath,[${JSON.stringify(worker)}],options)
        : spawn(file,args,options);
      syncBuiltinESMExports();
    `);
    child = spawn(process.execPath, ["--import", hook,
      fileURLToPath(new URL("../src/index.js", import.meta.url))],
    { stdio: ["pipe", "pipe", "pipe"] });
    child.stderr.on("data", data => { stderr = (stderr + data).slice(-2000); });
    const responses = new Map();
    createInterface({ input: child.stdout }).on("line", line => {
      const value = JSON.parse(line);
      responses.get(value.id)?.(value);
    });
    const request = value => deadline(new Promise(resolve => {
      responses.set(value.id, resolve);
      child.stdin.write(JSON.stringify(value) + "\n");
    }), "response " + value.id);
    const initialized = await request({ jsonrpc: "2.0", id: 1, method: "initialize",
      params: { protocolVersion: "2024-11-05", capabilities: {},
        clientInfo: { name: "eof-test", version: "1" } } });
    assert.ok(initialized.result);
    child.stdin.write(JSON.stringify({ jsonrpc: "2.0", method: "notifications/initialized" }) + "\n");
    const screenshot = await request({ jsonrpc: "2.0", id: 2, method: "tools/call",
      params: { name: "get_screen_size", arguments: {} } });
    assert.equal(screenshot.result.isError, true);
    assert.match(JSON.stringify(screenshot.result.content), /no test display/);
    assert.equal(child.exitCode, null);
    const exited = once(child, "exit");
    child.stdin.end();
    assert.deepEqual(await deadline(exited, "exit", 5000), [0, null]);
  } catch (error) {
    error.message += ` (exit=${child?.exitCode}, stderr=${stderr})`;
    throw error;
  } finally {
    if (child && child.exitCode === null) child.kill("SIGKILL");
    await rm(directory, { recursive: true, force: true });
  }
});

test("MCP cancellation retires a blocked desktop stream without later replay", async () => {
  const directory = await mkdtemp(join(tmpdir(), "mcp-cancel-"));
  const {access,readFile} = await import("node:fs/promises");
  const started = join(directory,"started"), late = join(directory,"late"), release = join(directory,"release");
  let child;
  try {
    const worker=join(directory,"worker.mjs");
    await writeFile(worker, `import {createInterface} from 'node:readline';import {writeFileSync,existsSync} from 'node:fs';
      createInterface({input:process.stdin}).on('line',()=>{writeFileSync(${JSON.stringify(started)},String(process.pid));const timer=setInterval(()=>{if(!existsSync(${JSON.stringify(release)}))return;clearInterval(timer);writeFileSync(${JSON.stringify(late)},'late input');console.log(JSON.stringify({success:true,size:{width:1280,height:720}}))},25)});`);
    const hook=join(directory,"hook.mjs");
    await writeFile(hook, `import cp from 'node:child_process';import {syncBuiltinESMExports} from 'node:module';const spawn=cp.spawn;cp.spawn=(file,args,options)=>file==='/usr/bin/python3'&&args.includes('/usr/local/lib/xdg-desktop-bridge/bridge.py')?spawn(process.execPath,[${JSON.stringify(worker)}],options):spawn(file,args,options);syncBuiltinESMExports();`);
    child=spawn(process.execPath,['--import',hook,fileURLToPath(new URL('../src/index.js',import.meta.url))],{stdio:['pipe','pipe','pipe']});
    child.stderr.resume();const replies=new Map();
    createInterface({input:child.stdout}).on('line',line=>{const row=JSON.parse(line);replies.get(row.id)?.(row)});
    const send=row=>child.stdin.write(JSON.stringify(row)+'\n');
    const request=row=>deadline(new Promise(resolve=>{replies.set(row.id,resolve);send(row)}),'request');
    await request({jsonrpc:'2.0',id:1,method:'initialize',params:{protocolVersion:'2024-11-05',capabilities:{},clientInfo:{name:'cancel-test',version:'1'}}});
    send({jsonrpc:'2.0',method:'notifications/initialized'});
    send({jsonrpc:'2.0',id:2,method:'tools/call',params:{name:'get_screen_size',arguments:{}}});
    await deadline((async()=>{while(true){try{await access(started);return}catch{await new Promise(resolve=>setTimeout(resolve,10))}}})(),'worker start');
    const pid=Number(await readFile(started,'utf8'));
    send({jsonrpc:'2.0',method:'notifications/cancelled',params:{requestId:2,reason:'caller cancelled'}});
    const reply=await request({jsonrpc:'2.0',id:3,method:'tools/call',params:{name:'cursor_position',arguments:{}}});
    assert.equal(reply.result.isError,true,JSON.stringify(reply));
    await deadline((async()=>{while(true){try{process.kill(pid,0)}catch(error){if(error.code==='ESRCH')return;throw error}await new Promise(resolve=>setTimeout(resolve,10))}})(),'worker exit',5000);
    await writeFile(release,'allowed');await new Promise(resolve=>setTimeout(resolve,100));
    await assert.rejects(access(late));
    const exited=once(child,'exit');child.stdin.end();await deadline(exited,'shutdown',5000);
  } finally {
    if(child && child.exitCode===null)child.kill('SIGKILL');
    await rm(directory,{recursive:true,force:true});
  }
});

test("MCP preserves a structured fatal desktop receipt after its worker exits", async () => {
  const directory = await mkdtemp(join(tmpdir(), "mcp-fatal-"));
  let child;
  try {
    const worker = join(directory, "worker.mjs");
    await writeFile(worker, `import {createInterface} from 'node:readline';
      createInterface({input:process.stdin}).on('line',()=>{
        console.log(JSON.stringify({success:false,error:'Input execution deadline exceeded',fatal:true,code:'desktop_timeout',command:'left_click',effect_unknown:true}));
        process.stdin.unref();
      });`);
    const hook = join(directory, "hook.mjs");
    await writeFile(hook, `import cp from 'node:child_process';import {syncBuiltinESMExports} from 'node:module';const spawn=cp.spawn;cp.spawn=(file,args,options)=>file==='/usr/bin/python3'&&args.includes('/usr/local/lib/xdg-desktop-bridge/bridge.py')?spawn(process.execPath,[${JSON.stringify(worker)}],options):spawn(file,args,options);syncBuiltinESMExports();`);
    child = spawn(process.execPath, ["--import", hook, fileURLToPath(new URL("../src/index.js", import.meta.url))], { stdio: ["pipe", "pipe", "pipe"] });
    child.stderr.resume();
    const replies = new Map();
    createInterface({ input: child.stdout }).on("line", line => { const row = JSON.parse(line); replies.get(row.id)?.(row); });
    const request = row => deadline(new Promise(resolve => { replies.set(row.id, resolve); child.stdin.write(JSON.stringify(row) + "\n"); }), "fatal response");
    await request({ jsonrpc: "2.0", id: 1, method: "initialize", params: { protocolVersion: "2024-11-05", capabilities: {}, clientInfo: { name: "fatal-test", version: "1" } } });
    child.stdin.write(JSON.stringify({ jsonrpc: "2.0", method: "notifications/initialized" }) + "\n");
    const first = await request({ jsonrpc: "2.0", id: 2, method: "tools/call", params: { name: "click", arguments: {} } });
    const second = await request({ jsonrpc: "2.0", id: 3, method: "tools/call", params: { name: "screenshot", arguments: {} } });
    assert.equal(first.result.isError, true);
    assert.deepEqual(first.result.structuredContent.desktop_failure, {
      source: "xdg-desktop-bridge", code: "desktop_timeout", command: "left_click", fatal: true, effect_unknown: true,
    });
    assert.deepEqual(second.result, first.result);
    const exited = once(child, "exit"); child.stdin.end();
    await deadline(exited, "fatal shutdown", 5000);
  } finally {
    if (child && child.exitCode === null) child.kill("SIGKILL");
    await rm(directory, { recursive: true, force: true });
  }
});
