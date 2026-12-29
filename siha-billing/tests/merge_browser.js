async function testMerge(page, source){
  const assert=require('node:assert/strict');
  const errors=[];
  page.on('pageerror',err=>errors.push(err.message));
  await page.route('**/*',r=>r.abort());
  await page.setContent('<!doctype html><meta name="viewport" content="width=device-width, initial-scale=1"><main></main>');
  await page.addScriptTag({content:source.time});
  await page.addScriptTag({content:source.client});
  await page.addScriptTag({content:source.summary});
  await page.evaluate(()=>{
    const r=window.report={telegram:'2345',source:21,kept:22,orders:3,payments:3,tickets:12,carry:'60',
      available:'100',reserved:'10',debt:0,phone_options:['+79012345670','+79012345671'],phone:'+79012345670',
      restricted:false,blocked:true,trial_used:true,promotions:1,
      subscriptions:[1,2,3].map(id=>({id,tier:3,name:'Тариф <тест> '+id,paid_until:'2027-01-02T03:00:00+00:00'}))};
    window.fetch=async (url,opt)=>{
      const step=url.split('/').pop(),body=JSON.parse(opt.body);
      if(step==='confirm')window.chosen=body.phone;
      const data={begin:{request_id:'id'},email:{tg_url:'https://example.invalid',attach_cmd:'/attach sample'},
        telegram:{revision:'review',report:r},confirm:{done:true}};
      return {ok:true,json:async()=>({status:'ok',...data[step]})};
    };
    window.openAccountMerge(true);
  });
  const modal=page.locator('#account-merge');
  const width=page.viewportSize().width;
  async function check(){
    assert(await modal.evaluate(d=>{
      const b=d.getBoundingClientRect();
      return b.left>=0 && b.right<=innerWidth && b.top>=0 && b.bottom<=innerHeight+1 && d.scrollWidth<=d.clientWidth+1;
    }));
  }
  page.setDefaultTimeout(3000);
  await check();
  await modal.locator('input').fill('qa@example.invalid');
  for(let i=0;i<3;i++){
    if(i>0)await modal.locator('input[name=otp]').fill('12345678');
    await modal.locator('button[type=submit]').click();
    await check();
  }
  assert.equal(await modal.locator('.merge-line').count(),3);
  assert.match(await modal.innerText(),/ограничения обоих/);
  await modal.locator('button[type=submit]').click();
  assert.equal(await page.evaluate(()=>window.chosen),undefined);
  await modal.locator('select').selectOption({index:2});
  await modal.locator('button[type=submit]').click();
  assert.equal(await page.evaluate(()=>window.chosen),'+79012345671');
  assert.match(await modal.innerText(),/Готово/);
  await page.keyboard.press('Escape');
  await modal.waitFor({state:'hidden'});
  await page.evaluate(()=>{
    document.querySelector('main').style.cssText="overflow-wrap:anywhere;max-width:100%";
    document.querySelector('main').innerHTML=mergeSummary([{when:'2026-12-29T04:05:00Z',source:21,kept:22,report:window.report}]);
  });
  assert.match(await page.locator('main').innerText(),/№21 → №22/);
  assert.match(await page.locator('main').innerText(),/Тариф <тест> 3/);
  assert.equal(await page.locator('main li').count(),3);
  assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
  assert.deepEqual(errors,[]);
  console.log('merge + history OK',width);
}