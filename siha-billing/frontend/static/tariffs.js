// Клиенты → Тарифы. Раздел работает с существующими пулами только по ID.
window.loadPlans = (() => {
  const root = document.getElementById('tariffs');
  const get = id => document.getElementById(id);
  const editor = get('tf-editor'), form = get('tf-form'), rows = get('tf-tiers');
  const trialForm = get('tf-trial-form'), trialSwitch = get('tf-trial-switch');
  const confirmation = get('tf-confirm'), list = get('plans-list');
  const plural = new Intl.PluralRules('ru');
  const currency = new Intl.NumberFormat('ru-RU', {maximumFractionDigits: 2});
  const price = value => currency.format(value) + ' руб.';
  function quantity(value, one, few, many) {
    return value + ' ' + ({one, few, many}[plural.select(value)] || many);
  }
  const days = value => quantity(value, 'день', 'дня', 'дней');
  const devices = value => quantity(value, 'устройство', 'устройства', 'устройств');
  const tickets = value => quantity(value, 'билет', 'билета', 'билетов');
  let pools = new Map(), trial = null, editing = null, deleting = null;
  let generation = 0, trialInitialPrice;

  function element(tag, text, cls) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }
  function button(label, fn, cls) {
    const b = element('button', label, cls);
    b.type = 'button';
    b.onclick = fn;
    return b;
  }
  function notice(text, error = false) {
    const n = get('tf-notice');
    n.textContent = text;
    n.classList.toggle('tf-error', error);
  }
  async function api(route = '', payload) {
    const res = await fetch('/admin/api/plans' + route, payload ? {
      method:'POST', signal:AbortSignal.timeout(18000), headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)
    } : {cache:'no-store',signal:AbortSignal.timeout(12000)});
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.status !== 'ok') throw Error(data.msg || 'Не удалось выполнить запрос. Повторите попытку.');
    return data;
  }
  async function save(target, control, route, payload, success) {
    const msg = target?.querySelector('[role=alert]');
    if (msg) msg.textContent = '';
    control.disabled = true;
    try {
      await api(route, payload);
      if (target === trialForm) hideTrial();
      if (target === editor || target === confirmation) target.close();
      await refresh(success);
    } catch (e) {
      if (msg) { msg.textContent = e.message; msg.scrollIntoView({block:'nearest'}); }
      else notice(e.message, true);
    } finally { control.disabled = false; }
  }

  function poolNames(ids) {
    return ids.map(id => pools.get(id)).join(', ') || 'Пулы не выбраны';
  }
  function picker(target, selected) {
    const box = target.querySelector('.tf-pool-list');
    box.replaceChildren();
    for (const [id, name] of pools) {
      const label = element('label');
      const check = document.createElement('input');
      Object.assign(check, {type:'checkbox', name:'pool_ids', value:id, checked:selected.includes(id)});
      label.append(check, document.createTextNode(name));
      box.append(label);
    }
    const note = element('p', pools.size ? 'Без пула доступ к серверам не выдаётся.' :
      'Пулов пока нет. Можно сохранить настройки и привязать пулы позже.', 'tf-hint');
    const sync = () => { note.hidden = Boolean(box.querySelector('input:checked')); };
    box.append(note); box.onchange = sync; sync();
  }
  const chosen = target => new FormData(target).getAll('pool_ids').map(Number);

  function switchState(control, active) {
    control.setAttribute('aria-checked', String(active));
    control.textContent = active ? 'Включён' : 'Выключен';
  }
  function hideTrial() {
    trialForm.hidden = true;
    get('tf-trial-edit').setAttribute('aria-expanded', 'false');
    get('tf-trial-edit').textContent = 'Настроить';
    switchState(trialSwitch, Boolean(trial?.enabled));
  }
  function editTrial(enabled) {
    trialForm.hidden = false;
    get('tf-trial-edit').setAttribute('aria-expanded', 'true');
    get('tf-trial-edit').textContent = 'Свернуть';
    switchState(trialSwitch, enabled);
    trialForm.querySelector('[role=alert]').textContent = '';
    trialForm.elements.duration_days.value = trial?.duration_days ?? '';
    trialForm.elements.price.value = trial?.price ?? trialInitialPrice;
    trialForm.elements.device_limit.value = trial?.device_limit ?? '';
    picker(trialForm, trial?.pool_ids ?? []);
    trialForm.elements.duration_days.focus();
  }
  get('tf-trial-edit').onclick = () => trialForm.hidden ? editTrial(Boolean(trial?.enabled)) : hideTrial();
  trialForm.querySelector('[data-cancel]').onclick = hideTrial;
  trialSwitch.onclick = () => {
    const enabled = trialSwitch.getAttribute('aria-checked') !== 'true';
    if (!trialForm.hidden) switchState(trialSwitch, enabled);
    else if (!trial) editTrial(true);
    else save(null, trialSwitch, '/trial', {...trial, enabled}, enabled ? 'Пробный доступ включён.' : 'Пробный доступ выключен.');
  };
  trialForm.onsubmit = e => {
    e.preventDefault();
    const f = trialForm.elements;
    save(trialForm, trialForm.querySelector('[type=submit]'), '/trial', {
      enabled:trialSwitch.getAttribute('aria-checked') === 'true',
      duration_days:f.duration_days.valueAsNumber, device_limit:f.device_limit.valueAsNumber,
      price:f.price.value, pool_ids:chosen(trialForm)
    }, 'Настройки пробного доступа сохранены.');
  };

  function updateRows() {
    [...rows.children].forEach((row, i) => {
      const b = row.querySelector('.tf-close');
      b.disabled = rows.childElementCount === 1;
      b.setAttribute('aria-label', 'Удалить вариант ' + (i + 1));
      row.querySelector('input').setCustomValidity('');
    });
  }
  const tierHelp = {
    devices: 'Это вариант тарифа (тир). Укажите, сколько устройств можно привязать за эту цену. Минимум 1. Для другого лимита добавьте вариант. Повторять число устройств нельзя.',
    price: 'Полная цена варианта за весь срок, а не за день или за одно устройство. Укажите сумму больше 0 ₽. Бесплатный доступ настраивается в пробном периоде.',
    tier_gb: 'Лимит всех устройств за месяц UTC. Пусто или 0 — лимит тарифа, затем общий лимит из настроек подписок.'
  };
  function addTier(tier = {}) {
    const row = element('div', undefined, 'tf-tier');
    for (const [name, text] of [['devices','Устройства'],['price','Цена, ₽'],['tier_gb','ГБ в месяц']]) {
      const input = document.createElement('input');
      const quota = name === 'tier_gb';
      Object.assign(input,{name, required:!quota, value:tier[quota ? 'data_quota_gb' : name] ?? ''});
      if (name === 'devices') Object.assign(input,{type:'number',min:1,max:2147483647});
      else Object.assign(input,{type:'text',inputMode:'decimal',placeholder:quota ? 'Общий' : '0,00'});
      row.append(AdminHelp.field(text, input, tierHelp[name]));
    }
    row.append(button('×', () => { row.remove(); updateRows(); }, 'tf-close'));
    rows.append(row); updateRows(); return row;
  }
  rows.oninput = updateRows;
  get('tf-add-tier').onclick = () => addTier().querySelector('input').focus();
  function openEditor(item) {
    editing = item?.id ?? null;
    get('tf-title').textContent = item ? 'Изменить тариф' : 'Новый тариф';
    form.querySelector('[role=alert]').textContent = '';
    form.reset();
    for (const key of ['name','description','duration_days','base_tickets','sort_order','data_quota_gb']) {
      if (item) form.elements[key].value = item[key] ?? '';
    }
    form.elements.is_active.checked = item?.is_active ?? true;
    form.elements.is_private.checked = Boolean(item?.is_private);
    rows.replaceChildren();
    (item?.tiers || [{}]).forEach(addTier);
    picker(form, item?.pool_ids ?? []);
    editor.showModal();
    form.querySelector('.tf-fields').scrollTop = 0;
  }
  get('tf-add').onclick = () => openEditor(null);
  root.querySelectorAll('dialog [data-cancel]').forEach(b => b.onclick = () => b.closest('dialog').close());
  form.onsubmit = e => {
    e.preventDefault();
    const f = form.elements, tiers = [], seen = new Set();
    for (const row of rows.children) {
      const count = row.querySelector('[name=devices]');
      const n = count.valueAsNumber;
      if (seen.has(n)) {
        count.setCustomValidity('Такое количество устройств уже указано.');
        count.reportValidity(); return;
      }
      seen.add(n);
      tiers.push({devices:n, price:row.querySelector('[name=price]').value,
                  data_quota_gb:row.querySelector('[name=tier_gb]').value.trim()});
    }
    save(editor, form.querySelector('[type=submit]'), '/save', {
      id:editing, name:f.namedItem('name').value.trim(), description:f.description.value.trim(),
      is_active:f.is_active.checked, is_private:f.is_private.checked,
      data_quota_gb:f.data_quota_gb.value.trim(), sort_order:f.sort_order.valueAsNumber,
      duration_days:f.duration_days.valueAsNumber, base_tickets:f.base_tickets.valueAsNumber,
      pool_ids:chosen(form), tiers
    }, editing ? 'Тариф обновлён.' : 'Тариф создан.');
  };
  get('tf-delete').onclick = () => save(confirmation, get('tf-delete'), '/delete', {id:deleting}, 'Тариф удалён.');

  function planCard(item) {
    const card = element('article',undefined,'tf-card');
    const head = element('div',undefined,'tf-bar'), title = element('div',undefined,'tf-title');
    title.append(element('small','#' + item.id),element('h3',item.name));
    if (item.is_private) title.append(element('span','Приватный','tf-private'));
    const actions = element('div',undefined,'tf-actions');
    head.append(title,actions); card.append(head);
    if (item.duration_days == null) {
      card.append(element('p','Тариф прежнего формата. Условия сохранены без изменений.'));
      return card;
    }
    const toggle = button('', () => save(null,toggle,'/toggle',{id:item.id},'Статус обновлён.'));
    toggle.setAttribute('role','switch');toggle.setAttribute('aria-label','Активность тарифа ' + item.name);
    switchState(toggle,item.is_active);
    const availability = element('div');
    availability.append(toggle);
    AdminHelp.mount(availability, form.elements.is_active.closest('[data-admin-help]').dataset.adminHelp);
    actions.append(availability,button('Изменить',()=>openEditor(item)),button('Удалить',()=>{
      deleting = item.id;
      get('tf-confirm-text').textContent = 'Тариф «' + item.name + '» и его варианты цен будут удалены. Сами пулы сохранятся.';
      confirmation.querySelector('[role=alert]').textContent = '';
      confirmation.showModal();
    },'tf-danger'));
    if (item.description) card.append(element('p',item.description,'tf-desc'));
    const facts = element('div',undefined,'tf-facts');
    facts.append(element('strong',days(item.duration_days)),element('span',item.data_quota_gb ?
      currency.format(item.data_quota_gb) + ' ГБ в месяц' : 'Лимит из настроек подписок'),element('span',tickets(item.base_tickets)),
                 element('span','Порядок ' + item.sort_order));
    const prices = element('div',undefined,'tf-prices');
    for (const tier of item.tiers) {
      const cell = element('div');
      cell.append(element('span',devices(tier.devices)),element('strong',price(tier.price)));
      if (tier.data_quota_gb) cell.append(element('span',currency.format(tier.data_quota_gb) + ' ГБ'));
      prices.append(cell);
    }
    card.append(facts,prices,element('p',item.pool_ids.length ? 'Пулы · ' + poolNames(item.pool_ids) : 'Пулы не выбраны',item.pool_ids.length ? '' : 'tf-hint'));
    return card;
  }
  const settingsForm = get('tf-billing'), lookup = get('tf-lookup'), decision = get('tf-decision');
  const ownerBox = get('tf-owner'), accessList = get('tf-access-list');
  const accessMsg = get('tf-access-notice');
  const actions = {grant:'Выдать вручную', trial:'Выдать триал', renew:'Продлить вручную',
    upgrade:'Увеличить лимит', down:'Понизить при продлении', cancel_down:'Отменить понижение'};
  const states = {pending:'Синхронизация',ready:'Доступ выдан',partial:'Частичный сбой',
                  error:'Ошибка синхронизации',disabled:'Доступ отключён'};
  let version, offers = [], ownerId = null, lookupGeneration = 0;
  const settingsSubmit = settingsForm.querySelector('[type=submit]');
  const pause = settingsForm.elements.promo_cooldown_seconds;
  function describePause() {
    const seconds = pause.valueAsNumber, output = get('tf-pause-value');
    if (!pause.validity.valid) {
      output.value = 'Укажите целое число секунд от 0 до '+pause.max+'.';
      return;
    }
    const parts = [[Math.floor(seconds/86400),'дн.'],[Math.floor(seconds/3600)%24,'ч'],
                   [Math.floor(seconds/60)%60,'мин'],[seconds%60,'сек']];
    const duration = parts.filter(([n])=>n).map(([n,unit])=>n+' '+unit).join(' ');
    output.value = seconds === 0 ? 'Пауза отключена' : seconds < 60 ? duration : seconds+' сек = '+duration;
  }
  pause.addEventListener('input', describePause);
  function showSettings(data) {
    version = data.settings.version;
    for (const [k,v] of Object.entries(data.settings)) {
      const field = settingsForm.elements.namedItem(k);
      if (!field) continue;
      if (field.type==='checkbox') field.checked = v;
      else field.value = v;
    }
    describePause();
    settingsSubmit.disabled = false;
    offers = data.items.filter(x=>x.is_active && x.tiers?.length);
  }
  settingsForm.onsubmit = async ev => {
    ev.preventDefault();
    const payload={version};
    for (const el of settingsForm.querySelectorAll('select')) payload[el.name]=el.value;
    for (const el of settingsForm.querySelectorAll('input')) {
      payload[el.name]=el.type==='checkbox'?el.checked:
        el.step==='0.01'?el.value:Number(el.value);
    }
    await save(settingsForm,settingsSubmit,'/settings',payload,'Настройки биллинга сохранены.');
  };
  function say(message, failed=false) {
    accessMsg.classList.toggle('tf-error',failed);
    accessMsg.textContent=message;
  }
  function select(line, caption, help) {
    const select=element('select');
    line.append(AdminHelp.field(caption, select, help));
    return select;
  }
  const opts = (field, values) => field.replaceChildren(...values.map(([id,text])=>new Option(text,id)));
  async function ask(operation, args, description, slots=[]) {
    const payload={uid:ownerId, request_id:crypto.randomUUID(), operation,...args};
    const apply=get('tf-apply'), alert=decision.querySelector('[role=alert]');
    get('tf-decision-title').textContent=actions[operation]+' · #'+ownerId;
    alert.textContent='';
    if (operation==='upgrade') {
      try {
        const {result}=await api('/subscriptions',{...payload,operation:'quote'});
        if (result.revision!==args.revision) throw Error('Подписка изменилась. Обновите список.');
        description+='\nДоплата на момент расчёта — '+price(result.amount)+'. Срок сохранится.';
      } catch(e) { say(e.message,true); return; }
    }
    if (payload.uid!==ownerId || decision.open) return;
    if (['grant','renew','upgrade'].includes(operation)) description+='\nРучная операция без оплаты и начислений.';
    const preserve=get('tf-preserve');
    preserve.replaceChildren();
    if (operation==='down' && slots.length>args.tier) {
      description+='\nВыберите устройства, которые останутся после продления. По умолчанию сохраняются первые привязанные.';
      slots.forEach((s,i)=>{
        const input=element('input');
        Object.assign(input,{type:'checkbox',value:s.key,checked:i<args.tier});
        const slot=AdminHelp.field((i+1)+'. '+s.name,input,
          'Отмеченное устройство сохранит доступ при продлении. Снимите галочку, если вместо него хотите оставить другое устройство.');
        slot.className='tf-active';
        preserve.append(slot);
      });
    }
    get('tf-decision-text').textContent=description;
    apply.disabled=false;
    apply.onclick=async()=>{
      if (preserve.childElementCount) {
        payload.keep=[...preserve.querySelectorAll('input:checked')].map(x=>x.value);
        if (payload.keep.length!==args.tier) {alert.textContent='Выберите '+devices(args.tier)+'.';return;}
      }
      apply.disabled=true;
      try {
        const {result}=await api('/subscriptions',payload);
        decision.close();
        await lookupOwner('Сохранено · подписка #'+result.id+
          (result.scheduled?' · новый период с '+ImperiaTime.format(result.start):''));
      } catch(e) { alert.textContent=e.message;apply.disabled=false; }
    };
    decision.showModal();
  }
  function renderOwner(data) {
    const u=data.user;
    ownerBox.append(element('h3','#'+u.user_id+' · '+(u.login||u.username||'Клиент')));
    const line=element('div',undefined,'tf-line');
    if (offers.length) {
      const plan=select(line,'Тариф','Для ручной выдачи доступны активные тарифы, включая приватные. Клиент получит отдельную подписку без списания денег.');
      const tier=select(line,'Лимит и цена','Выберите число устройств. Цена показана за весь период для справки. Ручная выдача не создаёт платёж.');
      opts(plan,offers.map(p=>[p.id,p.name+' · '+days(p.duration_days)+(p.is_private?' · приватный':'')]));
      plan.onchange=()=>opts(tier,offers.find(x=>x.id===Number(plan.value)).tiers.map(t=>
        [t.devices,devices(t.devices)+' · '+price(t.price)]));
      plan.onchange();
      line.append(button(actions.grant,()=>ask('grant',{plan_id:Number(plan.value),tier:Number(tier.value)},
        plan.selectedOptions[0].text+' · '+tier.selectedOptions[0].text),'tf-primary'));
    }
    if (trial?.enabled && !u.trial_granted) {
      if (Number(trial.price)===0) line.append(button(actions.trial,()=>ask('trial',{},
        days(trial.duration_days)+' · '+devices(trial.device_limit)+' · '+poolNames(trial.pool_ids))));
      else line.append(element('small','Платный триал · '+price(trial.price)+' · требуется оплата'));
    } else if (u.trial_granted) line.append(element('small','Триал использован'));
    ownerBox.append(line);
    if (!data.items.length) accessList.append(element('p','Подписок пока нет.'));
    for (const s of data.items) {
      const box=element('article');
      const status=s.expired?'Истекла':s.term_blocked?'Лимит ГБ исчерпан':s.is_paused?'Пауза':'Действует';
      const identity='#'+s.id+' · '+s.name;
      box.append(element('h3',identity+' · '+devices(s.tier)),
        element('p',status+' до '+ImperiaTime.format(s.paid_until)+' · '+poolNames(s.pools)),
        element('p',s.quota_gb ? currency.format(s.term_used_bytes/1024**3)+' / '+currency.format(s.quota_gb)+' ГБ'+(s.terms_monthly?' за месяц':''):'Безлимит'),
        element('p',states[s.sync_state]||s.sync_state));
      if (s.ends_at!==s.paid_until) box.append(element('p','Текущий период до '+ImperiaTime.format(s.ends_at)));
      for (const [id,err] of Object.entries(s.sync_errors)) box.append(element('p',
        (id==='worker'?'Очередь':'Нода #'+id)+' · '+err,'tf-error'));
      const args={sid:s.id,revision:s.revision};
      if (!s.is_trial) {
        const next=s.next_tier||s.last_tier||s.tier;
        const offer=offers.find(p=>p.id===s.plan_id);
        const t=offer?.tiers.find(t=>t.devices===next);
        const bar=element('div',undefined,'tf-line');
        if (s.next_tier) {
          box.append(element('p','При следующем продлении — '+devices(next)));
          bar.append(button(actions.cancel_down,()=>ask('cancel_down',args,identity)));
        }
        if (t) bar.append(button(actions.renew,()=>ask('renew',args,
          identity+' · +'+days(offer.duration_days)+' · '+devices(next)+' · '+price(t.price))));
        if (!s.expired) {
          const tiers=[...new Set([...s.tiers.filter(n=>n>s.tier),
            ...(offer?.tiers||[]).map(t=>t.devices).filter(n=>n<s.tier)])].sort((a,b)=>a-b);
          if (tiers.length) {
            const field=select(bar,'Изменить лимит','Увеличение действует сразу, срок подписки сохраняется. Сначала можно посмотреть доплату. Уменьшение вступит в силу при следующем продлении.');
            opts(field,tiers.map(n=>[n,devices(n)]));
            const btn=button('',()=>{
              const tier=Number(field.value), op=tier>s.tier?'upgrade':'down';
              ask(op,{...args,tier},identity+' → '+devices(tier)+(op==='down'?
                '\nТекущие слоты сохранятся до конца оплаченного срока.':''),s.slots);
            });
            field.onchange=()=>{btn.textContent=Number(field.value)>s.tier?'Рассчитать доплату':actions.down;};
            field.onchange();bar.append(btn);
          }
        }
        box.append(bar);
      }
      accessList.append(box);
    }
  }
  async function lookupOwner(message='') {
    const id=++lookupGeneration;
    const uid=Number(lookup.elements.uid.value);
    ownerId=null; ownerBox.replaceChildren(); accessList.replaceChildren();
    if (!Number.isSafeInteger(uid)||uid<1) {say('Проверьте ID клиента.',true);return;}
    say('Загрузка…');
    try {
      const data=await api('/subscriptions/'+uid);
      if (id!==lookupGeneration) return;
      ownerId=uid; renderOwner(data); say(message);
    } catch(e) {if(id===lookupGeneration) say(e.message,true);}
  }
  lookup.onsubmit=ev=>{ev.preventDefault();lookupOwner();};
  lookup.elements.uid.oninput=()=>{lookupGeneration++;ownerId=null;ownerBox.replaceChildren();accessList.replaceChildren();say('');};
  window.openTermSubscriptions=uid=>{
    closeModal();
    lookup.elements.uid.value=uid;
    get('tf-access').open=true;
    switchTab('plans');
    get('tf-access').scrollIntoView({block:'start'});
  };
  async function refresh(message='') {
    const current = ++generation;
    notice('Загрузка…');
    try {
      const data = await api();
      if (current !== generation) return;
      pools = new Map(data.pools.map(p=>[p.id,p.name]));
      trial = data.trial;
      trialInitialPrice=data.trial_initial_price;
      showSettings(data);
      if (get('tf-access').open && lookup.elements.uid.value) await lookupOwner();
      if (trialForm.hidden) hideTrial();
      get('tf-trial').hidden = false;
      get('tf-trial-summary').textContent = trial ?
        [days(trial.duration_days),Number(trial.price) === 0 ? 'Бесплатно' : price(trial.price),
          devices(trial.device_limit),poolNames(trial.pool_ids)].join(' · ') :
        'Укажите срок, цену, лимит устройств и пулы.';
      get('tf-count').textContent = data.items.length;
      get('tf-add').disabled = false;
      list.replaceChildren(...data.items.map(planCard));
      if (!data.items.length) {
        const empty=element('div',undefined,'tf-empty');
        empty.append(element('h3','Тарифов пока нет'),element('p','Создайте первый тариф и задайте цены для разного количества устройств.'));
        list.append(empty);
      }
      notice(message);
    } catch (error) {
      if (current !== generation) return;
      notice(error.message,true);
      get('tf-notice').append(button('Обновить',()=>refresh()));
    }
  }
  return () => { hideTrial(); return refresh(); };
})();
