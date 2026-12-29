// Кабинет и Mini App используют один серверный расчёт.
async function openTopupModal() {
  openModal('topup-modal');
  const box=document.getElementById('billing-account');
  const msg=document.getElementById('billing-message');
  const submit=document.getElementById('topup-submit');
  submit.disabled=true;
  msg.textContent='Загрузка…';
  box.replaceChildren();
  const api=async(action,body={})=>{
    const response=await fetch('/api/billing/'+action,{method:'POST',headers:{'Content-Type':'application/json'},
      signal:AbortSignal.timeout(38000),body:JSON.stringify({token:CABINET_TOKEN,...body})});
    const result=await response.json();
    if (!response.ok||result.status!=='ok') throw Error(result.msg||'Не удалось выполнить операцию.');
    return result;
  };
  function add(tag,text) {
    const n=document.createElement(tag);n.textContent=text;
    if (['button','input','select'].includes(tag)) n.className='w-full bg-gray-700 text-white rounded-xl p-3 my-2';
    box.append(n);return n;
  }
  try {
    const profile=await api('account'), account=profile.account;
    msg.textContent='';
    add('p','Реферальные средства · '+account.available+' ₽ · в резерве '+account.reserved+' ₽');
    if (Number(account.debt)) add('p','К погашению из будущих начислений '+account.debt+' ₽');
    const choices=[];
    for(const plan of profile.plans) {
      for(const [tier,price] of Object.entries(plan.price_tiers)) {
        choices.push([plan.name+' · '+plan.duration_days+' дн. · устройств '+tier+' · '+price+' ₽',
          {operation:'grant',plan_id:plan.id,tier:Number(tier)},price]);
      }
    }
    if(account.trial_enabled&&!account.trial_granted&&Number(account.trial_price)>0)
      choices.push(['Пробный доступ · '+account.trial_days+' дн. · '+account.trial_price+' ₽',{operation:'trial'},account.trial_price]);
    for (const sub of profile.subscriptions.filter(s=>!s.is_trial)) {
      const prefix='#'+sub.id+' '+sub.name+' · ';
      const plan=profile.plans.find(p=>p.id===sub.plan_id);
      const n=sub.next_tier||sub.last_tier||sub.tier;
      if(plan?.price_tiers[n]) choices.push([prefix+'Продлить · '+plan.price_tiers[n]+' ₽',{operation:'renew',sid:sub.id},plan.price_tiers[n]]);
      if (Date.parse(sub.paid_until)>Date.now()) for(const tier of sub.tiers.filter(t=>t>sub.tier))
        choices.push([prefix+'Увеличить до '+tier+' устр.',{operation:'upgrade',tier,sid:sub.id}]);
    }
    if (choices.length) {
      const select=add('select','');
      select.setAttribute('aria-label','Покупка или продление');
      choices.forEach(([text],i)=>select.add(new Option(text,i)));
      const label=add('label','Списать с реферального баланса, ₽');
      const spend=add('input','');
      Object.assign(spend,{id:'billing-spend',type:'number',step:'0.01',min:'0',max:account.available,value:'0',
        disabled:!account.spend||!Number(account.available)});
      label.htmlFor=spend.id;
      let serial=0,requestId;
      select.onchange=async()=>{
        const id=++serial;
        submit.disabled=true;
        const [,action,cost]=choices[select.selectedIndex];
        requestId=crypto.randomUUID();
        try {
          const value=cost??(await api('quote',action)).amount;
          if(id!==serial)return;
          spend.max=Math.min(Number(account.available),Number(value));spend.value='0';
          submit.textContent='Оплатить · '+value+' ₽';
          submit.disabled=!profile.providers_enabled||PAY_HIDE;
          msg.textContent=PAY_HIDE?'Оплата доступна на сайте.':!profile.providers_enabled?'Оплата сейчас отключена.':'';
        } catch(e) {if(id===serial)msg.textContent=e.message;}
      };
      spend.oninput=()=>{requestId=crypto.randomUUID();};
      renderPayMethods();
      submit.onclick=async()=>{
        if(!spend.reportValidity())return;
        submit.disabled=true;
        try {
          const {order}=await api('create',{...choices[select.selectedIndex][1],
            request_id:requestId,referral:spend.value||'0',method:PAY_METHOD||null});
          msg.textContent='Заказ '+order.id+' · '+order.status;
          if(order.payment_url) openPaymentUrl(order.payment_url);
        } catch(e) {msg.textContent=e.message;submit.disabled=false;}
      };
      await select.onchange();
    } else submit.textContent='Нет доступных тарифов';
    if (profile.orders?.length) add('h3','Последние заказы');
    for (const order of profile.orders||[]) {
      const names={creating:'Создаётся',pending:'Ожидает оплаты',unknown:'На сверке',review:'На проверке',
        confirmed:'Оплачен',expired:'Истёк',failed:'Ошибка создания',canceled:'Отменён',disputed:'Спор',
        refunded:'Возврат',chargebacked:'Чарджбэк'};
      add('p',order.id.slice(0,8)+' · '+order.total+' ₽ · '+(names[order.status]||order.status));
      if (order.payment_url && !PAY_HIDE && profile.providers_enabled)
        add('button','Перейти к оплате').onclick=()=>openPaymentUrl(order.payment_url);
    }
    add('h3','Розыгрыши');
    add('p','Остаток для накопления · '+profile.balance+' ₽');
    if(account.restricted)add('p','Участие ограничено.');
    const phone=add('input','');
    Object.assign(phone,{type:'tel',placeholder:'Телефон с кодом страны',value:account.phone||''});
    phone.setAttribute('aria-label','Телефон для розыгрыша');
    const save=add('button','Сохранить телефон');
    save.onclick=async()=>{
      save.disabled=true;
      try {
        const res=await api('phone',{phone:phone.value});
        if (!res.saved) phone.value=account.phone||'';
        else account.phone=phone.value;
        msg.textContent=res.msg;
      } catch(e){msg.textContent=e.message;}
      finally {save.disabled=false;}
    };
    for(const d of profile.draws)
      add('p','№'+d.id+' '+d.name+' · билетов '+d.tickets+(d.numbers?' · № '+d.numbers.join(', '):''));
  } catch(e){msg.textContent=e.message;}
}
