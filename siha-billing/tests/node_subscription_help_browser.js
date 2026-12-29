// Playwright regression for the 3x-ui subscription fieldset. No write requests.
async function testNodeSubscriptionHelp(page,source){
  const assert=require('node:assert/strict');
  const {width,height}=page.viewportSize();
  const errors=[];
  page.on('pageerror',err=>errors.push(err.message));
  await page.route('**/*',r=>r.abort());
  await page.setContent('<!doctype html><meta name="viewport" content="width=device-width, initial-scale=1"><section id="install-presets"></section>');
  await page.addStyleTag({content:'*{box-sizing:border-box}body{margin:8px;background:#101826}'+source.css});
  await page.evaluate(()=>{
    window.reads=0;
    window.writes=0;
    window.fetch=async (url,options={})=>{
      if(url!=='/admin/api/node-preset'||options.body||options.method==='POST'){
        window.writes++;
        throw Error('Unexpected request');
      }
      window.reads++;
      return {ok:true,json:async()=>({active:[],allocations:[],master:'192.0.2.1',preset:{
        zones:[],subEnable:true,subJsonEnable:true,subEncrypt:true,subPort:2096,subUpdates:12,
        subDomain:'',subClashEnable:false,subHwidRejectWithConfig:false,
        subHwidManualImportOnPage:false,subJsonAlwaysArray:false,subRateLimitEnable:false,
        subRateLimit:60,subJsonRoutingRules:'',subJsonDns:'',subTitle:'',subSupportUrl:'',subAnnounce:''
      }})};
    };
  });
  for(const key of ['help','presets'])await page.addScriptTag({content:source[key]});
  await page.evaluate(()=>loadInstallPresets());
  const section=page.locator('#np-subscription');
  const tips=section.locator('.admin-help-button');
  const popup=page.locator('.admin-tooltip:visible');
  const state=()=>section.evaluate(root=>[...root.querySelectorAll('input,textarea')].map(
    input=>[input.name,input.value,input.checked,input.disabled]));
  assert.equal(await tips.count(),17);
  assert.equal(await section.locator('details .admin-help-button').count(),5);
  assert.equal(await section.locator('.admin-help-button:visible').count(),12);
  await section.locator('summary').click();
  const before=await state();
  const field=section.locator('[name=subPort]');
  await field.hover();await field.focus();await page.waitForTimeout(330);
  await section.locator('label').first().hover();await page.waitForTimeout(330);
  assert.equal(await popup.count(),0);
  if(width>=768){
    await tips.first().scrollIntoViewIfNeeded();
    await tips.first().evaluate(btn=>{
      window.hoverDelay=null;
      btn.addEventListener('pointerenter',()=>{
        const start=performance.now();
        const obs=new MutationObserver(()=>{
          if(btn.getAttribute('aria-expanded')==='true'){
            window.hoverDelay=performance.now()-start;
            obs.disconnect();
          }
        });
        obs.observe(btn,{attributes:true,attributeFilter:['aria-expanded']});
      },{once:true});
    });
    await tips.first().hover();
    await page.waitForTimeout(150);
    assert.equal(await popup.count(),0);
    await popup.waitFor({timeout:1500});
    const delay=await page.evaluate(()=>window.hoverDelay);
    assert(delay>=265 && delay<750,'hover delay '+delay);
    await page.mouse.move(1,1);
    await popup.waitFor({state:'hidden',timeout:1000});
  }
  for(const button of await tips.all()){
    await button.scrollIntoViewIfNeeded();
    assert(await button.evaluate(b=>{
      const c=b.parentElement.querySelector('input,textarea');
      return b.type==='button' && b.textContent==='?' && b.previousElementSibling.control===c
        && b.getAttribute('aria-describedby')===c.getAttribute('aria-describedby');
    }));
    if(width<500)await button.tap();else await button.click();
    assert.equal(await popup.count(),1);
    assert.equal(await popup.innerText(),await button.evaluate(b=>b.parentElement.dataset.adminHelp));
    const r=await popup.boundingBox();
    assert(r.x>=0&&r.y>=0&&r.x+r.width<=width+1&&r.y+r.height<=height+1);
    await page.keyboard.press('Escape');
    assert.equal(await popup.count(),0);
  }
  assert.deepEqual(await state(),before);
  assert.equal(await page.locator('#install-presets form[data-dirty]').count(),0);
  await field.focus();
  const button=section.locator('[name=subPort]').locator('..').locator('button');
  await button.click();
  await field.focus();
  assert.equal(await popup.count(),0);
  await button.click();
  await field.dispatchEvent('input');
  assert.equal(await popup.count(),0);
  assert.deepEqual(await state(),before);
  assert.deepEqual(await page.evaluate(()=>[window.reads,window.writes]),[1,0]);
  assert(await section.evaluate(el=>el.scrollWidth<=el.clientWidth+1));
  assert.deepEqual(errors,[]);
  console.log(JSON.stringify({width,checked:before.length,hover:await page.evaluate(()=>window.hoverDelay),writes:0}));
}
