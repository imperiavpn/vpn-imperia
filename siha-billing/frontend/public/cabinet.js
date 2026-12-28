"use strict";

(() => {
  const el = id => document.getElementById(id);
  function highlightSection() {
    const target = location.hash === "#slots" ? "#slots" : "#overview";
    for (const link of document.querySelectorAll(':is(.dock,#navigation) a[href^="#"]')) {
      if (link.hash === target) link.setAttribute("aria-current", "location");
      else link.removeAttribute("aria-current");
    }
  }
  window.addEventListener("hashchange", highlightSection);
  highlightSection();
  const sheet = el("sheet"), body = el("body");
  const mini = document.documentElement.dataset.view === "mini";
  const query = new URLSearchParams(location.search);
  const actions = {purchase:"Покупка", renew:"Продление", upgrade:"Добавить места", trial:"Пробный доступ"};
  const errors = {
    invite_unavailable:"Приглашение недоступно или уже есть заказы.",
    promo_unavailable:"Промокод недействителен или уже использован.",
    credit_disabled:"На время розыгрыша списание отключено. Обновите кабинет.",
    insufficient_credit:"Баланс изменился. Обновите кабинет.",
    file_size:"Выберите непустой файл до 2 МБ.",
    file_name:"Сократите имя файла и уберите специальные символы.",
    invalid_phone:"Введите от 7 до 15 цифр. Можно начать с +.",
    invalid_request:"Проверьте введённые данные.",
    login_required:"Войдите в кабинет заново.",
    access_denied:"Доступ к кабинету ограничен.",
    invalid_launch:"Запустите Mini App заново из Telegram.",
    telegram_not_configured:"Вход через Telegram ещё не подключён.",
    subscription_inactive:"Срок подписки истёк. Обновите кабинет.",
    pending_order:"Сначала завершите или отмените открытый заказ.",
    trial_unavailable:"Пробный доступ уже использован.",
    invalid_tier:"Этот лимит больше недоступен.",
    tariff_unavailable:"Тариф недоступен. Обновите кабинет.",
    conflict:"Условия изменились. Обновите кабинет.",
    not_found:"Подписка или заказ недоступны."
  };
  const labels = new Intl.PluralRules("ru");
  function count(n, one, few, many) {
    return n + " " + ({one,few,many}[labels.select(n)] || many);
  }
  const days = n => count(n,"день","дня","дней");
  const devices = n => count(n,"устройство","устройства","устройств");
  function rub(value) {
    if (!Number.isSafeInteger(value)) throw new Error("invalid_price");
    const whole = Math.floor(value / 100).toLocaleString("ru-RU");
    return whole + (value % 100 ? "," + String(value % 100).padStart(2,"0") : "") + " ₽";
  }
  function date(value, time=false) {
    return new Date(value).toLocaleString("ru-RU", time ?
      {day:"numeric",month:"short",hour:"2-digit",minute:"2-digit"} :
      {day:"numeric",month:"long",year:"numeric"});
  }
  function node(tag, text="", cls="") {
    const item = document.createElement(tag);
    item.textContent = text;
    if (cls) item.className = cls;
    return item;
  }
  function button(text, fn, cls="button primary") {
    const b = node("button",text,cls);
    b.type = "button";
    b.onclick = () => run(fn);
    return b;
  }
  function summary(rows) {
    const list = node("dl");
    for (const [label,value] of rows) {
      const row = node("div");
      row.append(node("dt",label),node("dd",value));
      list.append(row);
    }
    return list;
  }
  function report(text, error=false) {
    const target = el(sheet.open ? "message" : "notice");
    target.textContent = text;
    target.classList.toggle("error",error);
  }
  let profile, catalogue, current, busy = false;
  function show(title, context) {
    el("context").textContent = context ?? (current ? "Подписка № " + current.subscription_id : "VPN Imperia");
    el("sheet-title").textContent = title;
    body.replaceChildren();
    el("message").textContent = "";
    if (!sheet.open) sheet.showModal();
    el("sheet-title").focus({preventScroll:true});
    sheet.scrollTop = 0;
  }
  sheet.querySelector(".close").onclick = () => sheet.close();
  sheet.addEventListener("close", () => { if (!sheet.open) body.replaceChildren(); });
  function gate(message, retry=false) {
    sheet.close();
    el("workspace").hidden = true;
    el("gate").hidden = false;
    el("gate").querySelector("p").textContent = message;
    const login = el("gate").querySelector("a");
    login.hidden = mini;
    if (invitationFrom(query)) login.href = "/login?ref=" + invitationFrom(query);
    el("retry").hidden = !retry;
  }
  async function run(task) {
    if (busy) return;
    busy = true;
    report("");
    const controls = document.querySelectorAll(".desk button, #sheet :is(button,input:not([readonly]),textarea,select):enabled");
    controls.forEach(item => item.disabled = true);
    sheet.oncancel = event => event.preventDefault();
    try {
      await task();
    } catch (e) {
      const text = errors[e.message] || "Не удалось выполнить запрос. Попробуйте ещё раз.";
      if (["access_denied","login_required","invalid_launch","telegram_not_configured"].includes(e.message)) gate(text);
      else if (el("workspace").hidden) gate(text,!mini);
      else report(text,true);
    } finally {
      sheet.oncancel = null;
      controls.forEach(item => item.disabled = false);
      busy = false;
    }
  }

  function scoped(path, subscription=current) {
    return subscription ? path + "?subscription_id=" + subscription.subscription_id : path;
  }
  async function refresh(selected=current?.subscription_id) {
    const account = await customerRequest("profile");
    if (!account) throw new Error("login_required");
    const plan = account.subscriptions.find(s => s.subscription_id === selected) || account.subscriptions[0];
    const [offers, slots] = await Promise.all([
      customerRequest("tariffs"), plan ? customerRequest(scoped("devices",plan)) : {items:[]}
    ]);
    profile = account;
    catalogue = offers;
    current = plan;
    sheet.close();
    render(slots.items);
    el("gate").hidden = true;
    el("workspace").hidden = false;
  }

  function upgradeOffer(active) {
    return catalogue.tariffs.find(t => t.id === active?.tariff_id) ||
      (active && current.upgrade_tiers?.length ? {id:active.tariff_id,tiers:current.upgrade_tiers} : null);
  }
  function render(items) {
    const plans = el("plans");
    plans.replaceChildren();
    if (profile.subscriptions.length > 1) {
      for (const plan of profile.subscriptions) {
        const tab = button("Подписка № " + plan.subscription_id, () => refresh(plan.subscription_id), "");
        tab.setAttribute("aria-pressed", String(current === plan));
        plans.append(tab);
      }
    }
    el("pending").replaceChildren();
    for (const order of profile.pending_orders) {
      const name = order.subscription_id ? "№ " + order.subscription_id + " · " : "";
      el("pending").append(button(name + "Ожидает оплаты · " + rub(order.cash_kopecks), () => invoice(order), ""));
    }
    const active = current?.active, tail = current?.last_period;
    const trial = profile.trial_eligible && catalogue.trial;
    const purchase = !tail || tail.is_trial;
    const end = active?.is_trial ? active.ends_at : tail?.ends_at;
    const left = Math.max(1, Math.ceil((Date.parse(end) - Date.now()) / 86400000));
    el("status").className = "eyebrow " + (active ? "active" : current ? "expired" : "");
    el("status").textContent = active ? (active.is_trial ? "Пробный доступ" : "Подписка активна") :
      current ? "Срок истёк" : "VPN Imperia";
    el("left").textContent = active ? "Ещё " + days(left) : current ? "Нет доступа" : "Выберите тариф";
    el("expires").textContent = current ? (active ? "До " : "Истекла ") + date(end) : "Одна ссылка для всех устройств";
    const tier = active || tail;
    el("tier").textContent = tier ? (tier.is_trial ? "Пробный" : tier.name) + " · " + devices(tier.device_limit) : "";
    const upcoming = current?.next_period;
    el("upcoming").hidden = !upcoming;
    if (upcoming) el("upcoming").textContent = "С " + date(upcoming.starts_at,true) +
      " · " + upcoming.name + " · " + devices(upcoming.device_limit);
    const offer = upgradeOffer(active);
    const higher = offer?.tiers.filter(t => t.device_limit > active.device_limit) || [];
    const subscribe = () => select(purchase ? "purchase" : "renew");
    const label = purchase ? "Купить подписку" : "Продлить";
    el("primary").querySelector("span").textContent = active ? "Подключить VPN" : label;
    el("primary").onclick = () => run(active ? connect : subscribe);
    el("extend").hidden = !active;
    el("extend").textContent = label;
    el("extend").onclick = () => run(subscribe);
    el("upgrade").hidden = !higher.length;
    el("upgrade").onclick = () => run(() => select("upgrade"));
    el("trial").hidden = !trial;
    if (trial) {
      el("trial").textContent = "Попробовать · " + days(trial.duration_days) + " · " +
        (trial.price_kopecks ? rub(trial.price_kopecks) : "бесплатно");
      el("trial").onclick = () => run(() => preview("trial",trial.tariff_id,1));
    }
    el("auto").hidden = !active || purchase;
    el("auto").setAttribute("aria-checked",String(!!current?.auto_renew));
    el("replace").hidden = !active;
    el("reload").textContent = current ? "Обновить список" : "Обновить";
    renderSlots(items,active?.device_limit || 0);
    sections.update(profile);
  }

  function renderSlots(items, limit) {
    const roster = el("roster");
    roster.replaceChildren();
    const used = items.filter(row => row.state === "active").length;
    el("counter").textContent = limit ? used + " из " + limit : "";
    for (const item of items) {
      if (item.state === "removed") continue;
      const row = button("",() => device(item),"slot");
      const label = node("span");
      const detail = {paused:"Приостановлено",blocked:"Заблокировано"}[item.state] ||
        "Обновление · " + date(item.last_seen_at,true);
      label.append(node("strong","Устройство № " + item.device_num),node("small",detail));
      row.append(document.querySelector(".dock .devices").cloneNode(true),label,
                 document.querySelector("#draw .chevron").cloneNode(true));
      roster.append(row);
    }
    if (!roster.children.length && !limit) roster.append(node("p","Устройства появятся после подключения."));
    if (used < limit) roster.append(button("+  Свободно мест · " + (limit-used),connect,"slot free"));
  }

  function device(item) {
    show("Устройство № " + item.device_num);
    body.append(summary([["Добавлено",date(item.bound_at,true)],["Обновлено",date(item.last_seen_at,true)]]));
    const blocked = item.state === "blocked";
    if (!blocked) body.append(node("p","Место освободится сразу. Это устройство можно подключить снова через час."));
    const change = async action => {
      await customerRequest(scoped("devices"),{action, device_num:item.device_num});
      await refresh();
      report({rotate:"Ключ обновлён. Обновите подписку на устройстве.",remove:"Устройство отвязано.",block:"Устройство заблокировано.",unblock:"Блокировка снята."}[action]);
    };
    if (item.state === "active") body.append(button("Обновить ключ",() => change("rotate")));
    if (!blocked) body.append(button("Отвязать устройство",() => change("remove"),"button secondary"));
    body.append(button(blocked ? "Разблокировать" : "Заблокировать",() => change(blocked ? "unblock" : "block"),"button secondary"));
  }

  async function connect(reissue=false) {
    const {url} = await customerRequest(scoped(reissue ? "subscription/link/reissue" : "subscription/link"),{});
    show(reissue ? "Новая ссылка" : "Подключить VPN");
    const input = node("input");
    input.value = url;
    input.readOnly = true;
    input.setAttribute("aria-label","Ссылка подписки");
    const help = node("a","Как подключиться?","text-link");
    help.href = "/instructions";
    body.append(node("p","Добавьте ссылку в приложение на каждом устройстве."),
      ...copyLink(input),help,button("Пересоздать ссылку",replaceLink,"text-link"));
  }
  function copyLink(input) {
    input.onclick = () => input.select();
    return [input,button("Скопировать ссылку",async () => {
      try {
        await navigator.clipboard.writeText(input.value);
        report("Ссылка скопирована.");
      } catch {
        input.select();
        report("Скопируйте выделенную ссылку.");
      }
    })];
  }
  function replaceLink() {
    show("Пересоздать ссылку?");
    body.append(node("p","Старая ссылка перестанет обновляться. Замените её на всех устройствах этой подписки. Загруженные конфигурации могут работать до смены ключей."),
      button("Создать новую ссылку",() => connect(true)),button("Отмена",() => sheet.close(),"text-link"));
  }

  function select(operation) {
    if (profile.pending_orders.length) throw new Error("pending_order");
    const upgrading = operation === "upgrade";
    const tail = current?.last_period, active = current?.active;
    const offers = upgrading ? [upgradeOffer(active)].filter(Boolean) : catalogue.tariffs;
    show(upgrading ? "Добавить места" : operation === "purchase" ? "Выберите тариф" : "Продлить подписку");
    if (!offers.length) {
      body.append(node("p","Сейчас нет доступных тарифов."));
      return;
    }
    const requested = query.get("tariff");
    const match = offers.find(t => String(t.id) === requested);
    let offer = match || offers.find(t => t.id === tail?.tariff_id) || offers[0];
    let limit = match ? Number(query.get("devices")) : tail?.device_limit;
    const periods = node("fieldset"), tiers = node("fieldset");
    const info = node("p","","compact");
    const next = button("Проверить заказ", () => preview(operation,offer.id,limit));
    if (upgrading) body.append(node("p","Доплата только за оставшиеся дни текущего периода."));
    else body.append(periods);
    body.append(tiers,info,next);
    function options() {
      periods.replaceChildren(node("legend","Срок подписки"));
      if (!upgrading) {
        for (const t of offers) {
          const choice = button("",() => {
            offer = t;
            options();
            periods.querySelector('[aria-pressed=true]').focus();
          },"choice");
          choice.append(node("strong",t.name),node("small",days(t.duration_days)));
          choice.setAttribute("aria-pressed",String(t === offer));
          periods.append(choice);
        }
      }
      const list = offer.tiers.filter(t => !upgrading || t.device_limit > active.device_limit);
      if (!list.some(t => t.device_limit === limit)) limit = list[0].device_limit;
      tiers.replaceChildren(node("legend","Устройства"));
      for (const t of list) {
        const choice = button("",() => {
          limit = t.device_limit;
          options();
          tiers.querySelector('[aria-pressed=true]').focus();
        },"choice");
        choice.append(node("strong",devices(t.device_limit)));
        if (!upgrading) choice.append(node("b",rub(t.total_kopecks)));
        choice.setAttribute("aria-pressed",String(t.device_limit === limit));
        tiers.append(choice);
      }
      info.textContent = effective(operation,limit);
      next.textContent = upgrading ? "Рассчитать доплату" : "Проверить заказ";
    }
    options();
  }
  function effective(operation,limit) {
    const active = current?.active, tail = current?.last_period;
    if (!active) return "";
    if (operation === "upgrade") return "До " + date(active.ends_at,true) + " · срок не изменится";
    const text = "С " + date(tail.ends_at,true) + " · " + devices(limit);
    return limit < tail.device_limit ? text + ". Останутся недавно использованные устройства." : text;
  }
  function deductions(order) {
    const rows = [];
    if (order.discount_kopecks || order.referral_kopecks) rows.push(["Стоимость",rub(order.due_kopecks)]);
    if (order.discount_kopecks) rows.push(["Промокод " + order.promo_code,"−" + rub(order.discount_kopecks)]);
    if (order.referral_kopecks) rows.push(["С баланса","−" + rub(order.referral_kopecks)]);
    return rows;
  }
  function activated(text) {
    report(text);
    if (profile.draw.needs_phone) {
      el("notice").append(button("Добавить номер телефона",sections.draw,"text-link"));
    }
  }
  async function preview(operation, tariff_id, limit, promo="", spend=false) {
    if (profile.pending_orders.length) throw new Error("pending_order");
    const payload = {operation,tariff_id,devices:limit};
    if (promo) payload.promo_code = promo;
    const calculate = () => customerRequest(scoped("orders/preview"),payload);
    const [base,ref] = await Promise.all([calculate(),customerRequest("referrals")]);
    const available = Math.min(ref.balance_kopecks,base.cash_kopecks);
    if (spend && ref.spending_allowed && available) payload.referral_kopecks = available;
    const quote = payload.referral_kopecks ? await calculate() : base;
    const order_id = crypto.randomUUID();
    const upgrade = operation === "upgrade";
    show(actions[operation]);
    const rows = [["Устройства",devices(quote.device_limit)]];
    if (!upgrade) {
      const offer = catalogue.tariffs.find(t => t.id === tariff_id);
      if (offer) rows.unshift(["Тариф",offer.name]);
      rows.push(["Срок",days(quote.duration_days)]);
    }
    if (quote.draw_code && quote.base_tickets) rows.push(["Билеты за тариф",quote.base_tickets]);
    rows.push(...deductions(quote));
    rows.push([upgrade ? "Доплата" : "К оплате",rub(quote.cash_kopecks)]);
    const details = summary(rows);
    details.lastElementChild.lastElementChild.className = "price";
    body.append(details);
    const note = effective(operation,limit);
    if (note) body.append(node("p",note));
    const submit = button(quote.cash_kopecks ? "Создать счёт" : "Активировать", async () => {
      const order = await customerRequest(scoped("orders"),{...payload,order_id});
      await refresh();
      if (order.status === "confirmed") activated("Подписка активирована.");
      else if (order.status === "pending") {
        const pending = profile.pending_orders.find(p => p.order_id === order.order_id);
        if (pending) invoice(pending);
        else report("Статус заказа изменился. Кабинет обновлён.");
      }
      else report("Срок заказа истёк. Создайте новый.",true);
    });
    if (quote.due_kopecks) {
      const revise = (code,use) => preview(operation,tariff_id,limit,code,use);
      const tools = node("div","","adjust");
      const used = !!quote.referral_kopecks;
      if (quote.promo_code) {
        tools.append(button("Убрать промокод",() => revise("",used),"text-link"));
      } else {
        const row = node("div","","inline");
        const code = node("input");
        code.maxLength = 48;
        code.placeholder = "Промокод";
        code.setAttribute("aria-label","Промокод");
        code.autocomplete = "off";
        const apply = button("Применить",() => {
          if (!code.value.trim()) return code.focus();
          return revise(code.value.trim(),used);
        },"text-link");
        code.onkeydown = e => { if (e.key === "Enter") apply.click(); };
        code.oninput = () => {
          submit.hidden = !!code.value.trim();
          credit.hidden = submit.hidden;
          report("");
        };
        row.append(code,apply);
        tools.append(row);
      }
      const credit = node("div");
      if (available && ref.spending_allowed) {
        const toggle = button(used ? "Не списывать с баланса" : "Списать с баланса · " + rub(available),
          () => revise(quote.promo_code,!used),"text-link");
        credit.append(toggle);
      } else if (available) credit.append(node("p","Списание с баланса недоступно во время розыгрыша.","compact"));
      tools.append(credit);
      body.append(tools);
    }
    body.append(submit);
    if (operation !== "trial") body.append(button("Изменить выбор",() => select(operation),"text-link"));
  }
  function invoice(order) {
    const sid = order.subscription_id;
    show("Ожидает оплаты",sid ? "Подписка № " + sid : actions[order.operation]);
    body.append(summary([["Заказ",actions[order.operation]],["Устройства",order.device_limit],
                         ...deductions(order),["К оплате",rub(order.cash_kopecks)],["Счёт до",date(order.expires_at,true)]]),
      node("p","Приём платежей на стенде отключён."),
      button("Проверить статус",async () => {
        const result = await customerRequest("orders/" + order.order_id);
        if (result.status === "pending") return report("Платёж ещё не поступил.");
        await refresh(sid || current?.subscription_id);
        if (result.status === "confirmed") return activated("Платёж подтверждён.");
        report({cancelled:"Заказ отменён.",expired:"Срок счёта истёк."}[result.status]);
      }),
      button("Отменить заказ",async () => {
        await customerRequest("orders/" + order.order_id + "/cancel",{});
        await refresh();
        report("Заказ отменён.");
      },"text-link"));
  }

  const sections = accountSections({el,body,sheet,show,report,run,node,button,count,date,rub,summary,copyLink,
    actions,invoice,deductions});
  el("reload").onclick = el("retry").onclick = () => run(() => refresh());
  el("replace").onclick = () => run(replaceLink);
  el("auto").onclick = () => run(async () => {
    const enabled = !current.auto_renew;
    const change = async () => {
      await customerRequest(scoped("subscription/auto-renew"),{enabled});
      await refresh();
      report(enabled ? "Выбор сохранён. Автосписания на стенде отключены." : "Автопродление выключено.");
    };
    if (!enabled) return change();
    show("Включить автопродление?");
    body.append(node("p","На стенде сохраняется только ваш выбор. Списаний не будет."),button("Включить",change));
  });

  window.addEventListener("pageshow", event => { if (event.persisted) location.reload(); });
  run(async () => {
    if (mini) {
      const initData = new URLSearchParams(location.hash.slice(1)).get("tgWebAppData");
      history.replaceState(null,"","/mini");
      if (!initData) throw new Error("invalid_launch");
      await customerRequest("auth/telegram",{initData});
      history.replaceState(null,"","/cabinet");
    }
    await refresh();
    const invitation = invitationFrom(query);
    if (invitation) {
      query.delete("ref");
      history.replaceState(null,"","/cabinet" + (query.size ? "?" + query : ""));
      return sections.invite(invitation);
    }
    if (!current && !profile.pending_orders.length && query.has("tariff")) {
      const t = catalogue.tariffs.find(t => String(t.id) === query.get("tariff"));
      if (t?.tiers.some(item => String(item.device_limit) === query.get("devices"))) select("purchase");
      else report("Выбранный тариф недоступен. Выберите другой вариант.",true);
    }
  });
})();
