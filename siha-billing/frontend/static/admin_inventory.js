"use strict";

const byId = id => document.getElementById(id);
function element(tag, text="", cls="") {
  const item = document.createElement(tag);
  item.textContent = text;
  if (cls) item.className = cls;
  return item;
}

function action(label,fn) {
  const b = element("button",label);
  b.type = "button";
  b.onclick = fn;
  return b;
}

async function adminRequest(path, data) {
  const options = {cache:"no-store"};
  if (data) Object.assign(options,{method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(data)});
  const response = await fetch("/admin/api/v1/" + path,options);
  const result = await response.json();
  if (response.status === 401 || response.status === 403) {
    location.replace("/admin");
    throw new Error("Права изменились.");
  }
  if (!response.ok) {
    const errors = {lifeline_exists:"Сначала отключите прежний пул Lifeline.",flag_in_use:"Сначала смените флаг в канале установки.",invalid_flag:"Обновите список флагов.",invalid_content:"Проверьте длину полей и метку {amount}. На стенде внешние ссылки выключены.",invalid_inbound:"Проверьте порт, протокол, JSON и веса правил.",isolated:"Для этой операции нужен настроенный сервис публикации.",confirmation_required:"Нужно подтверждение оператора. На стенде сервис подтверждения выключен.",disconnect_back:"Сначала отвяжите бек.",pool_in_use:"Пул привязан к тарифу или подписке.",
      not_found:"Подписка не найдена.",invalid_pool:"Проверьте состав пула.",invalid_tiers:"Проверьте название, лимиты и цены. С ростом лимита цена должна увеличиваться.",
      stale:"Запись уже изменена. Откройте раздел заново.",conflict:"Проверьте данные и уникальность записи."};
    throw new Error(errors[result.error] || result.msg || "Проверьте поля и повторите попытку.");
  }
  return result;
}

async function loadStats() {
  const box = byId("stats");
  try {
    const data = await adminRequest("summary");
    if (data.role !== "full") return location.reload();
    box.replaceChildren();
    for (const [title,value] of [["Аккаунты",data.accounts],["Подписки",data.active],["Обращения",data.open_cases]]) {
      const item = element("span");
      item.append(element("strong",value),title);
      box.append(item);
    }
  } catch { box.textContent = "Сводка недоступна"; }
}

function handleForm(form, fn) {
  form.onsubmit = async event => {
    event.preventDefault();
    const group = form.querySelector("fieldset");
    if (group.disabled) return;
    group.disabled = true;
    const out = form.querySelector("output");
    out.textContent = "Сохраняем…";
    try {
      out.textContent = await fn(form.elements) || "";
    } catch (e) {
      out.textContent = e.message;
    } finally { group.disabled = false; }
  };
}

function openEditor(form,heading) {
  form.hidden = false;
  form.querySelector("h3").textContent = heading;
  form.querySelector("output").textContent = "";
  form.querySelector("[data-cancel]").onclick = () => { form.hidden = true; };
  form.querySelector("input")?.focus();
}

let directNodes=[];
const planForm = byId("plan");
const tiers = byId("tiers");
function addTier(price) {
  const row = element("div","","tier");
  const count = element("input"), amount = element("input");
  Object.assign(count,{type:"number",min:"1",max:"2147483647",required:true,value:price?.device_limit ?? ""});
  Object.assign(amount,{inputMode:"decimal",required:true,value:price ? billingDecimal(price.total_kopecks) : ""});
  for (const [title,input] of [["Устройств",count],["Цена, ₽",amount]]) {
    const label = element("label",title);
    label.append(input);
    row.append(label);
  }
  const remove = action("×",()=>row.remove());
  remove.setAttribute("aria-label","Убрать тир");
  row.append(remove);
  tiers.append(row);
}
byId("add-tier").onclick = () => addTier();
function editPlan(plan) {
  const f = planForm.elements;
  f.title.value = plan?.name || "";
  f.days.value = plan?.duration_days ?? 30;
  f.tickets.value = plan?.base_tickets ?? 0;
  f.active.checked = plan?.is_active ?? false;
  tiers.replaceChildren();
  (plan?.tiers || [null]).forEach(addTier);
  picker("plan-pools",poolList,plan?.pool_ids);
  picker("plan-direct",directNodes,plan?.direct_ids);
  openEditor(planForm,plan ? "Изменить тариф" : "Новый тариф");
  handleForm(planForm,async fields => {
    if (!tiers.children.length) throw new Error("Добавьте хотя бы один тир.");
    const prices = [...tiers.children].map(row => {
      const [count,amount] = row.querySelectorAll("input");
      return {device_limit:count.valueAsNumber,total_kopecks:billingUnits(amount.value)};
    });
    await adminRequest("tariffs",{previous:plan?.id ?? null,name:fields.title.value.trim(),
      duration_days:fields.days.valueAsNumber,base_tickets:fields.tickets.valueAsNumber,
      is_active:fields.active.checked,tiers:prices,pool_ids:picked("plan-pools"),direct_ids:picked("plan-direct")});
    await loadPlans();
  });
}
byId("new-plan").onclick = () => editPlan();

