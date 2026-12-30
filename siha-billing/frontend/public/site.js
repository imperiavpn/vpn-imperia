import {cabinet, checkout, showOrder, merge} from './account.js';
const $=q=>document.querySelector(q), main=$('#main'), dlg=$('#dialog'), body=$('#body');
import {initialize,headers,mini,openBrowser,setToken,store} from './telegram.js';
const q=new URLSearchParams(location.search);
// The bundled text fonts lack U+20BD. Preserve the character for copy and screen readers.
function currencyText(value){
  if(typeof value!=='string'||!value.includes('₽'))return value;
  const text=document.createElement('span'),ns='http://www.w3.org/2000/svg';
  value.split('₽').forEach((part,index)=>{
    if(index){
      const sign=document.createElement('span'),symbol=document.createElementNS(ns,'svg');
      sign.className='rouble';sign.textContent='₽';
      symbol.setAttribute('viewBox','0 0 16 20');symbol.setAttribute('aria-hidden','true');
      const path=document.createElementNS(ns,'path');
      path.setAttribute('d','M4 19V2h5.5a4.5 4.5 0 0 1 0 9H1M1 15h10');
      symbol.append(path);sign.append(symbol);text.append(sign);
    }
    text.append(part);
  });
  return text;
}
const e=(tag,cls,...kids)=>{
  const el=document.createElement(tag); if(cls)el.className=cls;
  el.append(...kids.filter(k=>k!==null&&k!==undefined&&k!==false).map(currencyText)); return el;
};
const box=(cls,...kids)=>e('div',cls,...kids), p=t=>e('p','',t), note=t=>e('small','',t);
const rubles=new Intl.NumberFormat('ru-RU',{maximumFractionDigits:2});
const money=n=>rubles.format(n)+' ₽';
const plural=(n,forms)=>n+' '+forms[new Intl.PluralRules('ru').select(Number(n))] ;
const days=n=>plural(n,{one:'день',few:'дня',many:'дней'});
const devices=n=>plural(n,{one:'устройство',few:'устройства',many:'устройств'});
const img=(src,cls='icon',alt='')=>Object.assign(e('img',cls),{src,alt});
const link=(text,url,cls='link')=>{
  const a=e('a',cls,text);
  if(typeof url==='string' && /^(?:\/(?!\/)|#|https:\/\/|mailto:|incy:\/\/|happ:\/\/|v2raytun:\/\/)/i.test(url)){
    a.href=url;
    if(/^https:/.test(url)){a.target='_blank';a.rel='noopener noreferrer';}
  }
  return a;
};
let site,hideTimer;
const copyText=(key,fallback)=>site.content?.copy?.[key]||fallback;
const motion=matchMedia('(prefers-reduced-motion: reduce)');
// Native dialogs may restore focus programmatically after a pointer click.
document.addEventListener('pointerdown',()=>document.documentElement.classList.add('pointer-mode'),true);
document.addEventListener('keydown',()=>document.documentElement.classList.remove('pointer-mode'),true);
function clearFeedback(){
  body.querySelector('.feedback')?.remove();
  dlg.style.removeProperty('--form-top');
}
function notify(msg,bad=false,source){
  if(dlg.open){
    // Expanding a centered dialog would also move its heading. Keep the
    // opening position and let the form grow downwards inside the viewport.
    if(!dlg.style.getPropertyValue('--form-top'))dlg.style.setProperty('--form-top',dlg.offsetTop+'px');
    body.querySelector('.feedback')?.remove();
    const text=e('p','feedback '+(bad?'bad':'ok'),msg);
    text.setAttribute('role',bad?'alert':'status');
    const submit=body.querySelector(':scope > button.primary')||source?.closest('#body > *');
    if(submit&&body.contains(submit))submit.before(text);
    else body.append(text);
    if(text.getBoundingClientRect().bottom>dlg.getBoundingClientRect().bottom)
      text.scrollIntoView({block:'nearest'});
  }else if(bad){
    main.querySelector('.feedback')?.remove();
    const t=e('p','feedback bad',msg);t.setAttribute('role','alert');main.prepend(t);
    t.scrollIntoView({block:'nearest'});
  }else{
    const t=$('#toast');t.hidden=false;t.textContent=msg;clearTimeout(hideTimer);hideTimer=setTimeout(()=>t.hidden=true,3200);
  }
}
body.addEventListener('input',clearFeedback);
function fail(err,source){notify(err.message||'Попробуйте ещё раз.',true,source);}
function btn(text,fn,cls='button secondary'){
  const b=e('button',cls,text);b.type='button';
  b.onclick=async()=>{
    if(b.getAttribute('aria-busy')==='true')return;
    b.setAttribute('aria-busy','true');
    try{await fn(b);}catch(err){fail(err,b);}finally{b.removeAttribute('aria-busy');}
  };
  return b;
}
const primary=(text,fn)=>btn(text,fn,'button primary');
function input(parent,label,help,attrs={}){
  const control=Object.assign(e('input'),attrs);
  parent.append(AdminHelp.field(label,control,help));
  return control;
}
function select(parent,label,help,values,selected){
  const s=e('select');
  for(const [k,v] of values)s.add(new Option(v,k,false,String(k)===String(selected)));
  parent.append(AdminHelp.field(label,s,help));return s;
}
let opener;
dlg.addEventListener('close',()=>{
  if(dlg.open)return;
  if(opener?.isConnected&&document.activeElement!==opener)opener.focus({preventScroll:true});
  else if(!opener?.isConnected&&!main.contains(document.activeElement))main.focus({preventScroll:true});
  opener=null;
});
function modal(title,...items){
  if(!dlg.open)opener=document.activeElement;
  AdminHelp.close();clearFeedback();
  const head=e('h2','',title);head.id='modal-title';head.tabIndex=-1;
  body.className='stack';body.replaceChildren(head,...items);
  if(!dlg.open)dlg.showModal();
  dlg.scrollTop=0;head.focus({preventScroll:true});return body;
}
function confirm(title,message,caption,fn){
  modal(title,p(message),primary(caption,fn),btn('Отмена',()=>dlg.close()));
}
dlg.querySelector('.close').onclick=()=>dlg.close();
dlg.onclick=ev=>{if(ev.target===dlg){
  const b=dlg.getBoundingClientRect();
  if(ev.clientX<b.left||ev.clientY<b.top||ev.clientX>b.right||ev.clientY>b.bottom)dlg.close();
}};
async function api(op,data={}){
  const res=await fetch('/api/'+op,{method:'POST',headers:{...headers(),'Content-Type':'application/json','X-Imperia':'1'},
    body:JSON.stringify(data),cache:'no-store',signal:AbortSignal.timeout(38000)});
  if(res.status===401){
    if(mini){store.removeItem('imperia.tg.session');throw Error('Откройте кабинет заново через Telegram.');}
    location.replace('/login');throw Error('Войдите заново.');}
  const out=await res.json().catch(()=>({}));
  if(!res.ok)throw Object.assign(Error(out.error||'Запрос не выполнен. Проверьте данные в кабинете.'),{status:res.status});
  return out;
}
const copiedTimers=new WeakMap();
async function copy(value,button){
  try{
    await navigator.clipboard.writeText(value);
    if(!button){notify('Скопировано');return;}
    if(!button.isConnected)return;
    const label=button.querySelector('.copy-caption');
    clearTimeout(copiedTimers.get(button));
    label.textContent='Скопировано ✓';
    button.classList.add('copied');
    copiedTimers.set(button,setTimeout(()=>{
      label.textContent='Скопировать ссылку';button.classList.remove('copied');
      copiedTimers.delete(button);
    },2000));
  }catch{
    const ctrl=input(modal('Скопируйте вручную'),'Ссылка','Выделите ссылку целиком.',{value,readOnly:true});
    ctrl.select();
  }
}
// The SVG is a static vector source. Only its transparent HiDPI surface rotates.
function paintLace(canvas,width){
  const source=canvas.previousElementSibling;
  if(!width||!source.naturalWidth)return;
  const pixels=2*Math.ceil(width*window.devicePixelRatio);
  if(canvas.width===pixels&&canvas.height===pixels)return;
  const samples=document.createElement('canvas');
  samples.width=samples.height=pixels;
  const raster=samples.getContext('2d'),ctx=canvas.getContext('2d');
  if(!raster||!ctx)return; // Keep the static vector if canvas is unavailable.
  // A rotated texture can be sampled at a single point per display pixel.
  // Resolve its 2x2 subpixels once, retaining the double-resolution grid.
  // The opposite half-texel offsets keep the original centre and stroke geometry.
  raster.drawImage(source,-.5,-.5,pixels,pixels);
  canvas.width=canvas.height=pixels;
  ctx.drawImage(samples,.5,.5);
  source.hidden=true;
}
const laceSizes=new ResizeObserver(entries=>{
  for(const {target,contentRect} of entries){
    if(!target.isConnected){laceSizes.unobserve(target);continue;}
    paintLace(target,contentRect.width);
  }
});
function watchResolution(){
  matchMedia('(resolution: '+window.devicePixelRatio+'dppx)').addEventListener('change',()=>{
    for(const canvas of document.querySelectorAll('.seal canvas'))
      paintLace(canvas,canvas.parentElement.getBoundingClientRect().width);
    watchResolution();
  },{once:true});
}
watchResolution();
const seal=()=>{
  const halo=box('halo-track',...Array.from({length:3},()=>e('i','ripple')));
  const source=e('img','lace-source'),ring=e('canvas','filigree');
  const emblem=box('seal',halo,source,ring,img('/assets/seal-crown.svg','seal-crown'));
  source.onload=()=>laceSizes.observe(ring);
  source.src='/assets/seal.svg';
  emblem.setAttribute('aria-hidden','true');
  return emblem;
};
const fieldset=(caption,help)=>{
  const g=e('fieldset','',e('legend','',caption));AdminHelp.mount(g,help);return g;
};
function chips(group,entries,selected,change){
  let row=group.querySelector('.options');
  if(!row){row=box('options');group.append(row);}
  row.replaceChildren();
  row.classList.toggle('square',entries.length===4);
  for(const [id,title] of entries){
    const b=btn(title,()=>{
      if(b.getAttribute('aria-pressed')==='true')return;
      for(const other of row.children)other.setAttribute('aria-pressed',String(other===b));
      return change(id);
    },'pick');
    b.setAttribute('aria-pressed',String(id===selected));row.append(b);
  }
}
// The browser's document timeline advances in milliseconds on every refresh rate.
const easing={duration:260,easing:'cubic-bezier(0.22, 1, 0.36, 1)'};
const transitions=new Set();
motion.addEventListener('change',()=>{
  if(motion.matches)for(const animation of transitions)animation.cancel();
});
function tween(el,frames,duration=easing.duration,curve=easing.easing){
  for(const old of el.getAnimations())if(transitions.has(old))old.cancel();
  const animation=el.animate(frames,{duration,easing:curve});
  transitions.add(animation);
  animation.onfinish=animation.oncancel=()=>transitions.delete(animation);
  return animation;
}
function switchContent(host,write,...labels){
  if(motion.matches||!host.isConnected||!host.animate){write();return;}
  // Rapid clicks start at the current interpolated height, even mid-transition.
  // Computed height excludes an opening dialog's scale transform.
  const before=parseFloat(getComputedStyle(host).height);
  for(const a of host.getAnimations())if(transitions.has(a))a.cancel();
  write();
  const after=parseFloat(getComputedStyle(host).height);
  if(Math.abs(after-before)>.5)tween(host,[{height:before+'px',overflow:'clip'},{height:after+'px',overflow:'clip'}]);
  for(const el of labels)if(el&&!el.hidden)tween(el,[{opacity:.52},{opacity:1}]);
}
const ticketText=n=>plural(n,{one:'билет',few:'билета',many:'билетов'});
const ticketMessage=n=>n===0?'Билеты не начисляются':'Вы получите '+ticketText(n);
const months=plan=>plan.duration_days<28?0:Math.round(plan.duration_days/30.4375);
const monthly=(plan,tier)=>months(plan)?Number(plan.price_tiers[tier])/months(plan):null;
const fractionalRubles=new Intl.NumberFormat('ru-RU',{minimumFractionDigits:2,maximumFractionDigits:2});
function deviceRate(plan,tier){
  const count=months(plan);
  if(!count)return '';
  const cents=Math.round(Math.round(Number(plan.price_tiers[tier])*100)/(count*tier));
  return (cents%100?fractionalRubles:rubles).format(cents/100)+' ₽';
}
const savings=(price,base)=>price>0&&base>price?Math.round(100*(base-price)/base):0;
const intentKey='imperial.choice';
const tierSizes=plan=>Object.keys(plan.price_tiers).map(Number).sort((a,b)=>a-b);
function planCard(plan,info,base){
  const sizes=tierSizes(plan), min=sizes[0], multi=sizes.length>1;
  const count=plural(min,{one:'устройства',few:'устройств',many:'устройств'});
  const caption=e('strong','plan-name',plan.name);
  const card=e('span','plan-card',caption);
  if(info?.badge)card.append(e('span','plan-badge',info.badge));
  const description=plan.description?.trim()||info?.description?.trim();
  if(description)card.append(e('span','plan-description',description));
  const meta=e('span','plan-meta',e('span','',(multi?'от ':'до ')+count));
  const tickets=site.catalog.ticket_counts?.[plan.id]?.[min]??plan.base_tickets;
  if(site.catalog.draw_active&&tickets>0)meta.append(e('span','plan-tickets',ticketText(tickets)));
  card.append(meta,e('span','plan-price',(multi?'от ':'')+money(plan.price_tiers[min])));
  if(months(plan)>1){
    const value=monthly(plan,min),discount=savings(value,base);
    card.append(e('span','plan-month',e('span','',money(Math.round(value))+'/мес'),
      discount?e('span','plan-discount','−'+discount+'%'):null));
  }else{
    card.append(e('span','plan-term','за '+days(plan.duration_days)));
  }
  return card;
}
function calculator(startPlan,startTier,inDialog=false){
  const part=site.landing.pricing, landing=location.pathname==='/';
  const section=box(inDialog?'offer stack in-dialog':'offer panel stack');
  section.id='pricing';
  if(!site.catalog){section.append(p('Не удалось загрузить тарифы. Попробуйте ещё раз.'),btn('Обновить',()=>location.reload()));return section;}
  const cards=new Map((part?.items||[]).map(c=>[Number(c.plan_id),c]));
  const lookup=new Map(site.catalog.plans.map(t=>[t.id,t]));
  const plans=cards.size?[...cards.keys()].map(id=>lookup.get(id)).filter(Boolean):site.catalog.plans;
  if(startPlan&&!plans.some(x=>x.id===Number(startPlan)))section.append(p('Этот тариф недоступен. Выберите другой.'));
  if(!plans.length)section.append(p('Сейчас нет доступных тарифов.'));
  const choose=async data=>{
    if(!site.signed){store.setItem(intentKey,JSON.stringify(data));location.assign('/login');return;}
    await checkout(data);
  };
  if(plans.length){
    let current=plans.find(x=>x.id===Number(startPlan))||plans[0], tier=Number(startTier);
    const group=inDialog?box('plan-group'):fieldset(landing&&part?.title||'Тарифы',
      !landing&&site.content?.copy?.welcome||copyText('period','Указана цена за весь срок подписки.'));
    if(inDialog){
      group.setAttribute('role','group');group.setAttribute('aria-label','Тарифы');
    }else{
      group.className='plan-group';
      if(landing&&part?.subtitle)group.append(p(part.subtitle));
    }
    const min=tierSizes(plans[0])[0],base=monthly(plans[0],min),perDevice=base/min;
    const limits=fieldset('Количество устройств',copyText('devices','Выберите, сколько устройств можно подключить к одной подписке.'));
    const row=box('options'),desc=box('stack tight');
    limits.className='tier-group';limits.append(row);
    const period=note(''),amount=e('b',''),total=box('price',period,amount);
    const saving=e('small','device-saving'),tickets=e('span','ticket-result');
    const summary=box('cost-summary',total,saving,tickets);
    const detail=box('offer-detail stack',limits,desc,summary);
    summary.setAttribute('aria-live','polite');summary.setAttribute('aria-atomic','true');
    function update(){
      for(const button of row.children)button.setAttribute('aria-pressed',String(Number(button.value)===tier));
      period.textContent='Итого за '+days(current.duration_days);
      amount.replaceChildren(currencyText(money(current.price_tiers[tier])));
      const rate=deviceRate(current,tier),discount=savings(monthly(current,tier)/tier,perDevice);
      const benefit=discount?'Экономия '+discount+'% за устройство':'';
      saving.hidden=!benefit&&(!limits.hidden||!rate);
      saving.replaceChildren(currencyText([limits.hidden&&rate?rate+' за устройство в месяц':'',benefit].filter(Boolean).join(' · ')));
      const count=site.catalog.ticket_counts?.[current.id]?.[tier];
      tickets.hidden=!site.catalog.ticket_error&&(!site.catalog.draw_active||count==null);
      tickets.textContent=site.catalog.ticket_error?'Уточним билеты перед оплатой':tickets.hidden?'':ticketMessage(count);
      if(landing){
        const u=new URL(location.href);
        u.searchParams.set('plan',current.id);u.searchParams.set('tier',tier);history.replaceState(null,'',u);
      }
    }
    function chooseTier(button){
      if(tier===Number(button.value))return;
      switchContent(detail,()=>{tier=Number(button.value);update();},amount,tickets);
    }
    function drawLimits(){
      const card=cards.get(current.id);
      const extras=[card?.title!==current.name&&card?.title,current.description?.trim()&&card?.description!==current.description&&card?.description];
      const lines=[...extras.filter(Boolean),...(card?.features||[]).map(t=>'✓  '+t)];
      desc.hidden=!lines.length;
      while(desc.childElementCount>lines.length)desc.lastChild.remove();
      lines.forEach((value,i)=>{
        if(!desc.children[i])desc.append(note(''));
        desc.children[i].replaceChildren(currencyText(value));
      });
      const list=tierSizes(current);
      if(!list.includes(tier))tier=list[0];
      limits.hidden=list.length===1;
      row.classList.toggle('square',list.length===4);
      const needed=limits.hidden?0:list.length;
      while(row.childElementCount>needed)row.lastChild.remove();
      for(let i=0;i<needed;i++){
        const n=list[i];
        let button=row.children[i];
        if(!button){
          button=btn(e('span',''),chooseTier,'pick');
          const unit=e('span','rate-unit',e('span','rate-long','за 1 '),e('span','rate-short','/ '),'устр. в мес.');
          button.append(e('span','tier-rate',e('span','rate-amount'),' ',unit));row.append(button);
        }
        button.value=n;
        button.firstChild.textContent=devices(n);
        const rate=deviceRate(current,n);
        button.lastChild.hidden=!rate;
        button.lastChild.firstChild.replaceChildren(currencyText(rate));
        button.setAttribute('aria-label',devices(n)+(rate?', '+rate+' за одно устройство в месяц':''));
      }
      update();
    }
    chips(group,plans.map(x=>[x.id,planCard(x,cards.get(x.id),base)]),current.id,id=>{
      switchContent(detail,()=>{current=lookup.get(id);drawLimits();},row,summary);
    });
    drawLimits();
    section.append(group,detail,primary('Перейти к оплате',
      ()=>choose({operation:'grant',plan_id:current.id,tier})));
  }
  const trial=site.catalog.trial;
  if(trial&&!site.trialUsed)section.append(btn('Попробовать · '+days(trial.days)+' · '+(Number(trial.price)?money(trial.price):'бесплатно'),()=>choose({operation:'trial'})));
  return section;
}
function detectedOS(){
  const ua=navigator.userAgent;
  const os=/iPhone|iPad|iPod/.test(ua)||/Mac/.test(ua)&&navigator.maxTouchPoints>1?'iOS':
    /Android/.test(ua)?'Android':/Win/.test(ua)?'Windows':/Mac/.test(ua)?'macOS':/Linux/.test(ua)?'Linux':'';
  return os;
}
function platform(fallback=true){
  const os=detectedOS(),names=Object.keys(site.apps.os_layout);
  return names.find(k=>k.toLowerCase()===os.toLowerCase())||(fallback?names[0]:null);
}
function guide(app,os,device=''){
  const cfg=site.content?.howto, target=box('stack tight');
  if(!cfg){target.append(p('Не удалось загрузить инструкции.'));return target;}
  const sets=new Map(Object.entries(cfg.sets||{}).filter(([,steps])=>steps.length)
    .map(([k,steps])=>[k.trim().toLowerCase(),steps]));
  const keys=[os+'/'+app,app,os,'*'];
  if(device&&device.toLowerCase()!==os.toLowerCase())keys.unshift(device+'/'+app,device);
  const steps=keys.map(k=>sets.get(k.toLowerCase())).find(Boolean)||[];
  for(const step of steps){
    const card=box('step',e('p','copy',step.text||''));
    if(step.media?.startsWith('/media/')){
      if(step.media.endsWith('.mp4'))card.append(Object.assign(e('video'),{controls:true,src:step.media}));
      else card.append(img(step.media,'','Иллюстрация к шагу'));
    }
    for(const b of step.buttons||[])card.append(link(b.text,b.url));
    target.append(card);
  }
  if(!target.children.length)target.append(p(copyText('guide','Добавьте ссылку из кабинета в приложение и включите VPN.')));
  return target;
}
function apps(section){
  const group=fieldset('Операционная система','Выберите систему устройства, на которое хотите установить приложение.');
  const cards=box('cards');
  function show(os){
    cards.replaceChildren();
    for(const {app,badge} of site.apps.os_layout[os]){
      const info=site.apps.apps[app], name=info.title;
      const group=box('inline',info.logo?img(info.logo):box('app-logo',name[0]),e('h3','',name));
      const text=box('panel',group);
      if(badge)group.append(e('span','chip',badge));
      if(info.store[os])text.append(link('Скачать для '+os,info.store[os]));
      text.append(btn('Инструкция  ↗',()=>modal(name+' · '+os,guide(app,os),link('Мой кабинет','/cabinet','button primary'))));
      cards.append(text);
    }
    if(!cards.children.length)cards.append(p('Для этой системы приложения пока не добавлены.'));
  }
  const names=Object.keys(site.apps.os_layout);
  if(!names.length){section.append(p('Приложения пока не добавлены.'));return;}
  chips(group,names.map(x=>[x,x]),platform(),show); show(platform());section.append(group,cards);
}
const names={pricing:'Тарифы',features:'Преимущества',faq:'Вопросы и ответы',locations:'Локации',steps:'Как подключиться',ru_services:'Сервисы',apps:'Приложения',stats:'Показатели'};
function landing(){
  const data=site.landing;
  const order=['hero','pricing','stats','features','steps','locations','ru_services','apps','faq','footer']
    .filter(k=>data[k]&&data[k].visible!==false).sort((a,b)=>(data[a].position??99)-(data[b].position??99));
  let paired=false;
  for(const [i,key] of order.entries()){
    if(key==='footer'||key==='pricing'&&paired)continue;
    const d=data[key],s=e('section','stack');
    s.id=key==='pricing'?'plans':key;
    if(key==='hero'){
      paired=order[i+1]==='pricing';
      s.className=paired?'hero-grid':'stack';
      const intro=box('intro',seal());
      if(d.eyebrow)intro.append(e('span','overline',d.eyebrow));
      intro.append(e('h1','',d.title_line1||site.brand.brand_name,d.title_line2&&e('br'),d.title_line2||''));
      if(d.subtitle)intro.append(p(d.subtitle));
      if(!paired&&order.includes('pricing'))intro.append(link(d.cta_primary||'Выбрать тариф','#pricing','button primary sm'));
      if(d.marquee?.length)intro.append(note(d.marquee.join('  ·  ')));
      s.append(intro);if(paired)s.append(calculator(q.get('plan'),q.get('tier')));
    }else if(key==='pricing')s.append(calculator(q.get('plan'),q.get('tier')));
    else{
      if(!d.items?.length&&key!=='apps')continue;
      if(d.eyebrow)s.append(e('span','overline',d.eyebrow));
      s.append(e('h2','',d.title||names[key]));if(d.subtitle)s.append(p(d.subtitle));
      if(key==='apps'){s.classList.add('apps');apps(s);}
      else{
        const cards=box(key==='faq'?'':'cards');
        for(const [j,item] of d.items.entries()){
          if(key==='faq'){cards.append(e('details','',e('summary','',item.q),e('p','copy',item.a)));continue;}
          const a=box('panel');
          if(item.icon?.startsWith('/'))a.append(img(item.icon));
          else if(item.flag||item.icon||key==='steps')a.append(e('strong','gold',item.flag||item.icon||String(j+1).padStart(2,'0')));
          a.append(e('h3','',item.title||item.name||item.value));
          if(item.text||item.label||item.status)a.append(p(item.text||item.label||item.status));cards.append(a);
        }
        s.append(cards);
      }
    }
    main.append(s);
  }
  if(!main.children.length)main.append(e('h1','',site.brand.brand_name),link('Открыть кабинет','/cabinet'));
  if(!motion.matches&&'IntersectionObserver' in window){
    const observer=new IntersectionObserver(entries=>{
      for(const {isIntersecting,target} of entries)if(isIntersecting){
        target.classList.add('arrive');observer.unobserve(target);
      }
    },{rootMargin:'0px 0px 50px'});
    for(const section of main.querySelectorAll(':scope>section:not(:first-child)'))observer.observe(section);
  }
  for(const id of ['pricing','apps','faq'])if(document.getElementById(id))$('#nav').append(link(id==='faq'?'FAQ':names[id],'#'+id,''));
}
function proof(parent,result,channel,submit){
  if(result.url)parent.append(link('Открыть Telegram',result.url,'button secondary'));
  if(result.mock)parent.append(box('warn','Тестовый код · '+result.mock));
  const code=input(parent,channel==='email'?'Код из письма':'Код из Telegram','Введите 8 цифр в том браузере, где запросили код.',
    {inputMode:'numeric',autocomplete:'one-time-code',maxLength:8});
  const ok=primary('Подтвердить',()=>submit(code.value.trim()));
  code.onkeydown=ev=>{if(ev.key==='Enter')ok.click();};
  parent.append(ok);code.focus();
}
async function google(attach=false){
  const request=await api('google-start',{attach});
  if(!mini){location.assign(request.url);return;}
  const a=modal('Привязать Google',p('Войдите в Google во внешнем браузере. Введите здесь код из этого окна.'));
  const code=input(a,'Код из браузера','Восемь цифр. Код действует пять минут. Не сообщайте его другим людям.',{inputMode:'numeric'});
  a.append(btn('Открыть Google в браузере',()=>openBrowser(request.url)),primary('Подтвердить',async()=>{
    const r=await api('google-finish',{id:request.id,code:code.value});
    if(r.merge)return merge(r.merge,r.google_request);
    dlg.close();await cabinet();notify('Google подключён.');
  }));
}
async function googleReturn(){
  const key=location.hash.slice(1),launch=location.pathname==='/google';
  history.replaceState(null,'','/google');
  const msg=e('h1','','Подтверждение Google');
  const block=box('auth panel stack',msg,p('Проверяем запрос…'));
  main.replaceChildren(block);
  const r=launch?await api('google-authorize',{key}):await api('google-callback',{state:q.get('state'),code:q.get('code')});
  if(r.url){location.replace(r.url);return;}
  if(r.code){
    block.replaceChildren(msg,p('Введите код в своём кабинете Telegram. Никому его не сообщайте.'),e('h2','',r.code));
    return;
  }
  if(r.merge)store.setItem('google-merge',JSON.stringify(r));
  location.replace('/cabinet');
}
function login(){
  const a=box('auth panel stack',seal(),e('h1','center','Вход в кабинет'),p(copyText('login','Введите почту для входа по коду.')));
  main.append(a);
  const email=input(a,'Электронная почта','На эту почту придёт одноразовый код. По нему можно восстановить доступ без пароля.',
    {type:'email',autocomplete:'email',placeholder:'name@example.test',value:site.preview?'guest@example.test':''});
  if(site.preview)a.append(note('Для проверки используйте адрес @example.test. Код появится на экране.'));
  async function begin(channel){
    const result=await api('signin',{channel,email:email.value,ref:store.getItem('imperial.ref')||''});
    a.replaceChildren(e('h2','',channel==='email'?'Проверьте почту':'Подтвердите вход'),p('Код действует 5 минут.'));
    proof(a,result,channel,async code=>{
      await api('verify',{id:result.id,code});store.removeItem('imperial.ref');location.replace('/cabinet');
    });
    a.append(btn('Изменить способ входа',()=>{a.remove();login();},'link'));
  }
  const send=primary('Получить код',()=>begin('email'));a.append(send);
  email.onkeydown=ev=>{if(ev.key==='Enter')send.click();};
  if(site.brand.bot_url||site.preview)a.append(btn('Войти через Telegram',()=>begin('telegram')));
  if(site.google)a.append(btn('Войти через Google',()=>google()));
  a.append(note('Продолжая, вы принимаете условия использования и политику конфиденциальности.'));
}
async function start(){
  if(location.pathname.startsWith('/google'))return googleReturn();
  await initialize(api);
  if(q.get('ref'))store.setItem('imperial.ref',q.get('ref').slice(0,32));
  const order=q.get('order');
  if(order&&/^[a-f0-9-]{36}$/.test(order))store.setItem('imperial.order',order);
  site=await (await fetch('/api/site',{cache:'no-store',headers:headers()})).json();
  if(!site.brand)throw Error('Сервис временно недоступен.');
  const b=site.brand;
  if(mini){
    document.querySelector('.brand').href='/cabinet';
    document.querySelectorAll('header .brand').forEach(el=>el.onclick=ev=>ev.preventDefault());
  }
  const entry=$('#entry');
  if(site.signed){entry.href='/cabinet';entry.textContent='Кабинет';}
  else entry.textContent=site.landing.hero?.cta_secondary||'Войти';
  const foot=$('#foot');foot.className='wrap stack';
  const links=box('inline',link('Условия','/terms'),link('Конфиденциальность','/privacy'));
  if(b.support_url)links.append(link('Поддержка',b.support_url));
  if(b.support_email)links.append(link('Написать','mailto:'+b.support_email));
  if(b.channel_url)links.append(link('Канал',b.channel_url));
  foot.append(box('split',note(site.landing.footer?.visible?site.landing.footer.text:'© '+b.brand_name),links),
    box('split small',e('span','credit','Разработка: ',link('@MuhammadAmadi','https://t.me/MuhammadAmadi',''),
      ' · ',link('type.92@mail.ru','mailto:type.92@mail.ru','')),site.preview?e('span','test','Тестовый контур · без списаний'):''));
  main.replaceChildren();
  const path=location.pathname;
  const title={'/':'','/privacy':'Конфиденциальность','/terms':'Условия','/login':'Вход'};
  document.title=[title[path]??'Личный кабинет',b.brand_name].filter(Boolean).join(' · ');
  if(['/privacy','/terms'].includes(path)){
    const title=path==='/privacy'?'Политика конфиденциальности':'Пользовательское соглашение';
    main.append(e('article','article stack',e('h1','',title),e('p','copy',site.content?.[path.slice(1)]||'Текст пока недоступен.')));
  }else if(path==='/')landing();
  else if(!site.signed&&mini)throw Error('Сеанс завершён. Откройте кабинет заново из Telegram.');
  else if(!site.signed)login();
  else{
    await cabinet();
    const pending=store.getItem('google-merge');
    if(pending){
      store.removeItem('google-merge');const r=JSON.parse(pending);return merge(r.merge,r.google_request);
    }
    const id=store.getItem('imperial.order');
    if(id){store.removeItem('imperial.order');await showOrder(id);}
    else if(store.getItem(intentKey)){
      const choice=JSON.parse(store.getItem(intentKey));store.removeItem(intentKey);await checkout(choice);
    }
  }
}
export {google,e,box,p,note,img,btn,primary,modal,confirm,input,select,notify,api,copy,main,site,dlg,link,
        devices,days,money,store,fail,guide,platform,proof,calculator,seal,chips,plural,copyText,motion,fieldset,currencyText,detectedOS,ticketMessage,tween};
start().catch(error=>{if(!site)main.replaceChildren();fail(error);});
