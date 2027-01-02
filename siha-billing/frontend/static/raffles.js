// Клиенты → Билеты / Розыгрыши. Содержимое из API выводится только через textContent.
window.loadRaffles = (() => {
  const root=document.getElementById('view-raffles');
  const badge=document.getElementById('raffle-badge');
  const api='/admin/api/raffles';
  const date=d=>d?ImperiaTime.format(d):'—';
  function el(tag,text,cls) {
    const n=document.createElement(tag);
    if (text!==undefined) n.textContent=text;
    if (cls) n.className=cls;
    return n;
  }
  function btn(title,fn,cls) {
    const node=el('button',title,cls);
    node.type='button';
    node.onclick=async()=>{
      if (node.disabled) return;
      node.disabled=true;
      try { await fn(); }
      catch(e) { say(e.message,true); }
      finally { node.disabled=false; }
    };
    return node;
  }
  function line(...nodes) {
    const row=el('div',undefined,'rf-line');
    row.append(...nodes);
    return row;
  }
  function field(row,name,label,help,value='',type='text') {
    const ctl=el(Array.isArray(type)?'select':'input');
    ctl.name=name;
    if (Array.isArray(type)) for (const [k,v] of type) ctl.add(new Option(v,k));
    else ctl.type=type;
    if (type==='checkbox') ctl.checked=!!value;
    else ctl.value=value;
    const box=AdminHelp.field(label,ctl,help);
    box.className='rf-field'+(type==='checkbox'?' rf-checkbox':'');
    row.append(box);
    return ctl;
  }
  const header=el('div',undefined,'rf-header'),title=el('h2','Билеты и розыгрыши');
  const signal=el('span'),tabs=line(),message=el('div'),content=el('div');
  message.setAttribute('role','status');
  header.append(title,signal);
  root.append(header,tabs,message,content);
  let kind='draws',page=1,query='',draw=0,seq=0,busy=false;
  const labels={draws:'Тиражи',alerts:'Неразобранные',blacklist:'Чёрный список'};
  const buttons={};
  function switchList(k,id=0) {kind=k;page=1;draw=id;query='';return load();}
  for (const [k,label] of Object.entries(labels)) {
    buttons[k]=btn(label,()=>switchList(k));
    tabs.append(buttons[k]);
  }
  tabs.append(btn('Обновить',()=>load()));
  function say(text,error=false) {
    message.textContent=text;
    message.className=error?'rf-error':'rf-success';
    if (text && error) message.scrollIntoView({block:'nearest'});
  }
  async function request(path,data) {
    const res=await fetch(api+path,{cache:'no-store',signal:AbortSignal.timeout(data?55000:15000),
      ...(data?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)}:{})});
    if (res.status===401 || res.status===403) throw Error('Войдите в админку заново.');
    const json=await res.json();
    if (!res.ok || json.status!=='ok') throw Error(json.msg||'Ошибка загрузки.');
    return json;
  }
  function stats(s) {
    badge.hidden=!s.alerts;
    badge.textContent=s.alerts||'';
    badge.className=s.urgent?'rf-urgent':'';
    buttons.alerts.textContent=labels.alerts+' · '+s.alerts;
    signal.className=s.healthy?'rf-success':'rf-error';
    signal.textContent=s.healthy?'Служба активна · '+date(s.updated_at):'Нет сигнала службы биллинга';
  }
  async function poll() {
    if (busy || document.hidden) return;
    busy=true;
    try {stats(await request('?kind=summary'));}
    catch(e) {signal.textContent='Не удалось проверить службу';signal.className='rf-error';
      badge.hidden=false;badge.textContent='!';console.error('Розыгрыши',e.message);}
    finally {busy=false;}
  }
  poll();
  setInterval(poll,15000);
  async function apply(action,data,success='Сохранено') {
    const j=await request('/'+action,data);
    await load(['notify','notify_winners'].includes(action)?'Добавлено в очередь — '+j.result.queued:success);
  }
  async function load(text='') {
    const token=++seq;
    say(text);
    for(const [k,b] of Object.entries(buttons)) b.setAttribute('aria-pressed',String(kind===k));
    content.replaceChildren(el('p','Загрузка…'));
    try {
      const s=await request('?'+new URLSearchParams({kind,page,q:query,draw_id:draw}));
      if (token!==seq) return;
      stats(s);
      content.replaceChildren();
      if (kind==='draws') {
        content.append(settings(s.settings),createDraw(s));
        if(s.telegram)content.append(telegramSettings(s.telegram));
      } else if (kind==='blacklist') content.append(blacklist());
      else if (draw) content.append(line(btn('← К тиражам',()=>switchList('draws')),
        el('h3',(kind==='tickets'?'Билеты':'Доставка')+' · тираж №'+draw)));
      if (!s.items.length) content.append(el('p','Записей пока нет.','rf-empty'));
      for(const row of s.items) content.append(kind==='draws'?drawCard(row,s):kind==='alerts'?
        alertCard(row):kind==='blacklist'?blackCard(row):record(row));
      const prev=btn('Назад',()=>{page--;return load();}),next=btn('Вперёд',()=>{page++;return load();});
      prev.disabled=page<=1;next.disabled=page*s.limit>=s.total;
      content.append(line(prev,el('span','Страница '+page+' · всего '+s.total),next));
    } catch(e) {
      if (token===seq) {content.replaceChildren();say(e.message,true);}
    }
  }
  function panel(name,open=false) {
    const n=el('details');n.open=open;n.append(el('summary',name));return n;
  }
  function telegramSettings(s){
    const box=panel('Уведомления Telegram');
    const row=line();
    const active=field(row,'reminders','Напоминать об окончании подписки',
      'Если выключено, бот не напоминает о сроке действия. Сообщения об оплате и бонусах остаются.',s.reminders,'checkbox');
    const days=field(row,'days','За сколько дней напоминать',
      'До восьми значений через запятую. Например, 3, 1, 0. Ноль означает в момент окончания подписки.',s.days.join(', '));
    const draws=field(row,'draws','Уведомлять о тиражах',
      'Бот сообщит о старте, завершении и публикации номеров. Если выключить, автоматических объявлений о тиражах не будет.',s.draws,'checkbox');
    box.append(row,btn('Сохранить уведомления',()=>{
      const values=days.value.trim()?days.value.split(',').map(d=>d.trim()):[];
      if(values.some(v=>!/^\d{1,2}$/.test(v)))throw Error('Разделите целые числа запятыми.');
      return apply('telegram',{days:values.map(Number),draws:draws.checked,reminders:active.checked});
    }));
    return box;
  }
  function settings(s) {
    const box=panel('Настройки розыгрышей и партнёров');
    const opts=line(),more=line();
    const enabled=field(opts,'raffle_enabled','Розыгрыши включены',
      'Разрешает открыть тираж. Если выключить, новые заказы не получают билеты. Для перехода к паузе завершите открытый тираж.',s.raffle_enabled,'checkbox');
    const acc=field(opts,'accumulate_tickets','Накопительные билеты',
      'Шаг берётся из настроек биллинга на момент открытия. Выключение сохраняет остаток. В следующем тираже останутся только базовые билеты.',s.accumulate_tickets,'checkbox');
    const rate=field(more,'partner_percent','Комиссия партнёра, %',
      'Если у пригласившего включён статус «Партнёр», он получает этот процент от суммы, которую приглашённый оплатил деньгами. Например, при 10% с оплаты 500 ₽ комиссия составляет 50 ₽ до зачёта задолженности. Оплата бонусами не учитывается. Обычный реферальный бонус и процент не добавляются. При 0% партнёр ничего не получает.',s.partner_percent,'number');
    Object.assign(rate,{min:0,max:100,step:'0.01',required:true});
    const action=field(more,'blacklist_action','Попытка указать номер из ЧС',
      'Попытка всегда попадает в историю и уведомления. Во всех режимах участие прекращается до ручного снятия ограничения. Отметка для блокировки не блокирует аккаунт автоматически.',
      s.blacklist_action,[['block_raffle','Запретить участие'],['block_raffle_and_reject_phone','Запретить участие и отклонить номер'],
        ['flag_for_ban','Запретить и отметить для блокировки']]);
    box.append(opts,el('p','Шаг накопления — '+s.ticket_step+' ₽. Настраивается в тарифах. Остаток в паузе сохраняется.'),more,
      btn('Сохранить настройки',()=>{
        if (rate.reportValidity()) return apply('settings',{version:s.version,raffle_enabled:enabled.checked,
          accumulate_tickets:acc.checked,partner_percent:rate.value,blacklist_action:action.value});
      },'rf-main'));
    return box;
  }
  function local(value) {
    if (!value) return '';
    const d=new Date(value);
    return new Date(d.getTime()-d.getTimezoneOffset()*60000).toISOString().slice(0,19);
  }
  function schedule(row,mode,data={}) {
    const end=field(row,'scheduled_end_at','Завершить автоматически',
      'Местное время этого браузера. Оставьте пустым или очистите, чтобы завершать тираж вручную. После указанного времени билеты не начисляются.',
      local(data.scheduled_end_at),'datetime-local');
    end.step=1;
    const sort=field(row,'sort_by','Порядок нумерации',
      'После остановки все билеты одного аккаунта идут подряд. При одинаковых телефонах порядок определяется по ID.',
      data.sort_by||'user_id',[['user_id','По ID клиента'],['phone','По телефону']]);
    const toggle=()=>{sort.parentElement.hidden=mode.value==='instant';};
    if (mode.addEventListener) mode.addEventListener('change',toggle);
    toggle();
    return ()=>{
      if (end.validity.badInput) throw Error('Заполните дату полностью или очистите её.');
      const time=end.value?new Date(end.value).toISOString():null;
      if (time && (!local(time).startsWith(end.value)||Date.parse(time)<=Date.now())) throw Error('Выберите будущее местное время.');
      return {scheduled_end_at:time,sort_by:sort.value};
    };
  }
  function createDraw(s) {
    const box=panel('Новый тираж'),row=line(),opt=line();
    const name=field(row,'name','Название тиража (необязательно)','До 120 символов. Без названия участники увидят номер и дату начала, например «Тираж №1 от 30.12.2026».');
    name.maxLength=120;
    const mode=field(row,'mode','Когда присвоить номера',
      'Сразу — номера видны при оплате. После стопа — видимо только количество до ручной публикации. После старта режим изменить нельзя.',
      'instant',[['instant','Сразу при оплате'],['grouped','После остановки']]);
    const read=schedule(opt,mode),period=periodField(opt,false);
    box.append(row,opt,btn('Открыть тираж',()=>apply('start',{name:name.value.trim(),mode:mode.value,show_history_period:period.checked,...read()},'Тираж открыт. Довыдача доступна в карточке.'),'rf-main'));
    if (!s.settings.raffle_enabled) box.append(el('p','Сначала включите розыгрыши в настройках.'));
    return box;
  }
  function periodField(row,checked){
    return field(row,'show_history_period','Показывать период в истории',
      'В истории участников появятся даты начала и завершения. Если выключить, останется только название. У тиража без имени дата начала всегда входит в название.',
      checked,'checkbox');
  }
  function drawTitle(d){
    const name=(d.name||'').trim();
    if(!name)return 'Тираж №'+d.id+' от '+ImperiaTime.format(d.started_at,'date');
    return d.stopped_at?'ТИРАЖ '+name:name;
  }
  function confirmCatchup(draw,previous,stats) {
    const dlg=el('dialog',undefined,'rf-catchup');
    const heading=el('h3','Довыдать билеты за паузу?');
    heading.id='rf-catchup-title';
    dlg.setAttribute('aria-labelledby',heading.id);
    dlg.setAttribute('aria-describedby','rf-catchup-description');
    const summary=el('p',previous?
      'Учитываются оплаты после остановки предыдущего тиража и до начала текущего.':
      'Учитываются только оплаты между двумя тиражами.');
    summary.id='rf-catchup-description';
    dlg.append(heading,el('p','Текущий тираж №'+draw.id+(draw.name?' · '+draw.name:'')),summary);
    if(previous)dlg.append(el('strong',date(previous.stopped_at)+' — '+date(draw.started_at)));
    const totals=el('dl');
    for(const [name,value] of [['Заказов',stats.orders],['Билетов',stats.tickets],['Клиентов',stats.users]]){
      const cell=el('div');
      cell.append(el('dt',name),el('dd',value));
      totals.append(cell);
    }
    const warning=stats.orders?
      'После подтверждения заказы закрепятся за этим тиражом. Перенести их в другой тираж нельзя.':
      previous?'Подходящих заказов нет. Изменений не будет.':
      'До первого тиража паузы нет. Более ранние покупки в довыдачу не входят.';
    dlg.append(totals,el('p',warning,'rf-notice'));
    const cancel=btn(stats.orders?'Отмена':'Закрыть',()=>dlg.close());
    cancel.autofocus=true;
    const actions=line(cancel);
    if(stats.orders)actions.append(btn('Подтвердить довыдачу',()=>dlg.close('issue'),'rf-main'));
    dlg.append(actions);
    root.append(dlg);
    return new Promise(resolve=>{
      dlg.addEventListener('close',()=>{
        dlg.remove();
        resolve(dlg.returnValue==='issue');
      },{once:true});
      dlg.showModal();
    });
  }
  function winnerList(target,owners) {
    const labels={pending:'В очереди',sending:'Отправляется',sent:'Отправлено',blocked:'Бот заблокирован',
      failed:'Ошибка отправки',skipped:'Пропущено',uncertain:'Проверьте доставку'};
    target.replaceChildren();
    for(const [index,u] of owners.entries()){
      const rank=el('strong',(index+1)+') Билет №'+u.number);
      const item=el('div',undefined,'rf-winner');
      item.append(rank);
      if(!u.user_id||u.voided){
        item.append(el('span',u.voided?'Билет аннулирован':'Билет не найден в этом тираже','rf-error'));
      }else{
        const profile=el('div');
        const name=btn(userDisplayName(u),()=>openUserDetail(u.user_id),'rf-user');
        name.setAttribute('aria-label','Открыть карточку пользователя '+name.textContent);
        const channels=[u.tg_id?'Telegram':'',u.email||u.google_email?'Почта':''].filter(Boolean);
        profile.append(name,el('small','#'+u.user_id+(channels.length?' · '+channels.join(' · '):'')));
        item.append(profile);
        const status=labels[u.delivery]||(!u.tg_id?'Нет Telegram':u.unavailable?'Недоступно':'Не отправлено');
        item.append(el('small',status,u.delivery==='sent'?'rf-success':''));
      }
      target.append(item);
    }
  }
  function winnersPanel(d,s) {
    const saved=d.winning_numbers||[],published=!!d.winners_published_at;
    const ref={draw_id:d.id,expected:saved,published};
    const box=panel('Выпавшие номера · '+(published?'опубликованы':saved.length?'черновик':'не заданы'));
    const row=line();
    const numbers=field(row,'winning_numbers','Билеты в порядке выпадения',
      'Укажите номера через запятую или пробел. Первый номер соответствует первому месту. Пустое поле при сохранении очищает черновик. Участники увидят результат только после публикации.',
      saved.join(', '));
    numbers.placeholder='Например, 12, 4, 37';
    numbers.readOnly=published;
    const parse=()=>numbers.value.split(/[\s,]+/).filter(Boolean);
    const preview=el('div',undefined,'rf-winners');
    preview.setAttribute('aria-live','polite');
    const action=btn(published?'Снять с публикации':'Опубликовать выпавшие номера',()=>{
      const question=published?'Скрыть результаты тиража №'+d.id+' в боте и ЛК?':
        'Показать участникам тиража №'+d.id+' выпавшие номера в указанном порядке?';
      if(confirm(question))return apply(published?'hide_winners':'publish_winners',
        {...ref,confirmed:true},published?'Публикация снята.':'Результаты опубликованы в боте и ЛК.');
    });
    const blocked=d.mode==='grouped'&&!d.numbers_visible;
    let timer,revision=0;
    function update(){
      clearTimeout(timer);
      const token=++revision,values=parse(),dirty=values.join(',')!==saved.join(',');
      action.disabled=!published&&(dirty||!saved.length||blocked);
      if(!dirty||!values.length)return winnerList(preview,dirty?[]:d.owners||[]);
      preview.textContent='Проверяем билеты…';
      timer=setTimeout(async()=>{
        if(!box.isConnected)return;
        try{
          const reply=await request('/winner_preview',{draw_id:d.id,numbers:values});
          if(revision===token)winnerList(preview,reply.result.owners);
        }catch(error){
          if(revision===token)preview.replaceChildren(el('span',error.message,'rf-error'));
        }
      },220);
    }
    numbers.oninput=update;update();
    const controls=line();
    if(!published)controls.append(btn('Сохранить черновик',()=>apply('save_winners',
      {...ref,numbers:parse()},'Черновик сохранён. Участники его не видят.')));
    controls.append(action);
    box.append(row,preview,controls);
    if(published){
      const eligible=(d.owners||[]).filter(u=>u.tg_id&&!u.unavailable&&!u.voided&&(!u.delivery||u.delivery==='skipped'));
      const count=new Set(eligible.map(u=>u.user_id)).size;
      const send=btn('Уведомить победителей в бот',()=>{
        if(confirm('Тираж №'+d.id+'. Отправить поздравления в Telegram? Получателей: '+count+
          '. Выигрышных билетов: '+eligible.length+'. Несколько билетов одного участника войдут в одно сообщение.'))
          return apply('notify_winners',{...ref,confirmed:true});
      });
      send.disabled=blocked||!s.delivery_enabled||!s.healthy||!count;
      const reason=!s.delivery_enabled?'Отправка сообщений отключена на стенде.':
        !s.healthy?'Нет сигнала службы биллинга.':count?'Получателей с Telegram · '+count:'Новых получателей нет.';
      box.append(line(send,el('span',reason)));
    }
    if(blocked)box.append(el('p','Результаты скрыты, пока не опубликованы номера билетов участников.'));
    return box;
  }
  function drawCard(d,s) {
    const box=el('article');
    const active=!d.stopped_at,group=d.mode==='grouped',ref={draw_id:d.id};
    box.append(line(el('h3',drawTitle(d)),el('strong',active?'Идёт':'Завершён',active?'rf-success':'')),
      el('p',(group?'Номера после стопа':'Мгновенные номера')+' · '+date(d.started_at)+' — '+(d.stopped_at?date(d.stopped_at):d.scheduled_end_at?date(d.scheduled_end_at):'вручную')),
      el('p','Участников '+d.participants+' · билетов '+d.tickets+' · аннулировано '+d.voids+(d.step?' · шаг '+d.step+' ₽':'')));
    if(active||d.bot_file_id){
      const media=panel(d.bot_file_id&&active?'Шапка бота · розыгрыш':'Шапка бота · фирменная');
      const row=line();
      if(active){
        const id=field(row,'file_id','Файл Telegram (file_id)',
          'Идентификатор анимации или видео, полученный этим ботом. Оставьте пустым для фирменной шапки. После остановки тиража фирменная шапка вернётся при открытии меню.',d.bot_file_id||'');
        const kind=field(row,'kind','Тип медиа','Выберите тип исходного сообщения Telegram. GIF отправляется как анимация.',d.bot_media_kind||'animation',
          [['animation','Анимация / GIF'],['video','Видео']]);
        row.append(btn('Применить шапку',()=>apply('media',{...ref,file_id:id.value,kind:kind.value})));
      }
      if(d.bot_file_id)row.append(btn('Вернуть фирменную шапку',()=>apply('media',{...ref,file_id:''})));
      media.append(row);box.append(media);
    }
    const display=line(),toggle=periodField(display,d.show_history_period);
    display.append(btn('Сохранить отображение',()=>apply('history_period',{...ref,show_history_period:toggle.checked},
      'Настройки истории сохранены.')));
    box.append(display);
    const tools=line(btn('Билеты',()=>switchList('tickets',d.id)));
    if (active) {
      const edit=panel('Окончание и порядок нумерации'),row=line(),read=schedule(row,{value:d.mode},d);
      edit.append(row,btn('Применить',()=>apply('schedule',{...ref,...read()})));
      box.append(edit);
      tools.append(btn('Довыдать за паузу',async()=>{
        const {result:p}=await request('/preview',ref);
        const summary='Билетов '+p.tickets+' · заказов '+p.orders+' · клиентов '+p.users;
        if(!box.isConnected||!root.getClientRects().length)return;
        const previous=s.items.find(item=>item.id<d.id&&item.stopped_at);
        if(await confirmCatchup(d,previous,p))
          await apply('catchup',{...ref,digest:p.digest},'Довыдача завершена. '+summary);
        else requestAnimationFrame(()=>tools.querySelector('.rf-issue')?.focus({preventScroll:true}));
      },'rf-issue'),btn('Остановить тираж вручную',()=>{
        const sort=edit.querySelector('select');
        if(confirm('Остановить тираж №'+d.id+'? '+(group?'Нумерация '+sort.selectedOptions[0].text.toLowerCase()+'. Без публикации и рассылки.':'')))
          return apply('stop',{...ref,sort_by:sort.value},'Тираж завершён.');
      },'rf-danger'));
    }
    box.append(tools);
    if (!active && d.finalized_at) box.append(winnersPanel(d,s));
    if (!group || !active) {
      const download=line();
      const head=field(download,'header','Добавить заголовок',
        'Без заголовка строка 1 соответствует билету №1. Аннулированные номера остаются на своих строках. Заголовок сдвигает нумерацию на одну строку.',false,'checkbox');
      for (const fmt of ['csv','xlsx']) download.append(btn('Скачать '+fmt.toUpperCase(),async()=>{
        const response=await fetch(api+'/'+d.id+'/export?fmt='+fmt+'&header='+head.checked,{cache:'no-store',signal:AbortSignal.timeout(65000)});
        if (!response.ok) throw Error('Не удалось выгрузить билеты. Проверьте финализацию и доступ.');
        const a=el('a');a.href=URL.createObjectURL(await response.blob());a.download='tickets-'+d.id+'.'+fmt;
        a.click();setTimeout(()=>URL.revokeObjectURL(a.href),30000);
      }));
      box.append(download);
    }
    if (!active && group) {
      const send=btn('Разослать номера в бот',()=>{
        if (confirm('Отправить участникам номера в бот? Скрытые в ЛК номера также попадут в сообщения. Повторных отправок не будет.'))
          return apply('notify',{...ref,confirmed:true});
      });
      send.disabled=!s.delivery_enabled||!s.healthy||!!d.sent_total;
      box.append(el('p',d.numbers_visible?'Участники видят номера.':'Номера скрыты. Участники видят только количество.'),
        line(btn(d.numbers_visible?'Скрыть номера':'Показать номера участникам в ЛК/боте',
          ()=>apply('visible',{...ref,visible:!d.numbers_visible})),send));
      if (!s.delivery_enabled) box.append(el('p','Отправка сообщений отключена на стенде.'));
      if (d.sent_total) box.append(line(el('span','Отправлено '+d.sent+' из '+d.sent_total+' · требуют проверки '+d.failures),
        btn('Отчёт доставки',()=>switchList('messages',d.id))));
    }
    return box;
  }
  function blacklist() {
    const box=el('article'),row=line();
    const search=field(row,'search','Найти телефон','Введите номер или часть его цифр. Пустое поле показывает весь список.',query);
    row.append(btn('Найти',()=>{page=1;query=search.value;return load();}));
    const add=panel('Добавить номер'),form=line();
    const phone=field(form,'phone','Телефон','Укажите номер с кодом страны. Проверяются совпадения со всей историей.');
    const reason=field(form,'reason','Причина','Обязательное пояснение для журнала и будущих уведомлений.');
    add.append(form,btn('Внести телефон в ЧС',()=>apply('blacklist',{phone:phone.value,reason:reason.value}),'rf-danger'));
    box.append(row,add);
    return box;
  }
  function accounts(item,open) {
    const panelBox=panel('Связанные аккаунты · '+item.accounts.length,open);
    for (const u of item.accounts) {
      const row=line(el('span','#'+u.user_id+' '+(u.username||'')+(u.flagged?' · на проверку':'')+(u.banned?' · заблокирован':'')));
      if(!u.banned) row.append(sanction(item,'ban','Заблокировать аккаунт',u.user_id));
      row.append(sanction(item,u.blocked?'restore':'suspend',u.blocked?'Разрешить участие':'Запретить участие',u.user_id));
      panelBox.append(row);
    }
    return panelBox;
  }
  function sanction(item,action,label,user_id=item.user_id) {
    return btn(label,()=>{
      if (action==='resolve'||confirm(label+'? '+(user_id?'#'+user_id:'')+' '+(item.phone||'')))
        return apply(action,{alert_id:item.event?item.id:null,phone:item.phone,user_id,reason:item.reason});
    },['ban','both'].includes(action)?'rf-danger':'');
  }
  function blackCard(b) {
    const box=el('article');
    box.append(line(el('h3',b.phone),el('span',b.active?'В ЧС':'Снято',b.active?'rf-error':'')),
      el('p',b.reason+' · '+b.actor+' · '+date(b.created_at)),accounts(b,false));
    if (b.active) box.append(sanction(b,'remove','Снять с ЧС'));
    else box.append(el('p','Снял '+b.removed_by+' · '+date(b.removed_at)));
    return box;
  }
  function alertCard(a) {
    const box=el('article',undefined,a.urgent?'rf-critical':'');
    const title={blacklist_attempt:'Номер из ЧС',refunded:'Возврат',chargebacked:'Чарджбэк'}[a.event];
    box.append(el('h3',(a.urgent?'Приоритет · ':'')+title+' · #'+a.user_id),
      el('p',date(a.created_at)+' · '+(a.phone||'Телефон не указан')),el('p',a.reason));
    if (a.order_id) box.append(el('p','Заказ '+a.order_id+' · тираж №'+a.draw_id),
      el('p','Спорные билеты — '+(a.tickets.join(', ')||'нет номеров')));
    box.append(accounts(a,true));
    const actions=line(sanction(a,'ban','Заблокировать аккаунт'),sanction(a,'suspend','Запретить участие'));
    if (a.phone) actions.append(sanction(a,'blacklist','Внести телефон в ЧС'),sanction(a,'both','Заблокировать и внести телефон в ЧС'));
    actions.append(sanction(a,'resolve','Отметить разобранным'));box.append(actions);
    return box;
  }
  function record(r) {
    const box=el('article');
    box.append(el('strong',r.state?'#'+r.user_id+' · '+r.state:(r.number?'№'+r.number:'Без номера')+' · #'+r.user_id+' · '+(r.phone||'Без телефона')),
      el('p',r.state?date(r.updated_at)+' '+(r.error_code||''):r.order_id+(r.void_at?' · Аннулирован':' · Участвует')));
    return box;
  }
  return ()=>load();
})();
