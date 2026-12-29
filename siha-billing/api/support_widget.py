"""Виджет веб-livechat поддержки (Ф2) — плавающая кнопка + панель чата.

Встраивается в лендинг (`web.landing`) и в ЛК (`web.cabinet`) ОДНИМ источником —
`render(...)`, чтобы разметка/логика не разъезжались между страницами. Гейт —
`SUPPORT_WEB_ENABLED`: выключено → `render` отдаёт пустую строку (ничего не
рендерим, эндпоинты тоже закрыты 404).

Почему инлайн-константа, а не `frontend/static/*.js`: основное веб-приложение
(`sihaweb`) НЕ монтирует StaticFiles — лендинг/ЛК инлайнят весь CSS/JS (см.
`_LANDING_JS`, `_SUPPORT_EMAIL_JS` в web.py). Виджет следует той же конвенции:
ноль новых раздаваемых путей, ничего не надо прописывать в nginx/деплое.

API, на который опирается виджет (все под гейтом, см. web.py):
  POST /api/support/open     — открыть/вернуть тред (аноним: имя+контакт+Turnstile)
  POST /api/support/message  — отправить сообщение клиента
  GET  /api/support/history  — история для отрисовки при открытии
  GET  /api/support/stream   — SSE: ответы владельца (EventSource)

Текст входящих рендерим через textContent (не innerHTML) — XSS-safe, поэтому
сервер веб-сообщения НЕ экранирует (экранирование под TG делает бот при постинге
в форум).
"""
from __future__ import annotations

import html as _html

