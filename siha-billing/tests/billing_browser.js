// Playwright. Isolated fixture data, no actual payment or message delivery.
async function testBilling(page,source) {
  const assert=require('node:assert/strict');
  const errors=[];
  page.setDefaultTimeout(4500);
  page.on('pageerror',e=>errors.push(e.message));
  page.on('dialog',d=>d.accept());
  await page.route('**/*',route=>route.request().url()==='https://qa.invalid/'?
    route.fulfill({contentType:'text/html',body:'<!doctype html><meta charset="utf-8"><style>body{background:#10182a}</style>'+source.html}):route.abort());
  await page.goto('https://qa.invalid/');
  await page.addStyleTag({content:source.css});
  await page.addScriptTag({content:source.time});
  await page.addScriptTag({content:source.help});
  await page.evaluate(()=>{
    document.querySelector('#view-raffles').classList.remove('hidden');
    const settings={version:1,raffle_enabled:true,accumulate_tickets:true,partner_percent:'10',
      ticket_step:100,blacklist_action:'block_raffle'};
    const person={id:1,phone:'+79000000042',user_id:42,accounts:[{user_id:42},{user_id:43}],reason:'QA',
      created_at:'2027-01-03T08:03:00Z',actor:'qa'};
    let draw=null;
    window.calls=[];
    window.fetch=async(path,opt={})=>{
      const url=new URL(path,location.href), kind=url.searchParams.get('kind');
      const action=path.split('/').pop();
      const p=opt.body?JSON.parse(opt.body):{};
      if (opt.body) window.calls.push({action,p});
      if(action==='start') draw={id:1,...p,started_at:'2027-01-03T08:03:00Z',numbers_visible:false,tickets:2,participants:2};
      if(action==='schedule') Object.assign(draw,p);
      if(action==='stop') draw.stopped_at='2027-01-04T08:03:00Z';
      if(action==='visible') draw.numbers_visible=p.visible;
      if(url.pathname.endsWith('/export')) return new Response('1;42');
      let items=draw?[draw]:[];
      if(kind==='alerts')items=[{...person,event:'chargebacked',urgent:true,order_id:'qa',draw_id:1,tickets:[1,2]}];
      if(kind==='blacklist')items=[{...person,active:true}];
      return Response.json({status:'ok',settings,items,total:items.length,alerts:1,urgent:1,healthy:true,limit:20,
        updated_at:'2027-01-01T00:00:00Z',delivery_enabled:true,result:window.emptyGap?{tickets:0,orders:0,users:0}:{tickets:4,orders:4,users:1,digest:'abc',queued:1}});
    };
  });
  await page.addScriptTag({content:source.js});
  await page.evaluate(()=>loadRaffles());
  const click=text=>page.getByText(text,{exact:true}).first().click();
  const act=()=>page.evaluate(()=>calls.map(c=>c.action));
  const fits=async()=>assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));
  await click('Настройки розыгрышей и партнёров');
  await click('Новый тираж');
  await fits();
  assert.equal(await page.locator('#view-raffles input:not([aria-describedby]),#view-raffles select:not([aria-describedby])').count(),0);
  await page.fill('[name=name]','Тираж QA');
  await page.selectOption('[name=mode]','grouped');
  await page.fill('[name=scheduled_end_at]','2032-12-30T16:30');
  await click('Открыть тираж');
  await page.waitForSelector('article');
  assert.equal(await page.evaluate(()=>calls[0].p.scheduled_end_at===new Date('2032-12-30T16:30').toISOString()),true);
  await click('Окончание и порядок нумерации');
  const date=page.locator('article [name=scheduled_end_at]');
  assert.ok((await date.inputValue()).startsWith('2032-12-30T16:30'));
  await date.fill('');
  await click('Применить');
  assert.equal(await page.evaluate(()=>calls[1].p.scheduled_end_at),null);
  const dlg=page.locator('dialog.rf-catchup');
  await click('Довыдать за паузу');
  await dlg.waitFor();
  assert.deepEqual(await dlg.locator('dd').allTextContents(),['4','4','1']);
  assert(await dlg.evaluate(el=>el.matches(':modal')&&el.scrollWidth===el.clientWidth));
  assert.deepEqual(await act(),['start','schedule','preview']);
  await page.keyboard.press('Escape');
  await dlg.waitFor({state:'detached'});
  await click('Довыдать за паузу');
  await dlg.getByText('Отмена',{exact:true}).click();
  await dlg.waitFor({state:'detached'});
  assert(!(await act()).includes('catchup'));
  await click('Довыдать за паузу');
  await dlg.getByRole('button',{name:'Подтвердить довыдачу'}).click();
  await page.waitForFunction(()=>window.calls.at(-1).action==='catchup');
  assert.deepEqual(await page.evaluate(()=>window.calls.at(-1).p),{draw_id:1,digest:'abc'});
  await page.evaluate(()=>{window.emptyGap=true});
  await click('Довыдать за паузу');
  await dlg.waitFor();
  assert.deepEqual(await dlg.locator('dd').allTextContents(),['0','0','0']);
  assert.equal(await dlg.getByRole('button').count(),1);
  await dlg.getByRole('button',{name:'Закрыть'}).click();
  await page.evaluate(()=>{window.emptyGap=false});
  await click('Остановить тираж вручную');
  await page.waitForSelector('article [name=header]');
  const download=page.waitForEvent('download');
  await click('Скачать CSV');
  assert.equal((await download).suggestedFilename(),'tickets-1.csv');
  assert.deepEqual(await act(),['start','schedule','preview','preview','preview','catchup','preview','stop']);
  await click('Показать номера участникам в ЛК/боте');
  assert.deepEqual((await act()).slice(-1),['visible']);
  await click('Разослать номера в бот');
  assert.deepEqual((await act()).slice(-1),['notify']);
  await fits();
  await click('Неразобранные · 1');
  await page.waitForSelector('article details[open]');
  assert.match(await page.innerText('article'),/#43/);
  await fits();
  await click('Заблокировать и внести телефон в ЧС');
  assert.deepEqual((await act()).slice(-1),['both']);
  await click('Чёрный список');
  await page.waitForSelector('[name=search]');
  await click('Связанные аккаунты · 2');
  await fits();
  assert.deepEqual(errors,[]);
  console.log('draw admin / local time / export / publication / alerts OK',page.viewportSize().width);
  await page.setContent('<div id="billing-message"></div><div id="billing-account"></div><button id="topup-submit"></button>');
  await page.evaluate(()=>{
    window.openModal=window.renderPayMethods=()=>{};
    window.PAY_METHOD='';window.PAY_HIDE=false;window.CABINET_TOKEN='qa';
    window.fetch=async()=>Response.json({status:'ok',account:{phone:'',available:0},balance:50,
      draws:[{id:1,name:'Тест',tickets:2,numbers:window.published?[21,22]:null}],plans:[],subscriptions:[]});
  });
  await page.addScriptTag({content:source.client});
  await page.evaluate(()=>openTopupModal());
  assert.doesNotMatch(await page.innerText('#billing-account'),/21, 22/);
  await page.evaluate(()=>{window.published=true;return openTopupModal();});
  assert.match(await page.innerText('#billing-account'),/21, 22/);
  assert.deepEqual(errors,[]);
}
