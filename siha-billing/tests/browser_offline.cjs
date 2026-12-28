// Feed ASGI HTML directly into Chromium. No web server or real browser profile.
const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const path = require("node:path");
const { cabinetTest } = require("./browser_cabinet.cjs");
const { chromium } = require("playwright-core");

async function check(browser, { url, html, csp }, assets) {
  const { origin, hostname } = new URL(url);
  assert.equal(hostname, "127.0.0.1");
  const ctx = await browser.newContext({ offline: true, serviceWorkers: "block" });
  const denied = [];
  let requests = 0;
  const billing = {rules:{threshold_kopecks:10000, bonus_kopecks:5000, rate_bps:1000,
                          active_draw:null, allow_referral:false}, draws:[], promos:[]};
  let policy = {ttl_hours:24, update_hours:24};
  let phone = null;
  let user = null;
  const siteCode = "A".repeat(22), address = "reader@example.invalid";
  const method = new URL(url).search;

  const cabinet = ["/cabinet","/mini"].includes(new URL(url).pathname) ? cabinetTest(new URL(url)) : null;
  let members = [{telegram_id:"123", role:"full"}];
  const edits = [];
  let tariffTickets = 0;
  let trial = {enabled:false, duration_days:3, price_kopecks:0, base_tickets:0};
  await ctx.routeWebSocket("**/*", socket => {
    denied.push("WebSocket");
    return socket.close();
  });
  await ctx.route("**/*", route => {
    const req = route.request();
    const target = new URL(req.url());
    requests++;
    if (target.origin !== origin || target.username || target.password) {
      denied.push(req.resourceType());
      return route.abort();
    }
    if (assets[target.pathname]) return route.fulfill(assets[target.pathname]);
    if (req.url() === url && req.isNavigationRequest()) {
      return route.fulfill({ contentType: "text/html; charset=utf-8", body: html,
                             headers: { "Content-Security-Policy": csp } });
    }
    if (/^\/admin\/static\/admin_dashboard\.(js|css)$/.test(target.pathname)) {
      return route.fulfill({ path: path.join(__dirname, "../frontend/static",
                                            path.basename(target.pathname)) });
    }
    if (target.pathname === "/admin/static/admin_access.css")
      return route.fulfill({path:path.join(__dirname, "../frontend/static/admin_access.css")});
    if (target.pathname === "/admin/api/telegram") {
      assert.deepEqual(req.postDataJSON(), {initData:"signed=fixture&user=example"});
      return route.fulfill({json:{status:"ok",role:"full"}});
    }
    if (target.pathname === "/admin/access" && req.isNavigationRequest())
      return route.fulfill({contentType:"text/html",body:"<h1>Права</h1>"});
    if (target.pathname === "/admin/api/access") {
      if (req.method() === "POST") {
        const change = req.postDataJSON();
        edits.push(change);
        members = members.filter(m => m.telegram_id !== change.telegram_id);
        if (change.role) members.push(change);
      }
      return route.fulfill({json:{self:"123",items:members}});
    }
    if (target.pathname === "/api/csrf") return route.fulfill({json:{token:"fixture"}});
    if (cabinet && target.pathname.startsWith("/api/v1/")) return cabinet.handle(route, target);
    if (target.pathname === "/cabinet" && req.isNavigationRequest() && user)
      return route.fulfill({ contentType:"text/html", body:"<h1>Кабинет</h1>" });
    if (target.pathname === "/api/v1/profile") {
      if (!user) return route.fulfill({status:401,json:{error:"login_required"}});
      const subscriptions = user.email && user.tg_id ? [2,5].map((n,i)=>({
        subscription_id:i+1, active:{device_limit:n},last_period:{ends_at:"2030-01-01T00:00:00Z"}
      })) : [];
      return route.fulfill({json:{user, subscriptions, referrals:{balance_kopecks:8000},draw:{code:"DEMO",tickets:5}}});
    }
    if (target.pathname.startsWith("/api/v1/auth/")) {
      assert.equal(req.method(),"POST");
      assert.equal(req.headers()["x-csrf-token"],"fixture");
      assert.equal(target.search, "");
      const data = req.postDataJSON();
      switch (target.pathname.slice("/api/v1/auth/".length)) {
        case "email/code":
          assert.equal(data.email,address);
          assert.equal(data.intent,user ? "link" : "register");
          return route.fulfill({json:{challenge:"a".repeat(32)}});
        case "login":
          if (data.password !== "demo-password") return route.fulfill({status:401,json:{error:"invalid_login"}});
          user = {email:address};
          break;
        case "register":
        case "link/email":
          assert.equal(data.challenge,"a".repeat(32));
          assert.equal(data.code, "12345678");
          assert.equal(data.password,"demo-password");
          user = {...user,email:data.email};
          break;
        case "telegram/code":
          assert.deepEqual(data,{initData:"signed=fixture&user=example",intent:"link"});
          return route.fulfill({json:{code:siteCode,expires_in:300}});
        case "telegram/redeem":
        case "link/telegram":
          assert.equal(data.code,siteCode);
          if (user) assert.equal(data.password, "demo-password");
          user = {...user,tg_id:"321"};
          break;
        case "logout": user = null; break;
        default: throw new Error("Unexpected authentication call");
      }
      return route.fulfill({json:{status:"ok"}});
    }
    if (["/api/v1/draw","/api/v1/draw/phone"].includes(target.pathname)) {
      if (req.method() === "POST") {
        assert.equal(req.headers()["x-csrf-token"], "fixture");
        phone = req.postDataJSON().phone;
      }
      return route.fulfill({json:{code:"WINTER",tickets:3,phone}});
    }
    if (target.pathname === "/admin/api/config/files")
      return route.fulfill({json:{status:"ok",files:[{name:"business_settings.json"}]}});
    if (target.pathname === "/admin/api/config/file")
      return route.fulfill({json:{status:"ok",content:"{}"}});
    if (target.pathname === "/admin/api/config/file/save") {
      assert.deepEqual(req.postDataJSON(), {name:"business_settings.json",content:'{"SESSION_TTL_DAYS":1}'});
      return route.fulfill({json:{status:"ok"}});
    }
    if (target.pathname === "/admin/api/config/tariff-tickets") {
      if (req.method() === "POST") tariffTickets = req.postDataJSON().base_tickets;
      return route.fulfill({json:{items:[{id:"1",name:"Тест",duration_days:3,is_active:true,base_tickets:tariffTickets}]}});
    }
    if (target.pathname === "/admin/api/config/draw-remind")
      return route.fulfill({json:{sent:1,failed:0,simulated:true}});
    if (target.pathname === "/admin/api/config/draw-phone")
      return route.fulfill({json:{status:"ok"}});
    if (target.pathname === "/admin/api/config/draw-export")
      return route.fulfill({json:{code:"WINTER",tickets:2,csv:"MQ==",xlsx:"Mg=="}});
    if (target.pathname === "/admin/api/config/device-policy") {
      if (req.method() === "POST") policy = req.postDataJSON();
      return route.fulfill({ json:policy });
    }
    if (target.pathname === "/admin/api/config/trial") {
      if (req.method() === "POST") trial = req.postDataJSON();
      return route.fulfill({ json: {status:"ok", trial} });
    }
    if (target.pathname === "/admin/api/config/billing") {
      if (req.method() === "POST") {
        const {tickets,...rules} = req.postDataJSON();
        billing.rules = rules;
        billing.draws = [{...tickets,code:rules.active_draw,allow_referral:rules.allow_referral,
                          tickets:3,participants:2,missing:1,eligible:2}];
      }
      return route.fulfill({ json:billing });
    }
    if (target.pathname === "/admin/api/config/promos") {
      const body = req.postDataJSON();
      if (body.disable) billing.promos[0].enabled = false;
      else billing.promos.push({...body, enabled:true, redeemed:0});
      return route.fulfill({json:{status:"ok"}});
    }
    if (target.pathname === "/admin/api/config/payments") {
      return route.fulfill({json:{items:[{payment_id:"test:001", result:"review",
        operation:"trial", amount_kopecks:"10001", received_at:"2030-01-01T00:00:00Z",
        user_id:"1", order_id:"sample"}]}});
    }
    // Local calls which require a session or live storage remain unavailable.
    return route.fulfill({ status: 403, json: { status: "disabled" } });
  });
  await ctx.exposeBinding("reportViolation", () => denied.push("CSP"));
  await ctx.addInitScript(() => {
    document.addEventListener("securitypolicyviolation", () => window.reportViolation());
  });
  const page = await ctx.newPage();
  if (new URL(url).pathname in views) {
    page.setDefaultTimeout(5000);
    page.on("pageerror", error => denied.push(error.message));
    await page.emulateMedia({reducedMotion:"reduce"});
    await page.setViewportSize({width:396,height:820});
  }
  const mini = new URL(url).pathname === "/admin/mini";
  const hash = mini || cabinet?.mini || method === "?mini" ? "#tgWebAppData=" + encodeURIComponent("signed=fixture&user=example") : "";
  await page.goto(url + hash, { waitUntil: "domcontentloaded", timeout: 10000 });
  if (mini) {
    await page.waitForURL(origin + "/admin/access", {timeout:5000});
    assert.equal(new URL(page.url()).hash,"");
  }
  if (new URL(url).pathname === "/admin/access") {
    page.setDefaultTimeout(4000);
    page.on("dialog", dialog => dialog.accept());
    await page.getByText("123 · Вы").waitFor();
    assert.equal(await page.locator("article button").count(),0);
    const telegram_id = "1234567890123456";
    await page.locator("input").fill(telegram_id);
    await page.getByText("Выдать доступ").click();
    await page.locator("article button").filter({hasText:"Полный доступ"}).click();
    await page.locator("article button").filter({hasText:"Только чтение"}).click();
    await page.locator("article button").filter({hasText:"Полный доступ"}).waitFor();
    await page.getByText("Отозвать",{exact:true}).click();
    await page.getByText("Доступ отозван.").waitFor();
    assert.deepEqual(edits,[
      {telegram_id, old_role:null, role:"read_only"},
      {telegram_id, old_role:"read_only", role:"full"},
      {telegram_id, old_role:"full", role:"read_only"},
      {telegram_id, old_role:"read_only", role:null}
    ]);
  }
  if (new URL(url).pathname in views) await checkPublic(page, new URL(url));
  if (cabinet) await cabinet.check(page);
  if (new URL(url).pathname === "/login" && (!method || method.startsWith("?ref="))) {
    await page.locator("[name=email]").fill(address);
    await page.locator("[name=password]").fill("demo-password");
    await page.locator("#submit").click();
    await page.waitForURL(origin + "/cabinet" + method);
  } else if (new URL(url).pathname === "/login") {
    const click = selector => page.locator(selector).click();
    const fill = (name, value) => page.locator("input[name=" + name + "]").fill(value);
    const enterMail = async () => {
      await fill("email",address);
      await click("#submit");
      await fill("code","12345678");
      await fill("password","demo-password");
      await click("#submit");
      await page.locator("#profile").waitFor();
    };
    if (method === "?mini") {
      assert.equal(new URL(page.url()).hash,"");
      await click("[data-intent=link]");
      await page.locator("#issued").waitFor();
      assert.equal(await page.locator("#transfer").inputValue(),siteCode);
    } else {
      await page.locator("#via-tg").waitFor();
      if (method.includes("tariff")) {
        await click("#via-tg");
        assert.equal(await page.locator("[name=password]").isVisible(),false);
        await fill("code",siteCode);
        await click("#submit");
        await page.locator("#profile:visible,#problem:not(:empty)").first().waitFor();
        assert.equal(await page.locator("#problem").textContent(),"");
        await click("#connect");
        await enterMail();
        assert.equal(await page.locator("#return").getAttribute("href"),"/cabinet?tariff=demo-90&devices=5");
      } else {
        await click("#back");
        await enterMail();
        await click("#logout");
        await fill("email",address);
        await fill("password","wrong");
        await click("#reveal");
        assert.equal(await page.locator("[name=password]").getAttribute("type"),"text");
        await click("#submit");
        await page.locator("#problem:not(:empty)").waitFor();
        await fill("password","demo-password");
        await click("#submit");
        await click("#connect");
        await fill("password","demo-password");
        await fill("code",siteCode);
        await click("#submit");
      }
      await page.locator(".contract").last().waitFor();
      assert.equal(await page.locator(".contract").count(),2);
      assert.equal(await page.locator("#connect").isVisible(),false);
      assert.equal(await page.locator("#mail-value").innerText(),address);
      if (process.env.IMPERIA_SHOTS) await page.screenshot({path:path.join(process.env.IMPERIA_SHOTS,"merged.png"),fullPage:true});
      await click("#logout");
      await page.locator("#via-tg").waitFor();
      assert.equal(await page.locator("input[name=password]").inputValue(),"");
    }
  }
  if (new URL(url).pathname === "/draw") {
    page.setDefaultTimeout(4000);
    await page.getByText("WINTER · Билетов 3").waitFor();
    await page.locator("input").fill("+00000000001");
    await page.getByText("Добавить номер телефона").click();
    await page.getByText("Номер сохранён.").waitFor();
    await page.locator("input").fill("00000000002");
    await page.getByText("Сохранить изменения").click();
    await page.getByText("Номер сохранён.").waitFor();
    assert.equal(phone, "00000000002");
  }
  if (new URL(url).search === "?viewer") {
    await page.getByText("Последние платежи").waitFor({timeout:5000});
    assert.equal(await page.locator("button,input,form,select").count(),0);
    assert.equal(await page.locator('[href="/admin/access"]').count(),0);
  } else if (new URL(url).pathname === "/admin") {
    page.setDefaultTimeout(4000);
    await page.locator("#tab-files").click();
    const editor = page.locator("#file-editor");
    await page.waitForFunction(() => document.querySelector("#file-editor textarea").value === "{}");
    await editor.locator("textarea").fill('{"SESSION_TTL_DAYS":1}');
    await editor.getByRole("button").click();
    await editor.getByText("Сохранено.", {exact:true}).waitFor();
    await page.locator("#tab-sub-settings").click();
    const settingsForm = page.locator("#device-policy");
    await settingsForm.locator("[name=ttl_hours]").fill("48");
    await settingsForm.locator("[name=update_hours]").fill("12");
    await settingsForm.getByRole("button").click();
    await settingsForm.getByText("Настройки сохранены.").waitFor();
    assert.deepEqual(policy, {ttl_hours:48, update_hours:12});
    await page.locator("#tab-trial").click();
    const form = page.locator("#trial-form");
    await form.getByRole("checkbox").check();
    await form.locator("[name=days]").fill("7");
    await form.locator("[name=tickets]").fill("1");
    await form.locator("[name=price]").fill("12,05");
    await form.getByRole("button").click();
    await form.getByText("Настройки сохранены.").waitFor();
    assert.deepEqual(trial, {enabled:true, duration_days:7, price_kopecks:1205, base_tickets:1});
    await page.locator("#tab-trial").click();
    await form.getByRole("checkbox").uncheck();
    await form.locator("[name=price]").fill("0");
    await form.getByRole("button").click();
    await form.getByText("Настройки сохранены.").waitFor();
    assert.deepEqual(trial, {enabled:false, duration_days:7, price_kopecks:0, base_tickets:1});
    await page.locator("#tab-plans").click();
    await page.locator("#ticket-tariffs input").fill("6");
    await page.locator("#ticket-tariffs button").click();
    await page.getByText("Сохранено для новых заказов.").waitFor();
    assert.equal(tariffTickets, 6);
    await page.locator("#tab-promo").click();
    const settings = page.locator("#referral-form");
    await settings.locator("[name=draw]").fill("WINTER");
    assert.equal(await settings.locator("[name=allow]").isChecked(), false);
    await settings.locator("[name=allow]").check();
    assert.equal(await settings.locator("[name=extra]").isChecked(), false);
    await settings.locator("[name=extra]").check();
    await settings.locator("[name=stepAmount]").fill("350");
    await settings.locator("[name=rate]").fill("12,50");
    await settings.getByRole("button").click();
    await settings.getByText("Настройки сохранены.").waitFor();
    assert.deepEqual(billing.rules, {threshold_kopecks:10000, bonus_kopecks:5000,
      rate_bps:1250, active_draw:"WINTER", allow_referral:true});
    assert.equal(billing.draws[0].step_kopecks,35000);
    assert.equal(billing.draws[0].extra_enabled,true);
    await page.locator("#draw-remind").click();
    await page.getByText(/Имитатор получил 1/).waitFor();
    await page.locator("#draw-export").click();
    await page.getByText(/Готово · Билетов — 2/).waitFor();
    for (const ext of ["csv","xlsx"]) {
      const promise = page.waitForEvent("download");
      await page.locator("[data-type="+ext+"]").click();
      assert.equal((await promise).suggestedFilename(), "VPN-Imperia-WINTER."+ext);
    }
    const support = page.locator("#draw-support");
    await support.locator("[name=user_id]").fill("1");
    await support.locator("[name=case]").fill("2");
    await support.locator("[name=phone]").fill("+00000000003");
    await support.getByRole("button").click();
    await support.getByText("Номер сохранён.").waitFor();
    const promo = page.locator("#discount-form");
    await promo.locator("[name=code]").fill("SPRING");
    await promo.locator("[name=kind]").selectOption("fixed");
    await promo.locator("[name=amount]").fill("25.10");
    await promo.locator("[name=uses]").fill("5");
    await promo.locator("[name=expiry]").fill("2099-12-31T12:00");
    await promo.getByRole("button").click();
    await page.locator("#discount-list").getByText("SPRING · 25,10 ₽").waitFor();
    assert.equal(billing.promos[0].value, 2510);
    await page.locator("#discount-list button").click();
    await page.locator("#discount-list").getByText(/Отключён/).waitFor();
    await page.locator("#tab-payments").click();
    await page.locator("#subscription-payments").getByText(/Нужна сверка.*100,01 ₽/).waitFor();
  }
  await page.waitForLoadState("networkidle", { timeout: 10000 });
  const foreign = await page.evaluate(() => {
    const actions = document.querySelectorAll("[src],[href],[action],[formaction],[poster]");
    return [...actions].filter(el => ["href", "src", "action", "formaction", "poster"].some(attr => {
      const value = el.getAttribute(attr);
      if (!value || value.startsWith("data:image/")) return false;
      const link = new URL(value, document.baseURI);
      return link.origin !== location.origin || link.username || link.password;
    })).length;
  });
  assert.equal(foreign, 0, "external DOM destinations");
  assert.ok(requests > 0);
  assert.deepEqual(denied, []);
  console.log(new URL(url).pathname, requests, "intercepted requests, 0 external");
  await ctx.close();
}