# ── CSS (минимальный, тёмная тема под сайт; на мобиле панель почти на весь экран) ──
_CSS = """
<style>
#siha-sup-fab{position:fixed;right:18px;bottom:18px;z-index:9998;width:56px;height:56px;
border-radius:9999px;border:0;cursor:pointer;color:#fff;font-size:22px;
background:linear-gradient(135deg,#22c55e,#2563eb);box-shadow:0 10px 26px -8px rgba(37,99,235,.6);
display:flex;align-items:center;justify-content:center;transition:transform .2s ease}
#siha-sup-fab:hover{transform:translateY(-2px) scale(1.04)}
#siha-sup-fab .siha-sup-dot{position:absolute;top:10px;right:11px;width:10px;height:10px;
border-radius:9999px;background:#ef4444;border:2px solid #0b1220;display:none}
#siha-sup-nudge{position:fixed;right:20px;bottom:84px;z-index:9997;max-width:236px;
display:none;align-items:flex-start;gap:8px;padding:11px 13px;cursor:pointer;
background:#0b1220;border:1px solid #1f2937;border-radius:14px;color:#e5e7eb;font-size:13px;
line-height:1.35;box-shadow:0 14px 34px -14px rgba(0,0,0,.7);
opacity:0;transform:translateY(8px);transition:opacity .3s ease,transform .3s ease}
#siha-sup-nudge.siha-show{display:flex;opacity:1;transform:none}
#siha-sup-nudge::after{content:"";position:absolute;right:20px;bottom:-7px;width:12px;height:12px;
background:#0b1220;border-right:1px solid #1f2937;border-bottom:1px solid #1f2937;
transform:rotate(45deg)}
#siha-sup-nudge-x{flex:none;background:transparent;border:0;color:#64748b;font-size:16px;
line-height:1;cursor:pointer;padding:0 0 0 2px;margin-top:-1px}
#siha-sup-nudge-x:hover{color:#cbd5e1}
#siha-sup-panel{position:fixed;right:18px;bottom:84px;z-index:9999;width:360px;max-width:calc(100vw - 24px);
height:520px;max-height:calc(100vh - 110px);display:none;flex-direction:column;overflow:hidden;
background:#0b1220;border:1px solid #1f2937;border-radius:18px;
box-shadow:0 24px 60px -18px rgba(0,0,0,.7);color:#e5e7eb;font-size:14px}
#siha-sup-panel.siha-open{display:flex}
#siha-sup-head{display:flex;align-items:center;justify-content:space-between;gap:8px;
padding:12px 14px;background:linear-gradient(135deg,rgba(34,197,94,.18),rgba(37,99,235,.18));
border-bottom:1px solid #1f2937}
#siha-sup-head b{font-size:15px;color:#fff}
#siha-sup-head .siha-sub{font-size:11px;color:#94a3b8}
#siha-sup-close{background:transparent;border:0;color:#94a3b8;font-size:20px;cursor:pointer;line-height:1}
#siha-sup-close:hover{color:#fff}
#siha-sup-body{flex:1;display:flex;flex-direction:column;min-height:0}
#siha-sup-intro{padding:16px;display:flex;flex-direction:column;gap:10px}
#siha-sup-intro p{color:#94a3b8;font-size:13px;margin:0 0 2px}
#siha-sup-intro input{width:100%;background:#111827;border:1px solid #374151;border-radius:12px;
padding:10px 12px;color:#fff;font-size:16px;outline:none}
#siha-sup-intro input:focus{border-color:#22c55e}
#siha-sup-cap-wrap{display:flex;align-items:center;gap:8px}
#siha-sup-cap-q{font-size:14px;color:#cbd5e1;white-space:nowrap}
.siha-sup-btn{background:linear-gradient(135deg,#22c55e,#2563eb);color:#fff;border:0;border-radius:12px;
padding:10px 14px;font-weight:600;font-size:14px;cursor:pointer}
.siha-sup-btn:disabled{opacity:.55;cursor:default}
#siha-sup-err{color:#fca5a5;font-size:12px;min-height:14px}
#siha-sup-msgs{flex:1;overflow-y:auto;overscroll-behavior:contain;-webkit-overflow-scrolling:touch;
padding:14px;display:flex;flex-direction:column;gap:8px}
.siha-sup-msg{max-width:82%;padding:8px 11px;border-radius:14px;white-space:pre-wrap;word-wrap:break-word;line-height:1.35}
.siha-sup-in{align-self:flex-end;background:linear-gradient(135deg,#16a34a,#2563eb);color:#fff;border-bottom-right-radius:4px}
.siha-sup-out{align-self:flex-start;background:#1f2937;color:#e5e7eb;border-bottom-left-radius:4px}
.siha-sup-note{align-self:center;color:#64748b;font-size:12px;text-align:center}
/* Разделитель «непрочитано» (как в мессенджерах) — между старыми и новыми (от
   поддержки) сообщениями при открытии чата. Линии по бокам + подпись по центру. */
.siha-sup-unread-sep{align-self:stretch;display:flex;align-items:center;gap:8px;margin:6px 2px;
color:#fca5a5;font-size:10px;text-transform:uppercase;letter-spacing:.06em;font-weight:600}
.siha-sup-unread-sep::before,.siha-sup-unread-sep::after{content:'';flex:1;height:1px;
background:rgba(252,165,165,.35)}
#siha-sup-form{display:flex;gap:6px;padding:10px;border-top:1px solid #1f2937;align-items:flex-end}
/* font-size:16px у фокусируемых инпутов ОБЯЗАТЕЛЕН: iOS Safari/Telegram-WebView при
   фокусе инпута с font-size<16px авто-зумит страницу → вёрстка фикс-панели «ломается/
   увеличивается» (баг окт-2026). 16px убирает авто-зум. */
#siha-sup-text{flex:1;background:#111827;border:1px solid #374151;border-radius:12px;padding:10px 12px;
color:#fff;font-size:16px;outline:none;resize:none;max-height:90px}
#siha-sup-text:focus{border-color:#22c55e}
#siha-sup-send{background:linear-gradient(135deg,#22c55e,#2563eb);border:0;border-radius:12px;color:#fff;
width:42px;height:40px;cursor:pointer;font-size:16px;flex:none}
#siha-sup-send:disabled{opacity:.5;cursor:default}
#siha-sup-attach{background:transparent;border:0;color:#94a3b8;width:40px;height:40px;border-radius:10px;
cursor:pointer;font-size:18px;flex:none}
#siha-sup-attach:hover{color:#e5e7eb;background:#1f2937}
#siha-sup-attach:disabled{opacity:.5;cursor:default}
#siha-sup-preview{display:none;align-items:center;gap:10px;padding:8px 10px;border-top:1px solid #1f2937;background:#0d1526}
#siha-sup-preview.siha-show{display:flex}
#siha-sup-prev-thumb{width:46px;height:46px;border-radius:9px;flex:none;background:#111827;overflow:hidden;
display:flex;align-items:center;justify-content:center;color:#94a3b8;font-size:20px}
#siha-sup-prev-thumb img{width:100%;height:100%;object-fit:cover;display:block}
#siha-sup-prev-meta{flex:1;min-width:0}
#siha-sup-prev-name{color:#e5e7eb;font-size:13px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#siha-sup-prev-size{color:#64748b;font-size:11px;margin-top:1px}
#siha-sup-prev-x{flex:none;background:#1f2937;border:0;color:#cbd5e1;width:28px;height:28px;border-radius:8px;
cursor:pointer;font-size:16px;line-height:1}
#siha-sup-prev-x:hover{background:#374151;color:#fff}
.siha-sup-msg img,.siha-sup-msg video{max-width:100%;max-height:300px;border-radius:10px;display:block;cursor:pointer}
.siha-sup-file{display:inline-flex;align-items:center;gap:7px;color:#fff;text-decoration:underline;word-break:break-all}
.siha-sup-file i{flex:none;opacity:.85}
/* Подложка под панелью (только мобилка): блокирует скролл/тапы по странице позади. */
#siha-sup-backdrop{position:fixed;inset:0;z-index:9998;background:rgba(2,6,23,.5);display:none}
#siha-sup-backdrop.siha-open{display:block}
/* Лайтбокс: клик по картинке → полноэкранный просмотр с крестиком (не новая вкладка). */
#siha-sup-lb{position:fixed;inset:0;z-index:10000;display:none;align-items:center;justify-content:center;
background:rgba(2,6,23,.93);padding:26px;cursor:zoom-out}
#siha-sup-lb.siha-open{display:flex}
#siha-sup-lb img{max-width:96vw;max-height:92vh;border-radius:12px;cursor:default;
box-shadow:0 24px 70px -12px rgba(0,0,0,.85)}
#siha-sup-lb-x{position:fixed;top:14px;right:16px;width:44px;height:44px;border-radius:9999px;border:0;
background:rgba(15,23,42,.92);color:#fff;font-size:26px;line-height:1;cursor:pointer;
display:flex;align-items:center;justify-content:center;box-shadow:0 10px 26px -8px rgba(0,0,0,.7)}
#siha-sup-lb-x:hover{background:#1f2937}
@media(max-width:480px){#siha-sup-panel{right:8px;left:8px;width:auto;bottom:80px;height:calc(100vh - 100px)}}
</style>
"""


