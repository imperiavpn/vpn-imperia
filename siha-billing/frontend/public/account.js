"use strict";

function accountSections({el,body,sheet,show,report,run,node,button,count,date,rub,summary,copyLink,
                          actions,invoice,deductions}) {
  const title = "VPN Imperia";
  const tickets = n => count(n,"билет","билета","билетов");
  const topics = {connection:"Подключение",payment:"Оплата",devices:"Устройства",draw:"Розыгрыш",other:"Другое"};
  let profile;

  function update(data) {
    profile = data;
    const {code,phone,tickets:n} = data.draw;
    el("credit").textContent = rub(data.referrals.balance_kopecks);
    el("draw").querySelector("strong").textContent = code ? tickets(n) + " на розыгрыш" : "Розыгрыш";
    el("draw").querySelector("small").textContent = !code ? "Нет активной акции" :
      phone ? "Телефон добавлен" : "Добавить номер телефона";
  }

  function invite(invitation) {
    show("Приглашение друга",title);
    if (profile.referrals.invitation === invitation) {
      body.append(node("p","Это ваша ссылка. Поделитесь ею с друзьями."));
      return;
    }
    body.append(node("p","Друг будет получать бонусы за ваши оплаты."),
      button("Принять приглашение",async () => {
        await customerRequest("referrals/bind",{invitation});
        sheet.close();
        report("Приглашение принято.");
      }),button("Пропустить",() => sheet.close(),"text-link"));
  }

  function row(name,details,amount,cls="") {
    const entry = node("div","","entry-line");
    const text = node("div",name);
    text.append(node("small",details));
    entry.append(text,node("strong",amount,cls));
    return entry;
  }

  function ledger(entry) {
    const label = {first:"Первый платёж свыше порога",share:"Процент с оплаты",spend:"Списание"};
    const value = entry.amount_kopecks;
    return row(label[entry.kind],date(entry.confirmed_at), (value < 0 ? "−" : "+") + rub(Math.abs(value)),
      value < 0 ? "" : "gain");
  }

  function receipt(order) {
    const status = {confirmed:"Оплачено",expired:"Истёк",cancelled:"Отменён",pending:"Ожидает оплаты"};
    const name = actions[order.operation] + (order.subscription_id ? " · № " + order.subscription_id : "");
    const entry = node("details","","receipt");
    const header = node("summary");
    header.append(row(name,date(order.created_at) + " · " + status[order.status],rub(order.cash_kopecks)));
    entry.append(header,summary([["Устройства",order.device_limit],...deductions(order),
      [order.status === "confirmed" ? "Оплачено" : "К оплате",rub(order.cash_kopecks)]]));
    if (order.status === "pending") entry.append(button("Открыть счёт",() => invoice(order),"text-link"));
    return entry;
  }

  function historyList(page,path,format) {
    const list = node("div");
    const more = button("Показать ещё",async () => {
      page = await customerRequest(path + "?offset=" + page.next_offset);
      append();
    },"text-link");
    function append() {
      list.append(...page.items.map(format));
      more.hidden = page.next_offset == null;
    }
    append();
    if (!page.items.length) list.append(node("p","Здесь пока нет операций.","compact"));
    body.append(list,more);
  }

  async function friends() {
    const [ref,page] = await Promise.all([customerRequest("referrals"),customerRequest("referrals/history")]);
    profile.referrals = ref;
    update(profile);
    show("Пригласить друзей","Реферальная программа");
    const input = node("input");
    input.value = new URL("/login?ref=" + ref.invitation,location.origin).href;
    input.readOnly = true;
    input.setAttribute("aria-label","Реферальная ссылка");
    const rate = (ref.rate_bps/100).toLocaleString("ru-RU") + "%";
    body.append(node("p",rub(ref.bonus_kopecks) + " за первый платёж друга свыше " +
      rub(ref.threshold_kopecks) + ", затем " + rate + " с каждой оплаты."),
      ...copyLink(input),summary([["Приглашено",ref.invited],["Начислено",rub(ref.earned_kopecks)],
        ["Списано",rub(ref.spent_kopecks)],["Баланс",rub(ref.balance_kopecks)]]));
    if (!ref.spending_allowed) body.append(node("p","На время розыгрыша списание отключено.","compact"));
    body.append(node("h3","История операций"));
    historyList(page,"referrals/history",ledger);
  }

  async function orders() {
    const page = await customerRequest("orders");
    show("Мои заказы",title);
    body.append(node("p","Оплачено деньгами · " + rub(page.paid_kopecks)));
    historyList(page,"orders",receipt);
  }

  async function draw() {
    const result = await customerRequest("draw");
    profile.draw = result;
    update(profile);
    show(result.code ? tickets(result.tickets) : "Акций пока нет","Розыгрыш");
    if (result.code) {
      const card = node("div","","ticket");
      card.append(node("strong",result.code),node("span","Розыгрыш активен"));
      body.append(card);
      if (result.extra_enabled) {
        const step = result.step_kopecks;
        const remaining = Math.max(0,step-result.remainder_kopecks);
        body.append(node("p","Ещё билет за каждые " + rub(step) + ". " +
          (remaining ? "Осталось оплатить " + rub(remaining) + "." : "Зачтём при следующей оплате."),"compact"));
      }
      if (result.needs_phone) body.append(node("p","Добавьте телефон, чтобы попасть в список участников.","compact"));
    }
    const label = node("label","Телефон для связи","field");
    const phone = node("input");
    phone.type = "tel";
    phone.autocomplete = "tel";
    phone.placeholder = "+7 000 000-00-00";
    phone.maxLength = 48;
    phone.value = result.phone || "";
    label.append(phone);
    const save = button(result.phone ? "Сохранить изменения" : "Добавить номер телефона",async () => {
      profile.draw = await customerRequest("draw/phone",{phone:phone.value});
      update(profile);
      sheet.close();
      report("Телефон сохранён.");
    });
    phone.onkeydown = e => { if (e.key === "Enter") save.click(); };
    body.append(label,save);
  }

  function bubble(message) {
    const mine = message.direction === "in";
    const item = node("div","","bubble" + (mine ? " mine" : ""));
    item.append(node("small",(mine ? "Вы" : "Поддержка") + " · " + date(message.created_at,true)));
    if (message.text) item.append(node("div",message.text));
    if (message.downloadable) {
      const link = node("a","↓ " + (message.file_name || "Скачать файл"));
      link.href = "/api/v1/support/files/" + message.id;
      link.download = message.file_name || "attachment";
      item.append(link);
    }
    return item;
  }

  async function attachment(file) {
    if (!file.size || file.size > 2 * 1024 * 1024) throw new Error("file_size");
    if (file.name.length > 120 || /[\\/:\x00-\x1f\x7f]/.test(file.name)) throw new Error("file_name");
    const bytes = new Uint8Array(await file.arrayBuffer());
    let binary = "";
    for (let i=0;i<bytes.length;i+=8192) binary += String.fromCharCode(...bytes.subarray(i,i+8192));
    return {name:file.name,content:btoa(binary)};
  }

  async function support() {
    show("Поддержка",title);
    const chat = node("div","","chat");
    chat.setAttribute("aria-label","Переписка");
    chat.setAttribute("role","log");
    const topic = node("select");
    topic.setAttribute("aria-label","Тема обращения");
    for (const [id,label] of Object.entries(topics)) topic.add(new Option(label,id));
    const text = node("textarea");
    text.placeholder = "Ваше сообщение";
    text.setAttribute("aria-label",text.placeholder);
    text.maxLength = 4000;
    text.rows = 3;
    const file = node("input");
    file.type = "file";
    file.hidden = true;
    const attach = node("button","Прикрепить файл · до 2 МБ","text-link");
    attach.onclick = () => file.click();
    const remove = button("Убрать файл",() => { file.value = ""; file.onchange(); },"text-link");
    remove.hidden = true;
    let before,requestId;
    function resetId() { requestId = null; }
    text.oninput = topic.onchange = resetId;
    file.onchange = () => {
      resetId();
      remove.hidden = !file.files.length;
      attach.textContent = file.files[0]?.name || "Прикрепить файл · до 2 МБ";
    };
    const earlier = button("Ранее",async () => {
      const page = await customerRequest("support?before=" + before);
      const old = chat.scrollHeight;
      chat.prepend(...page.messages.map(bubble));
      before = page.before;
      earlier.hidden = !before;
      chat.scrollTop += chat.scrollHeight - old;
    },"text-link");
    const controls = node("div","","inline");
    const refresh = button("Обновить",() => load(),"text-link");
    controls.append(earlier,refresh);
    earlier.hidden = true;
    const send = button("Отправить",async () => {
      const selected = file.files[0];
      if (!text.value.trim() && !selected) return report("Напишите сообщение или добавьте файл.",true);
      requestId ||= crypto.randomUUID();
      const data = {request_id:requestId,topic:topic.value,text:text.value};
      if (selected) data.attachment = await attachment(selected);
      await customerRequest("support",data);
      text.value = file.value = "";
      file.onchange();
      await load();
    });
    const composer = node("div","","composer");
    composer.append(topic,text,file,attach,remove,send);
    composer.hidden = true;
    body.append(controls,chat,composer);
    async function load() {
      const page = await customerRequest("support");
      if (composer.hidden && page.session && Object.hasOwn(topics,page.topic)) topic.value = page.topic;
      composer.hidden = false;
      before = page.before;
      earlier.hidden = !before;
      chat.replaceChildren(...page.messages.map(bubble));
      if (!page.session) chat.append(node("small","Новое обращение"));
      chat.scrollTop = chat.scrollHeight;
      if (page.unread) await customerRequest("support/read",{});
    }
    await load();
  }

  for (const [id,open] of Object.entries({friends,orders,draw,support})) el(id).onclick = () => run(open);
  return {update,invite,draw};
}
