import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdtemp, rm, writeFile, readFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createInterface } from "node:readline";
import { fileURLToPath } from "node:url";
import test from "node:test";

for (const mode of ["disabled", "enabled", "capture-failure"]) {
  test(`key result observes the screen without replay: ${mode}`, { timeout: 15000 }, async () => {
    const directory = await mkdtemp(join(tmpdir(), "key-observation-"));
    let child;
    try {
      const commands = join(directory, "commands.jsonl");
      const worker = join(directory, "worker.mjs");
      await writeFile(worker, `import {createInterface} from 'node:readline';import {appendFileSync} from 'node:fs';
        createInterface({input:process.stdin}).on('line',line=>{
          appendFileSync(${JSON.stringify(commands)},line+'\\n');const row=JSON.parse(line);
          const value=row.command==='get_screen_size'?{success:true,size:{width:1280,height:720}}:
            row.command==='screenshot'?(${JSON.stringify(mode)}==='capture-failure'?{success:false,error:'screen capture unavailable'}:{success:true,image_data:'b3JpZ2luYWwtcGl4ZWxz'}):{success:true};
          console.log(JSON.stringify(value));
        });`);
      const hook = join(directory, "hook.mjs");
      await writeFile(hook, `import cp from 'node:child_process';import {syncBuiltinESMExports} from 'node:module';const spawn=cp.spawn;cp.spawn=(f,a,o)=>f==='/usr/bin/python3'&&a.includes('/usr/local/lib/xdg-desktop-bridge/bridge.py')?spawn(process.execPath,[${JSON.stringify(worker)}],o):spawn(f,a,o);syncBuiltinESMExports();`);
      child = spawn(process.execPath, ["--import", hook, fileURLToPath(new URL("../src/index.js", import.meta.url))], {
        stdio: ["pipe", "pipe", "pipe"], env: { ...process.env, DESKTOP_KEY_SCREENSHOT: mode === "disabled" ? "0" : "1" },
      });
      child.stderr.resume();
      const replies = new Map();
      createInterface({input:child.stdout}).on("line", line => { const row=JSON.parse(line); replies.get(row.id)?.(row); });
      const request = row => new Promise(resolve => { replies.set(row.id, resolve); child.stdin.write(JSON.stringify(row)+"\n"); });
      await request({jsonrpc:"2.0",id:1,method:"initialize",params:{protocolVersion:"2024-11-05",capabilities:{},clientInfo:{name:"key-test",version:"1"}}});
      child.stdin.write('{"jsonrpc":"2.0","method":"notifications/initialized"}\n');
      const {result} = await request({jsonrpc:"2.0",id:2,method:"tools/call",params:{name:"key",arguments:{keys:["tab"]}}});
      if (mode === "capture-failure") {
        assert.equal(result.isError, true);
        assert.match(result.content[0].text, /screen capture unavailable/);
      } else {
        assert.equal(result.content[0].text, "Pressed: tab");
        assert.equal(result.content.filter(b => b.type === "image").length, mode === "enabled" ? 1 : 0);
      }
      const executed = (await readFile(commands,"utf8")).trim().split("\n").map(JSON.parse);
      assert.equal(executed.filter(r=>r.command==='press_keys').length,1);
      assert.equal(executed.filter(r=>r.command==='screenshot').length,mode==='disabled'?0:1);
      const exit=once(child,"exit");child.stdin.end();await exit;
    } finally {
      if(child && child.exitCode===null)child.kill("SIGKILL");
      await rm(directory,{recursive:true,force:true});
    }
  });
}
