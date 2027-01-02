import {headers,mini,setToken,openInvoice,openBrowser} from './telegram.js';
import {google,passwordFields,challenge,e,box,p,note,img,btn,primary,modal,confirm,input,select,notify,api,copy,main,site,dlg,link,
        devices,days,money,store,fail,guide,platform,proof,calculator,seal,chips,plural,copyText,motion,fieldset,currencyText,detectedOS,ticketMessage,tween} from './site.js';

let data, index, tick, syncTimer, offset, poll, orderView, blockedView;
const fmt=(x,kind='full')=>ImperiaTime.format(x,kind);
const labels={pending:'Ожидает оплаты',creating:'Создаём счёт',unknown:'Проверяем создание счёта',
  confirmed:'Оплачен',disputed:'Открыт спор',review:'Нужна проверка',expired:'Истёк',
  canceled:'Отменён',failed:'Ошибка оплаты',refunded:'Средства возвращены',chargebacked:'Возврат по претензии'};
const line=(a,b)=>box('split',note(a),e('strong','',b));
const short=(label,fn)=>btn(label,fn,'link');
const unitName={hour:'Почасовой',day:'Посуточный',second:'Посекундный'};
const sub=()=>data.access?.find(x=>x.id===index);
function left(until){
  const seconds=Math.max(0,Math.ceil((Date.parse(until)-Date.now()-offset)/1000));
  const pad=n=>String(n).padStart(2,'0');
  return seconds?Math.floor(seconds/3600)+':'+pad(Math.floor(seconds/60)%60)+':'+pad(seconds%60):'Время истекло';
}
function timeLeft(until){
  const t=e('span','gold',left(until));t.dataset.until=until;return t;
}
async function done(message){
  dlg.close();
  await cabinet();
  notify(message);
}
function pickPlan(){
  modal('Новая подписка',calculator(null,null,true));
}
export async function checkout(params){
  if(params.operation==='trial'&&site.catalog?.trial&&Number(site.catalog.trial.price)===0){
    if(data?.owner.trial_granted)throw Error('Пробный доступ уже использован.');
    return confirm('Пробный доступ',days(site.catalog.trial.days)+' · '+devices(site.catalog.trial.tier)+
      '. Можно получить один раз.','Активировать бесплатно',async()=>{
        await api('trial');await done('Пробный доступ подключён.');
      });
  }
  const who=data?.owner.email||'telegram', key='imperial.pending.'+who, stored=store.getItem(key);
  if(stored)return resume(key);
  const intent={...params,request_id:crypto.randomUUID()};
  const source=dlg.open?document.getElementById('modal-title'):null;
  let price;
  try{price=await api('quote',{intent});}
  catch(err){
    if(source&&(!source.isConnected||!dlg.open))return;
    if(err.status===409&&intent.operation==='upgrade'&&sub()?.id===params.sid){
      await tiers(sub());notify(err.message,true);return;
    }
    throw err;
  }
  if(source&&(!source.isConnected||!dlg.open))return;
  const body=modal(({grant:'Покупка',upgrade:'Увеличение лимита',renew:'Продление',trial:'Пробный доступ'})[params.operation],
    e('h3','',price.name),line('Лимит',devices(price.tier)));
  if(price.detail?.unit){
    body.append(note(unitName[price.detail.unit]+' расчёт до '+fmt(price.detail.end)+'.'),
      box('inline',note('Осталось'),timeLeft(price.detail.end)));
  }else{
    body.append(line('Срок',days(price.days)));
    if(params.operation==='renew'&&params.tier&&sub()?.id===params.sid)
      body.append(note('Новый лимит начнёт действовать после текущего оплаченного срока · '+fmt(sub().paid_until)+'.'));
  }
  body.append(line('Сумма',money(price.total)),note('На оплату — '+price.expires_minutes+' мин.'+(params.operation==='upgrade'?' Оплатите до конца текущего периода.':'')));
  // A referral reservation can change the external payment and the accumulated tickets.
  const ticketLine=e('p','ticket-result');
  ticketLine.setAttribute('aria-live','polite');
  function showTickets(count){
    ticketLine.hidden=count==null;
    ticketLine.textContent=ticketLine.hidden?'':ticketMessage(count);
  }
  showTickets(price.tickets);
  let spend,method=price.methods[0],ticketTimer,ticketRequest=0,ticketPending=false;
  const choices=e('fieldset','payment-methods',e('legend','','Способ оплаты'));
  const tiles=box('payment-tiles');choices.append(tiles);
  const single=price.methods.length===1;
  const rewards=data?.referrals;
  if(rewards?.spend&&Number(rewards.available)>0){
    spend=input(body,'Оплатить бонусами, руб.','Оставьте 0, чтобы полностью оплатить выбранным способом. Сумма резервируется до завершения заказа.',
      {type:'number',step:'0.01',min:'0',max:String(Math.min(rewards.available,price.total)),value:'0'});
    body.append(note('Доступно '+money(rewards.available)));
  }else if(rewards&&!rewards.spend)body.append(note('Сейчас оплатить бонусами нельзя.'));
  if(price.methods.length>1){
    for(const entry of price.methods){
      const option=btn(paymentIcon(entry),()=>{
        method=entry;
        if(spend){spend.disabled=method.kind==='test';if(spend.disabled){spend.value='0';refreshTickets();}}
        update();
        for(const other of tiles.children)other.setAttribute('aria-pressed',String(other===option));
      },'pay-option');
      option.setAttribute('aria-pressed',String(entry===method));
      option.append(e('span','',entry.title),glyph('check'));tiles.append(option);
    }
    body.append(choices);
  }else if(!method)body.append(note('Онлайн-оплата временно недоступна.'));
  if(site.preview&&!(single&&method.id==='demo'))body.append(note('Тестовая оплата без списания денег.'));
  const proceed=primary('Создать заказ',async()=>{
    if(spend&&!spend.reportValidity())return;
    intent.referral=spend?.value||'0';
    if(Number(intent.referral)<Number(price.total))intent.method=method?.id;
    store.setItem(key,JSON.stringify({intent,stamp:price.stamp}));
    await sendIntent(key,single&&!!intent.method);
  });
  const update=()=>{
    const due=Number(price.total)-Number(spend?.value||0);
    proceed.disabled=ticketPending||due<0||(!method&&due>0);
    choices.disabled=due<=0;
    const xtr = method?.kind==='stars' && Number(method.rub_per_star)>0;
    const units = xtr ? starCount(due,method) : 0;
    const caption=method?.kind==='test'?'Оплатить без списания':due===0?'Подтвердить списание':xtr?'К оплате · '+units+' ⭐':'К оплате · '+money(Math.max(0,due));
    proceed.classList.toggle('pay-single',single&&due>0);
    if(single&&due>0){
      const label=e('span','pay-caption',e('strong','',caption),e('span','pay-name',method.title));
      proceed.replaceChildren(glyph('payment'),label,glyph('arrow'));
    }else proceed.replaceChildren(currencyText(caption));
  };
  const refreshTickets=()=>{
    clearTimeout(ticketTimer);
    const sequence=++ticketRequest,referral=spend.value||'0';
    ticketPending=false;
    if(price.tickets==null||Number(referral)===0)showTickets(price.tickets);
    else if(!spend.validity.valid||Number(referral)>Number(price.total))showTickets(null);
    else{
      ticketPending=true;
      ticketLine.hidden=false;ticketLine.textContent='Уточняем количество билетов…';
      ticketTimer=setTimeout(async()=>{
        if(!ticketLine.isConnected||!dlg.open)return;
        try{
          const next=await api('quote',{intent:{...intent,referral}});
          if(sequence!==ticketRequest||!ticketLine.isConnected||!dlg.open)return;
          if(next.stamp!==price.stamp)throw Error('Условия изменились. Откройте расчёт заново.');
          showTickets(next.tickets);ticketPending=false;update();
        }catch(error){
          if(sequence!==ticketRequest||!ticketLine.isConnected||!dlg.open)return;
          ticketLine.replaceChildren(error.message,' ',short('Повторить',refreshTickets));
        }
      },260);
    }
    update();
  };
  if(spend){spend.oninput=refreshTickets;spend.disabled=method?.kind==='test';}
  update();body.append(proceed,ticketLine);
}
function starCount(due,method){
  const denominator=100n*BigInt(method.rate_num);
  const numerator=BigInt(Math.max(0,Math.round(due*100)))*BigInt(method.rate_den);
  return ((numerator+denominator-1n)/denominator||1n).toString();
}
async function sendIntent(key,direct=false){
  let order;
  try{order=await api('purchase',JSON.parse(store.getItem(key)));}
  catch(err){
    if(err.status===409||err.status===422){store.removeItem(key);throw err;}
    return resume(key);
  }
  store.removeItem(key);
  if(direct&&!site.preview&&order.status==='pending'&&order.payment_url?.startsWith('https://')){
    history.replaceState(null,'','/cabinet?order='+encodeURIComponent(order.id));
    if(mini){
      await showOrder(order.id);
      if(order.provider==='stars')openInvoice(order.payment_url);
      // External browser requests must originate from a fresh user gesture.
    }else{
      store.setItem('imperial.order',order.id);
      location.assign(order.payment_url);
    }
    return;
  }
  await showOrder(order.id);
}
function resume(key){
  modal('Проверить платёж',p('Проверим, создан ли счёт. Повторно платить не нужно.'),
    primary('Проверить платёж',()=>sendIntent(key)));
}
export async function showOrder(id){
  clearTimeout(poll);
  const view=orderView=crypto.randomUUID();
  const host=modal('Платёж',note('Уточняем статус платежа…'));
  history.replaceState(null,'','/cabinet?order='+encodeURIComponent(id));
  let delay=2200;
  async function draw(){
    if(orderView!==view||!dlg.open)return;
    if(document.hidden){poll=setTimeout(draw,delay);return;}
    const r=await api('order',{id});
    if(orderView!==view||!dlg.open)return;
    const panel=box('stack',e('h3',r.status==='confirmed'?'ok':'',paymentStatus(r.status)),line('Сумма',money(r.total)),
      line('Бонусами',money(r.reserved)),line('К оплате',money(r.external)),note('№ '+r.id));
    if(r.provider==='test'){
      panel.replaceChildren(e('h3',r.status==='confirmed'?'ok':'',paymentStatus(r.status)),
        note('Тестовая оплата без списания денег'),line('Сумма заказа',money(r.total)),note('№ '+r.id));
    }
    if(r.status==='pending'){
      panel.append(note('Счёт до '+fmt(r.expires_at)));
      if(site.preview)panel.append(primary('Подтвердить тестовую оплату',async()=>{
        clearTimeout(poll);await api('preview-pay',{id});await draw();
      }));
      else if(r.payment_url&&mini&&r.provider==='stars')panel.append(primary('Оплатить звёздами',()=>openInvoice(r.payment_url)));
      else if(r.payment_url&&mini)panel.append(primary('Перейти к оплате',()=>openBrowser(r.payment_url)));
      else if(r.payment_url&&r.provider==='stars')panel.append(link('Оплатить в Telegram',r.payment_url,'button primary'));
      else if(r.payment_url)panel.append(link('Перейти к оплате',r.payment_url,'button primary'));
    }
    panel.append(btn('Обновить статус',()=>{clearTimeout(poll);return draw();}),btn('В кабинет',()=>dlg.close()));
    const phase=view+r.status+Boolean(r.payment_url);
    if(host.dataset.phase!==phase){
      host.dataset.phase=phase;
      modal('Платёж',panel);
    }
    if(['creating','pending','unknown'].includes(r.status)){
      clearTimeout(poll);poll=setTimeout(()=>draw().catch(fail),delay);delay=Math.min(30000,Math.round(delay*1.6));
    }
  }
  await draw();
}
document.querySelector('#dialog').addEventListener('close',()=>{
  clearTimeout(poll);
  if(orderView){
    orderView=null;history.replaceState(null,'','/cabinet');cabinet().catch(fail);
  }
});
async function tiers(s){
  const list=box('stack tight',note('Рассчитываем доплату…'));
  list.setAttribute('aria-live','polite');
  modal('Лимит устройств',p('Сейчас · '+devices(s.tier)),list);
  let result;
  try{result=await api('limits',{sid:s.id});}
  catch(err){if(dlg.open&&list.isConnected)list.replaceChildren(e('p','bad',err.message));return;}
  if(!dlg.open||!list.isConnected)return;
  list.replaceChildren();
  if(result.tier!==s.tier||result.next_tier!==s.next_tier){
    list.append(p('Лимит изменился. Обновите кабинет.'),btn('Обновить',()=>done('Данные обновлены.')));return;
  }
  const up=result.options.filter(x=>x.tier>s.tier),down=result.options.filter(x=>x.tier<s.tier);
  if(up.length){
    list.append(e('h3','','Увеличить лимит сейчас'),note(unitName[result.unit]+' расчёт до '+fmt(result.end)+'.'));
    const shown=new Set();
    for(const option of up){
      const tier=option.tier;
      if(option.due){
        list.append(btn('Увеличить до '+tier+' · +'+money(option.due),
          ()=>checkout({operation:'upgrade',sid:s.id,tier})));
      }else{
        if(!shown.has(option.reason)){
          shown.add(option.reason);
          list.append(box('warn',option.reason));
        }
        if(option.renew)list.append(btn('Продлить на '+devices(tier),()=>checkout({operation:'renew',sid:s.id,tier})));
        else list.append(note(devices(tier)+(s.next_tier?' · сначала отмените снижение лимита.':' · продление недоступно.')));
      }
    }
  }
  if(down.length){
    const group=fieldset('Уменьшить лимит со следующего периода',copyText('lower',
      'Текущий лимит сохранится до конца оплаченного срока. Выберите устройства, которые хотите оставить при продлении.'));
    group.className='lower-options';
    for(const {tier} of down)group.append(btn('Уменьшить до '+devices(tier),()=>lower(s,tier)));
    list.append(group);
  }
  if(!result.options.length)list.append(p('Для этого тарифа доступен один лимит.'));
}
function lower(s,tier){
  const count=s.devices.length,required=Math.min(count,tier);
  const overflow=count>tier;
  const instruction=overflow?
    (tier===1?'Отметьте устройство, которое останется активным после продления.':
      'Отметьте '+devices(tier)+', которые останутся активными после продления.'):
    (count?'Все подключённые устройства останутся активными.':'Подключённых устройств пока нет.');
  const prompt=e('p','keep-instruction',instruction);prompt.id='keep-instruction';
  const notice=note(overflow?'Остальные устройства отключатся автоматически.':
    'После продления ваш лимит — '+devices(tier)+'.');
  const body=modal('Уменьшение лимита',box('keep-intro',prompt,notice));
  body.classList.add('keep-view');
  const keys=new Set(),inputs=[];
  const counter=e('span','keep-count');
  counter.setAttribute('role','status');counter.setAttribute('aria-atomic','true');
  const list=box('keep-list');
  list.setAttribute('role','group');list.setAttribute('aria-labelledby',prompt.id);
  const save=primary('Сохранить выбор',async()=>{
    if(keys.size!==required)return;
    list.inert=true;
    try{await schedule(s,tier,[...keys]);}finally{list.inert=false;}
  });
  const sync=()=>{
    counter.textContent='Выбрано '+keys.size+' из '+tier;
    counter.classList.toggle('filled',keys.size===required);
    save.disabled=keys.size!==required;
    for(const input of inputs)input.disabled=!overflow||(!input.checked&&keys.size>=required);
  };
  if(count){
    body.append(counter,list);
    for(const dev of s.devices){
      const control=e('input','keep-check');control.type='checkbox';
      control.checked=!overflow||(s.next_tier===tier&&dev.keep===true);
      if(control.checked)keys.add(dev.key);
      control.onchange=()=>{
        if(control.checked)keys.add(dev.key);else keys.delete(dev.key);
        sync();
      };
      inputs.push(control);
      list.append(e('label','keep-choice',control,deviceIcon(dev),deviceLabel(dev)));
    }
  }
  sync();
  body.append(save);
}
async function schedule(s,tier,keep){
  await api('schedule',{sid:s.id,tier,keep,revision:s.revision,request_id:crypto.randomUUID()});
  await done(tier?'Лимит изменится при продлении.':'Понижение отменено.');
}
function deviceAction(s,action,dev){
  const [title,msg,button]={
    delete:['Удалить устройство?', 'Ключ отзовётся, место освободится. '+(s.hwid_delete_cooldown_minutes?
      'Повторное подключение через '+s.hwid_delete_cooldown_minutes+' мин. Можно разрешить раньше.':'Повторное подключение доступно сразу.'),'Удалить'],
    block:['Заблокировать устройство?','Место освободится. Устройство не сможет подключиться, пока вы не снимете блокировку.','Заблокировать'],
    unblock:['Снять блокировку?','Для подключения обновите подписку на устройстве. Ограничения сервиса останутся в силе.','Разрешить'],
    reset:['Сбросить ссылку и все ключи?','Старая ссылка перестанет работать. Скопируйте новую ссылку на каждое устройство после сброса.','Сбросить всё']
  }[action];
  confirm(title,msg,button,async()=>{
    await api('device',{action,sid:s.id,key:dev?.key,version:s.link_version,generation:dev?.generation});
    await done(action==='unblock'?'Ваш запрет снят.':'Изменения сохранены. Синхронизация может занять время.');
  });
}
function storePlatform(name,url){
  const value=name.toLowerCase().trim();
  if(/android|андроид|google\s*play|\bapk\b|ru\s*store|galaxy store|appgallery/.test(value))return 'Android';
  if(/mac\s*os|\bmac\b|macbook|\bdmg\b|\bpkg\b/.test(value))return 'macOS';
  if(/windows|виндовс|\bwin(?:32|64)?\b|\bexe\b|\bmsi\b|microsoft store/.test(value))return 'Windows';
  if(/linux|appimage|ubuntu|debian|\bdeb\b|\brpm\b/.test(value))return 'Linux';
  if(/ios|ipad|iphone|app\s*store|testflight/.test(value))return 'iOS';
  if(/\.apk(?:[?#]|$)|^https:\/\/play\.google\.com\//i.test(url))return 'Android';
  if(/\.dmg(?:[?#]|$)/i.test(url))return 'macOS';
  if(/\.(exe|msi)(?:[?#]|$)/i.test(url))return 'Windows';
  if(/\.(deb|rpm|appimage)(?:[?#]|$)/i.test(url))return 'Linux';
  return name;
}
function connectionGuide(){
  const {apps,os_layout:layout}=site.apps;
  const panel=e('details','connection-guide',e('summary','','Как подключиться'));
  const custom=site.content?.howto?.devices;
  // Only published platforms or configured guide variants, never store-only download labels.
  const platforms=(custom?.length?custom:Object.keys(layout).map(os=>({os,key:os,title:os})))
    .filter(d=>layout[d.os]?.some(row=>apps[row.app]));
  if(!platforms.length){
    panel.append(note('Инструкции пока недоступны.'));
    return panel;
  }
  const detected=detectedOS().toLowerCase();
  const matches=value=>value?.toLowerCase()===detected;
  const initial=platforms.find(d=>matches(d.key)||matches(d.title))||platforms.find(d=>matches(d.os));
  const os=e('fieldset','guide-os',e('legend','','Операционная система'));
  const clients=e('fieldset','guide-apps',e('legend','','Приложение'));
  const filters=box('stack tight guide-filter',os,clients);
  const entry=e('details','guide-entry');
  let chosen=initial||platforms[0],app;
  function showSteps(){
    entry.replaceChildren(e('summary','',apps[app].title+' · '+chosen.title),
      guide(app,chosen.os,chosen.key));
    entry.open=true;
  }
  function showApps(){
    const choices=layout[chosen.os].filter(row=>apps[row.app]).map(({app:id})=>[id,apps[id].title]);
    if(!choices.some(([id])=>id===app))app=choices[0][0];
    clients.hidden=choices.length===1;
    chips(clients,choices,app,id=>{app=id;showSteps();});
    showSteps();
  }
  chips(os,platforms.map(d=>[d.key,d.title]),chosen.key,key=>{
    chosen=platforms.find(d=>d.key===key);
    showApps();
  });
  if(detected&&!initial)filters.prepend(note('Для вашей системы нет отдельной инструкции. Выберите нужную платформу.'));
  panel.append(filters,entry);
  // Build steps on demand so closed guides do not fetch media or affect download filters.
  panel.ontoggle=()=>{
    if(!panel.open)return;
    if(!entry.childElementCount)showApps();
    const target=panel.offsetHeight<=dlg.clientHeight?panel:filters;
    target.scrollIntoView({block:'nearest'});
  };
  return panel;
}
function downloads(ids){
  const {apps,os_layout:layout}=site.apps;
  const rows=[];
  const systems=new Set(Object.keys(layout));
  for(const key of ids){
    for(const [name,url] of Object.entries(apps[key].store||{})){
      if(!url||!/^https:\/\//i.test(url))continue;
      const os=storePlatform(name,url);
      systems.add(os);rows.push({key,name,url,os});
    }
  }
  const detected=detectedOS();
  let selected=detected||[...systems][0]||'',app=null;
  if(selected)systems.add(selected);
  const title=e('h3','','Скачать приложение');
  const controls=box('stack tight download-filter');
  const list=box('downloads'),caption=e('span','os-caption');
  const toggle=btn('Другая ОС',()=>{
    controls.hidden=!controls.hidden;
    toggle.setAttribute('aria-expanded',String(!controls.hidden));
    toggle.textContent=controls.hidden?'Другая ОС':'Свернуть';
  },'link os-button');
  toggle.setAttribute('aria-expanded','false');
  controls.hidden=true;controls.id='download-options';toggle.setAttribute('aria-controls',controls.id);
  const group=box('stack tight download-block',box('split',title,toggle),controls,caption,list);
  const byOS=e('fieldset','',e('legend','','Операционная система'));
  const byApp=e('fieldset','',e('legend','','Все версии приложения'));
  controls.append(byOS,byApp);
  function paint(){
    const links=rows.filter(row=>app?row.key===app:row.os===selected);
    caption.textContent=app?apps[app].title+' · все платформы':selected;
    list.replaceChildren();
    for(const row of links){
      const info=apps[row.key];
      const label=app?row.name:info.title;
      const extra=app?row.os:row.name;
      const item=link(e('strong','',label),row.url,'store-link');
      if(extra!==label)item.append(note(extra));
      item.append(glyph('download'));
      list.append(item);
    }
    if(!links.length)list.append(note(rows.length?'Нет ссылок для этого варианта. Выберите другую ОС или приложение.':
      'Ссылки на установку пока не опубликованы.'));
    for(const [i,b] of [...byOS.querySelectorAll('.pick')].entries())
      b.setAttribute('aria-pressed',String(!app&&[...systems][i]===selected));
    for(const [i,b] of [...byApp.querySelectorAll('.pick')].entries())
      b.setAttribute('aria-pressed',String(ids[i]===app));
  }
  chips(byOS,[...systems].map(os=>[os,os]),selected,os=>{selected=os;app=null;paint();});
  chips(byApp,ids.map(k=>[k,apps[k].title]),null,k=>{app=k;paint();});
  paint();
  return group;
}
function connect(s){
  const host=modal('Подключить VPN');
  host.classList.add('connect-view');
  if(s.tier>0&&s.devices.length>=s.tier){
    const editable=!s.is_trial&&s.access==='FULL'&&s.tiers.length>1;
    const higher=editable&&s.tiers.some(t=>t>s.tier);
    const warning=box('warn slot-alert',e('span','',
      'Все места заняты ('+s.devices.length+' из '+s.tier+'). Повторный импорт на подключённом устройстве доступен. Для нового устройства освободите место'+(higher?' или увеличьте лимит.':'.')));
    warning.setAttribute('role','status');
    const actions=box('inline');
    if(editable)actions.append(short('Изменить лимит',()=>tiers(s)));
    actions.append(short('Освободить место',()=>{
      // Run after the dialog's normal focus restoration, including keyboard navigation.
      dlg.addEventListener('close',()=>{
        if(dlg.open)return;
        main.querySelector('.roster [data-view="devices"]')?.click();
        const list=main.querySelector('.board:not([inert]) .device-list');
        if(!list)return;
        list.scrollTop=0;
        list.querySelector('.device')?.focus({preventScroll:true});
        list.closest('.roster').scrollIntoView({block:'start',behavior:motion.matches?'instant':'smooth'});
      },{once:true});
      dlg.close();
    }));
    warning.append(actions);
    host.append(warning);
  }
  const {apps,os_layout:layout,order}=site.apps;
  const active=new Set(Object.values(layout).flat().map(x=>x.app));
  const ids=(order||Object.keys(apps)).filter(k=>active.has(k));
  const result=box('stack tight connect-result');
  const imports=box('options import-grid');
  imports.classList.toggle('square',ids.length===4);
  const options=box('stack tight beta-options');
  const quick=box('stack tight quick-add',e('h3','','Добавить в приложение'),imports);
  host.append(result,options);
  let gen=0,selected=null;
  if(ids.length)host.append(quick,downloads(ids),connectionGuide());
  const beta=s.links_beta&&ids.length?input(options,'Шифровать ссылку · бета',
      'Выберите приложение. Для HAPP ссылка передаётся сервису шифрования. Если сервис недоступен, останется обычная ссылка.',{type:'checkbox'}):null;
  const warning=box('warn','Бета-режим. Возможны сбои. При выборе HAPP ссылка передаётся сервису шифрования.');
  const status=note('');status.setAttribute('role','status');
  if(beta){
    options.append(warning,status);
    beta.onchange=()=>{selected=null;refresh();};
    warning.hidden=status.hidden=true;
  }else options.hidden=true;
  function paintImports(r){
    imports.replaceChildren();
    for(const id of ids){
      const info=apps[id],secureChoice=beta?.checked&&selected!==id;
      const href=r.imports?.[id];
      let action;
      if(secureChoice){
        action=btn(info.title,()=>{selected=id;return refresh();},'pick');
        action.setAttribute('aria-label','Подготовить ссылку для '+info.title);
      }else if(href){
        action=link(e('span','',info.title),href,'pick');
        action.setAttribute('aria-label','Добавить в '+info.title);
        action.append(glyph('launch'));
      }else{
        action=btn(info.title,()=>copy(r.url),'pick');
        action.setAttribute('aria-label','Скопировать для '+info.title);
        action.append(note('Копировать'));
      }
      if(info.logo)action.prepend(img(info.logo,'import-logo'));
      if(selected===id)action.classList.add('current');
      imports.append(action);
    }
  }
  async function refresh(){
    const n=++gen,encrypted=!!beta?.checked&&!!selected;
    result.setAttribute('aria-busy','true');
    result.replaceChildren(box('qr-place','Готовим ссылку…'));
    imports.replaceChildren();
    if(beta){
      warning.hidden=status.hidden=!beta.checked;
      status.textContent=selected?'Готовим ссылку для '+apps[selected].title+'…':'Выберите приложение ниже. Пока доступна универсальная ссылка.';
    }
    try{
      const r=await api('connection',{sid:s.id,app:selected,encrypted});
      if(gen!==n||!dlg.open||!result.isConnected)return;
      const picture=img(r.qr,'qr',r.encrypted?'QR-код для '+apps[selected].title:'Универсальный QR-код подписки');
      const caption=e('span','copy-caption','Скопировать ссылку');caption.setAttribute('aria-live','polite');
      const action=primary(caption,b=>copy(r.url,b));action.classList.add('copy-link');
      action.prepend(glyph('copy'));
      result.replaceChildren(picture,action,note(copyText('private_link','Не передавайте ссылку и QR-код другим людям.')));
      if(encrypted)status.textContent=r.encrypted?'Ссылка и QR-код для '+apps[selected].title+'. Нажмите на приложение для импорта.':
        'Шифрование недоступно. Ссылка и QR-код остались обычными.';
      paintImports(r);
      if(selected)imports.querySelector('.current')?.focus({preventScroll:true});
    }catch(err){
      if(gen===n&&dlg.open&&result.isConnected)result.replaceChildren(e('p','bad',err.message),btn('Повторить',refresh));
    }finally{if(gen===n)result.removeAttribute('aria-busy');}
  }
  return refresh();
}
const iconPaths={
  download:'M12 3v12m-5-5 5 5 5-5M4 16v5h16v-5',
  copy:'M9 8h11v13H9zM5 16H3V3h11v2',
  launch:'M6 18 18 6M7 6h11v11',
  mobile:'M8 2h8q2 0 2 2v16q0 2-2 2H8q-2 0-2-2V4q0-2 2-2ZM11 18h2',
  desktop:'M2 4h20v13H2zM12 17v4M8 21h8',
  orders:'M5 3h14v19l-3.5-2-3.5 2-3.5-2L5 22zM9 8h6M9 13h4',
  people:'M15 20v-1a6 6 0 0 0-12 0v1M13 8a4 4 0 1 1-8 0 4 4 0 0 1 8 0M17 5a4 4 0 0 1 0 7M18 15q4 1 4 5',
  ticket:'M2 5h20v5a2 2 0 0 0 0 4v5H2v-5a2 2 0 0 0 0-4zM15 5v2m0 4v2m0 4v2',
  help:'M3 16v-5a9 9 0 0 1 18 0v5q0 5-6 5h-3M3 12h4v6H4q-1 0-1-2M21 12h-4v6h3',
  arrow:'M9 6l6 6-6 6',
  check:'M5 12l5 5 9-10',
  sbp:'M5 3l14 9L5 21V3ZM5 9l8 5-8 5M5 9l8-5v4M13 14v6l-4-2',
  card:'M2 5h20v14H2zM2 10h20M6 15h4',
  crypto:'M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0ZM8 7h5a2.5 2.5 0 0 1 0 5H9h5a2.5 2.5 0 0 1 0 5H8M10 6v12M13 6v1m0 10v1',
  bank:'M2 9l10-6 10 6H2ZM5 12v6M12 12v6M19 12v6M2 21h20',
  stars:'M12 2l3 6.6 7 .9-5.2 5 .9 7.3-5.7-3.5-6 3.5 1-7.3-5-5 7-.9Z',
  payment:'M3 6h17v14H3zM3 6l13-3v3M21 11h-5a2 2 0 0 0 0 4h5Z'
};
function svg(view,cls,...paths){
  const ns='http://www.w3.org/2000/svg',el=document.createElementNS(ns,'svg');
  el.setAttribute('viewBox',view);el.setAttribute('class',cls);el.setAttribute('aria-hidden','true');
  for(const d of paths){
    const path=document.createElementNS(ns,'path');path.setAttribute('d',d);el.append(path);
  }
  return el;
}
const glyph=name=>svg('0 0 24 24','glyph '+name,iconPaths[name]);
function paymentIcon(method){
  return glyph(['sbp','card','bank','stars','crypto'].includes(method.kind)?method.kind:'payment');
}
function waves(){
  const lines=Array.from({length:18},(_,i)=>
    'M-10 '+(100+i*2)+' C170 '+(190-i*6)+' 300 '+(30+i*9)+' 505 '+(10+i*4)+' S620 90 690 70');
  // A fixed stroke gradient replaces the mask on the moving SVG.
  const art=svg('0 0 600 200','wave-lines',...lines);
  art.setAttribute('preserveAspectRatio','none');
  const gradient=document.createElementNS(art.namespaceURI,'linearGradient');
  gradient.id='wave-ink';
  gradient.setAttribute('gradientUnits','userSpaceOnUse');
  gradient.setAttribute('x2','600');
  for(const [offset,opacity] of [['4%',0],['34%',1/15],['82%',1]]){
    const stop=document.createElementNS(art.namespaceURI,'stop');
    stop.setAttribute('offset',offset);stop.setAttribute('stop-color','#e9b869');
    stop.setAttribute('stop-opacity',opacity);
    gradient.append(stop);
  }
  art.prepend(gradient);
  art.setAttribute('stroke','url(#wave-ink)');
  return box('waves',art);
}
const ago=new Intl.RelativeTimeFormat('ru-RU',{numeric:'always'});
function activity(stamp){
  if(!stamp)return 'Нет данных об активности';
  const elapsed=Math.max(0,Date.now()+offset-Date.parse(stamp));
  if(elapsed<60000)return 'только что';
  if(elapsed<3600000)return ago.format(-Math.floor(elapsed/60000),'minute');
  if(elapsed<86400000)return ago.format(-Math.floor(elapsed/3600000),'hour');
  return fmt(stamp).slice(0,-3);
}
function cleanLabel(value){
  const text=String(value||'').replace(/\s+/g,' ').trim();
  return /^(unknown|undefined|null|n\/a|none|неизвестно|-)$/i.test(text)?'':text;
}
function versioned(name,version){
  const a=cleanLabel(name),b=cleanLabel(version);
  if(!a)return /^\d/.test(b)?'':b;
  const tokens=text=>text.replace(/[/ ]v?(?=\d)/ig,' ').split(' ').filter((word,i,all)=>
    word&&word.toLowerCase()!==all[i-1]?.toLowerCase());
  const left=tokens(a),right=tokens(b.replace(/^v(?=\d+\.)/i,''));
  const same=(x,y)=>x.join(' ').toLowerCase()===y.join(' ').toLowerCase();
  if(same(left.slice(0,right.length),right))return left.join(' ');
  for(let n=Math.min(left.length,right.length);n>0;n--){
    if(same(left.slice(-n),right.slice(0,n)))return [...left,...right.slice(n)].join(' ');
  }
  return [...left,...right].join(' ');
}
function identity(d){
  const system=(d.os_label||versioned(d.os,d.os_version)).replace(/ (?=\d)/g,'\u00a0');
  const app=versioned(d.app,d.app_version);
  const name=cleanLabel(d.name)||'Устройство № '+d.slot_num;
  return {name,system,app};
}
function deviceIcon(d){
  return glyph(/windows|linux|mac|desktop|ноутбук/i.test(d.os||d.name)?'desktop':'mobile');
}
function segments(values){
  return values.filter(Boolean).map((value,i)=>e('span','',i?e('span','segment-dot',' · '):null,value));
}
function deviceLabel(d){
  const {name,system,app}=identity(d);
  const title=e('strong','',name);
  const caption=app||system?e('span','device-client',...segments([app,system])):null;
  const date=e('time','activity',activity(d.seen));
  if(d.seen){
    date.dateTime=d.seen;
    date.setAttribute('aria-label','Последняя активность · '+fmt(d.seen));
  }
  const meta=e('small','device-meta',caption,date);
  return e('span','device-label',title,meta);
}
function deviceActions(s,d){
  const actions=box('device-actions stack'),cooldown=s.hwid_delete_cooldown_minutes;
  const change=btn('Сменить ключ',()=>{
    actions.style.minHeight=actions.offsetHeight+'px';
    const cancel=btn('Отмена',()=>{
      actions.replaceChildren(...buttons);change.focus({preventScroll:true});
    });
    const message=note('Общая ссылка и остальные ключи сохранятся.');
    const accept=primary('Обновить ключ',async()=>{
      cancel.disabled=true;
      try{
        const result=await api('device',{action:'rotate',sid:s.id,key:d.key,generation:d.generation});
        if(result.rotated!==1)throw Error('Ключ не обновлён. Обновите список устройств.');
      }catch(err){
        message.className='bad';message.setAttribute('role','alert');
        message.textContent=err.message;return;
      }finally{cancel.disabled=false;}
      if(actions.isConnected&&dlg.open){
        const status=e('p','key-updated ok','Ключ обновлён. Обновите подписку в приложении.');
        status.setAttribute('role','status');
        const close=primary('Готово',()=>dlg.close());
        actions.replaceChildren(status,close);
        close.focus({preventScroll:true});
      }
      // Fetch the new generation before the next device operation.
      await cabinet();
    });
    actions.replaceChildren(e('strong','','Обновить ключ устройства?'),
      message,box('key-confirm',accept,cancel));
    accept.focus({preventScroll:true});
  });
  const buttons=[change,
    btn('Удалить'+(cooldown?' (блок '+cooldown+' мин)':''),()=>deviceAction(s,'delete',d)),
    btn('Заблокировать навсегда',()=>deviceAction(s,'block',d),'button secondary danger')];
  actions.append(...buttons);
  return actions;
}
function deviceMenu(s,d){
  const volume=new Intl.NumberFormat('ru-RU',{maximumFractionDigits:2}).format(d.bytes/1048576);
  const {name,system,app}=identity(d);
  const a=modal(name,line('Приложение',app||'Не указано'),line('Операционная система',system||'Не указана'),
    line('Добавлено',fmt(d.added_at)),line('Последняя активность',fmt(d.seen)),
    line('Трафик',volume+' МБ'));
  if(d.access==='DECOY')a.append(e('p','bad','Доступ ограничен сервисом'));
  if(d.failed||d.pending||d.ready)a.append(e('small',d.failed?'bad':'',
    'Доступно серверов · '+d.ready+(d.pending?' · Настраиваются · '+d.pending:'')+(d.failed?' · Недоступны · '+d.failed:'')));
  a.append(deviceActions(s,d));
}
let watcher,slideWatcher;
function deviceRows(s){
  const list=document.createDocumentFragment();
  if(!s.devices.length)list.append(p(copyText('empty','Здесь появятся подключённые устройства.')));
  for(const d of s.devices){
    const label=deviceLabel(d);
    if(d.access==='DECOY'||d.failed)label.append(e('small','bad',d.access==='DECOY'?'Доступ ограничен':'Ошибка настройки'));
    const row=btn(deviceIcon(d),()=>deviceMenu(s,d),'device');
    row.append(label,glyph('arrow'));row.setAttribute('aria-haspopup','dialog');row.dataset.focus='slot-'+d.slot_num;
    list.append(row);
  }
  return [...list.childNodes];
}
function blockRows(s,blocks){
  return blocks.map(d=>{
    const timer=d.permanent?note('Бессрочно'):box('inline',note('Осталось'),timeLeft(d.until));
    const b=box('block stack tight',e('strong','',d.name),timer);
    if(d.restricted)b.append(note('Дополнительно действует ограничение сервиса.'));
    b.append(short('Снять блокировку',()=>deviceAction(s,'unblock',d)));
    return b;
  });
}
function activeBlocks(s){
  const now=Date.now()+offset;
  return s.blocks.filter(b=>b.permanent||Date.parse(b.until)>now);
}
function devicesCard(){
  const list=box('device-list'),count=e('span','chip'),cache=new Map();
  const viewport=box('slide-window device-window',list);
  const title=box('split roster-title',e('h3','','Устройства'),count);
  const tabs=box('roster-tabs');
  tabs.setAttribute('role','tablist');tabs.setAttribute('aria-label','Устройства подписки');
  const content=box('roster-copy stack',title,viewport);
  const element=box('panel roster',content);
  // Keep the list at the same height when switching to a subscription without blocks.
  if(data.access.length>1&&data.access.some(s=>activeBlocks(s).length))content.classList.add('mixed-roster');
  const canAdd=s=>s.devices.length<s.tier&&s.access==='FULL';
  const add=site.preview===true&&site.preview_labels?.add_device&&data.access.some(canAdd)?
    btn(site.preview_labels.add_device,async()=>{await api('preview-device',{sid:sub().id});await cabinet();},'add-device'):null;
  if(add){add.dataset.focus='add-device';content.append(add);}
  const shade=()=>element.classList.toggle('more-devices',list.scrollTop+list.clientHeight+2<list.scrollHeight);
  list.onscroll=shade;
  watcher?.disconnect();
  watcher=new ResizeObserver(shade);watcher.observe(list);
  let current,nextExpiry=Infinity;
  function tab(key,label){
    const button=btn(e('span','',label),()=>{
      if(button.getAttribute('aria-selected')==='true')return;
      blockedView=key==='blocks'?current.id:null;
      show(current);
    },'roster-tab');
    button.dataset.view=key;
    button.setAttribute('role','tab');
    button.append(e('span','tab-count'));
    tabs.append(button);
    return (value,selected)=>{
      button.lastChild.textContent=value;
      button.setAttribute('aria-label',label+' · '+value);
      button.setAttribute('aria-selected',String(selected));
      button.tabIndex=selected?0:-1;
    };
  }
  const devicesTab=tab('devices','Устройства'),blocksTab=tab('blocks','Блокировки');
  tabs.onkeydown=event=>{
    if(!['ArrowLeft','ArrowRight','Home','End'].includes(event.key))return;
    event.preventDefault();
    const first=event.key==='Home'||(event.key!=='End'&&event.target===tabs.lastChild);
    const next=first?tabs.firstChild:tabs.lastChild;
    next.click();next.focus({preventScroll:true});
  };
  function show(s){
    current=s;
    const blocks=activeBlocks(s);
    nextExpiry=blocks.reduce((t,b)=>b.permanent?t:Math.min(t,Date.parse(b.until)),Infinity);
    if(!blocks.length||blockedView!==s.id)blockedView=null;
    const blocked=blockedView===s.id,slots=s.devices.length+' из '+s.tier;
    const heading=blocks.length?tabs:title;
    if(content.firstChild!==heading)content.firstChild.replaceWith(heading);
    count.textContent=slots;
    if(blocks.length){
      devicesTab(slots,!blocked);blocksTab(String(blocks.length),blocked);
    }
    list.setAttribute('role',blocks.length?'tabpanel':'region');
    list.setAttribute('aria-label',blocked?'Блокировки':'Устройства');
    if(add)add.style.visibility=!blocked&&canAdd(s)?'visible':'hidden';
    if(!cache.has(s.id))cache.set(s.id,deviceRows(s));
    list.replaceChildren(...(blocked?blockRows(s,blocks):cache.get(s.id)));
    list.scrollTop=0;shade();
  }
  function expire(){
    if(Date.now()+offset<nextExpiry)return;
    show(current);
    if(data.access.length===1&&!activeBlocks(current).length)viewport.style.removeProperty('--reserved');
  }
  return {element,list,viewport,show,expire};
}
function remaining(until){
  const sec=Math.max(0,Math.ceil((Date.parse(until)-Date.now()-offset)/1000));
  if(!sec)return 'Срок истёк';
  if(sec>=86400)return 'Ещё '+days(Math.floor(sec/86400));
  if(sec>=3600)return 'Ещё '+plural(Math.floor(sec/3600),{one:'час',few:'часа',many:'часов'});
  return sec>=60?'Ещё '+Math.floor(sec/60)+' мин':'Меньше минуты';
}
// Measure the tallest variant once per layout, never on a tab click. The sizer
// is outside the flow and carries no interactive elements into the live UI.
function reserveSlides(viewport,variants){
  const sizer=box('slide-measure',...variants);
  sizer.inert=true;sizer.setAttribute('aria-hidden','true');
  viewport.append(sizer);
  const height=Math.ceil(sizer.getBoundingClientRect().height);
  sizer.remove();
  viewport.style.setProperty('--reserved',height+'px');
}
function sizeSlides(pass,devices){
  if(data.access.length<2&&!activeBlocks(data.access[0]).length)return;
  const tabs=data.access;
  let previous='';
  const measure=()=>{
    if(!pass.isConnected)return;
    const key=[pass.clientWidth,devices.clientWidth,window.innerWidth].join('/');
    if(key===previous)return;
    previous=key;
    const sample=passDetails();
    reserveSlides(pass,tabs.map(s=>{
      sample.show(s);
      return sample.content.cloneNode(true);
    }));
    // Desktop height follows the left card. On mobile a long list scrolls
    // inside its viewport, so there is no need to measure off-screen rows.
    if(matchMedia('(max-width:900px)').matches){
      if(tabs.some(s=>s.devices.length>=10||s.blocks.length>=8))
        devices.style.setProperty('--reserved','480px');
      else reserveSlides(devices,tabs.flatMap(s=>{
        const rows=[box('device-list',...deviceRows(s))],blocks=activeBlocks(s);
        if(blocks.length)rows.push(box('device-list',...blockRows(s,blocks)));
        return rows;
      }));
    }
  };
  slideWatcher=new ResizeObserver(measure);
  slideWatcher.observe(pass);slideWatcher.observe(devices);
  measure();
  document.fonts.ready.then(()=>{previous='';measure();});
}

// Each viewport has its own travel distance. No animations on either shell.
function panelSwitch(parts,write){
  let active=[];
  function clear(){
    for(const {incoming,outgoing,before,viewport} of active){
      incoming.cancel();outgoing.cancel();before.remove();
      viewport.classList.remove('pushing');
      delete viewport.dataset.pushAxis;
      viewport.style.removeProperty('--locked-height');
    }
    active=[];
  }
  return (subscription,direction)=>{
    clear();
    const css=getComputedStyle(parts[0]).getPropertyValue('--sub-switch-duration').trim();
    const duration=parseFloat(css)*(css.endsWith('ms')?1:1000);
    if(motion.matches||!parts[0].animate||!(duration>0)){write(subscription);return;}
    const layers=parts.map(live=>{
      const viewport=live.parentElement;
      const {width,height}=viewport.getBoundingClientRect();
      const vertical=height<width;
      const travel=direction*(vertical?height:width);
      const shift=n=>vertical?'translateY('+n+'px)':'translateX('+n+'px)';
      const before=live.cloneNode(true);
      before.classList.add('swap-before');
      before.setAttribute('aria-hidden','true');before.inert=true;
      return {viewport,height,live,before,scroll:live.scrollTop,shift,travel,axis:vertical?'y':'x'};
    });
    for(const {viewport,height,before,scroll,axis} of layers){
      viewport.dataset.pushAxis=axis;
      viewport.style.setProperty('--locked-height',height+'px');
      viewport.classList.add('pushing');viewport.append(before);
      if(scroll){
        before.scrollTop=scroll;
        // A cloned scroller can round its maximum scroll offset differently.
        const delta=before.scrollTop-scroll;
        if(delta)before.style.translate='0 '+delta+'px';
      }
    }
    write(subscription);
    const curve='cubic-bezier(0.16, 1, 0.3, 1)';
    const run=active;
    for(const {viewport,live,before,shift,travel} of layers){
      const still={opacity:1,transform:shift(0)};
      const outgoing=tween(before,[still,{opacity:0,transform:shift(-travel)}],duration,curve);
      const incoming=tween(live,[{opacity:.15,transform:shift(travel)},still],duration,curve);
      run.push({incoming,outgoing,before,viewport});
    }
    // A canceled run must never release the next run's height or layers.
    Promise.allSettled(run.flatMap(a=>[a.incoming.finished,a.outgoing.finished])).then(()=>{
      if(active===run)clear();
    });
  };
}
function passDetails(){
  const status={FULL:'Активна',EXPIRED:'Срок истёк',LIFELINE:'Lifeline',BLOCKED:'Доступ ограничен'};
  const state=e('span'),counter=e('h2'),expiry=e('p','expiry'),plan=e('p','plan');
  const head=box('pass-head',state,counter,expiry,plan),message=p(''),sync=note('');
  const pending=note(''),down=box('split',pending,short('Отменить понижение',()=>schedule(sub(),null,[])));
  const connectVPN=primary('Подключить VPN',()=>connect(sub()));
  const renew=btn('Продлить',()=>sub().is_trial?pickPlan():checkout({operation:'renew',sid:sub().id}));
  const lifeline=btn('Подключить Lifeline',()=>connect(sub()));
  const limit=btn('Изменить лимит',()=>tiers(sub()));
  limit.setAttribute('aria-label','Изменить лимит устройств');limit.dataset.focus='limits';
  const actions=box('pass-actions');
  const reset=short('Сбросить ссылку и все ключи',()=>deviceAction(sub(),'reset'));
  reset.classList.add('reset');
  const content=box('pass-copy stack',box('pass-heading',head),message,down,sync,actions,reset);
  function show(s){
    const full=s.access==='FULL',life=s.access==='LIFELINE',blocked=s.access==='BLOCKED';
    state.className='state overline '+(full?'ok':life?'gold':'bad');
    state.textContent=status[s.access];
    delete counter.dataset.expiry;
    if(full){
      counter.dataset.expiry=s.paid_until;
      counter.textContent=remaining(s.paid_until);
    }else if(life)counter.replaceChildren(s.until_at?timeLeft(s.until_at):'Бессрочно');
    else counter.textContent='Подписка № '+s.number;
    const end=life?s.until_at:s.paid_until;
    expiry.hidden=!end;
    if(end){
      const stamp=e('time','',fmt(end).slice(0,-3));stamp.dateTime=end;
      expiry.replaceChildren(s.access==='EXPIRED'?'Истекла ':'До ',stamp);
    }
    plan.replaceChildren(...segments([s.name,s.days?days(s.days):null,devices(s.tier),s.price!=null?money(s.price):null]));
    message.hidden=!life&&!blocked;
    if(life)message.textContent=copyText('lifeline','Ограниченный доступ для продления.');
    if(blocked)message.textContent=s.month_exhausted?'Месячный лимит трафика исчерпан. Сброс 1-го числа в 00:00 UTC.':s.paused&&!s.forbidden?'Подписка приостановлена.':'Свяжитесь с поддержкой для проверки ограничения.';
    down.hidden=!s.next_tier;
    if(s.next_tier)pending.textContent='При продлении · '+devices(s.next_tier);
    sync.hidden=s.sync_state==='ready'||site.preview;
    if(!sync.hidden)sync.textContent=({pending:'Подключение настраивается',partial:'Некоторые серверы временно недоступны',
      error:'Ошибка настройки. Обратитесь в поддержку.'})[s.sync_state]||'Синхронизация приостановлена';
    renew.textContent=s.is_trial?'Выбрать тариф':'Продлить';
    renew.className='button '+(full?'secondary':'primary');
    const buttons=[full&&connectVPN,!blocked&&renew,life&&lifeline,full&&!s.is_trial&&s.tiers.length>1&&limit].filter(Boolean);
    actions.hidden=!buttons.length;
    if(actions.children.length!==buttons.length||buttons.some((b,i)=>actions.children[i]!==b))actions.replaceChildren(...buttons);
  }
  return {content,show};
}
function subscription(initial){
  const pass=passDetails(),roster=devicesCard();
  const viewport=box('slide-window pass-window',pass.content);
  const card=box('panel primary-card pass stack',box('wave-frame',waves()),seal(),viewport);
  const element=box('board-host',box('board',card,roster.element));
  const show=s=>{pass.show(s);roster.show(s);};
  show(initial);
  return {element,expire:roster.expire,measure:()=>sizeSlides(viewport,roster.viewport),
    switchTo:panelSwitch([pass.content,roster.list],show)};

}
function referral(){
  const r=data.referrals;
  const a=box('panel stack',e('h3','','Приглашения'));
  if(!r){a.append(note('Не удалось получить баланс.'));return a;}
  a.append(line('Доступно',money(r.available)),line('Зарезервировано',money(r.reserved)));
  if(Number(r.debt))a.append(line('К возврату',money(r.debt)));
  if(r.referral_enabled){
    a.append(note(r.terms));
    const base=site.preview?location.origin:site.brand.cabinet_url;
    if(base&&r.user_short)a.append(btn('Скопировать приглашение',()=>copy(base+'/?ref='+encodeURIComponent(r.user_short))));
  }
  if(r.events.length)a.append(short('История операций',()=>{
    const events=modal('Бонусы за приглашения');
    function append(batch){
      const types={reserve:'Резерв',release:'Возврат резерва',spend:'Оплата',bonus:'Бонус',percent:'Начисление',reverse:'Возврат'};
      for(const row of batch.events)events.append(line(fmt(row.created_at)+' · '+(types[row.kind]||row.kind),money(row.amount)));
      if(batch.more)events.append(btn('Ещё',async b=>{const more=await api('referrals',{before:batch.events.at(-1).id});b.remove();append(more);}));
    }
    append(r);
  }));
  return a;
}
function drawLabel(d){
  const name=d.name?.trim();
  if(!name)return 'Тираж №'+(d.number??d.id)+' от '+fmt(d.started_at,'date');
  return d.active?name:'ТИРАЖ '+name;
}
function drawPeriod(d){
  const end=d.stopped_at||d.scheduled_end_at;
  return !d.active&&d.show_history_period&&d.started_at&&end?
    note('Период · '+fmt(d.started_at,'date')+' — '+fmt(end,'date')):null;
}
function supportLink(){
  return site.brand.support_url||(site.brand.support_email?'mailto:'+site.brand.support_email:'');
}

function drawRecord(x){
  const count=plural(x.tickets,{one:'билет',few:'билета',many:'билетов'});
  const matches=new Set((x.matches||[]).map(String));
  const numbers=x.numbers?.length?
    e('p','ticket-numbers gold',(x.numbers.length===1?'Билет ':'Номера билетов · ')+x.numbers.map(n=>'№\u00a0'+n).join(', ')):
    note(x.tickets?'Номера пока не опубликованы.':'Билетов пока нет.');
  const title=x.name?.trim()?'Тираж №'+x.id+' · '+x.name:drawLabel(x);
  const card=box('stack tight ticket-record',line(title,count),drawPeriod(x));
  if(x.winning_numbers?.length){
    const results=box('winning-list');
    for(const [i,n] of x.winning_numbers.entries()){
      const own=matches.has(String(n));
      results.append(e('span',own?'my-win':'',(i+1)+') Билет №'+n,own?e('b','','Ваш билет'):null));
    }
    card.append(e('strong',matches.size?'gold':'',matches.size?'Вы выиграли!':'Тираж завершён'),
      note('Выпавшие номера'),results);
  }
  card.append(numbers);
  return card;
}

function ticketHistory(draws){
  const host=modal('Мои билеты');
  function append(page){
    for(const x of page.items)host.append(drawRecord(x));
    if(page.more)host.append(btn('Ещё тиражи',async button=>{
      const next=await api('me',{section:'draws',before:page.items.at(-1).id});
      if(!button.isConnected)return;
      button.remove();append(next);
    }));
  }
  append(draws);
}

function winnerBanner(win){
  const description=box('win-description',
    e('small','','Тираж №'+win.id),
    e('h2','','Вы выиграли!'),
    e('p','ticket-numbers',(win.matches.length===1?'Ваш билет ':'Ваши билеты ')+win.matches.map(n=>'№'+n).join(', ')));
  const actions=box('win-actions',btn('К тиражу',async()=>{
    const page=await api('me',{section:'draws',draw_id:win.id});
    if(!page.items[0]?.winning_numbers?.length){await cabinet();return notify('Результаты обновлены.');}
    modal('Результаты тиража',drawRecord(page.items[0]));
  },'button primary sm'));
  const help=supportLink();
  if(help)actions.append(link('Поддержка',help,'button secondary sm'));
  const banner=e('section','win-banner',glyph('ticket'),description,actions);
  banner.setAttribute('aria-label','Выигрыш в тираже №'+win.id);
  actions.append(short('Понятно',async()=>{
    await api('me',{section:'draws',action:'read',draw_id:win.id,numbers:win.matches});
    if(!banner.isConnected)return;
    data.draws.wins=data.draws.wins.filter(w=>w.id!==win.id);
    banner.remove();
  }));
  return banner;
}

function raffle(){
  const d=data.draws;
  const a=box('panel stack',e('h3','','Розыгрыши'));
  if(!d){a.append(note('Не удалось получить билеты.'));return a;}
  if(d.restricted)a.append(e('p','bad','Участие ограничено. Обратитесь в поддержку.'));
  const draw=d.items.find(x=>x.active);
  if(draw)a.append(e('strong','gold draw-title',drawLabel(draw)),line('Мои билеты',draw.tickets),note(draw.scheduled_end_at?'До '+fmt(draw.scheduled_end_at):'Тираж открыт'));
  else a.append(note('Тираж завершён.'));
  const result=d.items.find(x=>x.winning_numbers?.length);
  if(result)a.append(drawRecord(result));
  a.append(line('Накоплено',money(d.carry)));
  if(d.remaining!=null)a.append(line('До следующего билета',money(d.remaining)));
  if(d.items.length)a.append(short('Билеты и тиражи',()=>ticketHistory(d)));
  if(d.phone)a.append(note(d.phone));
  a.append(btn(d.phone?'Изменить телефон':'Добавить телефон',()=>{
    const field=input(modal('Телефон участника'),'Номер с кодом страны','Для участия в тиражах. Смена телефона сохраняет историю.',{type:'tel',value:d.phone||''});
    document.querySelector('#body').append(primary('Сохранить',async()=>{const r=await api('phone',{phone:field.value});await done(r.msg);}));
  }));
  return a;
}
function promo(){
  const a=modal('Активировать промокод');
  const code=input(a,'Промокод',copyText('promo','Промокод можно применить к новой или действующей подписке.'),{maxLength:80});
  const target=select(a,'Куда применить','Тариф и лимит устройств должны совпадать с условиями кода.',
    [['','Новая подписка'],...(data.access||[]).filter(s=>!s.is_trial).map(s=>[s.id,'Подписка № '+s.number+' · '+s.name])]);
  a.append(primary('Применить',async()=>{await api('promo',{code:code.value,sid:Number(target.value)||null});await done('Промокод активирован.');}));
}
function passwordEditor(){
  const title=data.owner.has_password?'Изменить пароль':'Установить пароль';
  const a=modal(title,note(data.owner.password_email));
  const fields=passwordFields(a),{first,repeat}=fields;
  const save=primary('Сохранить пароль',async()=>{
    const password=fields.value();
    if(!password)return;
    await api('set-password',{password});
    first.value=repeat.value='';
    data.owner.has_password=true;
    modal('Пароль сохранён',p('Войти можно по паролю или по коду из письма.'),primary('К аккаунту',account));
  });
  repeat.onkeydown=ev=>{if(ev.key==='Enter')save.click();};
  a.append(note('Остальные браузерные сеансы завершатся. Вход по коду останется доступен.'),save,btn('Отмена',account,'link'));
}
function account(){
  const a=modal('Мой аккаунт',p(data.owner.email||data.owner.password_email||'Аккаунт Telegram'),note(data.owner.telegram?'Telegram подключён':'Вход по почте'));
  if(data.owner.password_email){
    a.append(btn(data.owner.has_password?'Изменить пароль':'Установить пароль',passwordEditor));
  }
  if(!(data.owner.password_email||data.owner.email)||!data.owner.telegram){
    a.append(btn('Объединить Telegram и почту',()=>merge()));
    if(!data.owner.email&&!data.owner.password_email)a.append(btn('Добавить новую почту',()=>{
      const host=modal('Подтвердить адрес',p('Укажите новую почту для входа в этот кабинет. На неё придёт одноразовый код.'));
      const email=input(host,'Новая почта','Для существующего аккаунта используйте объединение.',{type:'email'});
      const verify=challenge(host,'mail');
      host.append(primary('Получить код',()=>attachEmail(email.value,verify)));
    }));
  }
  if(data.owner.google)a.append(note('Google подключён'));
  else if(site.google)a.append(btn('Привязать Google',()=>google(true)));
  const marker=box('session-controls stack');marker.hidden=true;
  a.append(marker);
  api('session-count').then(({others})=>{
    if(!marker.isConnected||!others)return;
    marker.hidden=false;
    marker.append(btn('Выйти на других устройствах',()=>{
      confirm('Завершить другие сеансы?',mini?'В браузерах потребуется новый вход. Кабинет в Telegram останется открытым.':
        'Выйдем из всех других браузеров. Этот сеанс и Telegram останутся открытыми.','Завершить сеансы',async()=>{
          await api('logout-others');dlg.close();notify('Другие сеансы в браузерах завершены.');
        });
    }));
  }).catch(err=>{if(marker.isConnected){marker.hidden=false;marker.append(note(err.message));}});
  if(!mini)a.append(btn('Выйти',async()=>{await api('logout');store.clear();location.replace('/');}));
}
async function attachEmail(email,verify){
  const r=await api('attach',{email,...verify()});
  proof(modal('Подтвердить почту',p('Введите код из письма на '+email+'. Он действует 6 минут.')),r,'email',async code=>{
    await api('attach-verify',{id:r.id,code});
    await done('Почта добавлена.');
  });
}
export function merge(address='',google_request=null){
  const own=data.owner.password_email||data.owner.email;
  const start=modal('Объединить аккаунты',note('Подписки сохранят свои сроки. До объединения вы увидите результат.'));
  const email=own?null:input(start,'Почта аккаунта','Если адрес свободен, его можно привязать к этому аккаунту.',
    {type:'email',value:address,readOnly:!!address,required:true});
  const verify=own?()=>({}):challenge(start,'mail');
  start.append(primary(own?'Подтвердить Telegram':'Получить код',async()=>{
    if(email&&!email.reportValidity())return;
    const first=await api('merge',{step:'begin',email:email?.value||'',...verify()});
    if(first.channel==='attach'){
      const target=email.value;
      const offer=modal('Привязать почту',p('Аккаунта с такой почтой нет. Хотите привязать эту почту к текущему аккаунту?'),
        note(target));
      const next=challenge(offer,'mail');
      offer.append(primary('Да, привязать',()=>attachEmail(target,next)),btn('Отмена',account,'link'));
      return;
    }
    const call=(step,fields)=>api('merge',{step,id:first.id,...fields});
    const channel=first.channel;
    const current=channel==='telegram'?modal('Подтвердите Telegram'):
      modal('Подтвердите почту',p('Введите код из письма на '+email.value+'. Он действует 6 минут.'));
    proof(current,first,channel,async code=>{
        const r=await call(channel,{code});
        const a=modal('Проверьте объединение',line('Активные подписки',r.subscriptions),line('Платежи',r.orders),
          line('Билеты',r.tickets),p('Проверьте подписки и выберите основной телефон, если их два. История и ограничения сохранятся.'+(mini?' Прежние сеансы завершатся, Mini App останется открыт.':' После объединения войдите заново.')));
        a.append(line('Реферальные средства',money(r.available)),line('Зарезервировано',money(r.reserved)),
          line('Накоплено на билет',money(r.carry)),note(r.trial_used?'Пробный доступ уже использован.':'Пробный доступ не использован.'));
        for(const x of r.items)a.append(line(x.name+' · '+devices(x.tier),fmt(x.paid_until)));
        if(r.limited)a.append(e('p','warn','У одного из аккаунтов действуют ограничения.'));
        const phone=r.phones.length>1?select(a,'Основной номер','Сохранятся история и ограничения обоих номеров.',r.phones.map(x=>[x,x])):null;
        a.append(primary(mini?'Объединить':'Объединить и выйти',async()=>{
          const result=await call('confirm',{revision:r.revision,phone:phone?.value,google_request});
          store.clear();
          if(mini){setToken(result.session);dlg.close();await cabinet();notify('Аккаунты объединены.');}
          else location.replace('/login');
        }));
    });
  }));
}
function paymentStatus(code){
  const tone=code==='confirmed'?'ok':['pending','creating','unknown'].includes(code)?'gold':
    ['failed','review','disputed','chargebacked'].includes(code)?'bad':'muted';
  return e('span','payment-status '+tone,labels[code]||'Проверить');
}
function paymentTitle(r){
  if(r.operation==='upgrade')return [e('span','','Увеличение лимита до '+plural(r.tier,{one:'устройства',few:'устройств',many:'устройств'}))];
  const pieces=[];
  if(r.operation==='renew')pieces.push('Продление');
  pieces.push(r.name||(r.operation==='trial'?'Пробный доступ':'Подписка'));
  const term=r.days&&days(r.days);
  if(term&&!pieces.includes(term)&&!/^\d+\s+(месяц(а|ев)?|год|года|лет)$/i.test(r.name))pieces.push(term);
  if(r.tier)pieces.push(devices(r.tier));
  return segments(pieces);
}
function orders(){
  const a=box('panel stack',e('h3','','Платежи'));
  if(!data.history){a.append(note('История оплат временно недоступна.'));return a;}
  function append(batch){
    for(const r of batch.rows){
      const heading=e('span','payment-heading',e('strong','payment-title',...paymentTitle(r)),e('b','payment-amount',money(r.total)));
      const line=btn(heading,()=>showOrder(r.id),'payment-row');
      line.append(note((r.provider==='test'?'Тест · ':'')+fmt(r.paid_at||r.created_at)),paymentStatus(r.status));
      if(r.status==='pending')line.append(e('span','pay-now','Перейти к оплате →'));
      a.append(line);
    }
    if(batch.more)a.append(btn('Показать ещё',async b=>{const more=await api('history',{before:batch.rows.at(-1).id});b.remove();append(more);}));
  }
  a.append(note(data.history.rows.length?'История оплат подписок и изменений лимита':'Платежей пока нет.'));
  append(data.history);return a;
}
function tile(icon,title,summary,content,details){
  const button=btn(glyph(icon),()=>{
    const panel=content();
    panel.firstElementChild.remove();
    panel.className='stack tight';
    modal(title,panel);
  },'panel tile '+icon);
  button.append(e('span','tile-title',title),glyph('arrow'),e('strong','',summary),note(details));
  button.setAttribute('aria-haspopup','dialog');button.dataset.focus=icon;
  return button;
}
function shortcuts(){
  const last=data.history?.rows[0],r=data.referrals,d=data.draws;
  const draw=d?.items.find(i=>i.active);
  const published=d?.items.find(i=>!i.active&&(i.winning_numbers?.length||i.numbers?.length));
  const cards=box('cards shortcuts',
    tile('orders','Платежи',last?money(last.total):data.history?'Платежей пока нет':'Недоступно',orders,
      last?e('span','',paymentStatus(last.status),' · '+fmt(last.paid_at||last.created_at,'date')):'История оплат'),
    tile('people','Приглашения',r?money(r.available):'Недоступно',referral,
      r?.reserved>0?'В резерве · '+money(r.reserved):'Бонусы за приглашения'));
  if(draw||published){
    cards.append(tile('ticket','Розыгрыши',draw?plural(draw.tickets,{one:'билет',few:'билета',many:'билетов'}):
      'Тираж завершён',raffle,draw?drawLabel(draw):published.matches?.length?'Вы выиграли!':
      published.winning_numbers?.length?'Результаты тиража №'+published.id:published.name?.trim()||'Мои билеты'));
  }
  if(!d)return box('stack',cards,note('Не удалось проверить доступные розыгрыши. Обновите кабинет.'));
  return cards;
}
let tabWatcher;
function plans(switchBoard){
  const picker=box('subscriptions');
  picker.setAttribute('role','group');picker.setAttribute('aria-label','Ваши подписки');
  for(const s of data.access){
    const b=btn('Подписка № '+s.number,()=>{
      if(index===s.id)return;
      const direction=s.number>sub().number?1:-1;
      index=s.id;
      for(const other of picker.children)other.setAttribute('aria-pressed',String(other===b));
      b.scrollIntoView({block:'nearest',inline:'nearest'});
      switchBoard(s,direction);
      main.querySelector('.selection').textContent='Подписка № '+s.number+' · '+s.name+' · '+devices(s.tier);
    },'pill');
    b.setAttribute('aria-pressed',String(s.id===index));
    b.dataset.focus='subscription-'+s.id;
    picker.append(b);
  }
  picker.onkeydown=event=>{
    const dir={ArrowRight:1,ArrowLeft:-1}[event.key];
    if(!dir)return;
    const buttons=[...picker.children];
    const next=buttons[(buttons.indexOf(event.target)+dir+buttons.length)%buttons.length];
    event.preventDefault();next.focus();next.click();
  };
  const shade=()=>{
    picker.classList.toggle('fade-left',picker.scrollLeft>1);
    picker.classList.toggle('fade-right',picker.scrollLeft+picker.clientWidth+1<picker.scrollWidth);
  };
  picker.onscroll=shade;
  tabWatcher=new ResizeObserver(shade);
  tabWatcher.observe(picker);
  // Font loading can change the width of the pills without resizing their container.
  for(const button of picker.children)tabWatcher.observe(button);
  return picker;
}
function render(){
  const prev=document.activeElement,wasInside=main.contains(prev);
  const oldList=main.querySelector('.device-list')?.scrollTop||0;
  const oldTab=main.querySelector('.subscriptions')?.scrollLeft||0;
  watcher?.disconnect();tabWatcher?.disconnect();slideWatcher?.disconnect();
  main.className='wrap cab';
  const entry=document.querySelector('#entry');
  entry.textContent='Аккаунт';entry.setAttribute('aria-haspopup','dialog');
  entry.onclick=event=>{event.preventDefault();account();};
  const refresh=short('Обновить',cabinet);refresh.dataset.focus='refresh';
  const caption=box('split cab-title',e('h1','','Мой кабинет'),refresh);
  if(site.preview===true&&site.preview_labels?.banner)caption.append(e('p','test',site.preview_labels.banner));
  main.replaceChildren(caption);
  for(const win of data.draws?.wins||[])main.append(winnerBanner(win));
  if(data.owner.restricted)main.append(p('Доступ к операциям ограничен. Обратитесь в поддержку.'));
  let expireBlocks;
  if(!data.access)main.append(p('Подписки временно недоступны. Обновите данные позже.'));
  else if(data.access.length){
    if(!sub())index=data.access[0].id;
    const current=e('span','selection');current.setAttribute('role','status');
    const board=subscription(sub()),picker=plans(board.switchTo);
    main.append(picker,current,board.element);
    board.measure();expireBlocks=board.expire;
    picker.scrollLeft=oldTab;
    const selected=picker.querySelector('[aria-pressed=true]');
    if(selected.offsetLeft+selected.offsetWidth>picker.scrollLeft+picker.clientWidth||selected.offsetLeft<picker.scrollLeft)
      picker.scrollLeft=selected.offsetLeft;
    main.querySelector('.device-list').scrollTop=oldList;
  }else main.append(calculator());
  const actions=box('cab-links',short('Активировать промокод',promo));
  if(data.access?.length)actions.prepend(short('+ Новая подписка',pickPlan));
  const help=supportLink();
  if(help){
    const support=link('Поддержка',help);support.prepend(glyph('help'));actions.append(support);
  }
  main.append(actions,shortcuts());
  if(wasInside){
    const target=[...main.querySelectorAll('button')].find(b=>prev.dataset.focus?
      b.dataset.focus===prev.dataset.focus:b.textContent===prev.textContent);
    (target||main.querySelector('.pill[aria-pressed=true]')||refresh).focus({preventScroll:true});
  }
  clearInterval(tick);
  let nextActivity=0;
  tick=setInterval(()=>{
    expireBlocks?.();
    if(!document.hidden&&Date.now()>=nextActivity){
      nextActivity=Date.now()+30000;
      for(const date of document.querySelectorAll('time.activity[datetime]')){
        const label=activity(date.dateTime);
        if(date.textContent!==label)date.textContent=label;
      }
    }
    document.querySelectorAll('[data-until]').forEach(t=>t.textContent=left(t.dataset.until));
    const headline=main.querySelector('[data-expiry]');
    if(headline){
      const label=remaining(headline.dataset.expiry);
      if(label!==headline.textContent)headline.textContent=label;
    }
  },1000);
  clearTimeout(syncTimer);
  if(!site.preview&&data.access?.some(s=>s.sync_state==='pending'||s.devices.some(d=>d.pending))){
    syncTimer=setTimeout(()=>{if(!dlg.open&&!document.hidden)cabinet().catch(fail);},12000);
  }
}
document.addEventListener('visibilitychange',()=>{
  if(data&&!document.hidden&&!dlg.open&&location.pathname==='/cabinet')cabinet().catch(fail);
});

export async function cabinet(){
  const previous=data;
  data=await api('me');
  // A payment can change the personal remainder or close a draw while the cabinet stays open.
  const drawKey=v=>JSON.stringify([v?.items?.find(i=>i.active)?.id,v?.carry,v?.restricted]);
  if(previous&&(site.catalog?.ticket_error||drawKey(previous.draws)!==drawKey(data.draws))){
    try{
      const latest=await (await fetch('/api/site',{headers:headers(),cache:'no-store',signal:AbortSignal.timeout(6000)})).json();
      if(!latest.catalog)throw Error('Тарифы недоступны');
      site.catalog=latest.catalog;
    }catch(error){
      console.error('Не удалось обновить расчёт билетов',error.name);
      if(site.catalog)Object.assign(site.catalog,{ticket_error:true,ticket_counts:{},draw_active:false});
    }
  }
  if(data.access){
    data.access.sort((a,b)=>a.number-b.number);
    data.access.forEach((s,i)=>s.number=i+1);
  }
  site.trialUsed=data.owner.trial_granted;offset=Date.parse(data.now)-Date.now();render();
}
