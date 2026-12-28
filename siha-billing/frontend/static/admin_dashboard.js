async function loadSubSettings(save = false) {
  const form = document.getElementById('device-policy');
  const group = form.querySelector('fieldset');
  const output = form.querySelector('output');
  if (form.dataset.busy) return;
  form.dataset.busy = '1';
  group.disabled = true;
  output.textContent = save ? 'Сохраняем…' : 'Загружаем…';
  try {
    const fields = form.elements;
    const values = await configRequest('device-policy', save ? {
      ttl_hours:fields.ttl_hours.valueAsNumber, update_hours:fields.update_hours.valueAsNumber
    } : undefined);
    fields.ttl_hours.value = values.ttl_hours;
    fields.update_hours.value = values.update_hours;
    group.disabled = false;
    output.textContent = save ? 'Настройки сохранены.' : '';
  } catch (e) {
    output.textContent = e.message;
    group.disabled = !save;
  } finally { delete form.dataset.busy; }
}
document.getElementById('device-policy').addEventListener('submit', event => {
  event.preventDefault();
  loadSubSettings(true);
});
async function editTrial(save = false) {
  const form = document.getElementById('trial-form');
  const fields = form.elements;
  const output = form.querySelector('output');
  const group = form.querySelector('fieldset');
  if (form.dataset.busy) return;
  const options = {cache:'no-store'};
  if (save) {
    const [rub, fraction = ''] = fields.price.value.split(/[.,]/);
    const price = Number(rub + fraction.padEnd(2, '0'));
    if (!Number.isSafeInteger(price)) {
      output.textContent = 'Проверьте цену.';
      return;
    }
    options.method = 'POST';
    options.headers = {'Content-Type':'application/json'};
    options.body = JSON.stringify({enabled:fields.enabled.checked,
      duration_days:fields.days.valueAsNumber, price_kopecks:price, pool_ids:picked("trial-pools"), base_tickets:fields.tickets.valueAsNumber});
  }
  form.dataset.busy = '1';
  group.disabled = true;
  output.textContent = save ? 'Сохраняем…' : 'Загружаем…';
  try {
    const response = await fetch('/admin/api/config/trial', options);
    const data = await response.json();
    if (!response.ok || data.status !== 'ok') throw new Error();
    const trial = data.trial;
    picker("trial-pools",(await adminRequest("pools")).items,data.pool_ids);
    fields.enabled.checked = trial.enabled;
    fields.days.value = trial.duration_days;
    fields.tickets.value = trial.base_tickets;
    fields.price.value = String(trial.price_kopecks).padStart(3, '0').replace(/(..)$/, ',$1');
    output.textContent = save ? 'Настройки сохранены.' : '';
    group.disabled = false;
  } catch {
    output.textContent = save ? 'Не удалось сохранить. Проверьте данные и повторите попытку.'
                              : 'Не удалось загрузить настройки. Откройте раздел ещё раз.';
    group.disabled = !save;
  } finally {
    delete form.dataset.busy;
  }
}
document.getElementById('trial-form').addEventListener('submit', event => {
  event.preventDefault();
  editTrial(true);
});