def _script(logged_in: bool, use_turnstile: bool, upload_enabled: bool = False,
            max_image_mb: int = 5, max_file_mb: int = 5, max_video_mb: int = 20) -> str:
    """JS виджета. logged_in — показываем чат сразу (без формы/капчи). use_turnstile
    — капча Turnstile (скрипт уже на странице), иначе math-капча через /api/auth/captcha.
    upload_enabled — показать «скрепку» и слать файлы (/api/support/upload)."""
    logged = "true" if logged_in else "false"
    ts = "true" if use_turnstile else "false"
    up = "true" if upload_enabled else "false"
    return (
        "<script>(function(){"
        "var LOGGED=" + logged + ",USE_TS=" + ts + ",UP=" + up + ";"
        "var IMG_MB=" + str(int(max_image_mb)) + ",FILE_MB=" + str(int(max_file_mb))
        + ",VID_MB=" + str(int(max_video_mb)) + ";"
        "var root=document.getElementById('siha-sup-root');if(!root)return;"
        "var fab=document.getElementById('siha-sup-fab'),"
        "panel=document.getElementById('siha-sup-panel'),"
        "intro=document.getElementById('siha-sup-intro'),"
        "chatForm=document.getElementById('siha-sup-form'),"
        "msgs=document.getElementById('siha-sup-msgs'),"
        "err=document.getElementById('siha-sup-err'),"
        "ta=document.getElementById('siha-sup-text'),"
        "sendBtn=document.getElementById('siha-sup-send'),"
        "startBtn=document.getElementById('siha-sup-start'),"
        "dot=fab?fab.querySelector('.siha-sup-dot'):null;"
        "var opened=false,loaded=false,hasThread=false,es=null,mathToken='',panelVisible=false;"
        # ── helpers ──
        "function scrollB(){msgs.scrollTop=msgs.scrollHeight;}"
        "function addMsg(text,dir,note){var d=document.createElement('div');"
        "if(note){d.className='siha-sup-note';}else{d.className='siha-sup-msg '+(dir==='in'?'siha-sup-in':'siha-sup-out');}"
        "d.textContent=text;msgs.appendChild(d);scrollB();return d;}"
        # Прокрутить ленту так, чтобы элемент `el` был у ВЕРХА видимой области (с
        # отступом margin). getBoundingClientRect — надёжнее offsetTop (не зависит
        # от offsetParent). Используется для разделителя «непрочитано».
        "function scrollToEl(el,margin){if(!el)return;var er=el.getBoundingClientRect(),"
        "mr=msgs.getBoundingClientRect();msgs.scrollTop+=(er.top-mr.top)-(margin||0);}"
        # ── вложения (картинка / видео / файл-ссылка) ──
        "function addMedia(dir,kind,url,name){var d=document.createElement('div');"
        "d.className='siha-sup-msg '+(dir==='in'?'siha-sup-in':'siha-sup-out');"
        # Картинка: клик → лайтбокс (крестик/Esc/фон), а не новая вкладка.
        "if(kind==='photo'){var im=document.createElement('img');im.alt=name||'screenshot';"
        "im.style.cursor='zoom-in';im.addEventListener('click',function(){openLB(url);});"
        "im.onerror=function(){d.innerHTML='';var fl=document.createElement('button');fl.type='button';"
        "fl.className='siha-sup-file';fl.style.background='transparent';fl.style.border='0';fl.style.cursor='pointer';"
        "fl.textContent='\\uD83D\\uDDBC Открыть изображение';fl.addEventListener('click',function(){openLB(url);});d.appendChild(fl);};"
        "im.src=url;d.appendChild(im);}"
        "else if(kind==='video'){var v=document.createElement('video');v.src=url;v.controls=true;v.preload='metadata';d.appendChild(v);}"
        "else{var l=document.createElement('a');l.className='siha-sup-file';l.href=url;l.target='_blank';l.rel='noopener';"
        "if(name)l.setAttribute('download',name);var ic=document.createElement('i');ic.className='fa-solid fa-paperclip';"
        "var sp=document.createElement('span');sp.textContent=name||'файл';l.appendChild(ic);l.appendChild(sp);d.appendChild(l);}"
        "msgs.appendChild(d);scrollB();return d;}"
        # m.file_type+m.id → вложение через прокси; иначе — текст.
        "function renderMsg(m){var node=(m&&m.file_type&&m.id)?addMedia(m.direction,m.file_type,"
        "'/api/support/file/'+m.id,m.file_name):addMsg(m.text,m.direction);"
        "if(node&&m&&m.id!=null)node.setAttribute('data-mid',m.id);return node;}"
        "function setErr(m){if(err)err.textContent=m||'';}"
        "function showChat(){if(intro)intro.style.display='none';"
        "document.getElementById('siha-sup-chat').style.display='flex';if(ta)ta.focus();}"
        "function showIntro(){if(intro)intro.style.display='flex';"
        "document.getElementById('siha-sup-chat').style.display='none';}"
        # ── fetch helpers ──
        # CSRF: сессионная кука SameSite=None долетает cross-site, поэтому POST'ы
        # поддержки защищены double-submit токеном. Читаем siha_csrf (JS-readable);
        # нет куки — бутстрапим GET /api/csrf (ставит куку + отдаёт токен), затем
        # шлём X-CSRF-Token. Для залогиненного кука обычно уже стоит (её ставит ЛК).
        "function getCookie(n){var a=document.cookie.split('; ');"
        "for(var i=0;i<a.length;i++){var p=a[i].split('=');"
        "if(p[0]===n)return decodeURIComponent(p.slice(1).join('='));}return '';}"
        "function ensureCsrf(){var c=getCookie('siha_csrf');if(c)return Promise.resolve(c);"
        "return fetch('/api/csrf',{credentials:'same-origin'}).then(function(r){"
        "return r.json().catch(function(){return{};});}).then(function(j){"
        "return (j&&j.token)||getCookie('siha_csrf')||'';}).catch(function(){return '';});}"
        "function postJSON(url,body){return ensureCsrf().then(function(tok){"
        "return fetch(url,{method:'POST',"
        "headers:{'Content-Type':'application/json','X-CSRF-Token':tok},credentials:'same-origin',"
        "body:JSON.stringify(body||{})}).then(function(r){return r.json().catch(function(){return{};});});});}"
        "function getJSON(url){return fetch(url,{credentials:'same-origin'})"
        ".then(function(r){return r.json().catch(function(){return{};});});}"
        # ── SSE ──
        "function startStream(){if(es)return;try{es=new EventSource('/api/support/stream');"
        "es.onmessage=function(ev){try{var m=JSON.parse(ev.data);if(m&&(m.text||m.file_type)){"
        "var din=(m.direction==='in');renderMsg(m);"
        "if(!din&&!panelVisible&&dot)dot.style.display='block';}}catch(e){}};"
        # На принудительном реконнекте (idle) — если панель открыта, перечитываем
        # историю (вернёт сообщения, пришедшие в окно переподключения), заодно
        # заново поднимет стрим; если закрыта — просто переподключаем стрим.
        "es.addEventListener('reconnect',function(){try{es.close();}catch(e){}es=null;"
        "setTimeout(function(){if(panelVisible){loadHistory();}else{startStream();}},1500);});"
        "es.onerror=function(){/* EventSource сам переподключится */};}catch(e){}}"
        # ── math-капча (если нет Turnstile) ──
        "function loadMathCaptcha(){getJSON('/api/auth/captcha').then(function(j){"
        "if(j&&j.question){mathToken=j.token||'';var q=document.getElementById('siha-sup-cap-q');"
        "if(q)q.textContent=j.question+' =';}});}"
        # ── история ──
        # Снимок истории перерисовываем (wipe+render) ТОЛЬКО если сервер вернул тред
        # С сообщениями. Пустой ответ на реконнекте SSE (резолв транзиентно не нашёл
        # тред) больше НЕ стирает уже показанную переписку — иначе «переписка исчезла
        # после ответа оператора» (reconnect→loadHistory→пусто→wipe). Анонимный чат
        # не откатываем в интро, если он уже открыт (hasThread).
        # showUnread=true (явное открытие чата): если есть непрочитанные ответы
        # поддержки — вставляем разделитель «непрочитано» перед первым и скроллим
        # к нему (видно начало первого непрочитанного); иначе листаем вниз. На
        # reconnect/возврате вкладки showUnread отсутствует → всегда вниз (клиент
        # уже в чате, линию в середину активной сессии не вставляем).
        "function loadHistory(showUnread){return getJSON('/api/support/history').then(function(j){"
        "if(j&&j.thread_id){hasThread=true;"
        "if(j.messages&&j.messages.length){msgs.innerHTML='';"
        "var fu=showUnread?j.first_unread_id:null,unreadNode=null;"
        "j.messages.forEach(function(m){var n=renderMsg(m);if(fu!=null&&m&&m.id===fu)unreadNode=n;});"
        "if(unreadNode){var sep=document.createElement('div');sep.className='siha-sup-unread-sep';"
        "sep.textContent='непрочитано';msgs.insertBefore(sep,unreadNode);"
        # повтор скролла — высота медиа над разделителем известна только после декода
        "var toSep=function(){scrollToEl(sep,30);};toSep();setTimeout(toSep,120);setTimeout(toSep,350);}"
        "else{scrollB();}}"
        "showChat();startStream();}"
        "else{if(LOGGED){showChat();}else if(!hasThread){showIntro();"
        "if(!USE_TS)loadMathCaptcha();}}});}"
        # ── открыть тред (аноним: имя+контакт+капча) ──
        "function doOpen(){setErr('');var body={};"
        "if(!LOGGED){var nm=document.getElementById('siha-sup-name').value||'';"
        "var ct=document.getElementById('siha-sup-contact').value||'';"
        "body.name=nm;body.contact=ct;"
        "if(USE_TS){body.turnstile_token=window.__sihaSupTs||'';}"
        "else{body.captcha_token=mathToken;body.captcha_answer="
        "(document.getElementById('siha-sup-cap-a').value||'');}}"
        "if(startBtn)startBtn.disabled=true;"
        "return postJSON('/api/support/open',body).then(function(j){"
        "if(startBtn)startBtn.disabled=false;"
        "if(j&&j.status==='ok'){hasThread=true;showChat();startStream();return true;}"
        "setErr((j&&j.msg)||'Не удалось открыть чат.');"
        "if(!USE_TS)loadMathCaptcha();"  # обновить капчу после неудачи
        "return false;}).catch(function(){if(startBtn)startBtn.disabled=false;"
        "setErr('Сеть недоступна. Повторите.');return false;});}"
        # ── отправка ──
        "function doSend(){var t=(ta.value||'').trim();if(!t&&!pending)return;"
        "if(!hasThread){if(LOGGED){sendBtn.disabled=true;doOpen().then(function(ok){"
        "sendBtn.disabled=false;if(ok)flush(t);}).catch(function(){sendBtn.disabled=false;"
        "setErr('Сеть недоступна. Повторите.');});return;}setErr('Сначала начните чат.');return;}"
        "flush(t);}"
        "function flush(t){if(pending)uploadPending();if(t)reallySend(t);}"
        "function reallySend(t){ta.value='';addMsg(t,'in');sendBtn.disabled=true;"
        "postJSON('/api/support/message',{text:t}).then(function(j){sendBtn.disabled=false;"
        "if(!j||j.status!=='ok'){setErr((j&&j.msg)||'Не доставлено.');"
        "if(j&&j.need_open){hasThread=false;}}else{setErr('');}if(ta)ta.focus();})"
        ".catch(function(){sendBtn.disabled=false;setErr('Не доставлено. Повторите.');});}"
        # ── вложения: стейджим с предпросмотром, отправляем по кнопке ➤ ──
        "var fileInput=document.getElementById('siha-sup-fileinput'),"
        "attachBtn=document.getElementById('siha-sup-attach'),"
        "prev=document.getElementById('siha-sup-preview');"
        "var pending=null;"
        "function upKind(f){var t=(f.type||'');if(t.indexOf('image/')===0)return 'photo';"
        "if(t.indexOf('video/')===0)return 'video';var n=(f.name||'').toLowerCase();"
        "if(/\\.(png|jpe?g|gif|webp)$/.test(n))return 'photo';"
        "if(/\\.(mp4|webm|mov|m4v)$/.test(n))return 'video';return 'document';}"
        "function capMb(k){return k==='photo'?IMG_MB:(k==='video'?VID_MB:FILE_MB);}"
        "function hsize(b){if(b<1024)return b+' Б';if(b<1048576)return Math.round(b/1024)+' КБ';"
        "return (b/1048576).toFixed(1)+' МБ';}"
        "function clearPending(){if(pending&&pending.url){try{URL.revokeObjectURL(pending.url);}catch(e){}}"
        "pending=null;if(prev){prev.classList.remove('siha-show');prev.innerHTML='';}}"
        "function stageFile(f,nm){if(!f)return;nm=nm||f.name||'файл';var k=upKind(f),mb=capMb(k);"
        "if(f.size>mb*1024*1024){setErr('Файл больше '+mb+' МБ.');return;}"
        "setErr('');clearPending();var url=(k==='document')?null:URL.createObjectURL(f);"
        "pending={file:f,name:nm,kind:k,url:url};renderPreview();if(ta)ta.focus();}"
        "function renderPreview(){if(!prev||!pending)return;prev.innerHTML='';"
        "var th=document.createElement('div');th.id='siha-sup-prev-thumb';"
        "if(pending.kind==='photo'&&pending.url){var pim=document.createElement('img');pim.src=pending.url;th.appendChild(pim);}"
        "else{th.textContent=(pending.kind==='video'?'\\uD83C\\uDF9E':'\\uD83D\\uDCCE');}"
        "var mt=document.createElement('div');mt.id='siha-sup-prev-meta';"
        "var nm=document.createElement('div');nm.id='siha-sup-prev-name';nm.textContent=pending.name;"
        "var sz=document.createElement('div');sz.id='siha-sup-prev-size';"
        "sz.textContent=hsize(pending.file.size)+' · нажмите отправку';"
        "mt.appendChild(nm);mt.appendChild(sz);"
        "var x=document.createElement('button');x.id='siha-sup-prev-x';x.type='button';"
        "x.setAttribute('aria-label','Убрать');x.innerHTML='&times;';x.addEventListener('click',clearPending);"
        "prev.appendChild(th);prev.appendChild(mt);prev.appendChild(x);prev.classList.add('siha-show');}"
        "function uploadPending(){if(!pending)return;var p=pending;pending=null;"
        "if(prev){prev.classList.remove('siha-show');prev.innerHTML='';}"
        "addMedia('in',p.kind,p.url||'',p.name);"   # свой файл рисуем из локального blob (прокси не нужен)
        "if(attachBtn)attachBtn.disabled=true;"
        "ensureCsrf().then(function(tok){doUpload(p,tok);});}"   # CSRF перед сырой загрузкой
        "function doUpload(p,tok){"
        "fetch('/api/support/upload?name='+encodeURIComponent(p.name),{method:'POST',"
        "headers:{'Content-Type':p.file.type||'application/octet-stream','X-CSRF-Token':tok},"
        "credentials:'same-origin',body:p.file})"
        ".then(function(r){return r.json().catch(function(){return{};});}).then(function(j){"
        "if(attachBtn)attachBtn.disabled=false;"
        "if(!j||j.status!=='ok'){setErr((j&&j.msg)||'Не удалось загрузить файл.');"
        "if(j&&j.need_open)hasThread=false;}else{setErr('');}})"
        ".catch(function(){if(attachBtn)attachBtn.disabled=false;setErr('Не удалось загрузить файл.');});}"
        "if(UP){"
        "if(attachBtn)attachBtn.addEventListener('click',function(){if(fileInput)fileInput.click();});"
        "if(fileInput)fileInput.addEventListener('change',function(){"
        "var f=fileInput.files&&fileInput.files[0];fileInput.value='';stageFile(f);});"
        # Ctrl+V: вставка картинки из буфера
        "if(ta)ta.addEventListener('paste',function(e){var items=(e.clipboardData||{}).items||[];"
        "for(var i=0;i<items.length;i++){var it=items[i];"
        "if(it.kind==='file'&&(it.type||'').indexOf('image/')===0){var f=it.getAsFile();if(f){e.preventDefault();"
        "var nm=(f.name&&f.name!=='image.png')?f.name:('вставка-'+Date.now()+'.png');"
        "try{stageFile(new File([f],nm,{type:f.type||'image/png'}),nm);}catch(_){stageFile(f,nm);}return;}}}});"
        # Drag&Drop (десктоп)
        "if(panel){panel.addEventListener('dragover',function(e){e.preventDefault();});"
        "panel.addEventListener('drop',function(e){e.preventDefault();var dt=e.dataTransfer;"
        "if(dt&&dt.files&&dt.files.length)stageFile(dt.files[0]);});}"
        "}"
        # ── бабл-подсказка над кнопкой ──
        "var nudge=document.getElementById('siha-sup-nudge');"
        "function hideNudge(){if(nudge)nudge.classList.remove('siha-show');}"
        "function dismissNudge(){hideNudge();try{localStorage.setItem('siha_sup_nudge','1');}catch(e){}}"
        # ── мобилка: подложка (блок скролла позади) + лифт панели над клавиатурой ──
        "var backdrop=document.getElementById('siha-sup-backdrop');"
        "function isMobile(){return window.innerWidth<=480;}"
        "var _prevOverflow='';"
        "function lockBg(){if(!isMobile())return;try{_prevOverflow=document.body.style.overflow;"
        "document.body.style.overflow='hidden';}catch(e){}if(backdrop)backdrop.classList.add('siha-open');}"
        "function unlockBg(){try{document.body.style.overflow=_prevOverflow||'';}catch(e){}"
        "if(backdrop)backdrop.classList.remove('siha-open');}"
        # Клавиатура (мобилка): подгоняем панель под видимую область (visualViewport) —
        # шапка вверху, поле ввода над клавиатурой, лента между ними скроллится.
        "function resetPanelGeom(){panel.style.bottom='';panel.style.height='';panel.style.maxHeight='';}"
        "function adjustPanel(){if(!window.visualViewport||!panelVisible)return;"
        "if(!isMobile()){resetPanelGeom();return;}"
        # Держим нижнюю границу КОНТЕНТА на месте: при открытии клавиатуры панель
        # укорачивается снизу — сдвигаем ленту на дельту высоты, чтобы сообщение,
        # которое читает клиент (у нижнего края), не уехало за новую границу. И НЕ
        # прыгаем к последнему сообщению, если он прокрутил вверх. Мерим высоту
        # ленты ДО и ПОСЛЕ ресайза; scrollTop браузер сам клампит.
        "var oldH=msgs.clientHeight;"
        "var vv=window.visualViewport,kb=Math.max(0,window.innerHeight-vv.height-vv.offsetTop);"
        "if(kb>0){panel.style.bottom=kb+'px';panel.style.height=Math.max(220,vv.height-12)+'px';"
        "panel.style.maxHeight='none';}else{resetPanelGeom();}"
        "var newH=msgs.clientHeight;if(newH!==oldH)msgs.scrollTop+=(oldH-newH);}"
        # ── хост-модалки (кабинет/лендинг): прячем кнопку+бабл, пока открыта ЧУЖАЯ модалка ──
        "function anyHostModalOpen(){var b=document.getElementById('backdrop');"
        "if(b&&b.classList&&!b.classList.contains('hidden'))return true;"
        "var ab=document.getElementById('auth-backdrop');"
        "if(ab&&ab.classList&&!ab.classList.contains('hidden'))return true;"
        "if(document.querySelector('.modal-active'))return true;"
        "try{if(document.body.style.overflow==='hidden'&&!panelVisible)return true;}catch(e){}return false;}"
        # Прячем кнопку/бабл ТОЛЬКО на узких экранах (<768px), где bottom-sheet-модалка
        # перекрывает их. На широких модалка по центру (max-w-lg), кнопка справа внизу её
        # не задевает → оставляем доступной.
        "function hostModalBlocksFab(){return window.innerWidth<768&&anyHostModalOpen();}"
        "function syncChrome(){var hide=hostModalBlocksFab();if(fab)fab.style.display=hide?'none':'';"
        "if(hide)hideNudge();}"
        # ── открыть/закрыть панель ──
        "function openPanel(){panel.classList.add('siha-open');panelVisible=true;opened=true;"
        "if(dot)dot.style.display='none';hideNudge();lockBg();adjustPanel();"
        # История грузится при КАЖДОМ открытии (не один раз): так ответы, пришедшие
        # пока виджет был закрыт / вкладка в фоне / SSE отвалился, всегда подтянутся
        # (раньше грузилось однократно → веб-ответы терялись, в TG приходили всегда).
        "loaded=true;loadHistory(true);}"            # true → показать разделитель «непрочитано»
        "function closePanel(){panel.classList.remove('siha-open');panelVisible=false;unlockBg();resetPanelGeom();}"
        "fab.addEventListener('click',function(){panelVisible?closePanel():openPanel();});"
        "var cl=document.getElementById('siha-sup-close');if(cl)cl.addEventListener('click',closePanel);"
        "if(backdrop)backdrop.addEventListener('click',closePanel);"
        # На мобилке панель ДОЛЖНА быть статичной: подгоняем её ТОЛЬКО под
        # клавиатуру (visualViewport 'resize'), но НЕ на 'scroll'. Раньше
        # 'scroll'-слушатель репозиционировал окно на каждый сдвиг визуального
        # вьюпорта (рывки/rubber-band ленты, сворачивание адресной строки) —
        # на iPhone 7 это ощущалось как «чат можно таскать». overscroll-behavior
        # на ленте гасит прокрутку-цепочку к странице за панелью.
        "if(window.visualViewport){window.visualViewport.addEventListener('resize',adjustPanel);}"
        "if(ta)ta.addEventListener('focus',function(){setTimeout(adjustPanel,300);});"
        # Наблюдаем за хост-модалками (класс backdrop'ов + style body) → прячем кнопку/бабл.
        "['backdrop','auth-backdrop'].forEach(function(id){var el=document.getElementById(id);"
        "if(el){try{new MutationObserver(syncChrome).observe(el,{attributes:true,attributeFilter:['class']});}catch(e){}}});"
        "try{new MutationObserver(syncChrome).observe(document.body,{attributes:true,attributeFilter:['style']});}catch(e){}"
        "syncChrome();"
        # ── лайтбокс (полноэкранный просмотр картинки с крестиком) ──
        "var lb=document.getElementById('siha-sup-lb'),"
        "lbImg=document.getElementById('siha-sup-lb-img'),"
        "lbX=document.getElementById('siha-sup-lb-x');"
        "function openLB(src){if(!lb||!lbImg||!src)return;lbImg.src=src;lb.classList.add('siha-open');}"
        "function closeLB(){if(!lb)return;lb.classList.remove('siha-open');if(lbImg)lbImg.src='';}"
        "if(lb)lb.addEventListener('click',function(e){if(e.target===lb)closeLB();});"
        "if(lbX)lbX.addEventListener('click',closeLB);"
        "document.addEventListener('keydown',function(e){if(e.key==='Escape'&&lb&&lb.classList.contains('siha-open'))closeLB();});"
        # Возврат вкладки из фона (особенно мобилки, где SSE засыпает) — подтянуть
        # пропущенные ответы, если чат открыт и тред существует.
        "document.addEventListener('visibilitychange',function(){"
        "if(!document.hidden&&panelVisible&&hasThread){loadHistory();}});"
        # Показ бабла: через 2.5с, если не закрыт ранее и панель не открыта; авто-прячем через 9с.
        "if(nudge){var nd=false;try{nd=localStorage.getItem('siha_sup_nudge')==='1';}catch(e){}"
        "if(!nd){setTimeout(function(){if(!panelVisible&&!hostModalBlocksFab()){nudge.classList.add('siha-show');"
        "setTimeout(hideNudge,9000);}},2500);}"
        "nudge.addEventListener('click',function(e){"
        "if(e.target&&e.target.id==='siha-sup-nudge-x'){e.stopPropagation();dismissNudge();return;}"
        "dismissNudge();openPanel();});}"
        # ── события формы ──
        "if(startBtn)startBtn.addEventListener('click',function(e){e.preventDefault();doOpen();});"
        "if(chatForm)chatForm.addEventListener('submit',function(e){e.preventDefault();doSend();});"
        "if(ta)ta.addEventListener('keydown',function(e){if(e.key==='Enter'&&!e.shiftKey){"
        "e.preventDefault();doSend();}});"
        # Turnstile callback (глобально — data-callback в разметке)
        "window.onSihaSupTs=function(tok){window.__sihaSupTs=tok;};"
        "})();</script>"
    )


