// One owner per section. The server validates previews and publishes exactly one revision.
window.ProjectSettings = (() => {
  'use strict';
  const sections = {project:'Настройка проекта', apps:'Приложения', howto:'Инструкции',
                    landing:'Блоки и оформление', payments:'Способы оплаты'};
  const registry = new Map();
  const names = {
    brand_name:['Название проекта','В шапке, письмах, боте и профилях. Обязательное поле, до 64 символов.'],
    description:['Описание','Краткое описание сайта и страницы поиска. Пустое поле оставляет описание пустым.'],
    profile_title:['Заголовок активной подписки','Имя профиля в приложении. Очистите, чтобы не передавать имя.'],
    profile_title_stopped:['Заголовок остановленной подписки','Название профиля при ограничении доступа. Пусто — без заголовка.'],
    profile_title_lifeline:['Заголовок Lifeline','Название профиля с ограниченным доступом. Пусто — без заголовка.'],
    server_description:['Описание сервера в JSON','Подпись в приложении клиента. Пусто — без текста. На маршруты не влияет.'],
    bot_username:['Имя основного бота','Без @. Используется для входа, объединения и ссылок из кабинета. Без имени эти ссылки недоступны.'],
    support_bot_username:['Имя бота поддержки','Без @. Укажите для связи с поддержкой в Telegram. Пусто — без ссылки на бота.'],
    channel_url:['Канал проекта','Ссылка HTTPS в меню бота и на сайте. Пусто — канал скрыт.'],
    support_url:['Ссылка на поддержку','Адрес HTTPS для кнопок помощи в приложении, кабинете и боте. Пусто — без кнопки.'],
    support_email:['Почта поддержки','Адрес для связи в документах, письмах и кабинете. Пусто — адрес не показывается.'],
    cabinet_url:['Основной адрес кабинета','HTTPS-адрес без пути. Основа ссылок кабинета, подписок и приглашений. Без него готовность к запуску не подтверждается.'],
    fallback_cabinet_url:['Резервная ссылка на кабинет','Используется в сообщениях бота при недоступности основной ссылки. Пусто — резерв выключен.'],
    appaz_publish_base_url:['Базовый адрес раздачи','Адрес HTTPS с путём /appaz-deploy без токена. Пусто — публикация без отдельного адреса недоступна. Проверка обновлений агента зависит от хоста мастера.']
  };
  const labels = {hero:'Первый экран',stats:'Показатели',steps:'Как подключиться',locations:'Локации',
    ru_services:'Сервисы',features:'Преимущества',apps:'Приложения из реестра',pricing:'Тарифы из биллинга',faq:'Вопросы и ответы',footer:'Подвал'};
  const node=(tag,text='',cls='')=>{
    const el=document.createElement(tag); if(cls)el.className=cls; el.textContent=text; return el;
  };
  const note=text=>node('p',text,'pe-note');
  const btn=(label,fn,cls='')=>{
    const b=node('button',label,'pe-button '+cls); b.type='button'; b.onclick=fn; return b;
  };
  function jump(key) {
    if(['apps','howto'].includes(key)){ switchTab('bot'); switchBot(key); }
    else switchTab(key);
    document.getElementById('project-'+key).scrollIntoView({block:'start'});
  }
  function fileLinks(){
    const box=document.getElementById('project-files');
    box.replaceChildren(note('Управляются в связанных разделах. Редактирование через файл выключено.'));
    for(const [key,file] of Object.entries({apps:'apps',howto:'howto',payments:'payment_methods',landing:'landing'})){
      box.append(btn(file+'.json → '+sections[key],()=>jump(key)));
    }
  }
  async function api(key,body){
    const res=await fetch('/admin/api/project/'+key,{cache:'no-store',signal:AbortSignal.timeout(key==='turnstile'?38000:16000),
      ...(body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{})});
    const result=await res.json();
    if(!res.ok||result.status!=='ok')throw Error(result.msg||'Не удалось подтвердить операцию.');
    return result;
  }
  function field(parent,obj,key,title,help,type='text',opts={}) {
    const input=node(type==='area'?'textarea':type==='select'?'select':'input');
    const check=type==='checkbox';
    if(input.tagName==='INPUT') input.type=type;
    input.dataset.key=key;
    if(type==='select'){
      for(const [id,label] of Object.entries(opts.options||{}))input.add(new Option(label,id));
      if(obj[key]!=null && ![...input.options].some(o=>o.value===String(obj[key])))input.add(new Option('Недоступно · '+obj[key],obj[key]));
    }
    if(check) input.checked=!!obj[key];
    else if(type!=='file') input.value=opts.lines?(obj[key]||[]).join('\n'):(obj[key]??'');
    input.oninput=()=>{
      obj[key]=check?input.checked:opts.lines?input.value.split('\n').map(s=>s.trim()).filter(Boolean):
        type==='number'?Number(input.value):input.value;
      if(opts.change)opts.change(input);
    };
    if(type==='file')input.oninput=null;
    const box=AdminHelp.field(title,input,help);
    box.classList.add('pe-field');
    if(opts.hint)box.append(note(opts.hint));
    parent.append(box);
    return input;
  }
  const check=(parent,obj,key,title,help)=>field(parent,obj,key,title,help,'checkbox');
  const grid=parent=>parent.appendChild(node('div','','pe-grid'));
  const box=(parent,title,fold=false)=>{
    const card=node(fold?'details':'section','','pe-card');
    card.append(node(fold?'summary':'h3',title)); parent.append(card); return card;
  };
  const errorText=e=>e.name==='TimeoutError'?'Время ожидания истекло. Проверьте сохранённую версию.':e.message||'Ошибка соединения';
  function imagePicker(parent,data,key,title,refresh,report){
    const col=node('div');
    if(data[key]){const img=node('img');img.src=data[key];img.alt=title;col.append(img);}
    const input=field(col,data,key,title,'PNG, WebP или JPEG до 650 КБ. Если файл не выбран, используется встроенная эмблема.','file');
    input.accept='image/png,image/webp,image/jpeg';
    input.onchange=()=>{
      const file=input.files[0]; if(!file)return;
      if(file.size>650*1024 || !/^image\/(png|webp|jpeg)$/.test(file.type))return report('Выберите PNG, WebP или JPEG до 650 КБ.',true);
      const reader=new FileReader();
      reader.onload=()=>{data[key]=reader.result;refresh();};
      reader.onerror=()=>report('Не удалось прочитать изображение.',true);
      reader.readAsDataURL(file);
    };
    if(data[key])col.append(btn('Вернуть эмблему',()=>{data[key]='';refresh();}));
    parent.append(col);
  }
  function mailPenalties(parent){
    const area=node('section','','pe-penalties'),bar=node('div','','pe-actions'),rows=node('div'),paging=node('div','','pe-actions');
    const status=note('');status.setAttribute('role','status');
    let page=1,loading=false;
    const refresh=btn('Обновить',()=>load(page));
    bar.append(node('h4','Штрафы и блокировки почты'),refresh);
    area.append(bar,note('Здесь видны адреса с тремя и более кодами подряд без подтверждения. Сброс сохраняет базовую паузу и не меняет лимит IP.'),rows,paging,status);
    parent.append(area);
    const report=(msg,error=false)=>{status.className=error?'pe-error':'pe-ok';status.textContent=msg;};
    function entry(item){
      const row=node('div','','pe-mail-row'),info=node('div');
      const when=window.ImperiaTime?.format(item.until)||new Date(item.until).toLocaleString();
      const state=item.banned?'Отправка заблокирована':item.waiting?'Пауза до '+when:'Следующий запрос доступен';
      info.append(node('strong',item.email),note('Без подтверждения подряд · '+item.count),
        node('div',state,item.banned?'pe-error':'pe-missing'));
      const actions=node('div','','pe-actions');
      const clear=btn('Снять блокировку / сбросить штраф',()=>{
        const yes=btn('Сбросить',async()=>{
          if(loading)return;
          area.inert=true;loading=true;
          try{
            await api('mail-penalties',{action:'reset',email:item.email,revision:item.revision});
          }catch(e){report(errorText(e),true);return;}
          finally{loading=false;area.inert=false;}
          await load(page>1&&rows.childElementCount===1?page-1:page,'Штраф сброшен.');
        });
        actions.replaceChildren(note('Сбросить штраф для этого адреса?'),yes,btn('Отмена',()=>actions.replaceChildren(clear)));
        yes.focus();
      });
      actions.append(clear);row.append(info,actions);return row;
    }
    async function load(next,message=''){
      if(loading)return;
      loading=true;refresh.disabled=true;report('Загружаем…');
      try{
        const data=await api('mail-penalties?page='+next);
        if(!area.isConnected)return;
        page=data.page;
        rows.replaceChildren(...data.items.map(entry));paging.replaceChildren();
        if(!data.items.length)rows.append(note('Оштрафованных адресов нет.'));
        if(page>1)paging.append(btn('Назад',()=>load(page-1)));
        if(page>1||data.more)paging.append(note('Страница '+page));
        if(data.more)paging.append(btn('Далее',()=>load(page+1)));
        report(message);
      }catch(e){report(errorText(e),true);}
      finally{loading=false;refresh.disabled=false;}
    }
    load(1);
  }
  function challengeSettings(host,meta){
    const card=box(host,'Cloudflare Turnstile · Я человек');
    const render=(text='')=>{
      card.replaceChildren(node('h3','Cloudflare Turnstile · Я человек'));
      const info=meta.turnstile||{},form={enabled:!!info.enabled,sitekey:info.sitekey||'',secret:''};
      card.append(note((info.domain?info.domain+' · ':'')+(form.enabled?'Проверка включена':'Проверка выключена')+
        '. Защищает вход по паролю, регистрацию и отправку кодов. Эти настройки сохраняются отдельно.'));
      const state=node('p',text,'pe-ok');state.setAttribute('role','status');
      const fields=grid(card);
      field(fields,form,'sitekey','Site Key','Публичный ключ виджета для домена проекта. Заполнится автоматически при создании.');
      const secret=field(fields,form,'secret','Secret Key','Секретный ключ проверки. Хранится в systemd-creds. Оставьте пустым, чтобы сохранить прежний ключ.','password');
      secret.autocomplete='new-password';
      secret.placeholder=info.has_secret?'•••••••• · сохранён':'Введите ключ';
      check(card,form,'enabled','Включить Turnstile','Проверять запросы через Cloudflare перед входом и отправкой письма. Если выключено, действуют лимиты без виджета.');
      const execute=async action=>{
        if(card.inert)return;
        card.inert=true;state.className='pe-note';state.textContent='Проверяем настройки…';
        try{
          const reply=await api('turnstile',action==='create'?{action}:{action,...form});
          meta.turnstile=reply.turnstile;
          render(action==='create'?(reply.turnstile.reused?'Подключён существующий виджет проекта.':'Виджет создан. Защита включена.'):'Настройки Turnstile сохранены.');
        }catch(e){state.className='pe-error';state.textContent=errorText(e);}
        finally{secret.value='';form.secret='';card.inert=false;}
      };
      const actions=node('div','','pe-actions');
      if(!info.has_secret)actions.append(btn('Создать виджет Turnstile в Cloudflare',()=>execute('create')));
      actions.append(btn('Сохранить Turnstile',()=>execute('save')));
      card.append(actions,state);
      if(!info.has_secret)card.append(note('Сначала проверим виджеты по имени проекта и точному домену. Если своего нет, создадим отдельный. Чужие виджеты не меняются. Нужны права Turnstile → Read/Edit. Подключение включит защиту.'));
    };
    render();
  }
  function project(ctx){
    const {host,data:d,meta,draw,report}=ctx;
    const groups=[
      ['Бренд',['brand_name','description','profile_title','profile_title_stopped','profile_title_lifeline','server_description']],
      ['Боты',['bot_username','support_bot_username']],
      ['Контакты',['channel_url','support_url','support_email']],
      ['Ссылки',['cabinet_url','fallback_cabinet_url']],
      ['Публикации',['appaz_publish_base_url']]
    ];
    const ready=node('section','','pe-card'), links=node('div'),warning=node('div','','pe-warning');
    function update(){
      const name=d.bot_username.replace(/^@/,'');
      links.replaceChildren(note('Основной бот · '+(name?'https://t.me/'+name:'не задан')),
        note('Приглашение · '+(d.cabinet_url?d.cabinet_url.replace(/\/$/,'')+'/?ref={user_short}':'нет адреса кабинета')));
      warning.hidden=d.appaz_publish_base_url===ctx.saved.appaz_publish_base_url;
      const lines=[['Название и адрес кабинета',d.brand_name.trim()&&d.cabinet_url.trim()],
        ['Есть контакт поддержки',d.support_email||d.support_url],['Приложения в реестре',meta.apps],
        ['Профиль почты',meta.enabled.some(k=>['smtp','resend','unisender'].includes(k))],
        ['Профиль основного бота',d.bot_username&&meta.enabled.includes('bot')],
        ['Платёжный профиль и метод',meta.methods>0],
        ['Адрес раздачи',d.appaz_publish_base_url]];
      ready.replaceChildren(node('h3','Готовность'),note('Проверка заполнения. Доставка и внешние подключения не проверяются.'));
      for(const [label,ok] of lines)ready.append(node('p',(ok?'✓ ':'○ ')+label,ok?'pe-ok':'pe-missing'));
    }
    for(const [title,keys] of groups){
      const section=box(host,title), g=grid(section);
      for(const k of keys){
        const [title,help]=names[k];
        field(g,d,k,title,help,k==='description'?'area':'text',{change:update,
          hint:(meta.sources[k]||'По умолчанию')+' · '+help.split('. ')[0]});
      }
      if(title==='Бренд'){
        imagePicker(g,d,'logo','Логотип сайта и админки',draw,report);
        imagePicker(g,d,'favicon','Значок вкладки браузера',draw,report);
      }
      if(title==='Ссылки')section.append(links);
      if(title==='Публикации'){
        section.append(note('Токенов без собственного адреса · '+meta.affected));
        warning.append(node('p','Готовые архивы не изменятся. При смене хоста обновление агента может потребовать повторной публикации.'),
          node('p','Раздач с глобальным адресом · '+meta.affected+'.'));
        ctx.confirm=check(warning,{confirm:false},'confirm','Подтверждаю смену адреса','Обязательно для изменения базы. Сами токены и состояние нод не меняются.');
        section.append(warning);
        g.querySelector('input').addEventListener('input',()=>{ctx.confirm.checked=false;});
      }
    }
    const policy=d.auth_policy??=structuredClone(meta.auth_defaults);
    const security=box(host,'Авторизация и безопасность');
    security.append(note('Требования действуют при регистрации и смене пароля. По уже установленному паролю можно войти как прежде.'));
    const rules=grid(security);
    field(rules,policy,'min_length','Минимальная длина пароля','От 1 до 72 символов. По умолчанию 8. Пробелы запрещены при любой длине.','number');
    check(rules,policy,'latin','Только английские буквы и цифры','Ограничивает алфавит английскими буквами и цифрами. Если нужен спецсимвол, разрешены и знаки английской клавиатуры. При выключении можно использовать другие языки.');
    check(rules,policy,'numeric_only','Разрешить пароль только из цифр','Исключение из правил состава. Если включено, достаточно цифр и минимальной длины. Клиент увидит предупреждение. Если выключено, пароль только из цифр запрещён.');
    for(const [key,title,what] of [['upper','Заглавная буква','заглавную букву'],['lower','Строчная буква','строчную букву'],
        ['digit','Цифра','цифру'],['special','Спецсимвол','спецсимвол, например ! или #']])
      check(rules,policy,key,title,'Пароль должен содержать хотя бы один такой знак — '+what+'. Если выключено, требование снимается.');
    security.append(node('h3','Защита от спама кодами'),note('Код действует 6 минут. Неподтверждённые письма увеличивают паузу для IP до 3, 10 и 30 минут, затем до 2, 12 и 24 часов. Подтверждение последнего кода снимает штраф.'));
    const limits=grid(security);
    field(limits,policy,'email_pause','Пауза для почтового ящика, сек','Минимум 300 секунд (5 минут), максимум 86 400. Смена IP, псевдонимы через + и точки Gmail не снимают ограничение.','number');
    field(limits,policy,'ip_pause','Базовая пауза для IP, сек','От 60 до 86 400 секунд. Смена почты не снимает ограничение. Повторный клик во время паузы её не продлевает.','number');
    security.append(note('Для одного ящика первые 3 письма идут с базовой паузой. Затем пауза растёт до 10 минут, 30 минут, 1, 5, 10 и 24 часов. Если последний код не подтверждён, дальнейшие письма блокируются до ручного сброса.'));
    mailPenalties(security);
    const list=box(host,'Домены электронной почты');
    list.append(note('Правила действуют также для поддоменов. Дополнительно работает встроенная проверка временной почты. Исключения можно добавить в разрешённые домены.'));
    const twins=grid(list);
    const denied=field(twins,policy,'denied','Запрещённые домены','Без @, через запятую или с новой строки. Пусто — только расширенная проверка. Удалённые начальные домены не вернутся при обновлении.','area',{lines:true});
    field(twins,policy,'allowed','Разрешённые домены','Исключения из расширенного запрета. Более точное правило важнее. Уберите домен из списка запрещённых перед добавлением. Пусто — без исключений.','area',{lines:true});
    const rows=node('div','','pe-denied'),count=note('');
    function show(){
      const domains=Array.from(new Set(denied.value.split(/[,\n]/).map(s=>s.trim().toLowerCase()).filter(Boolean)));
      count.textContent='В списке запрета · '+domains.length;
      rows.replaceChildren();
      for(const name of domains){
        const row=node('div','','pe-domain');
        const remove=btn('×',()=>{
          denied.value=domains.filter(d=>d!==name).join('\n');
          denied.dispatchEvent(new Event('input'));
        });
        remove.setAttribute('aria-label','Удалить '+name);
        row.append(node('span',name),remove);rows.append(row);
      }
    }
    denied.addEventListener('input',show);list.append(count,rows);show();
    challengeSettings(host,meta);
    host.append(ready);update();
  }
  function collection(ctx,parent,rows,make,render,add='Добавить',onRemove=null){
    rows.forEach((row,i)=>{
      const part=node('div','','pe-row');
      const tools=node('div','','pe-actions');
      tools.append(node('strong','№ '+(i+1)));
      for(const [offset,label] of [[-1,'↑'],[1,'↓']]){
        if(rows[i+offset])tools.append(btn(label,()=>{[rows[i],rows[i+offset]]=[rows[i+offset],rows[i]];ctx.draw();}));
      }
      tools.append(btn('Убрать',()=>{if(onRemove)onRemove(row);rows.splice(i,1);ctx.draw();},'pe-delete'));
      part.append(tools);parent.append(part);render(part,row,i);
    });
    parent.append(btn('+ '+add,()=>{rows.push(make());ctx.draw();}));
  }
  const optionMap=arr=>Object.fromEntries(arr.map(s=>[s,s]));
  function assetField(ctx,parent,obj,key,label,kind){
    const link=field(parent,obj,key,label,'Локальный путь из загрузки. Оставьте пустым для показа без своего изображения.');
    const input=field(parent,{},'upload','Загрузить файл','Выбор заполнит локальный путь. Без файла останется текущая ссылка.','file');
    input.accept='image/png,image/webp,image/jpeg'+(kind==='bot'?',video/mp4':'');
    input.onchange=async()=>{
      const file=input.files[0];if(!file)return;
      try{
        if(file.size>2400000)throw Error('Файл слишком большой.');
        const bytes=await file.arrayBuffer();let bin='';
        for(let i=0;i<bytes.byteLength;i+=8192)bin+=String.fromCharCode(...new Uint8Array(bytes.slice(i,i+8192)));
        const res=await fetch('/admin/api/landing/upload',{method:'POST',signal:AbortSignal.timeout(20000),
          headers:{'Content-Type':'application/json'},body:JSON.stringify({kind,mime:file.type,data_base64:btoa(bin)})});
        const result=await res.json(); if(result.status!=='ok')throw Error(result.msg);
        link.value=obj[key]=result.url;
      }catch(e){ctx.report(errorText(e),true);}
    };
  }
  function apps(ctx){
    const {host,data:d}=ctx;
    const section=box(host,'Карточки приложений');
    section.append(note('Одна карточка для сайта, кабинета, Mini App и бота. Порядок задаётся стрелками.'));
    ctx.rows??=(d.order||Object.keys(d.apps)).map(id=>[id,d.apps[id]]).map(([id,a])=>({...a,id,
      stores:Object.entries(a.store).map(([name,url])=>({name,url})),
      platforms:Object.entries(d.os_layout).flatMap(([name,items])=>items.filter(v=>v.app===id).map(v=>({name,badge:v.badge}))) }));
    collection(ctx,section,ctx.rows,()=>({id:'',title:'',encoder:'plain',link_slots:1,stores:[],platforms:[{name:'Android',badge:''}]}),(part,a)=>{
      const g=grid(part);
      field(g,a,'title','Название приложения','Имя в списке клиентов. Обязательно.');
      field(g,a,'id','Код приложения','Уникальные латинские буквы, цифры, дефис или подчёркивание. Связан с наборами инструкций.');
      field(g,a,'encoder','Импорт','Обычная ссылка не использует шифрование. Другие форматы зависят от переключателя бета-теста.','select',
        {options:{plain:'Обычная ссылка',incy:'INCY',happ:'HAPP',v2raytun:'v2RayTun'}});
      field(g,a,'link_slots','Ссылок в профиле','От 1 до 3 в зависимости от поддержки клиентом. Ноль недопустим.','number');
      assetField(ctx,g,a,'logo','Значок приложения','landing');
      part.append(node('h4','Платформы'));
      collection(ctx,part,a.platforms,()=>({name:'',badge:''}),(p,o)=>{
        const row=grid(p);
        field(row,o,'name','Операционная система','Например iOS, Android или Windows. Нужна хотя бы одна платформа.');
        field(row,o,'badge','Отметка','Короткая подпись, например «Рекомендуем». Пусто — без отметки.');
      },'Платформа');
      part.append(node('h4','Ссылки на установку'));
      collection(ctx,part,a.stores,()=>({name:'',url:''}),(p,o)=>{
        const row=grid(p);
        field(row,o,'name','Платформа или магазин','Имя платформы или магазина, например Android, iOS или APK. Не повторяйте имя.');
        field(row,o,'url','Ссылка на скачивание','Укажите HTTPS-адрес. Пустая ссылка скрывает кнопку.');
      },'Магазин');
    },'Приложение');
    ctx.collect=()=>{
      const apps=Object.create(null),os_layout=Object.create(null);
      for(const row of ctx.rows){
        const {id,platforms,stores,...app}=row;
        if(!id||apps[id]||!platforms.length)throw Error('Для каждого приложения укажите уникальный код и платформу.');
        const store=Object.create(null);
        for(const s of stores){
          if(!s.name||s.name in store)throw Error('Проверьте названия магазинов.');
          store[s.name]=s.url;
        }
        apps[id]={...app,store};
        for(const p of platforms)(os_layout[p.name]??=[]).push({app:id,badge:p.badge||''});
      }
      return {apps,os_layout,order:ctx.rows.map(a=>a.id)};
    };
  }
  function howto(ctx){
    const {host,data:d,meta}=ctx;
    const first=box(host,'Устройства в инструкции');
    first.append(note('Если список пуст, кнопки берутся из реестра приложений.'));
    collection(ctx,first,d.devices,()=>({os:meta.platforms[0]||'',title:'',key:'',stores:[]}),(p,o)=>{
      const g=grid(p);
      field(g,o,'os','Платформа','Обязательно. Варианты берутся из раздела «Приложения».','select',{options:optionMap(meta.platforms)});
      field(g,o,'title','Подпись кнопки','Если пусто, используется название платформы.');
      field(g,o,'key','Код набора','Если пусто, используется код платформы. Для двух кнопок одной ОС нужны разные коды.');
      field(g,o,'stores','Магазины по одному в строке','Оставьте пустым, чтобы показывать все доступные магазины.','area',{lines:true});
    },'Устройство');
    const sec=box(host,'Пошаговые инструкции');
    const platforms=[...new Set([...meta.platforms,...d.devices.map(v=>v.key||v.os)])];
    const keys={'*':'Все устройства',...optionMap([...platforms,...meta.apps,...platforms.flatMap(o=>meta.apps.map(a=>o+'/'+a))])};
    ctx.rows??=Object.entries(d.sets).map(([key,cards])=>({key,cards}));
    collection(ctx,sec,ctx.rows,()=>({key:'*',cards:[]}),(p,item)=>{
      field(p,item,'key','Показывать для','Выберите платформу, приложение или их сочетание. Общий набор используется по умолчанию.','select',{options:keys});
      collection(ctx,p,item.cards,()=>({text:'',text_key:'',media:'',id:'',blocks:[],buttons:[]}),(c,o)=>{
        const g=grid(c);
        field(g,o,'id','Код шага','Пусто — присвоить код по порядку карточек.');
        field(g,o,'text_key','Шаблон из сообщений','Пусто — использовать собственный текст шага.','select',
          {options:{'':'Свой текст',...optionMap(meta.messages)}});
        field(g,o,'text','Текст шага','Инструкция для пользователя. Пустое поле допускается при наличии шаблона или кнопок.','area');
        assetField(ctx,g,o,'media','Картинка или видео','bot');
        for(const [k,l] of Object.entries(meta.blocks)){
          const on=check(g,{enabled:o.blocks.includes(k)},'enabled',typeof l==='string'?l:k,'Включите, чтобы добавить этот блок кнопок в шаг.');
          on.oninput=()=>{o.blocks=on.checked?[...o.blocks,k]:o.blocks.filter(b=>b!==k);};
        }
        collection(ctx,c,o.buttons,()=>({text:'',url:''}),(part,b)=>{
          const row=grid(part);
          field(row,b,'text','Название кнопки','Короткий текст действия. Для своей кнопки обязателен.');
          field(row,b,'url','Адрес кнопки','HTTPS-адрес страницы инструкции. Пустое поле недопустимо.');
        },'Ссылка');
      },'Шаг');
    },'Набор');
    ctx.collect=()=>{
      if(new Set(ctx.rows.map(o=>o.key)).size!==ctx.rows.length)throw Error('Для одной платформы или приложения нужен один набор.');
      return {devices:d.devices, sets:Object.fromEntries(ctx.rows.map(o=>[o.key,o.cards]))};
    };
  }
  function payments(ctx){
    const {data,meta,host}=ctx;
    const sec=box(host,'Шлюзы и каналы');
    sec.append(note('Подключение и ключи провайдеров — в «Система → Интеграции / Сервисы». Каналы определяют доступность метода при оформлении.'));
    collection(ctx,sec,data.methods,()=>({title:'',id:'',provider:'platega',code:'2',enabled:false,site:true,bot:false,mini:false,icon:'',emoji:''}),(part,row)=>{
      const g=grid(part);
      row.mini??=row.bot??true;
      field(g,row,'id','Код способа','Уникальный код до 24 символов. Используются строчные латинские буквы, цифры, дефис и подчёркивание.');
      field(g,row,'title','Название','Надпись на кнопке оплаты. Пустое значение недопустимо.');
      field(g,row,'provider','Платёжная система','Выберите подключённый шлюз. При смене проверьте способ оплаты.','select',
        {options:{platega:'Platega',lava:'Lava',stars:'Telegram Stars',test:'Тестовая оплата'},change:()=>{
          row.code=meta.codes[row.provider][0][0];
          if(row.provider==='test'){
            Object.assign(row,{enabled:false,site:false,bot:false,mini:false,
              title:'Тестовая оплата',telegram_ids:[],account_ids:[]});
            if(!row.id)row.id='test';
          }else{
            delete row.telegram_ids;delete row.account_ids;
          }
          if(row.provider==='stars')Object.assign(row,{rate_mode:'auto',rub_per_star:'1.25',
            star_usdt:'0.013',markup_pct:'5',threshold_pct:'4'});
          else {
            for(const k of ['rub_per_star','rate_mode','star_usdt','markup_pct','threshold_pct'])delete row[k];
          }
          ctx.draw();
        }});
      if(row.provider==='stars'){
        const rates=meta.rates||{};
        const value=x=>Number(String(x).replace(',','.'));
        const display=x=>Number.isFinite(x)&&x>0?x.toLocaleString('ru-RU',{maximumFractionDigits:8}):'—';
        const result=note('');
        const update=()=>{
          const manual=row.rate_mode==='manual';
          const effective=manual?value(row.rub_per_star):rates.applied?
            value(row.star_usdt)*Number(rates.applied)/(1+value(row.markup_pct)/100):1.25;
          result.textContent='Рабочая цена звезды · '+display(effective)+' ₽'+
            (manual?' · вручную':rates.applied?' · с учётом наценки':' · стартовая до первой котировки');
        };
        row.rate_mode??='manual';row.threshold_pct??='4';row.star_usdt??='0.013';row.markup_pct??='5';
        field(g,row,'rate_mode','Расчёт цены Stars','При ручном режиме берётся итоговая цена звезды без дополнительной наценки. При автоматическом используется последняя принятая котировка Rapira.','select',
          {options:{auto:'Автоматически · Rapira',manual:'Вручную'},change:()=>ctx.draw()});
        field(g,row,'star_usdt','USDT за звезду','Расчётный эквивалент одной звезды. По умолчанию 0,013. Ноль недопустим.','text',{change:update});
        field(g,row,'markup_pct','Наценка на счёт, %','Увеличивает число звёзд к оплате. Ноль отключает наценку. Округление всегда вверх.','text',{change:update});
        field(g,row,'threshold_pct','Порог изменения, %','Курс применяется при отклонении строго больше порога от предыдущего принятого курса. При нуле учитывается каждое изменение.','text');
        if(row.rate_mode==='manual')field(g,row,'rub_per_star','Ручная цена звезды, ₽','Итоговая цена 1 Star, больше нуля. Котировки продолжают обновляться для справки.','text',{change:update});
        part.append(result);update();
      }
      if(row.provider==='test'){
        for(const [key,name,hint] of [
          ['telegram_ids','Разрешённые Telegram ID','Числовой ID Telegram, привязанного к аккаунту. Имя пользователя не подходит.'],
          ['account_ids','Разрешённые ID аккаунтов','Внутренний ID из раздела «Клиенты → Пользователи». Это отдельный список от Telegram ID.']
        ]){
          const edit={value:(row[key]||[]).join('\n')};
          const input=field(g,edit,'value',name,hint+' Введите ID через запятую или с новой строки. Достаточно совпадения в одном списке. Два пустых списка запрещают доступ всем.','area',
            {change:el=>{row[key]=el.value.split(/[,\r\n]/).map(s=>s.trim()).filter(Boolean);}});
          input.dataset.key=key;
          input.placeholder='По одному ID в строке или через запятую';
        }
        part.append(note('Тест выдаёт настоящую подписку и билеты без списания денег. Выручка и вознаграждения не начисляются. Если оба списка пусты, доступ закрыт для всех.'));
      }else field(g,row,'code','Метод у провайдера','Фактический способ оплаты, который будет передан провайдеру.','select',
        {options:Object.fromEntries(meta.codes[row.provider].map(([k,v])=>[k,v+' · '+k]))});
      field(g,row,'emoji','Эмодзи','Показывается при отсутствии картинки. Пусто — без эмодзи.');
      assetField(ctx,g,row,'icon','Значок способа','pay');
      check(g,row,'enabled','Включён','Выключенный метод не доступен ни в одном канале.');
      check(g,row,'site','Сайт','Показывать на сайте и в браузерном кабинете. При отключении способ скрыт только там.');
      check(g,row,'bot','Бот','Показывать в чате с ботом. При отключении кнопка пропадёт из новых расчётов бота.');
      check(g,row,'mini','Mini App','Показывать в кабинете внутри Telegram. Настройка не зависит от бота и сайта.');
    },'Способ оплаты');
    const stars=box(host,'Telegram Stars · XTR');
    const rates=meta.rates||{};
    const fmt=n=>n?Number(n).toLocaleString('ru-RU',{maximumFractionDigits:8})+' ₽':'—';
    stars.append(note('Rapira · USDT/RUB '+fmt(rates.latest)+' · применено '+fmt(rates.applied)+
      (rates.quoted_at?' · '+ImperiaTime.format(rates.quoted_at,'full'):'')));
    if(rates.failed_at)stars.append(note('Котировка недоступна. Сохраняется последний рабочий курс или стартовая цена 1,25 ₽.'));
    stars.append(note('Telegram требует Stars для цифровых услуг в боте и Mini App. Другие способы могут привести к ограничениям со стороны Telegram. На сайте счёт в Stars открывается в Telegram.'));
  }
  const landingFields={
    hero:['eyebrow','title_line1','title_line2','subtitle','cta_primary','cta_secondary','marquee'],
    stats:[],footer:['text']
  };
  const landingRows={stats:['value','label'],steps:['title','text','icon'],features:['title','text','icon'],
    locations:['name','flag','status'],ru_services:['name','icon'],pricing:['plan_id','badge','title','description','features','highlight'],faq:['q','a']};
  const titles={eyebrow:'Плашка',title_line1:'Заголовок',title_line2:'Вторая строка',title:'Заголовок',subtitle:'Подзаголовок',
    cta_primary:'Основная кнопка',cta_secondary:'Дополнительная кнопка',marquee:'Бегущая строка',text:'Текст',
    value:'Значение',label:'Подпись',name:'Название',flag:'Флаг',status:'Статус',q:'Вопрос',a:'Ответ',badge:'Отметка',
    description:'Описание',features:'Преимущества'};
  function sectionOrder(d){
    return Object.entries(labels).sort(([a],[b])=>(d[a]?.position??99)-(d[b]?.position??99));
  }
  function landing(ctx){
    const {host,data,meta}=ctx;
    if(meta.catalog_error)host.append(node('p',meta.catalog_error,'pe-error'));
    else if(!meta.plans.length)host.append(note('Нет доступных публичных тарифов. Добавьте тариф с пулом в разделе «Тарифы».'));
    const controls=(p,o,list)=>{
      const g=grid(p);
      for(const key of list){
        if(key==='icon'){assetField(ctx,g,o,key,'Иконка','landing');continue;}
        if(key==='highlight'){check(g,o,key,'Выделить тариф','Включите, чтобы выделить карточку. Без галочки оформление обычное.');continue;}
        if(key==='plan_id'){
          const options={'':'Выберите тариф',...Object.fromEntries(meta.plans.map(t=>[t.id,t.name+' · '+t.duration_days+' дн.']))};
          field(g,o,key,'Тариф','Цена и устройства загружаются из биллинга. Нужен активный публичный тариф.','select',{options});
          continue;
        }
        const lines=['features','marquee'].includes(key);
        const help=lines?'Укажите по одному элементу в строке. Пусто — список скрыт.':
          (key==='status'?'Используйте online или off. ':'')+titles[key]+' для посетителей сайта. Пусто — без дополнительного текста, для тарифа берётся значение из биллинга.';
        field(g,o,key,titles[key],help,lines||['subtitle','text','a','description'].includes(key)?'area':'text',{lines});
      }
    };
    const order=sectionOrder(data);
    host.append(note('Стрелки меняют порядок секций. Число колонок, размеры карточек и переносы сайт подберёт сам.'));
    for(const [i,[key,title]] of order.entries()){
      const d=data[key]??={visible:false};
      d.position=i;
      const card=box(host,title,true);
      card.open=ctx.details?.has(title)??key==='hero';
      const moves=node('div','','pe-actions');
      for(const [offset,label] of [[-1,'↑ Выше'],[1,'↓ Ниже']]){
        if(order[i+offset])moves.append(btn(label,()=>{
          const other=data[order[i+offset][0]];
          other.position=i;d.position=i+offset;ctx.draw();
          const moved=host.querySelectorAll('details')[d.position];
          moved?.querySelector('summary')?.focus();
        }));
      }
      card.append(moves);
      d.visible??=true;
      check(card,d,'visible','Показывать блок','При выключении блок скрывается с сайта. Его содержимое сохраняется.');
      controls(card,d,landingFields[key]||['eyebrow','title','subtitle']);
      if(key==='apps')card.append(note('Состав и ссылки из «Бот → Приложения» · '+(meta.app_titles.join(', ')||'пусто')));
      if(key==='pricing')card.append(note('Без отдельных карточек отображаются все активные публичные тарифы.'));
      if(landingRows[key])collection(ctx,card,d.items??=[],()=>({}),(p,o)=>controls(p,o,landingRows[key]),'Карточка');
    }
  }
  function preview(ctx,d){
    const target=ctx.preview;
    target.hidden=false;
    target.replaceChildren(node('h3','Предпросмотр · без сохранения'));
    const card=(title,body)=>{
      const part=box(target,title); if(body)part.append(note(body));
    };
    if(ctx.key==='project'){
      card(d.brand_name,d.description);
      for(const field of ['logo','favicon'])if(d[field]){
        const img=node('img');img.src=d[field];img.alt=field;target.append(img);
      }
      card('Профили',[d.profile_title,d.profile_title_lifeline,d.profile_title_stopped,d.server_description].filter(Boolean).join('\n'));
      card('Контакты',[d.support_email,d.support_url,d.channel_url,d.bot_username&&'@'+d.bot_username].filter(Boolean).join('\n'));
    }
    if(ctx.key==='payments'){
      for(const [id,title] of [['site','Сайт'],['bot','Telegram-бот']]){
        card(title,d.methods.filter(m=>m.enabled&&m[id]).map(m=>m.emoji+' '+m.title).join(' · ')||'Нет включённых способов');
      }
    }
    if(ctx.key==='apps')for(const [os,items] of Object.entries(d.os_layout)){
      card(os,items.map(i=>[d.apps[i.app].title,i.badge,d.apps[i.app].store[os]].filter(Boolean).join(' · ')).join('\n'));
    }
    if(ctx.key==='howto')for(const [key,cards] of Object.entries(d.sets)){
      card(key,cards.map((c,i)=>(i+1)+'. '+(c.text_key||c.text)+' '+c.buttons.map(b=>b.text).join(' · ')).join('\n'));
    }
    if(ctx.key==='landing')for(const [key,title] of sectionOrder(d)){
      const part=d[key];if(!part?.visible)continue;
      const body=[part.eyebrow,part.title_line2,part.subtitle,part.text,part.cta_primary,part.cta_secondary,...(part.marquee||[])];
      if(key==='apps')body.push(...ctx.meta.app_titles);
      if(key==='pricing'){
        const ids=(part.items||[]).map(t=>Number(t.plan_id));
        for(const t of ctx.meta.plans.filter(t=>!ids.length||ids.includes(t.id))){
          body.push(t.name+' · '+t.duration_days+' дн. · '+Object.entries(t.price_tiers).map(([n,p])=>n+' устр. — '+p+' ₽').join(' / '));
        }
      }
      for(const it of part.items||[])body.push(Object.entries(it).filter(([k,v])=>v&&!['icon','highlight','plan_id'].includes(k)).map(([,v])=>v).join(' · '));
      card(part.title||part.title_line1||title,body.filter(Boolean).join('\n'));
    }
    if(target.childElementCount===1)target.append(note('Нет карточек для показа.'));
    target.scrollIntoView({block:'nearest'});
  }
  async function open(key){
    const root=document.getElementById('project-'+key);
    if(!root)return;
    const ctx={root,key};
    registry.set(key,ctx);
    root.replaceChildren(note('Загружаем настройки…'));
    try{
      const meta=await api(key);
      if(registry.get(key)!==ctx)return;
      const top=node('div','','pe-actions'),status=node('p','','pe-note'),host=node('div'),action=node('div','','pe-actions');
      status.setAttribute('role','status');
      const rev=note('Версия '+meta.revision);
      top.append(node('h2',sections[key]),rev,btn('Обновить',()=>open(key)));
      const hint=note('Подстановки проекта · {brand_name} · {description} · {channel_url} · {support_url} · {support_email} · {bot_username} · {bot_url} · {cabinet_url}');
      ctx.preview=node('section','','pe-card pe-preview');
      ctx.preview.hidden=true;
      root.replaceChildren(top);
      if(['project','landing','howto'].includes(key))root.append(hint);
      root.append(host,action,status,ctx.preview);
      Object.assign(ctx,{meta,host,saved:structuredClone(meta.data),data:meta.data,
        report(msg,error=false){status.className=error?'pe-error':'pe-ok';status.textContent=msg;},
        draw(){
          if(key==='landing'&&host.children.length)ctx.details=new Set([...host.querySelectorAll('details[open] summary')].map(e=>e.textContent));
          host.replaceChildren();ctx.preview.hidden=true;
          ({project,apps,howto,payments,landing})[key](ctx);
        }});
      ctx.draw();
      const submit=async isPreview=>{
        if(ctx.busy)return;
        ctx.busy=true;host.inert=true;action.inert=true;
        try{
          const data=ctx.collect?ctx.collect():ctx.data;
          if(meta.catalog_error)throw Error(meta.catalog_error);
          if(!isPreview && key==='project' && data.appaz_publish_base_url!==ctx.saved.appaz_publish_base_url&&!ctx.confirm.checked)
            throw Error('Подтвердите смену адреса раздачи в блоке «Публикации».');
          ctx.report(isPreview?'Проверяем…':'Сохраняем…');
          const result=await api(key,{data,revision:meta.revision,preview:isPreview,
            confirm_publish:!!ctx.confirm?.checked,affected:meta.affected});
          if(registry.get(key)!==ctx)return;
          if(isPreview){preview(ctx,result.preview);ctx.report('Проверено. Изменения ещё не сохранены.');return;}
          Object.assign(meta,result);ctx.saved=structuredClone(result.data);ctx.data=result.data;
          ctx.rows=null;rev.textContent='Версия '+meta.revision;
          if(key==='project'){
            document.title=result.data.brand_name+' | Админ-панель';
            const title=document.getElementById('project-name');
            if(title)title.textContent=result.data.brand_name+' Admin';
            for(const [selector,k] of [['#project-logo','logo'],['#project-icon','favicon']]){
              const item=document.querySelector(selector);
              if(item)item.setAttribute(k==='logo'?'src':'href',result.data[k]||item.dataset.default);
            }
          }
          ctx.draw();ctx.report('Сохранено · версия '+result.revision);
        }catch(e){ctx.report(errorText(e),true);ctx.preview.hidden=true;}
        finally{ctx.busy=false;host.inert=false;action.inert=false;}
      };
      action.append(btn('Предпросмотр',()=>submit(true)),btn('Сохранить',()=>submit(false),'pe-save'));
      host.oninput=()=>{ctx.preview.hidden=true;ctx.report('Есть несохранённые изменения.');};
    }catch(error){
      if(registry.get(key)===ctx)root.replaceChildren(node('p',errorText(error),'pe-error'),btn('Повторить',()=>open(key)));
    }
  }
  return {open,fileLinks};
})();
