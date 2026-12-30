// Run with Playwright's browser, via the isolated preview listener only.
async function testClient(browser,base){
  const assert=require('node:assert/strict');
  assert.equal(base,'http://127.0.0.1:18620');
  const account='web'+Date.now()+'@example.test';
  let signed;
  for(const timezoneId of ['UTC','Europe/Moscow','Asia/Almaty']){
    for(const width of [320,390,768,1280]){
      const ctx=await browser.newContext({viewport:{width,height:width<360?580:840},timezoneId,locale:'ru-RU',reducedMotion:'reduce'});
      const page=await ctx.newPage();
      const errors=[];
      page.setDefaultTimeout(5000);
      page.on('pageerror',err=>errors.push(err.name));
      page.on('response',r=>{if(r.status()>=400)errors.push([new URL(r.url()).pathname.split('/')[1],r.status()]);});
      await page.route('**/*',route=>{
        const url=new URL(route.request().url());
        if(url.origin!==base){errors.push('external request');return route.abort();}
        return route.continue();
      });
      const click=label=>page.getByRole('button',{name:label}).first().click();
      const check=async()=>{
        await page.evaluate(()=>document.fonts.ready);
        assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false);
        assert(!/siha\s?vpn|сиха\s?впн/i.test(await page.content()));
        assert(await page.evaluate(()=>[...document.querySelectorAll('script[src],link[href],img[src]')].every(el=>el.src?.startsWith('data:')||new URL(el.src||el.href).origin===location.origin)));
      };
      await page.goto(base);
      await page.locator('#pricing .price').waitFor();
      await check();
      const site=await page.evaluate(()=>fetch('/api/site').then(r=>r.json()));
      assert(site.preview);
      assert(!site.content.terms.includes('{refund_commission}'));
      assert(!site.content.privacy.includes('[[')&&!site.content.terms.includes('[['));
      const price=site.catalog.plans[0];
      const first=Object.keys(price.price_tiers)[0];
      assert((await page.locator('.price').innerText()).includes(String(Number(price.price_tiers[first]))));
      const info=page.locator('.admin-help-button').first();
      await info.hover();await page.waitForTimeout(100);
      assert(!await page.locator('.admin-tooltip').isVisible());
      await page.locator('.admin-tooltip').waitFor();
      await page.mouse.move(0,0);await page.locator('.admin-tooltip').waitFor({state:'hidden'});
      await info.click();
      const r=await page.locator('.admin-tooltip').boundingBox();
      assert(r&&r.x>=0&&r.x+r.width<=width+1);
      await page.keyboard.press('Escape');
      await page.locator('.admin-tooltip').waitFor({state:'hidden'});
      await click(/Инструкция/);
      await page.locator('dialog[open]').waitFor();await check();
      await page.keyboard.press('Escape');
      await page.locator('dialog').waitFor({state:'hidden'});
      await click(/Перейти к оплате/);
      const field=page.locator('input[type=email]');
      await field.waitFor();
      await field.hover();await field.focus();await page.waitForTimeout(320);
      assert(!await page.locator('.admin-tooltip').isVisible());
      await page.locator('.admin-help-button').first().click();await page.locator('.admin-tooltip').waitFor();
      await field.focus();assert(!await page.locator('.admin-tooltip').isVisible());
      await check();
      if(!signed){
        await field.fill(account);await click(/Получить код/);
        const code=(await page.locator('.warn').innerText()).match(/\d{8}/)[0];
        await page.locator('input[inputmode=numeric]').fill(code);await click(/^Подтвердить$/);
        await page.waitForURL('**/cabinet');
        await click(/К оплате/);
        await click(/Подтвердить тестовую/);await page.locator('#body h3.ok').waitFor();
        await click(/^В кабинет$/);
        await click(/Тестовое устройство/);
        await page.locator('.device').first().waitFor();
        signed=await ctx.cookies();
      }else{
        await ctx.addCookies(signed);await page.evaluate(()=>sessionStorage.clear());await page.goto(base+'/cabinet');
      }
      await page.locator('.device').first().waitFor();
      await check();
      const match=await page.evaluate(async()=>{
        const r=await (await fetch('/api/me',{method:'POST',headers:{'X-Imperia':'1','Content-Type':'application/json'},body:'{}'})).json();
        return document.body.innerText.includes(ImperiaTime.format(r.access[0].paid_until).slice(0,-3));
      });
      assert(match,'cabinet local time');
      const device=page.locator('button.device').first();
      await device.focus();await page.keyboard.press('Enter');
      await page.getByRole('button',{name:'Заблокировать навсегда'}).waitFor();
      await page.getByRole('button',{name:/Удалить/}).waitFor();
      await page.keyboard.press('Escape');
      await page.waitForFunction(()=>document.activeElement?.classList.contains('device'));
      assert(!await page.locator('main select').count());
      const dev=page.locator('.credit a').first();
      assert.equal(await dev.getAttribute('href'),'https://t.me/MuhammadAmadi');
      assert.equal(await dev.getAttribute('target'),'_blank');
      assert.equal(await dev.getAttribute('rel'),'noopener noreferrer');
      assert.equal(await page.locator('.credit a').last().getAttribute('href'),'mailto:type.92@mail.ru');
      const limits=page.getByRole('button',{name:'Изменить лимит устройств'});
      if(Object.keys(price.price_tiers).length>1){
        await limits.click();
        await page.locator('dialog .button').first().waitFor();
        await check();await page.keyboard.press('Escape');
      }
      await click(/Подключить VPN/);
      await page.locator('img.qr').waitFor();
      await page.locator('img.qr').evaluate(i=>i.decode());
      assert(await page.locator('img.qr').evaluate(i=>i.naturalWidth>0));
      assert.equal(await page.locator('dialog select').count(),0);
      assert.equal(await page.locator('.app-pills').count(),0);
      assert.equal(await page.locator('.import-grid .pick').count(),Object.keys(site.apps.apps).length);
      assert.equal(await page.locator('.connect-result').evaluate(el=>el.firstElementChild.matches('img.qr')),true);
      assert(await page.locator('dialog').evaluate(el=>{
        const centered=r=>Math.abs(r.left+r.width/2-innerWidth/2)<1;
        return centered(el.getBoundingClientRect())&&centered(el.querySelector('.qr').getBoundingClientRect());
      }));
      assert.equal(await page.evaluate(()=>document.getAnimations().length),0);
      await check();
      await page.keyboard.press('Escape');
      await click(/Активировать промокод/);
      await page.locator('dialog input').first().focus();
      await check();await page.keyboard.press('Escape');
      await click(/Сбросить ссылку/);await check();await page.keyboard.press('Escape');
      await page.goto(base+'/terms');await page.locator('.article').waitFor();await check();
      await page.goto(base+'/privacy');await page.locator('.article').waitFor();await check();
      assert.deepEqual(errors,[]);
      console.log('pass',width,timezoneId);
      await ctx.close();
    }
  }
}

