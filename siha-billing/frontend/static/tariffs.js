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
  let generation = 0;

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
      method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)
    } : {cache:'no-store'});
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
    trialForm.elements.price.value = trial?.price ?? '0';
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
      const b = row.querySelector('button');
      b.disabled = rows.childElementCount === 1;
      b.setAttribute('aria-label', 'Удалить вариант ' + (i + 1));
      row.querySelector('input').setCustomValidity('');
    });
  }
  function addTier(tier = {}) {
    const row = element('div', undefined, 'tf-tier');
    for (const [name, text] of [['devices','Устройства'],['price','Цена, руб.'],['tier_gb','Трафик, ГБ']]) {
      const label = element('label', text), input = document.createElement('input');
      const quota = name === 'tier_gb';
      Object.assign(input,{name, required:!quota, value:tier[quota ? 'data_quota_gb' : name] ?? ''});
      if (name === 'devices') Object.assign(input,{type:'number',min:1,max:2147483647});
      else Object.assign(input,{type:'text',inputMode:'decimal',placeholder:quota ? 'Общий' : '0,00'});
      label.append(input); row.append(label);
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
    actions.append(toggle,button('Изменить',()=>openEditor(item)),button('Удалить',()=>{
      deleting = item.id;
      get('tf-confirm-text').textContent = 'Тариф «' + item.name + '» и его варианты цен будут удалены. Сами пулы сохранятся.';
      confirmation.querySelector('[role=alert]').textContent = '';
      confirmation.showModal();
    },'tf-danger'));
    if (item.description) card.append(element('p',item.description,'tf-desc'));
    const facts = element('div',undefined,'tf-facts');
    facts.append(element('strong',days(item.duration_days)),element('span',item.data_quota_gb ?
      currency.format(item.data_quota_gb) + ' ГБ за срок' : 'Безлимит по умолчанию'),element('span',tickets(item.base_tickets)),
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
  async function refresh(message='') {
    const current = ++generation;
    notice('Загрузка…');
    try {
      const data = await api();
      if (current !== generation) return;
      pools = new Map(data.pools.map(p=>[p.id,p.name]));
      trial = data.trial;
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