// Subscription billing. Keep decimal input exact down to kopecks / basis points.
function billingUnits(value) {
  const match = /^([0-9]+)(?:[.,]([0-9]{1,2}))?$/.exec(value.trim());
  const units = match && Number(match[1] + (match[2] || '').padEnd(2, '0'));
  if (!Number.isSafeInteger(units)) throw new Error('Введите число с точностью до сотых.');
  return units;
}
function billingDecimal(value) {
  return String(value).padStart(3, '0').replace(/(..)$/, ',$1');
}
async function configRequest(path, body) {
  const options = {cache:'no-store'};
  if (body) Object.assign(options, {method:'POST', headers:{'Content-Type':'application/json'},
                                    body:JSON.stringify(body)});
  const res = await fetch('/admin/api/config/' + path, options);
  if ([401,403].includes(res.status)) location.replace('/admin');
  const data = await res.json();
  if (!res.ok) throw new Error(data.msg || 'Не удалось выполнить запрос.');
  return data;
}
function billingItem(container, title, detail) {
  const item = document.createElement('article');
  const small = document.createElement('small');
  small.textContent = detail;
  item.append(title, small);
  container.append(item);
  return item;
}
async function loadSubscriptionPayments() {
  const box = document.getElementById('subscription-payments');
  box.textContent = 'Загрузка…';
  const labels = {settled:'Зачислен', failed:'Отклонён', review:'Нужна сверка'};
  const operations = {purchase:'Покупка', trial:'Пробный доступ', renew:'Продление', upgrade:'Повышение тира'};
  try {
    const {items} = await configRequest('payments');
    box.textContent = items.length ? '' : 'Событий пока нет.';
    for (const p of items) {
      billingItem(box, `${labels[p.result]} · ${operations[p.operation]} · ${billingDecimal(p.amount_kopecks)} ₽`,
        [new Date(p.received_at).toLocaleString('ru-RU'), 'Аккаунт ' + p.user_id,
         'Заказ ' + p.order_id, 'Платёж ' + p.payment_id].join(' · '));
    }
  } catch (e) { box.textContent = e.message; }
}
const referralForm = document.getElementById('referral-form');
const discountForm = document.getElementById('discount-form');
const drawInput = referralForm.elements.draw;
let drawPolicies = new Map();
function selectDraw() {
  const code = drawInput.value.trim().toUpperCase();
  referralForm.elements.allow.disabled = !code;
  const d = drawPolicies.get(code);
  const fields = referralForm.elements;
  fields.allow.checked = d?.allow_referral || false;
  fields.extra.disabled = !code;
  fields.extra.checked = d?.extra_enabled || false;
  fields.stepAmount.disabled = !fields.extra.checked;
  fields.stepAmount.value = d?.step_kopecks ? billingDecimal(d.step_kopecks) : '350';
}
drawInput.addEventListener('input', selectDraw);
referralForm.elements.extra.addEventListener('change', event => {
  referralForm.elements.stepAmount.disabled = !event.target.checked;
});

function renderDiscounts(promos) {
  const box = document.getElementById('discount-list');
  box.textContent = promos.length ? '' : 'Промокодов пока нет.';
  for (const p of promos) {
    const expiry = new Date(p.expires_at);
    const value = billingDecimal(p.value) + (p.kind === 'fixed' ? ' ₽' : '%');
    const status = !p.enabled ? 'Отключён' : expiry <= new Date() ? 'Истёк' :
      p.redeemed >= p.max_uses ? 'Исчерпан' : 'До ' + expiry.toLocaleString('ru-RU');
    const row = billingItem(box, p.code + ' · ' + value,
      status + ' · Использовано ' + p.redeemed + ' из ' + p.max_uses);
    if (!p.enabled || expiry <= new Date() || p.redeemed >= p.max_uses) continue;
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = 'Отключить';
    button.onclick = async () => {
      button.disabled = true;
      try {
        await configRequest('promos', {disable:p.code});
        renderDiscounts((await configRequest('billing')).promos);
      } catch (e) {
        discountForm.querySelector('output').textContent = e.message;
        button.disabled = false;
      }
    };
    row.append(button);
  }
}
async function loadBilling() {
  const output = referralForm.querySelector('output');
  output.textContent = 'Загрузка…';
  for (const form of [referralForm, discountForm]) form.querySelector('fieldset').disabled = true;
  try {
    const {rules, draws, promos} = await configRequest('billing');
    const f = referralForm.elements;
    f.threshold.value = billingDecimal(rules.threshold_kopecks);
    f.bonus.value = billingDecimal(rules.bonus_kopecks);
    f.rate.value = billingDecimal(rules.rate_bps);
    f.draw.value = rules.active_draw || '';
    showCampaigns(draws, rules.active_draw);
    document.getElementById('billing-draws').replaceChildren(...draws.map(d => new Option(d.code, d.code)));
    selectDraw();
    renderDiscounts(promos);
    output.textContent = '';
    for (const form of [referralForm, discountForm]) form.querySelector('fieldset').disabled = false;
  } catch (e) { output.textContent = e.message; }
}
for (const form of [referralForm, discountForm]) {
  form.addEventListener('submit', async event => {
    event.preventDefault();
    const f = form.elements;
    const output = form.querySelector('output');
    const group = form.querySelector('fieldset');
    group.disabled = true;
    output.textContent = 'Сохраняем…';
    try {
      if (form === referralForm) {
        await configRequest('billing', {
          threshold_kopecks:billingUnits(f.threshold.value), bonus_kopecks:billingUnits(f.bonus.value),
          rate_bps:billingUnits(f.rate.value), active_draw:f.draw.value.trim() || null,
          allow_referral:f.allow.checked,
          ...(f.draw.value.trim() ? {tickets:{extra_enabled:f.extra.checked,
            step_kopecks:f.extra.checked ? billingUnits(f.stepAmount.value) : (drawPolicies.get(f.draw.value.trim().toUpperCase())?.step_kopecks ?? 35000)}} : {})
        });
        const current = await configRequest('billing');
        showCampaigns(current.draws, current.rules.active_draw);
        f.draw.value = current.rules.active_draw || '';
        selectDraw();
        output.textContent = 'Настройки сохранены.';
      } else {
        await configRequest('promos', {code:f.code.value, kind:f.kind.value,
          value:billingUnits(f.amount.value), max_uses:f.uses.valueAsNumber,
          expires_at:new Date(f.expiry.value).toISOString()});
        form.reset();
        output.textContent = 'Промокод создан.';
        renderDiscounts((await configRequest('billing')).promos);
      }
    } catch (e) { output.textContent = e.message; }
    finally { group.disabled = false; }
  });
}

