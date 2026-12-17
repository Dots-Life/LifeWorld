const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const {chromium} = require(process.env.EVALUATION_UI_PLAYWRIGHT_MODULE);
const fixture = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
let refreshed = false, sampleReads = 0;
const requests = [];
const server = http.createServer((req, res) => {
  requests.push(req.url);
  if (fixture.pages[req.url]) {
    res.writeHead(200, {'Content-Type': 'text/html; charset=utf-8'});
    return res.end(fixture.pages[req.url]);
  }
  res.setHeader('Content-Type', 'application/json');
  if (req.url.endsWith('/review-bootstrap.json')) {
    if (!refreshed) {refreshed=true;res.writeHead(503);return res.end(JSON.stringify({detail:'暂时无法读取，请重试'}));}
    return res.end(JSON.stringify(fixture.review));
  }
  if (req.url.endsWith('/review-sample-1.json')) {sampleReads++;return res.end(JSON.stringify(fixture.second));}
  res.writeHead(404);res.end('{}');
});
(async()=>{
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  const browser = await chromium.launch({headless:true,args:['--no-sandbox'],
    ...(process.env.LIFEWORLD_CHROMIUM ? {executablePath:process.env.LIFEWORLD_CHROMIUM} : {})});
  const page = await browser.newPage();
  const errors=[];
  page.on('pageerror',err=>errors.push(err.message));
  const base=`http://127.0.0.1:${server.address().port}`;
  try {
    await page.goto(base+'/ready');
    // Observe every inserted subtree, including an intermediate JSON fallback.
    await page.evaluate(()=>{
      window.sawJson=false;
      new MutationObserver(()=>{if(document.querySelector('#raw-preview'))window.sawJson=true;}).observe(document.querySelector('#main'),{childList:true,subtree:true});
    });
    for(const [mode,text] of [['raw','raw-first'],['sft','train-first']]){
      const start=Date.now();
      const result=await page.evaluate(mode=>{
        setTrajectoryMode(mode);
        const host=document.querySelector('#lifetraj-native-review');
        return {text:host?.shadowRoot?.querySelector('#stream')?.textContent,json:!!document.querySelector('#raw-preview')};
      },mode);
      assert(result.text.includes(text), `${mode} renders in the same click, with no asynchronous load`);
      assert.equal(result.json,false);
      console.log(mode+' first view '+(Date.now()-start)+' ms');
    }
    assert.deepEqual(requests.filter(url=>url.includes('/raw')),[], 'Neither tab downloads raw dumps or review data on first open');
    await page.evaluate(()=>{setTrajectoryMode('raw');window.rawHost=document.querySelector('#lifetraj-native-review');});
    const thumb=page.locator('#lifetraj-native-review .strip-films img').first();
    await thumb.click();
    const dialog=page.locator('#lifetraj-native-review dialog.lightbox');
    assert(await dialog.evaluate(node=>node.matches(':modal')),'image uses the browser top layer');
    assert(await page.evaluate(()=>{
      const host=document.querySelector('#lifetraj-native-review'),root=host.shadowRoot;
      return root.activeElement?.classList.contains('lightbox-close')&&document.elementFromPoint(20,20)===host;
    }),'modal owns focus and covers the platform header');
    const beforeModalKeys=await page.locator('#lifetraj-native-review #stream').textContent();
    await page.keyboard.press('v');
    assert.equal(await page.locator('#lifetraj-native-review #stream').textContent(),beforeModalKeys,'modal keypresses do not switch the review underneath');
    await page.keyboard.press('Escape');
    assert.equal(await dialog.count(),0);
    assert(await thumb.evaluate(node=>node.getRootNode().activeElement===node),'Escape restores thumbnail focus inside the ShadowRoot');
    await page.keyboard.press('Enter');
    assert.equal(await dialog.count(),1,'thumbnail is keyboard accessible');
    await page.getByRole('button',{name:'关闭原图',exact:true}).click();
    assert.equal(await dialog.count(),0);
    await thumb.click();
    await dialog.click({position:{x:20,y:20}});
    assert.equal(await dialog.count(),0,'clicking the backdrop closes the image');
    await thumb.click();
    await page.evaluate(()=>setTrajectoryMode('sft'));
    await page.evaluate(()=>setTrajectoryMode('raw'));
    assert.equal(await dialog.count(),0,'cached view transitions remove the modal');
    await page.locator('#lifetraj-native-review .cellbtn[data-idx="1"]').click();
    await page.locator('#lifetraj-native-review #stream').getByText('raw-second',{exact:true}).waitFor();
    await page.evaluate(()=>setTrajectoryMode('sft'));
    await page.locator('#lifetraj-native-review .cellbtn[data-idx="1"]').click();
    await page.locator('#lifetraj-native-review #stream').getByText('train-second',{exact:true}).waitFor();
    assert.equal(sampleReads,1,'Raw and SFT share the same fetched sample');
    await page.evaluate(()=>setTrajectoryMode('raw'));
    assert(await page.evaluate(()=>window.rawHost===document.querySelector('#lifetraj-native-review')),'Returning reuses the rendered DOM');
    assert((await page.locator('#lifetraj-native-review #stream').textContent()).includes('raw-second'));
    assert.equal(await page.evaluate(()=>window.sawJson),false);
    assert.equal(await page.locator('iframe').count(),0);
    await page.goto(base+'/pending');
    await page.evaluate(()=>setTrajectoryMode('sft'));
    assert((await page.locator('#main').textContent()).includes('后处理进行中'));
    await page.getByRole('button',{name:'刷新',exact:true}).click();
    await page.getByRole('alert').getByText('暂时无法读取，请重试').waitFor();
    await page.getByRole('button',{name:'刷新',exact:true}).click();
    await page.locator('#lifetraj-native-review #stream').getByText('train-first',{exact:true}).waitFor();
    // R183's successful attempt-002 had raw evidence but was incorrectly
    // skipped as an archive. A later backfill must become visible on refresh
    // without reopening the page or losing the original download endpoint.
    await page.goto(base+'/skipped');
    for(const name of ['Raw data','SFT']){
      await page.getByRole('button',{name,exact:true}).click();
      assert((await page.locator('#main').textContent()).includes('archived_attempt'));
      assert.equal(await page.locator('#lifetraj-native-review').count(),0);
      if(name==='Raw data')assert.equal(await page.getByRole('link',{name:'下载 agent.jsonl',exact:true}).getAttribute('href'),'/api/run/raw/agent.jsonl');
    }
    await page.getByRole('button',{name:'刷新',exact:true}).click();
    await page.locator('#lifetraj-native-review #stream').getByText('train-first',{exact:true}).waitFor();
    await page.getByRole('button',{name:'Raw data',exact:true}).click();
    await page.locator('#lifetraj-native-review #stream').getByText('raw-first',{exact:true}).waitFor();
    assert(!requests.some(url=>url.endsWith('.jsonl')||url.endsWith('/trajectory.json')));
    assert.deepEqual(errors,[]);
    await page.screenshot({path:process.argv[3]+'/review-sft.png',fullPage:true});
    console.log(JSON.stringify({requests,sampleReads,pageErrors:errors}));
  }finally{await browser.close();await new Promise(resolve=>server.close(resolve));}
})().catch(error=>{console.error(error);server.close();process.exitCode=1});
