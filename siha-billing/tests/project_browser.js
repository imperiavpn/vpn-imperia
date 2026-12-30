// Real scripts, local-only assets. All project requests use the disposable PostgreSQL ASGI fixture.
// Frozen endpoints have read-only fixtures. Never send admin operations to a running instance.
async function testProject(page,source,ask){
  const assert=require('node:assert/strict');
  const faults=[],writes=[],reads=[];
  const dims=page.viewportSize();
  const zone=await page.evaluate(()=>Intl.DateTimeFormat().resolvedOptions().timeZone);
  page.on('pageerror',e=>faults.push(e.message.slice(0,120)));
  await page.route('**/*',async route=>{
    const req=route.request(),u=new URL(req.url());
    if(u.origin!=='https://test.invalid')return route.abort();
    if(u.pathname==='/admin/')return route.fulfill({contentType:'text/html',body:source.html});
    if(u.pathname.startsWith('/admin/api/project/')){
      const r=await ask({path:u.pathname,body:req.postData()});
      return route.fulfill({status:r.code,json:r.data});
    }
    if(req.method()!=='GET')writes.push(u.pathname);
    else reads.push(u.pathname);
    return route.fulfill({json:{status:'ok',cpu:{percent:1},ram:{percent:2},disk:{percent:3},items:[],servers:[],plans:[],pools:[],files:[],users:[],
      flags:[],stats:{ready:0,scheduled:0,dead:0},rows:[],domains:[],data:{},preset:{},total:0}});
  });
  await page.goto('https://test.invalid/admin/');
  await page.addStyleTag({content:'*{box-sizing:border-box}body{margin:0}.hidden,[hidden]{display:none!important}#main-col{width:100%;padding:10px}#sidebar{display:none}button{font:inherit}'+source.css});
  // The legacy admin CDN is deliberately offline in this fixture.
  await page.evaluate(()=>{window.CodeMirror={defineSimpleMode(){}};window.Chart=class{destroy(){}};});
  for(const body of source.scripts)await page.addScriptTag({content:body});
  const tab=async id=>page.evaluate(id=>switchTab(id),id);
  await page.evaluate(()=>{stopSysMetricsPoll();});
  const btn=(p,label)=>p.getByRole('button',{name:label,exact:true});
  async function editor(id) {
    await page.evaluate(k=>{if(k==='howto'||k==='apps'){switchTab('bot');switchBot(k);}else switchTab(k);},id);
    const root=page.locator('#project-'+id);
    await root.locator('.pe-save').waitFor();
    return root;
  }
  async function verify(root){
    assert(await root.evaluate(el=>el.scrollWidth<=el.clientWidth+2),'editor overflow '+await root.getAttribute('id'));
    const missing=await root.evaluate(el=>[...el.querySelectorAll('input,textarea,select')].filter(i=>!i.closest('.pe-field')?.querySelector('.admin-help-button')).map(i=>i.dataset.key));
    assert.deepEqual(missing,[]);
    await btn(root,'Предпросмотр').click();
    try {await root.locator('.pe-preview').waitFor();}
    catch{throw Error('preview '+await root.getAttribute('id')+': '+await root.locator('[role=status]').innerText());}
  }
  const main=await editor('project');
  const name=main.locator('[data-key=brand_name]');
  const tip=page.locator('#admin-tooltip');
  await name.focus();await name.hover();await page.waitForTimeout(330);assert(!await tip.isVisible());
  const help=main.locator('.admin-help-button').first();
  if(dims.width>500){
    await help.hover();await page.waitForTimeout(140);assert(!await tip.isVisible());
    await tip.waitFor();await page.mouse.move(1,1);await tip.waitFor({state:'hidden'});
    await help.click();
  }else await help.tap();
  await tip.waitFor();const bounds=await tip.boundingBox();
  assert(bounds.x>=0&&bounds.y>=0&&bounds.x+bounds.width<=dims.width+1&&bounds.y+bounds.height<=dims.height+1);
  await name.focus();assert(!await tip.isVisible());
  const old=await name.inputValue();
  const sample='QA '+dims.width+' '+zone.split('/').pop();
  await name.fill(sample);
  await verify(main);
  assert((await main.locator('.pe-preview').innerText()).includes(sample));
  await btn(main,'Сохранить').click();
  await main.locator('[role=status]').filter({hasText:'Сохранено'}).waitFor();
  assert((await page.title()).includes(sample));
  await name.fill(old); await btn(main,'Сохранить').click();
  await main.locator('[role=status]').filter({hasText:'Сохранено'}).waitFor();
  await main.locator('[data-key=appaz_publish_base_url]').fill('');
  assert(await main.locator('.pe-warning').isVisible());
  await btn(main,'Сохранить').click();
  assert((await main.locator('[role=status]').innerText()).includes('Подтвердите'));
  const apps=await editor('apps');
  assert(await apps.locator('[data-key=encoder]').count()>0);await verify(apps);
  const how=await editor('howto');
  await btn(how,'+ Набор').click();await btn(how,'+ Шаг').click();
  await how.locator('[data-key=text]').first().fill('Установить {brand_name}');
  await verify(how);
  const landing=await editor('landing');
  await landing.locator('[data-key=title_line1]').fill('Подключить {brand_name}');
  const firstTitle=await landing.locator('details summary').first().textContent();
  await landing.locator('details').first().evaluate(x=>x.open=true);
  await landing.locator('details').first().getByRole('button',{name:'↓ Ниже'}).click();
  assert.equal(await landing.locator('details summary').nth(1).textContent(),firstTitle);
  await verify(landing);
  assert((await landing.locator('.pe-preview').innerText()).includes(old));
  const pay=await editor('payments');
  await btn(pay,'+ Способ оплаты').click();
  const last=k=>pay.locator('[data-key='+k+']').last();
  await last('id').fill('qa_preview');await last('title').fill('QA СБП');
  assert(await last('site').isChecked()&&await last('bot').isChecked());
  await last('enabled').check();await last('bot').uncheck();
  await verify(pay);
  assert.equal((await pay.locator('.pe-preview').innerText()).split('QA СБП').length,2);
  await tab('files');await page.locator('#project-files button').first().waitFor();
  assert.equal(await page.locator('#project-files button').count(),4);
  await page.evaluate(()=>{window.loadPlans=()=>{};switchTab('plans');document.querySelector('#tf-settings').open=true;});
  const cooldown=page.locator('#tf-hwid-delete');
  await cooldown.waitFor();
  const cue=cooldown.locator('..').locator('.admin-help-button');
  await cooldown.focus();await page.waitForTimeout(300);assert(!await tip.isVisible());
  if(dims.width>500)await cue.click();else await cue.tap();
  await tip.waitFor();assert((await tip.innerText()).includes('Постоянные'));
  await cooldown.focus();assert(!await tip.isVisible());
  const frozen=['servers','pools','domains','cdnfronts','edgedomains','nodetokens','conntemplates','inbounds','xrayretry'];
  for(const id of frozen){
    const before=reads.length;
    await tab(id);await page.waitForTimeout(80);
    assert(await page.locator('#view-'+id).isVisible(),id);
    assert(reads.length>before,id+' read');
  }
  assert.deepEqual(writes,[]);
  assert.deepEqual(faults,[]);
  return {width:dims.width,zone,forms:5,frozen:9,writes:writes.length};
}
