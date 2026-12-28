"use strict";

(() => {
  const el = id => document.getElementById(id);
  const form = el("credentials");
  const {email, password, code} = form.elements;
  const initData = new URLSearchParams(location.hash.slice(1)).get("tgWebAppData");
  if (initData) history.replaceState(null, "", location.pathname + location.search);
  const query = new URLSearchParams(location.search);
  const tariff = query.get("tariff"), devices = query.get("devices");
  if (/^(demo-)?[1-9]\d{0,18}$/.test(tariff) && /^[1-9]\d{0,9}$/.test(devices)) {
    el("return").href = "/pricing?" + new URLSearchParams({tariff,devices});
    el("return").textContent = "Вернуться к выбранному тарифу";
  }
  const errors = {
    invalid_login:"Проверьте почту и пароль.",
    invalid_address:"Проверьте адрес электронной почты.",
    invalid_credentials:"Проверьте пароль и запросите новый код.",
    password_length:"Новый пароль должен содержать от 10 символов до 72 байт.",
    invalid_code:"Код неверный или уже не действует.",
    invalid_launch:"Запустите Mini App заново из Telegram.",
    try_later:"Слишком много попыток. Попробуйте позже.",
    already_linked:"Один из способов входа уже привязан. Проверьте профиль.",
    reauthenticate:"Войдите заново и повторите привязку в течение 15 минут.",
    login_required:"Нужно войти в кабинет заново.",
    mail_unavailable:"На тестовом стенде отправка писем отключена.",
    telegram_not_configured:"На тестовом стенде Telegram ещё не подключён.",
    access_denied:"Нет доступа к этому аккаунту.",
    conflict:"Не удалось завершить операцию. Если у вас есть аккаунт, войдите в него."
  };
  let mode, user, challenge, busy = false;

  async function request(path, data) {
    const options = {cache:"no-store", credentials:"same-origin"};
    if (data) {
      const csrf = await fetch("/api/csrf", options);
      if (!csrf.ok) throw new Error();
      options.method = "POST";
      options.headers = {"Content-Type":"application/json","X-CSRF-Token":(await csrf.json()).token};
      options.body = JSON.stringify(data);
    }
    const result = await fetch("/api/v1/" + path, options);
    const value = await result.json();
    if (result.status === 401 && path === "profile") return null;
    if (!result.ok) throw new Error(value.error);
    return value;
  }

  async function run(task) {
    if (busy) return;
    busy = true;
    el("problem").textContent = "";
    const buttons = document.querySelectorAll(".entry button");
    buttons.forEach(b => b.disabled = true);
    el("notice").textContent = "Подождите…";
    try {
      await task();
    } catch (error) {
      el("problem").textContent = errors[error.message] || "Не удалось выполнить запрос. Попробуйте ещё раз.";
    } finally {
      if (el("notice").textContent === "Подождите…") el("notice").textContent = "";
      buttons.forEach(b => b.disabled = false);
      busy = false;
    }
  }

  function show(id, title) {
    for (const section of ["methods","mini","issued","profile","credentials"]) el(section).hidden = section !== id;
    form.reset();
    password.type = "password";
    el("reveal").setAttribute("aria-pressed","false");
    el("heading").textContent = title;
    el("heading").focus({preventScroll:true});
    el("problem").textContent = el("notice").textContent = "";
  }

  function entry(next, proof=null) {
    mode = next;
    challenge = proof?.challenge;
    const saved = email.value;
    const signingIn = mode === "login";
    const telegram = mode === "telegram" || mode === "linkTelegram";
    const link = mode.startsWith("link");
    const start = !telegram && !signingIn && !proof;
    show("credentials", {login:"Войти в кабинет", register:"Создать аккаунт", telegram:"Вход через Telegram",
      linkEmail:"Привязать почту", linkTelegram:"Привязать Telegram"}[mode]);
    el("methods").hidden = !signingIn;
    for (const [field, hidden] of [[email,telegram],[password,start || mode === "telegram"],[code,!proof && !telegram]]) {
      field.disabled = field.parentElement.hidden = hidden;
    }
    email.readOnly = !!proof;
    if (proof) email.value = saved;
    password.autocomplete = mode === "register" ? "new-password" : "current-password";
    password.minLength = mode === "register" ? 10 : 1;
    code.inputMode = telegram ? "text" : "numeric";
    code.setAttribute("minlength", telegram ? "22" : "8");
    code.setAttribute("maxlength", telegram ? "22" : "8");
    el("otp").querySelector("span").textContent = telegram ? "Код из Telegram" : "Код из письма";
    el("secret").querySelector("span").textContent = mode === "register" ? "Придумайте пароль" : "Пароль";
    let hint = "";
    if (telegram) hint = "В Mini App @test_my_vpnbot выберите «" +
      (link ? "Код для привязки Telegram" : "Код для входа на сайте") + "». Вставьте код в течение 5 минут.";
    if (mode === "linkTelegram") hint += " Подтвердите пароль для " + user.email + ".";
    if (start) hint = "Отправим на почту одноразовый код. Он действует 15 минут.";
    if (proof) hint = link ? "Для существующего аккаунта введите его пароль. Для нового придумайте пароль от 10 символов." :
      "Проверьте почту и придумайте пароль от 10 символов.";
    if (mode === "linkEmail") hint = "Telegram ID " + user.tg_id + ". " + hint;
    el("hint").textContent = hint;
    el("warning").hidden = !link || start;
    el("submit").querySelector("span").textContent = start ? "Получить код" :
      link ? "Подтвердить объединение" : mode === "register" ? "Создать аккаунт" : "Войти";
    el("back").textContent = signingIn ? "Создать аккаунт" : link ? "Отмена" : "Назад";
    el("resend").hidden = !proof;
  }

  function profile(data) {
    if (!data) {
      user = null;
      el("plans").replaceChildren();
      for (const id of ["mail-value","tg-value","rewards"]) el(id).textContent = "";
      entry("login");
      return;
    }
    user = data.user;
    show("profile", "Личный кабинет");
    el("mail-value").textContent = user.email || "Не привязана";
    el("tg-value").textContent = user.tg_id || "Не привязан";
    el("connect").hidden = !!(user.email && user.tg_id);
    el("connect").textContent = user.email ? "Привязать Telegram" : "Привязать почту";
    el("plans").replaceChildren();
    for (const plan of data.subscriptions) {
      const card = document.createElement("div");
      card.className = "contract";
      const name = document.createElement("strong");
      name.textContent = "Подписка № " + plan.subscription_id;
      const date = new Date(plan.last_period.ends_at).toLocaleDateString("ru-RU");
      const details = plan.active ? "До " + date + " · Устройств " + plan.active.device_limit : "Истекла " + date;
      card.append(name, details);
      el("plans").append(card);
    }
    const money = (data.referrals.balance_kopecks / 100).toLocaleString("ru-RU");
    el("rewards").textContent = "Реферальный баланс " + money + " ₽" + (data.draw.code ? " · Билетов " + data.draw.tickets : "");
  }

  async function send() {
    const intent = mode === "register" ? "register" : "link";
    entry(mode, await request("auth/email/code", {email:email.value, intent}));
    code.focus();
  }
  async function finish(path, data) {
    await request("auth/" + path, data);
    form.reset();
    profile(await request("profile"));
    if (path.startsWith("link/")) el("notice").textContent = "Теперь доступны оба способа входа.";
  }

  form.addEventListener("submit", event => {
    event.preventDefault();
    run(async () => {
      const data = Object.fromEntries(new FormData(form));
      if (data.code) data.code = data.code.trim();
      if (mode === "login") return finish("login", data);
      if (mode === "telegram") return finish("telegram/redeem", data);
      if (mode === "linkTelegram") return finish("link/telegram", data);
      if (!challenge) return send();
      await finish(mode === "register" ? "register" : "link/email", {...data,challenge});
    });
  });
  el("via-tg").onclick = () => entry("telegram");
  el("resend").onclick = () => run(send);
  el("back").onclick = () => user ? run(async () => profile(await request("profile"))) :
    entry(mode === "login" ? "register" : "login");
  el("connect").onclick = () => entry(user.email ? "linkTelegram" : "linkEmail");
  el("reveal").onclick = () => {
    const reveal = password.type === "password";
    password.type = reveal ? "text" : "password";
    el("reveal").setAttribute("aria-pressed", String(reveal));
  };
  el("logout").onclick = () => run(async () => {
    await request("auth/logout", {});
    profile(null);
  });
  el("enter-mini").onclick = () => run(() => finish("telegram", {initData}));
  for (const button of document.querySelectorAll("[data-intent]")) {
    button.onclick = () => run(async () => {
      const intent = button.dataset.intent;
      const result = await request("auth/telegram/code", {initData,intent});
      show("issued", intent === "login" ? "Код для входа" : "Код для привязки");
      el("transfer").value = result.code;
      setTimeout(() => {
        el("transfer").value = "";
        el("issued").hidden = true;
        el("notice").textContent = "Код истёк. Запустите Mini App заново.";
      }, result.expires_in * 1000);
    });
  }
  el("copy-code").onclick = async () => {
    try {
      await navigator.clipboard.writeText(el("transfer").value);
      el("notice").textContent = "Код скопирован.";
    } catch {
      el("transfer").select();
      el("notice").textContent = "Скопируйте выделенный код.";
    }
  };
  window.addEventListener("pageshow", event => { if (event.persisted) location.reload(); });
  if (initData) show("mini", "Telegram");
  else run(async () => {
    entry("login");
    profile(await request("profile"));
  });
})();