const views = {
  "/":"home", "/benefits":"benefits", "/pricing":"pricing", "/instructions":"instructions",
  "/cabinet":"cabinet", "/mini":"mini", "/login":"login", "/faq":"faq", "/terms":"terms", "/privacy":"privacy"
};

async function checkPublic(page, url) {
  const view = views[url.pathname];
  assert.equal(await page.locator("html").getAttribute("data-view"),view);
  assert.equal(await page.locator("h1").count(),1);
  if (view === "login" && !url.search) await page.locator("#via-tg").waitFor();
  if ((view === "cabinet" || view === "mini") && url.search !== "?guest") {
    await page.locator("#workspace").waitFor();
  }
  for (const width of [320,375,396,768,900,1280,1440]) {
    const height = width < 500 ? 820 : 900;
    await page.setViewportSize({width,height});
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth),
              view + " overflow at " + width);
    if ((view === "home" || (view === "login" && !url.search)) && process.env.IMPERIA_SHOTS && [396,1440].includes(width)) {
      await page.screenshot({path:path.join(process.env.IMPERIA_SHOTS,view+"-"+width+".png"),fullPage:true});
    }
  }
  await page.setViewportSize({width:396,height:820});
  if (view === "home") {
    assert.ok(await page.locator(".medallion img").evaluate(img => img.naturalWidth > 0));
    await page.locator(".grid-button").click();
    await page.locator("#navigation").waitFor();
    await page.keyboard.press("Tab");
    assert.ok(await page.locator("#navigation a").first().evaluate(a => document.activeElement === a));
    await page.keyboard.press("Escape");
    assert.equal(await page.locator("#navigation").isVisible(),false);
    assert.match(await page.locator(".actions [data-login]").getAttribute("href"),/^\/login\?tariff=/);
    await page.locator(".actions .primary").click();
    assert.equal(new URL(page.url()).hash,"#pricing");
    await page.locator(".tier:visible").last().click();
    assert.equal(await page.locator(".receipt [data-total]").innerText(),"1 800 ₽");
    await page.locator(".period").first().click();
    assert.equal(await page.locator(".tier:visible").count(),1);
    assert.equal(await page.locator(".receipt [data-total]").innerText(),"300 ₽");
    assert.equal(await page.locator(".offer strong").innerText(),"1 месяц · 2 устройства");
    await page.locator(".period").last().click();
    await page.locator(".tier:visible").last().click();
    await page.locator("[data-open=review]").click();
    assert.equal(await page.locator("#review [data-limit]").innerText(),"5");
    assert.equal(await page.locator("#review [data-total]").innerText(),"1 800 ₽");
    const link = new URL(await page.locator("#share-url").inputValue());
    assert.equal(link.origin,url.origin);
    assert.equal(link.pathname + link.search, "/pricing?tariff=demo-90&devices=5");
    assert.equal(await page.locator("#review [data-login]").getAttribute("href"),"/login"+link.search);
    await page.locator("#copy-choice").click();
    await page.locator("#copy-status:not(:empty)").waitFor();
    await page.keyboard.press("Escape");
    assert.equal(await page.locator("#review").isVisible(),false);
  }
  if (view === "pricing") {
    assert.equal(await page.locator(".receipt [data-total]").innerText(),url.search ? "1 800 ₽" : "900 ₽");
    await page.setViewportSize({width:1280,height:800});
    await page.locator(".period input:checked").focus();
    await page.keyboard.press("ArrowLeft");
    assert.equal(await page.locator(".receipt [data-total]").innerText(),"300 ₽");
  }
  if (view === "instructions" || view === "faq") {
    const item = page.locator("details").last();
    await item.locator("summary").click();
    assert.ok(await item.locator("p").isVisible());
    await item.locator("summary").click();
    assert.ok(!await item.locator("p").isVisible());
  }
  if (view === "terms" || view === "privacy") assert.ok(await page.locator(".draft").isVisible());
}

async function main() {
  const {pages,assets} = JSON.parse(execFileSync(process.argv[2] || "python",
    ["-I", "-B", path.join(__dirname, "browser_pages.py")], {encoding: "utf8", maxBuffer: 8 << 20}));
  assert.equal(pages.length, 29);
  const browser = await chromium.launch({
    executablePath: process.env.CHROME_BIN || undefined, headless: true,
    args: ["--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND",
           "--disable-component-update", "--disable-sync", "--no-first-run"]
  });
  try {
    for (const page of pages) await check(browser, page, assets);
  } finally {
    await browser.close();
  }
}

main().catch(error => { console.error(error.message); process.exitCode = 1; });
