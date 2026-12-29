async function testSlots(page,source){
  const assert=require('node:assert/strict');
  const errors=[];
  page.on('pageerror',err=>errors.push(err.message));
  await page.route('**/*',r=>r.abort());
  await page.setContent('<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1"><main id="tariffs"><div class="tf-tools">'+source.html+'</div></main>');
  await page.addStyleTag({content:'*{box-sizing:border-box}body{background:#121927;color:white}'+source.css});
  await page.addScriptTag({content:source.time});
  await page.addScriptTag({content:source.help});
  await page.evaluate(()=>{
    const settings={version:1,slot_ip_limit:4,slot_rotate_hours:24,slot_force_hours:72,slot_profile_hours:12,template_minutes:15,traffic_seconds:60};
    window.fetch=async (path,options)=>{
      window.last=path;
      if(options.body)Object.assign(settings,JSON.parse(options.body));
      return {ok:true,json:async()=>({status:'ok',settings,queued:1,worker:{healthy:true},
        nodes:[{id:2,templates:3,checked_at:'2026-12-29T12:06:01Z'}]})};
    };
  });
  await page.addScriptTag({content:source.slots});
  await page.locator('summary').click();
  await page.waitForSelector('#slot-form button[type=submit]:enabled');
  assert.equal(await page.locator('#slot-form .admin-help-button').count(),6);
  assert.equal(await page.locator('input').first().inputValue(),'4');
  const tip=page.locator('.admin-tooltip:visible');
  const field=page.locator('input').first();
  await field.hover();await field.focus();await page.waitForTimeout(380);
  assert.equal(await tip.count(),0);
  for(const btn of await page.locator('#slot-form .admin-help-button').all()){
    await btn.scrollIntoViewIfNeeded();
    if(page.viewportSize().width<500)await btn.tap();else await btn.click();
    await tip.waitFor({timeout:2000});
    const r=await tip.boundingBox();
    assert(r.x>=0&&r.y>=0&&r.x+r.width<=page.viewportSize().width+1&&r.y+r.height<=page.viewportSize().height+1);
    await page.keyboard.press('Escape');
    assert.equal(await tip.count(),0);
  }
  await field.fill('5');
  await page.locator('button[type=submit]').click();
  await page.waitForFunction(()=>window.last.endsWith('settings'));
  await page.locator('#slot-refresh').click();
  await page.waitForFunction(()=>document.querySelector('#slot-message').textContent.includes('очередь'));
  assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false);
  assert.deepEqual(errors,[]);
  console.log('slots, save, refresh, six tooltips',page.viewportSize().width,'OK');
}