const drawActions = document.getElementById('draw-actions');
const campaignSelect = drawActions.elements.campaign;
const drawOutput = drawActions.querySelector('output');
const drawFiles = document.getElementById('draw-files');
let drawSnapshot = null;
let activeCampaign = null;

function showCampaigns(draws, active) {
  drawPolicies = new Map(draws.map(d => [d.code, d]));
  activeCampaign = active;
  campaignSelect.replaceChildren(...draws.map(d => new Option(
    d.code + (d.code === active ? ' · идёт' : ' · завершён'), d.code)));
  if (active) campaignSelect.value = active;
  displayCampaign();
}

function displayCampaign() {
  drawSnapshot = null;
  drawFiles.hidden = true;
  drawOutput.textContent = '';
  const d = drawPolicies.get(campaignSelect.value);
  drawActions.querySelector('fieldset').disabled = !d;
  document.getElementById('draw-counts').textContent = d ?
    `Билетов — ${d.tickets} · Участников — ${d.participants} · Без телефона — ${d.missing} · В эфире — ${d.eligible}` :
    'Сохраните настройки первого розыгрыша.';
  document.getElementById('draw-remind').disabled = !d?.missing || d.code !== activeCampaign;
  document.getElementById('draw-export').disabled = !d?.eligible;
}
campaignSelect.addEventListener('change', displayCampaign);

async function drawAction(exporting) {
  const code = campaignSelect.value;
  if (exporting) {
    drawSnapshot = null;
    drawFiles.hidden = true;
  }
  const group = drawActions.querySelector('fieldset');
  group.disabled = true;
  drawOutput.textContent = 'Готовим список…';
  try {
    const data = await configRequest(exporting ? 'draw-export' : 'draw-remind', {code});
    if (campaignSelect.value !== code) return;
    if (exporting) {
      drawSnapshot = data;
      drawFiles.hidden = false;
      drawOutput.textContent = `Готово · Билетов — ${data.tickets}. CSV открывайте с типом «Текст» для телефона.`;
    } else {
      drawOutput.textContent = `Имитатор получил ${data.sent} напоминаний. Ошибок — ${data.failed}.`;
    }
  } catch (e) { drawOutput.textContent = e.message; }
  finally { group.disabled = !campaignSelect.value; }
}