// Layout fixtures change only browser responses. No orders or sessions are created here.
async function testLayouts(browser,base){
  const assert=require('node:assert/strict');
  assert.equal(base,'http://127.0.0.1:18620');
  for(const width of [320,390,768,1280]){
    const ctx=await browser.newContext({viewport:{width,height:800},reducedMotion:'no-preference',locale:'ru-RU'});
    const page=await ctx.newPage(),errors=[];
    page.setDefaultTimeout(5000);
    page.on('pageerror',err=>errors.push(err.name));
    const at=new Date().toISOString(),end=new Date(Date.now()+23.8*3600000).toISOString();
    const access=Array.from({length:8},(_,i)=>({
      id:40+i*3,number:i+1,tier:20,name:'Тестовый',tiers:[2,5,10,20],blocks:[],paid_until:end,access:'FULL',sync_state:'ready',
      hwid_delete_cooldown_minutes:60,devices:Array.from({length:20},(_,j)=>({
        name:'Мой телефон',slot_num:j+1,app:'INCY',seen:at,bytes:1024,generation:1
      }))
    }));
    const draws={items:[]};
    await page.route('**/api/me',r=>r.fulfill({json:{access:access.slice().reverse(),now:at,owner:{},history:{rows:[]},
      referrals:{available:0,events:[],referral_enabled:true,terms:'50 ₽ за покупку свыше 100 ₽ и 10% с каждой оплаты.'},draws}}));
    const methods=['sbp','card','crypto','stars'].map((kind,i)=>({id:kind,title:['СБП','Карта','Криптовалюта','Stars'][i],kind}));
    const quote={tier:20,days:1,total:42,name:'Проверка',methods,detail:{},expires_minutes:30};
    await page.route('**/api/quote',r=>r.fulfill({json:quote}));
    await page.route('**/api/limits',r=>r.fulfill({json:{tier:20,options:[{tier:5},{tier:30,due:'8.25'}],
      unit:'hour',rounding:'client',end}}));
    await page.route('**/api/site',async route=>{
      const data=await (await route.fetch()).json();
      assert(data.preview);
      data.signed=true;
      data.catalog.plans=Array.from({length:7},(_,i)=>({id:i+1,duration_days:i+1,name:'Тестовый',
        price_tiers:Object.fromEntries(Array.from({length:i+1},(_,j)=>[j+1,100+j]))}));
      data.landing.pricing={visible:true,items:[]};
      data.landing.features={title:'Преимущества',visible:true,items:Array.from({length:7},(_,i)=>({title:'Опция '+i}))};
      await route.fulfill({json:data});
    });
    const check=async(sel,want)=>{
      const result=await page.locator(sel).evaluate(el=>{
        const rows=new Map(),box=el.getBoundingClientRect();
        for(const child of el.children){
          const r=child.getBoundingClientRect(),key=Math.round(r.top);
          if(!rows.has(key))rows.set(key,{n:0,width:0});
          const row=rows.get(key);row.n++;row.width=Math.abs(r.right-box.right);
        }
        return [...rows.values()];
      });
      assert(result.length&&result.every(t=>t.width<1.5),sel+' incomplete row at '+width);
      if(want)assert.deepEqual(result.map(t=>t.n),want);
    };
    await page.goto(base);
    const periods=page.locator('#pricing .options').first().getByRole('button');
    await periods.first().waitFor();
    await page.evaluate(()=>document.fonts.ready);
    await check('#features .cards');
    await check('#pricing .plan-group .options');
    const grid=[[1],[2],[3],[2,2],[3,2],[3,3],[3,3,1]];
    for(const [i,rows] of grid.entries()){
      await periods.nth(i).click();
      if(i)await check('#pricing .tier-group .options',rows);
      else assert.equal(await page.locator('#pricing .tier-group .pick').count(),0);
    }
    const names=()=>page.evaluate(()=>document.getAnimations().map(a=>a.animationName));
    assert((await names()).includes('luster'));
    await page.goto(base+'/cabinet');await page.locator('.pass').waitFor();
    await page.getByText('Ещё 23 часа').waitFor();
    assert.equal(await page.locator('.tile.ticket').count(),0);
    await check('.shortcuts',[2]);
    assert.deepEqual(await page.locator('.pill').allTextContents(),access.map((s,i)=>'Подписка № '+(i+1)));
    assert(await page.locator('.shortcuts').evaluate(el=>Math.abs(el.children[0].offsetWidth-el.children[1].offsetWidth)<2));
    assert((await names()).includes('tide'));
    const strip=page.locator('.subscriptions');
    if(width<=390){
      await page.locator('.subscriptions.fade-right:not(.fade-left)').waitFor();
      assert(await strip.evaluate(el=>getComputedStyle(el).scrollbarWidth==='none'&&
        getComputedStyle(el,'::-webkit-scrollbar').display==='none'&&getComputedStyle(el).maskImage!=='none'&&el.scrollWidth>el.clientWidth));
      await strip.evaluate(el=>el.scrollLeft=el.scrollWidth);
      await page.locator('.subscriptions.fade-left:not(.fade-right)').waitFor();
      await strip.evaluate(el=>el.scrollLeft=0);
      await page.locator('.subscriptions.fade-right:not(.fade-left)').waitFor();
    }
    await page.locator('.pill').first().focus();await page.keyboard.press('ArrowRight');
    assert.equal(await page.locator('.pill[aria-pressed=true]').textContent(),'Подписка № 2');
    assert(await page.locator('.pill[aria-pressed=true]').evaluate(b=>b===document.activeElement));
    await page.waitForFunction(()=>document.querySelectorAll('.board').length===1&&!document.querySelector('.swap-before'));
    await page.locator('.roster.more-devices').waitFor();
    const left=await page.locator('.pass').boundingBox(),right=await page.locator('.roster').boundingBox();
    if(width===1280){
      assert(Math.abs(left.height-right.height)<1);
      const positions=await page.locator('.pass-actions>.button').evaluateAll(bs=>bs.map(b=>b.offsetTop));
      assert.equal(new Set(positions).size,1);
    }
    await page.locator('.device-list').evaluate(el=>el.scrollTop=el.scrollHeight);
    await page.waitForFunction(()=>!document.querySelector('.more-devices'));
    const last=page.locator('.device').last();
    await last.focus();await page.keyboard.press('Enter');
    await page.getByRole('button',{name:'Удалить (блок 60 мин)'}).waitFor();
    await page.keyboard.press('Tab');assert(await page.evaluate(()=>document.activeElement.closest('dialog')!==null));
    await page.keyboard.press('Escape');
    await page.waitForFunction(()=>document.activeElement===document.querySelectorAll('.device')[19]);
    const close=async()=>{
      await page.keyboard.press('Escape');
      await page.locator('dialog').waitFor({state:'hidden'});
    };
    await page.locator('dialog').waitFor({state:'hidden'});
    await page.locator('button[data-focus=limits]').click();
    await page.locator('.lower-options').waitFor();
    assert(!(await page.locator('#body').innerText()).includes('округление'));
    const help=page.locator('.lower-options .admin-help-button');
    await help.click();await page.locator('.admin-tooltip').waitFor();
    assert((await page.locator('.admin-tooltip').innerText()).includes('продлении'));
    await page.keyboard.press('Escape');await close();
    const renew=page.getByRole('button',{name:'Продлить',exact:true});
    await renew.click();await page.locator('.pay-option').first().waitFor();
    assert.equal(await page.locator('dialog select').count(),0);
    assert.equal(await page.locator('.pay-option').count(),4);
    await page.locator('.pay-option').nth(2).click();
    assert.equal(await page.locator('.pay-option[aria-pressed=true]').textContent(),'Криптовалюта');
    assert(await page.locator('dialog').evaluate(el=>el.clientWidth>=el.scrollWidth));
    await page.locator('.close').click();
    await page.locator('dialog').waitFor({state:'hidden'});
    assert(await renew.evaluate(b=>getComputedStyle(b).outlineStyle==='none'));
    quote.methods=methods.slice(0,3).map((m,i)=>i===1?{...m,title:'Карточный эквайринг'}:m);
    await renew.click();await page.locator('.pay-option').first().waitFor();
    const tiles=page.locator('.payment-tiles');
    for(const selected of [0,2,1]){
      if(selected)await page.locator('.pay-option').nth(selected).click();
      const valid=await tiles.evaluate((grid,idx)=>[...grid.children].every((b,i)=>{
        const tick=b.querySelector('.check'),style=getComputedStyle(tick),r=tick.getBoundingClientRect();
        const visible=style.visibility==='visible'&&Number(style.opacity)>0&&r.width>0&&r.height>0;
        const label=b.querySelector('span').getBoundingClientRect();
        return b.getAttribute('aria-pressed')===String(i===idx)&&visible===(i===idx)&&
          (!visible||(r.left>=label.right&&r.right<=b.getBoundingClientRect().right));
      }),selected);
      assert(valid,'tick for '+selected+' at '+width);
    }
    await page.waitForTimeout(300);
    const sizes=await tiles.evaluate(grid=>{
      const center=el=>{const r=el.getBoundingClientRect();return r.top+r.height/2;};
      return [...grid.children].map(b=>{
        const title=b.querySelector('span'),r=b.getBoundingClientRect();
        return {height:r.height,width:r.width,top:r.top,full:grid.getBoundingClientRect().width,
          lines:Math.round(title.offsetHeight/parseFloat(getComputedStyle(title).lineHeight)),
          aligned:[...b.children].every(el=>!el.getClientRects().length||Math.abs(center(b)-center(el))<1),
          fit:b.clientWidth>=b.scrollWidth&&b.scrollHeight<=b.clientHeight,
          clean:getComputedStyle(b).outlineStyle==='none'&&getComputedStyle(b).borderWidth==='1px'};
      });
    });
    const [sbp,card,crypto]=sizes;
    assert(sizes.length===3&&sizes.every(x=>x.aligned&&x.fit&&x.clean),JSON.stringify(sizes));
    assert(Math.abs(sbp.width-card.width)<1&&sbp.height===card.height&&sbp.top===card.top);
    assert(sbp.lines===1&&card.lines===2&&crypto.lines===1,JSON.stringify(sizes));
    assert(Math.abs(crypto.width-crypto.full)<1&&crypto.height>=52&&crypto.height<=56);
    await page.keyboard.press('Tab');
    assert(await page.locator('.pay-option').nth(2).evaluate(b=>b.matches(':focus-visible')&&getComputedStyle(b).outlineStyle!=='none'));
    await close();
    quote.methods=[{id:'one',kind:'payment',title:'СБП · Карта · Криптовалюта'}];
    await renew.click();await page.locator('.pay-single').waitFor();
    assert.equal(await page.locator('dialog select,.pay-option').count(),0);
    assert((await page.locator('.pay-single').innerText()).includes('Криптовалюта'));
    await close();
    draws.items=[{active:true,name:'Тираж',tickets:0}];
    await page.reload();await page.locator('button.ticket').waitFor();
    await check('.shortcuts',width>=1000?[3]:width===768?[2,1]:[1,1,1]);
    draws.items=[{active:false,name:'Завершён',numbers:[1,3],tickets:2}];
    await page.reload();await page.getByText('Тираж завершён',{exact:true}).waitFor();
    assert.equal(await page.locator('.tile.ticket small').textContent(),'Завершён');
    await page.emulateMedia({reducedMotion:'reduce'});
    assert.deepEqual(await names(),[]);
    assert(await page.evaluate(()=>document.documentElement.scrollWidth===innerWidth));
    assert.deepEqual(errors,[]);
    console.log('layouts, 1..7 choices, 8 subscriptions, 20 devices, keyboard, reduced motion',width);
    await ctx.close();
  }
}

