// Feed ASGI HTML directly into Chromium. No web server or real browser profile.
const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const path = require("node:path");
const { chromium } = require("playwright-core");

async function check(browser, { url, html, csp }) {
  const { origin, hostname } = new URL(url);
  assert.equal(hostname, "127.0.0.1");
  const ctx = await browser.newContext({ offline: true, serviceWorkers: "block" });
  const denied = [];
  let requests = 0;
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
    if (req.url() === url && req.isNavigationRequest()) {
      return route.fulfill({ contentType: "text/html; charset=utf-8", body: html,
                             headers: { "Content-Security-Policy": csp } });
    }
    if (/^\/admin\/static\/admin_dashboard\.(js|css)$/.test(target.pathname)) {
      return route.fulfill({ path: path.join(__dirname, "../frontend/static",
                                            path.basename(target.pathname)) });
    }
    // Local calls which require a session or live storage remain unavailable.
    return route.fulfill({ status: 403, json: { status: "disabled" } });
  });
  await ctx.exposeBinding("reportViolation", () => denied.push("CSP"));
  await ctx.addInitScript(() => {
    document.addEventListener("securitypolicyviolation", () => window.reportViolation());
  });
  const page = await ctx.newPage();
  await page.goto(url, { waitUntil: "load", timeout: 10000 });
  if (new URL(url).pathname === "/") {
    await page.evaluate(() => {
      openAuth("login");
      document.querySelector("#atab-reg").click();
      closeAuth();
    });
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

async function main() {
  const pages = JSON.parse(execFileSync(process.argv[2] || "python",
    ["-I", "-B", path.join(__dirname, "browser_pages.py")], {encoding: "utf8", maxBuffer: 8 << 20}));
  assert.equal(pages.length, 3);
  const browser = await chromium.launch({
    executablePath: process.env.CHROME_BIN || undefined, headless: true,
    args: ["--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND",
           "--disable-component-update", "--disable-sync", "--no-first-run"]
  });
  try {
    for (const page of pages) await check(browser, page);
  } finally {
    await browser.close();
  }
}

main().catch(error => { console.error(error.message); process.exitCode = 1; });
