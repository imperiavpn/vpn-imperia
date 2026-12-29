// Playwright. Inject only the local tariff section, its styles and scripts. No live admin API.
async function testTariffHelp(page, source) {
  const assert = require('node:assert/strict');
  const errors = [];
  const {width} = page.viewportSize();
  page.setDefaultTimeout(5000);
  page.on('pageerror', error => errors.push(error.message));
  await page.route('**/*', route => route.request().url() === 'https://qa.invalid/'
    ? route.fulfill({contentType:'text/html', body:'<!doctype html><meta charset="utf-8">'+source.html})
    : route.abort());
  await page.goto('https://qa.invalid/');
  await page.addStyleTag({content:source.css});
  await page.addScriptTag({content:source.time});
  await page.addScriptTag({content:source.help});
  await page.addScriptTag({content:source.js});
  await page.evaluate(async () => {
    const settings = {version:1, upgrade_proration_unit:'hour', upgrade_proration_rounding:'client',
      first_bonus:'50', first_threshold:'100', referral_percent:'10', ticket_step:'100',
      order_ttl_minutes:30, promo_cooldown_seconds:21600, referral_enabled:true,
      allow_referral_spend:true, block_spend_during_draw:false};
    const items = [{id:1,is_active:true,is_private:true,name:'Тест',description:'',pool_ids:[1],
      duration_days:30,sort_order:0,base_tickets:2,tiers:[{devices:1,price:'100'},{devices:3,price:'200'}]}];
    window.writes = [];
    window.fetch = async (url, opts) => {
      if (opts?.body) {
        const payload = JSON.parse(opts.body);
        window.writes.push(payload);
        if (url.endsWith('/settings')) Object.assign(settings,payload);
      }
      const result = url.endsWith('/subscriptions/42') ? {user:{user_id:42},items:[]} :
        {settings,items,pools:[{id:1,name:'Тестовый пул'}],
         trial:{enabled:true,price:0,device_limit:2,duration_days:3,pool_ids:[1]}};
      return new Response(JSON.stringify({status:'ok',...result}));
    };
    await loadPlans();
  });
  const tip = page.locator('#admin-tooltip');
  const button = name => page.locator('[name="'+name+'"]').first().locator('..').locator('.admin-help-button');
  const inside = async () => {
    const rect = await tip.boundingBox();
    assert.ok(rect && rect.x >= 0 && rect.y >= 0 &&
      rect.x + rect.width <= width && rect.y + rect.height <= page.viewportSize().height, JSON.stringify(rect));
    assert.equal(await tip.evaluate(t => t.scrollWidth > t.clientWidth),false);
  };
  const pageFits = async () => assert.ok(await page.evaluate(() =>
    document.documentElement.scrollWidth <= innerWidth && [...document.querySelectorAll('.tf-fields,dialog[open]')]
      .every(el=>el.scrollWidth <= el.clientWidth+1)));
  await page.click('#tf-settings summary');
  if (width >= 1000 || width < 500) await testHelpGeometry(page);
  assert.match(await page.innerText('#tf-pause-value'),/21600 сек = 6 ч/);
  const pause = page.locator('[name=promo_cooldown_seconds]');
  await pause.fill('0');
  assert.match(await page.innerText('#tf-pause-value'),/отключена/);
  await pause.fill('90061');
  assert.match(await page.innerText('#tf-pause-value'),/1 дн. 1 ч 1 мин 1 сек/);
  await pageFits();
  const rounding = page.locator('[name=upgrade_proration_rounding]');
  await assertQuietField(page, rounding);
  await activate(page,button('upgrade_proration_rounding'));
  assert.ok(await tip.isVisible());
  await rounding.focus();
  assert.equal(await tip.count(),0);
  for (const name of ['order_ttl_minutes','upgrade_proration_rounding','ticket_step']) {
    const trigger=button(name);
    await trigger.scrollIntoViewIfNeeded();
    await activate(page,trigger);
    assert.ok(await tip.isVisible());
    await inside();
    await activate(page,trigger);
    assert.equal(await tip.count(),0);
  }
  const referral = page.locator('[name=referral_enabled]');
  const checkHelp = referral.locator('../..').locator('button');
  await checkHelp.focus();
  await page.keyboard.press('Enter');
  await inside();
  await page.keyboard.press('Escape');
  assert.equal(await tip.count(),0);
  assert.ok(await referral.isChecked());
  assert.deepEqual(await page.evaluate(()=>window.writes),[]);
  await page.selectOption('[name=upgrade_proration_unit]','day');
  await page.click('#tf-billing [type=submit]');
  const payload = await page.evaluate(()=>window.writes[0]);
  assert.equal(payload.promo_cooldown_seconds,90061);
  assert.equal(payload.upgrade_proration_unit,'day');
  assert.equal(payload.referral_enabled,true);
  await page.click('#tf-settings summary');
  await page.click('#tf-access summary');
  await page.fill('[name=uid]','42');
  await page.click('#tf-lookup [type=submit]');
  await page.waitForSelector('#tf-owner select');
  await page.locator('#tf-owner .admin-help-button').first().click();
  await inside();
  await page.click('#tf-trial-edit');
  await button('price').click();
  assert.match(await tip.innerText(),/0 ₽.*бесплатный/);
  await inside();
  await page.click('#tf-trial-form legend button');
  assert.match(await tip.innerText(),/пулов/);
  assert.ok(await page.isChecked('#tf-trial-form [name=pool_ids]'));
  await page.click('#tf-add');
  const area = page.locator('#tf-form textarea');
  await assertQuietField(page,area);
  await activate(page,button('description'));
  assert.ok(await tip.isVisible());
  await area.focus();
  assert.equal(await tip.count(),0);
  assert.ok(await page.locator('#tf-editor').isVisible());
  await page.click('#tf-add-tier');
  const rows = page.locator('.tf-tier');
  assert.equal(await rows.count(),2);
  assert.equal(await rows.last().locator('.admin-help-button').count(),3);
  assert.equal(await page.locator('#tariffs [title]').count(),0);
  const missing = await page.evaluate(()=>[...document.querySelectorAll('#tariffs :is(input,textarea,select)')]
    .filter(x=>!x.getAttribute('aria-describedby') && !x.closest('fieldset[aria-describedby]')).map(x=>x.name));
  assert.deepEqual(missing,[]);
  await pageFits();
  for (const trigger of [page.locator('#tf-editor .tf-active button').last(),rows.last().locator('.admin-help-button').last()]) {
    await trigger.click();
    await inside();
    assert.ok(await page.locator('#tf-editor #admin-tooltip').isVisible());
    await page.keyboard.press('Escape');
    assert.equal(await tip.count(),0);
    assert.ok(await page.locator('#tf-editor').isVisible());
  }
  assert.equal(await page.isChecked('#tf-editor [name=is_private]'),false);
  await rows.last().locator('.tf-close').click();
  assert.equal(await rows.count(),1);
  assert.ok(await rows.first().locator('.tf-close').isDisabled());
  await page.keyboard.press('Escape');
  await page.getByText('Изменить',{exact:true}).click();
  assert.ok(await page.isChecked('#tf-editor [name=is_private]'));
  await page.click('#tf-form [type=submit]');
  const plan=await page.evaluate(()=>window.writes[1]);
  assert.equal(plan.is_private,true);
  assert.equal(plan.tiers.length,2);
  assert.deepEqual(plan.pool_ids,[1]);
  assert.deepEqual(errors,[]);
  console.log('tariff help OK',width);
}

