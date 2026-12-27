// Cloudflare Email Worker — обработчик контакт-формы заглушки siha.one.
// Форма (website/siha/index.html) шлёт JSON POST сюда; воркер отправляет письмо
// на верифицированный адрес через нативный send_email-биндинг Cloudflare
// (никаких внешних почтовых API). Honeypot-поле `company` отсекает ботов.
//
// Деплой и настройка — см. README.md рядом.
import { EmailMessage } from "cloudflare:email";

// Разрешённые Origin'ы формы (домены нод, где стоит заглушка). Дополняй по мере
// добавления доменов; при несовпадении отдаём первый (не роняем, но и не открываем всем).
const ALLOW_ORIGINS = [
  "https://siha.one",
  "https://www.siha.one",
  "https://origin.siha.one",
];

function corsHeaders(origin) {
  const allow = ALLOW_ORIGINS.includes(origin) ? origin : ALLOW_ORIGINS[0];
  return {
    "Access-Control-Allow-Origin": allow,
    "Access-Control-Allow-Methods": "POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type",
    "Vary": "Origin",
  };
}

function json(obj, origin, status = 200) {
  return new Response(JSON.stringify(obj), {
    status,
    headers: { ...corsHeaders(origin), "Content-Type": "application/json" },
  });
}

function b64utf8(s) {
  return btoa(unescape(encodeURIComponent(s)));
}

// Заголовок с не-ASCII → RFC 2047 encoded-word.
function encWord(s) {
  return `=?UTF-8?B?${b64utf8(s)}?=`;
}

function buildMime({ from, to, subject, replyTo, text }) {
  const lines = [
    `From: Siha <${from}>`,
    `To: <${to}>`,
    replyTo ? `Reply-To: <${replyTo}>` : null,
    `Subject: ${encWord(subject)}`,
    `Date: ${new Date().toUTCString()}`,
    `MIME-Version: 1.0`,
    `Content-Type: text/plain; charset=UTF-8`,
    `Content-Transfer-Encoding: base64`,
    ``,
    b64utf8(text).replace(/(.{76})/g, "$1\r\n"),
  ].filter((x) => x !== null);
  return lines.join("\r\n");
}

export default {
  async fetch(request, env) {
    const origin = request.headers.get("Origin") || "";
    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: corsHeaders(origin) });
    }
    if (request.method !== "POST") {
      return json({ ok: false, error: "method" }, origin, 405);
    }

    let data = {};
    try {
      const ct = request.headers.get("content-type") || "";
      if (ct.includes("application/json")) {
        data = await request.json();
      } else {
        const form = await request.formData();
        for (const [k, v] of form) data[k] = v;
      }
    } catch (_) {
      return json({ ok: false, error: "parse" }, origin, 400);
    }

    // Honeypot: боты заполняют скрытое поле — тихо возвращаем ok, письмо не шлём.
    if (String(data.company || "").trim()) return json({ ok: true }, origin);

    const name = String(data.name || "").slice(0, 200).trim();
    const email = String(data.email || "").slice(0, 200).trim();
    const message = String(data.message || "").slice(0, 4000).trim();
    if (!name || !email || !message) return json({ ok: false, error: "missing" }, origin, 400);
    if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email)) {
      return json({ ok: false, error: "email" }, origin, 400);
    }

    const to = env.CONTACT_TO;      // верифицированный destination (Email Routing)
    const from = env.CONTACT_FROM;  // адрес на зоне siha.one (напр. noreply@siha.one)
    const subject = `Siha — invite request: ${name}`;
    const text =
      `Имя / Name: ${name}\n` +
      `Email: ${email}\n\n` +
      `${message}\n\n` +
      `— отправлено формой siha.one`;

    try {
      const raw = buildMime({ from, to, subject, replyTo: email, text });
      const msg = new EmailMessage(from, to, raw);
      await env.SEB.send(msg);
    } catch (_) {
      return json({ ok: false, error: "send" }, origin, 502);
    }
    return json({ ok: true }, origin);
  },
};
