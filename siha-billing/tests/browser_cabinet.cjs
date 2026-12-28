// Offline responses only. PostgreSQL, real order pricing and HWID changes are checked separately.
const assert = require("node:assert/strict");
const path = require("node:path");

function cabinetTest(url) {
  const mini = url.pathname === "/mini";
  const scenario = url.search;
  const fresh = url.searchParams.has('ref') || scenario === "?new" || scenario === "?covered" || scenario === "?paid" || url.searchParams.has("tariff");
  const expired = scenario === "?expired";
  const now = Date.now(), day = 86400000;
  const at = days => new Date(now + days * day).toISOString();
  const offer = {id:12,name:"3 месяца",duration_days:90,
                 tiers:[{device_limit:2,total_kopecks:90000},{device_limit:5,total_kopecks:180000}]};
  const fixed = {id:11,name:"1 месяц",duration_days:30,tiers:[{device_limit:2,total_kopecks:30000}]};
  const trial = {tariff_id:15,duration_days:3,price_kopecks:["?paid","?covered"].includes(scenario) ? 1000 : 0};
  const plans = fresh ? [] : [2,5].slice(0,expired ? 1 : 2).map((n,i) => {
    const term = {ends_at:at(expired ? -1 : 30+i*20),starts_at:at(-60+i*20),
                  name:offer.name,tariff_id:12,device_limit:n,is_trial:false};
    const next = i ? {...term,device_limit:2,starts_at:term.ends_at,ends_at:at(140)} : null;
    const tail = next ? {...term,starts_at:next.ends_at,ends_at:at(230)} : term;
    return {subscription_id:41+i,active:expired ? null : term,last_period:tail,next_period:next,auto_renew:false};
  });
  const device = n => ({device_num:n,state:"active",bound_at:at(-5),last_seen_at:at(-.1*n)});
  const slots = {41:[device(1),device(2)],42:[device(7)],43:[]};
  const versions = {41:1,42:1};
  const created = [];
  let pending = null, signed = !mini;
  const ref = {invitation:"aaaa0000-0000-4000-8000-000000000001",balance_kopecks:8000,earned_kopecks:10000,
    spent_kopecks:2000,threshold_kopecks:10000,bonus_kopecks:5000,rate_bps:1000,invited:2,spending_allowed:scenario !== "?locked"};
  const draw = {code:expired ? null : "DEMO",tickets:fresh || expired ? 0 : 3,phone:null,
    needs_phone:!fresh && !expired,extra_enabled:true,step_kopecks:35000,remainder_kopecks:15000};
  const messages = [];
  let bound = null, unread = 0, retryId = null;
  const ledger = ["spend","share","first"].map((kind,i)=>({kind,amount_kopecks:i ? 5000 : -2000,confirmed_at:at(-i-1)}));
  function handle(route,target) {
    const req = route.request();
    const send = json => route.fulfill({json});
    const post = req.method() === "POST";
    const data = post && req.postDataJSON();
    if (post) assert.equal(req.headers()["x-csrf-token"],"fixture");
    const api = target.pathname.slice("/api/v1/".length);
    if (api === "auth/telegram") {
      assert.ok(mini && !signed);
      assert.deepEqual(data,{initData:"signed=fixture&user=example"});
      signed = true;
      return send({status:"ok"});
    }
    assert.ok(signed);
    if (scenario === "?guest") {
      assert.equal(api,"profile");
      return route.fulfill({status:401,json:{error:"login_required"}});
    }
    if (api === "profile") return send({user:{user_id:"88"},subscriptions:plans,trial_eligible:!plans.length,
      draw,referrals:ref,pending_orders:pending ? [pending] : []});
    if (api === "referrals") return send(ref);
    if (api === "referrals/history") {
      const offset = Number(target.searchParams.get("offset"));
      return send({items:ledger.slice(offset,offset+2),next_offset:offset ? null : 2});
    }
    if (api === "referrals/bind") {
      bound = data.invitation;
      return send({status:"ok"});
    }
    if (api === "draw") return send(draw);
    if (api === "draw/phone") {
      const phone = data.phone.replace(/[ ()-]/g,"");
      if (!/^\+?\d{7,15}$/.test(phone)) return route.fulfill({status:409,json:{error:"invalid_phone"}});
      return send(Object.assign(draw,{phone,needs_phone:false}));
    }
    if (api === "support/read") {
      unread = 0;
      return send({status:"ok"});
    }
    if (api === "support" && !post) {
      if (scenario === "?locked") return route.fulfill({status:503,json:{error:"offline"}});
      if (target.searchParams.has("before")) return send({messages:[{text:"Начало",created_at:at(-5)}],before:null});
      return send({messages,topic:"devices",unread,before:messages.length ? 7 : null,
        session:messages.length ? {id:5,status:"open"} : null});
    }
    if (api === "support") {
      assert.match(data.request_id,/^[a-f0-9-]{36}$/);
      if (data.attachment && !retryId) {
        retryId = data.request_id;
        return route.fulfill({status:503,json:{error:"offline"}});
      }
      if (data.attachment) {
        assert.equal(retryId,data.request_id);
        assert.equal(data.attachment.content,"c2FtcGxl");
        assert.equal(data.topic,"devices");
      }
      messages.push({id:7+messages.length,direction:"in",created_at:at(0),text:data.text,
        file_name:data.attachment?.name,downloadable:!!data.attachment});
      return send({message_id:messages.at(-1).id,session_id:5});
    }
    if (api === "orders" && !post) return send({items:created,paid_kopecks:0,next_offset:null});
    if (api === "tariffs") return send({tariffs:[fixed,offer],trial});
    if (api.startsWith("orders/") && api !== "orders/preview") {
      assert.ok(api.startsWith("orders/"+pending.order_id));
      if (!post) return send(pending);
      assert.ok(api.endsWith("/cancel"));
      pending.status = "cancelled";
      pending = null;
      return send({status:"cancelled"});
    }
    const sid = Number(target.searchParams.get("subscription_id"));
    const plan = plans.find(p => p.subscription_id === sid);
    if (plans.length) assert.ok(plan, "subscription_id must be scoped");
    if (api === "devices") {
      if (!post) return send({items:slots[sid]});
      assert.equal(sid,42);
      if (data.action === "rotate") {
        assert.equal(data.device_num,7);
        return send({status:"ok"});
      }
      assert.deepEqual(data,{action:"remove",device_num:7});
      slots[sid] = [];
      return send({status:"ok"});
    }
    if (api === "subscription/auto-renew") {
      assert.equal(sid,42);
      plan.auto_renew = data.enabled;
      return send(data);
    }
    if (api.startsWith("subscription/link")) {
      assert.ok(post);
      if (api.endsWith("/reissue")) versions[sid]++;
      return send({url:url.origin+"/sub/fixture-"+sid+"-"+versions[sid]});
    }
    assert.ok(["orders/preview","orders"].includes(api),api);
    const preview = api === "orders/preview";
    assert.deepEqual(Object.keys(data).filter(k=>!["promo_code","referral_kopecks"].includes(k)).sort(),preview ? ["devices","operation","tariff_id"] :
      ["devices","operation","order_id","tariff_id"]);
    const upgrade = data.operation === "upgrade", test = data.operation === "trial";
    const price = upgrade ? 30123 : test ? trial.price_kopecks :
      (data.tariff_id === 11 ? 30000 : data.devices === 2 ? 90000 : 180000);
    const promo = data.promo_code?.toUpperCase();
    if (promo && promo !== "GOLD") return route.fulfill({status:409,json:{error:"promo_unavailable"}});
    const discount = promo ? Math.min(price,10000) : 0;
    const order = {...data,subscription_id:sid || null,device_limit:data.devices,due_kopecks:price,
      promo_code:promo,discount_kopecks:discount,draw_code:draw.code,created_at:at(0),
      cash_kopecks:price-discount-(data.referral_kopecks||0),
      duration_days:test ? 3 : data.tariff_id === 11 ? 30 : 90, base_tickets:upgrade ? 0 : 1};
    if (preview) return send({...order,status:"preview"});
    assert.match(data.order_id,/^[a-f0-9-]{36}$/);
    assert.ok(!created.some(c => c.order_id === data.order_id));
    created.push(order);
    if (!order.cash_kopecks) {
      draw.tickets++;
      draw.needs_phone = !draw.phone;
      const term = {is_trial:true,tariff_id:15,device_limit:1,ends_at:at(3)};
      plans.push({subscription_id:43,active:term,last_period:term,auto_renew:false});
      return send({...order,status:"confirmed"});
    }
    pending = Object.assign(order,{status:"pending",expires_at:at(.01)});
    return send(pending);
  }

  async function check(page) {
    const click = selector => page.locator(selector).click();
    const button = name => page.getByRole("button",{name,exact:true}).click();
    const title = text => page.locator("#sheet-title").getByText(text,{exact:true}).waitFor();
    const close = () => click("#sheet .close");
    const shot = async name => {
      if (process.env.IMPERIA_SHOTS) {
        await page.screenshot({path:path.join(process.env.IMPERIA_SHOTS,name+".png"),fullPage:name.startsWith("cabinet")});
      }
    };
    if (scenario === "?guest") {
      await page.locator("#gate a").waitFor();
      assert.equal(await page.locator("#workspace").isVisible(),false);
      return;
    }
    assert.equal(new URL(page.url()).hash,"");
    if (mini) assert.equal(new URL(page.url()).pathname,"/cabinet");
    async function confirmOrder(operation, n, sid) {
      await button("Создать счёт");
      await title("Ожидает оплаты");
      const order = created.at(-1);
      assert.deepEqual([order.operation,order.device_limit,order.subscription_id],[operation,n,sid]);
      await button("Проверить статус");
      await page.getByText("Платёж ещё не поступил.").waitFor();
      await close();
      await click("#pending button");
      await button("Отменить заказ");
      await page.getByText("Заказ отменён.").waitFor();
      assert.equal(await page.locator("#pending button").count(),0);
    }
    const noOverflow = async () => assert.ok(await page.locator("#sheet").evaluate(s=>s.scrollWidth<=s.clientWidth));
    if (url.searchParams.has("ref")) {
      assert.equal(bound,null);
      await button("Принять приглашение");
      await page.getByText("Приглашение принято.").waitFor();
      assert.equal(bound,url.searchParams.get("ref"));
      assert.equal(new URL(page.url()).search,"");
      return;
    }
    if (scenario === "?locked") {
      await click("#extend");
      await button("Проверить заказ");
      await page.getByText(/Списание с баланса недоступно/).waitFor();
      assert.equal(await page.getByText(/Списать с баланса/).count(),0);
      await confirmOrder("renew",2,41);
      assert.equal(created[0].referral_kopecks,undefined);
      await click("#support");
      await page.locator("#message.error").waitFor();
      await button("Обновить");
      await page.locator("#message.error").waitFor();
      return;
    }
    if (fresh) {
      if (url.searchParams.has("tariff")) {
        assert.match(await page.locator("fieldset").last().locator('[aria-pressed=true]').innerText(),/5 устройств/);
        await button("Проверить заказ");
        await confirmOrder("purchase",5,null);
      } else {
        await click("#trial");
        if (scenario === "?paid") return confirmOrder("trial",1,null);
        if (scenario === "?covered") await button("Списать с баланса · 10 ₽");
        await button("Активировать");
        await page.locator("#notice").getByText(/Подписка активирована/).waitFor();
        await page.locator("#notice button").waitFor();
        if (scenario === "?covered") {
          assert.equal(created[0].referral_kopecks,1000);
          assert.equal(created[0].cash_kopecks,0);
          await click("#notice button");
          return title("1 билет");
        }
        assert.equal(await page.locator("#trial").isVisible(),false);
        assert.equal(await page.locator("#counter").innerText(),"0 из 1");
        await click("#extend");
        await button("Проверить заказ");
        await confirmOrder("purchase",2,43);
      }
      return;
    }
    if (expired) {
      await click("#draw");
      await title("Акций пока нет");
      await close();
      assert.equal(await page.locator("#replace").isVisible(),false);
      assert.equal(await page.locator("#upgrade").isVisible(),false);
      await click("#primary");
      await button("Проверить заказ");
      await confirmOrder("renew",2,41);
      return;
    }
    const size = mini ? 396 : 1440;
    await page.setViewportSize({width:size,height:mini ? 820 : 940});
    await shot("cabinet-"+size);
    if (mini) {
      await page.locator('.dock a[href="#slots"]').tap();
      await page.locator('.dock a[href="#slots"][aria-current="location"]').waitFor();
      await page.locator('.dock a[href="#overview"]').tap();
      await page.locator('.dock a[href="#overview"][aria-current="location"]').waitFor();
    }
    assert.equal(await page.locator("#counter").innerText(),"2 из 2");
    await click("#upgrade");
    await button("Рассчитать доплату");
    await page.getByText("301,23 ₽").waitFor();
    await shot("upgrade-"+size);
    await confirmOrder("upgrade",5,41);
    await button("Подписка № 42");
    await page.locator("#counter").getByText("1 из 5").waitFor();
    assert.match(await page.locator("#upcoming").innerText(),/2 устройства/);
    assert.equal(await page.locator("#upgrade").isVisible(),false);
    await click("#primary");
    assert.match(await page.locator("#body input").inputValue(),/fixture-42-1$/);
    await button("Скопировать ссылку");
    await page.locator("#message:not(:empty)").waitFor();
    await button("Пересоздать ссылку");
    await button("Отмена");
    assert.equal(versions[42],1);
    await click("#replace");
    await button("Создать новую ссылку");
    assert.match(await page.locator("#body input").inputValue(),/fixture-42-2$/);
    await close();
    await click("#auto");
    await button("Включить");
    await page.locator('#auto[aria-checked=true]').waitFor();
    await click(".slot:not(.free)");
    await button("Обновить ключ");
    await page.getByText(/Ключ обновлён/).waitFor();
    await click(".slot:not(.free)");
    await button("Отвязать устройство");
    await page.locator("#counter").getByText("0 из 5").waitFor();
    await click("#extend");
    await page.locator("fieldset").last().getByText("2 устройства",{exact:true}).click();
    await button("Проверить заказ");
    await page.getByText(/Останутся недавно/).waitFor();
    await confirmOrder("renew",2,42);
    await button("Подписка № 41");
    await page.locator("#counter").getByText("2 из 2").waitFor();
    await click("#primary");
    assert.match(await page.locator("#body input").inputValue(),/fixture-41-1$/);
    await close();
    assert.equal(versions[41],1);
    assert.equal(plans[0].auto_renew,false);
    assert.equal(created.length,2);
    await click("#friends");
    await title("Пригласить друзей");
    assert.equal(await page.getByLabel("Реферальная ссылка").inputValue(),url.origin+"/login?ref="+ref.invitation);
    await button("Скопировать ссылку");
    await page.locator("#message:not(:empty)").waitFor();
    await button("Показать ещё");
    await page.getByText(/Первый платёж/).waitFor();
    await noOverflow();
    await shot("friends-"+size);
    await close();
    await click("#extend");
    await button("Проверить заказ");
    const promo = page.getByLabel("Промокод",{exact:true});
    await promo.fill("BAD");
    await button("Применить");
    await page.getByText(/Промокод недействителен/).waitFor();
    assert.equal(await page.getByRole("button",{name:"Создать счёт"}).count(),0);
    await promo.fill("gold");
    await promo.press("Enter");
    await page.getByText("Промокод GOLD").waitFor();
    await button("Убрать промокод");
    await promo.fill("GOLD");
    await button("Применить");
    await button("Списать с баланса · 80 ₽");
    await button("Не списывать с баланса");
    await button("Списать с баланса · 80 ₽");
    await page.getByText("720 ₽",{exact:true}).waitFor();
    await noOverflow();
    await shot("promo-"+size);
    await confirmOrder("renew",2,41);
    assert.deepEqual([created.at(-1).promo_code,created.at(-1).referral_kopecks],["GOLD",8000]);
    await click("#orders");
    await click(".receipt:last-of-type summary");
    await page.getByText("−100 ₽").waitFor();
    await noOverflow();
    await close();
    await click("#draw");
    await title("3 билета");
    await shot("draw-"+size);
    const tel = page.getByLabel("Телефон для связи");
    await tel.fill("123");
    await button("Добавить номер телефона");
    await page.locator("#message.error").waitFor();
    await tel.fill("+0 000 000-00-01");
    await button("Добавить номер телефона");
    await page.getByText("Телефон сохранён.").waitFor();
    await click("#draw");
    await tel.waitFor();
    assert.equal(await tel.inputValue(),"+00000000001");
    await tel.fill("+00000000002");
    await button("Сохранить изменения");
    await page.getByText("Телефон сохранён.").waitFor();
    assert.equal(draw.phone,"+00000000002");
    await click("#support");
    await button("Отправить");
    await page.getByText(/Напишите сообщение/).waitFor();
    await page.locator("#sheet select").selectOption("devices");
    const textarea = page.locator("#sheet textarea");
    await textarea.fill("Как подключить планшет?");
    const file = page.locator("#sheet input[type=file]");
    await file.setInputFiles({name:"large.txt",mimeType:"text/plain",buffer:Buffer.alloc(2097153)});
    await button("Отправить");
    await page.getByText(/Выберите непустой/).waitFor();
    await button("Убрать файл");
    await file.setInputFiles({name:"пример.txt",mimeType:"text/plain",buffer:Buffer.from("sample")});
    await button("Отправить");
    await page.getByText(/Не удалось выполнить/).waitFor();
    await button("Отправить");
    await page.locator(".mine").waitFor();
    assert.equal(await page.locator(".mine a").getAttribute("href"),"/api/v1/support/files/7");
    assert.equal(messages.length,1);
    messages.push({direction:"out",created_at:at(0),text:"Откройте «Подключить VPN». <b>"});
    unread = 1;
    await textarea.fill("Спасибо!");
    await button("Обновить");
    await page.getByText(/Откройте .*<b>/).waitFor();
    assert.equal(await textarea.inputValue(),"Спасибо!");
    messages.at(-1).text = "Откройте «Подключить VPN» и скопируйте ссылку.";
    await button("Обновить");
    await page.getByText(/и скопируйте ссылку/).waitFor();
    await button("Ранее");
    await page.getByText("Начало",{exact:true}).waitFor();
    assert.equal(unread,0);
    await noOverflow();
    await shot("support-"+size);
    await button("Отправить");
    await page.locator(".mine").getByText("Спасибо!").waitFor();
    await close();
  }
  return {mini,handle,check};
}

module.exports = {cabinetTest};
