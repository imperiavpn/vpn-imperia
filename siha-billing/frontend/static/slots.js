window.SlotControls = (() => {
  const panel=document.querySelector('#slot-settings');
  const units=[
    ['slot_ip_limit','IP на одно устройство',1,100,'Сколько IP одновременно допускается у одного клиента 3x-ui. Ноль не разрешён.'],
    ['slot_profile_hours','Обновление профиля, ч',1,168,'Как часто VPN-приложению предлагается обновлять подписку. Укажите минимум 1 час, не больше срока ключа.'],
    ['slot_rotate_hours','Плановая ротация, ч',1,8760,'При первом обновлении после этого срока устройство получит новый ключ. Ноль не отключает ротацию и недопустим.'],
    ['slot_force_hours','Принудительная ротация, ч',1,8760,'Старый ключ истекает даже если устройство не обновило подписку. Срок должен превышать плановую ротацию.'],
    ['template_minutes','Сверка шаблонов нод, мин',1,1440,'Период опроса 3x-ui для обновления JSON. При сбое сохраняется последняя рабочая версия. Ноль недопустим.'],
    ['traffic_seconds','Сбор трафика, сек',15,3600,'Проверка общего месячного расхода всех устройств. По умолчанию 3600 секунд (1 час). Можно задать от 15 до 3600 секунд. Чем реже проверка, тем больше возможный перерасход.']
  ];
  async function api(route,body){
    const res=await fetch('/admin/api/plans/slots/'+route,{cache:'no-store',signal:AbortSignal.timeout(10000),
      ...(body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{})});
    const v=await res.json();
    if(!res.ok||v.status!=='ok') throw Error(v.msg||'Не удалось выполнить запрос.');
    return v;
  }
  if(panel){
    const get=id=>document.getElementById('slot-'+id);
    const form=get('form'),message=get('message'),save=form.querySelector('button[type=submit]');
    let version=0,timer,busy=false;
    for(const [name,title,min,max,text] of units){
      const input=Object.assign(document.createElement('input'),{name,type:'number',min,max,required:true});
      get('fields').append(AdminHelp.field(title,input,text));
    }
    const warn=e=>{message.textContent=e.message||'Нет ответа от сервера.'};
    async function read(){
      if(busy)return;
      busy=true;
      try{
        const {settings,worker,nodes}=await api('state');
        if(!version){
          version=settings.version;
          for(const [name] of units)form.elements[name].value=settings[name];
          save.disabled=false;
        }
        get('health').textContent=!worker.healthy?'Нет сигнала службы подписок':worker.last_error?'Служба сообщила об ошибке':'Служба подписок работает';
        get('health').style.color=worker.healthy&&!worker.last_error?'#6ee7b7':'#fbbf24';
        get('nodes').replaceChildren(...nodes.map(n=>{
          const el=document.createElement('p');
          const status=n.pending?'Ожидает сверки':n.error?'Ошибка шаблонов':n.checked_at?'Проверено '+ImperiaTime.format(n.checked_at):'Ещё нет сверки';
          el.textContent='#'+n.id+' · Подключений '+n.templates+' · '+status+(n.traffic_error?' · Ошибка статистики':'');
          if(n.error||n.traffic_error)el.style.color='#fbbf24';
          return el;
        }));
      }catch(e){get('health').textContent='Статус службы неизвестен';warn(e)}
      finally{busy=false}
    }
    panel.addEventListener('toggle',()=>{
      clearInterval(timer);
      if(panel.open){read();timer=setInterval(read,5000)}
    });
    form.onsubmit=async e=>{
      e.preventDefault();save.disabled=true;
      try{
        const payload={version};
        for(const [name] of units)payload[name]=Number(form.elements[name].value);
        const data=await api('settings',payload);
        version=data.settings.version;
        message.textContent='Параметры сохранены.';
      }catch(e){warn(e)}finally{save.disabled=false}
    };
    get('refresh').onclick=async e=>{
      const btn=e.currentTarget;btn.disabled=true;
      try{
        const v=await api('refresh',{});
        message.textContent='Поставлено в очередь нод — '+v.queued+'.';
        await read();
      }catch(e){warn(e)}finally{btn.disabled=false}
    };
  }
  function summary(uid,subs){
    const size=b=>new Intl.NumberFormat('ru',{maximumFractionDigits:2}).format(b/1048576)+' МБ';
    return (subs||[]).map(s=>`<div class="py-2"><b>Подписка #${s.id} · ${size(s.bytes)}</b>
    ${s.slots.map(z=>`<div class="py-2">Устройство №${z.slot_num} · ${size(z.bytes)} · поколение ${z.generation}
      · готово ${z.ready} · в очереди ${z.pending} · ошибок ${z.failed}
      <button class="text-blue-400" onclick="SlotControls.rotate(${uid},${s.id},${z.id},${z.generation})">Обновить ключ</button></div>`).join('')}
    ${s.slots.length?`<button class="text-amber-300" onclick="SlotControls.rotate(${uid},${s.id})">Обновить все ключи подписки</button>`:' · Нет активных устройств'}</div>`).join('');
  }
  async function rotate(uid,sid,slot,generation){
    if(!confirm(slot?'Обновить ключ одного устройства?':'Обновить все ключи подписки #'+sid+'?'))return;
    try{await api('rotate',{uid,sid,slot,generation,all:!slot});await openUserDetail(uid)}
    catch(e){alert(e.message)}
  }
  return {summary,rotate};
})();