async function cards(box,path,empty,render) {
  box.textContent = "Загрузка…";
  try {
    const {items} = await adminRequest(path);
    box.textContent = items.length ? "" : empty;
    for (const item of items) {
      const card = element("article");
      render(card,item);
      box.append(card);
    }
  } catch (e) { box.textContent = e.message; }
}
async function loadPlans() {
  planForm.hidden = true;
  byId("new-plan").disabled = true;
  byId("plan-list").replaceChildren();
  try { poolList = (await adminRequest("pools")).items; directNodes=(await adminRequest("nodes")).items; }
  catch (e) { byId("plan-list").textContent = e.message; return; }
  byId("new-plan").disabled = false;
  return cards(byId("plan-list"),"tariffs","Добавьте первый тариф.",(card,t) => {
    card.append(element("small",t.is_active ? "В продаже" : "Скрыт",t.is_active ? "active" : ""),
      element("h3",t.name),element("small","Дней · " + t.duration_days + "     Билетов · " + t.base_tickets));
    for (const tier of t.tiers) {
      const row = element("div",tier.device_limit + " устр.","price-row");
      row.append(element("strong",billingDecimal(tier.total_kopecks) + " ₽"));
      card.append(row);
    }
    const names = poolList.filter(p=>t.pool_ids?.includes(p.id)).map(p=>p.label);
    names.push(...directNodes.filter(n=>t.direct_ids?.includes(n.id)).map(n=>"→ "+n.label));
    card.append(element("small",names.join(" · ") || "Без пулов · стенд"),action("Изменить",()=>editPlan(t)));
  });
}

const conversation = byId("conversation"), cases = byId("cases"), replyForm = byId("reply");
const caseStatus = byId("case-status"), phoneForm = byId("draw-support");
const topics = {connection:"Подключение",devices:"Устройства",payment:"Оплата",draw:"Розыгрыш",other:"Другое"};
let currentCase, before, requestId;
async function loadCases(cursor) {
  currentCase = null;
  conversation.hidden = true;
  cases.hidden = false;
  caseStatus.textContent = "";
  if (!cursor) cases.replaceChildren();
  try {
    const {items} = await adminRequest("support" + (cursor ? "?before=" + cursor : ""));
    cases.querySelector("#more-cases")?.remove();
    if (!items.length && !cursor) cases.textContent = "Нет открытых обращений.";
    for (const item of items) {
      const open = action((topics[item.topic] || "Обращение") + " · № " + item.session_id,()=>openCase(item));
      open.append(element("small","Аккаунт " + item.user_id + " · " + new Date(item.last_msg_at).toLocaleString("ru-RU")));
      cases.append(open);
    }
    if (items.length === 100) {
      const more = action("Ещё",()=>loadCases(items.at(-1).session_id));
      more.id = "more-cases";
      cases.append(more);
    }
  } catch (e) { caseStatus.textContent = e.message; }
}