def _intro_block(use_turnstile: bool, turnstile_sitekey: str) -> str:
    """Форма «представиться» для анонима: имя + контакт + капча."""
    if use_turnstile and turnstile_sitekey:
        cap = (f'<div class="cf-turnstile" data-sitekey="{turnstile_sitekey}" '
               'data-callback="onSihaSupTs" data-theme="dark"></div>')
    else:
        cap = ('<div id="siha-sup-cap-wrap">'
               '<span id="siha-sup-cap-q">…</span>'
               '<input id="siha-sup-cap-a" type="text" inputmode="numeric" '
               'autocomplete="off" placeholder="ответ" style="width:90px">'
               '</div>')
    return (
        '<div id="siha-sup-intro">'
        '<p>Опишите вопрос — ответим здесь же. Оставьте имя и контакт, чтобы мы '
        'могли связаться, если вы закроете вкладку.</p>'
        '<input id="siha-sup-name" type="text" maxlength="64" placeholder="Ваше имя">'
        '<input id="siha-sup-contact" type="text" maxlength="128" '
        'placeholder="Контакт (Telegram / email / телефон)">'
        + cap +
        '<div id="siha-sup-err"></div>'
        '<button id="siha-sup-start" class="siha-sup-btn">Начать чат</button>'
        '</div>'
    )


