// No tokens in local storage, URLs of our site or browser history.
function openAccountMerge(askEmail = false) {
  document.getElementById('settings-menu')?.classList.add('hidden');
  if (typeof closeModals === 'function') closeModals();
  document.querySelector('#account-merge')?.close();
  const dialog = document.createElement('dialog');
  dialog.id = 'account-merge';
  dialog.setAttribute('aria-labelledby','merge-title');
  dialog.innerHTML = `
    <style>
    #account-merge{box-sizing:border-box;width:min(440px,calc(100vw - 24px));max-height:90dvh;overflow:auto;
      margin:auto;border:1px solid #39475d;border-radius:20px;padding:20px;color:#e5edf8;
      background:#111b2b;color-scheme:dark;font:15px/1.45 system-ui;overflow-wrap:anywhere}
    #account-merge::backdrop{background:#030712bf}
    #account-merge h2{font-size:19px;line-height:1.25;font-weight:650;margin:0 32px 16px 0}
    #account-merge p{margin:8px 0;color:#c2d0e3}
    #account-merge label{display:block;color:#cedbf0;margin:12px 0}
    #account-merge :is(input,select,button,a){display:block;font:inherit;width:100%;box-sizing:border-box;
      min-height:44px;margin:6px 0;border-radius:10px;padding:9px 12px;color:inherit;
      background:#1b2b43;border:1px solid #3c5371}
    #account-merge :is(input,select){font-size:16px;min-width:0}
    #account-merge [type=submit]{background:#255fca;color:white;border:0;font-weight:600}
    #account-merge [type=submit]:disabled{opacity:.55}
    #account-merge [type=button]{position:absolute;right:9px;top:3px;width:40px;
       min-height:40px;padding:0;background:transparent;border:none;font-size:23px}
    #account-merge [role=alert]{color:#ffb591}
    #account-merge .merge-line{border-bottom:1px solid #324259;padding:8px 0}
    #account-merge button{cursor:pointer}
    </style>
    <h2 id="merge-title">Telegram и почта</h2>
    <button type="button" aria-label="Закрыть">×</button>
    <form><div></div><p role="alert"></p><button type="submit">Получить код на почту</button></form>`;
  const form=dialog.querySelector('form'), content=form.querySelector('div');
  const alert=form.querySelector('[role=alert]'), submit=form.querySelector('button');
  let step='begin', request_id, revision, busy=false;
  const abort=new AbortController();
  dialog.querySelector('[type=button]').onclick=()=>dialog.close();
  dialog.onclose=()=>{abort.abort();dialog.remove();};
  const add=(tag,text,parent=content)=>{
    const el=document.createElement(tag);el.textContent=text;parent.append(el);return el;
  };
  function field(label,name,type='text'){
    const el=add('input','',add('label',label));
    el.name=name;el.type=type;el.required=true;
    if(name==='otp'){el.inputMode='numeric';el.pattern='[0-9]{8}';el.maxLength=8;el.autocomplete='one-time-code';}
    return el;
  }
  add('p','Подтвердите почту и личный чат с ботом. На оба шага есть 10 минут. До вашего подтверждения аккаунты останутся раздельными.');
  if(askEmail) field('Подтверждённая почта второго аккаунта','email','email');
  function render(next,button){
    content.replaceChildren();step=next;submit.textContent=button;dialog.scrollTop=0;
  }
  function preview(data){
    const r=data.report;
    render('confirm',r.source?'Объединить аккаунты':'Привязать Telegram');
    revision=data.revision;
    add('strong',r.source?'Проверьте результат объединения':'Проверьте привязку');
    add('p','Telegram ID '+r.telegram+' · итоговый кабинет №'+r.kept);
    add('p','Активных подписок: '+r.subscriptions.length+'. Сроки и ссылки сохранятся.');
    for(const sub of r.subscriptions){
      const date=new Intl.DateTimeFormat('ru-RU',{dateStyle:'medium',timeStyle:'short'}).format(new Date(sub.paid_until));
      add('div','#'+sub.id+' · '+sub.name+' · до '+date+' · устройств: '+sub.tier+
          (sub.quota_gb?' · '+sub.quota_gb+' ГБ':' · безлимит')).className='merge-line';
    }
    add('p','Заказов: '+r.orders+' · оплат: '+r.payments+' · билетов: '+r.tickets+' · остаток: '+r.carry+' ₽');
    add('p','Реферальные средства: '+r.available+' ₽ · в резерве: '+r.reserved+' ₽ · долг: '+r.debt+' ₽');
    if(r.trial_used) add('p','Пробный доступ уже использован.');
    if(r.phone_options.length>1){
      const select=add('select','',add('label','Основной телефон для розыгрышей'));
      select.name='phone';select.required=true;
      select.add(new Option('Выберите номер',''));
      for(const value of r.phone_options)select.add(new Option(value,value));
    }else if(r.phone_options.length) add('p','Телефон: '+r.phone_options[0]);
    if(r.blocked||r.restricted) add('p','Действующие ограничения обоих аккаунтов сохранятся. Смена номера их не снимает.');
    add('p','Объединение необратимо. На всех устройствах потребуется войти заново.');
  }
  form.onsubmit=async event=>{
    event.preventDefault();
    if(busy)return;
    const payload={request_id,revision,...Object.fromEntries(new FormData(form))};
    busy=true;submit.disabled=true;alert.textContent='';
    try{
      const response=await fetch('/api/auth/merge/'+step,{method:'POST',cache:'no-store',
        headers:{'Content-Type':'application/json'},body:JSON.stringify(payload),
        signal:AbortSignal.any([abort.signal,AbortSignal.timeout(30000)])});
      const data=await response.json();
      if(!response.ok||data.status!=='ok'){
        if(step==='confirm'&&response.status===409){
          render('preview','Обновить предварительный просмотр');
        }
        throw Error(data.msg||'Проверьте введённые данные.');
      }
      if(step==='begin'){
        request_id=data.request_id;
        render('email','Подтвердить почту');field('Код из письма · 8 цифр','otp').focus();
      }else if(step==='email'){
        render('telegram','Проверить и показать результат');
        add('p','Откройте нужный аккаунт Telegram и нажмите «Старт». Вернитесь сюда с кодом из личного чата.');
        const a=add('a','Получить код в Telegram');a.href=data.tg_url;a.target='_blank';a.rel='noopener noreferrer';
        const copy=add('details','');add('summary','Ввести команду в боте вручную',copy);
        const cmd=add('input','',copy);cmd.readOnly=true;cmd.value=data.attach_cmd;cmd.onclick=()=>cmd.select();
        field('Код от бота · 8 цифр','otp');
      }else if(step==='confirm'){
        render('done','Войти заново');
        add('p','Готово. Для продолжения войдите через почту или Telegram.');
        submit.type='button';submit.style.cssText='position:static;width:100%;background:#255fca;font-size:16px';
        submit.onclick=()=>location.replace('/');
      }else preview(data);
    }catch(error){if(!abort.signal.aborted)alert.textContent=error.message||'Запрос не выполнен.';}
    finally{submit.disabled=false;busy=false;}
  };
  document.body.append(dialog);dialog.showModal();
}
