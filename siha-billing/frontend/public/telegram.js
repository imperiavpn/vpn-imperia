// The session is scoped to this webview, never to the browser's cookie jar.
function storage(){
  try{sessionStorage.getItem('probe');return sessionStorage;}catch{
    const memory=new Map();
    return {getItem:k=>memory.get(k),setItem:(k,v)=>memory.set(k,v),removeItem:k=>memory.delete(k),clear:()=>memory.clear()};
  }
}
export const store=storage();
const web=window.Telegram?.WebApp;
const params=new URLSearchParams(location.hash.slice(1));
let raw=web?.initData||params.get('tgWebAppData');
// A navigation hint only. Session authorization always uses signed initData.
export const startDoc=web?.initDataUnsafe?.start_param||new URLSearchParams(raw||'').get('start_param')
  ||new URLSearchParams(location.search).get('tgWebAppStartParam');
const key='imperia.tg.session';
let token=store.getItem(key);
export const mini=!!(raw||token||params.has('tgWebAppPlatform'));
export function setToken(value){
  token=value;store.setItem(key,value);
}
export function headers(){
  return token?{Authorization:'Bearer '+token}:{};
}
export function openInvoice(url){
  const invoice=new URL(url);
  const match=invoice.pathname.match(/^\/(?:\$|invoice\/)([a-zA-Z0-9_-]+)$/);
  if(invoice.origin!=='https://t.me'||!match)throw Error('Не удалось открыть счёт Telegram.');
  if(web?.openInvoice)web.openInvoice(url);
  else post('web_app_open_invoice',{slug:match[1]});
}
export function openBrowser(url){
  if(web?.openLink)web.openLink(url);
  else if(window.TelegramWebviewProxy||parent!==window||window.external?.notify)
    post('web_app_open_link',{url});
  else window.open(url,'_blank','noopener,noreferrer');
}
const origins=['https://web.telegram.org','https://webk.telegram.org','https://webz.telegram.org'];
const parentOrigin=origins.find(o=>document.referrer.startsWith(o+'/'))||origins[0];
function post(eventType,eventData={}){
  if(window.TelegramWebviewProxy)window.TelegramWebviewProxy.postEvent(eventType,JSON.stringify(eventData));
  else if(parent!==window)parent.postMessage(JSON.stringify({eventType,eventData}),parentOrigin);
  else if(window.external?.notify)window.external.notify(JSON.stringify({eventType,eventData}));
}
function bridge(){
  const root=document.documentElement;
  root.classList.add('in-telegram');
  function receive(name,data){
    if(!data)return;
    const px=x=>Math.min(4096,Math.max(0,Number(x)||0))+'px';
    if(name==='viewport_changed'&&data.height>0)root.style.setProperty('--mini-height',px(data.height));
    for(const k of ['safe_area','content_safe_area']){
      if(name===k+'_changed')for(const side of ['top','bottom','left','right'])
        root.style.setProperty('--'+k+'-'+side,px(data[side]));
    }
  }
  if(web){
    const sync=()=>{
      receive('viewport_changed',{height:web.viewportHeight});
      receive('safe_area_changed',web.safeAreaInset);
      receive('content_safe_area_changed',web.contentSafeAreaInset);
    };
    for(const name of ['viewportChanged','safeAreaChanged','contentSafeAreaChanged'])web.onEvent?.(name,sync);
    sync();web.expand?.();web.ready?.();return;
  }
  addEventListener('message',ev=>{
    if(ev.source!==parent||!origins.includes(ev.origin))return;
    try{const msg=typeof ev.data==='string'?JSON.parse(ev.data):ev.data;receive(msg.eventType,msg.eventData);}catch{/* Ignore unrelated webview events. */}
  });
  window.TelegramGameProxy={receiveEvent:receive};
  window.TelegramGameProxy_receiveEvent=receive;
  window.Telegram={WebView:{receiveEvent:receive}};
  for(const name of ['ready','expand','request_viewport','request_safe_area','request_content_safe_area'])post('web_app_'+name);
}
export async function initialize(api){
  if(!mini)return;
  bridge();
  if(raw){
    history.replaceState(null,'',location.pathname+location.search);
    if(store.getItem('imperia.tg.hash')!==new URLSearchParams(raw).get('hash')||!token){
      store.clear();token=null;
      setToken((await api('mini',{init:raw})).session);
      store.setItem('imperia.tg.hash',new URLSearchParams(raw).get('hash')||'');
    }
    raw=null;
  }
  if(!token)throw Error('Откройте кабинет заново через Telegram.');
}
