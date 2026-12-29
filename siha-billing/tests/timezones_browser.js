// Playwright. Inject only local assets and a cabinet rendered with synthetic data.
async function testTimeZones(browser, {clock, admin, dashboard, cabinet}) {
  const assert = require('node:assert/strict');
  const iso = '2026-12-26T22:30:00+00:00';
  for (const [timezoneId,date,hour,start] of [
    ['UTC','26.12.2026','22:30:00','2026-12-27T00:00:00.000Z'],
    ['Europe/Moscow','27.12.2026','01:30:00','2026-12-26T21:00:00.000Z'],
    ['Asia/Almaty','27.12.2026','03:30:00','2026-12-26T19:00:00.000Z'],
    ['Europe/Berlin','26.12.2026','23:30:00','2026-12-26T23:00:00.000Z']
  ]) {
    const ctx = await browser.newContext({timezoneId,viewport:{width:390,height:844}});
    try {
      const strip = html=>html.replace(/<script\b[^>]*\bsrc=[^>]+>[\s\S]*?<\/script>/gi,'')
                             .replace(/<link\b[^>]+>/gi,'');
      await ctx.route('**/*', async route=>{
        const url=new URL(route.request().url());
        if (url.hostname!=='test.invalid') return route.abort();
        if (url.pathname==='/admin') return route.fulfill({contentType:'text/html',body:strip(admin)});
        if (url.pathname==='/cabinet') return route.fulfill({contentType:'text/html',body:strip(cabinet)});
        return route.fulfill({json:{status:'ok',items:[],total:0}});
      });
      const page=await ctx.newPage();
      const errors=[];
      page.on('pageerror',err=>errors.push(err.message));
      page.setDefaultTimeout(5000);
      await page.goto('https://test.invalid/admin');
      await page.addScriptTag({content:clock});
      await page.evaluate(({iso, timezoneId})=>{
        window.fetch=async input=>{
          const u=new URL(input,location.href);
          if(u.pathname.endsWith('/system/metrics'))return Response.json({status:'error',msg:'isolated test'});
          if(u.pathname.endsWith('/events')){
            window.params=Object.fromEntries(u.searchParams);
            return Response.json({status:'ok',effective_tz:timezoneId,items:[{ts:iso,event:'registration'}],total:1});
          }
          if(u.pathname.endsWith('/charts'))window.chartZone=u.searchParams.get('tz');
          return Response.json({status:'ok',items:[],labels:[]});
        };
        window.CodeMirror={defineSimpleMode(){}};
        window.Chart=class {destroy(){}};
      },{iso,timezoneId});
      await page.addScriptTag({content:dashboard});
      const result=await page.evaluate(async()=>{
        const field=id=>document.getElementById(id);
        field('ev-period').value='custom';
        field('ev-from').value='2026-12-27T00:00';
        field('ev-to').value='2026-12-28T00:00';
        await loadEvents();
        await loadDashboardCharts();
        const custom=window.params;
        field('ev-period').value='today';
        await loadEvents();
        return [custom,window.params,window.chartZone,field('events-rows').textContent];
      });
      assert.equal(result[0].since,start);
      assert.equal(result[0].tz,timezoneId);
      assert.equal(result[1].since,result[1].until);
      assert.equal(result[2],timezoneId);
      assert.ok(result[3].includes(date) && result[3].includes(hour),result[3]);
      if(timezoneId==='Europe/Berlin') {
        assert.equal(await page.evaluate(()=>{try{ImperiaTime.instant('2026-03-29T02:30')}catch(e){return e.name}}),'RangeError');
      }
      for(const path of ['/cabinet','/cabinet?miniapp=1']){
        await page.goto('https://test.invalid'+path);
        const shown=await page.evaluate(()=>{
          renderHistory('transactions');
          return [document.querySelector('[data-expiry]').textContent,
                  document.getElementById('history-list-container').textContent];
        });
        assert.equal(shown[0],date);
        assert.ok(shown[1].includes(date)&&shown[1].includes(hour),shown[1]);
      }
      assert.deepEqual(errors,[]);
      console.log('PASS',timezoneId,date,hour,'admin/events, charts, cabinet & mobile shared renderer');
    } finally {await ctx.close()}
  }
}