function openCase(item) {
  currentCase = item;
  requestId = null;
  cases.hidden = true;
  conversation.hidden = false;
  conversation.querySelector("h3").textContent = "№ " + item.session_id + " · Аккаунт " + item.user_id;
  for (const form of [replyForm,phoneForm]) {
    form.reset();
    form.querySelector("output").textContent = "";
  }
  byId("messages").replaceChildren();
  byId("older").hidden = true;
  return readCase();
}
async function readCase(older=false) {
  const item = currentCase;
  caseStatus.textContent = "";
  try {
    const page = await adminRequest("support/history?thread_id=" + item.thread_id + (older ? "&before=" + before : ""));
    if (item !== currentCase) return;
    if (page.session?.id !== item.session_id) return loadCases();
    before = page.before;
    byId("older").hidden = !before;
    const box = byId("messages");
    const rows = page.messages.map(m => {
      const row = element("article","","msg " + (m.direction === "in" ? "" : "out"));
      row.append(element("small",(m.direction === "in" ? "Клиент" : "Поддержка") + " · " +
        new Date(m.created_at).toLocaleString("ru-RU")),element("div",m.text));
      if (m.downloadable) {
        const link = element("a","↓ " + (m.file_name || "Вложение"));
        link.href = "/admin/api/v1/support/file?message_id=" + m.id;
        link.download = m.file_name || "attachment";
        row.append(link);
      }
      return row;
    });
    if (older) {
      const old = box.scrollHeight;
      box.prepend(...rows);
      box.scrollTop += box.scrollHeight - old;
    } else {
      box.replaceChildren(...rows);
      box.scrollTop = box.scrollHeight;
    }
  } catch (e) { caseStatus.textContent = e.message; }
}
byId("back-cases").onclick = () => loadCases();
byId("older").onclick = () => readCase(true);
byId("refresh-cases").onclick = () => currentCase ? readCase() : loadCases();
replyForm.oninput = () => { requestId = null; };
handleForm(replyForm,async fields => {
  const item = currentCase;
  const file = fields.file.files[0];
  if (!fields.text.value.trim() && !file) throw new Error("Напишите ответ или прикрепите файл.");
  requestId ||= crypto.randomUUID();
  const data = {request_id:requestId,session_id:item.session_id,text:fields.text.value};
  if (file) {
    if (!file.size || file.size > 2097152) throw new Error("Нужен непустой файл до 2 МБ.");
    const bytes = new Uint8Array(await file.arrayBuffer());
    let binary = "";
    for (let i=0;i<bytes.length;i+=8192) binary += String.fromCharCode(...bytes.subarray(i,i+8192));
    data.attachment = {name:file.name,content:btoa(binary)};
  }
  await adminRequest("support/reply",data);
  if (item !== currentCase) return;
  replyForm.reset();
  requestId = null;
  await readCase();
  return "Ответ отправлен.";
});
handleForm(phoneForm,async fields => {
  const item = currentCase;
  await adminRequest("config/draw-phone",{case:String(item.session_id),user_id:item.user_id,phone:fields.phone.value});
  if (currentCase !== item) return;
  phoneForm.reset();
  return "Номер сохранён.";
});
byId("close-case").onclick = async () => {
  if (!confirm("Закрыть обращение № " + currentCase.session_id + "?")) return;
  try {
    await adminRequest("support/close",{session_id:currentCase.session_id});
    await loadCases();
    await loadStats();
  } catch (e) { caseStatus.textContent = e.message; }
};

// Pool membership, contract overrides and agent batches.
function picker(id, items, selected=[]) {
  const box = byId(id);
  box.replaceChildren();
  if (!items.length) box.textContent = "Список пуст";
  for (const item of items) {
    if(["plan-pools","trial-pools","custom-pools"].includes(id)&&item.settings?.pool_kind==="lifeline")continue;
    const input = element("input");
    input.type = "checkbox";
    input.value = item.id;
    input.checked = selected.includes(item.id);
    const label = element("label");
    label.append(input,item.label + (item.enabled === false ? " · выкл." : ""));
    box.append(label);
  }
}
function picked(id) {
  return [...byId(id).querySelectorAll("input:checked")].map(input=>Number(input.value));
}
function filterRows(id, value) {
  for (const child of byId(id).children) child.hidden = !child.textContent.toLowerCase().includes(value.trim().toLowerCase());
}
byId("member-filter").oninput = e => filterRows("members-list",e.target.value);
byId("node-filter").oninput = e => filterRows("node-list",e.target.value);

