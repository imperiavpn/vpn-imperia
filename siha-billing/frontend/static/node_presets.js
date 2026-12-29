(() => {
  const box=document.querySelector('#install-presets');
  async function api(data){
    const res=await fetch('/admin/api/node-preset',data?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)}:{});
    const result=await res.json();
    if(!res.ok||result.status==='error') throw Error(result.msg||'Не удалось получить пресет');
    return result;
  }
  window.installCode=async token=>{
    try{
      const data=await api({op:'code',token});
      window.prompt('Код одной установки · 15 минут. Введите его на VPS в запросе пресета мастера. Не добавляйте код в команду.',data.code);
    }catch(e){window.alert(e.message);}
  };
  window.loadInstallPresets=async()=>{
    if(!box||box.querySelector('form[data-dirty]')) return;
    box.textContent='Загрузка настроек…';
    try{render(await api());}catch(e){box.textContent=e.message;}
  };
  function journalControls(el){
    const target=el('#np-journal'), status=el('#np-journal-status');
    const size=el('#np-size'), prev=el('#np-prev'), next=el('#np-next');
    const history=el('#np-history'), days=el('#np-days');
    let page=1, pages=1, total=0, busy=false;
    const date=t=>new Date(t).toLocaleString('ru-RU');
    function lock(value){
      busy=value;
      history.querySelectorAll('button,select,input').forEach(control=>control.disabled=value);
      prev.disabled=value||page<=1;
      next.disabled=value||page>=pages;
      el('#np-older').disabled=el('#np-clear').disabled=value||!total;
    }
    const states={done:'Завершена',warning:'С предупреждениями',error:'Ошибка',running:'В процессе',expired:'Сессия истекла'};
    function badge(kind,text){
      const span=document.createElement('span');
      span.className='np-badge np-'+kind;
      span.textContent=text;
      return span;
    }
    function entry(row){
      const group=document.createElement('details'), title=document.createElement('summary');
      const role=row.role==='bek'?'BACK':row.role?.toUpperCase();
      title.textContent=['#'+row.id,row.domain,row.ip,role,date(row.created)].filter(Boolean).join(' · ');
      title.append(badge(row.status,states[row.status]));
      if(row.warnings) title.append(badge('warning','⚠ '+row.warnings));
      if(row.errors) title.append(badge('error','✖ '+row.errors));
      group.dataset.installId=row.id;
      group.append(title);
      for(const stage of row.stages){
        const line=document.createElement('p');
        line.className='np-event np-'+stage.level;
        const level={warning:'⚠ Предупреждение',error:'✖ Ошибка'}[stage.level];
        line.textContent=[stage.time?date(stage.time):'',level,stage.label,stage.recovered?'восстановлено':''].filter(Boolean).join(' · ');
        if(stage.details && stage.details!==stage.label){
          const body=document.createElement('span');
          body.className='np-detail';
          body.textContent=stage.details;
          line.append(body);
        }
        group.append(line);
      }
      if(row.finished||row.expired){
        const remove=document.createElement('button');
        remove.type='button';
        remove.className='np-delete';
        remove.textContent='Удалить запись';
        remove.onclick=()=>clear({scope:'one',id:row.id},'Удалить запись об установке №'+row.id+'?');
        group.append(remove);
      }else{
        const note=document.createElement('p');
        note.textContent='Активную сессию удалить нельзя.';
        group.append(note);
      }
      return group;
    }
    async function refresh(requested=page,action=null){
      if(busy) return;
      lock(true);
      status.textContent=action?'Удаляю записи…':'Загрузка…';
      let result='';
      try{
        if(action){
          const {deleted}=await api({op:'journal-clear',...action,confirm:true});
          result='Удалено записей — '+deleted+'.';
        }
        const data=await api({op:'journal',page:requested,size:Number(size.value)});
        page=data.page;
        pages=data.pages;
        total=data.total;
        target.replaceChildren(...data.installs.map(entry));
        if(!total) target.textContent='Установок пока нет';
        el('#np-count').textContent='Всего записей — '+total;
        el('#np-page').textContent='Страница '+page+' из '+pages;
        status.textContent=result;
      }catch(e){status.textContent=[result,e.message||'Не удалось обновить журнал.'].filter(Boolean).join(' ');}
      finally{lock(false);}
    }
    async function clear(action,question){
      if(busy) return;
      const warning='Записи завершённых и истёкших сессий, включая незавершённые с истёкшим сроком, будут удалены безвозвратно. Активные сессии, серверы и DNS сохранятся.';
      if(await uiConfirm(question+'\n\n'+warning,{title:'Очистка журнала',danger:true,okText:'Удалить'})){
        await refresh(page,action);
      }
    }
    history.ontoggle=()=>{if(history.open) refresh();};
    el('#np-journal-refresh').onclick=()=>refresh();
    size.onchange=()=>refresh(1);
    prev.onclick=()=>refresh(page-1);
    next.onclick=()=>refresh(page+1);
    el('#np-older').onclick=()=>{
      const n=Number(days.value);
      if(!/^[0-9]+$/.test(days.value)||n<1||n>36500){
        status.textContent='Укажите целое число дней от 1 до 36500.';
        days.focus();return;
      }
      clear({scope:'older',days:n},'Удалить записи старше '+n+' дн. на всех страницах?');
    };
    el('#np-clear').onclick=()=>clear({scope:'all'},'Очистить журнал на всех страницах?');
    lock(false);
  }
  function render(data){
    const p=data.preset;
    box.innerHTML=`
      <div class="np-head"><div><h3>Пресет установки нод</h3>
      <p>Для новых установок. На VPS введите пароль токена. Если он не задан, используйте код с карточки токена.</p></div>
      <button type="button" id="np-integrations">Подключить сервисы ↗</button></div>
      <form><div class="np-grid">
      <fieldset><legend>01 · SSH и сертификат</legend>
      <label>Порт SSH<input name="ssh" type="number" min="1" max="65535" required></label>
      <label><input name="keys" type="checkbox"> Только SSH-ключи</label>
      <label>Email для Let's Encrypt<input name="email" placeholder="Email при установке" type="email"></label>
      <p>HTTP-01 использует порт 80. Сертификат выпускается на имя ноды.</p></fieldset>
      <fieldset><legend>02 · Cloudflare DNS</legend>
      <label><input name="cloudflare" type="checkbox"> Автоматически создавать A-запись</label>
      <p>Выберите зоны, доступные установщику. Имена создаются в режиме DNS only.</p>
      <div id="np-zones"></div><button type="button" id="np-refresh">Обновить список доменов</button></fieldset>
      <fieldset><legend>03 · 3proxy</legend>
      <label><input name="proxy" type="checkbox"> Использовать профиль 3proxy</label>
      <p id="np-master"></p>
      <label>Дополнительные IPv4, по одному в строке<textarea name="extra" rows="3"></textarea></label>
      <p>Порт 8888 доступен только указанным IP с логином и паролем.</p></fieldset>
      <fieldset><legend>04 · Уведомления</legend>
      <label><input name="telegram" type="checkbox"> Отправлять этапы установки в Telegram</label>
      <label><input name="telegram_direct" type="checkbox"> Для EXIT отправлять напрямую с ноды</label>
      <p>Если мастер не смог отправить сообщение, нода повторит отправку напрямую. Только для доверенных нод и отдельного бота логирования.</p>
      <p>Прямой режим EXIT пропускает первую попытку через мастер.</p>
      <p id="np-status"></p></fieldset></div>
      <fieldset><legend>05 · Правила UFW</legend>
      <p>Поддерживаются allow, deny и limit. Пример диапазона — allow 3000:3010/udp. Первые четыре строки и доступ к 80/443 обязательны.</p>
      <div class="np-grid"><label>Обычная нода · EXIT<textarea name="exit" rows="11" spellcheck="false"></textarea></label>
      <label>Мост · BRIDGE<textarea name="bridge" rows="11" spellcheck="false"></textarea></label></div>
      <p>Порты 2083 и 2096 открывают внешний доступ к панели и подписке. Для моста они добавляются только при установке панели.</p>
      <label><input name="hopping" type="checkbox"> EXIT · Hysteria2 Port Hopping · 20000:30000/udp → 443</label>
      <button type="button" id="np-reset">Восстановить стандартные правила</button></fieldset>
      <fieldset><legend>06 · Подписка 3x-ui</legend>
      <div class="np-grid">
        <div>
          <label><input name="subEnable" type="checkbox"> Включить подписку</label>
          <label><input name="subJsonEnable" type="checkbox"> JSON-подписка</label>
          <label><input name="subEncrypt" type="checkbox"> Кодировать</label>
          <label>Порт подписки<input name="subPort" type="number" min="1" max="65535" required></label>
          <label>Обновление, ч<input name="subUpdates" type="number" min="1" max="525600" required></label>
          <label>Домен прослушивания<input name="subDomain" maxlength="253" placeholder="Авто · домен ноды"></label>
          <p id="np-sub-port"></p>
        </div>
        <div>
          <label><input name="subClashEnable" type="checkbox"> Подписка Clash / Mihomo</label>
          <label><input name="subHwidRejectWithConfig" type="checkbox"> Заменять конфиги при отказе по HWID</label>
          <label><input name="subHwidManualImportOnPage" type="checkbox"> Показывать конфиги для ручного импорта при лимите HWID</label>
          <label><input name="subJsonAlwaysArray" type="checkbox"> Всегда возвращать массив JSON</label>
          <label><input name="subRateLimitEnable" type="checkbox"> Ограничение частоты подписок</label>
          <label>Запросов в минуту<input name="subRateLimit" type="number" min="1" max="1000" required></label>
        </div>
      </div>
      <details><summary>Профиль, DNS и описание подписки</summary>
        <div class="np-grid">
          <label>Профиль маршрутизации JSON<textarea name="subJsonRoutingRules" spellcheck="false" rows="3"></textarea></label>
          <label>DNS-серверы JSON<textarea name="subJsonDns" spellcheck="false" rows="3"></textarea></label>
          <label>Заголовок подписки<input name="subTitle" maxlength="256"></label>
          <label>URL поддержки<input name="subSupportUrl" type="url" maxlength="1024"></label>
        </div>
        <label>Объявление<input name="subAnnounce" maxlength="2048"></label>
      </details>
      <p>Пути URI и JSON URI случайны для каждой ноды. Mux, Final Mask (QUIC Params) и прямое подключение выключены.</p>
      </fieldset>
      <div class="np-head"><span role="status"></span><button class="np-save">Сохранить пресет</button></div></form>
      <details id="np-history"><summary>Журнал установки нод</summary>
      <div class="np-head">
        <strong id="np-count"></strong>
        <div class="np-tools">
          <label>На странице <select id="np-size"><option>20</option><option>30</option><option>50</option></select></label>
          <button type="button" id="np-journal-refresh">Обновить</button>
        </div>
      </div>
      <div class="np-tools">
        <label>Старше <input id="np-days" value="30" inputmode="numeric" maxlength="5" aria-label="Возраст записей в днях"> дн.</label>
        <button type="button" class="np-delete" id="np-older">Удалить за период</button>
        <button type="button" class="np-delete" id="np-clear">Очистить весь журнал</button>
      </div>
      <p>Время местное. Активные сессии защищены от удаления.</p>
      <p role="status" id="np-journal-status"></p>
      <div id="np-journal"></div>
      <nav class="np-tools" aria-label="Страницы журнала">
        <button type="button" id="np-prev">Назад</button><span id="np-page"></span>
        <button type="button" id="np-next">Вперёд</button>
      </nav></details>
      <details><summary>Выделенные DNS-имена</summary><div id="np-dns"></div></details>`;
    const el=s=>box.querySelector(s), form=el('form'), f=form.elements, message=el('[role=status]');
    journalControls(el);
    el('#np-integrations').onclick=()=>switchTab('system');
    el('#np-master').textContent='Мастер · '+data.master+' · автоматически';
    el('#np-status').textContent=Object.entries({'install-log':'Telegram','cloudflare':'Cloudflare','install-proxy':'3proxy'})
      .map(([k,v])=>v+' '+(data.active.includes(k)?'✓':'выключен')).join(' · ');
    for(const [k,v] of Object.entries(p)){
      if(k==='zones') continue;
      if(typeof v==='boolean') f[k].checked=v;
      else f[k].value=Array.isArray(v)?v.join('\n'):v;
    }
    function subscriptionHints(){
      if(!f.subRateLimitEnable.checked && !f.subRateLimit.validity.valid) f.subRateLimit.value=60;
      f.subRateLimit.disabled=!f.subRateLimitEnable.checked;
      const port=f.subPort.value;
      el('#np-sub-port').textContent=port && port!=='2096'
        ? 'Для внешнего доступа проверьте правило allow '+port+'/tcp в UFW и сертификат домена.'
        : 'При смене домена проверьте, что он указан в сертификате ноды.';
    }
    f.subPort.oninput=f.subRateLimitEnable.onchange=subscriptionHints;
    subscriptionHints();
    function zones(list,selected){
      const target=el('#np-zones'); target.replaceChildren();
      for(const z of list){
        const label=document.createElement('label'), check=document.createElement('input');
        Object.assign(check,{type:'checkbox',name:'zone',value:z,checked:selected.includes(z)});
        label.append(check,document.createTextNode(' '+z)); target.append(label);
      }
    }
    zones(p.zones,p.zones);
    const syncTelegram=()=>{f.telegram_direct.disabled=!f.telegram.checked;};
    f.telegram.onchange=syncTelegram;
    syncTelegram();
    el('#np-refresh').onclick=async e=>{
      const button=e.currentTarget; button.disabled=true;
      try{
        const result=await api({op:'zones'});
        zones(result.zones,new FormData(form).getAll('zone'));message.textContent='Список обновлён';
      }catch(err){message.textContent=err.message;message.scrollIntoView({block:'nearest'});}
      finally{button.disabled=false;}
    };
    el('#np-reset').onclick=()=>{ for(const k of ['exit','bridge']) f[k].value=data.defaults[k]; f.hopping.checked=false; };
    for(const row of data.allocations){
      const line=document.createElement('p');
      line.textContent=row.fqdn+' · '+row.ip+' · '+({pending:'Ожидает проверки DNS',created:'Создано, установка не завершена',finished:'Установка завершена'}[row.state]);
      el('#np-dns').append(line);
    }
    if(!data.allocations.length)el('#np-dns').textContent='Имена пока не выделены';
    form.oninput=()=>{form.dataset.dirty='1';};
    form.onsubmit=async e=>{
      e.preventDefault(); el('.np-save').disabled=true;
      const preset={};
      for(const [k,v] of Object.entries(p)){
        preset[k]=k==='zones'?new FormData(form).getAll('zone'):k==='extra'?f.extra.value.split(/[\s,]+/).filter(Boolean):
          typeof v==='number'?Number(f[k].value):typeof v==='boolean'?f[k].checked:f[k].value.trim();
      }
      if(!preset.telegram) preset.telegram_direct=false;
      try{render(await api({op:'save',preset}));el('[role=status]').textContent='Пресет сохранён';}
      catch(err){message.textContent=err.message;}
      finally{el('.np-save').disabled=false;}
    };
  }
})();