async function activate(page, target) {
  if (page.viewportSize().width < 500) await target.tap();
  else await target.click();
}

// Watch insertions as well as the final state, so even a short flash fails the test.
async function assertQuietField(page, field) {
  const assert = require('node:assert/strict');
  const label = field.locator('..').locator('label');
  await page.evaluate(()=>{
    window.helpFlashes = 0;
    window.helpObserver = new MutationObserver(records=>{
      for (const record of records) {
        for (const node of record.addedNodes) if (node.id==='admin-tooltip') window.helpFlashes++;
      }
    });
    window.helpObserver.observe(document.body,{childList:true,subtree:true});
  });
  await label.hover();
  await page.waitForTimeout(1200);
  await activate(page,label);
  await field.hover();
  await field.focus();
  if (await field.evaluate(el=>el.tagName==='SELECT')) await field.selectOption('service');
  else await field.fill('42');
  await page.waitForTimeout(1200);
  const flashes = await page.evaluate(()=>{
    window.helpObserver.disconnect();
    return window.helpFlashes;
  });
  assert.equal(flashes,0,await field.getAttribute('name'));
  assert.equal(await page.locator('#admin-tooltip').count(),0);
}

// Give real fields room to scroll to either edge without changing their width or height.
async function testHelpGeometry(page) {
  const assert = require('node:assert/strict');
  const viewport = page.viewportSize();
  const tip = page.locator('#admin-tooltip');
  const uid = page.locator('#tf-lookup-uid');
  const icon = page.locator('#tf-lookup .admin-help-button');
  const center = r => r.x + r.width / 2;
  const place = async (target, edge) => {
    await page.mouse.move(1,1);
    await target.evaluate((el, edge) => {
      const r = el.getBoundingClientRect();
      const y = edge === 'top' ? 14 : edge === 'bottom' ? innerHeight - r.height - 14 :
        (innerHeight - r.height) / 2;
      window.scrollBy(0, r.top - y);
    }, edge);
  };
  async function check(target, side, expectedX) {
    await tip.waitFor({state:'visible', timeout:1800});
    const r = await tip.boundingBox(), owner = await target.boundingBox();
    const {width,height} = page.viewportSize();
    const why = JSON.stringify({width,height,side,owner,r,expectedX});
    assert.ok(r.x >= 0 && r.y >= 0 && r.x+r.width <= width && r.y+r.height <= height, why);
    if (side === 'above') assert.ok(r.y+r.height < owner.y, why);
    if (side === 'below') assert.ok(r.y > owner.y+owner.height, why);
    if (side === 'right') assert.ok(r.x > owner.x+owner.width, why);
    if (side === 'left') assert.ok(r.x+r.width < owner.x, why);
    if (expectedX !== undefined) {
      const x = Math.max(12, Math.min(expectedX - r.width/2, width - 12 - r.width));
      assert.ok(Math.abs(r.x - x) <= 2, why);
    }
    return r;
  }
  async function dismiss() {
    await page.keyboard.press('Escape');
    await page.mouse.move(1,1);
    assert.equal(await tip.count(),0);
  }
  const spacer = await page.addStyleTag({content:'body {padding-block: 100vh !important;}'});
  await page.evaluate(()=>{ document.querySelector('#tf-access').open=true; });
  await place(uid,'middle');
  await assertQuietField(page,uid);
  await place(uid,'middle');
  const field = await uid.boundingBox();
  const bounds = await icon.boundingBox();
  if (viewport.width >= 1000) {
    assert.ok(field.width>900);
    await icon.evaluate(button=>{
      button.addEventListener('pointerenter',()=>{
        const start=performance.now();
        const observer=new MutationObserver(()=>{
          if (!document.querySelector('#admin-tooltip')) return;
          window.helpDelay=performance.now()-start;
          observer.disconnect();
        });
        observer.observe(document.body,{childList:true});
      },{once:true});
    });
    await icon.hover();
    await check(icon,'above',center(bounds));
    const elapsed = await page.evaluate(()=>window.helpDelay);
    assert.ok(elapsed>=240 && elapsed<450,elapsed);
    console.log('icon hover ms',Math.round(elapsed));
    await page.mouse.move(1,1);
    assert.equal(await tip.count(),0);
    await icon.hover();
    await page.locator('[name=order_ttl_minutes]').evaluate(el=>el.focus({preventScroll:true}));
    await page.waitForTimeout(400);
    assert.equal(await tip.count(),0);
    await page.mouse.move(1,1);
  }
  await activate(page,icon);
  assert.ok(await tip.isVisible());
  const r = await check(icon,'above',center(bounds));
  assert.ok(r.y+r.height < field.y);
  await page.mouse.move(1,1);
  assert.ok(await tip.isVisible());
  await activate(page,tip);
  assert.ok(await tip.isVisible());
  if (viewport.width<500) await page.touchscreen.tap(2,2);
  else await page.mouse.click(2,2);
  assert.equal(await tip.count(),0);
  await activate(page,icon);
  assert.ok(await tip.isVisible());
  await uid.focus();
  assert.equal(await tip.count(),0);
  await activate(page,icon);
  await dismiss();
  console.log('input and label quiet, icon toggle / outside / focus / Esc OK',viewport.width);
  const first = page.locator('[name=order_ttl_minutes]');
  const last = page.locator('[name=upgrade_proration_rounding]');
  for (const [field,edge,side] of [[first,'top','below'],[last,'bottom','above']]) {
    const trigger = field.locator('..').locator('.admin-help-button');
    await place(edge==='top' ? trigger : field,edge);
    const anchor = await trigger.boundingBox();
    await activate(page,trigger);
    const r = await check(field,side,center(anchor));
    if (side==='above') assert.ok(r.y+r.height<anchor.y);
    console.log('billing',viewport.width,edge,side,'tip y',Math.round(r.y));
    await dismiss();
  }
  await page.setViewportSize({...viewport,height:210});
  for (const [field,side] of [[first,'right'],[last,'left']]) {
    await place(field,'middle');
    const trigger = field.locator('..').locator('.admin-help-button');
    await activate(page,trigger);
    const r = await check(field,viewport.width<500?'fallback':side);
    if (viewport.width<500) assert.ok(Math.abs(r.y+r.height-(page.viewportSize().height-12))<=1);
    console.log('short viewport',viewport.width,viewport.width<500?'fallback':side,'tip',Math.round(r.x),Math.round(r.y));
    await dismiss();
  }
  await page.setViewportSize(viewport);
  await spacer.evaluate(el=>el.remove());
  await page.evaluate(()=>{
    document.querySelector('#tf-access').open=false;
    window.scrollTo(0,0);
  });
}