// Verify the independent supersampled layer, then sample the stationary masks.
async function testGeometry(browser,base){
  const assert=require('node:assert/strict');
  assert.equal(base,'http://127.0.0.1:18620');
  for(const width of [320,390,768,1280])for(const deviceScaleFactor of [1,2]){
    const page=await browser.newPage({viewport:{width,height:880},deviceScaleFactor,reducedMotion:'no-preference'});
    page.setDefaultTimeout(5000);
    async function checkRing(selector){
      await page.waitForFunction(sel=>document.querySelector(sel+' .lace-source')?.hidden,selector);
      // Test media changes before manually seeking the Web Animation.
      await page.emulateMedia({reducedMotion:'reduce'});
      await page.waitForFunction(sel=>{
        const c=document.querySelector(sel+' canvas');
        return !c.getAnimations().length&&getComputedStyle(c).transform==='none';
      },selector);
      await page.emulateMedia({reducedMotion:'no-preference'});
      await page.waitForFunction(sel=>document.querySelector(sel+' canvas').getAnimations().length===1,selector);
      const result=await page.locator(selector).evaluate(el=>{
        const ring=el.querySelector('canvas'),face=el.querySelector('.seal-crown');
        const spin=ring.getAnimations()[0],box=el.getBoundingClientRect();
        const timing=spin.effect.getTiming();
        spin.pause();
        const ctx=ring.getContext('2d'),size=ring.width;
        const alpha=()=>ctx.getImageData(0,0,size,size).data;
        const initial=alpha(),crown=face.getBoundingClientRect();
        let drift=0;
        for(let i=0;i<16;++i){
          spin.currentTime=timing.duration*i/16;
          const rc=ring.getBoundingClientRect(),cc=face.getBoundingClientRect();
          drift=Math.max(drift,Math.hypot((rc.left+rc.right-box.left-box.right)/2,
             (rc.top+rc.bottom-box.top-box.bottom)/2),Math.abs(cc.left-crown.left));
        }
        const unchanged=alpha().every((n,i)=>n===initial[i]);
        const center=initial[(Math.floor(size/2)*size+Math.floor(size/2))*4+3];
        return {size,expected:2*Math.ceil(box.width*devicePixelRatio),dpr:devicePixelRatio,drift,center,
          static:unchanged&&initial.some((v,i)=>i%4===3&&v>0),mask:getComputedStyle(ring).maskImage,
          linear:timing.easing==='linear'&&timing.iterations===Infinity&&timing.duration===130000};
      });
      assert(result.static&&result.linear&&result.size===result.expected&&result.dpr===deviceScaleFactor
        &&result.drift<.05&&!result.center&&result.mask==='none',JSON.stringify(result));
      return result.drift;
    }
    await page.goto(base);
    await page.locator('#pricing').waitFor();
    await page.evaluate(()=>document.fonts.ready);
    await page.waitForTimeout(300);
    const drift=await checkRing('.intro .seal');
    const beam=async selector=>{
      const card=page.locator(selector);
      const positions=await card.evaluate(el=>{
        const anim=el.getAnimations({subtree:true}).find(a=>a.animationName==='luster');
        anim.pause();
        return [0,90,180,270,360].map((deg,i)=>{
          anim.currentTime=(deg+18)/360*anim.effect.getTiming().duration;
          const style=getComputedStyle(el,'::before');
          const glint=parseFloat(style.getPropertyValue('--glint'));
          return Math.abs(glint-([18,108,198,288,18][i]))<.01&&style.maskComposite.split(', ').every(m=>m==='exclude')
             &&style.backgroundImage.includes('conic-gradient')&&style.inset==='0px'&&style.padding==='2px';
        });
      });
      assert(positions.every(Boolean),'perimeter '+selector+': '+positions);
    };
    await beam('#pricing');
    assert.equal(await page.locator('.intro .ripple').count(),3);
    await page.route('**/api/site',async r=>{
      const data=await (await r.fetch()).json();assert(data.preview);data.signed=true;await r.fulfill({json:data});
    });
    const row={id:500,number:1,tier:2,devices:[],blocks:[],name:'Тариф',tiers:[2],access:'FULL',sync_state:'ready',
      paid_until:new Date(Date.now()+3600000).toISOString()};
    await page.route('**/api/me',r=>r.fulfill({json:{now:new Date().toISOString(),owner:{},access:[row],
      history:{rows:[]},referrals:{available:0},draws:{items:[]}}}));
    await page.goto(base+'/cabinet');await page.locator('.pass').waitFor();
    await page.waitForTimeout(300);await checkRing('.pass .seal');
    await beam('.pass');assert.equal(await page.locator('.pass .ripple').count(),3);
    // Isolate each mask as white on black, then sample the hole and both visible sides.
    const isolate=await page.addStyleTag({content:[
      '.pass{background:black!important}.pass:before,.pass .seal img,.pass .seal canvas,.pass .ripple{visibility:hidden}',
      '.wave-frame,.pass .halo-track{background:white!important}.pass .halo-track{--wave-fade:linear-gradient(white,white)}',
      '.pass .waves{opacity:0!important}'
    ].join('')});
    for(const layer of ['.wave-frame','.halo-track']){
      const card=page.locator('.pass');
      await card.evaluate((el,show)=>{
        for(const target of el.querySelectorAll('.wave-frame,.halo-track'))
          target.style.visibility=target.matches(show)?'visible':'hidden';
      },layer);
      const png=await card.screenshot();
      const samples=await card.evaluate(async(el,picture)=>{
        const img=new Image();img.src='data:image/png;base64,'+picture;await img.decode();
        const canvas=document.createElement('canvas');
        canvas.width=img.width;canvas.height=img.height;
        const ctx=canvas.getContext('2d');ctx.drawImage(img,0,0);
        const box=el.getBoundingClientRect(),seal=el.querySelector('.seal').getBoundingClientRect();
        const radius=seal.width/2*devicePixelRatio;
        const cx=(seal.left-Math.floor(box.left))*devicePixelRatio+radius;
        const cy=(seal.top-Math.floor(box.top))*devicePixelRatio+radius;
        return [.6,.78,.9,1.08].map(factor=>{
          const values=Array.from({length:16},(_,i)=>{
            const a=i*Math.PI/8;
            return ctx.getImageData(cx+radius*factor*Math.cos(a),cy+radius*factor*Math.sin(a),1,1).data[0];
          });
          return factor<.712||factor>.952?Math.min(...values):Math.max(...values);
        });
      },png.toString('base64'));
      assert(samples[0]>230&&samples[1]<25&&samples[2]<25&&samples[3]>230,layer+' '+width+' '+samples);
    }
    await isolate.evaluate(el=>el.remove());
    await page.locator('.pass .wave-frame,.pass .halo-track').evaluateAll(nodes=>nodes.forEach(n=>n.style.removeProperty('visibility')));
    const open=page.getByRole('button',{name:'+ Новая подписка'});
    await open.click();
    await page.locator('dialog[open]').waitFor();
    await page.waitForTimeout(290);
    await page.locator('.close').click();
    assert(await page.evaluate(()=>!document.querySelector('dialog').open));
    await page.locator('dialog').waitFor({state:'hidden'});
    assert(await open.evaluate(el=>document.activeElement===el&&getComputedStyle(el).outlineStyle==='none'));
    await page.keyboard.press('Tab');
    assert(await page.evaluate(()=>getComputedStyle(document.activeElement).outlineStyle!=='none'));
    await page.reload();
    await page.emulateMedia({reducedMotion:'reduce'});
    await open.click();
    assert.equal(await page.evaluate(()=>document.getAnimations().length),0);
    await page.keyboard.press('Escape');
    assert.equal(await page.evaluate(()=>document.getAnimations().length),0);
    console.log(width,'DPR',deviceScaleFactor,'max ring drift px',drift,'contour and focus OK');
    await page.close();
  }
}

