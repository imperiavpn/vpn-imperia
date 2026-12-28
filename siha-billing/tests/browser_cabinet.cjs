// Offline responses only. PostgreSQL, real order pricing and HWID changes are checked separately.
const assert = require("node:assert/strict");
const path = require("node:path");

function cabinetTest(url) {
  const mini = url.pathname === "/mini";
  const scenario = url.search;
  const fresh = scenario === "?new" || scenario === "?paid" || url.searchParams.has("tariff");
  const expired = scenario === "?expired";
  const now = Date.now(), day = 86400000;
  const at = days => new Date(now + days * day).toISOString();
  const offer = {id:12,name:"3 месяца",duration_days:90,
                 tiers:[{device_limit:2,total_kopecks:90000},{device_limit:5,total_kopecks:180000}]};
  const fixed = {id:11,name:"1 месяц",duration_days:30,tiers:[{device_limit:2,total_kopecks:30000}]};
  const trial = {tariff_id:15,duration_days:3,price_kopecks:scenario === "?paid" ? 1000 : 0};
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
      draw:{code:"DEMO",tickets:fresh ? 0 : 3},pending_orders:pending ? [pending] : []});
    if (api === "tariffs") return send({tariffs:[fixed,offer],trial});
    if (api.startsWith("orders/") && api !== "orders/preview") {
      assert.ok(api.startsWith("orders/"+pending.order_id));
      if (!post) return send(pending);
      assert.ok(api.endsWith("/cancel"));
      pending = null;
      return send({status:"cancelled"});
    }
    const sid = Number(target.searchParams.get("subscription_id"));
    const plan = plans.find(p => p.subscription_id === sid);
    if (plans.length) assert.ok(plan, "subscription_id must be scoped");
    if (api === "devices") {
      if (!post) return send({items:slots[sid]});
      assert.equal(sid,42);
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
    assert.deepEqual(Object.keys(data).sort(),preview ? ["devices","operation","tariff_id"] :
      ["devices","operation","order_id","tariff_id"]);
    const upgrade = data.operation === "upgrade", test = data.operation === "trial";
    const price = upgrade ? 30123 : test ? trial.price_kopecks :
      (data.tariff_id === 11 ? 30000 : data.devices === 2 ? 90000 : 180000);
    const order = {...data,subscription_id:sid || null,device_limit:data.devices,cash_kopecks:price,
      duration_days:test ? 3 : data.tariff_id === 11 ? 30 : 90, base_tickets:upgrade ? 0 : 1};
    if (preview) return send({...order,status:"preview"});
    assert.match(data.order_id,/^[a-f0-9-]{36}$/);
    assert.ok(!created.some(c => c.order_id === data.order_id));
    created.push(order);
    if (!price) {
      const term = {is_trial:true,tariff_id:15,device_limit:1,ends_at:at(3)};
      plans.push({subscription_id:43,active:term,last_period:term,auto_renew:false});
      return send({...order,status:"confirmed"});
    }
    pending = {...order,status:"pending",expires_at:at(.01)};
    return send(pending);
  }

  async function check(page) {
    const click = selector => page.locator(selector).click();
    const button = name => page.getByRole("button",{name,exact:true}).click();
    const title = text => page.locator("#sheet-title").getByText(text,{exact:true}).waitFor();
    const close = () => click("#sheet .close");
    const shot = async name => {
      if (process.env.IMPERIA_SHOTS) {
        await page.screenshot({path:path.join(process.env.IMPERIA_SHOTS,name+".png"),fullPage:!name.startsWith("upgrade")});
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
    if (fresh) {
      if (url.searchParams.has("tariff")) {
        assert.match(await page.locator("fieldset").last().locator('[aria-pressed=true]').innerText(),/5 устройств/);
        await button("Проверить заказ");
        await confirmOrder("purchase",5,null);
      } else {
        await click("#trial");
        if (scenario === "?paid") return confirmOrder("trial",1,null);
        await button("Активировать");
        await page.getByText("Подписка активирована.").waitFor();
        assert.equal(await page.locator("#trial").isVisible(),false);
        assert.equal(await page.locator("#counter").innerText(),"0 из 1");
        await click("#extend");
        await button("Проверить заказ");
        await confirmOrder("purchase",2,43);
      }
      return;
    }
    if (expired) {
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
  }
  return {mini,handle,check};
}

module.exports = {cabinetTest};
