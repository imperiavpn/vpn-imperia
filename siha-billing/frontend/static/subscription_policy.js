// System / Subscription settings. All service-provided labels are text nodes.
window.SubscriptionPolicy=(()=>{
  const el=id=>document.getElementById('sp-'+id);
  const form=el('form');
  let saved,dirty=false,confirmed=false,busy=false,timer;
  const msg=(t,bad=false)=>{
    el('message').textContent=t;
    el('message').className=bad?'sp-alert':'sp-success';
  };
  const make=(tag,label)=>Object.assign(document.createElement(tag),{textContent:label});
  const btn=(label,fn)=>Object.assign(make('button',label),{type:'button',onclick:fn});
  function field(box,key,title,type,help,value,options={}){
    const tag=Array.isArray(type)?'select':type==='textarea'?'textarea':'input';
    const input=Object.assign(document.createElement(tag),{name:key,...options});
    if(tag==='select')for(const [v,t] of type)input.add(new Option(t,v));
    if(tag==='input')input.type=type;
    if(type==='checkbox')input.checked=!!value;
    else input.value=value??'';
    box.append(AdminHelp.field(title,input,help));
    return input;
  }
  async function ask(title,text){
    const d=el('confirm');
    el('question').textContent=title;
    el('explain').textContent=text;
    d.returnValue='';
    return new Promise(resolve=>{
      d.onclose=()=>resolve(d.returnValue==='yes');
      d.showModal();
    });
  }
  async function api(route='',body){
    const r=await fetch('/admin/api/subscription-policy'+route,{cache:'no-store',signal:AbortSignal.timeout(24000),
      ...(body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{})});
    const result=await r.json();
    if(!r.ok||result.status!=='ok'){
      if(result.field==='lifeline_domains'){domainError(result.msg);applyState(saved)}
      throw Error(result.msg||'Проверка не удалась.');
    }
    return result;
  }
  function issue(token){
    if(/[\s\u0000-\u001f\u007f]/u.test(token))return 'Внутри значения недопустимы пробелы или управляющие символы.';
    if(token.startsWith('geosite:'))return /^geosite:[a-z0-9][a-z0-9_@-]*$/.test(token)?'':
      'Категория geosite должна начинаться с a–z или цифры. Далее допустимы a–z, цифры, дефис, _ и @.';
    const host=token.replace(/^(domain|full):/,'').replace(/\.$/,'');
    if(host.includes(':'))return 'Допустимы только домен, domain:, full: или geosite:. Порты не поддерживаются.';
    const invalid='Укажите публичный домен без маски, схемы, порта или пути.';
    if(!host||/[\\/%?#@]/.test(host))return invalid;
    try{
      const normalized=new URL('https://'+host).hostname;
      if(normalized.length>253||!/^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$/.test(normalized)
          ||/\.(local|internal|localhost|lan|home|arpa)$/.test(normalized))return invalid;
    }catch{return invalid}
    return '';
  }
  function domainError(text){
    el('domain-error').textContent=text;
    form.elements.lifeline_domains.setAttribute('aria-invalid',String(!!text));
  }
  function checkList(){
    const lines=form.elements.lifeline_domains.value.split('\n');
    // Independent of validation and dirty state, including on initial render.
    const hasSubstring=lines.some(line=>line.split(',').some(value=>{
      const token=value.trim().toLowerCase();
      return token && !token.includes(':') && !issue(token);
    }));
    el('domain-warning').hidden=!hasSubstring;
    let count=0;
    for(const [index,line] of lines.entries()){
      for(const [pos,value] of line.split(',').entries()){
        const token=value.trim();
        if(!token)continue;
        const reason=++count>128?'Допустимо не более 128 элементов.':issue(token.toLowerCase());
        if(reason){
          const sample=token.length>80?token.slice(0,77)+'…':token;
          domainError('Строка '+(index+1)+', элемент '+(pos+1)+' «'+sample+'» — '+reason);
          return false;
        }
      }
    }
    domainError('');
    return true;
  }
  function applyState(d){
    const reason=el('domain-error').textContent?'Исправьте список доменов.':
      dirty?'Сначала нажмите «Сохранить настройки».':
      !d||!targets(d).length?'Нет активных нод с выделенным входом Lifeline.':'';
    el('apply').disabled=!!reason;
    el('apply-reason').textContent=reason;
  }
  const mark=e=>{
    dirty=true;
    if(!e||e.target===form.elements.lifeline_domains)checkList();
    applyState(saved);
  };
  form.addEventListener('input',mark);
  form.addEventListener('change',mark);
  const when=t=>t?ImperiaTime.format(t):'ожидается проверка';
  function row(box){
    const r=make('section','');
    r.className='sp-grid sp-row';
    box.append(r);
    return r;
  }
  function source(s={}){
    const r=row(el('sources'));
    field(r,'name','База', [['geosite.dat','geosite · домены'],['geoip.dat','geoip · адреса']],
      'Для каждого файла можно добавить несколько источников.',s.name||'geosite.dat');
    field(r,'priority','Приоритет','number','Сначала проверяется наименьшее число. 0 — первый приоритет.',s.priority??10,{min:0,max:9999,required:true});
    field(r,'url','Файл или каталог релиза','url','Публичная ссылка HTTPS без токена и параметров. В конце каталога добавьте / или {file}.',s.url,{required:true,maxLength:512,placeholder:'https://example.org/release/{file}'});
    field(r,'sha256','Ожидаемый SHA-256','text','64 шестнадцатеричные цифры из доверенного источника. При несовпадении мастер сохранит предыдущую копию.',s.sha256,{required:true,pattern:'[a-fA-F0-9]{64}',maxLength:64});
    field(r,'enabled','Использовать источник','checkbox','Выключенный источник пропускается. Последний проверенный файл останется на сервере.',s.enabled??true);
    r.append(btn('Убрать источник',()=>{r.remove();mark()}));
    r.append(make('small',s.error?'Ошибка источника · '+s.error:when(s.checked_at)));
  }
  function rule(s={}){
    const r=row(el('rules'));
    field(r,'target','Проверять',[['domain','Домен'],['ip','IP или подсеть']],'Укажите тип назначения для правила.',s.target||'domain');
    field(r,'value','Условие','text','Имя домена, IP, CIDR или группа geosite: / geoip:. Пустое условие недопустимо.',s.value,{required:true,maxLength:255});
    field(r,'kind','Действие',[['direct','Напрямую'],['vpn','Через VPN'],['proxy','Через прокси VPN'],['block','Блокировать']],'Как обрабатывать совпавшие соединения. Другие назначения не затрагиваются.',s.kind||'direct');
    field(r,'note','Заметка','text','Необязательное пояснение для администратора. Клиенту не передаётся.',s.note,{maxLength:255});
    field(r,'is_active','Применять правило','checkbox','Если снять отметку, правило останется в списке, но не попадёт в конфигурацию.',s.is_active??true);
    const actions=make('div','');
    actions.append(btn('Выше',()=>{if(r.previousElementSibling){r.parentElement.insertBefore(r,r.previousElementSibling);mark()}}),
      btn('Убрать',()=>{r.remove();mark()}));
    r.append(actions);
  }
  function readRows(id){
    return [...el(id).children].map(r=>Object.fromEntries([...r.querySelectorAll('[name]')].map(i=>[i.name,
      i.type==='checkbox'?i.checked:i.type==='number'?Number(i.value):i.name==='sha256'?i.value.trim().toLowerCase():i.value.trim()])));
  }
  const targets=d=>d.nodes.filter(n=>n.is_active&&n.inbound_id&&n.error!=='missing');
  function report(d){
    const codes={missing:'нет выделенного входа',inactive:'выключена',pending:'ожидает сверки',
      rules_mismatch:'список не применён',route_mismatch:'маршрут не подтверждён',unsafe_inbound:'небезопасный вход'};
    const outcome={pending:'применяется',ok:'применено',failed:'ошибка применения'};
    el('nodes').replaceChildren(...d.nodes.map(n=>{
      const text=n.ready?'Готов':codes[n.error]||('Нет подтверждения · '+(n.error||'проверка устарела'));
      const r=make('p','#'+n.id+' '+n.name+' · '+text+' · '+when(n.checked_at)+
        (n.result&&n.revision===d.policy_revision?' · '+outcome[n.result]:''));
      r.className=n.ready?'sp-success':'sp-alert';
      return r;
    }));
    el('geo-health').replaceChildren(make('p',!d.geo_worker.healthy?'Нет сигнала загрузчика':
       d.geo_worker.error?'Не обновлено · '+d.geo_worker.error:'Загрузчик работает'),
       ...d.geo.map(g=>make('p',g.name+' · '+when(g.updated_at))),
       ...d.sources.filter(s=>s.error).map(s=>make('p',s.name+' · '+s.priority+' · '+s.error)));
    el('beta').hidden=!d.links_beta;
    applyState(d);
  }
  function render(d){
    saved=d;confirmed=false;dirty=false;
    for(const id of ['life','geo','links','profile','rules','sources','domains','suggestions'])el(id).replaceChildren();
    const profile=el('profile'),config=d.profile;
    const quota=field(profile,'slot_month_gb','Глобальный лимит на подписку, ГБ в месяц','number',
      'Суммарно для всех устройств одной подписки. 1024 ГБ = 1 ТБ. Сброс первого числа в 00:00 UTC. У тарифа и варианта устройств может быть свой лимит. При 0 общий лимит отключён.',
      config.slot_month_gb,{min:0,max:10000000,step:1,required:true});
    const hint=make('small','');
    hint.setAttribute('aria-live','polite');
    quota.parentElement.append(hint);
    const explain=()=>{
      const gb=quota.valueAsNumber;
      const label=!quota.validity.valid?'Введите целое число от 0 до 10 000 000 ГБ':
        gb===0?'Безлимит':gb%1024===0?(gb/1024)+' ТБ':gb.toLocaleString('ru-RU')+' ГБ';
      hint.textContent=label+' · 0 отключает лимит. Действует сразу для подписок без собственной квоты тарифа или тира.';
    };
    quota.addEventListener('input',explain);explain();
    for(const [key,name,title,help] of [
      ['web','Сайт','Адрес сайта','Публичная HTTPS-ссылка на сайт или личный кабинет.'],
      ['telegram','Telegram бот / канал','Ссылка на Telegram','Публичная ссылка https://t.me/… на бота или канал.'],
      ['support','Поддержка','Адрес поддержки','Публичная HTTPS-ссылка на чат или раздел помощи.'],
      ['announce','Показывать объявление','Текст объявления','Сообщение клиентам в заголовке announce, до 500 символов.']
    ]){
      const box=make('div',''),enabled='profile_'+key+'_enabled',value='profile_'+key+(key==='announce'?'':'_url');
      profile.append(box);
      const toggle=field(box,enabled,name,'checkbox',help+' При отключении заголовок отсутствует.',config[enabled]);
      const input=field(box,value,title,key==='announce'?'textarea':'url',help+' При включении заполните поле. Выключение сохраняет значение.',config[value],{maxLength:key==='announce'?500:1000});
      const sync=()=>{input.disabled=!toggle.checked;input.required=toggle.checked;};
      toggle.addEventListener('change',sync);sync();
    }
    const layout=make('div','');
    layout.className='sp-link-layout';
    const guide=make('p','В каждом приложении можно назначить ссылку или отключить кнопку. Выключенные выше ссылки не передаются. В v2RayTun ссылка открывается по нажатию на объявление. Если текста нет, покажем название ссылки.');
    guide.className='sp-note';layout.append(make('strong','Кнопки в приложениях'),guide);
    const columns=make('div','');columns.className='sp-grid';layout.append(columns);
    for(const app of d.link_clients){
      const card=make('div','');card.className='sp-link-app';columns.append(card);
      card.append(make('strong',app.title));
      app.slots.forEach(({label,header},i)=>{
        field(card,'link_'+app.id+'_'+i,label,[['off','Выключено'],...Object.entries(d.link_labels)],
          'Кнопка «'+label+'» в '+app.title+' ('+header+'). При выборе «Выключено» эта ссылка не отправляется.',
          config.profile_links[app.id][i]);
      });
    }
    profile.append(layout);
    const mode=field(el('life'),'lifeline_mode','Режим доступа',[['disabled','Выключен'],['days','На несколько дней'],['unlimited','Бессрочно']],
      'После окончания срока — только разрешённые направления. При выключении технические клиенты отзываются.',d.lifeline_mode);
    const days=field(el('life'),'lifeline_days','Срок, дней','number','Каждый день — ровно 24 часа от окончания подписки. 0 недопустим. В других режимах срок не применяется.',d.lifeline_days,{min:1,max:3650,required:true});
    mode.onchange=()=>days.disabled=mode.value!=='days';mode.onchange();
    const list=field(el('domains'),'lifeline_domains','Разрешённые домены','textarea','Разделяйте значения запятыми или переносами строк. lava.top — подстрока в любом домене, включая чужие. domain:lava.top — домен и поддомены. full:lava.top — точное совпадение. geosite:telegram — категория GeoSite. Пустое поле отключает доменные правила. Правила IP действуют отдельно.',d.lifeline_domains.join('\n'),{rows:4});
    list.setAttribute('aria-describedby',list.getAttribute('aria-describedby')+' sp-domain-error sp-domain-warning');
    checkList();
    for(const name of new Set(['geosite:telegram',...d.suggestions.map(host=>'full:'+host.toLowerCase())]))el('suggestions').append(btn('+ '+name,()=>{
      const values=list.value.split(/[\n,]/).map(s=>s.trim().toLowerCase());
      if(!values.includes(name)){
        list.value=(list.value.trim()?list.value.trim()+'\n':'')+name;
        mark();
      }
    }));
    const beta=field(el('links'),'links_beta','Шифрованные ссылки','checkbox','Бета-тест HAPP, INCY и v2raytun. При выключении выдаются обычные ссылки и QR, без запросов к HAPP.',d.links_beta);
    el('beta').hidden=!d.links_beta;
    beta.onchange=async()=>{
      if(beta.checked&&!saved.links_beta){
        confirmed=await ask('Включить шифрованные ссылки?','Бета-тест. Возможны сбои импорта. Для HAPP ссылка подписки передаётся внешнему сервису. Изменение вступит в силу после сохранения.');
        beta.checked=confirmed;
      }else confirmed=false;
    };
    const decoy=field(el('links'),'decoy','Адрес заглушки VLESS','password','Это служебный сервер-уведомление в приложении, когда истёк срок подписки или достигнут лимит. Укажите публичный VLESS без рабочих ключей или оставьте поле пустым, чтобы сохранить текущий адрес.',null,{autocomplete:'new-password',placeholder:d.has_decoy?'Задано · введите для замены':'Встроенная заглушка'});
    const reset=btn('Сбросить к стандартной',()=>{
      decoy.value='';decoy.dataset.reset='yes';decoy.placeholder='Стандартная · сохраните изменения';
      reset.hidden=true;mark();
    });
    reset.hidden=!d.has_decoy;
    decoy.oninput=()=>{reset.hidden=!(decoy.value.trim()||d.has_decoy&&decoy.dataset.reset!=='yes');};
    el('links').append(reset);
    field(el('geo'),'geo_mode','Раздача Geo',[['server','Со своего сервера'],['direct','Прямое скачивание клиентами']],
      'Мастер проверяет файл через прокси и кэширует его. В прямом режиме клиент получает ссылку первого включённого источника и скачивает файл сам.',d.geo_mode);
    d.sources.forEach(source);d.rules.forEach(rule);report(d);form.hidden=false;
  }
  async function action(fn){
    if(busy)return;
    busy=true;
    try{await fn()}catch(e){msg(e.message||'Нет ответа от сервера',true)}
    finally{busy=false}
  }
  async function open(force=false){
    clearTimeout(timer);
    await action(async()=>{
      const {data}=await api();
      if(force||!dirty)render(data);else report(data);
      if(force)msg('Загружены сохранённые значения.');
    });
  }
  function poll(left=30){
    clearTimeout(timer);
    if(left>0)timer=setTimeout(async()=>{
      if(document.getElementById('view-sub-settings')?.classList.contains('hidden'))return;
      try{
        const {data}=await api();
        report(data);
        if(data.nodes.some(n=>n.result==='pending')||left>26){
          if(left<=1)msg('Применение продолжается. Обновите результаты позже.',true);
          else poll(left-1);
        }
        else if(data.nodes.some(n=>n.result==='failed'))msg('Не все ноды подтвердили применение.',true);
        else msg('Статус обновлён. Проверьте время последней сверки нод и Geo.');
      }catch(e){msg(e.message,true)}
    },3000);
  }
  form.onsubmit=e=>{
    e.preventDefault();
    if(!checkList()){applyState(saved);form.elements.lifeline_domains.focus();return}
    action(async()=>{
      const f=form.elements;
      const profile={slot_month_gb:Number(f.slot_month_gb.value)};
      for(const key of Object.keys(saved.profile)){
        if(key==='profile_links'){
          profile.profile_links=Object.fromEntries(saved.link_clients.map(app=>[app.id,
            app.slots.map((_,i)=>f['link_'+app.id+'_'+i].value)]));
        }else if(key.startsWith('profile_'))profile[key]=key.endsWith('_enabled')?f[key].checked:f[key].value.trim();
      }
      const body={profile,policy_revision:saved.policy_revision,links_beta:f.links_beta.checked,confirm_beta:confirmed,
        lifeline_mode:f.lifeline_mode.value,lifeline_days:Number(f.lifeline_days.value),
        lifeline_domains:f.lifeline_domains.value,
        sub_decoy:f.decoy.value.trim()||(f.decoy.dataset.reset==='yes'?'':null),geo_mode:f.geo_mode.value,
        sources:readRows('sources'),rules:readRows('rules')};
      await api('/save',body);
      render((await api()).data);
      msg('Сохранено. Для изменения списка на нодах подтвердите применение отдельно.');
    });
  };
  el('rule').onclick=()=>{rule();mark()};
  el('add').onclick=()=>{source();mark()};
  el('reload').onclick=()=>open(true);
  el('check').onclick=()=>action(async()=>{
    await api('/refresh',{});msg('Запрошена проверка сохранённых настроек.');poll();
  });
  el('apply').onclick=()=>action(async()=>{
    const data=(await api()).data;
    if(dirty||saved.policy_revision!==data.policy_revision)throw Error('Сначала сохраните изменения либо перечитайте настройки.');
    const nodes=targets(data);
    if(!nodes.length)throw Error('Нет подходящих входов.');
    if(!await ask('Применить список на нодах?',nodes.map(n=>'#'+n.id+' '+n.name).join(', ')+
       '\nДомены — '+(data.lifeline_domains.join(', ')||'пусто')+
       '\nМожет потребоваться перезапуск панели. Изменятся только правила входа Lifeline.'))return;
    await api('/apply',{revision:data.policy_revision,ids:nodes.map(n=>n.id),confirm:true});
    msg('Применение запущено. Статус появится в списке нод.');poll();
  });
  return {open};
})();
