async function testPolicy(page, source, backend) {
  const assert=require('node:assert/strict');
  const errors=[];
  page.on('pageerror',e=>errors.push(e.message));
  const {width,height}=page.viewportSize();
  await page.route('**/*',r=>r.abort());
  await page.exposeFunction('backend',backend);
  async function loadScreen(){
    await page.setContent('<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'+source.html);
    await page.addStyleTag({content:'*{box-sizing:border-box}body{background:#121927;color:white;font:14px sans-serif}'+source.css});
    await page.evaluate(()=>{
      document.querySelector('#view-sub-settings').classList.remove('hidden');
      window.fetch=async (path,options={})=>{
        const r=await backend({path,body:options.body||null});
        return new Response(JSON.stringify(r.data),{status:r.code});
      };
    });
    for (const key of ['time','help','slots','policy'])await page.addScriptTag({content:source[key]});
    await page.evaluate(()=>SubscriptionPolicy.open());
  }
  await loadScreen();
  const $=q=>page.locator(q);
  const form=$('#sp-form');
  assert(await form.isVisible(),await $('#sp-message').innerText());
  const box=$('[name=lifeline_domains]');
  const tip=$('.admin-tooltip:visible');
  const offsets=[];
  async function centered(){
    const rect=await $('#sp-confirm').boundingBox();
    assert(rect);
    const dx=Math.abs(rect.x+rect.width/2-width/2);
    const dy=Math.abs(rect.y+rect.height/2-height/2);
    assert(dx<=1 && dy<=1,JSON.stringify({rect,dx,dy}));
    assert(rect.x>=0&&rect.y>=0&&rect.x+rect.width<=width+1&&rect.y+rect.height<=height+1);
    offsets.push([dx,dy]);
  }
  const warning=$('#sp-domain-warning');
  const shortcuts=$('#sp-suggestions button').filter({hasText:/^\+ full:/});
  const shortcutCount=await shortcuts.count();
  if(shortcutCount){
    await box.fill('');
    await shortcuts.first().click();
    assert.match(await box.inputValue(),/^full:[^:\s]+$/);
    assert.equal(await warning.isVisible(),false);
  }
  await box.fill("full:shop.example.org,\ndomain:example.org, geosite:bad token");
  assert.match(await $('#sp-domain-error').innerText(),/Строка 2, элемент 2.*bad token.*пробелы/);
  assert(await $('#sp-apply').isDisabled());
  await box.fill('domain:lava.top,\nfull:platega.io');
  assert.equal(await warning.isVisible(),false);
  await box.press('End');
  await box.pressSequentially(', LaVa.top');
  assert(await warning.isVisible());
  assert.match(await warning.innerText(),/prolava\.top.*lava\.top\.example\.com/);
  assert(await $('#sp-form button[type=submit]').isEnabled());
  await page.getByRole('button',{name:'+ geosite:telegram',exact:true}).click();
  assert.equal(await $('#sp-domain-error').innerText(),'');
  assert.match(await $('#sp-apply-reason').innerText(),/Сохранить настройки/);
  await $('#sp-form button[type=submit]').click();
  await $('#sp-apply:enabled').waitFor();
  const persisted="domain:lava.top\nfull:platega.io\nlava.top\ngeosite:telegram";
  assert.equal(await box.inputValue(),persisted);
  assert(await warning.isVisible());
  await page.reload();
  await loadScreen();
  assert.equal(await box.inputValue(),persisted);
  assert(await warning.isVisible());
  assert(await $('#sp-apply').isEnabled());
  await $('#sp-apply').click();
  await $('#sp-confirm:visible').waitFor();
  await centered();
  assert.match(await $('#sp-explain').innerText(),/geosite:telegram/);
  await $('#sp-confirm button[value=cancel]').click();
  await page.waitForTimeout(100);
  await box.fill('geosite:telegram, full:platega.io, domain:lava.top');
  assert.equal(await warning.isVisible(),false);
  await $('#sp-form button[type=submit]').click();
  await $('#sp-apply:enabled').waitFor();
  await page.reload();
  await loadScreen();
  assert.equal(await warning.isVisible(),false);
  assert(await $('#sp-apply').isEnabled());
  await box.hover();await box.focus();await page.waitForTimeout(330);assert.equal(await tip.count(),0);
  await $("[name=links_beta]").click();
  assert(await $('#sp-confirm').isVisible());
  await centered();
  await $('#sp-confirm button[value=cancel]').click();
  await page.waitForFunction(()=>!document.querySelector('[name=links_beta]').checked);
  assert.equal(await $('[name=links_beta]').isChecked(),false);
  await $("[name=links_beta]").click();
  await $('#sp-confirm button[value=yes]').click();
  await page.waitForTimeout(100);
  await $('#sp-form button[type=submit]').click();
  await $('#sp-beta:visible').waitFor({timeout:4000});
  await $('[name=links_beta]').uncheck();
  await $('#sp-form button[type=submit]').click();
  await $('#sp-beta').waitFor({state:'hidden',timeout:4000});
  await page.evaluate(()=>{for(const d of document.querySelectorAll('#sp-form details,#slot-settings'))d.open=true});
  await $('#sp-add').click();await $('#sp-rule').click();
  await $('#slot-form button[type=submit]:enabled').waitFor({timeout:4000});
  const controls=$('#sp-form [name], #slot-form [name]');
  const buttons=$('#sp-form .admin-help-button, #slot-form .admin-help-button');
  const count=await buttons.count();
  assert(count>=22);assert.equal(count,await controls.count());
  await buttons.first().hover();await tip.waitFor({timeout:1200});
  await page.mouse.move(1,1);await tip.waitFor({state:'hidden'});
  for(const button of await buttons.all()){
    await button.scrollIntoViewIfNeeded();
    if(width<500)await button.tap();else await button.click();
    await tip.waitFor({timeout:1500});
    const p=await tip.boundingBox();
    assert(p.x>=-1&&p.y>=-1&&p.x+p.width<=width+1&&p.y+p.height<=height+1);
    await page.keyboard.press('Escape');
  }
  assert(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth+1));
  assert.deepEqual(errors,[]);
  const time=await page.evaluate(()=>ImperiaTime.format("2026-12-29T01:15:00Z"));
  const tz=await page.evaluate(()=>Intl.DateTimeFormat().resolvedOptions().timeZone);
  assert(time.includes(({UTC:"01","Europe/Moscow":"04","Asia/Almaty":"06"})[tz]+":15"));
  return {width,tz,count,time,offsets,shortcutCount,warningReload:true};
}