const poolForm = byId("pool"), assignment = byId("assignment");
let poolMembers = [], poolList = [];
function editPool(pool) {
  picker("members-list",poolMembers.map(n=>({...n,label:[n.profile?.display_name,n.label,n.profile?.host].filter(Boolean).join(" · ")})),pool?.node_ids);
  poolConfig(pool?.settings);
  selectedNodes();
  poolForm.elements.label.value = pool?.label || "";
  byId("member-filter").value = "";
  openEditor(poolForm,pool ? "Изменить пул" : "Новый пул");
  handleForm(poolForm,async fields => {
    await adminRequest("pools",{id:pool?.id,revision:pool?.revision,label:fields.label.value.trim(),
      node_ids:picked("members-list"),settings:readPool()});
    await loadPools();
  });
}
byId("new-pool").onclick = ()=>editPool();
function removeItem(kind,item,refresh) {
  const button = action("Удалить",async ()=>{
    if (!confirm("Удалить «" + item.label + "» из реестра?")) return;
    button.disabled = true;
    try {
      await adminRequest(kind+"/delete",{id:item.id,revision:item.revision});
      await refresh();
    } catch (e) {
      button.disabled = false;
      button.parentElement.parentElement.append(element("output",e.message));
    }
  });
  button.className = "danger";
  return button;
}
async function loadPools() {
  const list = byId("pool-list");
  poolForm.hidden = byId("assignment-options").hidden = true;
  byId("new-pool").disabled = assignment.querySelector("fieldset").disabled = true;
  list.textContent = "Загрузка…";
  try {
    const [nodes,pools] = await Promise.all([adminRequest("nodes"),adminRequest("pools")]);
    poolMembers = nodes.items;
    poolList = pools.items;
    list.textContent = poolList.length ? "" : "Добавьте первый пул.";
    for (const pool of poolList) {
      const row = element("article");
      const members = poolMembers.filter(n=>pool.node_ids.includes(n.id));
      row.append(element("small",(pool.settings?.pool_kind||"server")+" · Нод · " + members.length),element("h3",pool.label),
        element("small",members.map(n=>n.label).join(" · ") || "Нет нод"));
      const controls = element("div","","pair");
      controls.append(action("Изменить",()=>editPool(pool)),removeItem("pools",pool,loadPools));
      row.append(controls);
      list.append(row);
    }
    byId("new-pool").disabled = assignment.querySelector("fieldset").disabled = false;
  } catch (e) { list.textContent = e.message; }
}
assignment.elements.sid.oninput = () => { byId("assignment-options").hidden = true; };
handleForm(assignment,async fields => {
  byId("assignment-options").hidden = true;
  const sid = fields.sid.valueAsNumber;
  const sub = await adminRequest("pools/subscription?subscription_id="+sid);
  const names = poolList.filter(p=>sub.inherited.includes(p.id)).map(p=>p.label);
  byId("inherited").textContent = "По тарифу · " + (names.join(", ") || "нет пулов");
  picker("custom-pools",poolList,sub.pool_ids);
  byId("assignment-options").hidden = false;
  byId("assign").onclick = async () => {
    if (sid !== fields.sid.valueAsNumber || !confirm("Изменить пулы подписки № " + sid + "?")) return;
    const group = assignment.querySelector("fieldset"), out = assignment.querySelector("output");
    group.disabled = true;
    out.textContent = "Сохраняем…";
    try {
      await adminRequest("pools/subscription",{subscription_id:sid,pool_ids:picked("custom-pools")});
      out.textContent = "Пулы сохранены.";
    } catch (e) { out.textContent = e.message; }
    finally { group.disabled = false; }
  };
});
async function batch(start=false) {
  const trigger = byId("update-agents"), out = byId("batch-status"), list = byId("batch-items");
  if (start && !confirm("Обновить агенты включённых нод и их беков?")) return;
  trigger.disabled = true;
  out.textContent = start ? "Обновление…" : "";
  list.replaceChildren();
  try {
    const {run,items} = await adminRequest(start ? "nodes/update-agents" : "nodes/updates",start ? {} : undefined);
    byId("batch-report").hidden = !run;
    if (!run) return;
    const labels = {isolated:"Нет подключения",simulated:"Имитатор",updated:"Обновлено",failed:"Ошибка",
      timeout:"Таймаут",disabled:"Выключена",changed:"Нода изменена",interrupted:"Прервано",pending:"Ожидает"};
    const groups = {};
    for (const item of items) {
      const result = labels[item.outcome];
      groups[result] = (groups[result] || 0) + 1;
      list.append(element("div",item.label + " · " + result));
    }
    out.textContent = Object.entries(groups).map(([k,v])=>k+" — "+v).join(" · ");
    byId("batch-report").querySelector("summary").textContent = "Отчёт · " + new Date(run.started_at).toLocaleString("ru-RU");
  } catch (e) { out.textContent = e.message; }
  finally { trigger.disabled = false; }
}
byId("update-agents").onclick = () => batch(true);
