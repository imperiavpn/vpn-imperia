// Only the isolated loopback preview signs synthetic initData.
async function testTelegram(browser,base){
  const assert=require('node:assert/strict');
  assert.equal(base,'http://127.0.0.1:18620');
  for(const width of [320,390,768,1280]){
    const page=await browser.newPage({viewport:{width,height:width===320?640:844},locale:'ru-RU'});
    page.setDefaultTimeout(7500);
    const errors=[];
    page.on('pageerror',err=>errors.push(err.message));
    await page.goto(base+'/preview/bot');
    const media=await page.evaluate(async()=>{
      const v=document.querySelector('video');
      await Promise.all([...document.images].map(img=>img.decode()));
      const avatar=document.querySelector('.round');
      const gif=document.querySelector('#bot-intro img');
      return [gif.naturalWidth,gif.naturalHeight,document.querySelectorAll('a[download]').length,
              document.documentElement.scrollWidth<=innerWidth,avatar.naturalWidth,avatar.naturalHeight,
              getComputedStyle(avatar).borderRadius,v.loop,v.muted];
    });
    assert.deepEqual(media,[640,360,3,true,1024,1024,'50%',true,true]);
    const dialog=page.locator('dialog');
    await page.goto(base+'/preview/mini');
    await page.getByText('Мой кабинет',{exact:true}).waitFor();
    assert.equal(await page.getByText('Вход в кабинет',{exact:true}).count(),0);
    assert.equal(await page.evaluate(()=>location.hash),'');
    assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
    await page.locator('#entry').click();
    assert.equal(await dialog.getByText('Выйти',{exact:true}).count(),0);
    assert.equal(await dialog.getByText('Привязать Google',{exact:true}).count(),0);
    await page.keyboard.press('Escape');
    await page.reload();
    await page.locator('.cab-title').waitFor();
    await page.route('**/api/session-count',r=>r.fulfill({json:{others:1}}));
    await page.route('**/api/logout-others',r=>r.fulfill({json:{revoked:1}}));
    await page.locator('#entry').click();
    await dialog.getByText('Выйти на других устройствах',{exact:true}).click();
    await dialog.getByText('Завершить сеансы',{exact:true}).click();
    await page.locator('dialog[open]').waitFor({state:'hidden'});
    assert(await page.locator('.cab-title').isVisible());
    assert.deepEqual(errors,[]);
    console.log(width,'asset preview, mini, reload, no logout, session action OK');
    await page.close();
  }
}

// The Telegram parent is fulfilled locally. The frame gets no browser cookie.
async function testTelegramFrame(browser,base){
  const assert=require('node:assert/strict');
  assert.equal(base,'http://127.0.0.1:18620');
  for(const width of [320,390]){
    const page=await browser.newPage({viewport:{width,height:720}});
    page.setDefaultTimeout(7500);
    const parent='https://web.telegram.org/',origin='https://mini.invalid';
    const launch=await page.request.get(base+'/preview/mini',{maxRedirects:0});
    const uri=launch.headers().location;
    assert(uri.startsWith('/cabinet#tgWebAppData='));
    await page.route(parent,r=>r.fulfill({contentType:'text/html',body:
      '<style>*{margin:0;border:0}</style><iframe src="'+origin+uri+'" width="100%" height="720"></iframe>'}));
    let authenticated=0;
    await page.route(origin+'/**',async r=>{
      const headers=await r.request().allHeaders();
      if(headers.authorization?.startsWith('Bearer ')&&r.request().url().endsWith('/api/me'))authenticated++;
      // Chromium forbids a public HTTPS parent from embedding a loopback HTTP frame.
      // Emulate the future HTTPS origin; requests still go only to the loopback preview.
      const req=r.request();
      const res=await page.request.fetch(base+new URL(req.url()).pathname,{
        method:req.method(),headers:{'cookie':'','origin':base,'x-imperia':'1','content-type':'application/json',
        ...(headers.authorization?{authorization:headers.authorization}:{})},data:req.postDataBuffer()||undefined,
        maxRedirects:0,timeout:6000}).catch(()=>{throw Error('Local iframe fixture request failed');});
      const out=res.headers();delete out['set-cookie'];
      await r.fulfill({body:await res.body(),status:res.status(),headers:out});
    });
    await page.goto(parent,{waitUntil:'domcontentloaded'});
    const frame=page.frameLocator('iframe');
    await frame.locator('.cab-title').waitFor();
    assert(authenticated>0);
    await page.evaluate(()=>document.querySelector('iframe').contentWindow.postMessage(JSON.stringify(
       {eventType:'safe_area_changed',eventData:{top:18,bottom:9}}),'https://mini.invalid'));
    await frame.locator('html[style*="18px"]').waitFor({state:'attached'});
    const refreshed=page.waitForResponse(r=>r.url()===origin+'/api/session-count');
    await frame.locator('#entry').click();
    assert.equal((await refreshed).status(),200);
    assert.equal(await frame.getByText('Выйти',{exact:true}).count(),0);
    assert.equal(await frame.getByText('Вход в кабинет',{exact:true}).count(),0);
    await page.unrouteAll({behavior:'wait'});
    console.log(width,'iframe, bearer, safe area and no login OK');
    await page.close();
  }
}
