import {cabinet, checkout, showOrder, merge} from './account.js';
const $=q=>document.querySelector(q), main=$('#main'), dlg=$('#dialog'), body=$('#body');
import {initialize,headers,mini,openBrowser,setToken,store,startDoc} from './telegram.js';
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
function fail(err,source){
  notify(err.message||'Попробуйте ещё раз.',true,source);
  if(!err.retryAfter)return;
  const notice=(dlg.open?body:main).querySelector('.feedback');
  if(!notice)return;
  const until=Date.now()+err.retryAfter*1000;
  function refresh(){
    if(!notice.isConnected)return;
    const left=Math.max(0,Math.ceil((until-Date.now())/1000));
    if(!left){notice.remove();return;}
    const h=Math.floor(left/3600),m=Math.floor(left/60)%60,s=left%60;
    notice.textContent=(err.alreadySent?'Код уже отправлен. Если не получили письмо — проверьте папку «Спам». ':'')+'Следующий код можно запросить через '+(h?h+' ч ':'')+(m?m+' мин ':'')+s+' сек.';
    setTimeout(refresh,1000);
  }
  refresh();
}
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
  if(!res.ok)throw Object.assign(Error(out.error||'Запрос не выполнен. Проверьте данные в кабинете.'),{status:res.status,retryAfter:out.retry_after,alreadySent:out.already_sent,registration:res.status===422&&out.registration===true,pending:out.pending});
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
    section.append(group,detail);
    if(!mini||site.signed)section.append(primary('Перейти к оплате',
      ()=>choose({operation:'grant',plan_id:current.id,tier})));
  }
  const trial=site.catalog.trial;
  if((!mini||site.signed)&&trial&&!site.trialUsed)section.append(btn('Попробовать · '+days(trial.days)+' · '+(Number(trial.price)?money(trial.price):'бесплатно'),()=>choose({operation:'trial'})));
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
  if(result.url){
    parent.append(p('Нажмите «Открыть Telegram», запустите бота и введите полученный код здесь. Если Telegram на другом устройстве, скопируйте ссылку.'));
    const group=box('tg-proof',link('Открыть Telegram',result.url,'button secondary'));
    const copyLink=btn('Скопировать ссылку',async button=>{
      try{
        await navigator.clipboard.writeText(result.url);
        button.textContent='Скопировано';
        clearTimeout(copiedTimers.get(button));
        copiedTimers.set(button,setTimeout(()=>{button.textContent='Скопировать ссылку';copiedTimers.delete(button);},2000));
      }catch{
        const address=group.querySelector('input')||input(group,'Ссылка для Telegram','Откройте ссылку на своём устройстве. Никому не передавайте её.',{value:result.url,readOnly:true});
        address.focus();address.select();
      }
    },'link tg-proof-copy');
    copyLink.setAttribute('aria-live','polite');group.append(copyLink);parent.append(group);
  }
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
async function openDocument(page){
  if(page!=='terms'&&page!=='privacy')return;
  const response=await fetch('/'+page,{cache:'no-store',signal:AbortSignal.timeout(10000)});
  const doc=new DOMParser().parseFromString(await response.text(),'text/html');
  const article=doc.querySelector('article[data-document="'+page+'"]');
  if(!response.ok||!article)throw Error('Не удалось открыть документ. Повторите ещё раз.');
  modal(article.querySelector('h1').textContent,article.querySelector('.legal-text'),
    btn('Закрыть',()=>dlg.close()));
}
function documentLink(text,page){
  const a=link(text,'/'+page);
  a.onclick=ev=>{
    if(ev.metaKey||ev.ctrlKey||ev.shiftKey)return;
    ev.preventDefault();openDocument(page).catch(()=>window.open('/'+page,'_blank','noopener'));
  };
  return a;
}
let challengeLibrary;
function loadChallenge(){
  if(window.turnstile)return Promise.resolve(window.turnstile);
  if(!challengeLibrary)challengeLibrary=new Promise((resolve,reject)=>{
    const script=document.createElement('script');
    script.src='https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit';
    script.async=true;
    const failure=()=>{challengeLibrary=null;script.remove();reject(Error('Не удалось загрузить проверку Cloudflare.'));};
    script.onload=()=>window.turnstile?resolve(window.turnstile):failure();
    script.onerror=failure;document.head.append(script);
  });
  return challengeLibrary;
}
export function challenge(parent,action){
  if(!site.turnstile)return ()=>({});
  const host=box('auth-challenge'),message=note('Проверяем соединение…'),widget=box('challenge-widget');
  host.append(widget,message);parent.append(host);
  let id,token='',lib;
  const clean=()=>{
    if(id!==undefined)lib.remove(id);
    observer.disconnect();token='';
  };
  const observer=new MutationObserver(()=>{if(!host.isConnected)clean();});
  observer.observe(document.body,{childList:true,subtree:true});
  loadChallenge().then(cf=>{
    if(!host.isConnected)return;
    lib=cf;
    id=lib.render(widget,{sitekey:site.turnstile,theme:'dark',action,
      size:host.clientWidth<306?'compact':'normal',language:'ru',
      callback:value=>{token=value;message.hidden=true;},
      'expired-callback':()=>{token='';message.hidden=false;message.textContent='Повторите проверку.';lib.reset(id);},
      'error-callback':()=>{token='';message.hidden=false;message.textContent='Не удалось пройти проверку. Повторите ещё раз.';}
    });
  }).catch(()=>{message.textContent='Проверка Cloudflare недоступна. Обновите страницу.';});
  return ()=>{
    if(!token)throw Error('Подтвердите, что вы человек.');
    const value=token;token='';
    if(id!==undefined)lib.reset(id);
    return {'cf-turnstile-response':value};
  };
}
export function passwordFields(parent,title='Новый пароль'){
  const rules=site.password_policy||{min_length:8};
  const first=input(parent,title,'Используйте уникальный пароль для кабинета.',
    {type:'password',autocomplete:'new-password',required:true});
  const requirements=box('password-rules'),warning=e('div','password-warning');
  warning.setAttribute('aria-live','polite');warning.hidden=true;
  const checks=[];
  function rule(label,test){
    const item=e('span','',label);
    if(checks.length)item.classList.add('next-rule');
    checks.push({item,test});requirements.append(item);
  }
  rule(rules.min_length+'+ символов',v=>Array.from(v).length>=rules.min_length);
  const digits=v=>rules.latin?/^[0-9]+$/.test(v):/^\p{Nd}+$/u.test(v);
  if(rules.latin)rule('Английские буквы и цифры',v=>/[a-zA-Z]/.test(v)&&(rules.special?/^[!-~]+$/.test(v):/^[A-Za-z0-9]+$/.test(v)));
  if(rules.upper)rule('Заглавная',v=>/\p{Lu}/u.test(v));
  if(rules.lower)rule('Строчная',v=>/\p{Ll}/u.test(v));
  if(rules.digit)rule('Цифра',v=>/\p{Nd}/u.test(v));
  if(rules.special)rule('Спецсимвол',v=>/[^\p{L}\p{N}\s\p{C}]/u.test(v));
  first.after(requirements,warning);
  const repeat=input(parent,'Повторите пароль','Введите пароль ещё раз, чтобы избежать опечатки.',
    {type:'password',autocomplete:'new-password',required:true});
  const match=note('');match.className='password-match';match.setAttribute('aria-live','polite');
  repeat.after(match);
  const check=()=>{
    const v=first.value,bad=[];
    if(/[\s\u0085]/u.test(v))bad.push('Пробелы запрещены');
    if(new TextEncoder().encode(v).length>72)bad.push('Пароль слишком длинный. Максимум 72 байта.');
    if(/[\p{C}]/u.test(v))bad.push('Уберите невидимые символы');
    const numeric=digits(v),weak=numeric&&rules.numeric_only;
    if(numeric&&!weak)bad.push(rules.latin?'Добавьте хотя бы одну английскую букву.':'Пароль не может состоять только из цифр.');
    warning.hidden=!bad.length&&!weak;
    warning.classList.toggle('weak',!!weak&&!bad.length);
    warning.textContent=bad.length?bad.join(' · '):weak?'Пароль только из цифр — очень слабый':'';
    for(const [index,{item,test}] of checks.entries()){
      item.hidden=!!weak&&index>0&&!test(v)&&item.textContent!=='Английские буквы и цифры';
      item.classList.toggle('met',!!v&&(test(v)||!!weak&&index>0));
    }
    const same=!!repeat.value&&v===repeat.value;
    match.textContent=repeat.value?(same?'Пароли совпадают':'Пароли не совпадают'):'';
    match.classList.toggle('met',same);match.classList.toggle('bad',!!repeat.value&&!same);
    return !bad.length&&checks.every(({test},i)=>test(v)||weak&&i>0);
  };
  first.oninput=repeat.oninput=check;
  return {first,repeat,value(){
    if(!first.reportValidity()||!repeat.reportValidity())return '';
    if(!check()){first.focus();throw Error(warning.textContent||'Выполните все требования к паролю.');}
    if(first.value!==repeat.value)throw Error('Пароли не совпадают.');
    return first.value;
  }};
}
function consent(parent){
  const check=Object.assign(e('input'),{type:'checkbox',required:true,id:'accept-documents'});
  parent.append(e('label','consent',check,e('span','','Я принимаю ',documentLink('Условия','terms'),
    ' и ',documentLink('Политику конфиденциальности','privacy'))));
  return check;
}
function registration(parent,complete,withPassword=false){
  parent.replaceChildren(e('h1','center','Регистрация'),p(withPassword?'Почта подтверждена. Задайте пароль для входа.':'Адрес подтверждён. Осталось принять документы сервиса.'));
  const fields=withPassword?passwordFields(parent,'Пароль'):null;
  const check=consent(parent);
  const proof=withPassword?challenge(parent,'confirm'):()=>({});
  const submit=primary('Зарегистрироваться',async()=>{
    if(!check.checked||!check.reportValidity())return;
    const password=fields?.value();
    if(fields&&!password)return;
    await complete(password,proof());
    store.removeItem('imperial.ref');location.replace('/cabinet');
  });
  submit.disabled=true;
  check.onchange=()=>{submit.disabled=!check.checked;};
  parent.append(submit,link('Вернуться ко входу','/login'));
}
async function googleReturn(){
  const key=location.hash.slice(1),launch=location.pathname==='/google';
  history.replaceState(null,'','/google');
  const msg=e('h1','','Подтверждение Google');
  const block=box('auth panel stack',msg,p('Проверяем запрос…'));
  main.replaceChildren(block);
  let r;
  try{
    r=launch?await api('google-authorize',{key}):await api('google-callback',{state:q.get('state'),code:q.get('code')});
  }catch(err){
    if(!err.registration||!err.pending)throw err;
    return registration(block,()=>api('google-finish',{...err.pending,accepted:true}));
  }
  if(r.url){location.replace(r.url);return;}
  if(r.code){
    block.replaceChildren(msg,p('Введите код в своём кабинете Telegram. Никому его не сообщайте.'),e('h2','',r.code));
    return;
  }
  if(r.merge)store.setItem('google-merge',JSON.stringify(r));
  location.replace('/cabinet');
}
function providerButton(provider,action){
  const paths=provider==='Telegram'?[
    ['#29a9eb','M12 0a12 12 0 1 0 0 24 12 12 0 1 0 0-24'],
    ['#fff','M5 11.6l12.6-5.1c.75-.28 1.24.14 1.06 1.09l-2.14 10.1c-.16.73-.62.91-1.26.53l-4.1-3.04c-.6-.47-.62-.74.05-1.36l5.08-4.6c.33-.31-.08-.42-.46-.17l-6.49 4.1c-.53.35-1.05.43-1.69.23L5 12.57c-.78-.26-.71-.66 0-.97']
  ]:[
    ['#4285F4','M23.49 12.27c0-.85-.07-1.67-.21-2.45H12v4.64h6.44a5.5 5.5 0 0 1-2.39 3.61v3h3.86c2.27-2.09 3.58-5.17 3.58-8.8'],
    ['#34A853','M12 24c3.24 0 5.96-1.07 7.94-2.91l-3.88-3.02c-1.08.72-2.46 1.15-4.06 1.15a7.22 7.22 0 0 1-6.78-4.98H1.2v3.11A12 12 0 0 0 12 24'],
    ['#FBBC05','M5.22 14.24a7.17 7.17 0 0 1 0-4.48V6.65H1.2a12 12 0 0 0 0 10.7z'],
    ['#EA4335','M12 4.78c1.76 0 3.33.6 4.57 1.79l3.43-3.43A11.51 11.51 0 0 0 12 0 12 12 0 0 0 1.2 6.65l4.02 3.11A7.22 7.22 0 0 1 12 4.78']
  ];
  const svg=tag=>document.createElementNS('http://www.w3.org/2000/svg',tag);
  const icon=svg('svg');
  icon.setAttribute('viewBox','0 0 24 24');icon.setAttribute('aria-hidden','true');
  for(const [fill,d] of paths){
    const path=svg('path');path.setAttribute('d',d);path.setAttribute('fill',fill);icon.append(path);
  }
  const button=btn('Войти через '+provider,action,'button secondary provider-button');
  button.prepend(icon);
  return button;
}
function login(){
  const card=box('auth panel stack',seal()),quick=box('stack tight providers');
  const tabs=box('auth-tabs'),panel=box('auth-body stack');
  const finish=()=>{store.removeItem('imperial.ref');location.replace('/cabinet');};
  async function telegramLogin(){
    const result=await api('signin',{channel:'telegram',ref:store.getItem('imperial.ref')||''});
    if(!card.isConnected||dlg.open)return;
    main.querySelector('.feedback')?.remove();
    const dialog=modal('Подтвердите вход',p('Код действует 6 минут.'));
    proof(dialog,result,'telegram',async code=>{
      await api('verify',{id:result.id,code});
      finish();
    });
  }
  if(site.brand.bot_url||site.preview)quick.append(providerButton('Telegram',telegramLogin));
  if(site.google)quick.append(providerButton('Google',()=>google()));
  if(quick.childElementCount)card.append(quick,box('by-email','или по почте'));
  card.append(tabs,panel);
  main.append(card);
  tabs.setAttribute('role','tablist');tabs.setAttribute('aria-label','Доступ по почте');
  panel.setAttribute('role','tabpanel');panel.id='auth-body';
  let mode='',address=site.preview?'guest@example.test':'',email;
  const sign=btn('Вход',()=>show('login'),'auth-tab'),join=btn('Регистрация',()=>show('register'),'auth-tab');
  tabs.append(sign,e('span','','|'),join);
  for(const [i,t] of [sign,join].entries()){
    t.setAttribute('role','tab');t.id='auth-tab-'+i;t.setAttribute('aria-controls',panel.id);
    t.onkeydown=ev=>{
      if(!['ArrowLeft','ArrowRight','Home','End'].includes(ev.key))return;
      ev.preventDefault();
      const next=ev.key==='Home'?sign:ev.key==='End'?join:t===sign?join:sign;
      next.focus();next.click();
    };
  }
  function show(next){
    if(mode===next)return;
    main.querySelector('.feedback')?.remove();
    if(email)address=email.value;
    const register=next==='register',active=register?join:sign,previous=mode;
    for(const t of [sign,join]){
      t.setAttribute('aria-selected',String(t===active));t.tabIndex=t===active?0:-1;
    }
    panel.setAttribute('aria-labelledby',active.id);
    mode=next;
    const render=()=>{
      const frame=box('stack auth-pane');
      panel.replaceChildren(frame);
      build(frame,next);
      if(previous&&!motion.matches&&frame.animate)tween(frame,[
        {opacity:.15,transform:'translateX('+(register?10:-10)+'px)'},{opacity:1,transform:'translateX(0)'}],220);
    };
    if(previous)switchContent(panel,render);else render();
  }
  function build(a,kind){
    const standard=kind==='login',register=kind==='register';
    if(kind==='code')a.append(note('Код действует 6 минут. После входа пароль можно изменить в разделе «Мой аккаунт».'));
    const field=input(a,'Электронная почта','Адрес для входа или восстановления доступа.',
      {type:'email',autocomplete:'username',required:true,placeholder:'name@example.test',value:address});
    email=field;
    if(site.preview)a.append(note('Для проверки используйте адрес @example.test. Код появится на экране.'));
    const details=()=>({email:field.value,ref:store.getItem('imperial.ref')||''});
    if(register){
      const fields=passwordFields(a,'Пароль'),check=consent(a),actions=box('stack');
      a.append(actions);
      const verify=challenge(actions,'mail');
      const send=primary('Отправить код на почту',async()=>{
        if(!field.reportValidity()||!check.reportValidity())return;
        const password=fields.value();
        if(!password)return;
        const target=field.value;
        const result=await api('signin',{channel:'email',...details(),register:true,password,accepted:true,...verify()});
        if(!a.isConnected)return;
        field.value=target;field.readOnly=true;
        main.querySelector('.feedback')?.remove();
        actions.replaceChildren(note('Письмо отправлено. Введите код в течение 6 минут.'));
        if(result.mock)actions.append(box('warn','Тестовый код · '+result.mock));
        const code=input(actions,'Код из письма','Восемь цифр из письма. Проверьте также папку «Спам».',
          {inputMode:'numeric',autocomplete:'one-time-code',maxLength:8,pattern:'[0-9]{8}',required:true});
        const proof=challenge(actions,'confirm');
        const submit=primary('Завершить регистрацию',async()=>{
          if(!code.reportValidity()||!check.reportValidity())return;
          const password=fields.value();
          if(!password)return;
          await api('verify',{id:result.id,code:code.value.trim(),password,accepted:true,...proof()});
          finish();
        });
        check.onchange=()=>{submit.disabled=!check.checked;};check.onchange();
        code.onkeydown=ev=>{if(ev.key==='Enter')submit.click();};
        actions.append(submit,btn('Изменить почту или запросить код повторно',()=>{mode='resend';show('register');},'link'));
        code.focus();
      });
      check.onchange=()=>{send.disabled=!check.checked;};check.onchange();
      actions.append(send);return;
    }
    const password=standard?input(a,'Пароль','Если пароль ещё не установлен или вы его забыли, выберите вход по коду.',
      {type:'password',autocomplete:'current-password',required:true}):null;
    const verify=challenge(a,standard?'password':'mail');
    async function beginEmail(){
      if(!field.reportValidity())return;
      const result=await api('signin',{channel:'email',...details(),...verify()});
      if(!a.isConnected)return;
      main.querySelector('.feedback')?.remove();
      a.replaceChildren(e('h2','','Проверьте почту'),p('Код действует 6 минут.'));
      const proofToken=challenge(a,'confirm');
      proof(a,result,'email',async code=>{
        try{await api('verify',{id:result.id,code,...proofToken()});}
        catch(err){
          if(!err.registration)throw err;
          return registration(a,(password,token)=>api('verify',{id:result.id,code,accepted:true,password,...token}),true);
        }
        finish();
      });
      a.append(btn('Изменить способ входа',()=>{mode='verify';show('login');},'link'));
    }
    if(!standard){
      const send=primary('Получить код',beginEmail);
      a.append(send,btn('Вернуться ко входу',()=>show('login'),'link'));
      field.onkeydown=ev=>{if(ev.key==='Enter')send.click();};return;
    }
    const submit=primary('Войти',async()=>{
      if(!field.reportValidity()||!password.reportValidity())return;
      await api('signin',{channel:'password',email:field.value,password:password.value,...verify()});
      password.value='';finish();
    });
    field.onkeydown=password.onkeydown=ev=>{if(ev.key==='Enter')submit.click();};
    a.append(submit,box('auth-alternatives',btn('Войти по коду на почту / Забыли пароль?',()=>show('code'),'link')));
  }
  show('login');
}
async function start(){
  if(location.pathname.startsWith('/google'))return googleReturn();
  const showDocument=mini&&['terms','privacy'].includes(startDoc);
  try{await initialize(api);}
  catch(err){
    if(!showDocument)throw err;
    location.replace('/'+startDoc);return;
  }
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
  const links=box('inline',documentLink('Условия','terms'),documentLink('Конфиденциальность','privacy'));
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
  if(mini&&!site.signed){
    document.title=b.brand_name;
    entry.hidden=true;
    landing();
    const back=b.bot_url?link('Вернуться к боту',b.bot_url,'button secondary sm'):null;
    main.prepend(box('consent-notice',p('Чтобы открыть кабинет, примите условия в боте и снова откройте Mini App.'),back));
    for(const a of main.querySelectorAll('a[href="/cabinet"],a[href="/login"]'))a.remove();
  }else if(showDocument||path==='/')landing();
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
  if(showDocument)await openDocument(startDoc).catch(()=>location.replace('/'+startDoc));
}
export {google,e,box,p,note,img,btn,primary,modal,confirm,input,select,notify,api,copy,main,site,dlg,link,
        devices,days,money,store,fail,guide,platform,proof,calculator,seal,chips,plural,copyText,motion,fieldset,currencyText,detectedOS,ticketMessage,tween};
start().catch(error=>{if(!site)main.replaceChildren();fail(error);});
