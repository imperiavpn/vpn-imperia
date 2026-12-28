// Feed ASGI HTML directly into Chromium. No web server or real browser profile.
const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const path = require("node:path");
const { cabinetTest } = require("./browser_cabinet.cjs");
const { chromium } = require("playwright-core");

async function check(browser, { url, html, csp }, assets, pages) {
  const { origin, hostname } = new URL(url);
  assert.equal(hostname, "127.0.0.1");
  const touch = ["/mini","/admin/mini"].includes(new URL(url).pathname);
  const ctx = await browser.newContext({offline:true,serviceWorkers:"block",isMobile:touch,hasTouch:touch});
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
  const mini = new URL(url).pathname === "/admin/mini";
  const viewer = method === "?viewer";
  const plans = [{id:1,name:"3 месяца",duration_days:90,is_active:true,base_tickets:3,
    tiers:[{device_limit:2,total_kopecks:90000},{device_limit:5,total_kopecks:180000}]},
    {id:2,name:"1 месяц",duration_days:30,is_active:true,base_tickets:1,tiers:[{device_limit:2,total_kopecks:30000}]}];
  const nodes = [{id:1,label:"Финляндия",enabled:true,status:"isolated"}];
  const pools = [{id:1,label:"Нидерланды",node_ids:[1],revision:1}];
  let agentReport = {run:null,items:[]}, custom = [];
  const templates=[],operations=[],channels=[],issued=[];
  const defaults=JSON.parse(require("node:fs").readFileSync(path.join(__dirname,"../landing.json.example"),"utf8"));
  let publication={defaults,sections:structuredClone(defaults),revision:"abc"};
  const cases = [{session_id:2,thread_id:3,user_id:"1",topic:"devices",last_msg_at:"2030-01-01T10:00:00Z"}];
  const messages = [{direction:"in",id:9,text:"Как добавить устройство?",created_at:cases[0].last_msg_at,
    downloadable:true,file_name:"screen.png"}];
  if (viewer) {
    billing.rules.active_draw = "WINTER";
    billing.draws = [{code:"WINTER",extra_enabled:true,step_kopecks:35000,tickets:15,participants:8,missing:1,eligible:12}];
    billing.promos = [{code:"IMPERIA",kind:"percent",value:1500,enabled:true,max_uses:100,redeemed:28}];
  } else Object.assign(nodes[0],{origin:"https://first.invalid",revision:1});
  function inventory(route,target) {
    const req = route.request();
    const post = req.method() === "POST";
    const data = post && req.postDataJSON();
    const send = json => route.fulfill({json});
    const api = target.pathname.slice("/admin/api/v1/".length);
    if (viewer) assert.ok(!post && ["summary","nodes","tariffs","pools"].includes(api));
    if (api === "summary") return send({role:viewer?"read_only":"full",accounts:128,active:96,open_cases:cases.length});
    if (api === "tariffs") {
      if (!post) return send({items:plans});
      const item = {...data,id:plans.length+1};
      if (data.previous) plans.splice(plans.findIndex(p=>p.id === data.previous),1);
      plans.unshift(item);
      return send({id:item.id});
    }
    if (api === "pools") {
      if (!post) return send({items:pools});
      if (data.id) Object.assign(pools.find(p=>p.id === data.id),data,{revision:data.revision+1});
      else pools.push({...data,id:pools.length+1,revision:1});
      return send({id:data.id || pools.length});
    }
    if (api === "pools/subscription") {
      if (!post) return send({id:41,pool_ids:custom,inherited:[1]});
      custom = data.pool_ids;
      return send({ok:true});
    }
    if(api==="content"){
      if(post)publication={...publication,sections:data.sections};
      return send(publication);
    }
    if(api==="nodes/bootstrap"){
      if(!post)return send({items:issued,public_key:"Демо · SSH",parents:[]});
      if(data.action==="revoke"){issued.length=0;return send({ok:true});}
      const item={...data,name:"sample",state:"new",expires:"2030-01-01T10:00:00Z"};
      issued.push(item);
      return send({...item,command:"Демо · команда для "+data.label});
    }
    if(api==="nodes/channels"){
      if(!post)return send({items:channels});
      const index=channels.findIndex(c=>c.name===data.name);
      if(index>=0)channels.splice(index,1);
      if(data.action!=="delete")channels.push({...data,name:"demo",label:data.label||"Демо",revision:1,base_url:data.base_url||""});
      return send({token:"Демо · токен не выпускается"});
    }
    if(api==="nodes/enroll")return send({id:data.card_id||nodes.length+1});
    if(api==="nodes/catalog"){
      if(!post)return send({items:templates});
      const index=templates.findIndex(t=>t.name===data.name && t.kind===data.kind);
      if(index>=0)templates.splice(index,1);
      if(!data.remove)templates.push({...data,revision:(data.revision||0)+1});
      return send({ok:true});
    }
    if(api==="nodes/operations") return send({items:operations});
    if(api==="nodes/egress-key")return send({authorized:"Демо · ключ не создаётся"});
    if(api==="nodes/test-panel")return send({outcome:"simulated",result:{ok:true,inbounds:[{id:1,port:443,remark:"NL"}]}});
    if(api==="nodes/operation"&&data.action==="inbounds")return send({result:{ok:true,results:nodes.map(n=>({
      id:n.id,revision:n.revision,ok:true,inbounds:n.profile?.inbounds||[]}))}});
    if(api==="nodes/operation"){
      const row=nodes.find(x=>x.id===data.id);
      if(!data.dry_run&&row){
        row.state||={};
        if(data.action==="egress-back"){
          row.bek_up_at=data.remove?null:new Date().toISOString();
          if(data.remove)Object.assign(row.profile,{bek_host:"",bek_name:"",bek_ssh_port:null});
          row.revision++;
        }
        if(data.action==="link-origin") row.state.links=Object.fromEntries(nodes.filter(x=>x.id!==row.id&&
          !x.profile?.is_origin&&(row.profile.all_exits||row.exit_ids.includes(x.id))).map(x=>[x.id,x.label]));
      }
      const outcome=data.dry_run?"planned":"simulated";
      operations.unshift({started_at:new Date().toISOString(),node_id:row?.id,verb:data.action,outcome});
      return send({outcome,result:{ok:true,steps:(data.action==="egress-back"?
        (data.remove?["egress-via","egress-gw"]:["egress-gw","egress-via"]):[data.action]).map(verb=>({verb}))}});
    }
    if (api === "nodes/updates") return send(agentReport);
    if (api === "nodes/update-agents") {
      assert.deepEqual(data,{});
      agentReport = {run:{started_at:new Date().toISOString()},items:nodes.map(n=>({
        node_id:n.id,label:n.label,outcome:n.enabled?"simulated":"disabled"}))};
      return send(agentReport);
    }
    if (api === "nodes/delete" || api === "pools/delete") {
      const list = api.startsWith("pools") ? pools : nodes;
      const i = list.findIndex(n=>n.id===data.id && n.revision===data.revision);
      assert.ok(i >= 0);
      list.splice(i,1);
      return send({ok:true});
    }
    if (api === "nodes") {
      if (!post) return send({items:nodes});
      if(data.profile){
        data.has_credentials=!!(data.profile.api_token||data.profile.password);
        delete data.profile.api_token;
        delete data.profile.password;
      }
      if(data.pool_ids)for(const pool of pools){
        pool.node_ids=pool.node_ids.filter(i=>i!==(data.id||nodes.length+1));
        if(data.pool_ids.includes(pool.id))pool.node_ids.push(data.id||nodes.length+1);
      }
      if (data.id) {
        const node = nodes.find(n=>n.id===data.id);
        assert.equal(data.revision,node.revision);
        Object.assign(node,data,{revision:data.revision+1,status:"unknown"});
      } else nodes.push({...data,id:2,revision:1,status:"unknown"});
      return send({id:data.id || 2});
    }
    if (api === "nodes/check") {
      const row = nodes.find(n=>n.id === data.id);
      assert.equal(data.revision,row.revision);
      row.status = row.origin === "https://demo.invalid" ? "simulated" : "isolated";
      return send({status:row.status});
    }
    if (api === "support") return send({items:cases});
    if (api === "support/history") {
      assert.equal(target.searchParams.get("thread_id"),"3");
      return send({messages,session:{id:2}});
    }
    if (api === "support/reply") {
      assert.equal(data.session_id,2);
      assert.equal(data.attachment.content,"dGVzdA==");
      messages.push({direction:"out",text:data.text,created_at:cases[0].last_msg_at});
      return send({message_id:10,session_id:2});
    }
    if (api === "support/close") {
      assert.equal(data.session_id,2);
      cases.pop();
      return send({status:"closed"});
    }
    throw Error("Unexpected admin request");
  }

  let trial = {enabled:false, duration_days:3, price_kopecks:0, base_tickets:0};
  await ctx.routeWebSocket("**/*", socket => {
    denied.push("WebSocket");
    return socket.close();
  });
  await ctx.route("**/*", route => {
    const req = route.request();
    const target = new URL(req.url());
    requests++;
    if (target.origin === origin && target.pathname.startsWith("/admin/api/") && viewer && target.pathname !== "/admin/api/telegram")
      assert.equal(req.method(),"GET");
    if (target.origin !== origin || target.username || target.password) {
      denied.push(req.resourceType());
      return route.abort();
    }
    if (mini && target.pathname === "/admin" && req.isNavigationRequest()) {
      const dashboard = pages.find(p=>p.url === origin + "/admin" + method);
      return route.fulfill({contentType:"text/html; charset=utf-8",body:dashboard.html,
        headers:{"Content-Security-Policy":dashboard.csp}});
    }
    if (target.pathname.startsWith("/admin/api/v1/config/"))
      target.pathname = target.pathname.replace("/v1/","/");
    if (target.pathname.startsWith("/admin/api/v1/")) return inventory(route,target);
    if (assets[target.pathname]) return route.fulfill(assets[target.pathname]);
    if (req.url() === url && req.isNavigationRequest()) {
      return route.fulfill({ contentType: "text/html; charset=utf-8", body: html,
                             headers: { "Content-Security-Policy": csp } });
    }
    if (/^\/admin\/static\/admin_(dashboard|inventory|nodes|studio)\.(js|css)$/.test(target.pathname)) {
      return route.fulfill({ path: path.join(__dirname, "../frontend/static",
                                            path.basename(target.pathname)) });
    }
    if (target.pathname === "/admin/static/admin_access.css")
      return route.fulfill({path:path.join(__dirname, "../frontend/static/admin_access.css")});
    if (target.pathname === "/admin/api/telegram") {
      assert.deepEqual(req.postDataJSON(), {initData:"signed=fixture&user=example"});
      return route.fulfill({json:{status:"ok",role:viewer?"read_only":"full"}});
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
    if (target.pathname === "/admin/api/config/draw-remind")
      return route.fulfill({json:{sent:1,failed:0,simulated:true}});
    if (target.pathname === "/admin/api/config/draw-phone")
      assert.deepEqual(req.postDataJSON(),{user_id:"1",case:"2",phone:"+00000000003"});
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
      return route.fulfill({ json: {status:"ok", trial,pool_ids:trial.pool_ids} });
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
  if (new URL(url).pathname.startsWith("/admin")) {
    page.on("pageerror",error=>denied.push(error.message));
    await page.setViewportSize({width:mini ? 396 : 1440,height:mini ? 820 : 940});
  }
  if (new URL(url).pathname in views) {
    page.setDefaultTimeout(5000);
    page.on("pageerror", error => denied.push(error.message));
    await page.emulateMedia({reducedMotion:"reduce"});
    await page.setViewportSize({width:396,height:820});
  }

  const hash = mini || cabinet?.mini || method === "?mini" ? "#tgWebAppData=" + encodeURIComponent("signed=fixture&user=example") : "";
  await page.goto(url + hash, { waitUntil: "domcontentloaded", timeout: 10000 });
  if (mini) {
    await page.waitForURL(origin + "/admin", {timeout:5000});
    assert.equal(new URL(page.url()).hash,"");
  }
  const author = "Muhammad Amadi (@MuhammadAmadi, type.92@mail.ru)";
  assert.ok(html.includes(`<meta name="author" content="` + author + `">`));
  assert.equal(await page.locator('meta[name="author"]').getAttribute("content"),author);
  if (new URL(url).pathname.startsWith("/admin")) {
    const signature = page.locator("footer.signature");
    assert.equal(await signature.textContent(),"Разработка и поддержка: @MuhammadAmadi · type.92@mail.ru");
    assert.ok(await signature.isVisible());
  }
  if (["/admin/login","/admin/access","/draw"].includes(new URL(url).pathname)) {
    for (const width of [320,396,768,1440]) {
      await page.setViewportSize({width,height:width===768?360:800});
      await checkFit(page, new URL(url).pathname);
    }
  }
  if (new URL(url).pathname === "/admin/login") {
    await page.setViewportSize({width:320,height:480});
    await page.locator("#pass").fill("demo-password");
    await page.keyboard.press("Enter");
    await page.getByText("Вход недоступен. Повторите попытку.").waitFor({timeout:3000});
    assert.ok(await page.locator("form button").isEnabled());
    await checkFit(page,"admin login failure");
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
  if (new URL(url).pathname === "/admin" || mini) {
    await page.locator(viewer ? "#summary section" : "#plan-list article").first().waitFor({timeout:5000});
    await page.locator("#stats strong").first().waitFor({timeout:5000});
    for (const width of [320,375,768,899,900,1024,mini?396:1440]) {
      await page.setViewportSize({width,height:mini?820:940});
      await checkFit(page,viewer?"reader":"admin");
    }
    if (!viewer) {
      assert.ok(await page.locator(".layout nav button").evaluateAll(items=>items.every(b=>b.scrollWidth<=b.clientWidth)));
    }
    if (process.env.IMPERIA_SHOTS) {
      const name = "admin-" + (viewer?"reader-":"full-") + (mini?"396":"1440") + ".png";
      await page.screenshot({path:path.join(process.env.IMPERIA_SHOTS,name),fullPage:true});
    }
  }
  if (viewer) {
    assert.equal(await page.locator("#view-tokens,#view-content,#view-templates,#view-inputs").count(),0);
    await page.getByText("Последние платежи").waitFor({timeout:5000});
    assert.equal(await page.locator("button,input,form,select").count(),0);
    assert.equal(await page.locator('[href="/admin/access"]').count(),0);
  } else if (new URL(url).pathname === "/admin" || mini) {
    page.setDefaultTimeout(4000);
    if (mini) {
      const toggle = page.getByRole("button",{name:"Все разделы"});
      await page.setViewportSize({width:320,height:560});
      await toggle.tap();
      await checkFit(page,"expanded sections");
      assert.ok(await page.locator("#sections").evaluate(n=>n.scrollWidth<=n.clientWidth));
      await page.keyboard.press("Escape");
      assert.equal(await toggle.getAttribute("aria-expanded"),"false");
      await page.setViewportSize({width:396,height:820});
      await toggle.tap();
      assert.equal(await toggle.getAttribute("aria-expanded"),"true");
    }
    await page.locator("#tab-files").click();
    assert.equal(await page.locator("#sections-toggle").getAttribute("aria-expanded"),"false");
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
    await form.locator("[name=enabled]").check();
    await form.locator("[name=days]").fill("7");
    await form.locator("[name=tickets]").fill("1");
    await form.locator("[name=price]").fill("12,05");
    await page.locator("#trial-pools input").check();
    await form.getByRole("button").click();
    await form.getByText("Настройки сохранены.").waitFor();
    assert.deepEqual(trial, {enabled:true, duration_days:7, price_kopecks:1205, base_tickets:1,pool_ids:[1]});
    await page.locator("#tab-trial").click();
    await form.locator("[name=enabled]").uncheck();
    await form.locator("[name=price]").fill("0");
    await form.getByRole("button").click();
    await form.getByText("Настройки сохранены.").waitFor();
    assert.deepEqual(trial, {enabled:false, duration_days:7, price_kopecks:0, base_tickets:1,pool_ids:[1]});
    await page.locator("#tab-plans").click();
    await page.locator("#new-plan").click();
    const formPlan = page.locator("#plan");
    await formPlan.locator("[name=title]").fill("6 месяцев");
    await formPlan.locator("[name=days]").fill("180");
    await formPlan.locator("[name=tickets]").fill("6");
    await formPlan.locator("[name=active]").check();
    await page.locator("#add-tier").click();
    for (const [i,value] of ["1","1200,05","3","1900"].entries()) await page.locator("#tiers input").nth(i).fill(value);
    await formPlan.getByText("Сохранить тариф").click();
    await page.locator("#plan-list").getByText("6 месяцев").waitFor();
    assert.equal(plans[0].base_tickets,6);
    assert.deepEqual(plans[0].tiers,[{device_limit:1,total_kopecks:120005},{device_limit:3,total_kopecks:190000}]);
    await page.locator("#plan-list button").first().click();
    await page.locator("#tiers button").last().click();
    await formPlan.locator("[name=active]").uncheck();
    await formPlan.getByText("Сохранить тариф").click();
    await page.locator("#plan-list").getByText("Скрыт").waitFor();
    assert.equal(plans[0].tiers.length,1);
    await page.locator("#tab-nodes").click();
    await page.locator("#new-node").click();
    const node = page.locator("#node");
    await node.locator("[name=label]").fill("Тест");
    await node.locator("[name=origin]").fill("https://demo.invalid");
    await node.locator("[name=enabled]").check();
    await node.getByText("Сохранить ноду").click();
    const card = page.locator("#node-list article").last();
    await card.getByText("Тест",{exact:true}).waitFor();
    await card.getByText("Проверить").click();
    await card.getByText("Имитатор · JSON получен").waitFor();
    await card.getByText("Изменить").click();
    await node.locator("[name=label]").fill("Демо");
    await node.getByText("Сохранить ноду").click();
    await card.getByText("Демо",{exact:true}).waitFor();
    assert.equal(nodes.at(-1).revision,2);
    const confirmClick = async selector=>{
      page.once("dialog", dialog=>dialog.accept());
      await page.locator(selector).click();
    };
    await card.getByText("Изменить").click();
    await node.locator("[name=display_name]").fill("Север");
    await node.locator("[name=host]").fill("api.invalid");
    await node.locator("[name=api_token]").fill("fixture-secret");
    await node.locator("[name=bek_host]").fill("back.invalid");
    await node.locator("[name=bek_name]").fill("Шлюз");
    await node.locator("[name=bek_ssh_port]").fill("2244");
    await node.getByText("SSH и агент",{exact:true}).click();
    await node.locator("[name=ssh_port]").fill("2922");
    await node.getByText("Домены и IP",{exact:true}).click();
    await node.locator("#add-domain").click();
    await node.locator("#node-domains [data-field=host]").fill("public.invalid");
    await node.locator("#membership-label").click();
    await node.locator("#node-membership input").first().check();
    await node.locator("#test-panel").click();
    await page.locator("#op-steps button").click();
    await node.getByText("Сохранить ноду").click();
    await card.getByText("→ Шлюз",{exact:false}).waitFor();
    assert.equal(nodes[1].profile.inbounds.length,1);
    assert.equal(nodes[1].profile.domains[0].host,"public.invalid");
    assert.equal(nodes[1].profile.ssh_port,2922);
    assert.equal(nodes[1].profile.bek_ssh_port,2244);
    assert.deepEqual(nodes[1].pool_ids,[1]);
    await card.getByText("Изменить").click();
    assert.equal(await node.locator("[name=api_token]").inputValue(),"");
    await node.getByText("Привязать бек",{exact:true}).click();
    await page.locator("#op-preview").click();
    await page.locator("#op-steps").getByText("1 · egress-gw").waitFor();
    assert.ok(!nodes[1].bek_up_at);
    await confirmClick("#op-apply");
    await page.locator("#op-steps strong").getByText("Имитатор").waitFor();
    await page.locator("#op-close").click();
    await node.locator("#back-status").getByText(/Подключён/).waitFor();
    await node.getByText("Отвязать бек",{exact:true}).click();
    await confirmClick("#op-apply");
    await page.locator("#op-steps strong").getByText("Имитатор").waitFor();
    await page.locator("#op-close").click();
    await node.locator("[name=role]").selectOption("origin");
    await node.locator("[name=all_exits]").uncheck();
    await node.locator("#exit-list input").check();
    await node.getByText("Сохранить ноду").click();
    await card.getByText("→ 1 Exit").waitFor();
    assert.deepEqual(nodes[1].exit_ids,[1]);
    await card.getByText("Изменить").click();
    await node.getByText("Связать с Exit",{exact:true}).click();
    await confirmClick("#op-apply");
    await page.locator("#op-steps strong").getByText("Имитатор").waitFor();
    await page.locator("#op-close").click();
    await node.getByText("Связаны · 1",{exact:true}).waitFor();
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
    await node.getByText("Отмена").click();
    await confirmClick("#update-agents");
    await page.getByText("Имитатор — 2").waitFor();
    await page.locator("#node-filter").fill("Демо");
    assert.equal(await page.locator("#node-list article:visible").count(),1);
    await page.locator("#node-filter").fill("");
    await page.locator("#tab-pools").click();
    await page.locator("#new-pool").click();
    await page.locator("#pool [name=label]").fill("Германия");
    await page.locator("#members-list input").last().check();
    await page.locator("#pool button[type=submit]").click();
    await page.getByText("Германия",{exact:true}).waitFor();
    assert.deepEqual(pools[1].node_ids,[2]);
    await page.locator("#pool-list article").last().getByText("Изменить").click();
    await page.locator("#members-list input").first().check();
    await page.locator("#pool button[type=submit]").click();
    // The first pool already contains these two nodes via the node editor.
    // Wait for the edited pool to reload before opening a subscription override.
    await page.locator("#pool").waitFor({state:"hidden"});
    await page.locator("#pool-list article").last().getByText("Финляндия · Демо",{exact:true}).waitFor();
    assert.deepEqual(pools[1].node_ids,[1,2]);
    if (process.env.IMPERIA_SHOTS) {
      await page.screenshot({path:path.join(process.env.IMPERIA_SHOTS,"pools-"+(mini?396:1440)+".png"),fullPage:true});
    }
    const noOverflow=async()=>assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),"editor overflow");
    await page.locator("#tab-tokens").click();
    await page.locator('#bootstrap [name=country] option').first().waitFor({state:'attached'});
    await page.locator('#bootstrap [name=country]').selectOption({index:1});
    await page.locator('#bootstrap [name=label]').fill("Exit 01");
    await page.locator('#bootstrap [type=submit]').click();
    await page.locator('#command-box').waitFor();
    assert.match(await page.locator('#bootstrap-line').inputValue(),/Exit 01/);
    await page.locator('#copy-bootstrap').click();
    await page.locator('#copy-agent-key').click();
    await page.locator('#advanced-tokens > summary').click();
    await page.locator("#channel [name=flag] option").first().waitFor({state:"attached"});
    await page.locator("#country-picker").selectOption("NL");
    assert.ok((await page.locator("#flag-form [name=label]").inputValue()).includes("Нидерланды"));
    await page.locator("#flag-form [type=submit]").click();
    await page.locator("#flag-list span").first().waitFor();
    await page.locator("#channel [name=flag]").selectOption({index:1});
    await page.locator("#channel [name=label]").fill("Амстердам");
    await page.locator("#channel [type=submit]").click();
    await page.locator("#channel-list").getByText(/Амстердам/).waitFor();
    assert.equal(channels[0].flag,templates[0].name);
    await noOverflow();
    await page.locator("#tab-templates").click();
    await page.locator("#template-list").getByText(/первый шаблон/).waitFor();
    await page.locator("#new-template").click();
    await page.locator("#template-form [name=title]").fill("[flag-tag] xHTTP");
    await page.locator("#template-form [name=spec]").fill('{"port":8443,"protocol":"vless","streamSettings":{"network":"xhttp","xhttpSettings":{"path":"/bridge"}}}');
    await page.locator("#rule-add").click();
    await page.locator("#template-rules [data-field=os]").selectOption("android");
    await page.locator("#template-rules [data-field=weight]").fill("3");
    await noOverflow();
    await page.locator("#template-form [type=submit]").click();
    await page.locator("#template-list article").waitFor();
    assert.deepEqual(templates[1].settings.fp_rules,[{os:"android",app:"*",fp:[["chrome",3]]}]);
    await page.locator("#template-list").getByText("Отключить").click();
    await page.locator("#template-list").getByText("Включить").click();
    await page.locator("#template-list").getByText("Отключить").waitFor();
    await page.locator("#tab-inputs").click();
    await page.locator("#input-list summary").last().waitFor();
    await page.locator("#inputs-refresh").click();
    await page.locator("#inputs-info").filter({hasText:/Прочитано · 2/}).waitFor();
    await page.locator("#input-list summary").last().click();
    await page.locator("#input-list").getByText("Изменить входы").last().click();
    await page.locator("#input-rows [data-field=template_id]").selectOption({index:1});
    assert.equal(await page.locator("#input-rows [data-field=client_stream_mode]").inputValue(),"template");
    await page.locator("#input-rows [data-address]").selectOption({index:2});
    await noOverflow();
    await page.locator("#input-form [type=submit]").click();
    await page.locator("#inputs-info").getByText(/сохранены/).waitFor();
    assert.equal(nodes[1].profile.inbounds[0].domain,"public.invalid");
    assert.equal(nodes[1].profile.inbounds[0].template_id,Number(templates[1].name));
    await page.locator("#tab-content").click();
    await page.locator('[data-copy=title_line1]').fill("Империя");
    await page.locator("#copy-preview").getByText("Империя",{exact:true}).waitFor();
    await page.locator("#copy-tabs").getByText("FAQ").click();
    await page.locator("#copy-fields").getByText("+ Вопрос").click();
    await page.locator("[data-copy=question]").last().fill("Что нового?");
    await page.locator("[data-copy=answer]").last().fill("<b>Текст</b>");
    assert.equal(await page.locator("#copy-preview b").count(),0);
    await page.locator("#copy-fields .subrow").last().getByText("↑").click();
    await page.locator("#copy-tabs").getByText("Telegram-бот").click();
    await page.locator("[data-copy=welcome]").fill("Рады видеть!");
    await noOverflow();
    await page.locator("#copy-form [type=submit]").click();
    await page.locator("#copy-form output").getByText("Изменения опубликованы").waitFor();
    assert.equal(publication.sections.bot.welcome,"Рады видеть!");
    assert.equal(publication.sections.faq.items.at(-2).question,"Что нового?");
    assert.equal(publication.sections.hero.title_line1,"Империя");
    await page.locator("#tab-pools").click();
    await page.locator("#pool-list article").last().getByText("Изменить").click();
    await page.locator("#pool [name=pool_kind]").selectOption("split");
    await page.locator("#add-connection").click();
    await page.locator("#pool-connections [data-field=conn_type]").selectOption("hysteria");
    await page.locator("#pool-connections [data-field=conn_type2]").selectOption("vless-ws");
    await noOverflow();
    await page.locator("#pool [type=submit]").click();
    await page.locator("#pool-list article").last().getByText(/split/).waitFor();
    assert.equal(pools[1].settings.connections[0].conn_type2,"vless-ws");
    await page.locator("#assignment input[name=sid]").fill("41");
    await page.locator("#assignment button[type=submit]").click();
    await page.locator("#custom-pools input").last().check();
    await confirmClick("#assign");
    await page.getByText("Пулы сохранены.").waitFor();
    assert.deepEqual(custom,[2]);
    await page.locator("#custom-pools input").last().uncheck();
    await confirmClick("#assign");
    await page.getByText("Пулы сохранены.").waitFor();
    assert.deepEqual(custom,[]);
    await page.locator("#tab-plans").click();
    await page.locator("#plan-list button").first().click();
    await page.locator("#plan-pools input").first().check();
    await page.getByText("Прямые серверы",{exact:true}).click();
    await page.locator("#plan-direct input").first().check();
    await page.locator("#plan button[type=submit]").click();
    await page.locator("#plan-list").getByText("Нидерланды · → Финляндия",{exact:true}).first().waitFor();
    assert.deepEqual(plans[0].pool_ids,[1]);
    assert.deepEqual(plans[0].direct_ids,[1]);
    await page.locator("#tab-pools").click();
    await confirmClick("#pool-list article:last-child .danger");
    await page.locator("#pool-list article:nth-child(2)").waitFor({state:"detached"});
    assert.equal(pools.length,1);
    await page.locator("#tab-nodes").click();
    await page.locator("#node-list article:nth-child(2)").waitFor();
    await confirmClick("#node-list article:last-child .danger");
    await page.locator("#node-list article:nth-child(2)").waitFor({state:"detached"});
    assert.equal(nodes.length,1);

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
    await page.locator("#tab-support").click();
    await page.locator("#cases button").first().click();
    await page.getByText("Как добавить устройство?").waitFor();
    assert.equal(await page.locator("#messages a").getAttribute("href"),"/admin/api/v1/support/file?message_id=9");
    await page.locator("#reply textarea").fill("Откройте раздел «Мои устройства».");
    await page.locator("#reply input").setInputFiles({name:"help.txt",mimeType:"text/plain",buffer:Buffer.from("test")});
    await page.locator("#reply button").click();
    await page.locator(".msg.out").waitFor();
    const support = page.locator("#draw-support");
    await support.locator("[name=phone]").fill("+00000000003");
    await support.getByRole("button").click();
    await support.getByText("Номер сохранён.").waitFor();
    page.once("dialog", dialog=>dialog.accept());
    await page.locator("#close-case").click();
    await page.getByText("Нет открытых обращений.").waitFor();
    await page.locator("#tab-codes").click();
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
      if (attr==="href" && el.matches("footer a.credit") && value==="https://t.me/MuhammadAmadi" &&
          el.rel==="noopener noreferrer" && el.target==="_blank") return false;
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

async function checkFit(page,screen) {
  const clipped = await page.evaluate(() => {
    const issues = [];
    if (document.documentElement.scrollWidth>innerWidth) issues.push("page");
    for (const el of document.querySelectorAll("button,a,dialog[open],h1,h2,footer")) {
      if (!el.clientWidth || el.closest(".desk-title")) continue;
      if (el.scrollWidth>el.clientWidth+1 && getComputedStyle(el).overflowX!=="auto")
        issues.push(el.id || el.className || el.tagName);
    }
    return issues;
  });
  assert.deepEqual(clipped,[],screen+" overflow at "+page.viewportSize().width+" "+JSON.stringify(clipped));
}

async function checkPublic(page, url) {
  const view = views[url.pathname];
  assert.equal(await page.locator("html").getAttribute("data-view"),view);
  assert.equal(await page.locator("h1").count(),1);
  const credit = page.locator("footer a.credit");
  assert.equal(await credit.innerText(),"Разработка: @MuhammadAmadi");
  assert.equal(await credit.getAttribute("href"),"https://t.me/MuhammadAmadi");
  if (view === "login" && !url.search) await page.locator("#via-tg").waitFor();
  if ((view === "cabinet" || view === "mini") && url.search !== "?guest") {
    await page.locator("#workspace").waitFor();
  }
  for (const width of [320,375,396,720,768,899,900,1024,1280,1440]) {
    const height = width < 500 ? 820 : 900;
    await page.setViewportSize({width,height});
    await checkFit(page,view);
    assert.ok(await credit.isVisible());
    if (["cabinet","mini"].includes(view) && !url.search)
      assert.equal(await page.locator('a[href="/login?settings"]:visible').count(),1);
    if ((view === "home" || (view === "login" && !url.search)) && process.env.IMPERIA_SHOTS && [396,1440].includes(width)) {
      await page.screenshot({path:path.join(process.env.IMPERIA_SHOTS,view+"-"+width+".png"),fullPage:true});
    }
  }
  await page.setViewportSize({width:396,height:820});
  if (view === "login" && !url.search) {
    await page.setViewportSize({width:740,height:320});
    await checkFit(page,"short login");
    assert.equal(await page.locator(".crest").isVisible(),false);
    await page.setViewportSize({width:396,height:820});
  }
  if (view === "home") {
    await page.setViewportSize({width:740,height:320});
    await page.locator(".grid-button").click();
    assert.ok(await page.locator("#navigation").evaluate(el=>el.getBoundingClientRect().bottom<=innerHeight));
    await page.keyboard.press("Escape");
    await page.setViewportSize({width:396,height:820});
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
  assert.equal(pages.length, 30);
  const browser = await chromium.launch({
    executablePath: process.env.CHROME_BIN || undefined, headless: true,
    args: ["--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND",
           "--disable-component-update", "--disable-sync", "--no-first-run"]
  });
  try {
    for (const page of pages) await check(browser, page, assets, pages);
  } finally {
    await browser.close();
  }
}

main().catch(error => { console.error(error.message); process.exitCode = 1; });