// Emulate app registrations and a beta response. Never open external handlers or write the OS clipboard.
async function testConnection(browser,base){
  const assert=require('node:assert/strict');
  assert.equal(base,'http://127.0.0.1:18620');
  const agents={Windows:'Windows NT 10.0',iOS:'iPhone; CPU iPhone OS like Mac OS X',Android:'Linux; Android 14',macOS:'Macintosh; Intel Mac OS X',Linux:'X11; Linux'};
  for(const width of [320,390,768,1280])for(const reducedMotion of ['no-preference','reduce']){
    const os=Object.keys(agents)[([320,390,768,1280].indexOf(width)+(reducedMotion==='reduce'?1:0))];
    const page=await browser.newPage({viewport:{width,height:width<360?585:800},reducedMotion,
      userAgent:'Mozilla/5.0 ('+agents[os]+') AppleWebKit/537.36 Chrome/131 Safari/537.36'});
    page.setDefaultTimeout(4800);
    const errors=[];
    page.on('pageerror',e=>errors.push(e.name));
    await page.addInitScript(()=>Object.defineProperty(navigator,'clipboard',{value:{writeText:async t=>{window.copiedForTest=t;}}}));
    const original=base+'/sub/preview',encoded='happ://crypt5/DEMO';
    const imports={alpha:'happ://add/'+original,tun:'v2raytun://import/'+original,incy:'incy://import/'+original};
    let count=0;
    await page.route('**/*',async r=>{
      const req=r.request(),url=new URL(req.url());
      if(url.origin!==base){errors.push('external');return r.abort();}
      if(url.pathname==='/api/site'){
        const data=await (await r.fetch()).json();
        assert(data.preview);data.signed=true;
        const store=Object.fromEntries(['Google Play','APK','App Store','Windows','macOS / DMG','Linux'].map((k,i)=>[k,'https://test.invalid/'+i]));
        data.apps={apps:{alpha:{title:'HAPP',encoder:'happ',store:{iOS:''}},
          tun:{title:'v2RayTun',encoder:'v2raytun',store},incy:{title:'INCY',encoder:'incy',store:{}}},
          order:['alpha','tun','incy'],os_layout:{iOS:[{app:'alpha'},{app:'tun'}],Android:[{app:'tun'}],
            Windows:[{app:'alpha'},{app:'incy'}],Linux:[{app:'incy'}]}};
        data.content.howto={devices:[
          {key:'phone',title:'iOS',os:'iOS'},{key:'macOS',title:'macOS',os:'iOS'},
          ...['Android','Windows','Linux'].map(os=>({key:os,title:os,os}))
        ],sets:{'WINDOWS/alpha':[{text:'HAPP для ПК'}],'phone/alpha':[{text:'HAPP для iPhone'}],
          'macOS':[{text:'Для Mac'}],tun:[{text:'Импорт v2RayTun'}],alpha:[{text:'Общие шаги HAPP'}],
          Linux:[{text:'Система Linux'}],'*':[{text:'Общий способ подключения'}]}};
        return r.fulfill({json:data});
      }
      if(url.pathname==='/api/me')return r.fulfill({json:{access:[{id:1,number:1,name:'Тест',tier:2,devices:[],tiers:[2],blocks:[],
        access:'FULL',links_beta:true,paid_until:new Date(Date.now()+3600000).toISOString()}],
        now:new Date().toISOString(),owner:{},history:{rows:[]},referrals:{},draws:{items:[]}}});
      if(url.pathname==='/api/connection'){
        count++;
        const p=req.postDataJSON();
        assert(p.encrypted?p.app==='alpha':!p.app);
        return r.fulfill({json:{url:p.encrypted?encoded:original,encrypted:p.encrypted,imports:p.encrypted?{alpha:encoded}:imports,
          qr:'data:image/svg+xml,'+encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100"/>')}});
      }
      return r.continue();
    });
    await page.goto(base+'/cabinet');
    const connect=page.getByRole('button',{name:'Подключить VPN'});
    const focusStyle=el=>el.matches(':focus-visible')&&getComputedStyle(el).outlineStyle!=='none';
    await page.getByRole('button',{name:'Продлить',exact:true}).focus();
    await page.keyboard.press('Shift+Tab');
    assert(await connect.evaluate(focusStyle));
    await connect.click();
    await page.locator('.copy-link').waitFor();
    await page.locator('dialog .close').click();
    await page.locator('dialog').waitFor({state:'hidden'});
    assert(await connect.evaluate(el=>getComputedStyle(el).outlineStyle==='none'));
    count=0;
    await connect.click();
    const modal=page.locator('dialog'),copy=modal.locator('.copy-link');
    await copy.waitFor();await page.evaluate(()=>document.fonts.ready);await page.waitForTimeout(330);
    const geometry=()=>modal.evaluate(el=>{
      const rect=node=>{
        const {x,y,width,height}=node.getBoundingClientRect();
        return [x,y,width,height];
      };
      return [rect(el),rect(el.querySelector('.qr')),rect(el.querySelector('.copy-link'))];
    });
    await copy.scrollIntoViewIfNeeded();
    const before=await geometry();
    for(const [x,y,w,h] of before.slice(0,2))assert(Math.abs(x+w/2-width/2)<1);
    assert(Math.abs(before[0][1]+before[0][3]/2-(width<360?585:800)/2)<1);
    const bg=()=>copy.evaluate(b=>getComputedStyle(b).backgroundImage);
    const start=await bg();
    for(const x of [10,70,130]){
      await copy.hover({position:{x,y:11}});assert.equal(await bg(),start);
      assert.deepEqual(await geometry(),before);
    }
    await copy.click();await page.getByText('Скопировано ✓',{exact:true}).waitFor();
    assert(await page.evaluate(text=>window.copiedForTest===text,original));
    assert.deepEqual(await geometry(),before);assert.equal(await modal.locator('.feedback').count(),0);
    assert.deepEqual(await modal.locator('.import-grid a').evaluateAll(as=>as.map(a=>a.getAttribute('href'))),Object.values(imports));
    const links=()=>modal.locator('a.store-link').evaluateAll(as=>as.map(a=>a.href.split('/').pop()));
    assert.deepEqual(await links(),{Windows:['3'],Android:['0','1'],iOS:['2'],macOS:['4'],Linux:['5']}[os]);
    await page.getByText('Скопировать ссылку',{exact:true}).waitFor();
    assert.deepEqual(await geometry(),before);
    await modal.locator('.os-button').click();
    await modal.locator('.download-filter').getByText('Android',{exact:true}).click();
    assert.deepEqual(await links(),['0','1']);
    await modal.locator('.download-filter').getByText('v2RayTun',{exact:true}).click();
    assert.equal((await links()).length,6);
    assert.equal(count,1);
    assert(await modal.evaluate(el=>el.scrollWidth===el.clientWidth));
    const howto=modal.locator('.connection-guide');
    const heading=modal.locator('.connection-guide>summary');
    await heading.click();
    await howto.locator('.guide-entry .step').waitFor();
    assert(await heading.evaluate(el=>getComputedStyle(el).outlineStyle==='none'));
    assert.equal(await howto.locator('.guide-os [aria-pressed=true]').textContent(),os);
    const step=howto.locator('.guide-entry .copy');
    assert.equal(await step.textContent(),{Windows:'HAPP для ПК',Android:'Импорт v2RayTun',iOS:'HAPP для iPhone',
      macOS:'Для Mac',Linux:'Система Linux'}[os]);
    const choose=async(cls,label)=>howto.locator(cls).getByRole('button',{name:label,exact:true}).click();
    await choose('.guide-os','Windows');
    await choose('.guide-apps','INCY');
    assert.equal(await step.textContent(),'Общий способ подключения');
    await choose('.guide-os','iOS');
    assert.equal(await step.textContent(),'HAPP для iPhone');
    await choose('.guide-apps','v2RayTun');
    assert.equal(await step.textContent(),'Импорт v2RayTun');
    await choose('.guide-os','macOS');
    assert.equal(await step.textContent(),'Для Mac');
    const summary=howto.locator('.guide-entry>summary');
    await summary.click();
    assert(await summary.evaluate(el=>getComputedStyle(el).outlineStyle==='none'));
    await page.keyboard.press('Shift+Tab');
    await page.keyboard.press('Tab');
    assert(await summary.evaluate(focusStyle));
    await page.keyboard.press('Enter');
    await step.waitFor();
    assert(await summary.evaluate(s=>{
      const css=getComputedStyle(s),bottom=s.getBoundingClientRect().bottom;
      return bottom+parseFloat(css.outlineOffset)+parseFloat(css.outlineWidth)<s.nextElementSibling.getBoundingClientRect().top;
    }));
    assert.equal((await links()).length,6);
    assert(await modal.evaluate(el=>el.scrollWidth===el.clientWidth));
    assert.equal(count,1);
    await modal.locator('.beta-options input').check();
    await modal.getByRole('button',{name:'Подготовить ссылку для HAPP'}).click();
    await modal.locator('.import-grid a.current').waitFor();
    assert.equal(await modal.locator('.import-grid a.current').getAttribute('href'),encoded);
    await copy.click();
    assert(await page.evaluate(t=>window.copiedForTest===t,encoded));
    if(reducedMotion==='reduce')assert.equal(await page.evaluate(()=>document.getAnimations().length),0);
    assert.deepEqual(errors,[]);
    console.log('connect',width,os,reducedMotion,'center + hover + copy + import + stores + beta OK');
    await page.close();
  }
}

// Reuse an isolated 20-slot preview session. Intercept schedule so this never changes a user's limit.
async function testDevicePicker(browser,base,signed){
  const assert=require('node:assert/strict');
  assert.equal(base,'http://127.0.0.1:18620');
  for(const [width,height] of [[320,580],[390,840],[768,690],[1280,860],[768,360]]){
    const timezoneId=width===320?'Asia/Almaty':width===390?'Europe/Moscow':'UTC';
    const ctx=await browser.newContext({viewport:{width,height},locale:'ru-RU',timezoneId,hasTouch:width<500,
      reducedMotion:width===320||width===768?'reduce':'no-preference'});
    await ctx.addCookies(signed);
    const page=await ctx.newPage(),errors=[];
    page.setDefaultTimeout(5000);
    page.on('pageerror',e=>errors.push(e.name));
    let choices=null;
    await page.route('**/api/schedule',route=>{
      choices=route.request().postDataJSON();return route.fulfill({json:{done:true}});
    });
    await page.goto(base+'/cabinet');
    const device=page.locator('button.device');
    await device.nth(19).waitFor();
    assert.equal(await device.count(),20);
    const names=await device.locator('strong').allTextContents();
    assert.deepEqual(names.slice(0,3),['DESKTOP-L4J77RP_x86_64','iPhone 15 Pro','PC | Windows 10 Pro']);
    assert.equal(names[18],'Устройство № 19');
    assert.equal(await device.first().locator('.device-client').textContent(),'Happ 4.7.2 · Windows\u00a010');
    assert.equal(await device.first().locator('time').textContent(),'10 часов назад');
    assert.equal(await device.nth(2).locator('.device-client').textContent(),'v2RayTun 3.10.15 · Windows\u00a010 Pro');
    assert(await device.nth(5).locator('time').evaluate(t=>t.textContent===ImperiaTime.format(t.dateTime).slice(0,-3)));
    assert(!(await page.locator('.device-list').innerText()).includes('Windows Windows'));
    await device.first().click();
    await page.locator('dialog').getByText('Добавлено',{exact:true}).waitFor();
    await page.keyboard.press('Escape');
    await page.locator('dialog').waitFor({state:'hidden'});
    await page.getByRole('button',{name:'Изменить лимит устройств'}).click();
    await page.getByRole('button',{name:'Уменьшить до 5 устройств'}).click();
    const modal=page.locator('dialog'),rows=modal.locator('.keep-choice'),list=modal.locator('.keep-list');
    const save=modal.getByRole('button',{name:'Сохранить выбор'});
    await save.waitFor();await page.evaluate(()=>document.fonts.ready);
    await modal.evaluate(async el=>{
      for(const node of [el,el.querySelector('h2')]){
        await Promise.all(node.getAnimations().map(anim=>anim.finished));
      }
    });
    assert.deepEqual(await rows.locator('strong').allTextContents(),names);
    assert.equal(await modal.locator('.admin-help-button').count(),0);
    assert.equal(await modal.locator('.keep-count').textContent(),'Выбрано 0 из 5');
    assert(await save.isDisabled());
    assert((await modal.innerText()).includes('которые останутся активными после продления'));
    const layout=()=>modal.evaluate(el=>{
      const list=el.querySelector('.keep-list'),r=list.getBoundingClientRect();
      const bounds=['#modal-title','.keep-count','.primary'].map(sel=>{
        const {top,bottom}=el.querySelector(sel).getBoundingClientRect();return [top,bottom];
      });
      return {bounds,fits:bounds[0][0]>=0&&bounds[1][1]<=r.top&&r.bottom<=bounds[2][0]&&bounds[2][1]<=innerHeight&&
        r.height>62&&list.scrollHeight>list.clientHeight&&el.scrollHeight<=el.clientHeight+1&&el.scrollWidth<=el.clientWidth+1&&list.scrollWidth<=list.clientWidth+1};
    });
    const first=await layout();
    assert(first.fits,'picker overflow at '+width+'×'+height+' '+JSON.stringify(first));
    const pick=async i=>width<500?rows.nth(i).tap():rows.nth(i).click();
    const border=await rows.first().evaluate(el=>getComputedStyle(el).borderTopColor);
    for(const i of [0,1,2,3,19])await pick(i);
    await page.waitForTimeout(210);
    assert.equal(await modal.locator('.keep-count').textContent(),'Выбрано 5 из 5');
    assert.equal(await list.locator('input:disabled').count(),15);
    assert(await save.isEnabled());
    assert.notEqual(await rows.first().evaluate(el=>getComputedStyle(el).borderTopColor),border);
    assert(await rows.nth(4).evaluate(el=>Number(getComputedStyle(el).opacity)<1));
    assert(await list.evaluate(el=>el.scrollTop>0));
    assert.deepEqual(await layout(),first);
    await pick(19);assert(await save.isDisabled());
    assert.equal(await list.locator('input:disabled').count(),0);
    await pick(18);
    await save.click();await modal.waitFor({state:'hidden'});
    assert(choices&&choices.tier===5&&new Set(choices.keep).size===5);
    assert(choices.keep.every(k=>/^[a-f0-9]{24}$/.test(k)));
    assert.deepEqual(errors,[]);
    console.log('20 → 5',width,height,timezoneId,'metadata, count, internal scroll, deselection and payload OK');
    await ctx.close();
  }
}

// All responses involving a production flag, active draws and full slots stay inside the browser.
async function testPolish(browser,base){
  const assert=require('node:assert/strict');
  assert.equal(base,'http://127.0.0.1:18620');
  for(const width of [320,390,768,1280])for(const reducedMotion of ['no-preference','reduce']){
    const ctx=await browser.newContext({viewport:{width,height:width===320?580:800},reducedMotion,timezoneId:'Asia/Almaty',locale:'ru-RU'});
    const page=await ctx.newPage();page.setDefaultTimeout(5200);
    const errors=[];
    page.on('pageerror',err=>errors.push(err.name));
    const at=new Date().toISOString();
    const rows=[1,2].map(n=>({name:'Демо',slot_num:n,app:'Happ',seen:at,app_version:'4.7',os:'Windows',os_version:'10'}));
    let full=false,untitled=false;
    const sub={id:75,tier:2,name:'Тестовый',days:10,price:15,tiers:[2,5,10,20],blocks:[],access:'FULL',
      sync_state:'ready',paid_until:new Date(Date.now()+3600000).toISOString()};
    const start='2026-12-30T21:15:00Z';
    await page.route('**/api/site',async r=>{
      const data=await (await r.fetch()).json();
      assert(data.preview===true);data.preview=false;data.signed=true;
      // Even if stale labels are present, an explicit false must dominate.
      await r.fulfill({json:data});
    });
    await page.route('**/api/me',r=>r.fulfill({json:{now:at,owner:{},access:[{...sub,devices:full?rows:rows.slice(0,1)}],
      history:{rows:[]},referrals:{available:0},draws:{items:[
        {id:21,name:untitled?'':'Снежный приз',active:true,started_at:start,tickets:2},
        {id:20,name:'Листопад',active:false,started_at:'2026-10-12T10:00:00Z',stopped_at:'2026-10-31T12:00:00Z',show_history_period:true,tickets:1,numbers:[2]},
        {id:19,name:'',active:false,started_at:'2026-09-10T00:00:00Z',stopped_at:'2026-09-25T00:00:00Z',show_history_period:false,tickets:1,numbers:[3]}]}}}));
    await page.route('**/api/limits',r=>r.fulfill({json:{tier:2,options:[{tier:5,due:'8.25'}],unit:'hour',end:sub.paid_until}}));
    await page.route('**/api/connection',r=>r.fulfill({json:{url:'https://test.invalid/sub/demo',imports:{},
      qr:'data:image/svg+xml,'+encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100"/>')}}));
    const halo=async selector=>{
      const result=await page.locator(selector).evaluate(async el=>{
        if(el.closest('.pass')&&getComputedStyle(el,'::before').content!=='none')return false;
        const track=el.querySelector('.halo-track'),ring=track.querySelector('.ripple');
        if(matchMedia('(prefers-reduced-motion: reduce)').matches)
          return getComputedStyle(track).display==='none'&&ring.getAnimations().length===0;
        const rect=el.getBoundingClientRect(),outer=track.getBoundingClientRect();
        // Compare with the actual outer stroke, not the transparent edges of the SVG viewBox.
        const xml=await (await fetch(el.querySelector('img').src)).text();
        const svg=new DOMParser().parseFromString(xml,'image/svg+xml');
        const path=svg.querySelector('#lace'),length=path.getTotalLength();
        const stroke=Number(svg.querySelector('.filigree g').getAttribute('stroke-width'));
        let max=0;
        for(let i=0;i<512;i++){
          const point=path.getPointAtLength(length*i/512);
          max=Math.max(max,Math.hypot(point.x,point.y));
        }
        const radius=(max+stroke/2)*rect.width/svg.documentElement.viewBox.baseVal.width;
        const css=getComputedStyle(track),edge=outer.width*parseFloat(css.getPropertyValue('--lace-edge'))/200;
        if(Math.abs(edge-radius)>.15||css.maskImage==='none'||css.backgroundImage==='none')return false;
        for(const target of track.children){
          const anim=target.getAnimations()[0];if(!anim)return false;
          anim.pause();
          const timing=anim.effect.getTiming();
          for(const k of [0,.08,.25,.5,.75,.99]){
            anim.currentTime=timing.delay+timing.duration*(1+k);
            const r=target.getBoundingClientRect();
            if(k===.08&&Number(getComputedStyle(target).opacity)<.2)return false;
            if(k<=.08&&Math.abs(r.width/2-radius)>.4)return false;
            if(r.width/2<radius-.15||r.width>outer.width+.1||Math.abs(r.left+r.width/2-rect.left-rect.width/2)>.1)return false;
          }
        }
        return true;
      });
      assert(result,'wave overlap '+selector+' at '+width);
    };
    await page.goto(base);await page.locator('.intro .seal').waitFor();
    await page.waitForTimeout(300);await halo('.intro .seal');
    await page.goto(base+'/cabinet');await page.locator('.pass').waitFor();
    await page.waitForTimeout(300);await halo('.pass .seal');
    assert(!(await page.locator('main').innerText()).includes('Режим проверки'));
    assert.equal(await page.locator('.add-device').count(),0);
    assert.equal(await page.locator('.plan').textContent(),'Тестовый · 10 дней · 2 устройства · 15 ₽');
    assert.equal(await page.getByText('Удалить подписку',{exact:true}).count(),0);
    const open=page.getByRole('button',{name:'Подключить VPN'});
    await open.click();await page.locator('.copy-link').waitFor();
    assert.equal(await page.locator('.slot-alert').count(),0);
    await page.keyboard.press('Escape');await page.locator('dialog').waitFor({state:'hidden'});
    assert.equal(await page.locator('.tile.ticket small').textContent(),'Снежный приз');
    await page.locator('.tile.ticket').click();
    assert.equal(await page.locator('.draw-title').textContent(),'Снежный приз');
    await page.getByRole('button',{name:'Билеты и тиражи'}).click();
    const history=await page.locator('dialog').innerText();
    assert.match(history,/Билет №\s*2/);
    assert(history.includes('ТИРАЖ Листопад')&&history.includes('Тираж №19 от 10.09.2026'));
    assert(history.includes('12.10.2026 — 31.10.2026')&&!history.includes('25.09.2026'));
    full=true;untitled=true;
    await page.reload();await open.waitFor();
    assert.equal(await page.locator('.tile.ticket small').textContent(),'Тираж №21 от 31.12.2026');
    await open.click();await page.locator('dialog img.qr').waitFor();await page.locator('.copy-link').waitFor();
    assert((await page.locator('.slot-alert').innerText()).includes('2 из 2'));
    assert(await page.locator('dialog').evaluate(el=>el.scrollWidth===el.clientWidth));
    await page.locator('.slot-alert').getByRole('button',{name:'Освободить место'}).click();
    await page.locator('dialog').waitFor({state:'hidden'});
    await page.waitForFunction(()=>document.activeElement?.matches('.roster .device')&&
      document.activeElement.getBoundingClientRect().bottom<=innerHeight);
    await page.keyboard.press('Enter');
    await page.getByText('Заблокировать навсегда',{exact:true}).waitFor();
    await page.keyboard.press('Escape');
    await page.locator('dialog').waitFor({state:'hidden'});
    await open.click();
    await page.locator('.slot-alert').getByRole('button',{name:'Изменить лимит'}).click();
    await page.getByText('Лимит устройств',{exact:true}).waitFor();
    assert.equal(await page.locator('.slot-alert').count(),0);
    if(reducedMotion==='reduce')assert.equal(await page.evaluate(()=>document.getAnimations().length),0);
    assert.deepEqual(errors,[]);
    console.log('pass',width,reducedMotion,'halo, production, full slots, history, price');
    await ctx.close();
  }
}

// Probe both sides of the layout changes without creating any orders.
async function testCard(browser,base){
  const assert=require('node:assert/strict');
  assert.equal(base,'http://127.0.0.1:18620');
  const page=await browser.newPage({viewport:{width:1280,height:840},locale:'ru-RU'});
  const errors=[];
  page.on('pageerror',err=>errors.push(err.message));
  page.setDefaultTimeout(5000);
  const at=new Date().toISOString();
  const subscription={id:1,number:1,name:'Тестовый',tier:2,tiers:[1,2,5],price:5,days:1,
    access:'FULL',sync_state:'ready',paid_until:new Date(Date.now()+23.5*3600000).toISOString(),
    blocks:[],devices:[
      {slot_num:1,name:'PC | Windows 10 Pro',app:'v2RayTun',app_version:'3.10.15',os:'Windows',os_version:'Windows 10 Pro',seen:at},
      {slot_num:2,name:'iPhone 15 Pro',app:'Happ',app_version:'4.7.2',os:'iOS',os_version:'18.4',seen:at}
    ]};
  await page.route('**/api/site',async r=>{
    const data=await (await r.fetch()).json();
    assert(data.preview===true);
    data.signed=true;
    data.brand.support_url='https://support.invalid';
    await r.fulfill({json:data});
  });
  await page.route('**/api/me',r=>r.fulfill({json:{now:at,owner:{},access:[subscription],
    history:{rows:[]},referrals:{available:10},draws:{items:[{id:2,active:true,name:'Тест',tickets:1}]}}}));
  await page.goto(base+'/cabinet');await page.locator('.pass').waitFor();
  await page.evaluate(()=>document.fonts.ready);await page.waitForTimeout(330);
  const clients=await page.locator('.device-client').allTextContents();
  assert.deepEqual(clients,['v2RayTun 3.10.15 · Windows\u00a010 Pro','Happ 4.7.2 · iOS\u00a018.4']);
  const widths=[320,360,361,390,520,521,540,590,591,680,700,701,768,840,900,901,950,1024,1100,1150,1180,1200,1280];
  for(const width of widths){
    await page.setViewportSize({width,height:800});
    const result=await page.evaluate(()=>{
      const rect=el=>el.getBoundingClientRect();
      const bounds=selector=>rect(document.querySelector(selector));
      const card=bounds('.pass'),halo=bounds('.pass .halo-track');
      const text=bounds('.pass-head'),actions=bounds('.pass-actions');
      const clean=el=>el.scrollWidth<=el.clientWidth+1&&rect(el).left>=0&&rect(el).right<=innerWidth;
      const single=el=>{
        const range=document.createRange();range.selectNodeContents(el);
        return new Set([...range.getClientRects()].map(r=>Math.round(r.top))).size===1;
      };
      const buttons=[...document.querySelectorAll('.pass-actions .button')];
      const [primary,renew,change]=buttons.map(rect);
      const links=[...document.querySelectorAll('.cab-links .link')];
      const plan=bounds('.plan');
      const dots=[...document.querySelectorAll('.plan .segment-dot')];
      const [orders,people,draw]=[...document.querySelectorAll('.shortcuts .tile')].map(rect);
      const near=(a,b)=>Math.abs(a-b)<1;
      return {
        outside:Math.min(halo.top-card.top,card.right-halo.right),
        textGap:halo.left-text.right,actionGap:actions.top-halo.bottom,
        buttons:buttons.every(el=>single(el)&&clean(el)),
        rows:near(primary.top,renew.top)?(near(primary.top,change.top)?1:0):
          near(primary.width,actions.width)&&near(renew.top,change.top)&&near(renew.width,change.width)?2:0,
        plan:clean(document.querySelector('.plan'))&&dots.length===3&&dots.every(el=>{
          const dot=rect(el),part=rect(el.parentElement);
          return near(dot.right,part.left)&&near(dot.top,part.top)&&part.right<=plan.right+1&&
            (near(part.left,plan.left)?dot.right<=plan.left+1:dot.left>=plan.left-1);
        }),
        links:links.length===3&&links.every(clean)&&links[2].textContent==='Поддержка',
        raffle:near(orders.top,people.top)&&draw.top>orders.top?
          near(draw.width,bounds('.shortcuts').width)&&near(orders.width,people.width):true,
        overflow:document.documentElement.scrollWidth>innerWidth
      };
    });
    const details=width+' px '+JSON.stringify(result);
    assert(result.outside>=12&&result.textGap>=7&&result.actionGap>=12,details);
    assert(result.buttons&&result.rows&&result.plan&&result.links&&result.raffle&&!result.overflow,details);
    if(width<=540||width>=901&&width<=1180)assert.equal(result.rows,2,details);
    if(width===1280)assert.equal(result.rows,1,details);
  }
  assert.deepEqual(errors,[]);
  console.log('card, halo, device versions, actions, links, ticket grid OK',widths.join(','));
  await page.close();
}

// Exercise the same picker in all three surfaces. Quotes stay in the browser fixture.
async function testPlanCards(browser,base){
  const assert=require('node:assert/strict');
  assert.equal(base,'http://127.0.0.1:18620');
  for(const width of [320,390,768,1280])for(const reducedMotion of ['no-preference','reduce']){
    const page=await browser.newPage({viewport:{width,height:820},deviceScaleFactor:1,reducedMotion});
    page.setDefaultTimeout(5000);
    let active=true,empty=true,intent;
    const errors=[];
    page.on('pageerror',err=>errors.push(err.name));
    await page.route('**/api/site',async r=>{
      const data=await (await r.fetch()).json();
      assert(data.preview);
      data.signed=true;data.landing.pricing={visible:true,title:'Тарифы'};
      data.catalog={draw_active:active,plans:[
        {id:11,name:'1 месяц',description:'Доступ для семьи',duration_days:30,base_tickets:1,price_tiers:{8:1200,4:650,2:350}},
        {id:22,name:'Тестовый',duration_days:1,base_tickets:0,price_tiers:{2:5}},
        {id:33,name:'3 месяца',duration_days:90,base_tickets:3,price_tiers:{1:950,4:1300}},
        {id:44,name:'Год',duration_days:365,base_tickets:6,price_tiers:{1:3500}},
        {id:55,name:'Семейный',duration_days:7,base_tickets:0,price_tiers:{10:499}}
      ]};
      if(active){
        data.catalog.plans.pop();
        data.catalog.ticket_counts={11:{2:1,4:1,8:3},22:{2:0},33:{1:3,4:4},44:{1:6}};
      }
      await r.fulfill({json:data});
    });
    const row={id:500,number:1,tier:2,devices:[],blocks:[],name:'Тариф',tiers:[2],access:'FULL',sync_state:'ready',
      paid_until:new Date(Date.now()+3600000).toISOString()};
    await page.route('**/api/me',r=>r.fulfill({json:{now:new Date().toISOString(),owner:{},access:empty?[]:[row],
      history:{rows:[]},referrals:{available:0},draws:{items:active?[{id:1,active:true,tickets:0}]:[]}}}));
    await page.route('**/api/quote',r=>{
      intent=r.request().postDataJSON().intent;
      return r.fulfill({json:{tier:intent.tier,days:30,total:1200,name:'1 месяц',tickets:active?3:null,methods:[],detail:{},expires_minutes:30}});
    });
    for(const mode of ['landing','empty','modal']){
      empty=mode!=='modal';active=mode!=='empty';
      await page.goto(base+(mode==='landing'?'/':'/cabinet'));
      if(mode==='modal')await page.getByRole('button',{name:'+ Новая подписка'}).click();
      const offer=page.locator('#pricing'),plans=offer.locator('.plan-group .pick'),tiers=offer.locator('fieldset:not(.plan-group) .pick');
      await plans.first().waitFor();await page.evaluate(()=>document.fonts.ready);
      const count=active?4:5;
      assert.equal(await plans.count(),count);
      assert.equal(await offer.locator('.plan-group legend').count(),mode==='modal'?0:1);
      assert(!/Начните с тарифа|Срок подписки/.test(await page.locator('main').innerText()));
      assert.deepEqual(await offer.locator('.plan-name').allTextContents(),['1 месяц','Тестовый','3 месяца','Год','Семейный'].slice(0,count));
      assert.deepEqual(await offer.locator('.plan-description').allTextContents(),['Доступ для семьи']);
      assert.deepEqual(await offer.locator('.plan-tickets').allTextContents(),active?['1 билет','3 билета','6 билетов']:[]);
      assert.deepEqual(await offer.locator('.plan-meta>span:first-child').allTextContents(),
        ['от 2 устройств','до 2 устройств','от 1 устройства','до 1 устройства','до 10 устройств'].slice(0,count));
      assert.equal(await plans.first().locator('.plan-price').textContent(),'от 350 ₽');
      assert.equal(await plans.nth(1).locator('.plan-price').textContent(),'5 ₽');
      assert(await offer.locator('.plan-group .options').evaluate(el=>{
        const rows=new Map(),box=el.getBoundingClientRect();
        if(document.documentElement.scrollWidth>innerWidth||box.left<0||box.right>innerWidth)return false;
        for(const child of el.children){
          if(child.scrollWidth>child.clientWidth+1)return false;
          const rc=child.getBoundingClientRect(),top=Math.round(rc.top);
          if(!rows.has(top))rows.set(top,[]);
          rows.get(top).push(rc);
        }
        if(el.children.length===4&&box.width>240&&rows.size!==2)return false;
        return [...rows.values()].every(row=>Math.abs(row[0].left-box.left)<1&&Math.abs(row.at(-1).right-box.right)<1
          &&row.every(rc=>Math.abs(rc.width-row[0].width)<1&&Math.abs(rc.height-row[0].height)<1));
      }),mode+' at '+width);
      assert.equal(await plans.first().locator('.plan-discount').count(),0);
      assert.equal(await plans.nth(1).locator('.plan-month').count(),0);
      assert.equal(await plans.nth(2).locator('.plan-month>span').first().textContent(),'317 ₽/мес');
      assert.equal(await plans.nth(2).locator('.plan-discount').textContent(),'−10%');
      assert.equal(await tiers.count(),3);
      assert.deepEqual(await offer.locator('.rate-amount').allTextContents(),['175 ₽','162,50 ₽','150 ₽']);
      const units=await tiers.evaluateAll(buttons=>buttons.map(b=>{
        const text=b.querySelector('.tier-rate').innerText.replace(/\s+/g,' ').trim();
        return {text,h:b.offsetHeight,fits:b.scrollWidth<=b.clientWidth+1&&b.scrollHeight<=b.clientHeight+1};
      }));
      assert(units.every(u=>u.h===units[0].h&&u.fits&&/₽ (за 1|\/) устр\. в мес\.$/.test(u.text)),JSON.stringify(units));
      assert.equal(await offer.getByText('Цена за одно устройство в месяц').count(),0);
      const detail=offer.locator('.offer-detail');
      const changed=await detail.evaluate(el=>{
        const buttons=el.querySelectorAll('.pick'),amount=el.querySelector('b');
        const before=el.getBoundingClientRect().height;
        buttons[2].click();
        return {relative:Math.abs(before-el.getBoundingClientRect().height),same:amount===el.querySelector('b')&&buttons[2]===el.querySelectorAll('.pick')[2],
          timing:amount.getAnimations().map(a=>a.effect.getTiming().duration)};
      });
      assert(changed.same);
      if(reducedMotion==='reduce')assert.deepEqual(changed.timing,[]);
      else assert(changed.timing.includes(260)&&changed.relative<1,JSON.stringify(changed));
      assert.equal((await offer.locator('.price b').textContent()).replace(/\s/g,''),'1200₽');
      assert.equal(await offer.locator('.device-saving').textContent(),'Экономия 14% за устройство');
      assert.equal(await offer.locator('.ticket-result').isVisible(),active);
      if(active)assert.equal(await offer.locator('.ticket-result').textContent(),'Вы получите 3 билета');
      if(mode==='landing')assert.equal(new URL(page.url()).searchParams.get('tier'),'8');
      assert(await offer.evaluate(el=>{
        const picks=el.querySelectorAll('.plan-group .pick'),before=el.querySelector('.tier-group .pick');
        picks[2].click();return before===el.querySelector('.tier-group .pick');
      }));
      await plans.nth(1).click();
      assert.equal(await tiers.count(),0);assert.equal(await offer.locator('.price b').textContent(),'5 ₽');
      assert.equal(await offer.locator('.price small').textContent(),'Итого за 1 день');
      if(active)assert.equal(await offer.locator('.ticket-result').textContent(),'Билеты не начисляются');
      await plans.first().click();await tiers.nth(2).click();
      await offer.getByRole('button',{name:'Перейти к оплате'}).click();
      await page.getByRole('heading',{name:'Покупка'}).waitFor();
      assert.deepEqual([intent.operation,intent.plan_id,intent.tier],['grant',11,8]);
      assert.equal(await page.locator('#body .ticket-result').isVisible(),active);
      if(active)assert.equal(await page.locator('#body .ticket-result').textContent(),'Вы получите 3 билета');
    }
    assert.deepEqual(errors,[]);
    console.log(width,reducedMotion,'landing / empty / modal, tickets, grid, tiers and quote OK');
    await page.close();
  }
}

// No provider navigation or purchases. Check the browser clock, stable nodes and payment semantics.
async function testPayments(browser,base){
  const assert=require('node:assert/strict');
  assert.equal(base,'http://127.0.0.1:18620');
  for(const width of [320,390,768,1280])for(const reducedMotion of ['no-preference','reduce']){
    const page=await browser.newPage({viewport:{width,height:820},deviceScaleFactor:1,reducedMotion});
    page.setDefaultTimeout(5000);
    const errors=[];
    page.on('pageerror',err=>errors.push(err.name));
    const now=new Date().toISOString(),expiry=new Date(Date.now()+7200000).toISOString();
    const rows=['confirmed','pending','confirmed','expired','canceled'].map((status,i)=>({
      id:'payment-'+i,status,total:350,name:i===0?'Тестовый':'1 месяц',days:i===0?10:31,
      tier:[2,4,10,2,2][i],operation:['grant','renew','upgrade','grant','renew'][i],created_at:now,expires_at:expiry
    }));
    const sub={id:1,tier:2,devices:[],blocks:[],name:'Первый',tiers:[2,4],access:'FULL',sync_state:'ready',paid_until:expiry};
    await page.route('**/api/site',async r=>{
      const data=await (await r.fetch()).json();assert(data.preview);
      data.signed=true;await r.fulfill({json:data});
    });
    await page.route('**/api/me',r=>r.fulfill({json:{now,owner:{},history:{rows},referrals:{available:0},draws:{items:[]},
      access:[sub,{...sub,id:2,tier:4,name:'Второй',next_tier:2,devices:[{slot_num:1,name:'Телефон',seen:now}]},
        {...sub,id:3,tier:5,name:'Третий',devices:[{slot_num:1,name:'Ноутбук',seen:now}]}]}}));
    await page.route('**/api/order',r=>r.fulfill({json:{...rows[1],reserved:0,external:350}}));
    await page.goto(base+'/cabinet');await page.locator('.pass .lace-source[hidden]').waitFor({state:'attached'});
    await page.waitForTimeout(300);
    const check=await page.evaluate(async()=>{
      const el=q=>document.querySelector(q);
      const selectors=['.board','.pass','.pass-actions','.device-list','.seal canvas','.wave-frame'];
      const kept=selectors.map(el),ring=el('.seal canvas'),spin=ring.getAnimations()[0];
      const start=performance.now(),angle=spin?.currentTime,host=el('.board-host'),before=host.offsetHeight;
      document.querySelectorAll('.pill')[1].click();
      const during=host.offsetHeight,animations=el('.pass-copy').getAnimations().map(a=>a.effect.getTiming().duration);
      await new Promise(resolve=>setTimeout(resolve,360));
      const delta=performance.now()-start;
      const elapsed=spin?spin.currentTime-angle:0;
      const same=kept.every((node,i)=>el(selectors[i])===node);
      const rates=[];
      if(spin){
        spin.pause();
        for(const hz of [60,120,144]){
          // Sample the browser timeline at the same physical time for each nominal refresh rate.
          for(let frame=0;frame<=hz;frame++)spin.currentTime=frame*1000/hz;
          rates.push(new DOMMatrix(getComputedStyle(ring).transform).b);
        }
      }
      return {delta,elapsed,same,rates,before,during,after:host.offsetHeight,animations,
        overflow:document.documentElement.scrollWidth>innerWidth};
    });
    assert(check.same&&!check.overflow,JSON.stringify(check));
    if(reducedMotion==='reduce')assert(!check.elapsed&&!check.animations.length);
    else{
      assert(Math.abs(check.delta-check.elapsed)<100&&check.animations.includes(800),JSON.stringify(check));
      assert(Math.abs(check.during-check.before)<2&&check.after===check.before,JSON.stringify(check));
      assert(check.rates.every(b=>Math.abs(b-Math.sin(2*Math.PI/130))<.00001));
    }
    const movement=await page.evaluate(async()=>{
      const el=q=>document.querySelector(q),pass=el('.pass'),seal=el('.pass .seal');
      const surface=el('.waves'),tide=surface.getAnimations()[0];
      const rim=pass.getAnimations({subtree:true}).find(a=>a.animationName==='luster');
      const rect=seal.getBoundingClientRect(),trace=[];
      const mask=getComputedStyle(el('.wave-frame')).maskImage;
      if(tide){
        tide.pause();
        for(let i=0;i<15;i++){
          tide.currentTime=4400+i*1000/60;
          const style=getComputedStyle(surface);
          trace.push(new DOMMatrix(style.transform).m41);
        }
        tide.play();
      }
      const buttons=document.querySelectorAll('.pill');
      const shells=['.pass','.roster','.roster h3','.shortcuts','.pass-window','.device-window'];
      const layout=()=>shells.flatMap(q=>{
        const r=el(q).getBoundingClientRect();
        return [r.left+scrollX,r.top+scrollY,r.width,r.height];
      });
      const initial=layout(),stable=()=>layout().every((value,i)=>Math.abs(value-initial[i])<1);
      const inspect=async idx=>{
        const previous=[...document.querySelectorAll('.swap-before')];
        buttons[idx].click();
        const copies=[...document.querySelectorAll('.swap-before')];
        const positions=[];
        for(const target of ['.pass-copy','.device-list']){
          const incoming=el(target+':not(.swap-before)'),outgoing=el(target+'.swap-before');
          if(!outgoing)continue;
          const clip=incoming.parentElement,{width:w,height:h}=clip.getBoundingClientRect();
          const sample=node=>{
            const animation=node.getAnimations()[0],timing=animation.effect.getTiming();
            const frames=animation.effect.getKeyframes();
            const transform=frames.map(k=>new DOMMatrix(k.transform));
            return [timing.duration,...transform.flatMap(t=>[t.m41,t.m42]),...frames.map(k=>Number(k.opacity))];
          };
          positions.push({w,h,incoming:sample(incoming),outgoing:sample(outgoing),
            clipped:getComputedStyle(clip).overflow==='hidden'&&clip===outgoing.parentElement});
        }
        await new Promise(resolve=>requestAnimationFrame(resolve));
        const loc=seal.getBoundingClientRect();
        return {positions,old:copies.length,stable:stable(),
          safe:previous.every(c=>!c.isConnected)&&copies.every(c=>c.inert&&c.getAttribute('aria-hidden')==='true'&&!c.querySelector('.seal,.wave-frame,.roster h3')),
          stationary:Math.abs(loc.x-rect.x)<.1&&Math.abs(loc.y-rect.y)<.1&&seal===el('.pass .seal')
            &&pass===el('.pass')&&getComputedStyle(pass).transform==='none'&&getComputedStyle(pass).opacity==='1'
            &&(!rim||pass.getAnimations({subtree:true}).includes(rim))};
      };
      // Tab 2 is still entering. Interrupt with 1 → 2 → 3 without waiting for completion.
      const left=await inspect(0),right=await inspect(1),last=await inspect(2);
      const selected=el('.pass-copy .plan').textContent.includes('Третий')&&el('.roster .chip').textContent==='1 из 5';
      const finished=[...document.querySelectorAll('.slide-window')].flatMap(n=>n.getAnimations({subtree:true}));
      await Promise.allSettled(finished.map(a=>a.finished));
      await new Promise(resolve=>requestAnimationFrame(resolve));
      return {trace,left,right,last,selected,stable:stable(),mask:mask.includes('radial-gradient')&&mask===getComputedStyle(el('.wave-frame')).maskImage,
        unmasked:getComputedStyle(surface).maskImage==='none'&&!surface.querySelector('mask,animate,animateTransform')
           &&!surface.querySelector('svg').getAnimations({subtree:true}).length,
        clean:!document.querySelector('.swap-before,.pushing'),duration:tide?.effect.getTiming().duration};
    });
    assert(movement.mask&&movement.unmasked&&movement.clean&&movement.stable&&movement.selected,JSON.stringify(movement));
    for(const [side,direction] of [[movement.left,-1],[movement.right,1],[movement.last,1]]){
      assert(side.safe&&side.stable&&side.stationary&&side.old===(reducedMotion==='reduce'?0:2),JSON.stringify(side));
      if(reducedMotion!=='reduce'){
        assert.equal(side.positions.length,2);
        for(const {incoming,outgoing,w,h,clipped} of side.positions){
          const x=h>=w?direction*w:0,y=h<w?direction*h:0;
          const close=(actual,expected)=>actual.every((n,i)=>Math.abs(n-expected[i])<.01);
          assert(clipped&&close(incoming,[800,x,y,0,0,.15,1])&&close(outgoing,[800,0,0,-x,-y,1,0]),JSON.stringify(side));
        }
      }
    }
    if(reducedMotion==='reduce')assert.equal(movement.trace.length,0);
    else assert(movement.duration===9000&&movement.trace.every((n,i,a)=>!i||n>a[i-1]&&n-a[i-1]<1),JSON.stringify(movement.trace));
    await page.getByText('Третий',{exact:false}).first().waitFor();
    assert.equal(await page.locator('.roster .chip').textContent(),'1 из 5');
    await page.locator('.pill').first().click();await page.locator('.pill').nth(1).click();
    assert.equal(await page.locator('.board').count(),1);
    await page.locator('.tile.orders').click();await page.getByRole('heading',{name:'Платежи'}).waitFor();
    assert.deepEqual((await page.locator('.payment-title').allTextContents()).slice(0,3),
      ['Тестовый · 10 дней · 2 устройства','Продление · 1 месяц · 4 устройства','Увеличение лимита до 10 устройств']);
    const colors=await page.locator('.payment-row .payment-status').evaluateAll(nodes=>nodes.map(el=>getComputedStyle(el).color));
    assert.deepEqual(colors,['rgb(147, 223, 185)','rgb(237, 202, 137)','rgb(147, 223, 185)','rgb(175, 179, 185)','rgb(175, 179, 185)']);
    assert(await page.locator('dialog').evaluate(el=>el.scrollWidth<=el.clientWidth+1));
    assert.equal(await page.locator('.pay-now').count(),1);
    await page.locator('.pay-now').click();await page.getByText('Подтвердить тестовую оплату').waitFor();
    assert.equal(new URL(page.url()).searchParams.get('order'),'payment-1');
    assert.deepEqual(errors,[]);
    console.log(width,reducedMotion,'payments, interruptible 800 ms push, subpixel waves, simulated 60/120/144 Hz OK');
    await page.close();
  }
}

// Catch the former corner cutout and verify both sides of the directional mask.
async function testSlideEdges(browser,base){
  const assert=require('node:assert/strict');
  assert.equal(base,'http://127.0.0.1:18620');
  const page=await browser.newPage({viewport:{width:1280,height:840},deviceScaleFactor:1,reducedMotion:'no-preference'});
  page.setDefaultTimeout(7500);
  const now=new Date().toISOString();
  const sub={tier:8,tiers:[2,4,8],blocks:[],access:'FULL',sync_state:'ready',
    paid_until:new Date(Date.now()+7200000).toISOString(),
    devices:Array.from({length:6},(_,i)=>({slot_num:i+1,name:'Телефон '+i,seen:now}))};
  await page.route('**/api/site',async r=>{
    const data=await (await r.fetch()).json();
    assert(data.preview);data.signed=true;await r.fulfill({json:data});
  });
  await page.route('**/api/me',r=>r.fulfill({json:{now,owner:{},history:{rows:[]},referrals:{},draws:{items:[]},
    access:[{...sub,id:1,name:'Первый'},{...sub,id:2,name:'Второй',next_tier:2}]}}));
  for(const width of [320,390,768,1280]){
    await page.setViewportSize({width,height:840});
    await page.goto(base+'/cabinet');
    await page.locator('.pass .lace-source[hidden]').waitFor({state:'attached'});
    await page.evaluate(()=>document.fonts.ready);await page.waitForTimeout(300);
    const frame=await page.evaluate(()=>{
      document.querySelectorAll('.pill')[1].click();
      const el=q=>document.querySelector(q),area=el('.pass-window'),stamp=el('.pass .seal');
      const moving=el('.pass-copy').getAnimations()[0];
      const animations=el('.board').getAnimations({subtree:true});
      for(const a of animations)a.pause();
      // Half the distance is earlier than half the time on the easing curve.
      let lo=0,hi=moving.effect.getTiming().duration;
      for(let i=0;i<24;i++){
        moving.currentTime=(lo+hi)/2;
        if(moving.effect.getComputedTiming().progress<.5)lo=moving.currentTime;else hi=moving.currentTime;
      }
      for(const a of animations)if(a.effect.target.closest('.slide-window'))a.currentTime=hi;
      const style=n=>getComputedStyle(n),layer=n=>Number(style(n).zIndex);
      const button=el('.swap-before [data-focus="limits"]').getBoundingClientRect(),seal=stamp.getBoundingClientRect();
      return {progress:moving.effect.getComputedTiming().progress,
        overlap:button.left<seal.right&&button.right>seal.left&&button.top<seal.bottom&&button.bottom>seal.top,
        clear:[stamp,el('.pass canvas')].every(n=>style(n).backgroundColor==='rgba(0, 0, 0, 0)'&&style(n).backgroundImage==='none'),
        behind:[stamp,el('.wave-frame')].every(n=>layer(n)<layer(area))&&
          [...document.querySelectorAll('.pass .seal,.pass .seal *,.wave-frame,.wave-frame *')].every(n=>style(n).pointerEvents==='none'),
        intact:style(area).clipPath==='none'};
    });
    assert(Math.abs(frame.progress-.5)<.001&&frame.clear&&frame.behind&&frame.intact,JSON.stringify(frame));
    if(width===1280)assert(frame.overlap);
    // White paper above the real decoration reveals any missing interior pixels.
    await page.addStyleTag({content:'.roster,.pass{background:black!important}.slide-window{background:white!important}.slide-window>*{visibility:hidden!important}'});
    const axes=[];
    for(const selector of ['.pass-window','.device-window']){
      const area=page.locator(selector),png=await area.screenshot();
      const sample=await area.evaluate(async(el,picture)=>{
        const img=new Image();img.src='data:image/png;base64,'+picture;await img.decode();
        const c=document.createElement('canvas'),ctx=c.getContext('2d');
        const w=c.width=img.width,h=c.height=img.height;
        ctx.drawImage(img,0,0);
        const rgba=ctx.getImageData(0,0,w,h).data;
        const pixel=(x,y)=>rgba[4*(y*w+x)+2];
        let lowest=255;
        for(let y=17;y<h-17;y++)for(let x=17;x<w-17;x++)lowest=Math.min(lowest,pixel(x,y));
        const vertical=el.clientHeight<el.clientWidth;
        const edge=n=>vertical?pixel(w>>1,n):pixel(n,h>>1);
        const last=(vertical?h:w)-1;
        return {lowest,axis:el.dataset.pushAxis,vertical,
          ends:[edge(2),edge(7),edge(16),edge(last-2),edge(last-7),edge(last-16)]};
      },png.toString('base64'));
      assert(sample.lowest>248&&sample.axis===(sample.vertical?'y':'x'),JSON.stringify(sample));
      for(const i of [0,3])assert(sample.ends[i]<75&&sample.ends[i+1]>85&&sample.ends[i+1]<185&&sample.ends[i+2]>235,JSON.stringify(sample));
      axes.push(sample.axis);
    }
    console.log(width,'half travel, intact foreground and soft edges',axes.join('/'));
  }
  await page.close();
}

// Exercise the UI with browser-local responses. No client devices, bans or subscriptions are modified.
async function testDeviceUX(browser,base){
  const assert=require('node:assert/strict');
  assert.equal(base,'http://127.0.0.1:18620');
  for(const width of [320,390,768,1280]){
    const page=await browser.newPage({viewport:{width,height:width===320?640:840},reducedMotion:'reduce',locale:'ru-RU'});
    page.setDefaultTimeout(6000);
    const errors=[],requests=[];
    page.on('pageerror',err=>errors.push(err.message));
    const at=new Date().toISOString();
    const device={key:'phone',generation:7,slot_num:1,name:'iPhone 15 Pro',app:'Happ',app_version:'4.7.2',
      os:'iOS',os_version:'18.4',bytes:123456,access:'FULL',seen:at,added_at:at};
    const sub={id:1,tier:8,tiers:[2,4,8],blocks:[],name:'1 месяц',days:30,price:350,
      devices:[device,{...device,key:'pc',name:'Ноутбук',slot_num:2,os:'Windows',os_version:'11'}],access:'FULL',
      sync_state:'ready',paid_until:new Date(Date.now()+86400000*7).toISOString(),hwid_delete_cooldown_minutes:60};
    const other={...sub,id:2,name:'Другая',devices:[],blocks:[]};
    const temp={key:'timer',name:'Второй телефон',permanent:false,until:new Date(Date.now()+3600000).toISOString()};
    const permanent={key:'permanent',name:'Планшет',permanent:true,restricted:true};
    const finished={id:3,active:false,tickets:1,numbers:[2]};
    await page.route('**/api/site',async r=>{
      const data=await (await r.fetch()).json();assert(data.preview);
      data.signed=true;data.preview_labels={};await r.fulfill({json:data});
    });
    await page.route('**/api/me',r=>r.fulfill({json:{now:new Date().toISOString(),owner:{},history:{rows:[]},referrals:{},draws:{items:[finished]},access:[sub,other]}}));
    await page.route('**/api/device',r=>{
      const q=r.request().postDataJSON();requests.push(q);
      if(q.action==='rotate'){
        if(q.generation!==device.generation)return r.fulfill({status:409,json:{error:'Обновите список устройств.'}});
        device.generation++;return r.fulfill({json:{rotated:1}});
      }
      if(q.action==='unblock')sub.blocks=sub.blocks.filter(b=>b.key!==q.key);
      return r.fulfill({json:{done:true}});
    });
    await page.route('**/api/promo',r=>r.fulfill({status:409,json:{error:'Промокод не найден.'}}));
    await page.route('**/api/phone',r=>r.fulfill({status:409,json:{error:'Проверьте номер телефона и код страны. Введите номер ещё раз.'}}));
    const click=name=>page.getByRole('button',{name,exact:true}).click();
    const tab=name=>page.getByRole('tab',{name,exact:true});
    const top=()=>page.locator('#modal-title').evaluate(h=>h.getBoundingClientRect().top);
    const fit=()=>page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth&&
      [...document.querySelectorAll('.roster,.roster-tab,dialog[open]')].every(el=>el.scrollWidth<=el.clientWidth+1));
    await page.goto(base+'/cabinet');await page.locator('.roster').waitFor();
    await page.evaluate(()=>document.fonts.ready);
    assert.equal(await page.locator('.roster-tab').count(),0);
    assert.equal(await page.locator('.roster .chip').textContent(),'2 из 8');
    assert.equal(await page.locator('.tile.ticket strong').textContent(),'Тираж завершён');
    assert.equal(await page.locator('.tile.ticket small').textContent(),'Номера билетов доступны');
    await page.locator('.device').first().click();
    assert(!(await page.locator('dialog').innerText()).includes('Версия ключа'));
    const heading=await top();
    await click('Сменить ключ');await click('Отмена');assert.equal(requests.length,0);
    await click('Сменить ключ');assert(Math.abs(heading-await top())<1);
    await click('Обновить ключ');
    await page.getByText('Ключ обновлён. Обновите подписку в приложении.',{exact:true}).waitFor();
    assert(Math.abs(heading-await top())<1&&await fit());
    assert.equal(requests.length,1);assert.equal(requests[0].generation,7);
    await click('Готово');await page.locator('dialog').waitFor({state:'hidden'});
    await click('Активировать промокод');
    const before=await top();
    const code=page.locator('dialog input');
    await code.fill('BAD');await click('Применить');
    const feedback=page.locator('dialog .feedback');
    await feedback.waitFor();
    assert.equal(await feedback.innerText(),'Промокод не найден.');
    const pos=await feedback.evaluate(el=>[document.querySelector('#modal-title').getBoundingClientRect().top,
      el.getBoundingClientRect().top,el.getBoundingClientRect().bottom,document.querySelector('dialog select').getBoundingClientRect().bottom,
      document.querySelector('dialog .primary').getBoundingClientRect().top]);
    assert(Math.abs(pos[0]-before)<1&&pos[1]>pos[3]&&pos[2]<pos[4]&&await fit(),JSON.stringify([before,pos]));
    await code.fill('NEW');assert.equal(await feedback.count(),0);assert(Math.abs(before-await top())<1);
    await page.keyboard.press('Escape');
    await page.locator('.tile.ticket').click();await click('Добавить телефон');
    const phoneTop=await top();
    await page.locator('dialog input').fill('001');await click('Сохранить');
    await feedback.waitFor();assert(Math.abs(phoneTop-await top())<1&&await fit());
    await page.keyboard.press('Escape');
    sub.blocks=[temp,permanent];
    await click('Обновить');
    await tab('Устройства · 2 из 8').waitFor();
    assert.equal(await tab('Устройства · 2 из 8').getAttribute('aria-selected'),'true');
    assert.equal(await page.locator('.block').count(),0);
    await tab('Блокировки · 2').click();
    assert.equal(await page.locator('.device').count(),0);
    assert.equal(await page.locator('.roster .block').count(),2);
    assert.match(await page.locator('.block [data-until]').textContent(),/^\d+:\d\d:\d\d$/);
    assert(await page.getByText('Бессрочно',{exact:true}).isVisible()&&await fit());
    await page.keyboard.press('ArrowLeft');assert.equal(await page.locator('.device').count(),2);
    await page.keyboard.press('ArrowRight');assert.equal(await page.locator('.block').count(),2);
    const shortcutsTop=()=>page.locator('.shortcuts').evaluate(el=>el.getBoundingClientRect().top+scrollY);
    const previousTop=await shortcutsTop();
    await page.locator('.pill').nth(1).click();assert.equal(await page.locator('.roster-tab').count(),0);
    assert(Math.abs(previousTop-await shortcutsTop())<1,'cards moved when tabs disappeared');
    await page.locator('.pill').first().click();assert.equal(await page.locator('.device').count(),2);
    assert(Math.abs(previousTop-await shortcutsTop())<1,'cards moved when tabs returned');
    await tab('Блокировки · 2').click();
    await page.getByRole('button',{name:'Снять блокировку'}).first().click();await click('Разрешить');
    await tab('Блокировки · 1').waitFor();
    assert.equal(await tab('Блокировки · 1').getAttribute('aria-selected'),'true');
    assert(await page.getByText('Дополнительно действует ограничение сервиса.').isVisible());
    await click('Снять блокировку');await click('Разрешить');
    await page.locator('.roster-title').waitFor();
    assert.equal(await page.locator('.roster-tab').count(),0);
    assert.equal(await page.locator('.device').count(),2);
    assert.deepEqual(requests.map(r=>[r.action,r.key]),[['rotate','phone'],['unblock','timer'],['unblock','permanent']]);
    sub.blocks=[temp];await click('Обновить');await tab('Блокировки · 1').click();
    await page.evaluate(()=>{const now=Date.now();Date.now=()=>now+3700000;});
    await page.locator('.roster-title').waitFor();
    assert.equal(await page.locator('.roster-tab').count(),0);assert.equal(await page.locator('.device').count(),2);
    assert.equal(requests.length,3);assert.deepEqual(errors,[]);
    console.log(width,'device confirmation, inline errors, finished draw, tabs, unblock and expiry OK');
    await page.close();
  }
}