document.getElementById('draw-export').addEventListener('click', () => drawAction(true));
document.getElementById('draw-remind').addEventListener('click', () => drawAction(false));
drawFiles.querySelectorAll('button').forEach(button => button.addEventListener('click', async () => {
  const snapshot = drawSnapshot;
  try {
    if ((await adminRequest('summary')).role !== 'full') return location.reload();
  } catch (e) { drawOutput.textContent = e.message; return; }
  if (!snapshot || snapshot !== drawSnapshot) return;
  const ext = button.dataset.type;
  const bytes = Uint8Array.from(atob(drawSnapshot[ext]), c => c.charCodeAt(0));
  const link = document.createElement('a');
  link.href = URL.createObjectURL(new Blob([bytes], {type:ext === 'csv' ? 'text/csv;charset=utf-8' :
    'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'}));
  link.download = 'VPN-Imperia-' + drawSnapshot.code + '.' + ext;
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 30000);
}));

const editor = document.getElementById('file-editor');
const files = editor.elements;
async function editFile(save = false) {
  const status = editor.querySelector('output');
  const controls = editor.querySelector('fieldset');
  if (controls.disabled) return;
  controls.disabled = true;
  status.textContent = '';
  try {
    if (!files.filename.options.length) {
      const {files: list} = await configRequest('files');
      files.filename.replaceChildren(...list.map(f => new Option(f.name, f.name)));
    }
    const name = files.filename.value;
    if (!save) files.content.value = '';
    const data = save ? await configRequest('file/save', {name, content:files.content.value})
                      : await configRequest('file?name=' + encodeURIComponent(name));
    if (data.status !== 'ok') throw new Error(data.msg);
    if (!save) files.content.value = data.content;
    status.textContent = save ? 'Сохранено.' : '';
  } catch (e) { status.textContent = e.message; }
  finally { controls.disabled = false; }
}
files.filename.addEventListener('change', () => editFile());
editor.addEventListener('submit', event => {event.preventDefault(); editFile(true);});

function switchTab(name) {
  if(name!=="tokens") {resetCommand();channelForm.reset();enroll.reset();byId("channel-list").replaceChildren();}
  const actions = {templates:loadTemplates,inputs:loadInputs,tokens:loadTokens,content:loadCopy,plans:loadPlans, nodes:loadNodes, pools:loadPools, support:loadCases, codes:loadBilling,
                   trial:editTrial, payments:loadSubscriptionPayments,
                   promo:loadBilling, 'sub-settings':loadSubSettings, files:editFile};
  for (const key of Object.keys(actions)) {
    document.getElementById('view-' + key).classList.toggle('hidden', key !== name);
    document.getElementById('tab-' + key).setAttribute('aria-pressed', String(key === name));
  }
  drawSnapshot = null;
  drawFiles.hidden = true;
  actions[name]();
}
const sectionToggle = document.getElementById('sections-toggle');
const sectionMenu = sectionToggle.parentElement;
const narrowMenu = matchMedia('(max-width:899px)');
function expandSections(open) {
  sectionToggle.setAttribute('aria-expanded', String(open));
  sectionMenu.classList.toggle('open', open);
  const selected = sectionMenu.querySelector('[aria-pressed=true]');
  const nav = document.getElementById('sections');
  if (open) {
    nav.scrollTop = 0;
    sectionToggle.scrollIntoView({block:'start'});
  } else if (selected) {
    selected.scrollIntoView({block:'nearest',inline:'center'});
  }
}
sectionToggle.onclick = () => expandSections(!sectionMenu.classList.contains('open'));
sectionMenu.addEventListener('keydown', event => {
  if (event.key === 'Escape' && sectionMenu.classList.contains('open')) {
    expandSections(false);
    sectionToggle.focus();
  }
});
narrowMenu.addEventListener('change', () => {
  sectionMenu.classList.remove('open');
  sectionToggle.setAttribute('aria-expanded', 'false');
});
for (const tab of sectionMenu.querySelectorAll('button[id^="tab-"]')) {
  tab.setAttribute('aria-controls', 'view-' + tab.id.slice(4));
  tab.onclick = () => {
    switchTab(tab.id.slice(4));
    if (narrowMenu.matches) expandSections(false);
    else {
      const views = document.querySelector('.views');
      if (views.getBoundingClientRect().top < 0) views.scrollIntoView({block:'start'});
    }
  };
}
loadStats();
switchTab('plans');