def _nudge_block(nudge_text: str) -> str:
    """Бабл-подсказка над кнопкой. Пусто → не рендерим. Текст экранируем
    (приходит из business_settings — редактируется в админке)."""
    txt = " ".join(str(nudge_text or "").split())
    if not txt:
        return ""
    return (
        '<div id="siha-sup-nudge" role="button" tabindex="0">'
        f'<span>{_html.escape(txt)}</span>'
        '<button id="siha-sup-nudge-x" type="button" aria-label="Скрыть">&times;</button>'
        '</div>'
    )


from stores.project_settings import brand


def render(*, enabled: bool, logged_in: bool,
           use_turnstile: bool = False, turnstile_sitekey: str = "",
           nudge_text: str = "", upload_enabled: bool = False,
           max_image_mb: int = 5, max_file_mb: int = 5,
           max_video_mb: int = 20) -> str:
    """HTML-сниппет виджета (кнопка + панель + стили + скрипт). enabled=False →
    пустая строка (виджет не рендерится). Вставляется ПЕРЕД </body>.
    nudge_text — подсказка-бабл над кнопкой (пусто → только кнопка).
    upload_enabled — показать «скрепку» (загрузка файлов)."""
    if not enabled:
        return ""
    # Залогиненному капча/форма не нужны — чат сразу. Анониму — intro-форма.
    intro = "" if logged_in else _intro_block(use_turnstile, turnstile_sitekey)
    chat_hidden = "flex" if logged_in else "none"
    # accept с image/*,video/* → на телефоне открывается нативная галерея/камера;
    # doc-типы — чтобы можно было приложить логи/json/pdf.
    attach = (
        '<input id="siha-sup-fileinput" type="file" style="display:none" '
        'accept="image/*,video/*,.pdf,.txt,.log,.json,.csv,.yaml,.yml,.xml,.har,.zip">'
        '<button id="siha-sup-attach" type="button" aria-label="Прикрепить файл" '
        'title="Прикрепить файл"><i class="fa-solid fa-paperclip"></i></button>'
    ) if upload_enabled else ""
    preview = '<div id="siha-sup-preview"></div>' if upload_enabled else ""
    return (
        _CSS +
        '<div id="siha-sup-root">'
        + _nudge_block(nudge_text) +
        '<button id="siha-sup-fab" aria-label="Поддержка" title="Поддержка">'
        '<i class="fa-solid fa-headset"></i><span class="siha-sup-dot"></span></button>'
        '<div id="siha-sup-backdrop"></div>'
        '<div id="siha-sup-panel" role="dialog" aria-label="Чат поддержки">'
        f'<div id="siha-sup-head"><div><b>Поддержка {brand()}</b>'
        '<div class="siha-sub">Обычно отвечаем в течение дня</div></div>'
        '<button id="siha-sup-close" aria-label="Закрыть">&times;</button></div>'
        '<div id="siha-sup-body">'
        + intro +
        f'<div id="siha-sup-chat" style="display:{chat_hidden};flex:1;flex-direction:column;min-height:0">'
        '<div id="siha-sup-msgs"></div>'
        + preview +
        '<form id="siha-sup-form">'
        + attach +
        '<textarea id="siha-sup-text" rows="1" maxlength="4000" '
        'placeholder="Сообщение…"></textarea>'
        '<button id="siha-sup-send" type="submit" aria-label="Отправить">'
        '<i class="fa-solid fa-paper-plane"></i></button>'
        '</form>'
        '</div>'   # chat
        '</div>'   # body
        '</div>'   # panel
        '<div id="siha-sup-lb" aria-hidden="true">'
        '<img id="siha-sup-lb-img" alt="">'
        '<button id="siha-sup-lb-x" type="button" aria-label="Закрыть">&times;</button>'
        '</div>'   # lightbox
        '</div>'   # root
        + _script(logged_in, use_turnstile, upload_enabled,
                  max_image_mb, max_file_mb, max_video_mb)
    )
