let servers=[], users=[], domainItems=[], inboundRows=[], inboundDomains=[];
let uState={search:'',status:'all',sort:'topup_total',order:'desc',page:1,page_size:25,pages:1};
// Редакторы серверов/пулов: состояние пикеров членства.
let srvPoolsAll=[], srvPoolsSel=new Set();          // пулы в редакторе сервера
let poolSrvAll=[], poolSrvSel=new Set(), poolSrvMode='all';  // серверы в редакторе пула
let srvInboundsCache=null;                          // кэш /api/inbounds/all (ленивый)

// C.0: карта id-таба → человекочитаемый заголовок (для mobile header'а).
const TAB_TITLES = {
  dashboard:'Главная', users:'Пользователи', trial:'Пробный доступ', plans:'Тарифы',
  payments:'Платежи', events:'События', promo:'Промокоды',
  servers:'Серверы', pools:'Пулы серверов', domains:'Домены', cdnfronts:'CDN-фронты', edgedomains:'Домены доступа', nodetokens:'Токены нод', conntemplates:'Шаблоны подключений', inbounds:'Inbounds',
  xrayretry:'Xray Retry', files:'Файлы', bot:'Бот',
  'sub-settings':'Подписка', landing:'Лендинг', content:'Контент сайта', system:'Система',
  errors:'Журнал', audit:'Аудит', antifraud:'Антифрод',
  telemetry:'Исследование логов', debugkeys:'Debug-ключи',
};
function switchTab(t){
  ['dashboard','servers','pools','users','trial','plans','payments','events','domains','cdnfronts','edgedomains','nodetokens','conntemplates','inbounds','files','bot','sub-settings','landing','content','system','errors','audit','xrayretry','antifraud','promo','notifications','telemetry','debugkeys'].forEach(n=>{
    const v=document.getElementById('view-'+n); if(v) v.classList.toggle('hidden', n!==t);
    // C.0: новая nav-стилизация. active — с левым акцентом + белый текст;
    // остальные — базовый navbtn (класс задан в HTML, тут только toggle).
    const tb=document.getElementById('tab-'+n);
    if(tb){
      if(n===t) tb.classList.add('active');
      else tb.classList.remove('active');
    }
  });
  // Mobile header title + автозакрытие sidebar'а после выбора.
  const title=document.getElementById('mobile-tab-title');
  if(title) title.textContent = TAB_TITLES[t] || t;
  toggleSidebar(false);
  if(t==='dashboard'){ loadDashboard(); startSysMetricsPoll(); }
  else { stopSysMetricsPoll(); }
  if(t==='servers') loadServers();
  if(t==='users') loadUsers();
  if(t==='trial') editTrial();
  if(t==='plans') loadPlans();
  if(t==='payments'){ loadPayments(); loadPayMethods(); }
  if(t==='events') loadEvents();
  if(t==='domains') loadDomains();
  if(t==='cdnfronts') loadCdnFronts();
  if(t==='edgedomains') loadEdgeDomains();
  if(t==='nodetokens'){ loadNodeTokens(); loadServerFlags(); }
  if(t==='conntemplates') loadConnTemplates();
  if(t==='inbounds') loadInbounds();
  if(t==='files') loadFilesList();
  if(t==='bot') switchBot(botSub);
  if(t==='sub-settings') loadSubSettings();
  if(t==='system'){ loadSystem(); loadProdVersion(); loadRollback(); }
  if(t==='errors') loadErrors();
  if(t==='telemetry') tmSetMode(tmMode);
  if(t==='audit') loadAudit();
  if(t==='xrayretry') loadXrayRetry();
  if(t==='antifraud'){ loadBlacklist(); loadEmailDomainsStats(); }
  if(t==='promo') loadPromoCodes();
  if(t==='debugkeys') loadDebugKeys();
  if(t==='content') loadSiteContent();
  if(t==='landing') loadLanding();
  if(t==='pools') loadPools();
  if(t==='notifications') loadNotifications();
}

// C.0: mobile sidebar toggle. Открытие → добавить .open обоим (sidebar +
// backdrop); закрытие — снять. На desktop CSS media-query игнорирует
// эти классы, sidebar остаётся видимым.
function toggleSidebar(open){
  const s = document.getElementById('sidebar');
  const b = document.getElementById('sidebar-backdrop');
  if(!s || !b) return;
  const shouldOpen = open === undefined ? !s.classList.contains('open') : !!open;
  s.classList.toggle('open', shouldOpen);
  b.classList.toggle('open', shouldOpen);
}

// ───── REG-049 Антифрод email ─────
async function loadBlacklist(){
  const j=await(await fetch('/admin/api/blacklisted_domains')).json();
  const items=j.items||[];
  document.getElementById('bl-count').innerText = items.length + ' доменов';
  const tbody=document.getElementById('bl-rows');
  if(!items.length){ tbody.innerHTML='<tr><td colspan="4" class="text-gray-500 text-center py-6">Список пуст</td></tr>'; return; }
  tbody.innerHTML = items.map(it=>{
    const dom = esc(it.domain);
    const added = it.added_at ? (it.added_at.replace('T',' ').slice(0,16)+' UTC') : '';
    const reason = esc(it.reason||'');
    return `<tr class="border-t border-gray-700/50">
      <td class="px-3 py-2 font-mono text-red-400">${dom}</td>
      <td class="px-3 py-2 text-xs text-gray-500">${added}</td>
      <td class="px-3 py-2 text-gray-300">${reason}</td>
      <td class="px-3 py-2 text-right"><button onclick="blRemove('${dom}')" class="text-xs bg-gray-700 hover:bg-gray-600 px-2 py-1 rounded"><i class="fa-solid fa-trash"></i></button></td>
    </tr>`;
  }).join('');
}

async function blAdd(){
  const domain = (document.getElementById('bl-domain').value||'').trim().toLowerCase();
  const reason = (document.getElementById('bl-reason').value||'').trim();
  if(!domain || !domain.includes('.') || domain.includes('@')){ alert('Введите валидный домен (например, tempmail.com)'); return; }
  const j=await(await fetch('/admin/api/blacklisted_domains', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({domain, reason})})).json();
  if(j.status==='ok'){ document.getElementById('bl-domain').value=''; document.getElementById('bl-reason').value=''; loadBlacklist(); }
  else alert(j.msg||'Ошибка');
}

async function blRemove(domain){
  if(!await uiConfirm('Убрать '+domain+' из чёрного списка?')) return;
  const j=await(await fetch('/admin/api/blacklisted_domains/delete', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({domain})})).json();
  if(j.status==='ok'){ loadBlacklist(); }
  else alert(j.msg||'Ошибка');
}

async function loadEmailDomainsStats(){
  const limit = document.getElementById('eds-limit').value || 50;
  const j=await(await fetch('/admin/api/email_domains_stats?limit='+encodeURIComponent(limit))).json();
  const items=j.items||[];
  const tbody=document.getElementById('eds-rows');
  if(!items.length){ tbody.innerHTML='<tr><td colspan="5" class="text-gray-500 text-center py-6">Нет данных</td></tr>'; return; }
  tbody.innerHTML = items.map(it=>{
    const dom = esc(it.domain);
    return `<tr class="border-t border-gray-700/50">
      <td class="px-3 py-2 font-mono">${dom}</td>
      <td class="px-3 py-2 text-right text-white font-semibold">${it.total}</td>
      <td class="px-3 py-2 text-right text-green-400">${it.verified}</td>
      <td class="px-3 py-2 text-right text-gray-500">${it.deleted}</td>
      <td class="px-3 py-2 text-right"><button onclick="document.getElementById('bl-domain').value='${dom}'; document.getElementById('bl-domain').scrollIntoView({behavior:'smooth',block:'center'});" class="text-xs bg-red-600/20 text-red-400 hover:bg-red-600/30 px-2 py-1 rounded"><i class="fa-solid fa-ban mr-1"></i>В чёрный</button></td>
    </tr>`;
  }).join('');
}

// ───── Smart Routing: пулы серверов ─────
let poolsItems = [];
async function loadPools(){
  const j = await (await fetch('/admin/api/pools')).json();
  poolsItems = j.items || [];
  const tbody = document.getElementById('pools-rows');
  if(!poolsItems.length){ tbody.innerHTML='<tr><td colspan="4" class="text-gray-500 text-center py-6">Пулов ещё нет. Создай первый чтобы начать Smart Routing.</td></tr>'; return; }
  tbody.innerHTML = poolsItems.map(p=>{
    const names=(p.server_names||[]);
    const chips=names.length
      ? names.map(n=>`<span class="bg-gray-700/70 text-gray-300 px-1.5 py-0.5 rounded text-[10px] mr-1 mb-1 inline-block">${esc(n)}</span>`).join('')
      : '<span class="text-gray-600 text-[10px]">нет серверов</span>';
    return `
    <tr class="border-t border-gray-700/50 align-top">
      <td class="px-3 py-2 font-semibold text-white">${esc(p.name)}
        <div class="mt-1 max-w-md">${chips}</div></td>
      <td class="px-3 py-2 text-gray-400 text-xs">${esc(p.description||'')}</td>
      <td class="px-3 py-2 text-right"><span class="text-blue-300">${p.server_count}</span></td>
      <td class="px-3 py-2 text-right whitespace-nowrap">
        <button onclick="openPoolModal(${p.id})" class="text-xs bg-gray-700 hover:bg-gray-600 px-2 py-1 rounded mr-1"><i class="fa-solid fa-pen-to-square"></i></button>
        <button onclick="deletePool(${p.id})" class="text-xs bg-red-600/70 hover:bg-red-500 px-2 py-1 rounded"><i class="fa-solid fa-trash"></i></button>
      </td>
    </tr>`;}).join('');
}
async function openPoolModal(id){
  const [srvList, poolDataResp] = await Promise.all([
    fetch('/admin/api/servers').then(r=>r.json()),
    id ? fetch('/admin/api/pool/'+id).then(r=>r.json()) : Promise.resolve({pool:null}),
  ]);
  const pool = poolDataResp.pool;
  document.getElementById('pool-modal-title').innerText = pool ? 'Изменить пул' : 'Новый пул';
  document.getElementById('pool-id').value = pool ? pool.id : '';
  document.getElementById('pool-name').value = pool ? pool.name : '';
  document.getElementById('pool-desc').value = pool ? (pool.description||'') : '';
  poolSrvAll = Array.isArray(srvList?.servers) ? srvList.servers
             : Array.isArray(srvList?.items)   ? srvList.items : [];
  poolSrvSel = new Set(pool ? pool.server_ids : []);
  poolSrvMode = 'all';
  document.getElementById('pool-srv-filter').value = '';
  setPoolSrvMode('all');   // выставит подсветку кнопок + renderPoolServers()
  // Пулы v2: тип пула + пер-пул overrides.
  document.getElementById('pool-kind').value = (pool && pool.pool_kind) || 'server';
  document.getElementById('pool-routing-ref').value = (pool && pool.routing_ref) || '';
  document.getElementById('pool-uplink').value = (pool && pool.policy_uplink_only != null) ? pool.policy_uplink_only : '';
  document.getElementById('pool-downlink').value = (pool && pool.policy_downlink_only != null) ? pool.policy_downlink_only : '';
  document.getElementById('pool-inbound-proto').value = (pool && pool.inbound_protocol) || '';
  document.getElementById('pool-container-json').value = (pool && pool.container_json) ? pool.container_json : '';
  document.getElementById('pool-split-primary').value = (pool && pool.split_primary) || '';
  document.getElementById('pool-balancer-strategy').value = (pool && pool.balancer_strategy) || '';
  onPoolKindChange();
  if(pool && pool.id) loadPoolConns(pool.id); else renderPoolConns([]);
  showModal('pool-modal');
}
function onPoolKindChange(){
  const kind = document.getElementById('pool-kind').value;
  const wrap = document.getElementById('pool-conns-wrap');
  const isSplit = kind==='split';
  // Пер-пул настройки (routing/policy/скелет контейнера) действуют на пуле ЛЮБОГО
  // типа: для «Обычного» их тоже применяет build_subscription(server_overrides) →
  // build_profile(overrides). Поэтому pool-ov показываем всегда. Локальный inbound
  // (listener контейнера) — ТОЛЬКО у контейнерных пулов (connection/lifeline/split);
  // у «Обычного» inbound берётся по типу клиента, пер-пул не задаётся.
  const perPool = (kind==='connection'||kind==='lifeline'||isSplit);
  const ov = document.getElementById('pool-ov'); if(ov) ov.classList.remove('hidden');
  const inb = document.getElementById('pool-inbound-wrap'); if(inb) inb.classList.toggle('hidden', !perPool);
  const note = document.getElementById('pool-server-note'); if(note) note.classList.toggle('hidden', perPool);
  // Пер-пул стратегия балансировщика — только у «Обычного» (server) пула:
  // контейнер его сервера может иметь балансировщик (мультитранспорт).
  const strat = document.getElementById('pool-strategy-wrap'); if(strat) strat.classList.toggle('hidden', kind!=='server');
  wrap.classList.toggle('hidden', !(kind==='connection'||kind==='lifeline'||isSplit));
  // Парный пул: показываем ВТОРОЙ селект (TCP-сторона) + подсказку.
  const t2 = document.getElementById('pool-conn-type2');
  if(t2) t2.classList.toggle('hidden', !isSplit);
  const sh = document.getElementById('pool-split-hint');
  if(sh) sh.classList.toggle('hidden', !isSplit);
  const sp = document.getElementById('pool-split-primary-wrap');
  if(sp) sp.classList.toggle('hidden', !isSplit);
  // server-select для добавления подключений
  const sel = document.getElementById('pool-conn-srv');
  if(sel && poolSrvAll.length && !sel.dataset.filled){
    sel.innerHTML = poolSrvAll.map(s=>`<option value="${s.id}">${esc(_srvShown(s))}</option>`).join('');
    sel.dataset.filled='1';
  }
}
async function loadPoolConns(poolId){
  try{
    const j = await (await fetch('/admin/api/pool/'+poolId+'/connections')).json();
    // conn-type селекты (в парном пуле их два: UDP-сторона + TCP-сторона).
    const types = j.conn_types || [];
    const opts = '<option value="">(любое подключение)</option>' + types.map(t=>`<option value="${esc(t)}">${esc(t)}</option>`).join('');
    const ct = document.getElementById('pool-conn-type'); if(ct) ct.innerHTML = opts;
    const ct2 = document.getElementById('pool-conn-type2'); if(ct2) ct2.innerHTML = opts;
    renderPoolConns(j.items||[]);
  }catch(e){ renderPoolConns([]); }
}
function renderPoolConns(items){
  const box=document.getElementById('pool-conns-list');
  if(!box) return;
  box.innerHTML = items.length ? items.map(c=>{
    const label = c.conn_type2
      ? `UDP: <code class="text-blue-300">${esc(c.conn_type||'любое')}</code> · TCP: <code class="text-green-300">${esc(c.conn_type2)}</code>`
      : `<code class="text-blue-300">${esc(c.conn_type||'любое')}</code>`;
    return `
    <div class="flex items-center gap-2 bg-gray-800/60 rounded px-2 py-1">
      <span class="flex-1">${esc(c.server_name||('#'+c.server_id))} · ${label}</span>
      <button type="button" onclick="delPoolConn(${c.id})" class="text-red-400 hover:text-red-300"><i class="fa-solid fa-trash"></i></button>
    </div>`;}).join('') : '<span class="text-gray-600">пока нет подключений</span>';
}
async function addPoolConn(){
  const poolId = document.getElementById('pool-id').value;
  if(!poolId){ alert('Сначала сохрани пул (кнопка «Сохранить»), потом добавляй подключения.'); return; }
  const isSplit = document.getElementById('pool-kind').value==='split';
  const body = {
    pool_id: parseInt(poolId),
    server_id: parseInt(document.getElementById('pool-conn-srv').value),
    conn_type: document.getElementById('pool-conn-type').value,          // в парном = UDP-сторона
    conn_type2: isSplit ? document.getElementById('pool-conn-type2').value : '',  // TCP-сторона
  };
  const j = await (await fetch('/admin/api/pool/connection', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json();
  if(j.status==='ok') loadPoolConns(poolId); else alert(j.msg||'Ошибка');
}
async function delPoolConn(id){
  const poolId = document.getElementById('pool-id').value;
  const j = await (await fetch('/admin/api/pool/connection/'+id, {method:'DELETE'})).json();
  if(j.status==='ok') loadPoolConns(poolId); else alert(j.msg||'Ошибка');
}
function setPoolSrvMode(mode){
  poolSrvMode = mode;
  const a=document.getElementById('pool-srv-mode-all'), u=document.getElementById('pool-srv-mode-unsel');
  if(a&&u){
    const on='bg-blue-600 text-white', off='bg-gray-700 text-gray-300';
    a.className='text-xs px-2 py-1 rounded whitespace-nowrap '+(mode==='all'?on:off);
    u.className='text-xs px-2 py-1 rounded whitespace-nowrap '+(mode==='unsel'?on:off);
  }
  renderPoolServers();
}
function _srvShown(s){ return (s.display_name||'').trim() || s.name; }
function renderPoolServers(){
  const box=document.getElementById('pool-servers-cbx');
  const panel=document.getElementById('pool-selected-panel');
  const cnt=document.getElementById('pool-sel-count');
  if(!box) return;
  const q=(document.getElementById('pool-srv-filter').value||'').trim().toLowerCase();
  // Панель «выбранные» — чипы с крестиком (независимо от фильтра/режима).
  const selList=poolSrvAll.filter(s=>poolSrvSel.has(s.id));
  if(cnt) cnt.innerText=selList.length;
  panel.innerHTML = selList.length ? selList.map(s=>`
    <span class="flex items-center gap-1 bg-blue-600/20 text-blue-200 px-2 py-0.5 rounded-full text-xs">
      ${esc(_srvShown(s))}
      <button type="button" onclick="togglePoolSrv(${s.id},false)" class="hover:text-white"><i class="fa-solid fa-xmark"></i></button>
    </span>`).join('') : '<span class="text-gray-600 text-xs">пока пусто</span>';
  // Список для выбора: фильтр + режим (все / только не выбранные).
  let list=poolSrvAll;
  if(poolSrvMode==='unsel') list=list.filter(s=>!poolSrvSel.has(s.id));
  if(q) list=list.filter(s=>_srvShown(s).toLowerCase().includes(q) || (s.name||'').toLowerCase().includes(q) || (s.host||'').toLowerCase().includes(q));
  if(!poolSrvAll.length){ box.innerHTML='<span class="text-gray-500 text-xs">Серверов нет</span>'; return; }
  if(!list.length){ box.innerHTML='<span class="text-gray-500 text-xs">Ничего не найдено</span>'; return; }
  box.innerHTML = list.map(s=>{
    const disp=_srvShown(s), extra=(s.display_name&&s.display_name!==s.name)?` · ${esc(s.name)}`:'';
    return `<label class="flex items-center gap-2 hover:bg-gray-800/60 rounded px-1 py-0.5 cursor-pointer">
      <input type="checkbox" ${poolSrvSel.has(s.id)?'checked':''} onchange="togglePoolSrv(${s.id},this.checked)" class="rounded">
      <span class="${s.is_active?'text-gray-200':'text-gray-500 line-through'}">${esc(disp)}<span class="text-[10px] text-gray-500">${extra}</span></span>
      <span class="text-[10px] text-gray-500 ml-auto">${esc(s.host||'')}</span>
    </label>`;}).join('');
}
function togglePoolSrv(sid, on){ if(on) poolSrvSel.add(sid); else poolSrvSel.delete(sid); renderPoolServers(); }
async function savePool(){
  const body = {
    id: document.getElementById('pool-id').value || null,
    name: document.getElementById('pool-name').value.trim(),
    description: document.getElementById('pool-desc').value.trim(),
    server_ids: Array.from(poolSrvSel),
  };
  if(!body.name){ alert('Укажите название пула'); return; }
  const j = await (await fetch('/admin/api/pool', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json();
  if(j.status !== 'ok'){ alert(j.msg || 'Ошибка'); return; }
  const poolId = j.id || (document.getElementById('pool-id').value ? parseInt(document.getElementById('pool-id').value) : null);
  // Пулы v2: тип пула + пер-пул overrides (отдельным запросом).
  if(poolId){
    const v2 = {
      pool_id: poolId,
      pool_kind: document.getElementById('pool-kind').value,
      routing_ref: document.getElementById('pool-routing-ref').value.trim(),
      // Пер-пул стратегия балансировщика — ТОЛЬКО для «Обычного» (server) пула
      // (его сервер может быть мультитранспортным → есть балансировщик). У
      // connection/lifeline/split балансировщика нет → шлём пусто (= глобаль).
      // observatory-интервалы/таймаут из UI не задаём (глобальные), шлём пусто.
      balancer_strategy: (document.getElementById('pool-kind').value==='server')
        ? document.getElementById('pool-balancer-strategy').value : '',
      observatory_interval: '',
      observatory_interval_happ: '',
      observatory_timeout: '',
      policy_uplink_only: document.getElementById('pool-uplink').value,
      policy_downlink_only: document.getElementById('pool-downlink').value,
      sort_order: 0,
      inbound_protocol: document.getElementById('pool-inbound-proto').value,
      container_json: document.getElementById('pool-container-json').value.trim(),
      split_primary: document.getElementById('pool-split-primary').value,
    };
    try{ await fetch('/admin/api/pool/v2', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(v2)}); }catch(e){}
    // Если создавали новый connection/lifeline пул — не закрываем, чтобы добавить подключения.
    if(!body.id && (v2.pool_kind==='connection'||v2.pool_kind==='lifeline'||v2.pool_kind==='split')){
      document.getElementById('pool-id').value = poolId;
      onPoolKindChange(); loadPoolConns(poolId);
      alert('Пул создан. Теперь добавь подключения ниже, затем закрой окно.');
      loadPools();
      return;
    }
  }
  closeModal(); loadPools();
}
async function deletePool(id){
  if(!await uiConfirm('Удалить пул? Тарифы, которые ссылались на него, потеряют этот источник.')) return;
  const j = await (await fetch('/admin/api/pool/'+id, {method:'DELETE'})).json();
  if(j.status === 'ok') loadPools();
  else alert(j.msg || 'Ошибка');
}

// ───── Приватные тарифы: grant/revoke в user card ─────
async function loadUserAllowedPlans(uid){
  const box = document.getElementById('uap-list');
  if(!box) return;
  const [gr, all] = await Promise.all([
    fetch('/admin/api/user/'+uid+'/allowed_plans').then(r=>r.json()),
    fetch('/admin/api/plans').then(r=>r.json()),
  ]);
  const granted = Array.isArray(gr?.items) ? gr.items : [];
  const grantedSet = new Set(granted.map(g=>g.plan_id));
  const allPlans = Array.isArray(all?.items) ? all.items : [];
  const privatePlans = allPlans.filter(p=>p && p.is_private);
  const ungranted = privatePlans.filter(p=>!grantedSet.has(p.id));
  const gRows = granted.map(g=>`
    <div class="flex items-center justify-between bg-gray-900/60 rounded-lg px-2 py-1.5 text-xs">
      <span><i class="fa-solid fa-lock text-yellow-400 mr-1"></i><b class="text-white">${esc(g.plan_name)}</b>
        <span class="text-gray-500 ml-1">${g.granted_at ? g.granted_at.replace('T',' ').slice(0,16) : ''}</span>
      </span>
      <button onclick="uapRevoke(${uid},${g.plan_id})" class="text-red-400 hover:text-red-300 text-xs"><i class="fa-solid fa-xmark"></i> Отозвать</button>
    </div>`).join('') || '<div class="text-gray-500 text-xs">Нет выданных приватных тарифов.</div>';
  const opts = ungranted.length
    ? ungranted.map(p=>`<option value="${p.id}">${esc(p.name)} — ${p.price_per_day}₽/день</option>`).join('')
    : '';
  const grantBar = ungranted.length ? `
    <div class="flex gap-2 mt-2">
      <select id="uap-select-${uid}" class="flex-1 bg-black/60 border border-gray-700 rounded-lg px-2 py-1 text-xs">${opts}</select>
      <button onclick="uapGrant(${uid})" class="bg-yellow-600/70 hover:bg-yellow-500 text-white text-xs px-3 py-1 rounded-lg"><i class="fa-solid fa-plus mr-1"></i>Выдать</button>
    </div>` : (privatePlans.length ? '<div class="text-gray-500 text-[11px] mt-2">Все приватные тарифы уже выданы этому юзеру.</div>' : '<div class="text-gray-500 text-[11px] mt-2">Приватных тарифов нет.</div>');
  box.innerHTML = gRows + grantBar;
}
async function uapGrant(uid){
  const sel = document.getElementById('uap-select-'+uid);
  if(!sel || !sel.value) return;
  const j = await (await fetch('/admin/api/user/'+uid+'/allowed_plans/grant', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({plan_id: parseInt(sel.value,10)})})).json();
  if(j.status === 'ok') loadUserAllowedPlans(uid);
  else alert(j.msg || 'Ошибка');
}
async function uapRevoke(uid, planId){
  if(!await uiConfirm('Отозвать доступ к этому тарифу? Уже созданные устройства не удаляются.')) return;
  const j = await (await fetch('/admin/api/user/'+uid+'/allowed_plans/revoke', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({plan_id: planId})})).json();
  if(j.status === 'ok') loadUserAllowedPlans(uid);
  else alert(j.msg || 'Ошибка');
}

// ───── П.13: Промокоды ─────
let _pcMode = 'random';
function pcSetMode(m){
  _pcMode = m;
  const active='flex-1 py-2 rounded-lg bg-purple-600 text-white font-semibold';
  const idle='flex-1 py-2 rounded-lg text-gray-400';
  const tabs={random:'pc-tab-random', manual:'pc-tab-manual', gift:'pc-tab-gift'};
  for(const [mode,id] of Object.entries(tabs)){
    const el=document.getElementById(id);
    if(el) el.className = (mode===m)?active:idle;
  }
  const show=(id,on)=>{const e=document.getElementById(id); if(e) e.classList.toggle('hidden', !on);};
  show('pc-count-wrap', m==='random');
  show('pc-code-wrap', m==='manual' || m==='gift');   // gift — ручной код
  show('pc-bonus-wrap', m!=='gift');                  // подарок не даёт деньги
  show('pc-expires-wrap', m!=='gift');                // у подарка своя дата
  show('pc-gift-wrap', m==='gift');
  if(m==='gift') loadPromoGiftPlans();
}
async function loadPromoGiftPlans(){
  const sel=document.getElementById('pc-grant-plan');
  if(!sel || sel.dataset.loaded) return;
  try{
    const j=await(await fetch('/admin/api/plans')).json();
    const plans=j.items||[];
    sel.innerHTML=plans.map(p=>`<option value="${p.id}">${esc(p.name)} (#${p.id})${p.bonus_role?' 🎁':''}</option>`).join('');
    const promoPlan=plans.find(p=>p.bonus_role==='promo');
    if(promoPlan) sel.value=String(promoPlan.id);
    sel.dataset.loaded='1';
  }catch(e){ sel.innerHTML='<option value="">— ошибка загрузки —</option>'; }
}
async function loadPromoCodes(){
  const j = await (await fetch('/admin/api/promo')).json();
  const items = j.items || [];
  const tbody = document.getElementById('pc-rows');
  if(!items.length){ tbody.innerHTML='<tr><td colspan="6" class="text-gray-500 text-center py-6">Промокодов нет</td></tr>'; return; }
  tbody.innerHTML = items.map(it=>{
    const statusBadge = it.status==='live'
      ? '<span class="text-green-400 text-xs">Активен</span>'
      : (it.status==='expired'
          ? '<span class="text-red-400 text-xs">Истёк</span>'
          : '<span class="text-yellow-400 text-xs">Исчерпан</span>');
    const uses = it.current_uses + (it.max_uses ? '/' + it.max_uses : ' / ∞');
    const expires = it.expires_at ? it.expires_at.replace('T',' ').slice(0,16) : '—';
    return `<tr class="border-t border-gray-700/50">
      <td class="px-3 py-2"><code class="text-purple-300 font-mono">${esc(it.code)}</code></td>
      <td class="px-3 py-2 text-right font-semibold text-green-400">${it.bonus_amount ? '+'+it.bonus_amount+'₽' : '🎁 подарок'}</td>
      <td class="px-3 py-2 text-right">${uses}</td>
      <td class="px-3 py-2 text-xs text-gray-500">${expires}</td>
      <td class="px-3 py-2">${statusBadge}</td>
      <td class="px-3 py-2 text-right whitespace-nowrap">
        <button onclick="pcCopy('${esc(it.code)}')" class="text-xs bg-gray-700 hover:bg-gray-600 px-2 py-1 rounded mr-1" title="Скопировать"><i class="fa-regular fa-copy"></i></button>
        <button onclick="pcDelete('${esc(it.code)}')" class="text-xs bg-red-600/70 hover:bg-red-500 px-2 py-1 rounded" title="Удалить"><i class="fa-solid fa-trash"></i></button>
      </td>
    </tr>`;
  }).join('');
}
async function pcCreate(){
  const maxUsesRaw = document.getElementById('pc-max-uses').value.trim();
  const maxUses = maxUsesRaw ? parseInt(maxUsesRaw, 10) : null;
  let payload;
  if(_pcMode === 'gift'){
    const code = document.getElementById('pc-code').value.trim();
    if(!code || code.length < 3){ alert('Код должен быть 3-20 символов'); return; }
    const until = document.getElementById('pc-gift-until').value;
    if(!until){ alert('Укажите дату окончания подарка'); return; }
    const grant = parseInt(document.getElementById('pc-grant-plan').value, 10);
    if(!grant){ alert('Выберите бонус-тариф'); return; }
    // Конец выбранного дня (23:59:59) — устройство живёт весь этот календарный день.
    payload = { mode:'gift', code, expires_at: until + 'T23:59:59', grant_plan_id: grant };
    if(maxUses) payload.max_uses = maxUses;
  } else {
    const bonus = parseFloat(document.getElementById('pc-bonus').value);
    if(!bonus || bonus <= 0){ alert('Бонус должен быть > 0'); return; }
    const expires = document.getElementById('pc-expires').value;
    payload = { mode: _pcMode, bonus_amount: bonus, expires_at: expires };
    if(maxUses) payload.max_uses = maxUses;
    if(_pcMode === 'random'){
      const count = parseInt(document.getElementById('pc-count').value, 10);
      if(!count || count <= 0){ alert('Количество должно быть > 0'); return; }
      payload.count = count;
    } else {
      const code = document.getElementById('pc-code').value.trim();
      if(!code || code.length < 3){ alert('Код должен быть 3-20 символов'); return; }
      payload.code = code;
    }
  }
  const j = await (await fetch('/admin/api/promo', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)})).json();
  const box = document.getElementById('pc-result');
  if(j.status === 'ok'){
    const codes = (j.codes || []).join(', ');
    box.innerHTML = `<div class="text-green-400"><i class="fa-solid fa-check mr-1"></i> Создано: <b>${j.codes.length}</b> код(ов). <button onclick="pcCopyAll(${JSON.stringify(j.codes).replace(/"/g, '&quot;')})" class="ml-2 text-xs bg-gray-700 hover:bg-gray-600 px-2 py-1 rounded"><i class="fa-regular fa-copy mr-1"></i>Скопировать все</button></div><div class="mt-2 text-xs font-mono text-gray-300 break-all">${esc(codes)}</div>`;
    loadPromoCodes();
  } else {
    box.innerHTML = `<div class="text-red-400"><i class="fa-solid fa-triangle-exclamation mr-1"></i> ${esc(j.msg || 'Ошибка')}</div>`;
  }
}
function pcCopy(code){
  navigator.clipboard.writeText(code).catch(()=>{});
}
function pcCopyAll(codes){
  navigator.clipboard.writeText(codes.join('\n')).catch(()=>{});
}
async function pcDelete(code){
  if(!await uiConfirm('Удалить промокод ' + code + '?')) return;
  const j = await (await fetch('/admin/api/promo/' + encodeURIComponent(code), {method:'DELETE'})).json();
  if(j.status === 'ok') loadPromoCodes();
  else alert(j.msg || 'Ошибка');
}

// ───── П.4: Контент сайта (i18n) ─────
async function loadSiteContent(){
  const lang = document.getElementById('sc-lang').value || 'ru';
  const j = await (await fetch('/admin/api/site_content?lang=' + encodeURIComponent(lang))).json();
  const box = document.getElementById('sc-list');
  const items = j.items || [];
  if(!items.length){ box.innerHTML='<div class="text-gray-500 text-center py-6">Ключей нет</div>'; return; }
  box.innerHTML = items.map(it=>{
    const badge = it.customized
        ? '<span class="text-[10px] uppercase tracking-wider bg-green-500/20 text-green-400 px-2 py-0.5 rounded-full">custom</span>'
        : '<span class="text-[10px] uppercase tracking-wider bg-gray-700 text-gray-400 px-2 py-0.5 rounded-full">default</span>';
    const ph = it.placeholders
        ? '<div class="text-[11px] text-gray-500">Плейсхолдеры: <code>' + esc(it.placeholders) + '</code></div>'
        : '';
    const meta = it.updated_at
        ? '<span class="text-[10px] text-gray-500">' + esc(it.updated_at.replace('T',' ').slice(0,16)) + ' UTC · ' + esc(it.updated_by || '') + '</span>'
        : '';
    return `<div class="bg-gray-900 rounded-xl border border-gray-700 p-3">
      <div class="flex items-center justify-between mb-1 gap-2">
        <div class="min-w-0">
          <div class="font-semibold text-sm text-white">${esc(it.title)}</div>
          <div class="text-[11px] text-gray-500"><code>${esc(it.key)}</code></div>
          ${ph}
        </div>
        <div class="flex items-center gap-2">${badge}${meta}</div>
      </div>
      <textarea id="sc-v-${esc(it.key)}" rows="3" class="w-full bg-black/60 border border-gray-700 rounded-lg p-2 text-sm font-mono focus:outline-none focus:border-blue-500 resize-y">${esc(it.value)}</textarea>
      <div class="flex gap-2 mt-2">
        <button onclick="scSave('${esc(it.key)}')" class="bg-green-600 hover:bg-green-500 px-3 py-1.5 rounded-lg text-xs font-semibold"><i class="fa-solid fa-floppy-disk mr-1"></i> Сохранить</button>
        ${it.customized ? `<button onclick="scReset('${esc(it.key)}')" class="bg-gray-700 hover:bg-gray-600 px-3 py-1.5 rounded-lg text-xs" title="Сбросить к дефолту"><i class="fa-solid fa-rotate-left mr-1"></i> Сброс</button>` : ''}
      </div>
    </div>`;
  }).join('');
}

async function scSave(key){
  const lang = document.getElementById('sc-lang').value || 'ru';
  const value = document.getElementById('sc-v-' + key).value;
  const j = await (await fetch('/admin/api/site_content', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({key, lang, value})})).json();
  if(j.status === 'ok') loadSiteContent();
  else alert(j.msg || 'Ошибка');
}

async function scReset(key){
  const lang = document.getElementById('sc-lang').value || 'ru';
  if(!await uiConfirm('Сбросить «' + key + '» к дефолту для ' + lang + '?')) return;
  const j = await (await fetch('/admin/api/site_content/reset', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({key, lang})})).json();
  if(j.status === 'ok') loadSiteContent();
  else alert(j.msg || 'Ошибка');
}

async function scCopyFromRu(){
  const dst = document.getElementById('sc-lang').value || 'ru';
  if(dst === 'ru'){ alert('Текущий язык — RU, копировать не откуда'); return; }
  if(!await uiConfirm('Скопировать значения из RU в ' + dst.toUpperCase() + '? Существующие переводы НЕ перезаписываются.')) return;
  const j = await (await fetch('/admin/api/site_content/copy_lang', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({src:'ru', dst, only_missing:true})})).json();
  if(j.status === 'ok'){ alert('Скопировано: ' + j.copied); loadSiteContent(); }
  else alert(j.msg || 'Ошибка');
}

// ───── П.6: Уведомления в ЛК ─────
// Внутренний loadNotifications админ-панели (не путать с loadNotifications ЛК —
// это разные scope'ы). Название совпадает т.к. вкладка называется одинаково.
function _nnKindChanged(){
  const kind = document.getElementById('nn-kind').value;
  document.getElementById('nn-target-wrap').style.display = (kind==='personal') ? 'block' : 'none';
  document.getElementById('nn-quota').style.display = (kind==='personal') ? 'none' : 'grid';
}
async function loadNotifications(){
  const j = await (await fetch('/admin/api/notifications')).json();
  const items = j.items || [];
  const tbody = document.getElementById('nn-rows');
  if(!items.length){ tbody.innerHTML='<tr><td colspan="7" class="text-gray-500 text-center py-6">Уведомлений нет</td></tr>'; return; }
  tbody.innerHTML = items.map(it=>{
    const kindColor = it.kind==='ad' ? 'text-purple-400' : (it.kind==='personal' ? 'text-yellow-400' : 'text-blue-400');
    const title = esc(it.title);
    const expires = it.expires_at ? it.expires_at.replace('T',' ').slice(0,16) : '—';
    const status = it.is_active
      ? '<span class="text-green-400 text-xs">Активно</span>'
      : '<span class="text-gray-500 text-xs">Выкл</span>';
    const kindLabel = it.kind + (it.kind==='personal' && it.target_user_id ? ' → #'+it.target_user_id : '');
    return `<tr class="border-t border-gray-700/50">
      <td class="px-3 py-2 font-mono text-xs ${kindColor}">${esc(kindLabel)}</td>
      <td class="px-3 py-2">${title}</td>
      <td class="px-3 py-2 text-right">${it.views}${it.max_views?'/'+it.max_views:''}</td>
      <td class="px-3 py-2 text-right">${it.unique_users}${it.max_unique_users?'/'+it.max_unique_users:''}</td>
      <td class="px-3 py-2 text-xs text-gray-500">${expires}</td>
      <td class="px-3 py-2">${status}</td>
      <td class="px-3 py-2 text-right whitespace-nowrap">
        <button onclick="nnToggle(${it.id})" class="text-xs bg-gray-700 hover:bg-gray-600 px-2 py-1 rounded mr-1" title="Вкл/Выкл"><i class="fa-solid fa-power-off"></i></button>
        <button onclick="nnDelete(${it.id})" class="text-xs bg-red-600/70 hover:bg-red-500 px-2 py-1 rounded" title="Удалить"><i class="fa-solid fa-trash"></i></button>
      </td>
    </tr>`;
  }).join('');
}
async function nnCreate(){
  const kind = document.getElementById('nn-kind').value;
  const title = document.getElementById('nn-title').value.trim();
  const body = document.getElementById('nn-body').value;
  if(!title){ alert('Заголовок обязателен'); return; }
  const payload = { kind, title, body };
  if(kind==='personal'){
    const tuid = parseInt(document.getElementById('nn-target').value, 10);
    if(!tuid){ alert('Для personal введи target_user_id'); return; }
    payload.target_user_id = tuid;
  } else {
    const mv = parseInt(document.getElementById('nn-max-views').value, 10);
    const mu = parseInt(document.getElementById('nn-max-users').value, 10);
    if(mv > 0) payload.max_views = mv;
    if(mu > 0) payload.max_unique_users = mu;
  }
  const exp = document.getElementById('nn-expires').value;
  if(exp) payload.expires_at = exp;
  const j = await (await fetch('/admin/api/notification', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)})).json();
  if(j.status==='ok'){
    document.getElementById('nn-title').value='';
    document.getElementById('nn-body').value='';
    document.getElementById('nn-target').value='';
    document.getElementById('nn-max-views').value='';
    document.getElementById('nn-max-users').value='';
    document.getElementById('nn-expires').value='';
    loadNotifications();
  } else alert(j.msg||'Ошибка');
}
async function nnToggle(id){
  const j = await (await fetch('/admin/api/notification/'+id+'/toggle', {method:'POST'})).json();
  if(j.status==='ok') loadNotifications();
  else alert(j.msg||'Ошибка');
}
async function nnDelete(id){
  if(!await uiConfirm('Удалить уведомление #'+id+'? Все просмотры тоже удалятся.')) return;
  const j = await (await fetch('/admin/api/notification/'+id, {method:'DELETE'})).json();
  if(j.status==='ok') loadNotifications();
  else alert(j.msg||'Ошибка');
}

async function loadSubSettings(){
  const j=await(await fetch('/admin/api/sub-settings')).json();
  const items=j.items||[];
  const box=document.getElementById('sub-settings-list');
  if(!items.length){box.innerHTML='<div class="text-gray-500 text-center py-8">Настроек нет</div>';return;}
  box.innerHTML=items.map(it=>{
    const placeholder=esc(it.placeholder||'');
    const value=esc(it.value||'');
    const def=esc(it.default||'');
    const defLabel=def?`Дефолт: <code>${def}</code>`:'Дефолт берётся из .env';
    // kind==textarea → многострочное поле (для per_app_list и т.п. длинных
    // значений). По умолчанию — обычный input, как было.
    const isArea=it.kind==='textarea';
    const field=isArea
      ? `<textarea id="ss-${esc(it.key)}" rows="8" placeholder="${placeholder}"
           class="flex-1 bg-black/60 border border-gray-700 rounded-lg px-3 py-2 text-sm font-mono focus:outline-none focus:border-blue-500">${value}</textarea>`
      : `<input type="text" id="ss-${esc(it.key)}" value="${value}" placeholder="${placeholder}"
           class="flex-1 bg-black/60 border border-gray-700 rounded-lg px-3 py-2 text-sm focus:outline-none focus:border-blue-500"/>`;
    const layoutClass=isArea?'flex flex-col gap-2':'flex gap-2';
    return `<div class="bg-gray-800 rounded-2xl p-4 border border-gray-700">
      <label class="font-semibold block mb-1">${esc(it.title)}</label>
      <div class="text-xs text-gray-500 mb-2"><code>${esc(it.key)}</code> · ${defLabel}</div>
      <div class="${layoutClass}">
        ${field}
        <button onclick="saveSubSetting('${esc(it.key)}')"
                class="bg-blue-600 hover:bg-blue-500 px-4 py-2 rounded-lg text-sm font-semibold whitespace-nowrap ${isArea?'self-end':''}">
          <i class="fa-solid fa-floppy-disk mr-1"></i> Сохранить
        </button>
      </div>
    </div>`;
  }).join('');
}

async function saveSubSetting(key){
  const value=document.getElementById('ss-'+key).value;
  const j=await(await fetch('/admin/api/sub-settings/save',{
    method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({key,value})
  })).json();
  if(j.status==='ok'){loadSubSettings();}else alert(j.msg||'Ошибка');
}

/* ---- СЕРВЕРЫ ---- */
function toggleAuthFields() {
  const isToken = document.getElementById('f-auth-type').value === 'token';
  document.getElementById('wrap-login').classList.toggle('hidden', isToken);
  document.getElementById('wrap-token').classList.toggle('hidden', !isToken);
}

async function loadServers(){
  const j=await(await fetch('/admin/api/servers')).json(); servers=j.servers||[];
  // Datalist для автодополнения отображаемого имени (при вводе «Нид» подскажет
  // «Нидерланды», если уже есть у другого сервера).
  const dl=document.getElementById('display-names-dl');
  if(dl){
    const uniq=[...new Set(servers.map(s=>(s.display_name||'').trim()).filter(Boolean))].sort();
    dl.innerHTML=uniq.map(n=>`<option value="${esc(n)}">`).join('');
  }
  const box=document.getElementById('servers-list');
  if(!servers.length){box.innerHTML='<div class="text-gray-500 text-center py-8">Серверов нет. Добавьте первый.</div>';return;}
  box.innerHTML=servers.map(s=>{
    const dot=s.is_active?'bg-yellow-500 animate-pulse':'bg-gray-600';
    const st=s.is_active?'Проверяю…':'Выключен';
    const dispBadge=s.display_name?`<span class="text-[10px] bg-indigo-500/20 text-indigo-300 px-1.5 py-0.5 rounded" title="Отображаемое имя (JSON-подписка)">${esc(s.display_name)}</span>`:'';
    const pools=(s.pool_names||[]);
    const poolBadges=pools.length
      ? `<div class="text-[10px] mt-1"><span class="text-gray-500"><i class="fa-solid fa-layer-group mr-1"></i>Пулы:</span> ${pools.map(n=>`<span class="bg-gray-700/70 text-gray-300 px-1.5 py-0.5 rounded ml-1">${esc(n)}</span>`).join('')}</div>`
      : `<div class="text-[10px] mt-1 text-gray-600"><i class="fa-solid fa-layer-group mr-1"></i>Не в пулах</div>`;
    return `<div class="bg-gray-800 rounded-2xl p-4 border border-gray-700 flex items-center justify-between gap-3" data-server-id="${s.id}">
      <div class="min-w-0"><div class="font-bold flex items-center gap-2 flex-wrap"><span class="w-2.5 h-2.5 rounded-full ${dot}" data-dot></span><span class="text-xs text-gray-500 font-mono">#${s.id}</span> ${esc(s.name)} ${dispBadge} <span class="text-xs text-gray-500" data-status>${st}</span></div>
      <div class="text-xs text-gray-400 mt-1 truncate">${esc(s.scheme)}://${esc(s.host)}:${s.port}/${esc(s.base_path)}</div>
      <div class="text-[10px] mt-1 bg-gray-900 inline-block px-2 py-0.5 rounded border border-gray-700">
         API: <b class="text-gray-400">${esc(s.host)}</b> <span class="mx-1 text-gray-600">|</span>
         Клиентам: <b class="${s.client_host ? 'text-blue-400' : 'text-gray-400'}">${esc(s.client_host || s.host)}</b>
      </div>
      ${s.front_ip ? `<div class="text-[10px] mt-1 inline-block px-2 py-0.5 rounded border border-emerald-800 bg-emerald-900/30 text-emerald-300"><i class="fa-solid fa-shuffle mr-1"></i>Фронт: ${esc(s.front_ip)}${s.front_domain?(' · '+esc(s.front_domain)):''}</div>` : ''}
      ${poolBadges}
      <div class="text-xs mt-1 hidden" data-health></div></div>
      <div class="flex items-center gap-2 flex-shrink-0">
        <button onclick="testServerById(${s.id})" title="Проверить" class="bg-gray-700 hover:bg-gray-600 w-9 h-9 rounded-lg"><i class="fa-solid fa-plug-circle-check"></i></button>
        <button onclick="toggleServer(${s.id})" title="Вкл/выкл" class="bg-gray-700 hover:bg-gray-600 w-9 h-9 rounded-lg"><i class="fa-solid fa-power-off ${s.is_active?'text-green-400':'text-gray-500'}"></i></button>
        <button onclick="openProvisionModal(${s.id})" title="Провижн ноды (SSH)" class="bg-gray-700 hover:bg-gray-600 w-9 h-9 rounded-lg"><i class="fa-solid fa-ellipsis-vertical"></i></button>
        <button onclick="openServerModal(${s.id})" title="Изменить" class="bg-gray-700 hover:bg-gray-600 w-9 h-9 rounded-lg"><i class="fa-solid fa-pen"></i></button>
        <button onclick="deleteServer(${s.id})" title="Удалить" class="bg-red-600/20 text-red-400 hover:bg-red-600/30 w-9 h-9 rounded-lg"><i class="fa-solid fa-trash-can"></i></button>
      </div></div>`;
  }).join('');
  refreshServersHealth();
}
async function refreshServersHealth(){
  try{
    const j=await(await fetch('/admin/api/servers/health')).json();
    (j.results||[]).forEach(r=>{
      const row=document.querySelector(`[data-server-id="${r.id}"]`); if(!row)return;
      const dot=row.querySelector('[data-dot]'), status=row.querySelector('[data-status]'), health=row.querySelector('[data-health]');
      dot.classList.remove('bg-yellow-500','animate-pulse','bg-gray-600','bg-green-500','bg-red-500');
      if(r.ok){
        dot.classList.add('bg-green-500');
        status.innerText='Включён';
        status.className='text-xs text-green-400';
        health.classList.add('hidden');
      }else{
        dot.classList.add('bg-red-500');
        status.innerText='ОШИБКА';
        status.className='text-xs text-red-400 font-semibold';
        health.classList.remove('hidden');
        health.className='text-xs text-red-400 mt-1 break-all';
        health.innerText=r.msg||'недоступен';
      }
    });
  }catch(e){/* пусть остаётся жёлтый — пользователь увидит что чек не прошёл */}
}
async function openServerModal(id){
  const s=id?servers.find(x=>x.id===id):null;
  document.getElementById('modal-title').innerText=s?'Изменить сервер':'Новый сервер';
  document.getElementById('f-id').value=s?s.id:'';
  document.getElementById('f-name').value=s?s.name:'';
  document.getElementById('f-display_name').value=s?(s.display_name||''):'';
  document.getElementById('f-scheme').value=s?s.scheme:'https';
  document.getElementById('f-port').value=s?s.port:'2053';
  document.getElementById('f-host').value=s?s.host:'';
  document.getElementById('f-client_host').value=s?(s.client_host||''):'';
  document.getElementById('f-base_path').value=s?s.base_path:'';
  document.getElementById('f-login').value=s?s.login:'admin';
  document.getElementById('f-password').value=s?s.password:'';

  // Добавляем загрузку токена
  document.getElementById('f-api_token').value=s?(s.api_token||''):'';

  // Переключаем интерфейс в зависимости от того, есть ли токен
  document.getElementById('f-auth-type').value=(s && s.api_token) ? 'token' : 'login';
  toggleAuthFields();

  document.getElementById('f-active').checked=s?s.is_active:true;
  document.getElementById('f-origin').checked=s?!!s.is_origin:false;
  const _asuf=document.getElementById('f-auto-suffix'); if(_asuf) _asuf.value=s?(s.auto_suffix||''):'';
  const _sport=document.getElementById('f-ssh_port'); if(_sport) _sport.value=(s&&s.ssh_port)?s.ssh_port:'';
  document.getElementById('test-result').classList.add('hidden');

  // Пулы сервера (двусторонне с редактором пула). Работает и для нового
  // сервера — pool_ids уйдут при создании.
  srvPoolsSel = new Set(s ? (s.pool_ids||[]) : []);
  document.getElementById('srv-pools-filter').value='';
  try{
    const pj = await (await fetch('/admin/api/pools')).json();
    srvPoolsAll = Array.isArray(pj?.items) ? pj.items : [];
  }catch(e){ srvPoolsAll=[]; }
  renderSrvPools();

  // Домены/IP и Inbounds — только для сохранённого сервера (нужен id).
  const domWrap=document.getElementById('srv-domains-wrap');
  const inbWrap=document.getElementById('srv-inbounds-wrap');
  const inbBox=document.getElementById('srv-inbounds');
  inbBox.classList.add('hidden'); inbBox.innerHTML='';
  document.getElementById('srv-inbounds-count').innerText='';
  const chev=document.getElementById('srv-inbounds-chev'); if(chev) chev.style.transform='';
  if(s){
    domWrap.classList.remove('hidden'); inbWrap.classList.remove('hidden');
    loadServerDomains(s.id);
  }else{
    domWrap.classList.add('hidden'); inbWrap.classList.add('hidden');
    document.getElementById('srv-domains-list').innerHTML='';
  }
  showModal('server-modal');
}

/* ---- Пулы в редакторе сервера (фильтр + выбор) ---- */
function renderSrvPools(){
  const box=document.getElementById('srv-pools-cbx'); if(!box) return;
  const q=(document.getElementById('srv-pools-filter').value||'').trim().toLowerCase();
  const list=srvPoolsAll.filter(p=>!q || (p.name||'').toLowerCase().includes(q));
  if(!srvPoolsAll.length){ box.innerHTML='<span class="text-gray-500 text-xs">Пулов ещё нет</span>'; return; }
  if(!list.length){ box.innerHTML='<span class="text-gray-500 text-xs">Ничего не найдено</span>'; return; }
  box.innerHTML=list.map(p=>`
    <label class="flex items-center gap-2 hover:bg-gray-800/60 rounded px-1 py-0.5 cursor-pointer">
      <input type="checkbox" ${srvPoolsSel.has(p.id)?'checked':''} onchange="toggleSrvPool(${p.id},this.checked)" class="rounded">
      <span class="text-gray-200">${esc(p.name)}</span>
      <span class="text-[10px] text-gray-500 ml-auto">${p.server_count} серв.</span>
    </label>`).join('');
}
function toggleSrvPool(pid, on){ if(on) srvPoolsSel.add(pid); else srvPoolsSel.delete(pid); }

/* ---- Домены/IP конкретного сервера (per-server, скоуп на его inbounds) ---- */
async function loadServerDomains(sid){
  const box=document.getElementById('srv-domains-list'); if(!box) return;
  box.innerHTML='<span class="text-gray-500 text-xs">Загрузка…</span>';
  try{
    const j=await(await fetch('/admin/api/server/'+sid+'/domains')).json();
    const items=j.items||[];
    if(!items.length){ box.innerHTML='<span class="text-gray-500 text-xs">Нет — добавьте домен/IP ниже.</span>'; return; }
    box.innerHTML=items.map(d=>{
      const dot=d.is_active?'bg-green-500':'bg-gray-600';
      const portTxt=d.port?(':'+d.port):'';
      return `<div class="flex items-center gap-2 bg-gray-900/60 rounded px-2 py-1">
        <span class="w-2 h-2 rounded-full ${dot}"></span>
        <span class="font-mono">${esc(d.host)}${esc(portTxt)}</span>
        ${d.label?`<span class="text-xs text-gray-500">${esc(d.label)}</span>`:''}
        <button type="button" onclick="deleteServerDomain(${d.id},${sid})" class="ml-auto text-red-400 hover:text-red-300"><i class="fa-solid fa-trash-can"></i></button>
      </div>`;
    }).join('');
  }catch(e){ box.innerHTML='<span class="text-red-400 text-xs">Ошибка загрузки</span>'; }
}
async function addServerDomain(){
  const sid=document.getElementById('f-id').value;
  if(!sid){ alert('Сначала сохраните сервер'); return; }
  const host=document.getElementById('srv-dom-host').value.trim();
  if(!host){ alert('Укажите host или IP'); return; }
  const body={ host, port:document.getElementById('srv-dom-port').value.trim()||null,
               label:document.getElementById('srv-dom-label').value.trim(), server_id:parseInt(sid,10) };
  const j=await(await fetch('/admin/api/domains/save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json();
  if(j.status==='ok'){ document.getElementById('srv-dom-host').value=''; document.getElementById('srv-dom-port').value=''; document.getElementById('srv-dom-label').value=''; loadServerDomains(sid); srvInboundsCache=null; }
  else alert(j.msg||'Ошибка');
}
async function deleteServerDomain(id, sid){
  if(!await uiConfirm('Удалить домен/IP сервера?')) return;
  await fetch('/admin/api/domains/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id})});
  loadServerDomains(sid); srvInboundsCache=null;
}

/* ---- Inbounds сервера в карточке (ленивая загрузка из /api/inbounds/all) ---- */
async function _getInboundsAll(force){
  if(srvInboundsCache && !force) return srvInboundsCache;
  const j=await(await fetch('/admin/api/inbounds/all')).json();
  srvInboundsCache = (j.status==='ok') ? j : {items:[],domains:[]};
  return srvInboundsCache;
}
async function toggleServerInbounds(){
  const box=document.getElementById('srv-inbounds');
  const chev=document.getElementById('srv-inbounds-chev');
  const sid=parseInt(document.getElementById('f-id').value,10);
  if(!sid) return;
  const willShow=box.classList.contains('hidden');
  box.classList.toggle('hidden');
  if(chev) chev.style.transform = willShow ? 'rotate(180deg)' : '';
  if(willShow){
    box.innerHTML='<div class="text-gray-500 text-xs py-2">Тяну inbound-ы…</div>';
    const data=await _getInboundsAll();
    inboundDomains=data.domains||[];
    const rows=(data.items||[]).filter(r=>r.server_id===sid);
    document.getElementById('srv-inbounds-count').innerText='('+rows.length+')';
    box.innerHTML = rows.length ? rows.map(r=>renderInboundRow(r)).join('')
                               : '<div class="text-gray-500 text-xs py-2">Нет inbound-ов (проверь авторизацию).</div>';
  }
}
function serverForm() {
  const authType = document.getElementById('f-auth-type').value;
  return {
    id: document.getElementById('f-id').value || null,
    name: document.getElementById('f-name').value.trim(),
    display_name: document.getElementById('f-display_name').value.trim(),
    pool_ids: Array.from(srvPoolsSel),
    scheme: document.getElementById('f-scheme').value,
    port: parseInt(document.getElementById('f-port').value) || 2053,
    host: document.getElementById('f-host').value.trim(),
    client_host: document.getElementById('f-client_host').value.trim(),
    base_path: document.getElementById('f-base_path').value.trim().replace(/^\/+|\/+$/g, ''),
    login: authType === 'login' ? document.getElementById('f-login').value.trim() : "",
    password: authType === 'login' ? document.getElementById('f-password').value : "",
    api_token: authType === 'token' ? document.getElementById('f-api_token').value.trim() : "",
    is_active: document.getElementById('f-active').checked,
    is_origin: document.getElementById('f-origin').checked,
    auto_suffix: (document.getElementById('f-auto-suffix')||{}).value || '',
    ssh_port: ((document.getElementById('f-ssh_port')||{}).value || '').trim()
  };
}
async function saveServer(){const j=await(await fetch('/admin/api/server/save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(serverForm())})).json();
  if(j.status==='ok'){closeModal();loadServers();}else alert(j.msg||'Ошибка');}
async function deleteServer(id){if(!await uiConfirm('Удалить сервер? Клиенты на нём перестанут получать ссылки.'))return;
  await fetch('/admin/api/server/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id})});loadServers();}
async function toggleServer(id){await fetch('/admin/api/server/toggle',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id})});loadServers();}
function showTest(el,j){el.classList.remove('hidden','bg-green-500/20','text-green-400','bg-red-500/20','text-red-400','bg-gray-700','text-gray-300');
  const ok=j.status==='ok'; el.classList.add(ok?'bg-green-500/20':'bg-red-500/20',ok?'text-green-400':'text-red-400'); el.innerText=(ok?'✅ ':'❌ ')+(j.msg||'');}
async function testServer(){const el=document.getElementById('test-result');el.classList.remove('hidden');el.className='text-sm mt-3 px-3 py-2 rounded-lg bg-gray-700 text-gray-300';el.innerText='Проверяю...';
  showTest(el, await(await fetch('/admin/api/server/test',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(serverForm())})).json());}
async function testServerById(id){const j=await(await fetch('/admin/api/server/test',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id})})).json();alert((j.status==='ok'?'✅ ':'❌ ')+(j.msg||''));}

/* ---- M5: провижн ноды (SSH-оркестрация M4) ---- */
function provBtn(id,verb,icon,label,primary){
  const c=primary?'bg-indigo-600 hover:bg-indigo-500':'bg-gray-700 hover:bg-gray-600';
  return `<button onclick="runProvision(${id},'${verb}')" class="${c} w-full text-left px-4 py-2.5 rounded-xl flex items-center gap-3"><i class="fa-solid ${icon} w-4 text-center"></i><span>${label}</span></button>`;
}
function openProvisionModal(id){
  const s=servers.find(x=>x.id===id); if(!s) return;
  document.getElementById('provision-title').innerText='Провижн: '+(s.display_name||s.name)+' (#'+s.id+')';
  document.getElementById('provision-dryrun').checked=false;
  const res=document.getElementById('provision-result'); res.classList.add('hidden'); res.innerText='';
  let acts='';
  if(s.is_origin){
    // origin-мост: связать со всеми exit'ами (мульти-exit веер).
    acts+=provBtn(id,'link-origin','fa-link','Связать с exit’ами',true);
    // Чистка недействительных связей origin↔exit: exit удалён из БД / выключен / сменился
    // домен (адрес to-exit-<id> устарел). «Связать» их пропускает (идемпотентно), поэтому
    // стейл-связь сама не чинится. relink (деф.) — после чистки пере-связать активные (для
    // смены домена ОБЯЗАТЕЛЕН). Dry-run (общий чекбокс сверху) — только показать план.
    acts+=`<div class="mt-1 p-3 rounded-xl bg-gray-800/60 border border-gray-700 space-y-2">
      <div class="text-xs text-gray-400 flex items-center gap-2"><i class="fa-solid fa-broom"></i> Чистка связей с exit'ами (удалённые/выключенные/сменившие домен)</div>
      <label class="flex items-center gap-2 text-xs text-gray-300"><input type="checkbox" id="clean-relink" checked class="rounded"> После чистки пере-связать активные (нужно при смене домена)</label>
      <button onclick="runCleanExits(${id})" class="bg-rose-600 hover:bg-rose-500 w-full text-left px-4 py-2.5 rounded-xl flex items-center gap-3"><i class="fa-solid fa-broom w-4 text-center"></i><span>Убрать недействительные связи</span></button>
      <button onclick="forceRepoint(${id})" class="bg-amber-600 hover:bg-amber-500 w-full text-left px-4 py-2.5 rounded-xl flex items-center gap-3"><i class="fa-solid fa-link w-4 text-center"></i><span>Пере-связать принудительно (все / один exit)</span></button>
      <div class="text-[11px] text-gray-500 leading-snug">Если exit сменил IP/домен, а «Убрать недействительные связи» показывает <code>repoint: []</code> (старый node-agent origin) — эта кнопка пере-создаёт to-exit принудительно. Спросит id exit-ноды (пусто = все размеченные exit'ы).</div>
    </div>`;
    // Фаза 2 CDN-шаблонов: перезаписать stream_settings ВСЕХ from-cdn инбаундов ноды
    // нода-частью выбранного шаблона (сохраняя path каждого) — единый механизм с клиентом.
    acts+=`<div class="mt-1 p-3 rounded-xl bg-gray-800/60 border border-gray-700 space-y-2">
      <div class="text-xs text-gray-400 flex items-center gap-2"><i class="fa-solid fa-rotate"></i> Синхронизация from-cdn инбаундов по CDN-шаблону (node-часть)</div>
      <select id="sync-tpl-select" class="w-full bg-gray-900 border border-gray-700 rounded-lg px-3 py-2 text-sm"><option value="">— шаблоны грузятся… —</option></select>
      <button onclick="runSyncInbounds(${id})" class="bg-amber-600 hover:bg-amber-500 w-full text-left px-4 py-2.5 rounded-xl flex items-center gap-3"><i class="fa-solid fa-rotate w-4 text-center"></i><span>Синхронизировать инбаунды ноды</span></button>
    </div>`;
    // Часть 2: назначить/снять nginx location /<SUB_PATH>/ → proxy на мастер (подписка через CDN).
    acts+=`<div class="mt-1 p-3 rounded-xl bg-gray-800/60 border border-gray-700 space-y-2">
      <div class="text-xs text-gray-400 flex items-center gap-2"><i class="fa-solid fa-diagram-project"></i> Подписка через CDN (Часть 2): location /&lt;SUB_PATH&gt;/ → мастер</div>
      <div class="text-[10px] text-gray-500">SUB_PATH — из business_settings, master — из CABINET_BASE_URL. Сперва Dry-run на КАЖДОЙ origin. Флаг SUB_HOST_CDN_ENABLED включать только после живого прогона на ВСЕХ origin + серты на мастере. Авто-откат при провале nginx -t.</div>
      <button onclick="runSetSubProxy(${id},false)" class="bg-teal-600 hover:bg-teal-500 w-full text-left px-4 py-2.5 rounded-xl flex items-center gap-3"><i class="fa-solid fa-diagram-project w-4 text-center"></i><span>Назначить путь подписки на origin</span></button>
      <button onclick="runSetSubProxy(${id},true)" class="bg-gray-700 hover:bg-gray-600 w-full text-left px-4 py-2.5 rounded-xl flex items-center gap-3"><i class="fa-solid fa-xmark w-4 text-center"></i><span>Снять путь подписки (откат)</span></button>
    </div>`;
  } else {
    // exit-нода: сделать Vision-релеем / перевести на сокеты.
    acts+=provBtn(id,'make-exit','fa-right-from-bracket','Сделать exit (Vision-релей)',true);
    acts+=provBtn(id,'migrate-sockets','fa-plug','Перевести на unix-сокеты',false);
  }
  // lifeline — TG-only канал для остановленных/просроченных (независимо от роли ноды;
  // ставишь на выбранные ноды, затем добавляешь их в lifeline-пул).
  acts+=provBtn(id,'make-lifeline','fa-heart-pulse','Сделать lifeline (TG-only)',true);
  // panel-over-443: доступ мастера к панели через 443 ноды (минует фильтруемый прямой
  // панель-порт RU→US/FI → ConnectTimeout при сборке /sub). Для ВСЕХ нод (панели везде).
  acts+=`<div class="mt-1 p-3 rounded-xl bg-gray-800/60 border border-gray-700 space-y-2">
    <div class="text-xs text-gray-400 flex items-center gap-2"><i class="fa-solid fa-shield-halved"></i> Доступ к панели через 443 (panel-over-443)</div>
    <div class="text-[10px] text-gray-500">Секретный путь на 443 → локальная панель 3x-ui (минует фильтруемый прямой панель-порт RU→US/FI). Сперва Dry-run. Флаг PANEL_PROXY_ENABLED включать только после живого прогона на нужных нодах. Авто-откат при провале nginx -t.</div>
    <button onclick="runSetPanelProxy(${id},false)" class="bg-indigo-600 hover:bg-indigo-500 w-full text-left px-4 py-2.5 rounded-xl flex items-center gap-3"><i class="fa-solid fa-shield-halved w-4 text-center"></i><span>Назначить proxy панели (443)</span></button>
    <button onclick="runSetPanelProxy(${id},true)" class="bg-gray-700 hover:bg-gray-600 w-full text-left px-4 py-2.5 rounded-xl flex items-center gap-3"><i class="fa-solid fa-xmark w-4 text-center"></i><span>Снять proxy панели (откат)</span></button>
  </div>`;
  // Шаблоны подключений: создать на ноде инбаунды из ВКЛючённых шаблонов через 3x-ui API
  // (идемпотентно по маркеру @tpl/порту). + unhide: показать скрытые инбаунды (баг «id 1»).
  acts+=`<div class="mt-1 p-3 rounded-xl bg-gray-800/60 border border-gray-700 space-y-2">
    <div class="text-xs text-gray-400 flex items-center gap-2"><i class="fa-solid fa-layer-group"></i> Шаблоны подключений (3x-ui API)</div>
    <div class="text-[10px] text-gray-500">Создаёт на этой ноде инбаунды из ВКЛючённых шаблонов (вкладка «Шаблоны подключений») через API 3x-ui. Идемпотентно: пропускает уже применённые (маркер @tpl) и занятые порты. Сперва Dry-run. Путь — panel-API (не SSH).</div>
    <button onclick="runApplyTemplates(${id},true)" class="bg-sky-700 hover:bg-sky-600 w-full text-left px-4 py-2.5 rounded-xl flex items-center gap-3"><i class="fa-solid fa-list-check w-4 text-center"></i><span>Применить шаблоны (dry-run)</span></button>
    <button onclick="runApplyTemplates(${id},false)" class="bg-emerald-600 hover:bg-emerald-500 w-full text-left px-4 py-2.5 rounded-xl flex items-center gap-3"><i class="fa-solid fa-layer-group w-4 text-center"></i><span>Применить шаблоны (живьём)</span></button>
    <button onclick="runUnhideInbounds(${id})" class="bg-gray-700 hover:bg-gray-600 w-full text-left px-4 py-2.5 rounded-xl flex items-center gap-3"><i class="fa-solid fa-eye w-4 text-center"></i><span>Показать скрытые инбаунды (unhide, SSH)</span></button>
  </div>`;
  // (Блок «Фронт» убран из карточки по просьбе владельца — фича не доработана; бэкенд-
  // эндпоинты attach-front/detach-front и колонки front_* оставлены дормантом до решения
  // о полном удалении. Вернуть UI — git history этого файла.)
  // «Бек» (egress через IPIP): бек — ПОЛЯ на карточке exit (host/SSH-порт), НЕ отдельный
  // сервер. Трафик клиентов в интернет выходит через IP бека (SNAT); VPN-вход/управление —
  // на IP ноды. Оба конца поднимаются по SSH (мастер SSH-ит на бек тем же backend-ключом).
  const _backNow = (s.bek_host||'').trim()
    ? 'привязан: <b class="text-emerald-400">бек '+esc(s.bek_name||s.bek_host)+(s.bek_ssh_port?(':'+s.bek_ssh_port):'')+'</b>'
    : '<span class="text-gray-500">не привязан (egress прямой)</span>';
  acts+=`<div class="mt-1 p-3 rounded-xl bg-gray-800/60 border border-gray-700 space-y-1">
    <div class="text-xs text-gray-400 flex items-center gap-2"><i class="fa-solid fa-network-wired"></i> Стабилизация сети ноды («шумные соседи»)</div>
    <div class="text-[10px] text-gray-500">Пин MAC шлюза permanent + лимиты neigh (v4+v6) + swap-если-нет + ufw-логи off. Идемпотентно, IPv6 не трогаем. Для проверки на ОДНОЙ ноде перед «Стабилизировать сеть» на всех. Требует свежий node-agent.</div>
    <div class="flex gap-1 flex-wrap">
      <button onclick="stabilizeNetNode(${id},true)" class="text-xs bg-sky-700/40 text-sky-200 hover:bg-sky-700/60 px-2 py-1 rounded"><i class="fa-solid fa-list-check mr-1"></i>Сеть ноды (план)</button>
      <button onclick="stabilizeNetNode(${id},false)" class="text-xs bg-lime-600/30 text-lime-200 hover:bg-lime-600/50 px-2 py-1 rounded"><i class="fa-solid fa-network-wired mr-1"></i>Сеть ноды (живьём)</button>
    </div>
  </div>`;
  acts+=`<div class="mt-1 p-3 rounded-xl bg-gray-800/60 border border-gray-700 space-y-2">
    <div class="text-xs text-gray-400 flex items-center gap-2"><i class="fa-solid fa-right-to-bracket"></i> Бек — интернет-выход (egress) через IPIP</div>
    <div class="text-[10px] text-gray-500">Бек — <b>поля этой карточки</b> (host+SSH-порт), не отдельный сервер. Трафик клиентов в интернет выйдет через IP бека (SNAT); VPN-вход и управление ноды — на её IP. Туннель на ОБОИХ концах по SSH (бек: MASQUERADE+ufw-lockdown; exit: connmark+policy-route). Бек поднимается скриптом ноды («Это БЕК?») и прикрепляется сам, либо вручную ниже. Сперва «План». Флаг EGRESS_BACK_ENABLED включать после живого прогона. Сейчас: ${_backNow}</div>
    <input id="bek-host" type="text" value="${esc(s.bek_host||'')}" placeholder="IP (host) бека" class="w-full bg-gray-900 border border-gray-700 rounded-lg px-3 py-2 text-sm">
    <input id="bek-name" type="text" value="${esc(s.bek_name||'')}" placeholder="Имя бека (техническое, напр. bek-fin-1)" class="w-full bg-gray-900 border border-gray-700 rounded-lg px-3 py-2 text-sm">
    <input id="bek-ssh-port" type="number" min="1" max="65535" value="${s.bek_ssh_port!=null?s.bek_ssh_port:''}" placeholder="SSH-порт бека (деф. 22)" class="w-full bg-gray-900 border border-gray-700 rounded-lg px-3 py-2 text-sm">
    <button onclick="runEgressBack(${id},true)" class="bg-sky-700 hover:bg-sky-600 w-full text-left px-4 py-2.5 rounded-xl flex items-center gap-3"><i class="fa-solid fa-list-check w-4 text-center"></i><span>План (dry-run)</span></button>
    <button onclick="runEgressBack(${id},false)" class="bg-emerald-600 hover:bg-emerald-500 w-full text-left px-4 py-2.5 rounded-xl flex items-center gap-3"><i class="fa-solid fa-right-to-bracket w-4 text-center"></i><span>Привязать/Перепривязать бек (живьём)</span></button>
    <button onclick="runDetachBack(${id})" class="bg-gray-700 hover:bg-gray-600 w-full text-left px-4 py-2.5 rounded-xl flex items-center gap-3"><i class="fa-solid fa-xmark w-4 text-center"></i><span>Отвязать бек</span></button>
    <div class="mt-2 pt-2 border-t border-gray-700/50 space-y-1">
      <div class="text-[10px] text-gray-500">Обслуживание бека <b>через exit</b> (мастер до бека не достаёт). Если назначенный exit недоступен — впиши id ДРУГОГО exit-релея (egress-ключ универсален, любой exit рулит любым беком):</div>
      <input id="bek-relay-${id}" type="number" min="1" placeholder="релейный exit id (пусто = этот, #${id})" class="w-full bg-gray-900 border border-gray-700 rounded px-2 py-1 text-xs">
      <div class="flex gap-1 flex-wrap">
        <button onclick="updateAgentBek(${id})" class="text-xs bg-amber-600/30 text-amber-200 hover:bg-amber-600/50 px-2 py-1 rounded"><i class="fa-solid fa-cloud-arrow-down mr-1"></i>Обновить агент бека</button>
        <button onclick="stabilizeNetBek(${id},true)" class="text-xs bg-sky-700/40 text-sky-200 hover:bg-sky-700/60 px-2 py-1 rounded">Сеть бека (план)</button>
        <button onclick="stabilizeNetBek(${id},false)" class="text-xs bg-emerald-700/40 text-emerald-200 hover:bg-emerald-700/60 px-2 py-1 rounded">Сеть бека (живьём)</button>
      </div>
    </div>
  </div>`;
  // Multi-IP finalize С МАСТЕРА: ВХОД (nginx bind-IP) + ВЫХОД (egress src). Авто-детект
  // IP ноды (list-ips) → выбор что на вход/выход. Dry-run по чекбоксу модалки. nginx -t /
  // ipify + авто-откат живут на ноде. Нужен NODE_SSH_ENABLED.
  acts+=`<div class="mt-1 p-3 rounded-xl bg-gray-800/60 border border-gray-700 space-y-2">
    <div class="text-xs text-gray-400 flex items-center gap-2"><i class="fa-solid fa-network-wired"></i> Multi-IP: вход/выход (finalize с мастера)</div>
    <div class="text-[10px] text-gray-500">ВХОД = nginx listen &lt;IP&gt;:443 (освобождает IP под REALITY/Hysteria). ВЫХОД = src у default-route (единый egress). Сперва «Показать IP ноды», затем выбери. Dry-run — по чекбоксу ниже. nginx -t / ipify + авто-откат на ноде.</div>
    <button onclick="runListNodeIps(${id})" class="bg-sky-700 hover:bg-sky-600 w-full text-left px-4 py-2.5 rounded-xl flex items-center gap-3"><i class="fa-solid fa-magnifying-glass w-4 text-center"></i><span>Показать IP ноды (авто-детект)</span></button>
    <div id="mip-pick" class="hidden space-y-2">
      <label class="block text-[11px] text-gray-400">Вход (nginx — свободный IP):
        <select id="mip-ingress" class="w-full mt-1 bg-gray-900 border border-gray-700 rounded-lg px-3 py-2 text-sm"></select></label>
      <button onclick="runSetNodeIp(${id},'ingress')" class="bg-indigo-600 hover:bg-indigo-500 w-full text-left px-4 py-2 rounded-xl flex items-center gap-3"><i class="fa-solid fa-right-to-bracket w-4 text-center"></i><span>Применить ВХОД</span></button>
      <label class="block text-[11px] text-gray-400">Выход (egress src — любой IP):
        <select id="mip-egress" class="w-full mt-1 bg-gray-900 border border-gray-700 rounded-lg px-3 py-2 text-sm"></select></label>
      <button onclick="runSetNodeIp(${id},'egress')" class="bg-emerald-700 hover:bg-emerald-600 w-full text-left px-4 py-2 rounded-xl flex items-center gap-3"><i class="fa-solid fa-right-from-bracket w-4 text-center"></i><span>Применить ВЫХОД</span></button>
    </div>
  </div>`;
  // Phase 3: мягкий сброс кэша подписок устройств ЭТОЙ ноды (после правки ноды/инбаунда) —
  // serve-stale, пересоберутся постепенно и пойдут к ноде за свежим конфигом.
  acts+=`<button onclick="runFlushNodeCache(${id})" class="mt-1 bg-rose-700 hover:bg-rose-600 w-full text-left px-4 py-2.5 rounded-xl flex items-center gap-3"><i class="fa-solid fa-broom w-4 text-center"></i><span>Сбросить кэш подписок ноды (serve-stale)</span></button>`;
  acts+=provBtn(id,'status','fa-circle-info','Статус ноды (read-only)',false);
  document.getElementById('provision-actions').innerHTML=acts;
  if(s.is_origin) _loadSyncTemplates();
  showModal('provision-modal');
}
// Фаза 2: наполнить селект шаблонов из cdn_templates.json (только записи с node_stream —
// у остальных синкать нечего). Читаем через тот же Файлы-API, что редактор.
async function _loadSyncTemplates(){
  const sel=document.getElementById('sync-tpl-select'); if(!sel) return;
  try{
    const j=await(await fetch('/admin/api/config/file?name='+encodeURIComponent('cdn_templates.json'))).json();
    let obj={}; try{obj=JSON.parse(j.content||'{}')||{};}catch(_){obj={};}
    const names=Object.keys(obj).filter(n=>obj[n]&&typeof obj[n]==='object'&&obj[n].node_stream&&typeof obj[n].node_stream==='object');
    sel.innerHTML=names.length
      ? names.map(n=>`<option value="${esc(n)}">${esc(n)}</option>`).join('')
      : '<option value="">(нет шаблонов с node_stream)</option>';
  }catch(e){sel.innerHTML='<option value="">(ошибка загрузки шаблонов)</option>';}
}
// Наполнить селект шаблонов CDN-фронта (cf-template) из cdn_templates.json — записи с
// client_stream (его фронт отдаёт клиенту вербатим). Сохраняем текущее значение.
async function _loadCdnFrontTemplates(){
  const sel=document.getElementById('cf-template'); if(!sel) return;
  const cur=sel.value||'';
  try{
    const j=await(await fetch('/admin/api/config/file?name='+encodeURIComponent('cdn_templates.json'))).json();
    let obj={}; try{obj=JSON.parse(j.content||'{}')||{};}catch(_){obj={};}
    const names=Object.keys(obj).filter(n=>obj[n]&&typeof obj[n]==='object'&&obj[n].client_stream&&typeof obj[n].client_stream==='object');
    let opts='<option value="">— без шаблона (params/дефолты) —</option>'+names.map(n=>`<option value="${esc(n)}">${esc(n)}</option>`).join('');
    if(cur && !names.includes(cur)) opts+=`<option value="${esc(cur)}">${esc(cur)} (нет в файле)</option>`;
    sel.innerHTML=opts; sel.value=cur;
  }catch(e){ /* оставляем селект как есть */ }
}
async function runSyncInbounds(id){
  const sel=document.getElementById('sync-tpl-select');
  const tpl=sel?sel.value:'';
  const dry=document.getElementById('provision-dryrun').checked;
  const res=document.getElementById('provision-result');
  res.classList.remove('hidden');
  if(!tpl){res.innerText='❌ Выберите шаблон (нужен шаблон с node_stream в cdn_templates.json).';return;}
  if(!dry && !await uiConfirm('Перезаписать stream_settings ВСЕХ from-cdn инбаундов ноды по шаблону «'+tpl+'»?\nПуть (path) каждого инбаунда сохраняется. x-ui будет перезапущен (короткое моргание каналов).\nРаботает только при NODE_SSH_ENABLED=true.')) return;
  res.innerText='⏳ синхронизация'+(dry?' (dry-run)':'')+'…';
  try{
    const j=await(await fetch(`/admin/api/origin/${id}/sync-inbounds`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({template:tpl,dry_run:dry})})).json();
    let head=(j.status==='ok'?'✅ ':'❌ ')+(j.msg||'');
    if(j.flag_enabled===false && !dry) head+='\n⚠ NODE_SSH_ENABLED=false — живые операции отключены (доступен только Dry-run).';
    res.innerText=head+'\n\n'+JSON.stringify(j.result!=null?j.result:j,null,2);
  }catch(e){res.innerText='❌ Ошибка запроса: '+e;}
}
async function runSetSubProxy(id,remove){
  const dry=document.getElementById('provision-dryrun').checked;
  const res=document.getElementById('provision-result');
  res.classList.remove('hidden');
  const label=remove?'снять путь подписки (откат)':'назначить путь подписки';
  if(!dry && !await uiConfirm('На реальной origin-ноде '+label+'?\nПишется отдельная nginx-location + include в appaz, затем nginx -t и reload (при провале — авто-откат).\nРаботает только при NODE_SSH_ENABLED=true.')) return;
  res.innerText='⏳ '+label+(dry?' (dry-run)':'')+'…';
  try{
    const j=await(await fetch(`/admin/api/origin/${id}/set-sub-proxy`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({dry_run:dry,remove:!!remove})})).json();
    let head=(j.status==='ok'?'✅ ':'❌ ')+(j.msg||'');
    if(j.flag_enabled===false && !dry) head+='\n⚠ NODE_SSH_ENABLED=false — живые операции отключены (доступен только Dry-run).';
    res.innerText=head+'\n\n'+JSON.stringify(j.result!=null?j.result:j,null,2);
  }catch(e){res.innerText='❌ Ошибка запроса: '+e;}
}
async function runSetPanelProxy(id,remove){
  const dry=document.getElementById('provision-dryrun').checked;
  const res=document.getElementById('provision-result');
  res.classList.remove('hidden');
  const label=remove?'снять proxy панели (откат)':'назначить proxy панели (443)';
  if(!dry && !await uiConfirm('На реальной ноде '+label+'?\nПишется отдельная nginx-location /&lt;секрет&gt;/ на 443 → локальная панель 3x-ui + include в appaz, затем nginx -t и reload (при провале — авто-откат).\nРаботает только при NODE_SSH_ENABLED=true.')) return;
  res.innerText='⏳ '+label+(dry?' (dry-run)':'')+'…';
  try{
    const j=await(await fetch(`/admin/api/server/${id}/set-panel-proxy`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({dry_run:dry,remove:!!remove})})).json();
    let head=(j.status==='ok'?'✅ ':'❌ ')+(j.msg||'');
    if(j.flag_enabled===false && !dry) head+='\n⚠ NODE_SSH_ENABLED=false — живые операции отключены (доступен только Dry-run).';
    if(j.panel_proxy_enabled===false && !dry && j.status==='ok') head+='\n⚠ PANEL_PROXY_ENABLED=false — путь на ноде создан, но бэкенд пойдёт им к панели только после включения флага.';
    res.innerText=head+'\n\n'+JSON.stringify(j.result!=null?j.result:j,null,2);
  }catch(e){res.innerText='❌ Ошибка запроса: '+e;}
}
// Шаблоны подключений: применить ВКЛючённые на эту ноду через 3x-ui API (dry-run/живьём).
async function runApplyTemplates(id,dry){
  const res=document.getElementById('provision-result');
  res.classList.remove('hidden');
  if(!dry && !await uiConfirm('Создать на ноде инбаунды из включённых шаблонов (живьём)?\nИдемпотентно: уже применённые (маркер @tpl) и занятые порты пропускаются.')) return;
  res.innerText='⏳ применяю шаблоны'+(dry?' (dry-run)':'')+'…';
  try{
    const j=await(await fetch(`/admin/api/server/${id}/apply-templates`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({dry_run:dry})})).json();
    res.innerText=(j.status==='ok'?'✅ ':'❌ ')+(j.msg||'')+'\n\n'+JSON.stringify(j.result!=null?j.result:j,null,2);
  }catch(e){res.innerText='❌ Ошибка запроса: '+e;}
}
// Показать скрытые инбаунды (баг «id 1 занят, а в панели пусто»): user_id→админ, НЕ удаляет.
async function runUnhideInbounds(id){
  const res=document.getElementById('provision-result');
  res.classList.remove('hidden');
  if(!await uiConfirm('Сделать все инбаунды ноды видимыми в панели?\nВыставит им user_id как у большинства (= админ-токен). Ничего не удаляет. Нужен NODE_SSH_ENABLED=true.')) return;
  res.innerText='⏳ правлю видимость инбаундов…';
  try{
    const j=await(await fetch(`/admin/api/server/${id}/unhide-inbounds`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({})})).json();
    let head=(j.status==='ok'?'✅ ':'❌ ')+(j.msg||'');
    if(j.flag_enabled===false) head+='\n⚠ NODE_SSH_ENABLED=false — живые операции отключены.';
    res.innerText=head+'\n\n'+JSON.stringify(j.result!=null?j.result:j,null,2);
  }catch(e){res.innerText='❌ Ошибка запроса: '+e;}
}
// (runAttachFront/runDetachFront убраны вместе с UI-блоком «Фронт» — см. выше.)
// «Бек» (egress через IPIP): привязать/перепривязать бек по host+SSH-порт (поля карточки).
// Пусто host → перепривязка по сохранённым полям. dry=true → только план.
async function runEgressBack(id,dry){
  const host=(document.getElementById('bek-host').value||'').trim();
  const port=(document.getElementById('bek-ssh-port').value||'').trim();
  const bname=(document.getElementById('bek-name')?.value||'').trim();
  const res=document.getElementById('provision-result');
  res.classList.remove('hidden');
  if(!dry && !await uiConfirm('ПРИВЯЗАТЬ бек '+(host||'(сохранённый)')+' живьём?\nИнтернет-трафик клиентов этой ноды пойдёт через IP бека (IPIP+SNAT). Поднимется туннель на обоих концах по SSH. Оба сервера должны быть в одной стойке. Сперва прогони «План».')) return;
  res.innerText=(dry?'⏳ строю план…':'⏳ привязываю бек…');
  try{
    const j=await(await fetch(`/admin/api/server/${id}/egress-back`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({bek_host:host,bek_ssh_port:port,bek_name:bname,dry_run:dry})})).json();
    res.innerText=(j.status==='ok'?'✅ ':'❌ ')+(j.msg||'')+'\n\n'+JSON.stringify(j,null,2);
    if(j.status==='ok'&&!dry) loadServers();
  }catch(e){res.innerText='❌ Ошибка запроса: '+e;}
}
async function runDetachBack(id){
  const res=document.getElementById('provision-result');
  res.classList.remove('hidden');
  if(!await uiConfirm('ОТВЯЗАТЬ бек?\nEgress вернётся прямым (через IP этой ноды). Туннель снимется на обоих концах. Делай когда уверен, что прямой egress ноды в порядке.')) return;
  res.innerText='⏳ отвязываю бек…';
  try{
    const j=await(await fetch(`/admin/api/server/${id}/egress-back`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({remove:true,dry_run:false})})).json();
    res.innerText=(j.status==='ok'?'✅ ':'❌ ')+(j.msg||'')+'\n\n'+JSON.stringify(j,null,2);
    if(j.status==='ok') loadServers();
  }catch(e){res.innerText='❌ Ошибка запроса: '+e;}
}
// Multi-IP finalize с мастера: авто-детект IP ноды (list-ips) → заполнить селекты вход/выход.
async function runListNodeIps(id){
  const res=document.getElementById('provision-result');
  res.classList.remove('hidden'); res.innerText='⏳ запрашиваю IP ноды…';
  try{
    const j=await(await fetch(`/admin/api/server/${id}/list-ips`)).json();
    if(j.status!=='ok'||!j.result||!j.result.ok){res.innerText='❌ '+(j.msg||'не удалось получить IP ноды');return;}
    const r=j.result, free=(r.free||[]), all=(r.ips||[]);
    const ins=document.getElementById('mip-ingress'), eg=document.getElementById('mip-egress');
    ins.innerHTML=free.length
      ? free.map(x=>`<option value="${esc(x)}"${x===r.nginx_ip?' selected':''}>${esc(x)}${x===r.nginx_ip?' (сейчас вход)':''}</option>`).join('')
      : '<option value="">(нет свободных IP — освободи инбаунд в 3x-ui)</option>';
    eg.innerHTML=all.length
      ? all.map(x=>`<option value="${esc(x)}"${x===r.egress?' selected':''}>${esc(x)}${x===r.egress?' (сейчас выход)':''}</option>`).join('')
      : '<option value="">(нет IPv4)</option>';
    document.getElementById('mip-pick').classList.remove('hidden');
    res.innerText='✅ IP ноды:\n  все: '+(all.join(', ')||'—')+'\n  заняты инбаундами: '+((r.taken||[]).join(', ')||'—')+'\n  свободны (под вход): '+(free.join(', ')||'—')+'\n  сейчас вход (nginx): '+(r.nginx_ip||'wildcard 0.0.0.0')+'\n  сейчас выход (egress): '+(r.egress||'ядро выбирает primary');
  }catch(e){res.innerText='❌ Ошибка запроса: '+e;}
}
async function runSetNodeIp(id,side){
  const sel=document.getElementById(side==='ingress'?'mip-ingress':'mip-egress');
  const ip=sel?sel.value:''; const dry=document.getElementById('provision-dryrun').checked;
  const res=document.getElementById('provision-result'); res.classList.remove('hidden');
  if(!ip){res.innerText='❌ Выбери IP (сначала «Показать IP ноды»).';return;}
  const label=side==='ingress'?('ВХОД (nginx) → '+ip):('ВЫХОД (egress) → '+ip);
  if(!dry && !await uiConfirm('На РЕАЛЬНОЙ ноде применить '+label+'?\n'+(side==='ingress'
      ?'nginx перепривяжется к '+ip+':443 и перезапустится (короткое моргание каналов). '
      :'Весь исходящий трафик ноды пойдёт с '+ip+'. ')
      +'nginx -t / ipify + авто-откат живут на ноде. Нужен NODE_SSH_ENABLED.')) return;
  res.innerText='⏳ '+label+(dry?' (dry-run)':'')+'…';
  try{
    const j=await(await fetch(`/admin/api/server/${id}/set-${side}-ip`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({ip:ip,dry_run:dry})})).json();
    let head=(j.status==='ok'?'✅ ':'❌ ')+(j.msg||'');
    if(j.flag_enabled===false && !dry) head+='\n⚠ NODE_SSH_ENABLED=false — живые операции отключены (доступен только dry-run).';
    res.innerText=head+'\n\n'+JSON.stringify(j.result!=null?j.result:j,null,2);
  }catch(e){res.innerText='❌ Ошибка запроса: '+e;}
}
// Phase 3: мягкий сброс кэша подписок устройств этой ноды (serve-stale, постепенно).
async function runFlushNodeCache(id){
  const res=document.getElementById('provision-result');
  res.classList.remove('hidden');
  if(!await uiConfirm('Сбросить кэш подписок устройств этой ноды?\nЗаписи помечаются несвежими (тело остаётся как last-good) — устройства пересоберут конфиг постепенно на следующем /sub (serve-stale). Без outage.')) return;
  res.innerText='⏳ сброс кэша ноды…';
  try{
    const j=await(await fetch(`/admin/api/server/${id}/flush-cache`,{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'})).json();
    res.innerText=(j.status==='ok'?'✅ ':'❌ ')+(j.msg||'')+'\n\n'+JSON.stringify(j,null,2);
  }catch(e){res.innerText='❌ Ошибка запроса: '+e;}
}
// Phase 3: глобальный мягкий сброс ВСЕГО кэша подписок (кнопка на вкладке Серверы).
async function flushAllSubCache(){
  if(!await uiConfirm('Сбросить ВЕСЬ кэш подписок?\nВсе записи помечаются несвежими (тело остаётся как last-good) — устройства пересоберут конфиг ПОСТЕПЕННО на следующем /sub (serve-stale), без outage и без всплеска нагрузки.')) return;
  try{
    const j=await(await fetch('/admin/api/sub-cache/flush-all',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'})).json();
    alert((j.status==='ok'?'✅ ':'❌ ')+(j.msg||'Готово'));
  }catch(e){ alert('Ошибка сети: '+e.message); }
}
// POST к массовому panel-proxy с УСТОЙЧИВЫМ разбором: прокси при зависших нодах может
// отдать HTML-504 (не JSON) — не роняем «Unexpected token '<'», а показываем понятное.
async function _postPanelProxyAll(dryRun,remove){
  const resp=await fetch('/admin/api/servers/set-panel-proxy-all',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({dry_run:dryRun,remove:!!remove})});
  const txt=await resp.text();
  let j;
  try{ j=JSON.parse(txt); }
  catch(_){
    throw new Error((resp.status===504||resp.status===502||/timeout|gateway/i.test(txt))
      ? `сервер не ответил вовремя (${resp.status}) — вероятно часть нод висит дольше таймаута. Повтори позже; недоступные ноды (FR/LV и т.п.) чини отдельно.`
      : `неожиданный ответ (${resp.status}), не JSON — см. консоль.`);
  }
  if(!resp.ok) throw new Error(j.msg||('HTTP '+resp.status));
  return j;
}
// panel-over-443 на ВСЕХ нодах разом (обёртка над per-node). Всегда сперва dry-run →
// показать план по каждой ноде → подтвердить → живой прогон. Детали в консоли.
async function runSetPanelProxyAll(remove){
  const label=remove?'СНЯТЬ proxy панели 443 (откат)':'назначить proxy панели 443';
  const fmt=(j)=>`Нод: ${j.total}, OK: ${j.ok_count}, Ошибок: ${j.fail_count}\n`+
    (j.results||[]).map(r=>`${r.ok?'✅':'❌'} #${r.server_id} ${r.name}: ${r.msg}`).join('\n');
  let plan;
  try{ plan=await _postPanelProxyAll(true,remove); }
  catch(e){ alert('❌ '+e.message); return; }
  console.log('[panel-proxy-all dry-run]',plan);
  if(plan.status!=='ok'){ alert('❌ '+(plan.msg||'ошибка dry-run')); return; }
  if(plan.flag_enabled===false){
    alert('DRY-RUN ('+label+'):\n\n'+fmt(plan)+'\n\n⚠ NODE_SSH_ENABLED=false — живые операции отключены (доступен только dry-run).');
    return;
  }
  if(!await uiConfirm('DRY-RUN ('+label+'):\n\n'+fmt(plan)+'\n\nПрименить ЖИВЬЁМ на всех нодах? (каждая получает свой секретный путь; идемпотентно)')) return;
  let live;
  try{ live=await _postPanelProxyAll(false,remove); }
  catch(e){ alert('❌ живой прогон: '+e.message); return; }
  console.log('[panel-proxy-all live]',live);
  let tail='';
  if(!remove && live.panel_proxy_enabled===false && live.ok_count>0)
    tail='\n\n⚠ PANEL_PROXY_ENABLED=false — пути на нодах созданы, но бэкенд пойдёт ими к панели ТОЛЬКО после включения флага (business_settings). Включай после curl-проверки на всех нодах.';
  alert('ЖИВОЙ прогон ('+label+'):\n\n'+fmt(live)+tail);
}
async function runCleanExits(id){
  const dry=document.getElementById('provision-dryrun').checked;
  const relinkEl=document.getElementById('clean-relink');
  const relink=relinkEl?relinkEl.checked:true;
  const res=document.getElementById('provision-result');
  res.classList.remove('hidden');
  if(!dry && !await uiConfirm('Убрать с origin недействительные связи с exit-нодами'
      +(relink?' и пере-связать активные':'')+'?\nУдаляются from-cdn инбаунды + to-exit outbound/routing для exit-нод, которых нет в БД / выключены'+(relink?' / сменивших домен (их пере-создадим)':'')+'.\nx-ui будет перезапущен (короткое моргание каналов). Работает только при NODE_SSH_ENABLED=true.')) return;
  res.innerText='⏳ чистка связей'+(dry?' (dry-run)':'')+'…';
  try{
    const j=await(await fetch(`/admin/api/origin/${id}/clean-exits`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({dry_run:dry,relink:relink})})).json();
    let head=(j.status==='ok'?'✅ ':'❌ ')+(j.msg||'');
    if(j.flag_enabled===false && !dry) head+='\n⚠ NODE_SSH_ENABLED=false — живые операции отключены (доступен только Dry-run).';
    res.innerText=head+'\n\n'+JSON.stringify(j.result!=null?j.result:j,null,2);
  }catch(e){res.innerText='❌ Ошибка запроса: '+e;}
}
// Принудительная пере-связка (когда авто-детект не сработал: старый node-agent origin не
// отдаёт to_exit_addrs → «Убрать недействительные связи» даёт repoint:[]). Выбор:
// пустой ввод = ВСЕ активные размеченные exit'ы, число = ТОЛЬКО этот exit (точечно).
// Уважает чекбокс Dry-run (превью без записи).
async function forceRepoint(id){
  const dry=document.getElementById('provision-dryrun').checked;
  const ans=await uiPrompt(
    'Пере-связать принудительно.\n\nВведите id EXIT-ноды (напр. 4) — пере-связать ТОЛЬКО её.\n'
    +'Оставьте пустым = пере-связать ВСЕ активные размеченные exit\'ы этого origin.',
    '', {title:'Пере-связать принудительно'});
  if(ans===null) return;                       // отмена
  const exitId=(ans||'').trim();
  const body={dry_run:dry, relink:true};
  let what;
  if(exitId===''){ body.force=true; what='ВСЕ размеченные exit\'ы'; }
  else{
    const n=parseInt(exitId,10);
    if(!(n>0)){ toast('id exit-ноды должен быть положительным числом','err'); return; }
    body.force_exit_id=n; what='exit #'+n;
  }
  if(!dry && !await uiConfirm('Принудительно пере-создать to-exit для '+what+' на этом origin?\n'
      +'x-ui перезапустится (короткое моргание). Работает только при NODE_SSH_ENABLED=true.',
      {danger:true, okText:'Пере-связать'})) return;
  const res=document.getElementById('provision-result');
  res.classList.remove('hidden');
  res.innerText='⏳ принудительная пере-связка ('+what+')'+(dry?' (dry-run)':'')+'…';
  try{
    const j=await(await fetch(`/admin/api/origin/${id}/clean-exits`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json();
    let head=(j.status==='ok'?'✅ ':'❌ ')+(j.msg||'');
    if(j.flag_enabled===false && !dry) head+='\n⚠ NODE_SSH_ENABLED=false — живые операции отключены (доступен только Dry-run).';
    res.innerText=head+'\n\n'+JSON.stringify(j.result!=null?j.result:j,null,2);
  }catch(e){res.innerText='❌ Ошибка запроса: '+e;}
}
async function runProvision(id,verb){
  const dry=document.getElementById('provision-dryrun').checked;
  const res=document.getElementById('provision-result');
  if(!dry && verb!=='status'){
    if(!await uiConfirm('Выполнить «'+verb+'» на реальной ноде? Это изменит её конфигурацию (работает только при NODE_SSH_ENABLED=true).')) return;
  }
  res.classList.remove('hidden'); res.innerText='⏳ '+verb+(dry?' (dry-run)':'')+'…';
  try{
    const j=await(await fetch(`/admin/api/server/${id}/provision/${verb}`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({dry_run:dry})})).json();
    let head=(j.status==='ok'?'✅ ':'❌ ')+(j.msg||'');
    if(j.flag_enabled===false && !dry) head+='\n⚠ NODE_SSH_ENABLED=false — живые операции отключены (доступен только Dry-run).';
    res.innerText=head+'\n\n'+JSON.stringify(j.result!=null?j.result:j,null,2);
  }catch(e){res.innerText='❌ Ошибка запроса: '+e;}
}

/* ---- ПОЛЬЗОВАТЕЛИ ---- */
function applyUsers(){uState.page=1;loadUsers();}
function changePage(d){const np=uState.page+d;if(np<1||np>uState.pages)return;uState.page=np;loadUsers();}
function userQuery(){
  return new URLSearchParams({
    search:document.getElementById('u-search').value.trim(),
    status:document.getElementById('u-status').value,
    sort:document.getElementById('u-sort').value,
    order:uState.order||'desc',
  });
}
function fmtBytes(n){
  n=Number(n)||0;
  if(n<1024)return n+' Б';
  const units=['КБ','МБ','ГБ','ТБ'];
  for(const u of units){n/=1024;if(n<1024)return (n>=100?n.toFixed(0):n.toFixed(1))+' '+u;}
  return n.toFixed(1)+' ТБ';
}
function toggleSortOrder(){
  uState.order=(uState.order==='asc')?'desc':'asc';
  const ic=document.getElementById('u-order-icon');
  if(ic) ic.className='fa-solid '+(uState.order==='asc'?'fa-arrow-up-short-wide':'fa-arrow-down-wide-short');
  applyUsers();
}
async function loadUsers(){
  uState.page_size=parseInt(document.getElementById('u-size').value);
  const qs=userQuery(); qs.set('page',uState.page); qs.set('page_size',uState.page_size);
  const j=await(await fetch('/admin/api/users?'+qs.toString())).json();
  users=j.users||[]; uState.pages=j.pages||1;
  const tb=document.getElementById('users-rows');
  if(!users.length){tb.innerHTML='<tr><td colspan="10" class="text-gray-500 text-center py-8">Ничего не найдено</td></tr>';}
  else tb.innerHTML=users.map(u=>{
    const active=u.device_count>0&&!u.subscription_stopped;
    const dot=u.is_inactive?'bg-orange-500':(u.device_count===0?'bg-gray-600':(active?'bg-green-500':'bg-red-500'));
    const inactiveBadge=u.is_inactive?`<span class="ml-1 inline-block bg-orange-500/20 text-orange-400 text-[10px] px-1.5 py-0.5 rounded font-semibold uppercase" title="Ошибок рассылки: ${u.broadcast_failures||0}"><i class="fa-solid fa-ban mr-0.5"></i>заблок.</span>`:'';
    const exBadge=u.excluded_from_analytics?`<span class="ml-1 inline-block bg-gray-500/20 text-gray-400 text-[10px] px-1.5 py-0.5 rounded font-semibold uppercase" title="Вне статистики (test/family) — не учитывается в аналитике дашборда"><i class="fa-solid fa-chart-line mr-0.5"></i>вне стат.</span>`:'';
    const name=userDisplayName(u);
    const bonusCell=u.balance_bonus>0?`<span class="text-purple-300">${u.balance_bonus.toFixed(2)}</span>`:'<span class="text-gray-600">—</span>';
    const total=(u.device_count||0)+(u.devices_deleted_count||0);
    const devCell=u.devices_deleted_count>0?`${u.device_count} / <span class="text-gray-500" title="Всего за историю (current + удалённые)">${total}</span>`:`${u.device_count}`;
    return `<tr onclick="openUserDetail(${u.user_id})" class="border-t border-gray-700/60 hover:bg-gray-700/30 cursor-pointer">
      <td class="px-4 py-3"><div class="flex items-center gap-2"><span class="w-2 h-2 rounded-full ${dot}"></span>
        <div><div class="font-semibold truncate max-w-[180px]" title="${esc(name)}">${esc(name)}${inactiveBadge}${exBadge}</div><div class="text-xs text-gray-500 font-mono">${u.user_id}${u.phone?' · '+esc(u.phone):''}</div></div></div></td>
      <td class="px-3 py-3 text-right font-bold ${u.balance<=0?'text-red-400':''}">${u.balance.toFixed(2)}</td>
      <td class="px-3 py-3 text-right">${bonusCell}</td>
      <td class="px-3 py-3 text-right text-green-400">${u.topup_total.toFixed(0)}₽</td>
      <td class="px-3 py-3 text-right text-gray-300">${u.topup_count}</td>
      <td class="px-3 py-3 text-right text-gray-300">${u.topup_streak}</td>
      <td class="px-3 py-3 text-center text-gray-300">${devCell}</td>
      <td class="px-3 py-3 text-right text-gray-300 text-xs">${fmtBytes(u.traffic_bytes||0)}</td>
      <td class="px-3 py-3 text-right text-xs text-gray-500">${esc(u.created)}</td>
      <td class="px-3 py-3 text-right"><button onclick="event.stopPropagation();openBalance(${u.user_id})" class="bg-blue-500/20 text-blue-400 hover:bg-blue-500/30 px-3 py-1.5 rounded-lg text-xs font-semibold"><i class="fa-solid fa-wallet mr-1"></i> Баланс</button></td></tr>`;
  }).join('');
  document.getElementById('users-total').innerText='Всего: '+(j.total||0);
  document.getElementById('users-page').innerText='Стр. '+uState.page+' / '+uState.pages;
}
function exportUsers(){window.open('/admin/api/users/export?'+userQuery().toString(),'_blank');}

/* ---- СОБЫТИЯ ---- */
function _toLocalDtInput(d){
  // YYYY-MM-DDTHH:mm для input[type=datetime-local], учитывая локальный TZ
  const pad=n=>String(n).padStart(2,'0');
  return d.getFullYear()+'-'+pad(d.getMonth()+1)+'-'+pad(d.getDate())+'T'+pad(d.getHours())+':'+pad(d.getMinutes());
}
function applyEventsPeriod(){
  const p=document.getElementById('ev-period').value;
  if(p==='custom') return;
  const now=new Date();
  const from=new Date(now);
  if(p==='day') from.setDate(now.getDate()-1);
  else if(p==='week') from.setDate(now.getDate()-7);
  else if(p==='month') from.setMonth(now.getMonth()-1);
  else if(p==='year') from.setFullYear(now.getFullYear()-1);
  document.getElementById('ev-from').value=_toLocalDtInput(from);
  document.getElementById('ev-to').value=_toLocalDtInput(now);
}
function _eventLabel(e){
  return {topup:'💰 Пополнение', refund:'↩️ Возврат',
          registration:'🆕 Регистрация', device_add:'📱 + Устройство',
          device_del:'🗑 − Устройство'}[e]||e;
}
async function loadEvents(){
  if(!document.getElementById('ev-from').value) applyEventsPeriod();
  const fromI=document.getElementById('ev-from').value;
  const toI=document.getElementById('ev-to').value;
  const types=Array.from(document.querySelectorAll('.ev-type:checked')).map(c=>c.value).join(',');
  const user=document.getElementById('ev-user').value.trim();
  const qs=new URLSearchParams();
  if(fromI) qs.set('since', new Date(fromI).toISOString().slice(0,19));
  if(toI) qs.set('until', new Date(toI).toISOString().slice(0,19));
  if(types) qs.set('types', types);
  if(user) qs.set('user', user);
  const tb=document.getElementById('events-rows');
  tb.innerHTML='<tr><td colspan="6" class="text-gray-500 text-center py-8">Загрузка…</td></tr>';
  const j=await(await fetch('/admin/api/events?'+qs.toString())).json();
  if(j.status!=='ok'){tb.innerHTML='<tr><td colspan="6" class="text-red-400 text-center py-8">'+esc(j.msg||'Ошибка')+'</td></tr>';return;}
  document.getElementById('ev-total').innerText='Найдено: '+(j.total||0);
  if(!(j.items||[]).length){tb.innerHTML='<tr><td colspan="6" class="text-gray-500 text-center py-8">Ничего не найдено</td></tr>';return;}
  tb.innerHTML=j.items.map(it=>{
    const amount=it.amount_num!==null && it.amount_num!==undefined
      ? `<span class="${it.amount_num>=0?'text-green-400':'text-red-400'} font-mono">${it.amount_num.toFixed(2)}₽</span>`
      : (it.amount?esc(it.amount):'—');
    const uid=it.user_id?`<button onclick="openUserDetail(${it.user_id})" class="text-blue-400 hover:underline">${esc(it.display_name||('#'+it.user_id))}</button>`:'—';
    return `<tr class="border-t border-gray-700/60">
      <td class="px-4 py-2 text-xs text-gray-400 whitespace-nowrap">${esc(it.ts)}</td>
      <td class="px-3 py-2 text-xs">${_eventLabel(it.event)}</td>
      <td class="px-3 py-2 text-sm">${uid}</td>
      <td class="px-3 py-2 text-sm">${esc(it.title||'')}</td>
      <td class="px-3 py-2 text-sm text-right">${amount}</td>
      <td class="px-3 py-2 text-xs text-gray-400">${esc(it.description||'')}</td>
    </tr>`;
  }).join('');
}
async function refreshUserStats(btn){
  const orig=btn.innerHTML; btn.disabled=true;
  btn.innerHTML='<i class="fa-solid fa-spinner fa-spin mr-1"></i> Обновляю...';
  try{
    const j=await(await fetch('/admin/api/users/refresh_stats',{method:'POST'})).json();
    if(j.status==='ok'){ btn.innerHTML='<i class="fa-solid fa-check mr-1"></i> '+j.elapsed_s+'с'; loadUsers(); }
    else { btn.innerHTML='<i class="fa-solid fa-xmark mr-1"></i> Ошибка'; alert(j.msg||'Ошибка'); }
  }catch(e){ btn.innerHTML='<i class="fa-solid fa-xmark mr-1"></i> Ошибка'; alert(e.message); }
  setTimeout(()=>{btn.innerHTML=orig;btn.disabled=false;},2500);
}
function openBalance(uid){const u=users.find(x=>x.user_id===uid);if(!u)return;
  document.getElementById('bal-uid').value=uid;
  document.getElementById('bal-user').innerText=(u.username?'@'+u.username+' · ':'')+'ID '+uid+' · сейчас '+u.balance.toFixed(2)+'₽ ('+u.balance_main.toFixed(2)+' + '+u.balance_bonus.toFixed(2)+' бонус)';
  document.getElementById('bal-main').value=u.balance_main.toFixed(2);
  document.getElementById('bal-bonus').value=u.balance_bonus.toFixed(2);
  document.getElementById('bal-title').value='';
  document.getElementById('bal-comment').value='';
  document.getElementById('bal-kind').value='action';
  loadRefundablePayments(uid);
  showModal('balance-modal');}
// Список платежей юзера, доступных к возврату (Platega возвращает транзакции целиком).
async function loadRefundablePayments(uid){
  const sel=document.getElementById('refund-payment');
  if(!sel)return;
  sel.innerHTML='<option value="">— загрузка… —</option>';
  try{
    const j=await(await fetch('/admin/api/user/'+uid+'/refundable_payments')).json();
    const ps=(j&&j.payments)||[];
    if(!ps.length){sel.innerHTML='<option value="">нет платежей к возврату</option>';return;}
    sel.innerHTML='<option value="">— выберите платёж —</option>'+ps.map(function(p){
      return '<option value="'+p.id+'">'+p.amount.toFixed(2)+'₽ · '+(p.completed||'')+' · '+String(p.provider_payment_id).slice(0,8)+'</option>';
    }).join('');
  }catch(e){sel.innerHTML='<option value="">ошибка загрузки</option>';}
}
function balQuick(field,a){const c=parseFloat(document.getElementById(field).value)||0;document.getElementById(field).value=(c+a).toFixed(2);}
function balZero(field){document.getElementById(field).value='0.00';}
async function saveBalance(){
  const uid=parseInt(document.getElementById('bal-uid').value);
  const main=parseFloat(document.getElementById('bal-main').value);
  const bonus=parseFloat(document.getElementById('bal-bonus').value);
  if(isNaN(main)||isNaN(bonus)){alert('Введите числа в оба поля');return;}
  const title=(document.getElementById('bal-title').value||'').trim();
  const comment=(document.getElementById('bal-comment').value||'').trim();
  const kind=document.getElementById('bal-kind').value||'action';
  const j=await(await fetch('/admin/api/user/balance',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:uid,balance_main:main,balance_bonus:bonus,title:title,comment:comment,record_kind:kind})})).json();
  if(j.status==='ok'){closeModal();loadUsers();}else alert(j.msg||'Ошибка');}

// REG-045: ручное пополнение через админку — с триггерами рефералки.
async function adminTopup(){
  const uid=parseInt(document.getElementById('bal-uid').value);
  const amount=parseFloat(document.getElementById('topup-amount').value);
  const note=(document.getElementById('topup-note').value||'').trim();
  if(isNaN(amount)||amount<=0){alert('Сумма пополнения должна быть > 0');return;}
  if(!await uiConfirm(`Зачислить ${amount.toFixed(2)}₽ как ПОПОЛНЕНИЕ?\n\n• попадёт в основной баланс\n• учтётся в cumulative для CPA-порога\n• инвайтер (если есть) получит CPA/RevShare при PROMO=false`))return;
  const j=await(await fetch('/admin/api/user/topup',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:uid,amount:amount,note:note})})).json();
  if(j.status==='ok'){
    let msg='Пополнение зачислено';
    if(j.ref_result&&j.ref_result.inviter_id){
      if(j.ref_result.cpa_topup_granted)msg+=`\nИнвайтер ${j.ref_result.inviter_id} получил CPA ${j.ref_result.cpa_topup_amount}₽`;
      if(j.ref_result.revshare_amount>0)msg+=`\nИнвайтер ${j.ref_result.inviter_id} получил RevShare ${j.ref_result.revshare_amount}₽`;
    }
    alert(msg);
    closeModal();loadUsers();
  }else alert(j.msg||'Ошибка');
}

// Возврат средств по конкретному платежу (Platega возвращает транзакции целиком).
// Внешнюю выплату делаешь вручную в Platega; тут списываем сумму платежа с ЛК
// (может уйти в минус), снимаем реф-начисление партнёра этого платежа, шлём пуш.
async function adminRefund(){
  const uid=parseInt(document.getElementById('bal-uid').value);
  const sel=document.getElementById('refund-payment');
  const paymentId=sel&&sel.value?parseInt(sel.value):0;
  const comment=(document.getElementById('refund-comment').value||'').trim();
  if(!paymentId){alert('Выберите платёж для возврата');return;}
  const label=sel.options[sel.selectedIndex].text;
  if(!await uiConfirm(`Оформить возврат платежа?\n\n${label}\n\nСумма платежа спишется с баланса ЛК (может уйти в минус), реф-начисление партнёра по этому платежу снимется. Юзер увидит операцию в ЛК и получит уведомление.`))return;
  const j=await(await fetch('/admin/api/user/refund',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:uid,payment_id:paymentId,comment:comment})})).json();
  if(j.status==='ok'){
    alert(`Возврат оформлен на ${(j.amount||0).toFixed(2)}₽.`);
    document.getElementById('refund-comment').value='';
    closeModal();loadUsers();
  }else alert(j.msg||'Ошибка');
}

function openCreateUserModal(){
  document.getElementById('cu-login').value='';
  document.getElementById('cu-password').value='';
  document.getElementById('cu-balance-main').value='0';
  document.getElementById('cu-balance-bonus').value='0';
  document.getElementById('cu-result').className='mt-3 text-sm hidden';
  showModal('create-user-modal');
}

function genPassword(){
  const chars='ABCDEFGHJKLMNPQRSTUVWXYZabcdefghjkmnpqrstuvwxyz23456789';
  let p='';for(let i=0;i<12;i++)p+=chars[Math.floor(Math.random()*chars.length)];
  document.getElementById('cu-password').value=p;
}

async function createUserSubmit(){
  const login=(document.getElementById('cu-login').value||'').trim();
  const password=document.getElementById('cu-password').value||'';
  const main=parseFloat(document.getElementById('cu-balance-main').value)||0;
  const bonus=parseFloat(document.getElementById('cu-balance-bonus').value)||0;
  const r=document.getElementById('cu-result');
  r.className='mt-3 text-sm';
  r.innerHTML='<span class="text-gray-400">Создаём…</span>';
  const j=await(await fetch('/admin/api/user/create',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({login, password, balance_main:main, balance_bonus:bonus})})).json();
  if(j.status==='ok'){
    r.innerHTML='<div class="bg-green-600/10 border border-green-600/30 text-green-300 rounded-xl p-3">'+
      '<div class="font-semibold mb-1">✅ Создан кабинет ID '+j.user_id+'</div>'+
      '<div class="text-xs">Логин: <code class="bg-black/40 px-1 rounded">'+esc(login)+'</code></div>'+
      '<div class="text-xs">Пароль: <code class="bg-black/40 px-1 rounded">'+esc(password)+'</code></div>'+
      '<button data-creds="'+esc(login)+' / '+esc(password)+'" onclick="navigator.clipboard.writeText(this.dataset.creds)" class="mt-2 text-xs bg-gray-700 hover:bg-gray-600 px-2 py-1 rounded-lg"><i class="fa-regular fa-copy"></i> копировать</button>'+
      '</div>';
    loadUsers();
  } else {
    r.innerHTML='<div class="text-red-400">'+esc(j.msg||'Ошибка')+'</div>';
  }
}

async function loadTariffAccess(uid){
  const wrap=document.getElementById('ta-wrap-'+uid);
  if(!wrap) return;
  wrap.innerHTML='<div class="text-gray-500 text-xs">Загрузка…</div>';
  const j=await(await fetch('/admin/api/user/'+uid+'/tariff_access')).json();
  if(j.status!=='ok'){wrap.innerHTML='<div class="text-red-400 text-xs">'+esc(j.msg||'Ошибка')+'</div>';return;}
  const rows=j.items.map(p=>{
    const cur=p.kind||'';
    const radios=['','allow','deny'].map(k=>{
      const lbl=k===''?'По умолч.':k==='allow'?'Разрешён':'Запрещён';
      const cls=k==='allow'?'text-green-400':k==='deny'?'text-red-400':'text-gray-400';
      const checked=cur===k?'checked':'';
      return `<label class="${cls} text-xs flex items-center gap-1 cursor-pointer">`+
        `<input type="radio" name="ta-${uid}-${p.plan_id}" value="${k}" ${checked} onchange="setTariffAccess(${uid},${p.plan_id},this.value)"> ${lbl}</label>`;
    }).join(' ');
    const ina=p.is_active?'':' <span class="text-gray-500">(скрытый)</span>';
    return `<div class="bg-gray-900/60 rounded-lg p-2 border border-gray-700 flex items-center justify-between gap-2 mb-1.5">`+
      `<div class="text-sm"><span class="font-semibold">${esc(p.name)}</span>${ina} <span class="text-xs text-gray-500">${p.price_per_day.toFixed(2)}₽/день</span></div>`+
      `<div class="flex items-center gap-2 text-xs">${radios}</div></div>`;
  }).join('');
  wrap.innerHTML=rows||'<div class="text-gray-500 text-xs">Тарифов нет</div>';
}

async function setTariffAccess(uid, planId, kind){
  const k=kind===''?null:kind;
  const j=await(await fetch('/admin/api/user/tariff_access',{method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({user_id:uid, plan_id:planId, kind:k})})).json();
  if(j.status!=='ok')alert(j.msg||'Ошибка');
}

function userDisplayName(u){
  // Эвристика: user_id >= 10^12 → юзер зарегистрирован через email/login
  // (allocate_email_user_id), даже если позже привязал TG. Иначе — TG-юзер
  // (user_id = tg_id). По запросу: source-of-registration определяет имя.
  const isEmailFirst = Number(u.user_id) >= 1e12;
  if(isEmailFirst){
    if(u.email) return u.email;
    if(u.login) return u.login;
  }
  if(u.username) return '@'+u.username;
  if(u.email) return u.email;
  if(u.login) return u.login;
  return u.user_short?('#'+u.user_short):'—';
}

// 8.3.2: глобальный кэш устройств последнего openUserDetail. Нужен для
// делегированных обработчиков rebalance-кнопки: раньше inline onclick с
// JSON.stringify(assigned_server_ids) не выполнялся у части браузеров (silent
// syntax error глушил весь блок → кнопка «мёртвая»). Теперь onclick только
// data-device-id, всё остальное берём отсюда.
window._detailDevicesCache = window._detailDevicesCache || {};
window._detailUidCache = null;

async function openUserDetail(uid){
  showModal('detail-modal');
  document.getElementById('detail-body').innerHTML='<div class="text-gray-500 text-center py-8">Загрузка...</div>';
  const j=await(await fetch('/admin/api/user/'+uid)).json();
  if(j.status!=='ok'){document.getElementById('detail-body').innerHTML='<div class="text-red-400 text-center py-8">'+esc(j.msg||'Ошибка')+'</div>';return;}
  const u=j.user;
  // 8.3.2: кэшируем devices по device_id для делегированных action-кнопок.
  window._detailUidCache = u.user_id;
  window._detailDevicesCache = {};
  (j.devices||[]).forEach(d => {
    const sd = d.device_short || d.short_id || (d.id || '').slice(0,4).toUpperCase();
    window._detailDevicesCache[d.id] = {
      shortDisplay: sd,
      assigned: Array.isArray(d.assigned_server_ids) ? d.assigned_server_ids : [],
    };
  });
  const devHtml=(j.devices||[]).length?j.devices.map(d=>{
    const ic=d.os==='Android'?'fa-android text-green-400':d.os==='iOS'?'fa-apple text-gray-200':'fa-windows text-blue-400';
    // device_short = тот же ID, что в email клиента xray (виден в 3x-ui и в ЛК).
    // short_id — устаревшее поле от старых клиентов, оставляем как fallback.
    const shortDisplay = d.device_short || d.short_id || (d.id || '').slice(0,4).toUpperCase();
    // 8.3 Smart Routing Phase 2: показываем текущие assigned_server_ids
    // и метку последнего rebalance'а. NULL assigned = устройство создано
    // до 8.3, при первом Rebalance ID'шки backfill'ятся из xray.
    const asgn = Array.isArray(d.assigned_server_ids) && d.assigned_server_ids.length
      ? d.assigned_server_ids.join(', ')
      : '—';
    const rebLbl = d.last_rebalanced ? ('rebalance: ' + esc(d.last_rebalanced)) : 'rebalance: —';
    // Панельное «Был в сети» (devices.last_online_at из /clients/lastOnline).
    const onlineLbl = d.last_online ? ('онлайн: ' + esc(d.last_online)) : 'онлайн: —';
    // Партия #6: бейдж паузы — юзер видит «на паузе» в ЛК, а админ раньше нет.
    // Причина по auto_renew: partial billing (нехватка средств) vs выкл юзером.
    const pausedChip = d.is_paused
      ? `<span class="text-xs bg-orange-500/20 text-orange-300 px-1.5 py-0.5 rounded flex-shrink-0" title="${d.auto_renew===false?'Автопродление выключено юзером':'Недостаточно средств (partial billing)'}">⏸ на паузе</span>`
      : '';
    // 8.3.2 fix: убрали сложную JSON.stringify() эскейп-конструкцию в onclick,
    // теперь только data-device-id; всё остальное функция достаёт из
    // _detailDevicesCache. Это исключает silent JS syntax errors при
    // сложных именах/UUID.
    // Текст сверху (на всю ширину), кнопки — ОТДЕЛЬНОЙ строкой под ним (flex-wrap).
    // Раньше было sm:flex-row → на десктопе кнопки уезжали ВПРАВО от текста, но
    // модалка узкая (max-w-lg=512px), а `sm:` смотрит на ширину ЭКРАНА, не модалки
    // → кнопки жались/вылезали, текст обрезался. Как в шапке карточки: всё вниз.
    return `<div class="bg-gray-900/60 rounded-xl p-3 border border-gray-700 mb-2">
      <div class="flex flex-col gap-2"><div class="flex items-center gap-2 min-w-0">
        <i class="fa-brands ${ic}"></i><div class="min-w-0"><div class="font-semibold text-sm flex items-center gap-1"><span class="truncate">${esc(shortDisplay)} ${esc(d.name||'')}</span>${pausedChip}</div>
        <div class="text-xs text-gray-500 break-words">${esc(d.os||'')} · ${esc(d.created)} · srv: ${esc(asgn)} · ${rebLbl} · ${onlineLbl}</div></div></div>
        <div class="flex flex-wrap items-center gap-1">
          <button onclick="copyText('${encodeURIComponent(d.sub_url)}',this)" class="text-xs bg-gray-700 hover:bg-gray-600 px-2 py-1 rounded-lg"><i class="fa-regular fa-copy"></i> ссылка</button>
          <button onclick="previewSub('${esc(d.id)}');event.stopPropagation();return false" class="text-xs bg-cyan-500/20 text-cyan-300 hover:bg-cyan-500/30 px-2 py-1 rounded-lg" title="Превью подписки: клиенту сейчас / на паузе / нет средств"><i class="fa-solid fa-eye"></i> превью</button>
          <button onclick="toggleAppLink('${esc(d.id)}');event.stopPropagation();return false" class="text-xs bg-blue-500/20 text-blue-300 hover:bg-blue-500/30 px-2 py-1 rounded-lg" title="Зашифрованная ссылка под приложение клиента (INCY/HAPP/v2RayTun)"><i class="fa-solid fa-link"></i> app-ссылка</button>
          <button data-rebalance-device="${esc(d.id)}" onclick="rebalanceDevice('${esc(d.id)}');event.stopPropagation();return false" class="text-xs bg-purple-500/20 text-purple-300 hover:bg-purple-500/30 px-2 py-1 rounded-lg" title="Перераспределить пулы (Rebalance)"><i class="fa-solid fa-arrows-rotate"></i> rebalance</button>
          <button onclick="deleteDevice(${u.user_id},'${esc(d.id)}','${esc(shortDisplay)}')" class="text-xs bg-red-600/20 text-red-400 hover:bg-red-600/30 px-2 py-1 rounded-lg" title="Удалить устройство"><i class="fa-solid fa-trash-can"></i></button>
        </div>
        <div id="al-wrap-${esc(d.id)}" onclick="event.stopPropagation()"></div></div></div>`;
  }).join(''):'<div class="text-gray-500 text-sm py-2">Устройств нет</div>';
  const histHtml=(j.history||[]).length?
    (j.history.map(h=>_adminHistRow(h)).join('')
      + `<div id="admin-hist-sentinel-${u.user_id}"
              class="text-center text-xs text-gray-500 py-2 hidden">Загрузка…</div>`)
    :'<div class="text-gray-500 text-sm py-2">Истории нет</div>';
  const cab=u.cabinet_url?`<a href="${esc(u.cabinet_url)}" target="_blank" class="text-blue-400 text-xs hover:underline"><i class="fa-solid fa-up-right-from-square mr-1"></i>кабинет</a>`:'';
  const inact=u.is_inactive?`<div class="text-xs text-orange-400 mt-1"><i class="fa-solid fa-ban mr-1"></i>Бот заблокирован/аккаунт удалён${u.inactive_since?' · с '+esc(u.inactive_since):''}${u.broadcast_failures?' · ошибок: '+u.broadcast_failures:''}</div>`:'';
  // Чарджбэк-бан: чип-предупреждение + кнопка тоггла (бан ручной).
  const cbBanned=!!u.is_chargeback_banned;
  const cbChip=cbBanned?`<div class="text-xs text-red-400 mt-1"><i class="fa-solid fa-hand mr-1"></i>Чарджбэк-бан${u.chargeback_banned_at?' · с '+esc(u.chargeback_banned_at):''} · заход по его hwid блокируется</div>`:'';
  const cbBtn=cbBanned
    ? `<button onclick="chargebackUnban(${u.user_id})" class="text-xs bg-green-600/20 text-green-400 hover:bg-green-600/30 px-3 py-1 rounded-lg font-semibold" title="Снять чарджбэк-бан и очистить его hwid из ЧС"><i class="fa-solid fa-unlock mr-1"></i>снять бан</button>`
    : `<button onclick="chargebackBan(${u.user_id})" class="text-xs bg-red-700/30 text-red-300 hover:bg-red-700/50 px-3 py-1 rounded-lg font-semibold" title="Забанить по чарджбэку: все его hwid в ЧС, /sub блокируется"><i class="fa-solid fa-hand mr-1"></i>чарджбэк-бан</button>`;
  // Заморозка по спору (Platega Disputed): чип + кнопка «разморозить». Заморозка
  // ставится АВТОМАТИЧЕСКИ вебхуком на Disputed; снимается сама на Confirmed, а
  // вручную — только снятие (ручной «заморозить» не нужен).
  const frozen=!!u.is_frozen;
  const frzChip=frozen?`<div class="text-xs text-cyan-300 mt-1"><i class="fa-solid fa-snowflake mr-1"></i>Заморожен (спор по платежу)${u.frozen_at?' · с '+esc(u.frozen_at):''} · VPN off, биллинг на паузе</div>`:'';
  const frzBtn=frozen
    ? `<button onclick="disputeUnfreeze(${u.user_id})" class="text-xs bg-cyan-600/20 text-cyan-300 hover:bg-cyan-600/30 px-3 py-1 rounded-lg font-semibold" title="Снять заморозку по спору: VPN снова работает, биллинг учитывает юзера"><i class="fa-solid fa-sun mr-1"></i>разморозить</button>`
    : '';
  // Партнёр (блогер): чип-статус + кнопка тоггла. Даёт создавать персональные
  // промокоды и выводить реф-заработок в USDT (см. эпик «Партнёрка»).
  const isPartner=!!u.is_partner;
  const partnerChip=isPartner?`<div class="text-xs text-amber-400 mt-1"><i class="fa-solid fa-star mr-1"></i>Партнёр (блогер) · промокоды + вывод USDT</div>`:'';
  const partnerBtn=isPartner
    ? `<button onclick="createPartnerCode(${u.user_id})" class="text-xs bg-amber-600/20 text-amber-300 hover:bg-amber-600/30 px-3 py-1 rounded-lg font-semibold" title="Создать персональный промокод партнёра (реферал + бонус-подписка)"><i class="fa-solid fa-ticket mr-1"></i>промокод</button>`
      + `<button onclick="setPartner(${u.user_id},false)" class="text-xs bg-gray-600/20 text-gray-300 hover:bg-gray-600/30 px-3 py-1 rounded-lg font-semibold" title="Снять партнёрский статус"><i class="fa-solid fa-star-half-stroke mr-1"></i>снять партнёра</button>`
    : `<button onclick="setPartner(${u.user_id},true)" class="text-xs bg-amber-600/20 text-amber-300 hover:bg-amber-600/30 px-3 py-1 rounded-lg font-semibold" title="Сделать партнёром: свои промокоды + вывод реф-заработка в USDT"><i class="fa-solid fa-star mr-1"></i>сделать партнёром</button>`;
  // A.2: «вне статистики» (test/family) — аккаунт не учитывается в аналитике дашборда
  // (KPI/доход/топ-5/трафик). НЕ влияет на биллинг/подписку.
  const isExcluded=!!u.excluded_from_analytics;
  const exChip=isExcluded?`<div class="text-xs text-gray-400 mt-1"><i class="fa-solid fa-chart-line mr-1"></i>Вне статистики (test/family) · не учитывается в аналитике</div>`:'';
  const exBtn=isExcluded
    ? `<button onclick="setExcluded(${u.user_id},false)" class="text-xs bg-gray-600/20 text-gray-300 hover:bg-gray-600/30 px-3 py-1 rounded-lg font-semibold" title="Вернуть аккаунт в аналитику дашборда"><i class="fa-solid fa-chart-line mr-1"></i>в статистику</button>`
    : `<button onclick="setExcluded(${u.user_id},true)" class="text-xs bg-gray-600/20 text-gray-300 hover:bg-gray-600/30 px-3 py-1 rounded-lg font-semibold" title="Исключить из аналитики (тест/семейный аккаунт). Не влияет на биллинг/подписку"><i class="fa-solid fa-chart-line mr-1"></i>вне статистики</button>`;
  const display=userDisplayName(u);
  const altParts=[];
  if(u.user_short) altParts.push('#'+u.user_short);
  if(u.tg_id) altParts.push('tg:'+u.tg_id);
  // Почта ЕДИНАЯ: email, иначе google_email (разделение чисто бэкендовое) — без метки «google:».
  if(u.email && display!==u.email) altParts.push(u.email);
  else if(u.google_email && display!==u.google_email) altParts.push(u.google_email);
  if(u.login && display!==u.login) altParts.push('login:'+u.login);
  if(u.phone) altParts.push(u.phone);
  const altLine=altParts.length?'<div class="text-xs text-gray-500 mt-0.5">'+altParts.map(esc).join(' · ')+'</div>':'';
  // ── Секции карточки юзера обёрнуты в свёрнутые аккордеоны ──
  // Длина карточки у активного юзера с 10+ устройствами + 100 транзакций
  // + трафик разбитый по серверам + список тарифов = >3 экранов. Скроллить
  // до нужного долго. Аккордеоны сворачивают всё по умолчанию: админ видит
  // сводку (заголовок + счётчик рядом), раскрывает только нужное.
  // toggleAdminSection() ниже реализует caret + hidden-класс. Асинхронная
  // загрузка (traffic/tariffs) стартует независимо от того, свёрнута ли
  // секция — DOM просто скрыт, запросы всё равно идут.
  const devCount = (j.devices||[]).length;
  const histCount = (typeof j.history_total === 'number')
    ? j.history_total
    : (j.history||[]).length;
  // ── Прозрачность: партнёрка + рефералы (админ видит РЕАЛЬНЫЕ имена/email) ──
  const t = j.transparency || {};
  const _refLine = (r, clickable) => {
    const parts=[];
    if(r.user_short) parts.push('#'+esc(r.user_short));
    if(r.email) parts.push(esc(r.email));
    if(r.created) parts.push(esc(r.created));
    const nm = esc(r.name || ('ID '+r.user_id));
    const paid = ('topped_up' in r)
      ? (r.topped_up
          ? '<span class="text-xs bg-green-500/20 text-green-300 px-1.5 py-0.5 rounded ml-1">пополнял</span>'
          : '<span class="text-xs bg-gray-600/30 text-gray-400 px-1.5 py-0.5 rounded ml-1">без пополнений</span>')
      : '';
    const open = clickable
      ? `<button onclick="openUserDetail(${r.user_id})" class="text-xs bg-blue-500/20 text-blue-400 hover:bg-blue-500/30 px-2 py-0.5 rounded-lg flex-shrink-0"><i class="fa-solid fa-up-right-from-square"></i></button>`
      : '';
    return `<div class="flex items-center justify-between gap-2 bg-gray-900/60 rounded-lg px-2.5 py-1.5 mb-1">
      <div class="min-w-0"><span class="text-sm font-medium">${nm}</span>${paid}
      <div class="text-xs text-gray-500">${parts.join(' · ')}</div></div>${open}</div>`;
  };
  let transpHtml='';
  // 1) Чей этот юзер реферал.
  if(t.inviter){
    transpHtml += `<div class="mb-3"><div class="text-xs text-gray-400 uppercase tracking-wider mb-1">Приглашён пользователем</div>${_refLine(t.inviter, true)}</div>`;
  } else {
    transpHtml += `<div class="mb-3 text-sm text-gray-500">Не является чьим-то рефералом.</div>`;
  }
  // 2) Его рефералы.
  const refs = t.referrals || [];
  transpHtml += `<div class="mb-3"><div class="text-xs text-gray-400 uppercase tracking-wider mb-1">Его рефералы (${refs.length})</div>`;
  transpHtml += refs.length ? refs.map(r=>_refLine(r, true)).join('') : '<div class="text-sm text-gray-500">Пока никого не пригласил.</div>';
  transpHtml += `</div>`;
  // 3) Партнёрка (баланс + промокоды).
  if(t.partner){
    const p=t.partner;
    transpHtml += `<div class="border-t border-gray-700 pt-3 mt-3">
      <div class="text-xs text-amber-400 uppercase tracking-wider mb-2"><i class="fa-solid fa-star mr-1"></i>Партнёрский баланс</div>
      <div class="grid grid-cols-2 gap-2 mb-3">
        <div class="bg-gray-900/60 rounded-lg p-2"><div class="text-[11px] text-gray-500">Ожидает конвертации</div><div class="text-sm font-bold">${(p.pending_rub||0).toFixed(2)} ₽</div></div>
        <div class="bg-gray-900/60 rounded-lg p-2"><div class="text-[11px] text-gray-500">Доступно к выводу</div><div class="text-sm font-bold text-green-400">${(p.available_usdt||0).toFixed(2)} USDT</div></div>
        <div class="bg-gray-900/60 rounded-lg p-2"><div class="text-[11px] text-gray-500">Всего заработано</div><div class="text-sm font-bold">${(p.earned_usdt||0).toFixed(2)} USDT</div></div>
        <div class="bg-gray-900/60 rounded-lg p-2"><div class="text-[11px] text-gray-500">Рефералов</div><div class="text-sm font-bold">${p.referrals||0}</div></div>
        ${(p.debt_rub||0)>0?`<div class="bg-red-900/30 border border-red-700/40 rounded-lg p-2 col-span-2"><div class="text-[11px] text-red-300">Скрытый долг (возврат после конвертации)</div><div class="text-sm font-bold text-red-300">${(p.debt_rub||0).toFixed(2)} ₽ — погасится из будущих начислений</div></div>`:''}
      </div>
      <div class="text-xs text-amber-400 uppercase tracking-wider mb-1">Промокоды (${(p.codes||[]).length})</div>`;
    transpHtml += (p.codes||[]).length ? (p.codes||[]).map(c=>{
      const uses = (c.max_uses!=null) ? `${c.current_uses}/${c.max_uses}` : `${c.current_uses}/∞`;
      const st = c.active ? '<span class="text-xs bg-green-500/20 text-green-300 px-1.5 py-0.5 rounded">активен</span>'
                          : '<span class="text-xs bg-gray-600/30 text-gray-400 px-1.5 py-0.5 rounded">истёк</span>';
      const bonus = (c.bonus_amount!=null) ? `${(c.bonus_amount||0).toFixed(0)}₽` : '—';
      return `<div class="flex items-center justify-between gap-2 bg-gray-900/60 rounded-lg px-2.5 py-1.5 mb-1">
        <div class="min-w-0"><span class="font-mono text-sm font-bold">${esc(c.code)}</span>
        <span class="text-xs text-gray-500 ml-1">${esc(c.kind)} · бонус ${bonus} · использован ${uses}</span></div>${st}</div>`;
    }).join('') : '<div class="text-sm text-gray-500">Промокодов нет.</div>';
    transpHtml += `</div>`;
  }
  const transpCount = (t.inviter?1:0) + (refs.length) + (t.partner?(t.partner.codes||[]).length:0);
  const _sec = (key, iconHtml, title, badge, content) => `
    <div class="bg-gray-900/40 rounded-2xl border border-gray-700 mb-3 overflow-hidden">
      <button type="button" onclick="toggleAdminSection('${key}')" class="w-full flex items-center justify-between px-4 py-3 hover:bg-gray-800/50 text-left transition">
        <span class="flex items-center gap-2">
          <i class="fa-solid fa-caret-right transition-transform" id="admin-sec-caret-${key}"></i>
          ${iconHtml}
          <span class="text-sm font-bold text-gray-200 uppercase tracking-wider">${title}</span>
          ${badge?`<span class="text-xs text-gray-500 font-normal normal-case ml-1">${badge}</span>`:''}
        </span>
      </button>
      <div id="admin-sec-body-${key}" class="hidden px-4 pb-3">${content}</div>
    </div>`;
  document.getElementById('detail-body').innerHTML=`
    <div class="bg-gray-900/60 rounded-2xl p-4 border border-gray-700 mb-4">
      <div class="flex justify-between items-start gap-3">
        <div class="flex-1 min-w-0"><div class="font-bold text-lg break-words">${esc(display)}</div>
        <div class="text-xs text-gray-500 font-mono">ID ${u.user_id}</div>
        ${altLine}
        <div class="text-xs text-gray-500 mt-0.5">Регистрация: ${esc(u.created)} ${cab}</div>
        ${inact}${cbChip}${frzChip}${partnerChip}${exChip}</div>
        <div class="text-right shrink-0"><div class="text-2xl font-bold whitespace-nowrap ${u.balance<=0?'text-red-400':'text-green-400'}">${u.balance.toFixed(2)}₽</div>
        <div class="text-[10px] text-gray-500 whitespace-nowrap">${u.balance_main.toFixed(2)} + <span class="text-purple-300">${u.balance_bonus.toFixed(2)}</span> бонус</div></div>
      </div>
      <!-- Кнопки действий — в 2 столбца (grid-items растягиваются по колонке),
           занимают ширину карточки и НЕ вылезают за модалку (раньше были в одну
           строку → горизонтальный скролл + имя схлопывалось по буквам). -->
      <div class="mt-3 grid grid-cols-2 gap-1.5">
        <button onclick="openBalance(${u.user_id})" class="text-xs bg-blue-500/20 text-blue-400 hover:bg-blue-500/30 px-3 py-1 rounded-lg font-semibold"><i class="fa-solid fa-wallet mr-1"></i>баланс</button>
        <button onclick="deleteAccount(${u.user_id})" class="text-xs bg-red-600/20 text-red-400 hover:bg-red-600/30 px-3 py-1 rounded-lg font-semibold" title="Soft-delete: TG ID сохранится для проверки бонусов"><i class="fa-solid fa-user-slash mr-1"></i>удалить</button>
        ${cbBtn}${frzBtn}${partnerBtn}${exBtn}
        <button onclick="impersonateUser(${u.user_id})" class="text-xs bg-amber-500/20 text-amber-300 hover:bg-amber-500/30 px-3 py-1 rounded-lg font-semibold col-span-2" title="Войти в ЛК пользователя (глазами юзера, полный доступ). Требует пароль админа"><i class="fa-solid fa-user-secret mr-1"></i>войти в ЛК</button>
      </div></div>
    ${_sec('devices',  '<i class="fa-solid fa-mobile-screen text-blue-400"></i>',  'Устройства', `(${devCount})`, devHtml)}
    ${_sec('traffic',  '<i class="fa-solid fa-layer-group text-emerald-400"></i>', 'Трафик',    `<span id="drill-user-total-${u.user_id}"></span>`,
      `<div id="drill-wrap-${u.user_id}" class="space-y-1"><div class="text-gray-500 text-xs">Загрузка…</div></div>`)}
    ${_sec('referral', '<i class="fa-solid fa-users text-cyan-400"></i>', 'Партнёрка / Рефералы', `(${transpCount})`, transpHtml)}
    ${_sec('history',  '<i class="fa-solid fa-clock-rotate-left text-purple-400"></i>', 'История', `(${histCount})`, histHtml)}
    ${_sec('tariffs',  '<i class="fa-solid fa-tags text-orange-400"></i>', 'Доступ к тарифам', '',
      `<div id="ta-wrap-${u.user_id}"><div class="text-gray-500 text-xs">Загрузка…</div></div>`)}
    ${_sec('private',  '<i class="fa-solid fa-lock text-yellow-400"></i>', 'Приватные тарифы', '',
      `<div id="uap-list" class="space-y-1"><div class="text-gray-500 text-xs">Загрузка…</div></div>`)}`;
  loadTariffAccess(u.user_id);
  loadUserAllowedPlans(u.user_id);
  loadTrafficDrilldown(u.user_id);
  _setupAdminHistoryInfiniteScroll(u.user_id, (j.history||[]).length, histCount);
}

// ── История юзера в админ-модалке: infinite scroll ──
// Первые 100 приезжают в /admin/api/user/{uid} (get_user_detail). Дальше
// подгружаем через /admin/api/user/{uid}/history?offset=&limit=100, когда
// скролл в detail-body подходит к концу. Идентичный подход в ЛК юзера
// (см. _render_cabinet в api/web.py) — но там 4 фильтра, тут только «всё».
function _adminHistRow(h){
  const ic = h.type==='income'  ? 'text-green-400 fa-arrow-down'
           : h.type==='expense' ? 'text-red-400 fa-arrow-up'
           :                      'text-blue-400 fa-microchip';
  return `<div class="flex items-center justify-between bg-gray-900/60 p-2.5 rounded-xl border border-gray-700 mb-1.5">
    <div class="flex items-center gap-2 min-w-0"><i class="fa-solid ${ic}"></i><div class="min-w-0"><div class="text-sm font-medium truncate">${esc(h.title||'')}</div>
    ${h.descr?`<div class="text-xs text-gray-500 truncate">${esc(h.descr)}</div>`:''}<div class="text-[10px] text-gray-600">${esc(h.ts)}</div></div></div>
    <div class="text-sm font-bold flex-shrink-0">${esc(h.amount||'')}</div></div>`;
}

function _setupAdminHistoryInfiniteScroll(uid, loaded, total){
  // Сбрасываем прошлое состояние (модалка переиспользуется между юзерами):
  // detach старого listener'а, чтобы он не дёргал запросы за не-того юзера.
  const body = document.getElementById('detail-body');
  if (!body) return;
  if (window._adminHistScrollHandler) {
    body.removeEventListener('scroll', window._adminHistScrollHandler);
    window._adminHistScrollHandler = null;
  }
  if (loaded >= total) return; // всё влезло в первую пачку — listener не нужен

  const st = { uid, offset: loaded, total, loading: false, done: false };
  const sentinel = document.getElementById('admin-hist-sentinel-'+uid);
  const handler = async () => {
    if (st.loading || st.done) return;
    // Секция может быть свёрнута — тогда scroll не двигается, ничего не грузим.
    if (body.scrollTop + body.clientHeight < body.scrollHeight - 300) return;
    // Убедимся что секция «История» раскрыта, иначе sentinel не в потоке.
    const secBody = document.getElementById('admin-sec-body-history');
    if (secBody && secBody.classList.contains('hidden')) return;
    st.loading = true;
    if (sentinel) sentinel.classList.remove('hidden');
    try {
      const r = await fetch(`/admin/api/user/${st.uid}/history?offset=${st.offset}&limit=100`);
      const j = await r.json();
      if (j.status === 'ok') {
        const items = j.items || [];
        // Вставляем перед sentinel, чтобы «Загрузка…» оставалась в конце.
        if (items.length && sentinel) {
          sentinel.insertAdjacentHTML('beforebegin', items.map(_adminHistRow).join(''));
          st.offset += items.length;
        }
        if (!j.has_more || st.offset >= st.total) {
          st.done = true;
          if (sentinel) sentinel.classList.add('hidden');
        }
      }
    } catch(e) { /* тихо: попытаемся ещё раз при следующем скролле */ }
    finally {
      st.loading = false;
      if (!st.done && sentinel) sentinel.classList.add('hidden');
    }
  };
  window._adminHistScrollHandler = handler;
  body.addEventListener('scroll', handler, { passive: true });
  // Первый вызов сразу — на случай если контента мало и скролла нет
  // (в маленькой модалке отрисованные 100 занимают меньше высоты).
  setTimeout(handler, 100);
}

// П.10 v3: иерархия трафика юзера — 2 уровня (device → server).
// Inbound-уровень убран: 3x-ui clients/list отдаёт consolidated per-client
// трафик, per-inbound разбивку не даёт.
async function loadTrafficDrilldown(uid){
  const wrap = document.getElementById('drill-wrap-'+uid);
  const totalEl = document.getElementById('drill-user-total-'+uid);
  if (!wrap) return;
  let j;
  try{ j = await(await fetch('/admin/api/user/'+uid+'/traffic_drilldown')).json(); }
  catch(e){ wrap.innerHTML='<div class="text-red-400 text-xs">Ошибка сети</div>'; return; }
  if (j.status !== 'ok'){ wrap.innerHTML='<div class="text-red-400 text-xs">'+esc(j.msg||'Ошибка')+'</div>'; return; }
  if (totalEl) totalEl.innerText = '· всего ' + fmtBytes2(j.total_bytes||0);
  const devices = j.devices || [];
  if (!devices.length){
    wrap.innerHTML = '<div class="text-gray-500 text-xs py-2">Устройств нет</div>';
    return;
  }
  wrap.innerHTML = devices.map(d => {
    const os = d.os || '';
    const ic = os==='Android'?'fa-android text-green-400'
             : os==='iOS'?'fa-apple text-gray-200'
             : 'fa-windows text-blue-400';
    const shortId = d.device_short || (d.device_id||'').slice(0,4).toUpperCase();
    const servHtml = (d.servers||[]).map(sv => {
      return '<div class="flex justify-between items-center text-xs py-1 pl-8 pr-3 text-gray-300">'
           +   '<span class="truncate"><i class="fa-solid fa-server mr-1 text-emerald-400"></i>'+esc(sv.server_name)+'</span>'
           +   '<span class="font-mono">'+fmtBytes2(sv.total_bytes||0)+'</span>'
           + '</div>';
    }).join('') || '<div class="text-xs text-gray-600 pl-4 py-1">Нет трафика по серверам</div>';
    const dKey = uid+'-'+d.device_id;
    return '<div class="bg-gray-900/40 rounded-lg border border-gray-700/60">'
         +   '<div data-drill-key="'+dKey+'" onclick="toggleDrillPanel(this.dataset.drillKey)" class="flex justify-between items-center px-3 py-2 cursor-pointer hover:bg-gray-800/50 rounded-lg">'
         +     '<span class="min-w-0 flex items-center gap-2">'
         +       '<i class="fa-solid fa-caret-right" id="drill-caret-'+dKey+'"></i>'
         +       '<i class="fa-brands '+ic+'"></i>'
         +       '<span class="truncate font-semibold text-sm">'+esc(shortId)+' '+esc(d.name||'')+'</span>'
         +     '</span>'
         +     '<span class="font-mono text-sm text-white">'+fmtBytes2(d.total_bytes||0)+'</span>'
         +   '</div>'
         +   '<div id="drill-panel-'+dKey+'" class="hidden pb-2">'+servHtml+'</div>'
         + '</div>';
  }).join('');
}

function toggleDrillPanel(key){
  const panel = document.getElementById('drill-panel-'+key);
  const caret = document.getElementById('drill-caret-'+key);
  if (!panel) return;
  panel.classList.toggle('hidden');
  if (caret){
    caret.classList.toggle('fa-caret-right');
    caret.classList.toggle('fa-caret-down');
  }
}

// Разворачивание секций карточки юзера в админке (см. openUserDetail).
// Caret ▶ → ▼ через ротацию (CSS transition), контент — hidden-класс.
// Ключи: devices, traffic, history, tariffs, private. Свёрнуто по умолчанию.
function toggleAdminSection(key){
  const body = document.getElementById('admin-sec-body-'+key);
  const caret = document.getElementById('admin-sec-caret-'+key);
  if (!body) return;
  body.classList.toggle('hidden');
  if (caret){
    caret.classList.toggle('fa-caret-right');
    caret.classList.toggle('fa-caret-down');
  }
}

async function deleteDevice(uid, deviceId, shortId){
  if(!await uiConfirm('Удалить устройство '+shortId+'?\n\nКлиент будет удалён со всех VPN-панелей и из БД.'))return;
  const j=await(await fetch('/admin/api/device/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:uid,device_id:deviceId})})).json();
  if(j.status==='ok'){openUserDetail(uid);loadUsers();}else alert(j.msg||'Ошибка');
}

// 8.3 / 8.3.1 / 8.3.2 fix: ручной триггер Smart Routing rebalance с опциональным
// Manual Override. Открывает модалку с текущим assigned и двумя полями force_add
// / force_remove. Пустые поля = обычный rebalance (resolve → diff). Заполнённые
// = стресс-тест: обход resolve, применяется diff по указанным ID.
// Принимает ТОЛЬКО device_id — остальное (uid, shortDisplay, assigned) тянем
// из window._detailDevicesCache, чтобы не эскейпить сложные значения в inline
// onclick (8.3 версия использовала `onclick='rebalanceDevice(N, "abc", "AB12",
// [1,2])'` через JSON.stringify — у части браузеров этот атрибут вываливался
// Админ-превью подписки: что РЕАЛЬНО отдаётся клиенту по устройству —
// «клиенту сейчас» (из кэша /sub), «на паузе» и «нет средств» (lifeline/stub,
// считаются на лету). Модалка строится динамически (без правки HTML-файла).
// Рендер тела конфига в превью. JSON (массив контейнеров) → СВОРАЧИВАЕМЫЕ по нодам
// секции: summary = имя контейнера (remarks) + протоколы, body = JSON этого контейнера.
// Так видно, где нода начинается/заканчивается. plain / не-массив → как есть (<pre>).
function _spRenderCfg(o){
  const raw=o&&o.text||'';
  const preCls='text-[11px] text-gray-200 bg-gray-950 rounded-lg p-3 overflow-auto max-h-[52vh] whitespace-pre-wrap break-all';
  if((o&&o.fmt||'')!=='json') return '<pre class="'+preCls+'">'+esc(raw)+'</pre>';
  let arr=null;
  try{ const p=JSON.parse(raw); if(Array.isArray(p)) arr=p; }catch(e){}
  if(!arr) return '<pre class="'+preCls+'">'+esc(raw)+'</pre>';   // не массив — показываем как есть
  const ctrl='<div class="flex items-center gap-2 mb-2 flex-wrap">'
    +'<button onclick="_spExpandAll(true)" class="text-xs bg-gray-700 text-gray-200 hover:bg-gray-600 px-2 py-1 rounded">Развернуть всё</button>'
    +'<button onclick="_spExpandAll(false)" class="text-xs bg-gray-700 text-gray-200 hover:bg-gray-600 px-2 py-1 rounded">Свернуть всё</button>'
    +'<span class="text-xs text-gray-500">'+arr.length+' контейнер(ов) — то, что клиент видит как список узлов</span></div>';
  const items=arr.map((c,i)=>{
    const name=(c&&c.remarks)?String(c.remarks):('контейнер #'+(i+1));
    const outs=(c&&Array.isArray(c.outbounds))?c.outbounds:[];
    const realOuts=outs.filter(x=>x&&x.protocol&&['freedom','blackhole','dns'].indexOf(x.protocol)<0);
    const proto=realOuts.map(x=>x.protocol).filter((v,k,a)=>a.indexOf(v)===k).slice(0,4).join(', ');
    const hasBal=!!(c&&c.routing&&Array.isArray(c.routing.balancers)&&c.routing.balancers.length);
    const meta='<span class="text-gray-500 ml-2 text-[10px] font-normal">'
      +(proto?esc(proto):'нет outbound')+(realOuts.length>4?'…':'')
      +(hasBal?' · balancer':'')+'</span>';
    const body=JSON.stringify(c,null,2);
    return '<details class="sp-node border border-gray-700 rounded-lg mb-1.5 bg-gray-950/60"'+(i===0?' open':'')+'>'
      +'<summary class="cursor-pointer select-none px-3 py-2 text-sm text-cyan-200 font-semibold flex items-center gap-1">'
        +'<span class="text-gray-600 text-xs mr-1">'+(i+1)+'.</span>'+esc(name)+meta+'</summary>'
      +'<pre class="text-[11px] text-gray-200 px-3 pb-3 pt-0 overflow-auto max-h-[44vh] whitespace-pre-wrap break-all">'+esc(body)+'</pre>'
    +'</details>';
  }).join('');
  return ctrl+'<div id="sp-nodes">'+items+'</div>';
}
function _spExpandAll(open){ document.querySelectorAll('#sp-nodes details.sp-node').forEach(d=>{ d.open=!!open; }); }

async function previewSub(deviceId){
  let j;
  try{ j=await(await fetch('/admin/api/device/'+encodeURIComponent(deviceId)+'/sub_preview')).json(); }
  catch(e){ alert('Ошибка сети'); return; }
  if(j.status!=='ok'){ alert(j.msg||'Ошибка'); return; }
  const d=j.device||{};
  const stateLbl={active:'🟢 активно',paused:'⏸ на паузе',stopped:'⛔ остановлено'}[d.state]||esc(d.state||'');
  const panels={active:j.active,paused:j.paused,insufficient:j.insufficient};
  const _panel=(o)=>{
    if(!o) return '<div class="text-gray-500 text-sm py-4">—</div>';
    if(o.available===false) return '<div class="text-amber-300 text-sm py-4">'+esc(o.note||'нет данных')+'</div>';
    const badge=o.kind==='lifeline'?'<span class="text-green-400">lifeline (только Telegram)</span>'
              :o.kind==='stub'?'<span class="text-red-400">stub («не работает»)</span>'
              :'<span class="text-cyan-300">'+esc(o.fmt||'')+'</span>';
    const ann=o.announce?('<div class="text-xs text-amber-300 mb-1">announce: '+esc(o.announce)+'</div>'):'';
    const diag=(o.kind==='stub'&&o.diag)?('<div class="text-xs text-amber-300 mb-1">причина stub (нет lifeline): '+esc(o.diag)+'</div>'):'';
    return '<div class="text-xs text-gray-400 mb-1">формат: '+badge+'</div>'+ann+diag+_spRenderCfg(o);
  };
  const tabs=[['active','Клиенту сейчас'],['paused','На паузе'],['insufficient','Нет средств']];
  // Нешифрованная ссылка подписки (клиенту отдаётся crypt-обёртка, тут — чистый URL
  // для диагностики: вставить в curl/браузер и проверить выдачу).
  const subUrlRow = d.sub_url
    ? '<div class="flex items-center gap-2 mb-3 bg-gray-950 rounded-lg p-2 border border-gray-700">'
        +'<i class="fa-solid fa-link text-cyan-400 text-xs"></i>'
        +'<input id="sp-suburl" readonly value="'+esc(d.sub_url)+'" class="flex-1 bg-transparent text-[11px] text-gray-200 font-mono outline-none" onclick="this.select()">'
        +'<button id="sp-copy" class="px-2 py-1 rounded-md text-xs bg-gray-700 hover:bg-cyan-600 text-gray-200 whitespace-nowrap"><i class="fa-regular fa-copy"></i> Копировать</button></div>'
    : '<div class="text-xs text-amber-300 mb-3">Ссылка подписки недоступна (ошибка резолва хоста).</div>';
  const ov=document.createElement('div');
  ov.id='sub-preview-ov';
  ov.className='fixed inset-0 z-[60] bg-black/70 flex items-start justify-center p-4 overflow-auto';
  ov.innerHTML='<div class="bg-gray-800 w-full max-w-3xl rounded-2xl p-5 border border-gray-700 shadow-2xl mt-8">'
    +'<div class="flex items-center justify-between mb-2"><div class="font-bold text-lg">👁 Превью подписки</div>'
    +'<button id="sp-close" class="text-gray-400 hover:text-white"><i class="fa-solid fa-xmark text-xl"></i></button></div>'
    +'<div class="text-xs text-gray-400 mb-3">'+esc(d.name||'')+' · '+esc(d.plan_name||'—')+' · формат '+esc(d.sub_format||'')+' · состояние '+stateLbl+'</div>'
    +subUrlRow
    +'<div class="flex gap-1 mb-2" id="sp-tabs">'+tabs.map((t,i)=>'<button data-sp="'+t[0]+'" class="px-3 py-1 rounded-lg text-sm '+(i===0?'bg-cyan-600 text-white':'bg-gray-700 text-gray-300')+'">'+t[1]+'</button>').join('')+'</div>'
    +'<div id="sp-content"></div></div>';
  ov.addEventListener('click',e=>{ if(e.target===ov) ov.remove(); });
  document.body.appendChild(ov);
  document.getElementById('sp-close').onclick=()=>ov.remove();
  const spCopy=document.getElementById('sp-copy');
  if(spCopy) spCopy.onclick=()=>{ const i=document.getElementById('sp-suburl');
    if(i){ i.select(); try{ navigator.clipboard.writeText(i.value); }catch(e){ document.execCommand('copy'); }
      spCopy.innerHTML='<i class="fa-solid fa-check"></i> Скопировано'; setTimeout(()=>{ spCopy.innerHTML='<i class="fa-regular fa-copy"></i> Копировать'; },1500); } };
  const show=(k)=>{ document.getElementById('sp-content').innerHTML=_panel(panels[k]);
    ov.querySelectorAll('#sp-tabs button').forEach(b=>{ b.className='px-3 py-1 rounded-lg text-sm '+(b.dataset.sp===k?'bg-cyan-600 text-white':'bg-gray-700 text-gray-300'); }); };
  ov.querySelectorAll('#sp-tabs button').forEach(b=>b.onclick=()=>show(b.dataset.sp));
  show('active');
}

// в silent syntax error, и кнопка выглядела «мёртвой»).
function rebalanceDevice(deviceId){
  const uid = window._detailUidCache;
  const entry = (window._detailDevicesCache || {})[deviceId];
  if (!entry || !uid){
    alert('Ошибка UI: не найден кэш устройства. Перезагрузите карточку пользователя.');
    return;
  }
  document.getElementById('rb-uid').value = uid;
  document.getElementById('rb-device-id').value = deviceId;
  document.getElementById('rb-short').textContent = entry.shortDisplay;
  document.getElementById('rb-assigned').textContent =
    (entry.assigned && entry.assigned.length) ? '[' + entry.assigned.join(', ') + ']' : '—';
  // 8.3.3 hotfix2: сброс полей + чекбокса override при каждом открытии.
  const cb = document.getElementById('rb-override-flag');
  if (cb) cb.checked = false;
  document.getElementById('rb-force-add').value = '';
  document.getElementById('rb-force-remove').value = '';
  toggleRebalanceOverride(false);
  showModal('rebalance-modal');
}

// 8.3.3 hotfix2: enable/disable полей force_* в зависимости от чекбокса.
// Пока override НЕ включён, поля отключены и submitRebalance не пошлёт
// их в body (плюс endpoint всё равно проигнорирует без manual_override:true).
function toggleRebalanceOverride(on){
  const a = document.getElementById('rb-force-add');
  const r = document.getElementById('rb-force-remove');
  if (a) a.disabled = !on;
  if (r) r.disabled = !on;
  if (!on){
    if (a) a.value = '';
    if (r) r.value = '';
  }
}

// Закрывает ТОЛЬКО rebalance-modal, не трогая detail-modal под ней.
// closeModal() глобальный убил бы обе (`.modal-active` на любой .modal-active
// элементе) → админ терял бы контекст карточки юзера при клике «Отмена».
// backdrop остаётся видимым, потому что detail-modal ещё активна.
function closeRebalanceModal(){
  const m = document.getElementById('rebalance-modal');
  if (m) m.classList.remove('modal-active');
}

// 8.3.2 (второй заход): делегированный обработчик — теперь на **capture phase**
// (третий аргумент = true у addEventListener). Это гарантирует что клик
// перехватится ДО того как какой-нибудь родительский элемент модалки успеет
// сделать event.stopPropagation() на bubble phase. Плюс явный closest,
// который корректно резолвит клик по вложенной иконке `<i class="fa-solid">`
// на родительский `<button data-rebalance-device>`.
//
// Второй уровень защиты — inline `onclick="rebalanceDevice('<id>')"` прямо
// в разметке кнопки (см. openUserDetail). Он вызывается синхронно от
// user gesture до всех delegated обработчиков и заведомо не зависит от
// event delegation вообще. Delegated listener остаётся страховкой.
//
// IIFE и явный `window._rebalanceListenerInstalled` в конце — чтобы
// повторный eval этого блока (при hot-reload) не вешал второй listener.
(function installRebalanceClickListener(){
  if (window._rebalanceListenerInstalled) return;
  document.addEventListener('click', function(ev){
    const t = ev.target;
    if (!t || !t.closest) return;
    const btn = t.closest('[data-rebalance-device]');
    if (!btn) return;
    ev.preventDefault();
    ev.stopPropagation();
    const deviceId = btn.getAttribute('data-rebalance-device');
    if (deviceId && typeof rebalanceDevice === 'function'){
      rebalanceDevice(deviceId);
    }
  }, /* useCapture */ true);
  window._rebalanceListenerInstalled = true;
})();

// Парсит "1, 2, 3" → [1, 2, 3]. Пустая строка → null (== ключ отсутствует,
// override с этой стороны не применяется). Не-число → выброс исключения
// для валидации до отправки.
function parseServerIdList(raw, fieldLabel){
  const s = (raw || '').trim();
  if (!s) return null;
  const parts = s.split(',').map(x => x.trim()).filter(Boolean);
  if (!parts.length) return null;
  const out = [];
  for (const p of parts){
    const n = parseInt(p, 10);
    if (!Number.isFinite(n) || String(n) !== p){
      throw new Error(fieldLabel + ': "' + p + '" — не целое число');
    }
    out.push(n);
  }
  return out;
}

async function submitRebalance(){
  const uid = parseInt(document.getElementById('rb-uid').value, 10);
  const deviceId = document.getElementById('rb-device-id').value;
  const shortId = document.getElementById('rb-short').textContent;
  // 8.3.3 hotfix2: явный флаг manual_override. Без него force_* не шлём —
  // даже если поля почему-то заполнены. Endpoint дополнительно
  // игнорирует force_* без флага (defense-in-depth).
  const overrideOn = !!document.getElementById('rb-override-flag').checked;
  const body = { manual_override: overrideOn };
  if (overrideOn){
    let forceAdd, forceRemove;
    try{
      forceAdd = parseServerIdList(document.getElementById('rb-force-add').value,
                                   'Принудительно добавить');
      forceRemove = parseServerIdList(document.getElementById('rb-force-remove').value,
                                      'Принудительно удалить');
    }catch(e){ alert(e.message); return; }
    if (forceAdd === null && forceRemove === null){
      alert('Manual override включён, но оба поля пустые. Заполни хотя бы одно, либо сними чекбокс для обычного rebalance.');
      return;
    }
    if (forceAdd !== null)    body.force_add_servers    = forceAdd;
    if (forceRemove !== null) body.force_remove_servers = forceRemove;
    if (!await uiConfirm('MANUAL OVERRIDE для '+shortId+':\n'
      + '  force_add:    ['+(forceAdd||[]).join(', ')+']\n'
      + '  force_remove: ['+(forceRemove||[]).join(', ')+']\n\n'
      + 'Smart Routing будет обойдён, VPN-сессия может оборваться. Продолжить?'))return;
  }
  // 8.3.2 hotfix2: closeRebalanceModal — иначе глобальный closeModal убил бы
  // и detail-modal под ней, и админ терял бы контекст карточки юзера.
  closeRebalanceModal();
  let j;
  try{
    j = await(await fetch('/admin/api/devices/'+encodeURIComponent(deviceId)+'/rebalance',{
      method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify(body),
    })).json();
  }catch(e){ alert('Ошибка сети: '+e.message); openUserDetail(uid); return; }
  if(j.status!=='ok'){ alert(j.msg||'Ошибка'); openUserDetail(uid); return; }
  const strat = j.strategy==='manual' ? ' (MANUAL OVERRIDE)' : '';
  if(j.skipped){
    alert('Rebalance пропущен'+strat+': '+(j.reason||'причина неизвестна'));
  }else if((j.added||[]).length===0 && (j.removed||[]).length===0){
    alert('Rebalance'+strat+': изменений не требуется. Устройство уже на серверах ['+(j.after||[]).join(', ')+'].');
  }else{
    alert('Rebalance выполнен'+strat+':\n'
      + '  было: ['+(j.before||[]).join(', ')+']\n'
      + '  стало: ['+(j.after||[]).join(', ')+']\n'
      + '  добавлено: ['+(j.added||[]).join(', ')+']\n'
      + '  удалено: ['+(j.removed||[]).join(', ')+']');
  }
  openUserDetail(uid);
}

// Глобальный ручной ребаланс всей базы («🔄 Ребаланс сейчас» на вкладке
// Серверы). Ночной авто-ребаланс выключен (SMART_ROUTING_NIGHTLY_ENABLED=false);
// это — ручной запуск arq-джобы nightly_rebalance(manual=True). Мягко, через
// гистерезис. До 500 устройств за прогон — для большой базы кликнуть ещё раз.
async function runGlobalRebalance(){
  if(!await uiConfirm('Запустить ГЛОБАЛЬНЫЙ ребаланс?\n\n'
    + 'Устройства мягко (с гистерезисом) переедут на наименее загруженные '
    + 'серверы своих пулов. Обрабатывается до 500 устройств за прогон — для '
    + 'большой базы нажми ещё раз. Ночной авто-ребаланс выключен.')) return;
  let j;
  try{
    j = await(await fetch('/admin/api/rebalance/run',{
      method:'POST',
      headers:{'Content-Type':'application/json'},
    })).json();
  }catch(e){ alert('Ошибка сети: '+e.message); return; }
  if(j.status!=='ok'){ alert(j.msg||'Ошибка'); return; }
  alert(j.msg || 'Ребаланс запущен в фоне. Прогресс — в логах sihaworker.');
}

// «Обновить агент» (вкладка Серверы). Обновляет node-agent (deploy/) на ВСЕХ нодах
// через backend-SSH (глагол update-agent; нода сама тянет свежий тарбол с мастера).
// Единый источник нод — карточки серверов (SSH-порт). Перед этим на мастере
// переупакуй тарбол (publish.sh) и задай NODE_DEPLOY_BASE_URL в business_settings.
async function updateNodeAgents(){
  if(!await uiConfirm('Обновить node-agent на ВСЕХ нодах?\n\n'
    + 'Каждая нода сама подтянет свежий тарбол с мастера (глагол update-agent по '
    + 'backend-SSH). Убедись, что на мастере уже переупакован тарбол (publish.sh) '
    + 'и задан NODE_DEPLOY_BASE_URL в business_settings.')) return;
  // НЕ «проглатывать» ошибку: раздельно ловим сеть и разбор JSON, проверяем HTTP-код
  // И j.status, и НИКОГДА не показываем «Готово» на неуспехе (раньше при 500/непонятном
  // теле j.msg был undefined → алертилось ложное «Готово»).
  let resp;
  try{
    resp = await fetch('/admin/api/nodes/update-agents',{
      method:'POST', headers:{'Content-Type':'application/json'},
    });
  }catch(e){ alert('❌ Ошибка сети: '+e.message); return; }
  let j;
  try{ j = await resp.json(); }
  catch(e){ alert('❌ Сервер вернул не-JSON (HTTP '+resp.status+'). Смотри: journalctl -u sihaadmin --since "2 min ago"'); return; }
  if(!resp.ok && !j.msg){
    alert('❌ Ошибка сервера (HTTP '+resp.status+'): '
      +(j.detail?JSON.stringify(j.detail):'см. journalctl -u sihaadmin')); return;
  }
  const r=j.result||{};
  const lines=(r.results||[]).map(x=>(x.ok?'✅ ':'❌ ')+(x.name||('#'+x.server_id))
      +(x.ok?'':' — '+(x.error||x.msg||'без деталей'))).join('\n');
  // Выключенные/безадресные ноды не трогаем — показываем отдельной строкой (не ошибка).
  const skip=(r.skipped||[]).map(x=>'⏭ '+(x.name||('#'+x.server_id))
      +' — '+(x.reason||'пропущен')).join('\n');
  // Беки (через exit) — отдельный блок с ДЕТАЛЬЮ ошибки (бек тянет тарбол с deploy-URL).
  const bekArr=(r.bek_results||[]);
  const bek=bekArr.map(x=>(x.ok?'✅ ':'❌ ')+'бек@'+(x.exit_name||('#'+x.exit_id))
      +(x.ok?'':' — '+(x.msg||'без деталей'))).join('\n');
  const bekFailed=bekArr.some(x=>!x.ok);
  const okStatus = (j.status==='ok');
  const head = (okStatus?'✅ ':'❌ ')+(j.msg||(okStatus?'Готово':'Не удалось (пустой ответ сервера)'));
  const hints =
      (j.flag_enabled===false
        ? '\n\n⚠ NODE_SSH_ENABLED выключен — включи в Админка → Файлы → business_settings.json и перезапусти sihaadmin.' : '')
    + (/NODE_DEPLOY_BASE_URL/.test(j.msg||'')
        ? '\n\n⚠ Задай NODE_DEPLOY_BASE_URL (URL раздачи мастера, напр. https://deploy.invalid/appaz-deploy/<ТОКЕН>) в business_settings.' : '')
    + (bekFailed
        ? '\n\n⚠ Бек не обновился. Агент бека обновляется РЕЛЕЕМ БАЙТОВ: exit отдаёт беку свой deploy/ по egress-ключу (бек НЕ ходит в HTTP). Если в ошибке «старый агент бека» — у бека ещё нет глагола recv-agent: задай NODE_BEK_DEPLOY_BASE_URL (deploy-домен бека) в business_settings для разового HTTP-перехода ИЛИ переподними бек (bootstrap) один раз, дальше релей заработает. Иначе проверь доступность бека с exit (ssh root@<bek>:22) и свежесть самого exit.' : '');
  alert(head+(lines?'\n\nНоды:\n'+lines:'')+(bek?'\n\nБеки (через exit):\n'+bek:'')+(skip?'\n\n'+skip:'')+hints);
}

// «Стабилизировать сеть» (вкладка Серверы): пин MAC шлюза permanent + neigh-лимиты v4/v6 +
// swap + ufw-логи off на ВСЕХ нодах + их беках (через exit). Против «шумных соседей» хостера
// (ND-флуд вытесняет шлюз → IPIP рвётся). Идемпотентно, IPv6 не трогаем. Сначала «Обновить агент».
async function stabilizeNet(dry){
  if(!dry && !await uiConfirm('Стабилизировать сеть на ВСЕХ нодах + их беках (живьём)?\n\n'
    + 'Пин MAC шлюза permanent + лимиты neigh-таблицы (v4 и v6) + swap-если-нет + ufw-логи off. '
    + 'Идемпотентно, IPv6 НЕ трогаем. Беки — через их exit. Требует свежий node-agent («Обновить агент»).')) return;
  let resp;
  try{ resp=await fetch('/admin/api/nodes/stabilize-net',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({dry_run:!!dry})}); }
  catch(e){ alert('❌ Ошибка сети: '+e.message); return; }
  let j; try{ j=await resp.json(); }
  catch(e){ alert('❌ Сервер вернул не-JSON (HTTP '+resp.status+'). journalctl -u sihaadmin'); return; }
  const r=j.result||{};
  const lines=(r.results||[]).map(x=>(x.ok?'✅ ':'❌ ')+(x.name||('#'+x.server_id))+(x.ok?'':' — '+(x.error||x.msg||''))).join('\n');
  const bek=(r.bek_results||[]).map(x=>(x.ok?'✅ ':'❌ ')+'бек@'+(x.exit_name||('#'+x.exit_id))+(x.ok?'':' — '+(x.msg||''))).join('\n');
  const okStatus=(j.status==='ok');
  const head=(okStatus?'✅ ':'❌ ')+(j.msg||(okStatus?'Готово':'Не удалось'));
  const hint=(j.flag_enabled===false?'\n\n⚠ NODE_SSH_ENABLED выключен — business_settings.json + restart sihaadmin.':'');
  alert(head+(lines?'\n\nНоды:\n'+lines:'')+(bek?'\n\nБеки (через exit):\n'+bek:'')+hint);
}

// Стабилизировать сеть ОДНОЙ ноды (карточки) — для проверки до прогона на всех.
async function stabilizeNetNode(id,dry){
  if(!dry && !await uiConfirm('Стабилизировать сеть этой ноды (живьём)?\n\nПин MAC шлюза permanent + лимиты neigh-таблицы (v4 и v6) + swap-если-нет + ufw-логи off. Идемпотентно, IPv6 НЕ трогаем.')) return;
  let j;
  try{ j=await(await fetch(`/admin/api/server/${id}/stabilize-net`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({dry_run:!!dry})})).json(); }
  catch(e){ toast('Сбой сети','err'); return; }
  const r=j.result||{};
  const rep=r.report?('\n\n── отчёт ноды ──\n'+r.report):'';
  const hint=(j.flag_enabled===false?'\n\n⚠ NODE_SSH_ENABLED выключен.':'');
  if(j.status==='ok') alert('✅ '+(j.msg||'Готово')+rep+hint); else alert('❌ '+(j.msg||'Ошибка')+rep+hint);
}

// Обслуживание бека ЧЕРЕЗ exit (карточка). Релей-exit из поля bek-relay-<id> (пусто = сама карточка).
function _bekRelayVia(id){ const el=document.getElementById('bek-relay-'+id); const v=el?(el.value||'').trim():''; return v?{via_exit_id:parseInt(v,10)}:{}; }
async function stabilizeNetBek(id,dry){
  const body=Object.assign({dry_run:!!dry}, _bekRelayVia(id));
  let j;
  try{ j=await(await fetch(`/admin/api/server/${id}/stabilize-net-bek`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json(); }
  catch(e){ toast('Сбой сети','err'); return; }
  if(j.status==='ok') alert('✅ '+(j.msg||'Готово')+(j.result&&j.result.msg?'\n\n'+j.result.msg:'')); else alert('❌ '+(j.msg||'Ошибка'));
}
async function updateAgentBek(id){
  const body=_bekRelayVia(id);
  let j;
  try{ j=await(await fetch(`/admin/api/server/${id}/update-agent-bek`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json(); }
  catch(e){ toast('Сбой сети','err'); return; }
  if(j.status==='ok') toast(j.msg||'Агент бека обновлён','ok',6000); else alert('❌ '+(j.msg||'Ошибка')+'\n\nАгент бека обновляется релеем байтов (exit отдаёт беку свой deploy/ по egress-ключу, без HTTP). Если «старый агент бека» — у бека ещё нет recv-agent: задай NODE_BEK_DEPLOY_BASE_URL в business_settings (разовый HTTP-переход) ИЛИ переподними бек один раз. Иначе проверь доступность бека с exit и свежесть самого exit.');
}

// «Egress: ключ для бека» (вкладка Серверы): показать СТРОКУ authorized_keys, которую
// владелец ставит на БЕК (мастер→exit→бек; IP бека заблокирован для мастера напрямую).
// Ключ деривится из SERVERS_FERNET_KEY — не генерим/храним. Приватный не показываем
// (его мастер сам кладёт на exit'ы при «Привязать бек»). Строка — в персистентной модалке.
async function egressKeyBek(){
  let j;
  try{ j=await(await fetch('/admin/api/egress-key')).json(); }
  catch(e){ toast('Ошибка сети: '+e.message,'err'); return; }
  if(j.status!=='ok'){ toast(j.msg||'Ошибка','err'); return; }
  const flagOff = j.via_exit_enabled===false
    ? '\n\n⚠ Флаг EGRESS_VIA_EXIT_ENABLED выключен — включи в Файлы → business_settings, когда бек готов.' : '';
  uiAlert('Egress через exit: строка для БЕКА.\n\nПоставь ЭТУ строку в /root/.ssh/authorized_keys '
    + 'бека (беку нужен node-agent.sh из appaz-тарбола). Так exit сможет настраивать бек, '
    + 'а мастер напрямую на бек не ходит (его IP заблокирован).\n\n'
    + j.bek_line + flagOff,
    {title:'Egress-ключ для бека', type:'ok'});
}

// «real_ip нод» (вкладка Серверы): пересобрать master-nginx real_ip (доверенные IP
// нод) + nginx -t + reload. Чтобы заход через ноду не ломал admin-whitelist. Авто-синк
// при добавлении/удалении сервера; эта кнопка — вручную. Гейт MASTER_REAL_IP_AUTOSYNC_ENABLED.
async function syncNodeRealIp(){
  if(!await uiConfirm('Пересобрать master-nginx real_ip из IP нод и сделать nginx reload?\n\n'
    + 'Доверит IP всех нод (set_real_ip_from), чтобы заход через ноду не ломал доступ в '
    + 'админку. nginx -t проверяется, при провале — ОТКАТ (nginx не трогается).\n'
    + 'Требует MASTER_REAL_IP_AUTOSYNC_ENABLED и бэкенд на мастере.'))return;
  let resp,j;
  try{ resp=await fetch('/admin/api/nodes/realip-sync',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({})}); }
  catch(e){ alert('❌ Ошибка сети: '+e.message); return; }
  try{ j=await resp.json(); }catch(e){ alert('❌ Сервер вернул не-JSON (HTTP '+resp.status+'). journalctl -u sihaadmin'); return; }
  const r=j.result||{}, ok=(j.status==='ok');
  alert((ok?'✅ ':'❌ ')+(j.msg||(ok?'Готово':'Ошибка'))
    +(r.count!=null?('\n\nДоверенных нод в real_ip: '+r.count):'')
    +(r.skipped?'\n\n⚠ MASTER_REAL_IP_AUTOSYNC_ENABLED выключен — включи в Файлы → business_settings и перезапусти sihaadmin.':''));
}

// «SSH-пароль» (вкладка Серверы): реально отключить вход по паролю на ВСЕХ нодах.
// dry=true → только проверка (audit-ssh: показать эффективный sshd -T + конкурентов);
// dry=false → починка (harden-ssh: нейтрализовать конкурирующий PasswordAuthentication
// yes + cloud-init off + sshd -t + reload + сверка sshd -T). Анти-локаут — в глаголе
// (нет ключа → не отключаем). Сначала «Обновить агент» (глаголы появляются на нодах).
async function hardenNodeSsh(dry){
  const msg = dry
    ? 'Проверить вход по паролю (sshd) на ВСЕХ нодах?\n\nТолько ЧТЕНИЕ (audit-ssh): покажет '
      + 'эффективное sshd -T по каждой ноде, ничего не меняет.'
    : 'ОТКЛЮЧИТЬ вход по паролю (sshd) на ВСЕХ нодах?\n\nharden-ssh нейтрализует '
      + 'конкурирующий PasswordAuthentication yes (напр. 50-cloud-init), запретит cloud-init '
      + 'вернуть его, проверит sshd -t и сверится с sshd -T. Защита от локаута: нода без '
      + 'SSH-ключа НЕ трогается. Убедись, что заходишь по КЛЮЧУ. Сначала должен быть прогнан '
      + '«Обновить агент».';
  if(!await uiConfirm(msg)) return;
  let resp;
  try{
    resp = await fetch('/admin/api/nodes/harden-ssh',{
      method:'POST', headers:{'Content-Type':'application/json'},
      body:JSON.stringify({dry_run:!!dry}),
    });
  }catch(e){ alert('❌ Ошибка сети: '+e.message); return; }
  let j;
  try{ j = await resp.json(); }
  catch(e){ alert('❌ Сервер вернул не-JSON (HTTP '+resp.status+'). journalctl -u sihaadmin'); return; }
  if(!resp.ok && !j.msg){
    alert('❌ Ошибка сервера (HTTP '+resp.status+'): '+(j.detail?JSON.stringify(j.detail):'см. journalctl -u sihaadmin')); return;
  }
  const r=j.result||{};
  // Пер-нода: эффективное passwordauth + что изменилось/ошибка.
  const lines=(r.results||[]).map(x=>{
    const pw = x.passwordauthentication ? (' pw='+x.passwordauthentication) : '';
    // socket-активация (audit): on = нода на ssh.socket → под нагрузкой даёт ECONNREFUSED,
    // лечится «SSH: закрыть пароль»; off = уже постоянный sshd.
    const sock = (x.ssh_socket_active===true) ? ' socket=on' : (x.ssh_socket_active===false ? ' socket=off' : '');
    // persist (harden): switched = перевели на постоянный sshd; skip = уже был постоянным.
    const persist = x.persistent_sshd ? (' persist='+x.persistent_sshd) : '';
    const ch = (x.changed===true) ? ' (изменено)' : '';
    return (x.ok?'✅ ':'❌ ')+(x.name||('#'+x.server_id))+pw+sock+persist+ch
      +(x.ok?'':' — '+(x.error||x.msg||'без деталей'));
  }).join('\n');
  const skip=(r.skipped||[]).map(x=>'⏭ '+(x.name||('#'+x.server_id))+' — '+(x.reason||'пропущен')).join('\n');
  const okStatus=(j.status==='ok');
  const head=(okStatus?'✅ ':'❌ ')+(j.msg||(okStatus?'Готово':'Не удалось'));
  const hints = (j.flag_enabled===false
    ? '\n\n⚠ NODE_SSH_ENABLED выключен — включи в Файлы → business_settings.json и перезапусти sihaadmin.' : '');
  alert(head+(lines?'\n\n'+lines:'')+(skip?'\n\n'+skip:'')+hints);
}
// Ручной пере-синк назначений («🧩 Пере-синк назначений»). НЕ ребаланс нагрузки:
// липкий резолв — прямые серверы отдаются всем, выбранный сервер пула
// сохраняется (существующих не двигает). Обычно ресинк идёт автоматически при
// сохранении тарифа/пула; кнопка — прогнать вручную после серии правок.
async function runGlobalResync(){
  if(!await uiConfirm('Пере-синхронизировать назначения серверов по всем тарифам?\n\n'
    + 'Прямые серверы тарифа отдаются всем устройствам, выбранный сервер пула '
    + 'сохраняется (перекидывания по нагрузке НЕ будет). Клиент провижинится на '
    + 'добавленные ноды и снимается с убранных. Это не ребаланс — существующие '
    + 'на своих серверах остаются.')) return;
  let j;
  try{
    j = await(await fetch('/admin/api/resync/run',{
      method:'POST',
      headers:{'Content-Type':'application/json'},
    })).json();
  }catch(e){ alert('Ошибка сети: '+e.message); return; }
  if(j.status!=='ok'){ alert(j.msg||'Ошибка'); return; }
  alert(j.msg || 'Пере-синк запущен в фоне. Прогресс — в логах sihaworker.');
}

async function deleteAccount(uid){
  // Sprint 3.B.fix10: два режима удаления.
  const choice = await uiPrompt(
    'Удалить аккаунт пользователя.\n\n' +
    'Введите цифру:\n' +
    '  1 — Обычное (soft): TG ID и bonus_given сохраняются, юзер не сможет\n' +
    '      получить welcome-бонусы повторно. Безопасно для прод.\n' +
    '  2 — Полное (hard): полное удаление из БД. При /start юзер заходит\n' +
    '      как НОВЫЙ. Для тестов / GDPR. Необратимо!\n' +
    '  отмена — закрыть.',
    '1'
  );
  if(choice !== '1' && choice !== '2') return;
  const hard = (choice === '2');
  if(hard && !await uiConfirm('Точно ПОЛНОСТЬЮ удалить user_id='+uid+'?\n\nВсе платежи, транзакции, история — стираются. Welcome-бонусы при /start выдадутся снова.\nЭто необратимо.'))return;
  const j=await(await fetch('/admin/api/user/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:uid, hard: hard})})).json();
  if(j.status==='ok'){closeModal();loadUsers();alert('Удалено ('+j.mode+'). Устройств снято: '+(j.removed_devices||0));}else alert(j.msg||'Ошибка');
}

async function chargebackBan(uid){
  if(!await uiConfirm('Забанить user_id='+uid+' по чарджбэку?\n\nВсе его hwid попадут в ЧС — любой заход в /sub с этих устройств (в т.ч. новый аккаунт того же клиента) будет заблокирован. Баланс НЕ трогаем.'))return;
  const j=await(await fetch('/admin/api/user/chargeback_ban',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:uid})})).json();
  if(j.status==='ok'){alert('Забанен. hwid в ЧС: '+(j.hwids_banned||0));openUserDetail(uid);}else alert(j.msg||'Ошибка');
}

async function chargebackUnban(uid){
  if(!await uiConfirm('Снять чарджбэк-бан с user_id='+uid+'?\n\nЕго hwid уберутся из ЧС, /sub снова начнёт отдавать подписку.'))return;
  const j=await(await fetch('/admin/api/user/chargeback_unban',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:uid})})).json();
  if(j.status==='ok'){alert('Бан снят. hwid убрано из ЧС: '+(j.hwids_removed||0));openUserDetail(uid);}else alert(j.msg||'Ошибка');
}

async function disputeUnfreeze(uid){
  if(!await uiConfirm('Разморозить user_id='+uid+'?\n\nЗаморозка ставится автоматически при споре (Platega Disputed). Снятие вручную применяй, когда спор разрешён вне обычного Confirmed (напр. Chargebacked, но банить не стали) или по просьбе клиента. VPN снова заработает, биллинг начнёт учитывать юзера.'))return;
  const j=await(await fetch('/admin/api/user/dispute_unfreeze',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:uid})})).json();
  if(j.status==='ok'){alert(j.was_frozen?'Разморожен.':'Аккаунт не был заморожен.');openUserDetail(uid);}else alert(j.msg||'Ошибка');
}

async function createPartnerCode(uid){
  const code=(await uiPrompt('Промокод партнёра (пусто = случайный, латиница A-Z и цифры 3-20):','')||'').trim();
  const j=await(await fetch('/admin/api/user/partner_code',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:uid,code:code})})).json();
  if(j.status==='ok')alert('Промокод создан: '+j.code+'\n\nАктивация даёт активировавшему бонус-подписку и делает его рефералом партнёра (10% с пополнений).');
  else alert(j.msg||'Ошибка');
}

async function setPartner(uid,enabled){
  const q=enabled?'Сделать user_id='+uid+' партнёром (блогером)?\n\nСможет создавать персональные промокоды и выводить реф-заработок в USDT.'
                 :'Снять партнёрский статус с user_id='+uid+'?';
  if(!await uiConfirm(q))return;
  const j=await(await fetch('/admin/api/user/set_partner',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:uid,enabled:enabled})})).json();
  if(j.status==='ok')openUserDetail(uid);else alert(j.msg||'Ошибка');
}

// A.2: тумблер «вне статистики» (test/family). Исключает из аналитики дашборда,
// не трогая биллинг. Мгновенно, без confirm (легко откатить обратной кнопкой).
async function setExcluded(uid,excluded){
  const j=await(await fetch('/admin/api/user/set_excluded',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:uid,excluded:excluded})})).json();
  if(j.status==='ok')openUserDetail(uid);else alert(j.msg||'Ошибка');
}

// Вход в ЛК юзера «глазами юзера» (имперсонизация). Требует пароль админа.
// Бэкенд отдаёт одноразовые ссылки + frameable (пустит ли CSP ЛК iframe с адреса
// админки). frameable → iframe (url) + «новая вкладка» по СВОЕЙ ссылке (url_tab:
// iframe потребляет свой токен). Не frameable → iframe НЕ создаём (сжёг бы токен
// впустую), показываем, что вписать в .env, и рабочую «новую вкладку».
async function impersonateUser(uid){
  const pw = await uiPrompt('Введите пароль администратора, чтобы войти в ЛК пользователя '+uid+' (вы сможете видеть и делать всё, что доступно ему):','',
                            {title:'Войти в ЛК пользователя', password:true});
  if(pw===null) return;
  let j;
  try{
    const r = await fetch('/admin/api/users/'+uid+'/impersonate',
      {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({password: pw})});
    j = await r.json();
  }catch(e){ await uiAlert('Ошибка сети — попробуйте позже', {type:'err'}); return; }
  if(!j || j.status!=='ok'){ await uiAlert((j&&j.msg)||'Не удалось войти', {type:'err'}); return; }
  openImpersonateModal(j, uid);
}
function closeImpersonateModal(){
  const o=document.getElementById('imp-modal'); if(o) o.remove();
}
function openImpersonateModal(j, uid){
  closeImpersonateModal();
  const url=j.url, frameable=(j.frameable!==false), tabUrl=frameable?(j.url_tab||''):url;
  const o=document.createElement('div');
  o.id='imp-modal';
  o.style.cssText='position:fixed;inset:0;z-index:9998;background:rgba(0,0,0,.75);display:flex;flex-direction:column;padding:16px;box-sizing:border-box';
  const bar=document.createElement('div');
  bar.style.cssText='display:flex;align-items:center;gap:10px;margin-bottom:10px;color:#e6e6e6;font-size:14px;font-weight:600;flex-wrap:wrap';
  bar.innerHTML='<span><i class="fa-solid fa-user-secret" style="color:#f59e0b;margin-right:6px"></i>ЛК пользователя '+esc(String(uid))+'</span>';
  const openTab=document.createElement('button');
  openTab.textContent='Открыть в новой вкладке';
  openTab.style.cssText='margin-left:auto;background:#2563eb;color:#fff;border:0;border-radius:8px;padding:6px 12px;font-size:13px;font-weight:600;cursor:pointer';
  // ссылка одноразовая: после клика гасим кнопку (повтор открыл бы «ссылка устарела»)
  const openTabOnce=function(){
    if(!tabUrl) return;
    try{ window.open(tabUrl,'_blank'); }catch(e){}
    openTab.disabled=true; openTab.textContent='Открыто в новой вкладке'; openTab.style.opacity='.6'; openTab.style.cursor='default';
  };
  openTab.onclick=openTabOnce;
  if(!tabUrl){ openTab.disabled=true; openTab.style.opacity='.6'; openTab.title='Обновите страницу админки'; }
  const closeBtn=document.createElement('button');
  closeBtn.textContent='Закрыть';
  closeBtn.style.cssText='background:#374151;color:#e6e6e6;border:0;border-radius:8px;padding:6px 12px;font-size:13px;font-weight:600;cursor:pointer';
  closeBtn.onclick=closeImpersonateModal;
  bar.appendChild(openTab); bar.appendChild(closeBtn);
  if(frameable){
    const frame=document.createElement('iframe');
    frame.src=url;
    frame.style.cssText='flex:1;width:100%;border:0;border-radius:12px;background:#0b1220';
    frame.setAttribute('allow','clipboard-write');
    o.appendChild(bar); o.appendChild(frame);
  } else {
    // ЛК не пускает iframe с этого адреса (CSP frame-ancestors) — объясняем, как включить
    const origin=String(j.admin_origin||location.origin);
    const box=document.createElement('div');
    box.style.cssText='margin:auto;max-width:560px;background:#111827;border:1px solid #374151;border-radius:12px;padding:20px;color:#e6e6e6;font-size:14px;line-height:1.5';
    box.innerHTML='<div style="font-weight:700;font-size:16px;margin-bottom:8px">Встроить ЛК в админку нельзя</div>'
      +'<div style="color:#9ca3af">ЛК не разрешает показывать себя внутри страницы с адреса '
      +'<b style="color:#e6e6e6">'+esc(origin)+'</b>. Чтобы ЛК открывался прямо здесь, добавьте в <code>.env</code> на мастере строку и перезапустите <code>sihaweb</code> и <code>sihaadmin</code>:</div>'
      +'<pre style="margin:10px 0;background:#0b1220;border-radius:8px;padding:10px;white-space:pre-wrap;word-break:break-all;color:#a7f3d0">ADMIN_IMPERSONATE_FRAME_ORIGIN='+esc(origin)+'</pre>'
      +'<div style="color:#9ca3af">А пока — откройте ЛК в новой вкладке (кнопка выше; ссылка одноразовая, действует 5 минут).</div>';
    o.appendChild(bar); o.appendChild(box);
  }
  o.addEventListener('click', function(e){ if(e.target===o) closeImpersonateModal(); });
  document.body.appendChild(o);
}

/* ---- ДОМЕНЫ (пул) ---- */
// ─── ТАРИФЫ ───
let plansItems=[];
// Цена тарифа для списка: подневный → «X.XX₽/день»; месячный (обход) → «от N₽/мес»
// (минимальный тир из сетки; пусто → «цена не задана»).
function _planPriceLabel(p){
  if(p.billing_period==='month'){
    const vals=Object.values(p.price_tiers||{}).map(Number).filter(v=>!isNaN(v));
    const m=vals.length?Math.min.apply(null,vals):null;
    return (m!=null)
      ? `от ${m.toFixed(0)}<span class="text-base text-gray-400">₽/мес</span>`
      : `<span class="text-base text-amber-400">цена не задана</span>`;
  }
  return `${p.price_per_day.toFixed(2)}<span class="text-base text-gray-400">₽/день</span>`;
}
async function loadPlans(){
  const j=await(await fetch('/admin/api/plans')).json();
  plansItems=j.items||[];
  const box=document.getElementById('plans-list');
  if(!plansItems.length){box.innerHTML='<div class="text-gray-500 text-center py-8">Тарифов нет — добавьте первый</div>';return;}
  box.innerHTML=plansItems.map(p=>`
    <div class="bg-gray-800 rounded-2xl p-4 border border-gray-700 ${p.is_active?'':'opacity-60'}">
      <div class="flex items-center justify-between gap-3 flex-wrap">
        <div class="min-w-0">
          <div class="font-bold text-base flex items-center gap-2 flex-wrap"><span class="text-xs text-gray-500 font-mono" title="ID тарифа">#${p.id}</span><span>${esc(p.name)}</span>
            <span class="text-xs px-2 py-0.5 rounded-full ${p.is_active?'bg-green-500/20 text-green-400':'bg-gray-700 text-gray-400'}">${p.is_active?'активен':'отключён'}</span>
            ${p.is_private ? '<span class="text-xs px-2 py-0.5 rounded-full bg-yellow-500/20 text-yellow-400" title="Приватный: виден только юзерам с явным grant"><i class="fa-solid fa-lock mr-1"></i>приватный</span>' : ''}
            ${p.billing_period==='month' ? '<span class="text-xs px-2 py-0.5 rounded-full bg-blue-500/20 text-blue-400" title="Помесячный (обход) тариф — цена по сетке за число пользователей"><i class="fa-solid fa-flag mr-1"></i>помесячно</span>' : ''}
            ${p.bonus_role ? '<span class="text-xs px-2 py-0.5 rounded-full bg-fuchsia-500/20 text-fuchsia-300" title="Бонусный тариф">🎁 '+(p.bonus_role==='welcome'?'приветственный':'промо')+(p.bonus_days?' · '+p.bonus_days+'д':'')+'</span>' : ''}
          </div>
          <div class="text-2xl font-bold text-green-400 mt-1">${_planPriceLabel(p)}</div>
          ${p.description?`<div class="text-xs text-gray-400 mt-1">${esc(p.description)}</div>`:''}
        </div>
        <div class="flex flex-col gap-1">
          <button onclick="openPlanModal(${p.id})" class="bg-blue-500/20 text-blue-400 hover:bg-blue-500/30 px-3 py-1.5 rounded-lg text-xs"><i class="fa-solid fa-pen-to-square mr-1"></i> Изменить</button>
          <button onclick="togglePlan(${p.id})" class="bg-gray-700 hover:bg-gray-600 px-3 py-1.5 rounded-lg text-xs"><i class="fa-solid fa-power-off mr-1"></i> ${p.is_active?'Откл.':'Вкл.'}</button>
          <button onclick="deletePlan(${p.id})" class="bg-red-600/20 text-red-400 hover:bg-red-600/30 px-3 py-1.5 rounded-lg text-xs"><i class="fa-solid fa-trash-can mr-1"></i> Удалить</button>
        </div>
      </div>
    </div>`).join('');
}
// ── Сетка цен помесячно {N: ₽/мес} — редактор строк в карточке тарифа ──
function _priceTierRowHtml(n,price,gb,inUse){
  // inUse=true → тир используют действующие подписки: номер тира readonly и БЕЗ
  // кнопки удаления (вместо неё замок с подсказкой). Серверная защита — в
  // api_plans_save (tiers_missing_for_devices); это UI-подсказка/предотвращение.
  const nLock = inUse ? ' readonly title="Используют действующие подписки — номер тира менять нельзя" style="max-width:80px;opacity:.7;cursor:not-allowed"' : ' style="max-width:80px"';
  const act = inUse
    ? `<span class="text-amber-400 px-1" title="Тир используют действующие подписки — удалить нельзя. Сначала переведите эти подписки."><i class="fa-solid fa-lock"></i></span>`
    : `<button type="button" onclick="this.closest('.price-tier-row').remove()" class="text-red-400 hover:text-red-300 px-1"><i class="fa-solid fa-xmark"></i></button>`;
  return `<div class="flex items-center gap-2 price-tier-row" data-inuse="${inUse?1:0}">
    <input type="number" min="1" step="1" value="${n}" class="inp pt-n"${nLock} placeholder="польз.">
    <span class="text-gray-500 text-xs">→</span>
    <input type="number" min="0" step="1" value="${price}" class="inp pt-price" style="max-width:100px" placeholder="₽/мес">
    <input type="number" min="0" step="0.5" value="${(gb==null||gb==='')?'':gb}" class="inp pt-gb" style="max-width:110px" placeholder="ГБ (опц.)">
    ${act}
  </div>`;
}
function renderPriceTiers(tiers,quotaTiers,usedTiers){
  const box=document.getElementById('plan-price-tiers');
  if(!box)return;
  box.innerHTML='';
  const q=(quotaTiers&&typeof quotaTiers==='object')?quotaTiers:{};
  const used=new Set((usedTiers||[]).map(Number));
  const entries=(tiers&&typeof tiers==='object')?Object.entries(tiers):[];
  entries.sort((a,b)=>parseInt(a[0])-parseInt(b[0]));
  for(const [n,price] of entries) box.insertAdjacentHTML('beforeend',_priceTierRowHtml(n,price,q[n],used.has(Number(n))));
}
function addPriceTierRow(){
  const box=document.getElementById('plan-price-tiers');
  if(box) box.insertAdjacentHTML('beforeend',_priceTierRowHtml('','','',false));
}
function collectPriceTiers(){
  const out={};
  document.querySelectorAll('#plan-price-tiers .price-tier-row').forEach(row=>{
    const n=parseInt(row.querySelector('.pt-n').value);
    const price=parseFloat(row.querySelector('.pt-price').value);
    if(Number.isInteger(n)&&n>=1&&!isNaN(price)&&price>=0) out[String(n)]=price;
  });
  return out;
}
function collectQuotaTiers(){
  // Пер-тир override квоты трафика (ГБ). Пусто/0 = использовать общую квоту тарифа.
  const out={};
  document.querySelectorAll('#plan-price-tiers .price-tier-row').forEach(row=>{
    const n=parseInt(row.querySelector('.pt-n').value);
    const gbEl=row.querySelector('.pt-gb');
    const gb=gbEl?parseFloat(gbEl.value):NaN;
    if(Number.isInteger(n)&&n>=1&&Number.isFinite(gb)&&gb>0) out[String(n)]=gb;
  });
  return out;
}
async function openPlanModal(id){
  const p=id?plansItems.find(x=>x.id===id):null;
  document.getElementById('plan-modal-title').innerText=p?'Изменить тариф':'Новый тариф';
  document.getElementById('plan-id').value=p?p.id:'';
  document.getElementById('plan-name').value=p?p.name:'';
  document.getElementById('plan-price').value=p?p.price_per_day.toFixed(2):'';
  document.getElementById('plan-desc').value=p?(p.description||''):'';
  document.getElementById('plan-announce').value=p?(p.announce||''):'';
  document.getElementById('plan-sort').value=p?p.sort_order:0;
  document.getElementById('plan-active').checked=p?p.is_active:true;
  document.getElementById('plan-private').checked=p?!!p.is_private:false;
  document.getElementById('plan-sub-format').value=p?(p.sub_format||'plain'):'plain';
  // 🎁 Бонусный тариф: роль + дни + селект приёмника (список тарифов, кроме самого себя).
  document.getElementById('plan-bonus-role').value=p?(p.bonus_role||''):'';
  document.getElementById('plan-bonus-days').value=(p&&p.bonus_days!=null)?p.bonus_days:'';
  const cvtSel=document.getElementById('plan-bonus-convert');
  // Приёмник — любой тариф. Подневный: после бонуса — подневной биллинг. Месячный: после
  // бонуса sihabypass спишет за месяц (или пауза, если нет денег / снят автопродление).
  cvtSel.innerHTML='<option value="">— не переходит —</option>'+plansItems.filter(x=>!p||x.id!==p.id).map(x=>`<option value="${x.id}">${esc(x.name)} (#${x.id})${x.billing_period==='month'?' · мес':''}</option>`).join('');
  cvtSel.value=(p&&p.bonus_convert_to_plan_id!=null)?String(p.bonus_convert_to_plan_id):'';
  // Phase 5: БС/обход-поля.
  document.getElementById('plan-billing-period').value=p?(p.billing_period||'day'):'day';
  document.getElementById('plan-quota-gb').value=(p&&p.data_quota_gb!=null)?p.data_quota_gb:'';
  document.getElementById('plan-device-slots').value=(p&&p.device_slots!=null)?p.device_slots:'';
  document.getElementById('plan-is-bypass').checked=p?!!p.is_bypass:false;
  document.getElementById('plan-cdn-standalone').checked=p?!!p.cdn_standalone:false;
  document.getElementById('plan-built-in-reserve').checked=p?!!p.built_in_reserve:false;
  document.getElementById('plan-cdn-testing').checked=p?!!p.cdn_testing:false;
  // Smart Routing: подгружаем список серверов/пулов и текущие bindings (+used_tiers).
  const [srvList, poolList] = await Promise.all([
    fetch('/admin/api/servers').then(r=>r.json()),
    fetch('/admin/api/pools').then(r=>r.json()),
  ]);
  const bindings = p ? await (await fetch('/admin/api/plan/'+p.id+'/bindings')).json() : {server_ids:[], pool_ids:[], used_tiers:[]};
  // Сетку цен рисуем ПОСЛЕ bindings — чтобы залочить используемые тиры (used_tiers).
  renderPriceTiers(p?p.price_tiers:null, p?p.quota_tiers:null, bindings.used_tiers||[]);
  const selSrv = new Set(bindings.server_ids || []);
  const selPool = new Set(bindings.pool_ids || []);
  const sBox = document.getElementById('plan-servers-cbx');
  const pBox = document.getElementById('plan-pools-cbx');
  // Fix: /admin/api/servers отдаёт {status, servers:[...]}; /admin/api/pools
  // отдаёт {status, items:[...]}. Раньше делали srvList.items || srvList,
  // и когда items не было, .filter крутили на весь объект — TypeError.
  // Теперь строго проверяем Array.isArray с фолбэком в оба поля + [].
  const _arr = (v) => Array.isArray(v) ? v : [];
  const srvsRaw = _arr(srvList?.servers).length ? _arr(srvList?.servers) : _arr(srvList?.items);
  const srvs = _arr(srvsRaw).filter(s => s && s.is_active);
  if(!srvs.length) sBox.innerHTML='<span class="text-gray-500 text-xs">Нет активных серверов</span>';
  else sBox.innerHTML = srvs.map(s=>`
    <label class="flex items-center gap-2 hover:bg-gray-800/60 rounded px-1 py-0.5 cursor-pointer">
      <input type="checkbox" data-srv="${s.id}" ${selSrv.has(s.id)?'checked':''} class="rounded">
      <span class="text-gray-200">${esc(s.name)}</span>
      <span class="text-[10px] text-gray-500 ml-auto">${esc(s.host||'')}</span>
    </label>`).join('');
  const pls = _arr(poolList?.items);
  if(!pls.length) pBox.innerHTML='<span class="text-gray-500 text-xs">Пулов ещё нет. Создай на вкладке «Пулы серверов».</span>';
  else pBox.innerHTML = pls.map(p2=>`
    <label class="flex items-center gap-2 hover:bg-gray-800/60 rounded px-1 py-0.5 cursor-pointer">
      <input type="checkbox" data-pool="${p2.id}" ${selPool.has(p2.id)?'checked':''} class="rounded">
      <span class="text-gray-200">${esc(p2.name)}</span>
      <span class="text-[10px] text-gray-500 ml-auto">${p2.server_count} серверов</span>
    </label>`).join('');
  showModal('plan-modal');
}
async function savePlan(){
  const srvIds = Array.from(document.querySelectorAll('#plan-servers-cbx input[data-srv]:checked')).map(el=>parseInt(el.getAttribute('data-srv'),10));
  const poolIds = Array.from(document.querySelectorAll('#plan-pools-cbx input[data-pool]:checked')).map(el=>parseInt(el.getAttribute('data-pool'),10));
  const billingPeriod=document.getElementById('plan-billing-period').value;
  const bonusRole=document.getElementById('plan-bonus-role').value||'';
  const priceTiers=collectPriceTiers();
  // Месячный (обход) тариф ИЛИ бонусный (во время бонуса — бесплатно): «Цена в день»
  // не обязательна → пустое поле = 0.
  let priceDay=parseFloat(document.getElementById('plan-price').value);
  if((billingPeriod==='month'||bonusRole)&&isNaN(priceDay)) priceDay=0;
  const body={
    id:document.getElementById('plan-id').value||null,
    name:document.getElementById('plan-name').value.trim(),
    price_per_day:priceDay,
    description:document.getElementById('plan-desc').value.trim(),
    announce:document.getElementById('plan-announce').value.trim(),
    sort_order:parseInt(document.getElementById('plan-sort').value)||0,
    is_active:document.getElementById('plan-active').checked,
    is_private:document.getElementById('plan-private').checked,
    sub_format:document.getElementById('plan-sub-format').value,
    billing_period:billingPeriod,
    is_bypass:document.getElementById('plan-is-bypass').checked,
    cdn_standalone:document.getElementById('plan-cdn-standalone').checked,
    built_in_reserve:document.getElementById('plan-built-in-reserve').checked,
    cdn_testing:document.getElementById('plan-cdn-testing').checked,
    data_quota_gb:parseFloat(document.getElementById('plan-quota-gb').value)||0,
    device_slots:parseInt(document.getElementById('plan-device-slots').value)||0,
    price_tiers:priceTiers,
    quota_tiers:collectQuotaTiers(),
    bonus_role:bonusRole,
    bonus_days:parseInt(document.getElementById('plan-bonus-days').value)||0,
    bonus_convert_to_plan_id:parseInt(document.getElementById('plan-bonus-convert').value)||0,
    server_ids:srvIds,
    pool_ids:poolIds,
  };
  if(!body.name){alert('Укажите название');return;}
  if(isNaN(body.price_per_day)){alert('Укажите цену за день (или переключите период на «Помесячно»)');return;}
  if(billingPeriod==='month'&&Object.keys(priceTiers).length===0){alert('Укажите сетку цен за месяц (хотя бы один тир)');return;}
  const j=await(await fetch('/admin/api/plans/save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json();
  if(j.status==='ok'){closeModal();loadPlans();}else alert(j.msg||'Ошибка');}
async function deletePlan(id){if(!await uiConfirm('Удалить тариф?'))return;
  const j=await(await fetch('/admin/api/plans/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id})})).json();
  if(j.status==='ok')loadPlans();else alert(j.msg||'Ошибка');}
async function togglePlan(id){
  const j=await(await fetch('/admin/api/plans/toggle',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id})})).json();
  if(j.status==='ok')loadPlans();else alert(j.msg||'Ошибка');}

// ─── ПЛАТЕЖИ ───
async function loadChargebackReviews(){
  const box = document.getElementById('chargeback-reviews-list');
  const badge = document.getElementById('cbrev-badge');
  if(!box) return;
  let j;
  try{ j = await (await fetch('/admin/api/chargeback_reviews')).json(); }
  catch(e){ box.innerHTML='<div class="text-red-400 text-sm py-2">Ошибка загрузки</div>'; return; }
  if(j.status!=='ok'){ box.innerHTML=''; return; }
  const items = j.items||[];
  if(badge){ if(items.length){ badge.textContent=items.length; badge.classList.remove('hidden'); } else badge.classList.add('hidden'); }
  if(!items.length){ box.innerHTML='<div class="text-gray-500 text-sm py-2">Заявок нет</div>'; return; }
  box.innerHTML = items.map(it=>{
    const name = esc(it.display_name || ('#'+it.user_id));
    const susp = it.fraud_suspected
      ? '<span class="text-red-400 text-xs">⚠️ похоже потрачено</span>'
      : '<span class="text-gray-400 text-xs">деньги на месте</span>';
    const banned = it.already_banned ? ' <span class="text-red-400 text-[10px]">(уже забанен)</span>' : '';
    return `<div class="bg-red-900/15 border border-red-500/50 rounded-xl p-3 flex items-center justify-between gap-2 flex-wrap">
      <div class="min-w-0">
        <div class="text-sm font-semibold"><button onclick="openUserDetail(${it.user_id})" class="text-blue-400 hover:underline">${name}</button> <span class="text-gray-500 font-mono text-xs">#${it.user_id}</span>${banned}</div>
        <div class="text-xs text-gray-400 mt-0.5">Отозвано <b class="text-red-300">${(it.amount||0).toFixed(2)}₽</b> · баланс после: ${(it.balance_after||0).toFixed(2)}₽ · ${susp}</div>
        <div class="text-[10px] text-gray-600">${esc(it.created||'')}</div>
      </div>
      <div class="flex gap-1 flex-shrink-0">
        <button onclick="decideChargeback(${it.id},'confirm')" class="text-xs bg-red-700/40 text-red-200 hover:bg-red-700/60 px-3 py-1.5 rounded-lg font-semibold"><i class="fa-solid fa-hand mr-1"></i>Подтвердить бан</button>
        <button onclick="decideChargeback(${it.id},'dismiss')" class="text-xs bg-gray-700 text-gray-300 hover:bg-gray-600 px-3 py-1.5 rounded-lg font-semibold">Отмена</button>
      </div></div>`;
  }).join('');
}

async function decideChargeback(reviewId, action){
  const msg = action==='confirm'
    ? 'Подтвердить чарджбэк-бан?\n\nЮзер будет забанен, все его hwid — в ЧС.'
    : 'Отклонить заявку без бана?';
  if(!await uiConfirm(msg)) return;
  const j = await(await fetch('/admin/api/chargeback_review/decide',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({review_id:reviewId, action:action})})).json();
  if(j.status==='ok'){
    if(action==='confirm') alert('Забанен. hwid в ЧС: '+(j.hwids_banned||0));
    loadChargebackReviews();
  } else alert(j.msg||'Ошибка');
}

async function loadPartnerWithdrawals(){
  const box = document.getElementById('partner-wd-list');
  const badge = document.getElementById('partner-wd-badge');
  if(!box) return;
  let j;
  try{ j = await (await fetch('/admin/api/partner/withdrawals')).json(); }
  catch(e){ box.innerHTML='<div class="text-red-400 text-sm py-2">Ошибка сети</div>'; return; }
  if(j.status!=='ok'){ box.innerHTML='<div class="text-red-400 text-sm py-2">'+esc(j.msg||'Ошибка')+'</div>'; if(badge)badge.classList.add('hidden'); return; }
  const items = j.withdrawals||[];
  if(badge){ if(items.length){ badge.textContent=items.length; badge.classList.remove('hidden'); } else badge.classList.add('hidden'); }
  if(!items.length){ box.innerHTML='<div class="text-gray-500 text-sm py-2">Заявок нет</div>'; return; }
  box.innerHTML = items.map(it=>{
    const name = esc(it.partner_name || ('#'+it.partner_id));
    const memo = it.memo ? ` · memo: <span class="font-mono">${esc(it.memo)}</span>` : '';
    return `<div class="bg-amber-900/15 border border-amber-500/50 rounded-xl p-3 flex items-center justify-between gap-2 flex-wrap">
      <div class="min-w-0">
        <div class="text-sm font-semibold"><button onclick="openUserDetail(${it.partner_id})" class="text-blue-400 hover:underline">${name}</button> <span class="text-gray-500 font-mono text-xs">#${it.partner_id}</span></div>
        <div class="text-xs text-gray-300 mt-0.5">На руки <b class="text-green-400">${it.net_usdt} USDT</b> <span class="text-gray-500">(с сейфа ${it.gross_usdt}, комиссия ${it.commission_usdt})</span> · <b>${esc(it.network)}</b></div>
        <div class="text-xs text-gray-400 mt-0.5 break-all">→ <span class="font-mono">${esc(it.address)}</span>${memo}</div>
        <div class="text-[10px] text-gray-600">${esc(it.created_at||'')}</div>
      </div>
      <div class="flex gap-1 flex-shrink-0">
        <button onclick="decidePartnerWithdrawal(${it.id},'paid')" class="text-xs bg-green-700/40 text-green-200 hover:bg-green-700/60 px-3 py-1.5 rounded-lg font-semibold"><i class="fa-solid fa-check mr-1"></i>Выплачено</button>
        <button onclick="decidePartnerWithdrawal(${it.id},'reject')" class="text-xs bg-gray-700 text-gray-300 hover:bg-gray-600 px-3 py-1.5 rounded-lg font-semibold">Отклонить</button>
      </div></div>`;
  }).join('');
}

async function decidePartnerWithdrawal(id, action){
  const msg = action==='paid'
    ? 'Отметить заявку ВЫПЛАЧЕННОЙ?\n\nСредства уже списаны с сейфа. Убедись, что перевёл USDT по реквизитам.'
    : 'Отклонить заявку? Средства вернутся в сейф партнёра (hold снят).';
  if(!await uiConfirm(msg)) return;
  let note = '';
  if(action==='reject'){ note = await uiPrompt('Причина отклонения (опционально):','') || ''; }
  const j = await(await fetch('/admin/api/partner/withdrawal_decision',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:id, action:action, note:note})})).json();
  if(j.status==='ok'){ loadPartnerWithdrawals(); } else alert(j.msg||'Ошибка');
}

async function loadPayments(){
  loadPartnerWithdrawals();
  loadChargebackReviews();
  const status = document.getElementById('pay-status-filter').value;
  // Поиск по ID транзакции/user_id — иначе список обрезан последними 100 и старый
  // платёж выглядит «отсутствующим в админке».
  const q = (document.getElementById('pay-search')||{}).value || '';
  const j = await (await fetch('/admin/api/payments?status='+encodeURIComponent(status)
                   + (q.trim() ? '&q='+encodeURIComponent(q.trim())+'&limit=200' : ''))).json();
  if (j.status !== 'ok') return;
  const commission = j.refund_commission_percent || 25;

  // Запросы на возврат
  const reqBox = document.getElementById('refund-requests-list');
  if (!(j.refund_requests||[]).length) {
    reqBox.innerHTML = '<div class="text-gray-500 text-sm py-2">Открытых запросов нет</div>';
  } else {
    reqBox.innerHTML = j.refund_requests.map(r => {
      const gross = parseFloat((r.amount||'').replace('₽','').replace(',','.')) || 0;
      const com = (gross * commission / 100).toFixed(2);
      const net = (gross - com).toFixed(2);
      const name = esc(r.display_name || (r.username ? '@'+r.username : '#'+r.user_id));
      const lowBal = r.balance_main < gross;
      // П.9: risk-цвет с бэкенда. Fallback на lowBal если сервер старый.
      const risk = r.risk_color || (lowBal ? 'red' : 'yellow');
      const riskReason = esc(r.risk_reason || '');
      const borderCls = risk==='green'?'border-green-500/50'
                      : risk==='red'?'border-red-500/60'
                      : 'border-yellow-500/40';
      const bgCls     = risk==='green'?'bg-green-900/10'
                      : risk==='red'?'bg-red-900/15'
                      : 'bg-gray-800';
      const amountCls = risk==='green'?'text-green-400'
                      : risk==='red'?'text-red-400'
                      : 'text-yellow-400';
      const badgeCls  = risk==='green'?'bg-green-500/20 text-green-300'
                      : risk==='red'?'bg-red-500/20 text-red-300'
                      : 'bg-yellow-500/20 text-yellow-300';
      const badgeIcon = risk==='green'?'fa-shield-halved'
                      : risk==='red'?'fa-triangle-exclamation'
                      : 'fa-circle-question';
      const badgeText = risk==='green'?'нормально'
                      : risk==='red'?'высокий риск'
                      : 'внимание';
      return `<div class="rounded-2xl p-3 border ${borderCls} ${bgCls}">
        <div class="flex justify-between items-start gap-3 flex-wrap">
          <div class="min-w-0">
            <div class="flex items-center gap-2 flex-wrap">
              <div class="font-bold">${name} <span class="text-gray-400 text-xs font-mono">ID ${r.user_id}</span></div>
              <span class="text-[10px] uppercase tracking-wide px-1.5 py-0.5 rounded ${badgeCls}" title="${riskReason}"><i class="fa-solid ${badgeIcon} mr-1"></i>${badgeText}</span>
            </div>
            <div class="text-xs text-gray-500">Подал: ${esc(r.created)}</div>
            <div class="text-sm text-gray-300 mt-1">${esc(r.reason||'—')}</div>
            <div class="text-xs text-gray-400 mt-1">Основной баланс: ${r.balance_main.toFixed(2)}₽ · <span class="text-gray-500">${riskReason}</span></div>
            <button onclick="toggleRefundDetails(${r.id})" class="text-xs text-blue-400 hover:text-blue-300 mt-2"><i class="fa-solid fa-clock-rotate-left mr-1"></i>Показать историю</button>
          </div>
          <div class="text-right flex-shrink-0">
            <div class="text-xl font-bold ${amountCls}">${gross.toFixed(2)}₽</div>
            <div class="text-xs text-gray-500">→ ${net}₽ (комиссия ${com}₽)</div>
            <div class="mt-2 flex gap-1 justify-end">
              <button onclick="refundDecision(${r.id}, 'approve')" class="text-xs bg-green-600/20 text-green-400 hover:bg-green-600/30 px-3 py-1 rounded-lg font-semibold" ${lowBal?'disabled style="opacity:.5"':''}>Одобрить</button>
              <button onclick="refundDecision(${r.id}, 'reject')" class="text-xs bg-red-600/20 text-red-400 hover:bg-red-600/30 px-3 py-1 rounded-lg font-semibold">Отклонить</button>
            </div>
          </div>
        </div>
        <div id="refund-details-${r.id}" class="hidden mt-3 pt-3 border-t border-gray-700/50">
          <div class="text-xs text-gray-500 text-center py-2">Загрузка...</div>
        </div>
      </div>`;
    }).join('');
  }

  // Список платежей
  const box = document.getElementById('payments-list');
  if (!(j.items||[]).length) {
    box.innerHTML = '<div class="text-gray-500 text-sm py-2">Платежей нет</div>';
  } else {
    box.innerHTML = j.items.map(p => {
      const color = p.status==='confirmed'?'text-green-400':p.status==='canceled'||p.status==='chargebacked'?'text-red-400':'text-yellow-400';
      const name = p.username ? '@'+esc(p.username) : '—';
      const checkBtn = p.status==='pending'
        ? `<button onclick="checkPaymentStatus(${p.id})" class="text-xs bg-blue-500/20 text-blue-400 hover:bg-blue-500/30 px-2 py-1 rounded-lg mt-1"><i class="fa-solid fa-rotate mr-1"></i>Проверить</button>`
        : '';
      return `<div class="bg-gray-800 rounded-xl p-3 border border-gray-700 flex justify-between items-center gap-3 flex-wrap">
        <div class="min-w-0">
          <div class="font-semibold text-sm">${name} <span class="text-gray-500 text-xs font-mono">${p.user_id}</span></div>
          <div class="text-xs text-gray-500 font-mono">${esc(p.provider_payment_id||'')}</div>
          <div class="text-xs text-gray-500">${esc(p.created)}${p.completed?' → '+esc(p.completed):''}</div>
        </div>
        <div class="text-right">
          <div class="text-lg font-bold">${p.amount.toFixed(2)} <span class="text-xs text-gray-400">${p.currency}</span></div>
          <div class="text-xs ${color} uppercase font-semibold">${p.status}</div>
          ${checkBtn}
        </div>
      </div>`;
    }).join('');
  }
}

// ─────────── Способы оплаты (реестр метод×провайдер) ───────────
// Источник — core/payment_methods.json (тот же файл правится в Файлы →
// payment_methods.json). Строка = способ: эмодзи, название, провайдер, код
// способа У ПРОВАЙДЕРА, вкл/выкл, порядок (= порядок кнопок у клиента).
let PM_PROVIDERS = ['platega','lava'];
let PM_CODES = {};

async function loadPayMethods(){
  const box = document.getElementById('paymethods-rows');
  if (!box) return;
  try {
    const j = await (await fetch('/admin/api/payment-methods')).json();
    if (j.status !== 'ok') { box.innerHTML = '<div class="text-red-400 text-sm py-2">'+esc(j.msg||'Ошибка загрузки')+'</div>'; return; }
    PM_PROVIDERS = j.providers || PM_PROVIDERS;
    PM_CODES = j.codes || {};
    const pick = document.getElementById('pm-picker');
    if (pick) pick.value = j.picker_users || '';
    renderPayMethods(j.methods || []);
  } catch(e) {
    box.innerHTML = '<div class="text-red-400 text-sm py-2">Ошибка загрузки: '+esc(e)+'</div>';
  }
}

function renderPayMethods(rows){
  const box = document.getElementById('paymethods-rows');
  if (!box) return;
  if (!rows.length) {
    box.innerHTML = '<div class="text-gray-500 text-sm py-2">Способов нет — клиент не выбирает способ, его предложит форма провайдера. Нажмите «Добавить способ».</div>';
    return;
  }
  box.innerHTML = rows.map((r,i) => payMethodRowHtml(r,i)).join('');
}

function payMethodRowHtml(r, i){
  const prov = String(r.provider||'platega');
  const codes = PM_CODES[prov] || [];
  const codeHint = codes.map(c => esc(c.code)+'='+esc(c.title)).join(' · ');
  const provOpts = PM_PROVIDERS.map(p => '<option value="'+esc(p)+'"'+(p===prov?' selected':'')+'>'+esc(p)+'</option>').join('');
  const dl = codes.map(c => '<option value="'+esc(c.code)+'">'+esc(c.title)+'</option>').join('');
  return '<div class="pm-row bg-gray-900/60 rounded-xl p-2 border border-gray-700" data-i="'+i+'">'
    + '<div class="flex items-center gap-2 flex-wrap">'
    + '<label class="flex items-center gap-1 text-xs text-gray-400" title="Снять — способ скрыт от клиентов, настройка сохранена"><input type="checkbox" class="pm-enabled accent-emerald-500"'+(r.enabled===false?'':' checked')+'> вкл</label>'
    + '<input class="pm-emoji bg-gray-800 border border-gray-700 rounded-lg px-2 py-1.5 text-sm w-14 text-center" value="'+esc(r.emoji||'')+'" placeholder="⚡" title="Эмодзи на кнопке">'
    + '<input type="hidden" class="pm-icon" value="'+esc(r.icon||'')+'">'
    + (r.icon ? '<img src="'+esc(r.icon)+'" alt="" class="h-7 w-auto max-w-[64px] object-contain rounded bg-gray-800 px-1">' : '')
    + '<label class="cursor-pointer text-xs bg-gray-800 border border-gray-700 hover:border-gray-500 rounded-lg px-2 py-1.5" title="Картинка на кнопке (png/gif/webp/svg, до 512 КБ). Задана — показывается вместо эмодзи.">'
    + '<i class="fa-solid fa-image mr-1"></i>' + (r.icon ? 'заменить' : 'картинка')
    + '<input type="file" accept="image/*" class="hidden" onchange="pmUploadIcon(this)"></label>'
    + (r.icon ? '<button onclick="pmClearIcon(this)" class="text-gray-400 hover:text-red-300 px-1 text-xs" title="Убрать картинку — вернётся эмодзи">×</button>' : '')
    + '<input class="pm-title bg-gray-800 border border-gray-700 rounded-lg px-2 py-1.5 text-sm w-44" value="'+esc(r.title||'')+'" placeholder="Название для клиента">'
    + '<input class="pm-id bg-gray-800 border border-gray-700 rounded-lg px-2 py-1.5 text-sm w-28" value="'+esc(r.id||'')+'" placeholder="id (sbp)" title="Внутренний ключ: a-z, 0-9, _ -. Менять не нужно.">'
    + '<select class="pm-provider bg-gray-800 border border-gray-700 rounded-lg px-2 py-1.5 text-sm" onchange="onPayMethodProvider(this)" title="Кто принимает платёж">'+provOpts+'</select>'
    + '<input class="pm-code bg-gray-800 border border-gray-700 rounded-lg px-2 py-1.5 text-sm w-28" value="'+esc(r.code==null?'':r.code)+'" placeholder="код" list="pm-codes-'+i+'" title="Код способа у провайдера">'
    + '<datalist id="pm-codes-'+i+'">'+dl+'</datalist>'
    + '<button onclick="movePayMethod(this,-1)" class="text-gray-400 hover:text-white px-2" title="Выше"><i class="fa-solid fa-arrow-up"></i></button>'
    + '<button onclick="movePayMethod(this,1)" class="text-gray-400 hover:text-white px-2" title="Ниже"><i class="fa-solid fa-arrow-down"></i></button>'
    + '<button onclick="this.closest(\'.pm-row\').remove()" class="text-red-400 hover:text-red-300 px-2" title="Удалить способ"><i class="fa-solid fa-trash"></i></button>'
    + '</div>'
    + (codeHint ? '<div class="pm-hint text-[11px] text-gray-500 mt-1 ml-1">коды '+esc(prov)+': '+codeHint+'</div>' : '')
    + '</div>';
}

function onPayMethodProvider(sel){
  // Сменил провайдера → подставляем его код для ТОГО ЖЕ способа (по id/названию),
  // иначе остался бы код прежнего провайдера (у Platega числа, у LAVA слова).
  const row = sel.closest('.pm-row');
  const prov = sel.value;
  const codes = PM_CODES[prov] || [];
  const mid = (row.querySelector('.pm-id').value||'').trim().toLowerCase();
  const title = (row.querySelector('.pm-title').value||'').trim().toLowerCase();
  const hit = codes.find(c => String(c.code).toLowerCase() === mid)
           || codes.find(c => String(c.title).toLowerCase() === title)
           || codes.find(c => mid && String(c.code).toLowerCase().includes(mid));
  if (hit) row.querySelector('.pm-code').value = hit.code;
  const hint = row.querySelector('.pm-hint');
  const text = codes.length ? ('коды '+prov+': '+codes.map(c=>c.code+'='+c.title).join(' · ')) : '';
  if (hint) hint.textContent = text;
  // datalist подсказок тоже под нового провайдера
  const dl = row.querySelector('datalist');
  if (dl) dl.innerHTML = codes.map(c => '<option value="'+esc(c.code)+'">'+esc(c.title)+'</option>').join('');
}

function addPayMethodRow(){
  const box = document.getElementById('paymethods-rows');
  if (!box) return;
  if (!box.querySelector('.pm-row')) box.innerHTML = '';
  const i = box.querySelectorAll('.pm-row').length;
  box.insertAdjacentHTML('beforeend', payMethodRowHtml({provider: PM_PROVIDERS[0]||'platega', enabled: true}, i));
}

function movePayMethod(btn, dir){
  const row = btn.closest('.pm-row');
  const sib = dir < 0 ? row.previousElementSibling : row.nextElementSibling;
  if (!sib || !sib.classList.contains('pm-row')) return;
  if (dir < 0) sib.before(row); else sib.after(row);
}

function pmUploadIcon(input){
  const file = input.files && input.files[0]; if (!file) return;
  if (file.size > 512*1024) { toast('Файл больше 512 КБ', 'error'); return; }
  const row = input.closest('.pm-row');
  const reader = new FileReader();
  reader.onload = async function(){
    try{
      // Тот же загрузчик, что у картинок лендинга: base64 → /media/<раздел>/<файл>.
      const j = await (await fetch('/admin/api/landing/upload', {method:'POST',
        headers:{'Content-Type':'application/json'},
        body: JSON.stringify({mime: file.type, data_base64: reader.result, kind: 'pay'})})).json();
      if (j.status === 'ok' && j.url) {
        const rows = collectPayMethods();
        const i = Number(row.dataset.i);
        if (rows[i]) { rows[i].icon = j.url; renderPayMethods(rows); }
      } else toast(j.msg || 'Ошибка загрузки', 'error');
    } catch(e){ toast('Сбой сети при загрузке', 'error'); }
  };
  reader.readAsDataURL(file);
}

function pmClearIcon(btn){
  const row = btn.closest('.pm-row');
  const rows = collectPayMethods();
  const i = Number(row.dataset.i);
  if (rows[i]) { rows[i].icon = ''; renderPayMethods(rows); }
}

function collectPayMethods(){
  return Array.from(document.querySelectorAll('#paymethods-rows .pm-row')).map(row => ({
    id: (row.querySelector('.pm-id').value||'').trim().toLowerCase(),
    title: (row.querySelector('.pm-title').value||'').trim(),
    emoji: (row.querySelector('.pm-emoji').value||'').trim(),
    icon: (row.querySelector('.pm-icon').value||'').trim(),
    provider: row.querySelector('.pm-provider').value,
    code: (row.querySelector('.pm-code').value||'').trim(),
    enabled: row.querySelector('.pm-enabled').checked,
  }));
}

async function savePayMethods(){
  const methods = collectPayMethods();
  const bad = methods.filter(m => !m.id || !m.title || !m.code);
  if (bad.length) { toast('Заполните id, название и код у всех способов', 'error'); return; }
  const j = await (await fetch('/admin/api/payment-methods', {
    method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({methods: methods}),
  })).json();
  if (j.status !== 'ok') { toast(j.msg || 'Ошибка сохранения', 'error'); return; }
  renderPayMethods(j.methods || []);
  toast('Способы оплаты сохранены'+(j.dropped ? ' (не прошли проверку: '+j.dropped+')' : ''),
        j.dropped ? 'error' : 'success');
}

async function savePayPicker(){
  const users = (document.getElementById('pm-picker')||{}).value || '';
  const j = await (await fetch('/admin/api/payment-methods/picker', {
    method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({users: users}),
  })).json();
  if (j.status !== 'ok') { toast(j.msg || 'Ошибка', 'error'); return; }
  toast(j.picker_users ? ('Выбор способа показывается: '+j.picker_users) : 'Выбор способа скрыт у всех');
}


async function checkPaymentStatus(id){
  const j = await (await fetch('/admin/api/payments/check_status', {
    method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({id: id}),
  })).json();
  alert(j.msg || (j.status==='ok'?'OK':'Ошибка'));
  if (j.status==='ok') loadPayments();
}

async function syncAllPendingPayments(){
  if (!await uiConfirm('Опросить Platega по всем pending платежам? Подтверждённые получат начисление.')) return;
  const j = await (await fetch('/admin/api/payments/sync_all_pending', {
    method:'POST', headers:{'Content-Type':'application/json'}, body: '{}',
  })).json();
  alert(j.msg || (j.status==='ok'?'OK':'Ошибка'));
  if (j.status==='ok') loadPayments();
}

async function refundDecision(reqId, decision){
  if (decision === 'approve' && !await uiConfirm('Одобрить возврат? Деньги спишутся с основного баланса юзера.')) return;
  if (decision === 'reject' && !await uiConfirm('Отклонить запрос?')) return;
  const j = await (await fetch('/admin/api/payments/refund_decision', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({request_id: reqId, decision: decision}),
  })).json();
  alert(j.msg || (j.status==='ok' ? 'OK' : 'Ошибка'));
  if (j.status === 'ok') loadPayments();
}

// П.9: expandable-детали refund-запроса — user card + история транзакций +
// последние confirmed платежи для наглядной проверки соответствия суммы.
async function toggleRefundDetails(reqId){
  const box = document.getElementById('refund-details-'+reqId);
  if (!box) return;
  if (!box.classList.contains('hidden')){
    box.classList.add('hidden');
    return;
  }
  box.classList.remove('hidden');
  box.innerHTML = '<div class="text-xs text-gray-500 text-center py-2">Загрузка...</div>';
  let j;
  try{ j = await (await fetch('/admin/api/refund/'+reqId+'/details')).json(); }
  catch(e){ box.innerHTML = '<div class="text-xs text-red-400 py-2">Ошибка сети</div>'; return; }
  if (j.status !== 'ok'){ box.innerHTML = '<div class="text-xs text-red-400 py-2">'+esc(j.msg||'Ошибка')+'</div>'; return; }
  const u = j.user || {};
  const hist = j.history || [];
  const pays = j.confirmed_payments || [];
  const refund_amt = (j.refund && j.refund.amount_num) || 0;

  // Тип транзакции → цвет + подпись.
  const typeLabel = t => ({
    income: ['Пополнение', 'text-green-400'],
    charge: ['Списание', 'text-yellow-400'],
    refund_request: ['Запрос возврата', 'text-yellow-300'],
    refund_approved: ['Возврат одобрен', 'text-green-400'],
    refund_rejected: ['Возврат отклонён', 'text-red-400'],
    action: ['Действие', 'text-gray-400'],
    bonus: ['Бонус', 'text-purple-400'],
  })[t] || [t, 'text-gray-400'];

  const histHtml = hist.length
    ? '<div class="space-y-1">' + hist.map(h => {
        const [lbl, cls] = typeLabel(h.type);
        return '<div class="flex items-center justify-between gap-2 text-xs py-1 border-b border-gray-700/30 last:border-0">'
             +   '<div class="min-w-0 flex-1">'
             +     '<div class="'+cls+' font-semibold">'+esc(lbl)+' · <span class="text-gray-400 font-normal">'+esc(h.title||'')+'</span></div>'
             +     '<div class="text-gray-500 truncate" title="'+esc(h.description||'')+'">'+esc(h.description||'')+'</div>'
             +   '</div>'
             +   '<div class="text-right whitespace-nowrap">'
             +     '<div class="font-mono">'+esc(h.amount||'')+'</div>'
             +     '<div class="text-gray-500 text-[10px]">'+esc(h.created)+'</div>'
             +   '</div>'
             + '</div>';
      }).join('') + '</div>'
    : '<div class="text-gray-500 text-xs py-2 text-center">Нет транзакций</div>';

  const paysHtml = pays.length
    ? '<div class="space-y-1">' + pays.map(p => {
        const matches = Math.abs(p.amount - refund_amt) < 0.01;
        return '<div class="flex items-center justify-between gap-2 text-xs py-1 border-b border-gray-700/30 last:border-0'
             +   (matches ? ' bg-green-900/20 rounded px-1' : '') + '">'
             +   '<div class="min-w-0 flex-1">'
             +     '<div class="text-green-400 font-semibold">Пополнение через '+esc(p.provider||'')+' '
             +     (matches?'<span class="text-[10px] bg-green-500/30 text-green-200 px-1 rounded ml-1">= сумма возврата</span>':'')
             +     '</div>'
             +     '<div class="text-gray-500 font-mono truncate">'+esc(p.provider_payment_id||'')+'</div>'
             +   '</div>'
             +   '<div class="text-right whitespace-nowrap">'
             +     '<div class="font-mono text-green-400">+'+p.amount.toFixed(2)+' ₽</div>'
             +     '<div class="text-gray-500 text-[10px]">'+esc(p.completed||'—')+'</div>'
             +   '</div>'
             + '</div>';
      }).join('') + '</div>'
    : '<div class="text-gray-500 text-xs py-2 text-center">Нет подтверждённых пополнений</div>';

  box.innerHTML =
      '<div class="grid grid-cols-1 md:grid-cols-3 gap-3">'
    +   '<div>'
    +     '<div class="text-xs font-semibold text-gray-400 mb-2"><i class="fa-solid fa-user mr-1"></i> Юзер</div>'
    +     '<div class="text-sm"><span class="text-gray-500">Имя:</span> '+esc(u.display_name||'—')+'</div>'
    +     '<div class="text-sm"><span class="text-gray-500">Балансы:</span> '+ (u.balance_main||0).toFixed(2) +' ₽ · <span class="text-purple-400">'+ (u.balance_bonus||0).toFixed(2) +' ₽</span></div>'
    +     '<div class="text-sm"><span class="text-gray-500">Регистрация:</span> '+esc(u.reg_date||'—')+'</div>'
    +   '</div>'
    +   '<div>'
    +     '<div class="text-xs font-semibold text-gray-400 mb-2"><i class="fa-solid fa-arrow-trend-up mr-1"></i> Последние пополнения (10)</div>'
    +     paysHtml
    +   '</div>'
    +   '<div>'
    +     '<div class="text-xs font-semibold text-gray-400 mb-2"><i class="fa-solid fa-clock-rotate-left mr-1"></i> История транзакций (20)</div>'
    +     histHtml
    +   '</div>'
    + '</div>';
}

// ─── ТРАФИК ───
async function loadTraffic(){
  const scope = document.getElementById('tr-scope').value;
  const period = document.getElementById('tr-period').value;
  const uid = document.getElementById('tr-user-id');
  const fromInp = document.getElementById('tr-from');
  const toInp = document.getElementById('tr-to');
  uid.classList.toggle('hidden', scope !== 'user');
  fromInp.classList.toggle('hidden', period !== 'custom');
  toInp.classList.toggle('hidden', period !== 'custom');

  const qs = new URLSearchParams({scope, period});
  if (scope === 'user' && uid.value) qs.set('user_id', uid.value);
  if (period === 'custom') {
    if (fromInp.value) qs.set('custom_from', fromInp.value);
    if (toInp.value) qs.set('custom_to', toInp.value);
  }
  const j = await (await fetch('/admin/api/traffic?' + qs.toString())).json();
  if (j.status !== 'ok') {
    document.getElementById('tr-result').innerHTML = '<div class="text-red-400 text-center py-4">Ошибка</div>';
    return;
  }
  const box = document.getElementById('tr-result');
  if (scope === 'top') {
    if (!(j.top || []).length) {
      box.innerHTML = '<div class="text-gray-500 text-center py-4">Снимков трафика за период нет</div>';
      return;
    }
    box.innerHTML = '<div class="bg-gray-800 rounded-2xl border border-gray-700 overflow-hidden"><table class="w-full text-sm"><thead class="bg-gray-900/50 text-gray-400 text-xs uppercase tracking-wider"><tr><th class="text-left px-4 py-2">#</th><th class="text-left px-4 py-2">Юзер</th><th class="text-right px-4 py-2">Трафик</th></tr></thead><tbody>' +
      j.top.map((t, i) => `<tr class="border-t border-gray-700/50"><td class="px-4 py-2 text-gray-500">${i+1}</td><td class="px-4 py-2"><span class="font-semibold">${esc(t.username)}</span> <span class="text-xs text-gray-500 font-mono ml-1">${t.user_id}</span></td><td class="px-4 py-2 text-right text-cyan-300 font-bold">${esc(t.total_human)}</td></tr>`).join('')
      + '</tbody></table></div>';
    return;
  }
  if (scope === 'user') {
    let html = `<div class="bg-gray-800 rounded-2xl p-4 border border-gray-700"><div class="text-2xl font-bold text-cyan-300">${esc(j.total_human || '0 Б')}</div><div class="text-xs text-gray-500 mt-1">всего за период (↓ ${esc(_fmtBytesAdm(j.down))} · ↑ ${esc(_fmtBytesAdm(j.up))})</div></div>`;
    if ((j.devices || []).length) {
      html += '<div class="bg-gray-800 rounded-2xl border border-gray-700 overflow-hidden mt-3"><table class="w-full text-sm"><thead class="bg-gray-900/50 text-gray-400 text-xs uppercase tracking-wider"><tr><th class="text-left px-4 py-2">Устройство</th><th class="text-right px-4 py-2">Трафик</th></tr></thead><tbody>' +
        j.devices.map(d => `<tr class="border-t border-gray-700/50"><td class="px-4 py-2"><span class="font-semibold">${esc(d.short_id || '—')}</span> <span class="text-gray-400">${esc(d.name || '')}</span> <span class="text-xs text-gray-500 ml-1">${esc(d.os || '')}</span></td><td class="px-4 py-2 text-right text-cyan-300 font-semibold">${esc(d.total_human)}</td></tr>`).join('')
        + '</tbody></table></div>';
    } else {
      html += '<div class="text-gray-500 text-center py-4 mt-3">Устройств у юзера нет</div>';
    }
    box.innerHTML = html;
    return;
  }
}
function _fmtBytesAdm(n) {
  if (!n) return '0 Б';
  if (n < 1024) return Math.round(n) + ' Б';
  const units = ['КБ','МБ','ГБ','ТБ']; let v = n / 1024; let i = 0;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
  return (v >= 100 ? v.toFixed(0) : v.toFixed(1)) + ' ' + units[i];
}

async function loadDomains(){
  const j=await(await fetch('/admin/api/domains')).json(); domainItems=j.items||[];
  const box=document.getElementById('domains-list');
  if(!domainItems.length){box.innerHTML='<div class="text-gray-500 text-center py-8">Пул пуст. Добавьте домены, чтобы назначать их inbound-ам.</div>';return;}
  box.innerHTML=domainItems.map(d=>{
    const dot=d.is_active?'bg-green-500':'bg-gray-600';
    const portTxt=d.port?(':'+d.port):'';
    return `<div class="bg-gray-800 rounded-2xl p-4 border border-gray-700 flex items-center justify-between gap-3">
      <div class="min-w-0"><div class="font-bold flex items-center gap-2"><span class="w-2.5 h-2.5 rounded-full ${dot}"></span> ${esc(d.host)}${portTxt}</div>
      <div class="text-xs text-gray-500 mt-1">${d.is_active?'активен':'выключен'}${d.label?' · '+esc(d.label):''}</div></div>
      <div class="flex items-center gap-2 flex-shrink-0">
        <button onclick="toggleDomain(${d.id})" class="bg-gray-700 hover:bg-gray-600 w-9 h-9 rounded-lg"><i class="fa-solid fa-power-off ${d.is_active?'text-green-400':'text-gray-500'}"></i></button>
        <button onclick="openDomainModal(${d.id})" class="bg-gray-700 hover:bg-gray-600 w-9 h-9 rounded-lg"><i class="fa-solid fa-pen"></i></button>
        <button onclick="deleteDomain(${d.id})" class="bg-red-600/20 text-red-400 hover:bg-red-600/30 w-9 h-9 rounded-lg"><i class="fa-solid fa-trash-can"></i></button>
      </div></div>`;
  }).join('');
}
function openDomainModal(id){const d=id?domainItems.find(x=>x.id===id):null;
  document.getElementById('d-id').value=d?d.id:'';
  document.getElementById('d-host').value=d?d.host:'';
  document.getElementById('d-port').value=d&&d.port?d.port:'';
  document.getElementById('d-label').value=d?(d.label||''):'';
  showModal('domain-modal');}
async function saveDomain(){
  const body={
    id:document.getElementById('d-id').value||null,
    host:document.getElementById('d-host').value.trim(),
    port:document.getElementById('d-port').value.trim()||null,
    label:document.getElementById('d-label').value.trim(),
  };
  if(!body.host){alert('Укажите хост');return;}
  const j=await(await fetch('/admin/api/domains/save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json();
  if(j.status==='ok'){closeModal();loadDomains();}else alert(j.msg||'Ошибка');}
async function deleteDomain(id){if(!await uiConfirm('Удалить домен из пула?'))return;
  await fetch('/admin/api/domains/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id})});loadDomains();}
async function toggleDomain(id){await fetch('/admin/api/domains/toggle',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id})});loadDomains();}

/* ---- CDN-фронты (Phase 5, БС/обход) ---- */
async function loadCdnFronts(){
  // Подгружаем серверы для селекта origin-моста (только is_origin).
  try{
    const sj=await(await fetch('/admin/api/servers')).json();
    const arr=Array.isArray(sj?.servers)?sj.servers:(Array.isArray(sj?.items)?sj.items:[]);
    const sel=document.getElementById('cf-origin');
    if(sel){
      const origins=arr.filter(s=>s&&s.is_origin);
      sel.innerHTML='<option value="">— не привязан —</option>'+
        origins.map(s=>`<option value="${s.id}">${esc(s.name)} (${esc(s.host||'')})</option>`).join('');
    }
  }catch(e){}
  _loadCdnFrontTemplates();
  // Тарифы для пер-тарифной привязки role_sub-хоста (чекбоксы в форме).
  try{
    const pj=await(await fetch('/admin/api/plans')).json();
    window._cfPlans=pj.items||[];
    _renderCfPlans([]);
  }catch(e){ window._cfPlans=[]; }
  const box=document.getElementById('cdnfronts-list');
  const j=await(await fetch('/admin/api/cdn-fronts')).json();
  const items=j.items||[];
  if(!items.length){box.innerHTML='<div class="text-gray-500 text-center py-8">Фронтов ещё нет. Добавьте домен CDN (напр. cdn.edge.invalid).</div>';return;}
  window._cdnFronts=items;
  box.innerHTML=items.map(f=>{
    const dot=f.enabled?'bg-green-500':'bg-gray-600';
    const hasParams=f.params&&typeof f.params==='object'&&Object.keys(f.params).length;
    return `<div class="bg-gray-800 rounded-2xl p-4 border border-gray-700 flex items-center justify-between gap-3">
      <div class="min-w-0"><div class="font-bold flex items-center gap-2"><span class="w-2.5 h-2.5 rounded-full ${dot}"></span> ${esc(f.domain)}</div>
      <div class="text-xs text-gray-500 mt-1">${f.enabled?'включён':'выключен'} · uplink ${esc(f.uplink_method||'OPTIONS')}${f.origin_server_id?(' · origin #'+f.origin_server_id):''} · сорт. ${f.sort_order||0}${f.provider?(' · '+esc(f.provider)):''}${f.testing?' · <span class="text-yellow-400">в тесте</span>':''}${f.template?(' · <span class="text-purple-400">шаблон '+esc(f.template)+'</span>'):''}${f.test_path?(' · <span class="text-emerald-400">тест-путь '+esc(f.test_path)+'</span>'):''}${f.test_uuid?(' · <span class="text-cyan-400">фикс-UUID</span>'):''}${f.role_sub?' · <span class="text-teal-400">подписка</span>':''}${(f.role_sub&&(f.plan_ids||[]).length)?(' · <span class="text-amber-400">🎯 '+(f.plan_ids||[]).length+' тариф.</span>'):''}${(f.role_bypass===false)?' · <span class="text-gray-500">без обхода</span>':''}${hasParams?' · <span class="text-blue-400">params ✎</span>':''}</div></div>
      <div class="flex items-center gap-2 flex-shrink-0">
        <button onclick="editCdnFront(${f.id})" class="bg-blue-500/20 text-blue-400 hover:bg-blue-500/30 w-9 h-9 rounded-lg" title="Изменить"><i class="fa-solid fa-pen-to-square"></i></button>
        <button onclick="toggleCdnFront(${f.id})" class="bg-gray-700 hover:bg-gray-600 w-9 h-9 rounded-lg"><i class="fa-solid fa-power-off ${f.enabled?'text-green-400':'text-gray-500'}"></i></button>
        <button onclick="deleteCdnFront(${f.id})" class="bg-red-600/20 text-red-400 hover:bg-red-600/30 w-9 h-9 rounded-lg"><i class="fa-solid fa-trash-can"></i></button>
      </div></div>`;
  }).join('');
}
// Чекбоксы тарифов для role_sub-хоста подписки (пусто = для всех тарифов).
function _renderCfPlans(chosen){
  const box=document.getElementById('cf-plans');
  if(!box) return;
  const sel=new Set((chosen||[]).map(Number));
  const plans=window._cfPlans||[];
  if(!plans.length){ box.innerHTML='<span class="text-gray-600">тарифы не загружены</span>'; return; }
  box.innerHTML=plans.map(p=>
    `<label class="inline-flex items-center gap-1 text-xs mr-3"><input type="checkbox" data-cf-plan value="${p.id}" onchange="_cfPlansWarn()" ${sel.has(Number(p.id))?'checked':''}> ${esc(p.name||('#'+p.id))}</label>`).join('');
  _cfPlansWarn();
}
// Галочки тарифов работают ТОЛЬКО с ролью «для ссылки подписки»: без неё домен
// как хост /sub не используется вовсе, и расставленные тарифы молча ни на что не
// влияют (боевая путаница дек-2026) — предупреждаем прямо в форме.
function _cfPlansWarn(){
  const warn=document.getElementById('cf-plans-warn');
  const role=document.getElementById('cf-role-sub');
  if(!warn||!role) return;
  const any=!!document.querySelector('#cf-plans input[data-cf-plan]:checked');
  warn.classList.toggle('hidden', !(any && !role.checked));
}
function resetCdnFrontForm(){
  document.getElementById('cf-domain').value='';
  _renderCfPlans([]);
  document.getElementById('cf-uplink').value='OPTIONS';
  document.getElementById('cf-origin').value='';
  document.getElementById('cf-sort').value='0';
  document.getElementById('cf-testing').checked=false;
  document.getElementById('cf-role-bypass').checked=true;
  document.getElementById('cf-role-sub').checked=false;
  document.getElementById('cf-template').value='';
  document.getElementById('cf-test-path').value='';
  document.getElementById('cf-test-uuid').value='';
  document.getElementById('cf-params').value='';
}
function editCdnFront(id){
  const f=(window._cdnFronts||[]).find(x=>x.id===id);
  if(!f)return;
  document.getElementById('cf-domain').value=f.domain||'';
  document.getElementById('cf-uplink').value=f.uplink_method||'OPTIONS';
  document.getElementById('cf-origin').value=f.origin_server_id||'';
  document.getElementById('cf-sort').value=(f.sort_order!=null)?f.sort_order:0;
  document.getElementById('cf-testing').checked=!!f.testing;
  document.getElementById('cf-role-bypass').checked=(f.role_bypass!==false);
  document.getElementById('cf-role-sub').checked=!!f.role_sub;
  _renderCfPlans(f.plan_ids||[]);
  const tsel=document.getElementById('cf-template');
  if(tsel){ if(f.template && !Array.from(tsel.options).some(o=>o.value===f.template)) tsel.insertAdjacentHTML('beforeend',`<option value="${esc(f.template)}">${esc(f.template)}</option>`); tsel.value=f.template||''; }
  document.getElementById('cf-test-path').value=f.test_path||'';
  document.getElementById('cf-test-uuid').value=f.test_uuid||'';
  const hasParams=f.params&&typeof f.params==='object'&&Object.keys(f.params).length;
  document.getElementById('cf-params').value=hasParams?JSON.stringify(f.params,null,2):'';
  document.getElementById('cf-domain').scrollIntoView({behavior:'smooth',block:'center'});
}
async function saveCdnFront(){
  const paramsRaw=document.getElementById('cf-params').value.trim();
  if(paramsRaw){
    try{const o=JSON.parse(paramsRaw);if(typeof o!=='object'||Array.isArray(o)){alert('Параметры обхода должны быть JSON-объектом {…}');return;}}
    catch(e){alert('Параметры обхода: некорректный JSON — '+e.message);return;}
  }
  const body={
    domain:document.getElementById('cf-domain').value.trim(),
    uplink_method:document.getElementById('cf-uplink').value,
    origin_server_id:document.getElementById('cf-origin').value||null,
    sort_order:parseInt(document.getElementById('cf-sort').value)||0,
    testing:document.getElementById('cf-testing').checked,
    role_bypass:document.getElementById('cf-role-bypass').checked,
    role_sub:document.getElementById('cf-role-sub').checked,
    template:document.getElementById('cf-template').value.trim(),
    test_path:document.getElementById('cf-test-path').value.trim(),
    test_uuid:document.getElementById('cf-test-uuid').value.trim(),
    params:paramsRaw||null,
    plan_ids:[...document.querySelectorAll('#cf-plans input[data-cf-plan]:checked')].map(c=>Number(c.value)),
  };
  if(!body.domain){alert('Укажите домен фронта');return;}
  const j=await(await fetch('/admin/api/cdn-fronts/save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json();
  if(j.status==='ok'){resetCdnFrontForm();loadCdnFronts();}else alert(j.msg||'Ошибка');}
async function toggleCdnFront(id){await fetch('/admin/api/cdn-fronts/toggle',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id})});loadCdnFronts();}
async function deleteCdnFront(id){if(!await uiConfirm('Удалить CDN-фронт?'))return;
  await fetch('/admin/api/cdn-fronts/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id})});loadCdnFronts();}
async function issueSubCert(){
  const domain=(document.getElementById('sc-domain').value||'').trim();
  const dry=document.getElementById('sc-dry').checked;
  const res=document.getElementById('sc-result');
  res.classList.remove('hidden');
  if(!domain){res.innerText='❌ Укажите домен (напр. cdn7.example.net).';return;}
  if(!dry && !await uiConfirm('Выпустить сертификат на «'+domain+'» на мастере и поставить nginx server-блок?\nМетод — certbot DNS-01 Cloudflare (нужен CF-токен в /etc/letsencrypt/cloudflare.ini). nginx -t + reload (при провале — авто-откат).')) return;
  res.innerText='⏳ '+(dry?'проверка (dry-run)':'выпуск сертификата')+'…';
  try{
    const j=await(await fetch('/admin/api/sub-cert/issue',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({domain,dry_run:dry})})).json();
    let head=(j.status==='ok'?'✅ ':'❌ ')+(j.msg||'');
    let out=head+'\n\n'+JSON.stringify(j.result!=null?j.result:j,null,2);
    if(j.block) out+='\n\n— server-блок, который будет установлен —\n'+j.block;
    res.innerText=out;
  }catch(e){res.innerText='❌ Ошибка запроса: '+e;}
}

/* ---- INBOUNDS со всех серверов ---- */
// Один inbound-карточка. Общая для раздела Inbounds и секции в карточке
// сервера. Домены в <select>: глобальные (server_id==null) + домены ЭТОГО
// сервера (server_id==sid) — per-server не видны чужим inbound-ам (часть D).
function renderInboundRow(r){
  const sid=r.server_id;
  const host=r.server_client_host||r.server_host||'';
  const domsForServer=(inboundDomains||[]).filter(d=>d.server_id==null || d.server_id===sid);
  const opts=[`<option value="">свой IP сервера (${esc(host)})</option>`]
    .concat(domsForServer.map(d=>{
      const sel=(r.domain_id===d.id)?' selected':'';
      const portTxt=d.port?(':'+d.port):'';
      const scope=d.server_id?' ★':'';   // ★ = домен именно этого сервера
      const labelTxt=d.label?(' — '+d.label):'';
      return `<option value="${d.id}"${sel}>${esc(d.host)}${esc(portTxt)}${esc(labelTxt)}${scope}</option>`;
    })).join('');
  const enableBadge=r.enable?'':'<span class="text-[10px] bg-red-500/20 text-red-400 px-1.5 py-0.5 rounded ml-1">выключен</span>';
  const techParts=[r.protocol, r.network, r.security].filter(x=>x&&x!=='none').map(esc);
  const techLine=techParts.length?`<span class="text-[10px] bg-gray-700 text-gray-300 px-1.5 py-0.5 rounded uppercase">${techParts.join(' · ')}</span>`:'';
  // Клиентская КОНФИГУРАЦИЯ подключения инбаунда: владелец видит ПОЛНЫЙ клиентский
  // outbound (populated) и правит его целиком только для этого подключения.
  const hasOverride=!!r.has_client_override;
  const stid=`st-${sid}-${r.inbound_id}`, staid=`sta-${sid}-${r.inbound_id}`;
  const cfgText=r.client_outbound_json||'';
  const cfgOff=(srvInboundsCache&&srvInboundsCache.client_stream_enabled===false);
  // Источник клиентской конфигурации подключения: ручная правка / правка шаблона (по @tpl) /
  // нода-дефолт. У инбаунда с маркером @tpl можно «подтянуть правку шаблона» или «сбросить к дефолту».
  const tplMatch=/@tpl(\d+)/.exec(r.remark||''); const tplId=tplMatch?tplMatch[1]:null;
  const csMode=r.client_stream_mode||'';
  const srcTxt = csMode==='manual' ? 'ручная правка'
    : csMode==='template' ? ('от шаблона'+(tplId?(' @tpl'+tplId):''))
    : csMode==='default' ? 'нода-дефолт'
    : (hasOverride ? 'ручная правка' : (tplId ? ('от шаблона @tpl'+tplId) : 'нода-дефолт'));
  const persBadge=`<span class="text-[10px] bg-sky-500/20 text-sky-300 px-1.5 py-0.5 rounded whitespace-nowrap" title="Источник клиентской конфигурации подключения">источник: ${esc(srcTxt)}</span>`;
  const tplBtns=tplId?`
      <button onclick="pullTemplateStream(${sid},${r.inbound_id})" class="text-xs bg-indigo-600/70 hover:bg-indigo-500 text-white px-2 py-1 rounded whitespace-nowrap" title="Наследовать правку шаблона @tpl${tplId} живьём"><i class="fa-solid fa-link mr-1"></i>Подтянуть правку шаблона</button>
      <button onclick="resetInboundStream(${sid},${r.inbound_id})" class="text-xs bg-gray-700 hover:bg-gray-600 text-white px-2 py-1 rounded whitespace-nowrap" title="Нода-дефолт (игнорировать шаблон)">Сбросить к дефолту</button>`:'';
  const offWarn=cfgOff?'<span class="text-[10px] text-amber-400 whitespace-nowrap" title="Глобальный выключатель SUB_INBOUND_CLIENT_STREAM_ENABLED = off: правки инбаундов в выдачу не идут (нода-дефолт). Включить — в Файлах business_settings + рестарт.">⚠ правки off</span>':'';
  const resetBtn=hasOverride?`<button onclick="resetInboundStream(${sid},${r.inbound_id})" class="text-xs bg-gray-700 hover:bg-gray-600 text-white px-2 py-1 rounded">Сбросить к стандарту</button>`:'';
  const cfgBody=cfgText
    ? `<textarea id="${staid}" spellcheck="false" class="w-full bg-gray-900 border border-gray-700 rounded-lg px-2 py-1 text-xs font-mono" style="height:320px">${esc(cfgText)}</textarea>
      <div class="mt-1 flex items-center gap-2 flex-wrap">
        <button onclick="saveInboundStream(${sid},${r.inbound_id},'${staid}')" class="text-xs bg-green-600/80 hover:bg-green-500 text-white px-2 py-1 rounded">Сохранить для этого подключения</button>
        ${resetBtn}
        <span class="text-[10px] text-gray-500">системные поля (адрес/ключ/host/путь/SNI) подставляются автоматически; контейнер (dns/policy/routing) — общий, правится отдельно</span>
      </div>`
    : `<div class="text-[11px] text-gray-500 px-1 py-2">Конфигурация недоступна для этого протокола (показывается для vless/trojan/hysteria2).</div>`;
  const cfgRow=`
    <div class="mt-2 flex items-center gap-2 flex-wrap">
      <button onclick="toggleInbStream('${stid}')" class="text-xs bg-gray-700 hover:bg-gray-600 text-white px-2 py-1 rounded whitespace-nowrap"><i class="fa-solid fa-code mr-1"></i>Конфигурация подключения (JSON)</button>
      ${tplBtns}${persBadge}${offWarn}
    </div>
    <div id="${stid}" class="mt-2 ${hasOverride?'':'hidden'}">
      ${cfgBody}
    </div>`;
  const proto=(r.protocol||'').toLowerCase();
  const isHy=proto.startsWith('hysteria')||proto==='hy2';
  const phrid=`phr-${sid}-${r.inbound_id}`, hopid=`hop-${sid}-${r.inbound_id}`;
  const hopRow=isHy?`
    <div class="mt-2 flex items-center gap-2 flex-wrap">
      <label class="text-xs text-gray-500 whitespace-nowrap" title="Port Hopping для Hysteria2: клиент прыгает по диапазону UDP-портов (mport) — обход блокировок по порту">Port hopping:</label>
      <input id="${phrid}" value="${esc(r.port_hop_range||'')}" placeholder="20000-30000" class="w-32 bg-gray-900 border border-gray-700 rounded-lg px-2 py-1 text-xs font-mono" title="Диапазон портов START-END">
      <input id="${hopid}" type="number" min="1" value="${r.hop_interval!=null?r.hop_interval:''}" placeholder="hop сек" class="w-24 bg-gray-900 border border-gray-700 rounded-lg px-2 py-1 text-xs font-mono" title="Hop interval, сек (опционально)">
      <button onclick="saveInboundPortHop(${sid},${r.inbound_id},'${phrid}','${hopid}')" class="text-xs bg-green-600/80 hover:bg-green-500 text-white px-2 py-1 rounded">Сохранить</button>
    </div>`:'';
  return `<div class="bg-gray-800 rounded-xl p-3 border border-gray-700">
    <div class="flex items-center gap-3">
      <div class="flex-1 min-w-0">
        <div class="font-semibold text-sm truncate">${esc(r.remark||'(без названия)')}${enableBadge}</div>
        <div class="text-xs text-gray-500 font-mono mt-0.5">id=${r.inbound_id} · port ${r.port||'?'} ${techLine}</div>
      </div>
      <select onchange="setInboundOverride(${sid},${r.inbound_id},this.value,'${esc(r.remark||'')}',${r.port||'null'})" class="bg-gray-900 border border-gray-700 rounded-lg px-2 py-1.5 text-sm min-w-[220px] max-w-[300px]">${opts}</select>
    </div>
    ${cfgRow}
    ${hopRow}
  </div>`;
}
function _inbGroupCollapsed(sid){
  try{ return localStorage.getItem('inbGroup:'+sid)!=='open'; }catch(e){ return true; }  // дефолт свёрнуто
}
function toggleInbGroup(sid){
  const body=document.getElementById('inbgrp-'+sid), chev=document.getElementById('inbchev-'+sid);
  if(!body) return;
  const show=body.classList.contains('hidden');
  body.classList.toggle('hidden');
  if(chev) chev.style.transform= show ? 'rotate(180deg)' : '';
  try{ localStorage.setItem('inbGroup:'+sid, show?'open':'closed'); }catch(e){}
}
async function loadInbounds(){
  const box=document.getElementById('inbounds-list');
  box.innerHTML='<div class="text-gray-500 text-center py-8">Тяну inbound-ы со всех серверов...</div>';
  const j=await(await fetch('/admin/api/inbounds/all')).json();
  if(j.status!=='ok'){box.innerHTML='<div class="text-red-400 text-center py-8">'+esc(j.msg||'Ошибка')+'</div>';return;}
  inboundRows=j.items||[]; inboundDomains=j.domains||[]; srvInboundsCache=j;
  if(!inboundRows.length){box.innerHTML='<div class="text-gray-500 text-center py-8">Нет ни одного inbound-а (проверь авторизацию на серверах).</div>';return;}
  // Группируем по серверу; каждая группа — сворачиваемая (список длинный).
  const groups={};
  inboundRows.forEach(r=>{(groups[r.server_id]=groups[r.server_id]||{name:r.server_name,host:r.server_client_host||r.server_host,items:[]}).items.push(r);});
  box.innerHTML=Object.entries(groups).map(([sid,g])=>{
    const collapsed=_inbGroupCollapsed(sid);
    const chevTf=collapsed?'':'transform:rotate(180deg)';
    const header=`<button type="button" onclick="toggleInbGroup(${sid})" class="w-full flex items-center gap-2 text-xs text-gray-400 uppercase tracking-wider mb-2 mt-3 hover:text-gray-200">
      <i id="inbchev-${sid}" class="fa-solid fa-chevron-down transition-transform" style="${chevTf}"></i>
      <i class="fa-solid fa-server"></i><span class="font-mono text-gray-600">#${sid}</span> ${esc(g.name)}
      <span class="text-gray-600 normal-case">· свой IP: ${esc(g.host)} · ${g.items.length} inbound-ов</span>
    </button>`;
    const rows=`<div id="inbgrp-${sid}" class="space-y-2 ${collapsed?'hidden':''}">`+g.items.map(r=>renderInboundRow(r)).join('')+`</div>`;
    return header+rows;
  }).join('');
}

async function setInboundOverride(serverId, inboundId, domainId, remark, port){
  const body={
    server_id:serverId,
    inbound_id:inboundId,
    domain_id:domainId?parseInt(domainId):null,
    remark:remark||null,
    port:(port&&port!=='null')?parseInt(port):null,
  };
  const j=await(await fetch('/admin/api/inbounds/override',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json();
  if(j.status!=='ok')alert(j.msg||'Ошибка');
  else srvInboundsCache=null;   // модалка перечитает актуальный domain_id
}

async function saveInboundUrlParams(serverId, inboundId, raw){
  const body={server_id:serverId, inbound_id:inboundId, url_params_json:raw};
  const j=await(await fetch('/admin/api/inbounds/url_params',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json();
  if(j.status!=='ok')alert(j.msg||'Ошибка');
}

/* ---- Клиентская конфигурация подключения инбаунда ---- */
function toggleInbStream(stid){
  const el=document.getElementById(stid);
  if(el) el.classList.toggle('hidden');
}
// Шлёт правку конфигурации подключения. mode: manual (своя правка) / template (от шаблона
// @tpl) / default (нода-дефолт). Пустой raw → без своего JSON (для template/default).
async function _postInbStream(serverId, inboundId, raw, mode){
  const body={server_id:serverId, inbound_id:inboundId, client_stream_json:raw, mode:mode||null};
  const j=await(await fetch('/admin/api/inbounds/client_stream',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json();
  if(j.status!=='ok'){ alert(j.msg||'Ошибка'); return false; }
  srvInboundsCache=null;
  return true;
}
// Сохранить ручную правку ТОЛЬКО этого подключения (полный outbound/streamSettings).
async function saveInboundStream(serverId, inboundId, taId){
  const raw=(document.getElementById(taId).value||'').trim();
  if(await _postInbStream(serverId, inboundId, raw, 'manual')){
    alert('Сохранено (ручная правка). Применится при следующем обновлении подписки.');
    if(typeof loadInbounds==='function' && document.getElementById('inbounds-list')) loadInbounds();
  }
}
// Сбросить к нода-дефолту (игнорировать и ручную правку, и правку шаблона).
async function resetInboundStream(serverId, inboundId){
  if(!await uiConfirm('Сбросить конфигурацию этого подключения к нода-дефолту?\nИгнорируется и ручная правка, и правка шаблона.')) return;
  if(await _postInbStream(serverId, inboundId, '', 'default'))
    if(typeof loadInbounds==='function' && document.getElementById('inbounds-list')) loadInbounds();
}
// Подтянуть правку из ШАБЛОНА (@tpl) — наследовать живьём (правишь шаблон → все его инбаунды).
async function pullTemplateStream(serverId, inboundId){
  if(!await uiConfirm('Взять правку подключения из шаблона (@tpl) и наследовать её живьём?\nРучная правка этого инбаунда (если была) очистится.')) return;
  if(await _postInbStream(serverId, inboundId, '', 'template')){
    alert('Инбаунд наследует правку шаблона. Применится при следующем обновлении подписки.');
    if(typeof loadInbounds==='function' && document.getElementById('inbounds-list')) loadInbounds();
  }
}

async function saveInboundPortHop(serverId, inboundId, phrId, hopId){
  const range=(document.getElementById(phrId).value||'').trim();
  const hop=(document.getElementById(hopId).value||'').trim();
  const body={server_id:serverId, inbound_id:inboundId, port_hop_range:range, hop_interval:hop||null};
  const j=await(await fetch('/admin/api/inbounds/port_hop',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json();
  if(j.status!=='ok'){ alert(j.msg||'Ошибка'); return; }
  document.getElementById(phrId).value=j.port_hop_range||'';
  document.getElementById(hopId).value=(j.hop_interval!=null?j.hop_interval:'');
}

/* ---- ФАЙЛЫ ---- */
let filesMeta=[];
// Кастомный mode для .env: подсветка комментариев, имён переменных и значений
window.CodeMirror?.defineSimpleMode?.('envFile', {
  start: [
    {regex: /#.*/, token: 'comment'},
    {regex: /^([A-Za-z_][A-Za-z0-9_]*)(?==)/, token: 'variable-2'},
    {regex: /=/, token: 'operator', next: 'value'},
    {regex: /\s+/, token: null},
  ],
  value: [
    {regex: /.+/, token: 'string', next: 'start'},
    {regex: /$/, next: 'start'},
  ],
  meta: {lineComment: '#'}
});

let fileEditor = null;
function _ensureFileEditor(){
  if (fileEditor) return fileEditor;
  fileEditor = CodeMirror(document.getElementById('file-editor-wrap'), {
    value: '',
    mode: 'envFile',
    theme: 'material-darker',
    lineNumbers: true,
    lineWrapping: true,
    indentUnit: 2,
    tabSize: 2,
    // Сворачивание {…}-блоков: с несколькими CDN-шаблонами в cdn_templates.json
    // удобно свернуть все и раскрывать по одному. Ctrl-Q — свернуть под курсором.
    foldGutter: true,
    gutters: ['CodeMirror-linenumbers', 'CodeMirror-foldgutter'],
    extraKeys: {'Ctrl-Q': cm => cm.foldCode(cm.getCursor())},
  });
  return fileEditor;
}
// Свернуть/развернуть ВСЕ {…}-блоки файла (кнопки над редактором Файлов).
function foldAllFile(unfold){
  const cm = _ensureFileEditor();
  cm.operation(() => {
    for (let l = cm.firstLine(); l <= cm.lastLine(); l++) {
      cm.foldCode({line: l, ch: 0}, null, unfold ? 'unfold' : 'fold');
    }
  });
}
function _modeForFile(name){
  if (/\.env(\.|$)/i.test(name) || /^\.env/i.test(name)) return 'envFile';
  if (/\.json$/i.test(name)) return {name: 'javascript', json: true};
  return 'envFile';
}

async function loadFilesList(){
  const j=await(await fetch('/admin/api/config/files')).json(); filesMeta=j.files||[];
  const sel=document.getElementById('file-select');
  sel.innerHTML=filesMeta.map(f=>`<option value="${esc(f.name)}">${esc(f.label)}${f.exists?'':' (нет файла)'}</option>`).join('');
  loadFileContent();
}
async function loadFileContent(){
  const name=document.getElementById('file-select').value; if(!name)return;
  const meta=filesMeta.find(f=>f.name===name)||{};
  document.getElementById('file-hint').innerText=(meta.restart?'⚠️ Применится только после перезапуска веб-сервера. ':'')+(meta.hint||'');
  document.getElementById('file-result').classList.add('hidden');
  const j=await(await fetch('/admin/api/config/file?name='+encodeURIComponent(name))).json();
  const ed = _ensureFileEditor();
  ed.setOption('mode', _modeForFile(name));
  ed.setValue(j.status==='ok' ? j.content : ('# ошибка: '+(j.msg||'')));
  // cdn_templates.json часто держит несколько шаблонов — сворачиваем их сразу,
  // чтобы не путаться (раскрыть нужный по клику на гаттере или «Развернуть всё»).
  if (name === 'cdn_templates.json' && j.status === 'ok') {
    setTimeout(() => foldAllFile(false), 0);
  }
}
async function saveFile(){
  const name=document.getElementById('file-select').value;
  const ed = _ensureFileEditor();
  const content = ed.getValue();
  const el=document.getElementById('file-result');
  const j=await(await fetch('/admin/api/config/file/save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name,content})})).json();
  el.classList.remove('hidden','text-green-400','text-red-400');
  if(j.status==='ok'){el.classList.add('text-green-400');el.innerText='✅ Сохранено.'+(j.restart?' Не забудьте перезапустить веб-сервер.':' Изменения уже активны.');}
  else{el.classList.add('text-red-400');el.innerText='❌ '+(j.msg||'Ошибка');}
}

/* ---- ОШИБКИ ---- */
async function loadErrors(){
  const level=document.getElementById('err-filter').value;
  const j=await(await fetch('/admin/api/errors?level='+level)).json();
  const badge=document.getElementById('err-badge');
  if(j.last24>0){badge.innerText=j.last24;badge.classList.remove('hidden');}else badge.classList.add('hidden');
  const box=document.getElementById('errors-list'); const list=j.errors||[];
  if(!list.length){box.innerHTML='<div class="text-gray-500 text-center py-8">Записей нет</div>';return;}
  box.innerHTML=list.map(e=>{
    const c=e.level==='error'?'text-red-400 border-red-500/30':e.level==='warning'?'text-yellow-400 border-yellow-500/30':'text-blue-400 border-blue-500/30';
    const ic=e.level==='error'?'fa-circle-xmark':e.level==='warning'?'fa-triangle-exclamation':'fa-circle-info';
    return `<div class="bg-gray-800 rounded-xl p-3 border ${c}"><div class="flex items-start gap-3"><i class="fa-solid ${ic} mt-1"></i>
      <div class="min-w-0 flex-1"><div class="font-semibold text-sm">${esc(e.message)}</div>
      <div class="text-xs text-gray-400 mt-0.5"><span class="font-mono">${esc(e.ts)}</span>${e.source?' · <span class="text-gray-500">'+esc(e.source)+'</span>':''}${e.server_name?' · <span class="text-gray-300">'+esc(e.server_name)+'</span>':''}</div>
      ${e.details?`<pre class="text-xs text-gray-500 mt-2 whitespace-pre-wrap break-all bg-black/40 p-2 rounded-lg">${esc(e.details)}</pre>`:''}
      ${(e.context&&Object.keys(e.context).length)?`<details class="mt-2"><summary class="text-xs text-blue-300 cursor-pointer select-none">Подробнее</summary><div class="text-xs text-gray-400 mt-2 bg-black/40 p-2 rounded-lg space-y-1 break-all">${Object.entries(e.context).map(([k,v])=>`<div><span class="text-gray-500">${esc(k)}:</span> ${esc(String(v))}</div>`).join('')}</div></details>`:''}</div></div></div>`;
  }).join('');
}
async function clearErrors(){if(!await uiConfirm('Очистить весь журнал ошибок?'))return;await fetch('/admin/api/errors/clear',{method:'POST'});loadErrors();}

/* ---- ИССЛЕДОВАНИЕ ЛОГОВ (телеметрия /sub) ---- */
let _tmTimer=null;
let tmMode='by_app';
function tmDebounced(){clearTimeout(_tmTimer);_tmTimer=setTimeout(loadTelemetry,400);}
function tmSetMode(m){
  tmMode=m;
  ['by_app','by_sub','hwid','raw'].forEach(x=>{
    const b=document.getElementById('tmode-'+x); if(!b) return;
    const on=x===m;
    b.classList.toggle('bg-blue-600',on); b.classList.toggle('text-white',on);
    b.classList.toggle('bg-gray-800',!on); b.classList.toggle('text-gray-300',!on);
  });
  document.getElementById('tel-subid').classList.toggle('hidden', m!=='raw');
  loadTelemetry();
}
function tmSetSub(id){ // drill-down из сводки в сырые записи по конкретному токену
  document.getElementById('tel-subid').value=id||'';
  if(tmMode!=='raw') tmSetMode('raw'); else loadTelemetry();
}
function tmExport(){
  const sub=document.getElementById('tel-subid').value.trim();
  window.open('/admin/api/telemetry/export'+((sub&&tmMode==='raw')?('?sub_id='+encodeURIComponent(sub)):''),'_blank');
}
function tmTable(head,body){
  return `<div class="overflow-x-auto"><table class="w-full text-sm">
    <thead class="text-gray-400 text-xs uppercase tracking-wider bg-gray-900/50"><tr>${head}</tr></thead>
    <tbody>${body}</tbody></table></div>`;
}
// Ячейка устройства: показываем {user_short}_{device_short} (как в карточке
// юзера); клик → openUserDetail(user_id) со всеми устройствами. Если sub_id не
// привязан к живому устройству — показываем сам sub_id и по клику фильтруем
// сырые записи. withRawLink — добавить лупу «сырые записи этого токена».
function tmDeviceCell(r,withRawLink){
  const text=r.label||r.sub_id||'—';
  const main=r.user_id
    ? `<button onclick="openUserDetail(${r.user_id})" class="font-mono text-xs text-blue-400 hover:underline break-all" title="Открыть карточку пользователя (${esc(r.sub_id||'')})">${esc(text)}</button>`
    : `<button data-sub="${esc(r.sub_id||'')}" onclick="tmSetSub(this.dataset.sub)" class="font-mono text-xs text-gray-400 hover:underline break-all" title="Нет привязки к пользователю — показать сырые записи">${esc(text)}</button>`;
  const raw=(withRawLink&&r.user_id)
    ? ` <button data-sub="${esc(r.sub_id||'')}" onclick="tmSetSub(this.dataset.sub)" class="text-gray-500 hover:text-gray-300 ml-1" title="Сырые записи этого токена"><i class="fa-solid fa-magnifying-glass text-[10px]"></i></button>`
    : '';
  return main+raw;
}
async function loadTelemetry(){
  const sub=document.getElementById('tel-subid').value.trim();
  const box=document.getElementById('telemetry-table');
  box.innerHTML='<div class="text-gray-500 text-center py-8">Загрузка...</div>';
  const qs='?mode='+tmMode+'&limit='+(tmMode==='raw'?500:5000)+((sub&&tmMode==='raw')?('&sub_id='+encodeURIComponent(sub)):'');
  let j;
  try{j=await(await fetch('/admin/api/telemetry'+qs)).json();}
  catch(e){box.innerHTML='<div class="text-red-400 text-center py-8">Ошибка загрузки</div>';return;}
  const items=j.items||[];
  const state=j.enabled===false
    ?'<span class="text-red-400"><i class="fa-solid fa-circle-xmark"></i> сбор ВЫКЛЮЧЕН</span>'
    :'<span class="text-green-400"><i class="fa-solid fa-circle-check"></i> сбор включён</span>';
  document.getElementById('tel-meta').innerHTML='Всего записей в БД: <b>'+(j.total||0)+'</b> · строк в сводке: '+items.length+' · '+state
    +((sub&&tmMode==='raw')?(' · фильтр sub_id=<span class="font-mono text-gray-300">'+esc(sub)+'</span> · <button onclick="tmSetSub(\'\')" class="text-blue-400 hover:underline">сбросить</button>'):'');
  if(!items.length){box.innerHTML='<div class="text-gray-500 text-center py-8">Записей нет</div>';return;}
  if(tmMode==='by_app') box.innerHTML=tmRenderByApp(items);
  else if(tmMode==='by_sub') box.innerHTML=tmRenderBySub(items);
  else if(tmMode==='hwid') box.innerHTML=tmRenderHwid(items);
  else box.innerHTML=tmRenderRaw(items);
}
function tmRenderHwid(items){
  const head='<th class="text-left px-3 py-3">Устройство</th><th class="text-left px-3 py-3">HWID</th><th class="text-left px-3 py-3">Приложение / ОС</th><th class="text-right px-3 py-3">Попыток чужих</th><th class="text-left px-3 py-3">Привязано</th><th class="text-left px-3 py-3">Последняя попытка</th>';
  const body=items.map(r=>{
    const att=r.mismatch_count||0;
    const attCls=att>0?'text-amber-400 font-semibold':'text-gray-500';
    const osApp=[r.app_name,r.device_os,r.device_model].filter(Boolean).join(' / ')||'—';
    return `<tr class="border-t border-gray-700/50 ${att>0?'bg-amber-500/10':''}">
    <td class="px-3 py-2">${tmDeviceCell(r,false)}</td>
    <td class="px-3 py-2 font-mono text-xs text-gray-300 break-all">${r.hwid?esc(r.hwid):"<span class='text-gray-600'>не привязан</span>"}</td>
    <td class="px-3 py-2 text-xs text-gray-300 break-all">${esc(osApp)}</td>
    <td class="px-3 py-2 text-right ${attCls}">${att}${att>0?' <i class="fa-solid fa-triangle-exclamation"></i>':''}</td>
    <td class="px-3 py-2 text-xs text-gray-500 whitespace-nowrap">${esc(r.bound_at||'—')}</td>
    <td class="px-3 py-2 text-xs text-gray-400 whitespace-nowrap">${esc(r.last_mismatch||'—')}</td></tr>`;
  }).join('');
  return tmTable(head,body);
}
function tmRenderByApp(items){
  const head='<th class="text-left px-3 py-3">Приложение / ОС</th><th class="text-right px-3 py-3">Устройств</th><th class="text-right px-3 py-3">Запросов</th><th class="text-right px-3 py-3">Уник. IP</th><th class="text-left px-3 py-3">Последний раз</th>';
  const body=items.map(r=>`<tr class="border-t border-gray-700/50">
    <td class="px-3 py-2 font-mono text-xs text-gray-200 break-all">${esc(r.app||'—')}</td>
    <td class="px-3 py-2 text-right font-semibold">${r.uniq_devices}</td>
    <td class="px-3 py-2 text-right text-gray-400">${r.hits}</td>
    <td class="px-3 py-2 text-right text-gray-400">${r.uniq_ips}</td>
    <td class="px-3 py-2 text-xs text-gray-400 whitespace-nowrap">${esc(r.last_seen||'')}</td></tr>`).join('');
  return tmTable(head,body);
}
function tmRenderBySub(items){
  const head='<th class="text-left px-3 py-3">Устройство</th><th class="text-right px-3 py-3">Запросов</th><th class="text-right px-3 py-3">Уник. IP</th><th class="text-right px-3 py-3">Уник. UA</th><th class="text-left px-3 py-3">Приложение (посл.)</th><th class="text-left px-3 py-3">Первый</th><th class="text-left px-3 py-3">Последний</th>';
  const body=items.map(r=>{
    const shared=(r.uniq_ips>=3)||(r.uniq_uas>=2);
    return `<tr class="border-t border-gray-700/50 ${shared?'bg-amber-500/10':''}">
    <td class="px-3 py-2">${tmDeviceCell(r,true)}</td>
    <td class="px-3 py-2 text-right font-semibold">${r.hits}</td>
    <td class="px-3 py-2 text-right ${r.uniq_ips>=3?'text-amber-400 font-semibold':'text-gray-400'}">${r.uniq_ips}</td>
    <td class="px-3 py-2 text-right ${r.uniq_uas>=2?'text-amber-400 font-semibold':'text-gray-400'}">${r.uniq_uas}</td>
    <td class="px-3 py-2 text-xs text-gray-300 break-all">${esc(r.last_ua||'—')}${shared?' <i class="fa-solid fa-users-viewfinder text-amber-400" title="Возможный шеринг: несколько IP/приложений на одном токене"></i>':''}</td>
    <td class="px-3 py-2 text-xs text-gray-500 whitespace-nowrap">${esc(r.first_seen||'')}</td>
    <td class="px-3 py-2 text-xs text-gray-400 whitespace-nowrap">${esc(r.last_seen||'')}</td></tr>`;
  }).join('');
  return tmTable(head,body);
}
function tmRenderRaw(items){
  const head='<th class="text-left px-3 py-3 whitespace-nowrap">Время (UTC)</th><th class="text-left px-3 py-3">Устройство</th><th class="text-left px-3 py-3">IP</th><th class="text-left px-3 py-3">User-Agent</th><th class="text-left px-3 py-3">Заголовки</th>';
  const body=items.map(e=>{
    const hdr=JSON.stringify(e.raw_headers||{},null,2);
    const hcount=Object.keys(e.raw_headers||{}).length;
    return `<tr class="border-t border-gray-700/50 align-top">
      <td class="px-3 py-2 whitespace-nowrap font-mono text-xs text-gray-400">${esc(e.ts)}</td>
      <td class="px-3 py-2">${tmDeviceCell(e,false)}</td>
      <td class="px-3 py-2 font-mono text-xs text-gray-300 whitespace-nowrap">${esc(e.ip||'—')}</td>
      <td class="px-3 py-2 text-xs text-gray-200 break-all" style="max-width:28rem">${esc(e.user_agent||'—')}</td>
      <td class="px-3 py-2 text-xs"><details><summary class="cursor-pointer text-gray-400 hover:text-gray-200 whitespace-nowrap">${hcount} загол.</summary><pre class="mt-2 whitespace-pre-wrap break-all bg-black/40 p-2 rounded-lg text-gray-400" style="max-width:32rem">${esc(hdr)}</pre></details></td>
    </tr>`;
  }).join('');
  return tmTable(head,body);
}
async function clearTelemetry(){if(!await uiConfirm('Очистить всю ленту телеметрии? Собранные данные будут удалены безвозвратно.'))return;await fetch('/admin/api/telemetry/clear',{method:'POST'});loadTelemetry();}

/* ---- XRAY RETRY ---- */
async function reconcileNow(btn){
  const orig=btn.innerHTML; btn.disabled=true;
  btn.innerHTML='<i class="fa-solid fa-spinner fa-spin mr-1"></i> Сканирую...';
  try{
    const j=await(await fetch('/admin/api/xray_retry/reconcile',{method:'POST'})).json();
    if(j.status==='ok'){
      btn.innerHTML='<i class="fa-solid fa-check mr-1"></i> '+j.elapsed_s+'с';
      const lines = [
        'Reconcile завершён за '+j.elapsed_s+'с',
        '',
        'Серверов отсканировано: '+j.servers_scanned,
        'Найдено orphans (на панели, но быть не должно): '+j.orphans_total,
        'Найдено missing (назначен, но нет на сервере): '+j.missing_total,
        '',
        'Enqueue: REMOVE='+j.removed+', ADD='+j.added,
      ];
      if(j.to_enable||j.to_disable){
        lines.push('Включённость клиентов: ENABLE='+(j.to_enable||0)+
                   ' (подписка активна, а на ноде выключена), DISABLE='+(j.to_disable||0)+
                   ' (пауза/стоп/заморозка, а на ноде работает)');
      }
      if(j.skipped_unknown){
        lines.push('Пропущено клиентов чужого формата: '+j.skipped_unknown+' (reconcile их не трогает)');
        (j.unknown_samples||[]).forEach(function(x){lines.push('   • '+x);});
      }
      if(j.no_assignment){lines.push('Пропущено без assigned_server_ids: '+j.no_assignment+' (backfill — rebalance)');}
      if(j.fetch_errors){lines.push('','⚠️ Не удалось опросить панелей: '+j.fetch_errors+' (см. journalctl sihaweb)');}
      alert(lines.join(String.fromCharCode(10)));
      loadXrayRetry();
    } else {
      btn.innerHTML='<i class="fa-solid fa-xmark mr-1"></i> Ошибка';
      alert(j.msg||'Ошибка');
    }
  }catch(e){btn.innerHTML='<i class="fa-solid fa-xmark mr-1"></i>';alert(e.message);}
  setTimeout(()=>{btn.innerHTML=orig;btn.disabled=false;},3000);
}

async function loadXrayRetry(){
  const j=await(await fetch('/admin/api/xray_retry')).json();
  const s=j.stats||{ready:0,scheduled:0,dead:0};
  const items=j.items||[];
  document.getElementById('xr-stats').innerHTML=
    `ready: <b class="text-green-400">${s.ready}</b> · scheduled: <b class="text-blue-400">${s.scheduled}</b> · dead: <b class="text-red-400">${s.dead}</b>`;
  // Бейдж в табе — показываем суммарно если >0
  const total=s.ready+s.scheduled+s.dead;
  const badge=document.getElementById('xr-badge');
  if(total>0){badge.classList.remove('hidden');badge.innerText=total;}else{badge.classList.add('hidden');}
  const tbody=document.getElementById('xrayretry-rows');
  if(!items.length){tbody.innerHTML='<tr><td colspan="8" class="text-gray-500 text-center py-8">Очередь пуста ✓</td></tr>';return;}
  tbody.innerHTML=items.map(r=>{
    const created=r.created_at?r.created_at.replace('T',' ').slice(0,19):'';
    const next=r.scheduled_at?r.scheduled_at.replace('T',' ').slice(0,19):'';
    const status=r.dead?'<span class="text-red-400 font-bold">DEAD</span>':next;
    // У DEAD тоже нужна «✕»: мёртвая задача иначе висит в списке вечно (боевой
    // ноя-2026 — три disable на ноды, где клиента нет, убрать было нечем).
    const del=`<button onclick="cancelOp(${r.id})" title="Удалить из очереди" class="bg-red-600/20 text-red-400 hover:bg-red-600/30 px-2 py-1 rounded text-xs"><i class="fa-solid fa-xmark"></i></button>`;
    const action=r.dead
      ? `<div class="flex gap-1">`
        + `<button onclick="reviveOp(${r.id})" class="bg-green-600/20 text-green-400 hover:bg-green-600/30 px-2 py-1 rounded text-xs"><i class="fa-solid fa-rotate-left mr-1"></i>Revive</button>`
        + del + `</div>`
      : del;
    return `<tr class="border-t border-gray-700/50">
      <td class="px-3 py-2 text-gray-400 whitespace-nowrap font-mono text-xs">${esc(created)}</td>
      <td class="px-3 py-2"><code class="text-blue-300 text-xs">${esc(r.op_type)}</code></td>
      <td class="px-3 py-2 text-gray-300">${r.server_id||''}</td>
      <td class="px-3 py-2 text-gray-300 font-mono text-xs">${esc(r.email||'')}</td>
      <td class="px-3 py-2 text-right text-gray-300">${r.attempts}</td>
      <td class="px-3 py-2 text-xs whitespace-nowrap font-mono">${status}</td>
      <td class="px-3 py-2 text-xs text-gray-500 max-w-md truncate" title="${esc(r.last_error||'')}">${esc(r.last_error||'')}</td>
      <td class="px-3 py-2">${action}</td></tr>`;
  }).join('');
}
async function reviveOp(id){
  await fetch('/admin/api/xray_retry/revive',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id})});
  loadXrayRetry();
}
async function cancelOp(id){
  if(!await uiConfirm('Удалить задачу #'+id+' из очереди? Если xray всё ещё рассинхронизирован — придётся чинить вручную.'))return;
  await fetch('/admin/api/xray_retry/cancel',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id})});
  loadXrayRetry();
}

/* ---- АУДИТ ---- */
// C.0: rendering деталей аудита. Backend отдаёт details либо dict, либо
// JSON-string. Пытаемся парсить; если valid — рендерим ключ:значение
// построчно (лучше читается чем «сплошная кишка»). fallback — raw text.
function _renderAuditDetails(raw){
  if(raw === null || raw === undefined || raw === '') return '';
  // Backend может отдать dict напрямую (asyncpg jsonb → object) или string.
  let obj = raw;
  if(typeof raw === 'string'){
    try { obj = JSON.parse(raw); } catch(e) { return `<code class="text-xs text-gray-400 break-all">${esc(raw)}</code>`; }
  }
  if(obj === null || typeof obj !== 'object') return `<code class="text-xs text-gray-400 break-all">${esc(String(obj))}</code>`;
  if(Array.isArray(obj) && obj.length === 0) return '<span class="text-gray-600 text-xs">—</span>';
  const rows = Array.isArray(obj)
    ? obj.map((v,i)=> `<span class="text-gray-500">[${i}]</span> <b class="text-gray-200">${esc(typeof v==='object'?JSON.stringify(v):String(v))}</b>`)
    : Object.keys(obj).map(k=>{
        const v = obj[k];
        const val = (typeof v === 'object' && v !== null) ? JSON.stringify(v) : String(v);
        return `<span class="text-gray-400">${esc(k)}:</span> <b class="text-gray-100 break-all">${esc(val)}</b>`;
      });
  if(!rows.length) return '<span class="text-gray-600 text-xs">—</span>';
  return `<pre class="text-[11px] leading-relaxed bg-gray-900/60 border border-gray-700/50 rounded-lg p-2 max-w-md whitespace-pre-wrap break-all">${rows.join('<br>')}</pre>`;
}

async function loadAudit(){
  const pref=document.getElementById('aud-filter').value;
  const qs=pref?'?action_prefix='+encodeURIComponent(pref):'';
  const j=await(await fetch('/admin/api/audit'+qs)).json();
  const rows=j.items||[];
  const tbody=document.getElementById('audit-rows');
  if(!rows.length){tbody.innerHTML='<tr><td colspan="5" class="text-gray-500 text-center py-8">Пусто</td></tr>';return;}
  tbody.innerHTML=rows.map(r=>{
    const ts=r.ts?r.ts.replace('T',' ').slice(0,19):'';
    const details=_renderAuditDetails(r.details);
    return `<tr class="border-t border-gray-700/50 align-top">
      <td class="px-3 py-2 text-gray-400 whitespace-nowrap font-mono text-xs">${esc(ts)}</td>
      <td class="px-3 py-2 text-blue-300 font-mono text-xs">${esc(r.who||'')}</td>
      <td class="px-3 py-2"><code class="text-green-400 text-xs">${esc(r.action||'')}</code></td>
      <td class="px-3 py-2 text-gray-300 text-xs">${esc(r.target||'')}</td>
      <td class="px-3 py-2">${details}</td></tr>`;
  }).join('');
}

/* ---- БОТ ---- */
let botSub='messages', botMessages=[], botButtons=[], botActions={}, botMenus=[], bcTimer=null;
function switchBot(s){
  botSub=s;
  ['messages','buttons','media','howto','broadcast'].forEach(n=>{
    document.getElementById('bot-'+n).classList.toggle('hidden', n!==s);
    document.getElementById('bsub-'+n).className='tabbtn text-sm '+(n===s?'bg-gray-700 font-semibold':'text-gray-400');
  });
  if(s==='messages') loadBotMessages();
  if(s==='buttons') loadBotButtons();
  if(s==='media') loadBotMedia();
  if(s==='howto') loadHowto();
  if(s==='broadcast') pollBroadcast();
}

/* ---- Карточки мастера «Инструкция» (core/howto.json) ----
   Набор карточек — на связку «устройство/приложение» (INCY на iPhone и на
   Android — разные шаги). Список наборов и блоков кнопок приходит с бэкенда
   (из apps.json), своего перечня во фронте не держим — иначе разъедется. */
let howtoSets={}, howtoOptions=[], howtoBlocks={}, howtoDefault=[], howtoKey='', howtoMaxKb=512, howtoTarget=-1;
let howtoDevices=[], howtoOsKeys=[], howtoStoreChoices=[];
async function loadHowto(){
  const host=document.getElementById('howto-cards');
  try{
    const j=await(await fetch('/admin/api/bot/howto')).json();
    if(j.status!=='ok'){ host.innerHTML='<div class="text-red-400 text-sm">'+esc(j.msg||'Ошибка')+'</div>'; return; }
    howtoSets=j.sets||{}; howtoOptions=j.options||[]; howtoBlocks=j.blocks||{};
    howtoDefault=j.default_steps||[]; howtoMaxKb=j.max_kb||512;
    howtoDevices=j.devices||[]; howtoOsKeys=j.os_keys||[];
    howtoStoreChoices=j.store_choices||[];
    const keys=Object.keys(howtoSets);
    howtoKey=keys.length?keys[0]:'';
    renderHowtoDevices(); renderHowtoSets(); renderHowto();
  }catch(e){ host.innerHTML='<div class="text-red-400 text-sm">Сбой сети</div>'; }
}
function renderHowtoDevices(){
  const host=document.getElementById('howto-devices');
  if(!host) return;
  host.innerHTML=howtoDevices.map((d,i)=>{
    const os=howtoOsKeys.map(k=>'<option value="'+esc(k)+'"'+(k===d.os?' selected':'')+'>'+esc(k)+'</option>').join('');
    return '<div class="flex gap-2 items-center">'
      +'<input type="text" data-i="'+i+'" value="'+esc(d.title||'')+'" placeholder="📱 Андроид"'
      +' oninput="howtoDevSet(+this.dataset.i,\'title\',this.value)"'
      +' class="flex-1 bg-black/60 border border-gray-700 rounded-lg px-2 py-1 text-xs focus:outline-none focus:border-blue-500">'
      +'<select data-i="'+i+'" onchange="howtoDevSet(+this.dataset.i,\'os\',this.value)"'
      +' class="bg-black/60 border border-gray-700 rounded-lg px-2 py-1 text-xs">'+os+'</select>'
      +'<input type="text" data-i="'+i+'" value="'+esc(d.key||'')+'" placeholder="имя набора"'
      +' oninput="howtoDevSet(+this.dataset.i,\'key\',this.value)"'
      +' class="w-32 bg-black/60 border border-gray-700 rounded-lg px-2 py-1 text-xs font-mono focus:outline-none focus:border-blue-500">'
      +'<input type="text" data-i="'+i+'" value="'+esc((d.stores||[]).join(', '))+'" placeholder="ссылки: все для платформы"'
      +' title="Через запятую: '+esc(howtoStoreChoices.join(', '))+'. Пусто — все ссылки платформы."'
      +' oninput="howtoDevStores(+this.dataset.i,this.value)"'
      +' class="w-56 bg-black/60 border border-gray-700 rounded-lg px-2 py-1 text-xs focus:outline-none focus:border-blue-500">'
      +'<button data-i="'+i+'" onclick="howtoDevMove(+this.dataset.i,-1)" class="bg-gray-700 hover:bg-gray-600 px-2 py-1 rounded-lg text-xs"><i class="fa-solid fa-arrow-up"></i></button>'
      +'<button data-i="'+i+'" onclick="howtoDevMove(+this.dataset.i,1)" class="bg-gray-700 hover:bg-gray-600 px-2 py-1 rounded-lg text-xs"><i class="fa-solid fa-arrow-down"></i></button>'
      +'<button data-i="'+i+'" onclick="howtoDevDel(+this.dataset.i)" class="bg-red-500/20 text-red-400 hover:bg-red-500/30 px-2 py-1 rounded-lg text-xs"><i class="fa-solid fa-trash"></i></button>'
      +'</div>';
  }).join('')||'<div class="text-[11px] text-gray-500">Своих кнопок нет — показываются платформы из apps.json.</div>';
}
function howtoDevStores(i,val){
  const d=howtoDevices[i]; if(!d) return;
  d.stores=String(val||'').split(',').map(x=>x.trim()).filter(Boolean);
}
function howtoDevSet(i,field,val){
  const d=howtoDevices[i]; if(!d) return;
  d[field]=val;
  if(field==='os'&&!d.key) d.key=val;
}
function howtoAddDevice(){
  const os=howtoOsKeys[0]||'iOS';
  howtoDevices.push({key:os,title:'',os:os});
  renderHowtoDevices();
}
function howtoDevDel(i){ howtoDevices.splice(i,1); renderHowtoDevices(); }
function howtoDevMove(i,d){
  const j=i+d; if(j<0||j>=howtoDevices.length) return;
  const t=howtoDevices[i]; howtoDevices[i]=howtoDevices[j]; howtoDevices[j]=t;
  renderHowtoDevices();
}
function setHowtoResult(txt,cls){
  const el=document.getElementById('howto-result');
  el.textContent=txt||''; el.className='text-sm '+(cls||'text-gray-400');
}
function howtoTitle(key){
  const o=howtoOptions.find(x=>x.key===key);
  return o?o.title:key;
}
function renderHowtoSets(){
  const sel=document.getElementById('howto-set');
  const keys=Object.keys(howtoSets);
  sel.innerHTML=keys.length
    ? keys.map(k=>'<option value="'+esc(k)+'"'+(k===howtoKey?' selected':'')+'>'+esc(howtoTitle(k))+'</option>').join('')
    : '<option value="">— наборов нет: везде три шага по умолчанию —</option>';
  const free=howtoOptions.filter(o=>!(o.key in howtoSets));
  document.getElementById('howto-new').innerHTML=free.length
    ? free.map(o=>'<option value="'+esc(o.key)+'">'+esc(o.title)+'</option>').join('')
    : '<option value="">— все наборы уже заведены —</option>';
}
function howtoSelectSet(){
  howtoKey=document.getElementById('howto-set').value||'';
  renderHowto();
}
function howtoAddSet(){
  const k=document.getElementById('howto-new').value||'';
  if(!k){ setHowtoResult('Все возможные наборы уже заведены','text-amber-400'); return; }
  if(k in howtoSets){ howtoKey=k; renderHowtoSets(); renderHowto(); return; }
  // Новый набор начинается копией трёх шагов по умолчанию — правим от рабочего,
  // а не с чистого листа.
  howtoSets[k]=JSON.parse(JSON.stringify(howtoDefault));
  howtoKey=k; renderHowtoSets(); renderHowto();
  setHowtoResult('Набор добавлен — не забудьте «Сохранить»','text-green-400');
}
async function howtoDeleteSet(){
  if(!howtoKey) return;
  if(!await uiConfirm('Удалить набор «'+howtoTitle(howtoKey)+'»? Эти устройства вернутся к общему набору.')) return;
  delete howtoSets[howtoKey];
  const keys=Object.keys(howtoSets); howtoKey=keys.length?keys[0]:'';
  renderHowtoSets(); renderHowto();
}
function howtoCards(){ return howtoSets[howtoKey]||[]; }
function howtoAddCard(){
  if(!howtoKey){ setHowtoResult('Сначала добавьте набор','text-amber-400'); return; }
  howtoCards().push({id:'step'+(howtoCards().length+1),text:'',media:'',blocks:[],buttons:[]});
  renderHowto();
}
function howtoDelCard(i){ howtoCards().splice(i,1); renderHowto(); }
function howtoMove(i,d){
  const a=howtoCards(), j=i+d;
  if(j<0||j>=a.length) return;
  const t=a[i]; a[i]=a[j]; a[j]=t; renderHowto();
}
function howtoSet(i,field,val){
  const c=howtoCards()[i]; if(!c) return;
  c[field]=val;
}
function howtoToggleBlock(i,block,on){
  const c=howtoCards()[i]; if(!c) return;
  c.blocks=(c.blocks||[]).filter(b=>b!==block);
  if(on) c.blocks.push(block);
}
function howtoBtnSet(i,bi,field,val){
  const c=howtoCards()[i]; if(!c||!c.buttons||!c.buttons[bi]) return;
  c.buttons[bi][field]=val;
}
function howtoAddBtn(i){
  const c=howtoCards()[i]; if(!c) return;
  c.buttons=c.buttons||[]; c.buttons.push({text:'',url:''}); renderHowto();
}
function howtoDelBtn(i,bi){
  const c=howtoCards()[i]; if(!c||!c.buttons) return;
  c.buttons.splice(bi,1); renderHowto();
}
function howtoPick(i){
  howtoTarget=i;
  const el=document.getElementById('howto-file'); el.value=''; el.click();
}
function howtoUploaded(input){
  const file=input.files&&input.files[0]; if(!file) return;
  const i=howtoTarget;
  if(file.size>howtoMaxKb*1024){ setHowtoResult('Файл больше '+howtoMaxKb+' КБ','text-red-400'); return; }
  setHowtoResult('Загрузка…','text-gray-400');
  const reader=new FileReader();
  reader.onload=async function(){
    try{
      const r=await fetch('/admin/api/landing/upload',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({mime:file.type, data_base64:reader.result, kind:'bot'})});
      if(r.status===413){ setHowtoResult('Файл не прошёл через nginx (413). Нужен больший client_max_body_size либо файл поменьше.','text-red-400'); return; }
      const j=await r.json();
      if(j.status==='ok'&&j.url){ howtoSet(i,'media',j.url); renderHowto(); setHowtoResult('Файл загружен — нажмите «Сохранить»','text-green-400'); }
      else setHowtoResult(j.msg||'Ошибка загрузки','text-red-400');
    }catch(e){ setHowtoResult('Сбой сети при загрузке','text-red-400'); }
  };
  reader.readAsDataURL(file);
}
function renderHowto(){
  const host=document.getElementById('howto-cards');
  if(!howtoKey){
    host.innerHTML='<div class="text-gray-500 text-sm py-6">Своих наборов нет — у всех три шага по умолчанию '
      +'(установка, добавить подписку, подключение). Нажмите «Набор», чтобы расписать свой порядок '
      +'для конкретного устройства и приложения.</div>';
    return;
  }
  host.innerHTML=howtoCards().map((c,i)=>{
    const blocks=Object.keys(howtoBlocks).map(b=>
      '<label class="flex items-center gap-1 text-xs text-gray-300 mr-3">'
      +'<input type="checkbox" data-i="'+i+'" data-b="'+esc(b)+'"'+((c.blocks||[]).indexOf(b)>=0?' checked':'')
      +' onchange="howtoToggleBlock(+this.dataset.i,this.dataset.b,this.checked)"> '+esc(howtoBlocks[b])+'</label>').join('');
    const buttons=(c.buttons||[]).map((b,bi)=>
      '<div class="flex gap-2 mt-1">'
      +'<input type="text" data-i="'+i+'" data-bi="'+bi+'" value="'+esc(b.text||'')+'" placeholder="Текст кнопки"'
      +' oninput="howtoBtnSet(+this.dataset.i,+this.dataset.bi,\'text\',this.value)"'
      +' class="flex-1 bg-black/60 border border-gray-700 rounded-lg px-2 py-1 text-xs focus:outline-none focus:border-blue-500">'
      +'<input type="text" data-i="'+i+'" data-bi="'+bi+'" value="'+esc(b.url||'')+'" placeholder="https://…"'
      +' oninput="howtoBtnSet(+this.dataset.i,+this.dataset.bi,\'url\',this.value)"'
      +' class="flex-1 bg-black/60 border border-gray-700 rounded-lg px-2 py-1 text-xs font-mono focus:outline-none focus:border-blue-500">'
      +'<button data-i="'+i+'" data-bi="'+bi+'" onclick="howtoDelBtn(+this.dataset.i,+this.dataset.bi)"'
      +' class="bg-gray-700 hover:bg-gray-600 px-2 rounded-lg text-xs"><i class="fa-solid fa-xmark"></i></button></div>').join('');
    const thumb=c.media&&c.media!=='off'?botMediaThumb(c.media):'';
    return '<div class="bg-gray-800 rounded-2xl p-3 border border-gray-700">'
      +'<div class="flex items-center gap-2 mb-2">'
      +'<span class="text-xs bg-gray-700 text-gray-300 px-2 py-0.5 rounded">Шаг '+(i+1)+'</span>'
      +'<input type="text" data-i="'+i+'" value="'+esc(c.id||'')+'" placeholder="имя (латиницей)"'
      +' oninput="howtoSet(+this.dataset.i,\'id\',this.value)"'
      +' class="w-40 bg-black/60 border border-gray-700 rounded-lg px-2 py-1 text-xs font-mono focus:outline-none focus:border-blue-500">'
      +'<div class="ml-auto flex gap-1">'
      +'<button data-i="'+i+'" onclick="howtoMove(+this.dataset.i,-1)" class="bg-gray-700 hover:bg-gray-600 px-2 py-1 rounded-lg text-xs"><i class="fa-solid fa-arrow-up"></i></button>'
      +'<button data-i="'+i+'" onclick="howtoMove(+this.dataset.i,1)" class="bg-gray-700 hover:bg-gray-600 px-2 py-1 rounded-lg text-xs"><i class="fa-solid fa-arrow-down"></i></button>'
      +'<button data-i="'+i+'" onclick="howtoDelCard(+this.dataset.i)" class="bg-red-500/20 text-red-400 hover:bg-red-500/30 px-2 py-1 rounded-lg text-xs"><i class="fa-solid fa-trash"></i></button>'
      +'</div></div>'
      +'<textarea data-i="'+i+'" rows="3" placeholder="Текст карточки (HTML, {app} — название приложения)"'
      +' oninput="howtoSet(+this.dataset.i,\'text\',this.value)"'
      +' class="w-full bg-black/60 border border-gray-700 rounded-lg px-2 py-1 text-xs focus:outline-none focus:border-blue-500 resize-y">'+esc(c.text||'')+'</textarea>'
      +'<div class="text-[11px] text-gray-500 mt-1">Оставьте текст пустым и укажите ключ из «Сообщений бота»:</div>'
      +'<input type="text" data-i="'+i+'" value="'+esc(c.text_key||'')+'" placeholder="instruction_step1 (необязательно)"'
      +' oninput="howtoSet(+this.dataset.i,\'text_key\',this.value)"'
      +' class="w-full mt-1 bg-black/60 border border-gray-700 rounded-lg px-2 py-1 text-xs font-mono focus:outline-none focus:border-blue-500">'
      +'<div class="flex flex-wrap items-center mt-2">'+blocks+'</div>'
      +'<div class="flex items-center gap-2 mt-2">'
      +'<div class="w-14 flex-shrink-0 flex items-center justify-center">'+thumb+'</div>'
      +'<input type="text" data-i="'+i+'" value="'+esc(c.media||'')+'" placeholder="картинка/видео: пусто — общее правило, off — без медиа"'
      +' oninput="howtoSet(+this.dataset.i,\'media\',this.value)"'
      +' class="flex-1 bg-black/60 border border-gray-700 rounded-lg px-2 py-1 text-xs font-mono focus:outline-none focus:border-blue-500">'
      +'<button data-i="'+i+'" onclick="howtoPick(+this.dataset.i)" class="bg-gray-700 hover:bg-gray-600 px-2 py-1 rounded-lg text-xs"><i class="fa-solid fa-upload mr-1"></i> файл</button>'
      +'</div>'
      +'<div class="mt-2"><div class="text-[11px] text-gray-500">Свои кнопки-ссылки (например «Как сменить регион App Store»):</div>'
      +buttons
      +'<button data-i="'+i+'" onclick="howtoAddBtn(+this.dataset.i)" class="mt-1 bg-gray-700 hover:bg-gray-600 px-2 py-1 rounded-lg text-xs"><i class="fa-solid fa-plus mr-1"></i> кнопка</button>'
      +'</div></div>';
  }).join('')||'<div class="text-gray-500 text-sm py-6">В наборе нет карточек — добавьте первую.</div>';
}
async function saveHowto(){
  setHowtoResult('Сохранение…','text-gray-400');
  try{
    const j=await(await fetch('/admin/api/bot/howto',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({sets:howtoSets, devices:howtoDevices})})).json();
    if(j.status!=='ok'){ setHowtoResult(j.msg||'Ошибка','text-red-400'); return; }
    howtoSets=j.sets||{}; howtoDevices=j.devices||howtoDevices;
    if(!(howtoKey in howtoSets)){ const k=Object.keys(howtoSets); howtoKey=k.length?k[0]:''; }
    renderHowtoDevices(); renderHowtoSets(); renderHowto();
    setHowtoResult((j.rejected&&j.rejected.length)
      ? ('Сохранено. Не записаны наборы: '+j.rejected.join(', ')+' (нет годных карточек или неизвестный ключ)')
      : 'Сохранено — бот подхватит сразу', (j.rejected&&j.rejected.length)?'text-amber-400':'text-green-400');
  }catch(e){ setHowtoResult('Сбой сети','text-red-400'); }
}

/* ---- Картинка/видео ЭКРАНОВ бота (карта BOT_SCREEN_MEDIA в business_settings) ----
   Экраны и их названия приходят с бэкенда (bot_content.screen_media_slots) — второго
   списка экранов во фронте не держим, иначе разъедется с ботом. Значение: пусто =
   «как у всех» (бренд-баннер), off = без медиа, адрес = своя картинка/видео. */
let botMediaSlots=[], botMediaMap={}, botMediaDefault='', botMediaMaxKb=512, botMediaTarget='';
async function loadBotMedia(){
  const host=document.getElementById('bot-media-list');
  try{
    const j=await(await fetch('/admin/api/bot/screen-media')).json();
    if(j.status!=='ok'){ host.innerHTML='<div class="text-red-400 text-sm">'+esc(j.msg||'Ошибка')+'</div>'; return; }
    botMediaSlots=j.slots||[]; botMediaMap=j.map||{};
    botMediaDefault=j.default_url||''; botMediaMaxKb=j.max_kb||512;
    if(j.raw_invalid) setBotMediaResult('В business_settings лежал битый BOT_SCREEN_MEDIA — форма начата с пустой карты.','text-amber-400');
    renderBotMedia();
  }catch(e){ host.innerHTML='<div class="text-red-400 text-sm">Сбой сети</div>'; }
}
function setBotMediaResult(txt,cls){
  const el=document.getElementById('bot-media-result');
  el.textContent=txt||''; el.className='text-sm '+(cls||'text-gray-400');
}
function botMediaThumb(url){
  if(!url) return '';
  const u=url.split('?')[0].toLowerCase();
  if(u.endsWith('.mp4')) return '<video src="'+esc(url)+'" muted loop autoplay playsinline class="h-10 rounded-lg bg-black"></video>';
  return '<img src="'+esc(url)+'" class="h-10 rounded-lg bg-black object-contain">';
}
function renderBotMedia(){
  document.getElementById('bot-media-list').innerHTML=botMediaSlots.map(sl=>{
    const v=botMediaMap[sl.key]||'';
    let state, thumb='';
    if(v==='off'){ state='<span class="text-[11px] bg-gray-700 text-gray-300 px-1.5 py-0.5 rounded">без медиа</span>'; }
    else if(v){ state='<span class="text-[11px] bg-green-900/60 text-green-300 px-1.5 py-0.5 rounded">своё</span>'; thumb=botMediaThumb(v); }
    else { state='<span class="text-[11px] bg-gray-700 text-gray-400 px-1.5 py-0.5 rounded">по умолчанию</span>';
           thumb=(sl.key==='*')?botMediaThumb(botMediaDefault):''; }
    return '<div class="bg-gray-800 rounded-2xl p-3 border border-gray-700 flex items-center gap-3">'
      +'<div class="w-14 flex-shrink-0 flex items-center justify-center">'+thumb+'</div>'
      +'<div class="min-w-0 flex-1">'
      +'<div class="font-semibold text-sm flex items-center gap-2">'+esc(sl.title||sl.key)+' '+state+'</div>'
      +'<div class="text-[11px] text-gray-500 font-mono truncate">'+esc(sl.key)+'</div>'
      +'<input type="text" data-k="'+esc(sl.key)+'" value="'+esc(v)+'" oninput="botMediaSet(this.dataset.k,this.value,false)"'
      +' placeholder="пусто — как у всех" class="w-full mt-1 bg-black/60 border border-gray-700 rounded-lg px-2 py-1 text-xs font-mono focus:outline-none focus:border-blue-500"></div>'
      +'<div class="flex flex-col gap-1 flex-shrink-0">'
      +'<button data-k="'+esc(sl.key)+'" onclick="botMediaPick(this.dataset.k)" class="bg-gray-700 hover:bg-gray-600 px-2 py-1 rounded-lg text-xs"><i class="fa-solid fa-upload mr-1"></i> файл</button>'
      +'<button data-k="'+esc(sl.key)+'" onclick="botMediaSet(this.dataset.k,\'off\',true)" class="bg-gray-700 hover:bg-gray-600 px-2 py-1 rounded-lg text-xs">без медиа</button>'
      +'<button data-k="'+esc(sl.key)+'" onclick="botMediaSet(this.dataset.k,\'\',true)" class="bg-gray-700 hover:bg-gray-600 px-2 py-1 rounded-lg text-xs">сбросить</button>'
      +'</div></div>';
  }).join('');
}
function botMediaSet(key,val,rerender){
  const v=(val||'').trim();
  if(v) botMediaMap[key]=v; else delete botMediaMap[key];
  if(rerender) renderBotMedia();
}
function botMediaPick(key){
  botMediaTarget=key;
  const el=document.getElementById('bot-media-file'); el.value=''; el.click();
}
function botMediaUploaded(input){
  const file=input.files&&input.files[0]; if(!file) return;
  const key=botMediaTarget;
  if(file.size>botMediaMaxKb*1024){ setBotMediaResult('Файл больше '+botMediaMaxKb+' КБ','text-red-400'); return; }
  setBotMediaResult('Загрузка…','text-gray-400');
  const reader=new FileReader();
  reader.onload=async function(){
    try{
      const r=await fetch('/admin/api/landing/upload',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({mime:file.type, data_base64:reader.result, kind:'bot'})});
      if(r.status===413){ setBotMediaResult('Файл не прошёл через nginx (413). Нужен больший client_max_body_size либо файл поменьше.','text-red-400'); return; }
      const j=await r.json();
      if(j.status==='ok'&&j.url){ botMediaSet(key,j.url,true); setBotMediaResult('Файл загружен — нажмите «Сохранить»','text-green-400'); }
      else setBotMediaResult(j.msg||'Ошибка загрузки','text-red-400');
    }catch(e){ setBotMediaResult('Сбой сети при загрузке','text-red-400'); }
  };
  reader.readAsDataURL(file);
}
async function saveBotMedia(){
  setBotMediaResult('Сохранение…','text-gray-400');
  try{
    const j=await(await fetch('/admin/api/bot/screen-media',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({map:botMediaMap})})).json();
    if(j.status!=='ok'){ setBotMediaResult(j.msg||'Ошибка','text-red-400'); return; }
    botMediaMap=j.map||{}; renderBotMedia();
    const bad=(j.rejected||[]);
    if(bad.length) setBotMediaResult('Сохранено, но не приняты адреса: '+bad.join(', ')+' (нужен https://… или /путь)','text-amber-400');
    else setBotMediaResult('✓ Сохранено — бот подхватит сразу','text-green-400');
  }catch(e){ setBotMediaResult('Сбой сети','text-red-400'); }
}
async function loadBotMessages(){
  const j=await(await fetch('/admin/api/bot/messages')).json(); botMessages=j.items||[];
  // Подгружаем actions для списка cmd: в модалке редактирования сообщений.
  if(!Object.keys(botActions).length){
    try{ const jb=await(await fetch('/admin/api/bot/buttons')).json();
      botActions=jb.actions||{}; }catch(e){}
  }
  document.getElementById('messages-list').innerHTML=botMessages.map(m=>{
    // Значок статуса: помогает понять «та ли это версия и нужна ли».
    let badge='';
    if(m.orphan) badge='<span class="text-[10px] bg-red-900/60 text-red-300 px-1.5 py-0.5 rounded" title="Ключа больше нет в коде — бот это сообщение не отправляет">не используется</span>';
    else if(m.customized) badge='<span class="text-[10px] bg-amber-900/60 text-amber-300 px-1.5 py-0.5 rounded" title="Текст изменён через админку и отличается от стандартного">изменено</span>';
    else badge='<span class="text-[10px] bg-gray-700 text-gray-400 px-1.5 py-0.5 rounded" title="Стандартный текст из кода">по умолчанию</span>';
    return `
    <div class="bg-gray-800 rounded-2xl p-4 border border-gray-700 flex items-center justify-between gap-3">
      <div class="min-w-0"><div class="font-semibold flex items-center gap-2">${esc(m.title||m.key)} ${badge}</div>
      <div class="text-[11px] text-gray-500 font-mono truncate">${esc(m.key)}</div>
      <div class="text-xs text-gray-500 truncate mt-1">${esc((m.text||'').slice(0,90))}…</div></div>
      <button onclick="openBotMessage('${esc(m.key)}')" class="bg-gray-700 hover:bg-gray-600 px-3 py-1.5 rounded-lg text-sm flex-shrink-0"><i class="fa-solid fa-pen mr-1"></i> Изменить</button>
    </div>`;}).join('');
}
function openBotMessage(key){
  const m=botMessages.find(x=>x.key===key); if(!m)return;
  document.getElementById('bm-title').innerText=m.title||key;
  let ph = m.placeholders?('Плейсхолдеры: '+m.placeholders+' ⋅ '):'';
  ph += 'Inline-кнопки: [[Текст|url:https://...]] или [[Текст|cmd:NAME]] ⋅ '
      + 'Цвет: 3-й параметр [[Текст|cmd:NAME|синий]] — синий/зелёный/красный';
  document.getElementById('bm-ph').innerText=ph;
  document.getElementById('bm-key').value=key;
  document.getElementById('bm-text').value=m.text||'';
  // Статус-плашка: честно говорим, стандартный это текст, изменённый или
  // неиспользуемый — и показываем «Сбросить» только когда есть что сбрасывать.
  const stEl=document.getElementById('bm-status'), rsEl=document.getElementById('bm-reset');
  if(m.orphan){
    stEl.className='text-xs mb-2 p-2 rounded-lg bg-red-900/40 text-red-300';
    stEl.textContent='Этого ключа больше нет в коде — бот такое сообщение не отправляет. «Сбросить» удалит его из БД.';
    stEl.classList.remove('hidden'); rsEl.classList.remove('hidden');
  } else if(m.customized){
    stEl.className='text-xs mb-2 p-2 rounded-lg bg-amber-900/40 text-amber-300';
    stEl.textContent='Текст изменён через админку и отличается от стандартного. «Сбросить» вернёт актуальный текст из кода.';
    stEl.classList.remove('hidden'); rsEl.classList.remove('hidden');
  } else {
    stEl.classList.add('hidden'); rsEl.classList.add('hidden');
  }
  // Список доступных cmd: имён (из ACTION_HANDLERS, отдаётся через botActions)
  const listEl=document.getElementById('bm-cmds-list');
  const wrapEl=document.getElementById('bm-cmds');
  if(botActions && Object.keys(botActions).length){
    listEl.innerHTML=Object.entries(botActions).sort().map(([name,label])=>
      `<button type="button" onclick="insertCmd('${name}','${esc(label).replace(/'/g,"&#39;")}')"
        class="bg-gray-800 hover:bg-blue-600/30 border border-gray-700 hover:border-blue-500 text-blue-300 px-2 py-0.5 rounded font-mono"
        title="${esc(label)}"><code>${name}</code></button>`).join('');
    wrapEl.classList.remove('hidden');
  } else { wrapEl.classList.add('hidden'); }
  showModal('botmsg-modal');
}
function insertCmd(name,label){
  const ta=document.getElementById('bm-text');
  const tpl='[['+label+'|cmd:'+name+']]';
  const s=ta.selectionStart, e=ta.selectionEnd, v=ta.value;
  ta.value=v.slice(0,s)+tpl+v.slice(e);
  ta.focus();
  ta.selectionStart=ta.selectionEnd=s+tpl.length;
}
// Красит ПОСЛЕДНЮЮ кнопку [[...]] в тексте: добавляет/меняет 3-й сегмент цвета.
// color='' → убирает цвет. Только синий/зелёный/красный (Bot API 9.4).
function appendBtnColor(color){
  const ta=document.getElementById('bm-text');
  const v=ta.value;
  // Находим последнюю [[...]] (без вложенных ]]).
  const re=/\[\[[^\]]*\]\]/g; let m, last=null;
  while((m=re.exec(v))!==null) last=m;
  if(!last){ alert('Сначала вставь кнопку (клик по имени действия выше), потом задай цвет.'); return; }
  const btn=last[0];                       // напр. [[Текст|cmd:main_menu|синий]]
  const inner=btn.slice(2,-2);             // Текст|cmd:main_menu|синий
  const parts=inner.split('|');
  // parts[0]=label, parts[1]=target(cmd:/url:), parts[2..]=старый цвет (если был)
  const base=parts.slice(0,2).join('|');
  const rebuilt='[['+base+(color?('|'+color):'')+']]';
  ta.value=v.slice(0,last.index)+rebuilt+v.slice(last.index+btn.length);
  ta.focus();
}
async function saveBotMessage(){
  const key=document.getElementById('bm-key').value, text=document.getElementById('bm-text').value;
  const j=await(await fetch('/admin/api/bot/message/save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({key,text})})).json();
  if(j.status==='ok'){closeModal();loadBotMessages();}else alert(j.msg||'Ошибка');
}
async function resetBotMessage(){
  const key=document.getElementById('bm-key').value;
  const m=botMessages.find(x=>x.key===key);
  const q=(m&&m.orphan)?('Удалить неиспользуемое сообщение «'+key+'» из БД?')
                       :('Вернуть стандартный текст для «'+key+'»? Ваши правки будут потеряны.');
  if(!await uiConfirm(q))return;
  const j=await(await fetch('/admin/api/bot/message/reset',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({key})})).json();
  if(j.status==='ok'){closeModal();loadBotMessages();}else alert(j.msg||'Ошибка');
}
async function loadBotButtons(){
  const j=await(await fetch('/admin/api/bot/buttons')).json();
  botButtons=j.items||[]; botActions=j.actions||{}; botMenus=j.menus||[];
  if(!botMessages.length){const jm=await(await fetch('/admin/api/bot/messages')).json(); botMessages=jm.items||[];}
  const byMenu={}; botButtons.forEach(b=>{(byMenu[b.menu]=byMenu[b.menu]||[]).push(b);});
  const menus=Object.keys(byMenu);
  const box=document.getElementById('buttons-list');
  if(!menus.length){box.innerHTML='<div class="text-gray-500 text-center py-8">Кнопок нет</div>';return;}
  box.innerHTML=menus.map(menu=>`
    <div><div class="text-xs font-bold text-gray-500 uppercase tracking-wider mb-2">Меню: ${esc(menu)}</div>
    ${byMenu[menu].map(b=>{
      const dot=b.enabled?'bg-green-500':'bg-gray-600';
      const kindLabel=b.kind==='message'?('сообщение: '+esc(b.msg_key||'')):('действие: '+esc(botActions[b.action]||b.action));
      return `<div class="bg-gray-800 rounded-xl p-3 border border-gray-700 flex items-center justify-between gap-2 mb-2">
        <div class="min-w-0"><div class="font-semibold flex items-center gap-2"><span class="w-2 h-2 rounded-full ${dot}"></span> ${esc(b.text)}</div>
        <div class="text-xs text-gray-500 mt-0.5">ряд ${b.row}·поз ${b.position} · ${kindLabel}</div></div>
        <div class="flex items-center gap-1.5 flex-shrink-0">
          <button onclick="toggleBotButton(${b.id})" class="bg-gray-700 hover:bg-gray-600 w-9 h-9 rounded-lg"><i class="fa-solid fa-power-off ${b.enabled?'text-green-400':'text-gray-500'}"></i></button>
          <button onclick="openBtnModal(${b.id})" class="bg-gray-700 hover:bg-gray-600 w-9 h-9 rounded-lg"><i class="fa-solid fa-pen"></i></button>
          <button onclick="deleteBotButton(${b.id})" class="bg-red-600/20 text-red-400 hover:bg-red-600/30 w-9 h-9 rounded-lg"><i class="fa-solid fa-trash-can"></i></button>
        </div></div>`;
    }).join('')}</div>`).join('');
}
function bbKindChange(){
  const k=document.getElementById('bb-kind').value;
  document.getElementById('bb-action-wrap').classList.toggle('hidden', k!=='action');
  document.getElementById('bb-msg-wrap').classList.toggle('hidden', k!=='message');
}
function openBtnModal(id){
  const b=id?botButtons.find(x=>x.id===id):null;
  document.getElementById('bb-title').innerText=b?'Изменить кнопку':'Новая кнопка';
  document.getElementById('bb-id').value=b?b.id:'';
  document.getElementById('bb-menu').innerHTML=botMenus.map(m=>`<option value="${esc(m)}">${esc(m)}</option>`).join('');
  document.getElementById('bb-action').innerHTML=Object.entries(botActions).map(([k,v])=>`<option value="${esc(k)}">${esc(v)}</option>`).join('');
  document.getElementById('bb-msg').innerHTML=botMessages.length?botMessages.map(m=>`<option value="${esc(m.key)}">${esc(m.title||m.key)}</option>`).join(''):'<option value="">— нет сообщений —</option>';
  document.getElementById('bb-text').value=b?b.text:'';
  document.getElementById('bb-menu').value=b?b.menu:(botMenus[0]||'main');
  document.getElementById('bb-kind').value=b?b.kind:'action';
  document.getElementById('bb-action').value=(b&&b.kind==='action')?b.action:'cabinet';
  document.getElementById('bb-msg').value=(b&&b.msg_key)?b.msg_key:'';
  document.getElementById('bb-row').value=b?b.row:0;
  document.getElementById('bb-pos').value=b?b.position:0;
  document.getElementById('bb-enabled').checked=b?b.enabled:true;
  bbKindChange();
  showModal('botbtn-modal');
}
async function saveBotButton(){
  const kind=document.getElementById('bb-kind').value;
  const body={id:document.getElementById('bb-id').value||null,
    menu:document.getElementById('bb-menu').value,
    text:document.getElementById('bb-text').value.trim(), kind,
    action: kind==='message'?'message':document.getElementById('bb-action').value,
    msg_key: kind==='message'?document.getElementById('bb-msg').value:null,
    row:parseInt(document.getElementById('bb-row').value)||0,
    position:parseInt(document.getElementById('bb-pos').value)||0,
    enabled:document.getElementById('bb-enabled').checked};
  if(!body.text){alert('Укажите текст кнопки');return;}
  if(kind==='message' && !body.msg_key){alert('Выберите сообщение');return;}
  const j=await(await fetch('/admin/api/bot/button/save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json();
  if(j.status==='ok'){closeModal();loadBotButtons();}else alert(j.msg||'Ошибка');
}
async function toggleBotButton(id){await fetch('/admin/api/bot/button/toggle',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id})});loadBotButtons();}
async function deleteBotButton(id){if(!await uiConfirm('Удалить кнопку?'))return;await fetch('/admin/api/bot/button/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id})});loadBotButtons();}

/* ---- РАССЫЛКА ---- */
async function startBroadcast(){
  const text=document.getElementById('bc-text').value.trim();
  if(!text){alert('Введите текст');return;}
  if(!await uiConfirm('Отправить сообщение ВСЕМ пользователям бота?'))return;
  const j=await(await fetch('/admin/api/broadcast/start',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text})})).json();
  if(j.status!=='ok'){alert(j.msg||'Ошибка');return;}
  pollBroadcast();
}
async function pollBroadcast(){
  const j=await(await fetch('/admin/api/broadcast/status')).json(); const p=j.progress||{};
  const el=document.getElementById('bc-progress'), btn=document.getElementById('bc-start');
  if(p.running){
    btn.disabled=true; btn.classList.add('opacity-50','cursor-not-allowed');
    el.innerHTML=`⏳ Отправлено ${p.sent}/${p.total}, ошибок ${p.failed}`;
    clearTimeout(bcTimer); bcTimer=setTimeout(pollBroadcast,1500);
  } else {
    btn.disabled=false; btn.classList.remove('opacity-50','cursor-not-allowed');
    el.innerHTML=p.total?(`✅ Готово: отправлено ${p.sent}/${p.total}, ошибок ${p.failed}`+(p.last_error?` · ${esc(p.last_error)}`:'')):'';
  }
}

/* ---- СИСТЕМА ---- */
async function loadSystem(){
  const j=await(await fetch('/admin/api/system/status')).json();
  setSt('sihabot', j.sihabot); setSt('sihaweb', j.sihaweb);
}
function setSt(name,val){
  const el=document.getElementById('st-'+name); if(!el)return;
  el.innerText=val||'?';
  el.className='text-xs px-2 py-0.5 rounded-full '+(val==='active'?'bg-green-500/20 text-green-400':'bg-red-500/20 text-red-400');
}
async function restartService(name){
  if(!await uiConfirm('Перезапустить '+name+'?'))return;
  const el=document.getElementById('sys-result'); el.classList.remove('hidden'); el.className='text-sm mt-4 text-gray-300'; el.innerText='Выполняю...';
  const j=await(await fetch('/admin/api/system/restart',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({service:name})})).json();
  el.className='text-sm mt-4 '+(j.status==='ok'?'text-green-400':'text-red-400');
  el.innerText=(j.status==='ok'?'✅ ':'❌ ')+(j.msg||'');
  setTimeout(loadSystem,2500);
}

/* ---- ОБЩЕЕ ---- */
function showModal(id){document.getElementById('backdrop').classList.remove('hidden');document.getElementById(id).classList.add('modal-active');}
function closeModal(){document.getElementById('backdrop').classList.add('hidden');document.querySelectorAll('.modal-active').forEach(el=>el.classList.remove('modal-active'));}
// toast(msg,type,ms) — исчезающее уведомление в углу вместо браузерного alert()
// (тот блокирует и выглядит «системной модалкой сайта»). type: ok|err|info. Самодостаточно
// (контейнер/стили создаёт сам — HTML/CSS править не нужно). Клик по тосту закрывает.
function toast(msg,type,ms){
  type=type||'ok'; ms=ms||4000;
  let c=document.getElementById('toast-wrap');
  if(!c){ c=document.createElement('div'); c.id='toast-wrap';
    c.style.cssText='position:fixed;z-index:9999;right:16px;bottom:16px;display:flex;flex-direction:column;gap:8px;max-width:360px';
    document.body.appendChild(c); }
  const col={ok:'#065f46',err:'#7f1d1d',info:'#1e3a5f'}[type]||'#1e293b';
  const el=document.createElement('div');
  el.style.cssText='background:'+col+';color:#e6e6e6;border:1px solid rgba(255,255,255,.14);border-radius:10px;padding:11px 14px;font-size:13px;line-height:1.35;box-shadow:0 6px 24px rgba(0,0,0,.4);opacity:0;transform:translateY(8px);transition:opacity .2s,transform .2s;cursor:pointer;word-break:break-word';
  el.textContent=String(msg==null?'':msg);
  el.onclick=()=>el.remove();
  c.appendChild(el);
  requestAnimationFrame(()=>{el.style.opacity='1';el.style.transform='none';});
  setTimeout(()=>{el.style.opacity='0';el.style.transform='translateY(8px)';setTimeout(()=>el.remove(),250);},ms);
}
// uiConfirm/uiPrompt — Promise-модалки вместо браузерных системных диалогов (те в Telegram-
// webview сворачивают приложение и выглядят «системно»). uiConfirm→Promise<bool>,
// uiPrompt→Promise<string|null>. Esc/клик по фону = отмена, Enter = ок.
// Эвристика «это ошибка?»: ❌/сбой/… ИЛИ «ошибок N» с N≥1. «ошибок 0» — НЕ ошибка
// (прежний голый /ошиб/ красил успешную сводку «Обновлено 7, ошибок 0» в красный).
function _alertIsErr(m){ return /❌|сбой|не удал|неверн|обязател|укажите|введите|нет /i.test(m)
  || /ошиб\w*[:\s]+[1-9]/i.test(m); }
// Перехват нативного alert():
//  • МНОГОСТРОЧНЫЙ текст (сводка «что обновилось / где ошибка») → ПЕРСИСТЕНТНАЯ модалка
//    uiAlert — её надо прочитать, она не должна исчезать (просьба владельца);
//  • короткое однострочное уведомление → исчезающий toast (не блокирует, не «системно»).
window.alert=function(m){ m=String(m==null?'':m);
  if(m.indexOf('\n')>=0){ uiAlert(m); }
  else { toast(m, _alertIsErr(m)?'err':'info'); } };
function _uiModal(buildBody, onOk){
  return new Promise(function(resolve){
    const wrap=document.createElement('div');
    wrap.style.cssText='position:fixed;inset:0;z-index:10000;background:rgba(0,0,0,.55);display:flex;align-items:center;justify-content:center;padding:16px';
    const box=document.createElement('div');
    box.style.cssText='background:#1e2330;color:#e6e6e6;border:1px solid rgba(255,255,255,.14);border-radius:14px;max-width:440px;width:100%;padding:22px;box-shadow:0 12px 44px rgba(0,0,0,.55)';
    box.innerHTML=buildBody();
    wrap.appendChild(box); document.body.appendChild(wrap);
    function done(v){ wrap.remove(); document.removeEventListener('keydown',onKey); resolve(v); }
    function onKey(e){ if(e.key==='Escape'){done(onOk(box,false));} else if(e.key==='Enter'&&e.target.tagName!=='TEXTAREA'){done(onOk(box,true));} }
    box.querySelector('[data-yes]').onclick=()=>done(onOk(box,true));
    box.querySelector('[data-no]').onclick=()=>done(onOk(box,false));
    wrap.onclick=(e)=>{ if(e.target===wrap) done(onOk(box,false)); };
    document.addEventListener('keydown',onKey);
    const f=box.querySelector('input,textarea')||box.querySelector('[data-yes]'); if(f)f.focus();
  });
}
function uiConfirm(message,opts){
  opts=opts||{};
  const danger=!!opts.danger;
  return _uiModal(()=>(
    '<div style="font-size:16px;font-weight:600;margin-bottom:10px">'+esc(opts.title||'Подтверждение')+'</div>'+
    '<div style="font-size:14px;line-height:1.45;opacity:.9;white-space:pre-wrap;margin-bottom:18px">'+esc(message)+'</div>'+
    '<div style="display:flex;gap:10px;justify-content:flex-end">'+
      '<button data-no style="background:#374151;color:#e6e6e6;border:0;border-radius:9px;padding:9px 16px;font-size:14px;cursor:pointer">'+esc(opts.cancelText||'Отмена')+'</button>'+
      '<button data-yes style="background:'+(danger?'#b91c1c':'#2563eb')+';color:#fff;border:0;border-radius:9px;padding:9px 16px;font-size:14px;font-weight:600;cursor:pointer">'+esc(opts.okText||'Да')+'</button>'+
    '</div>'
  ), (box,ok)=>ok);
}
function uiPrompt(message,def,opts){
  opts=opts||{};
  return _uiModal(()=>(
    '<div style="font-size:16px;font-weight:600;margin-bottom:10px">'+esc(opts.title||'Ввод')+'</div>'+
    '<div style="font-size:14px;line-height:1.45;opacity:.9;white-space:pre-wrap;margin-bottom:12px">'+esc(message)+'</div>'+
    '<input type="'+(opts.password?'password':'text')+'" value="'+esc(def||'')+'" style="width:100%;box-sizing:border-box;background:#0f1117;border:1px solid #374151;color:#e6e6e6;border-radius:9px;padding:9px 12px;font-size:14px;margin-bottom:16px">'+
    '<div style="display:flex;gap:10px;justify-content:flex-end">'+
      '<button data-no style="background:#374151;color:#e6e6e6;border:0;border-radius:9px;padding:9px 16px;font-size:14px;cursor:pointer">Отмена</button>'+
      '<button data-yes style="background:#2563eb;color:#fff;border:0;border-radius:9px;padding:9px 16px;font-size:14px;font-weight:600;cursor:pointer">ОК</button>'+
    '</div>'
  ), (box,ok)=>ok?(box.querySelector('input').value):null);
}
// uiAlert(message,opts) — ПЕРСИСТЕНТНАЯ кастомная модалка (в отличие от исчезающего toast):
// для РЕЗУЛЬТАТОВ, которые нужно прочитать целиком (что обновилось / где ошибка). Тело
// скроллится (длинные списки по серверам), сохраняет переносы. OK/Esc/клик-фон закрывают.
// Цвет шапки — по эвристике ошибки (opts.type='err'|'ok' переопределяет). Promise<void>.
function uiAlert(message,opts){
  opts=opts||{};
  const err = opts.type==='err' || (opts.type==null && _alertIsErr(String(message==null?'':message)));
  const accent = err?'#b91c1c':'#2563eb';
  const title = opts.title || (err?'Результат — есть ошибки':'Результат');
  return _uiModal(()=>(
    '<div style="font-size:16px;font-weight:600;margin-bottom:12px;color:'+(err?'#fca5a5':'#93c5fd')+'">'+esc(title)+'</div>'+
    '<div style="font-size:13px;line-height:1.5;opacity:.95;white-space:pre-wrap;word-break:break-word;max-height:60vh;overflow:auto;margin-bottom:18px">'+esc(message)+'</div>'+
    '<div style="display:flex;gap:10px;justify-content:flex-end">'+
      '<button data-no style="display:none" aria-hidden="true"></button>'+
      '<button data-yes style="background:'+accent+';color:#fff;border:0;border-radius:9px;padding:9px 18px;font-size:14px;font-weight:600;cursor:pointer">Закрыть</button>'+
    '</div>'
  ), (box,ok)=>ok);
}
function copyText(enc,btn){try{navigator.clipboard.writeText(decodeURIComponent(enc));if(btn){const o=btn.innerHTML;btn.innerHTML='<i class="fa-solid fa-check"></i> ок';setTimeout(()=>btn.innerHTML=o,1200);}}catch(e){}}
// esc: экранируем И одинарную кавычку с backtick'ом. Раньше их не было, и
// любой innerHTML с атрибутом в ОДИНАРНЫХ кавычках (value='${esc(x)}')
// оставался уязвим к выходу из атрибута на пользовательских данных
// (username/имя устройства) — хранимый XSS в браузере админа.
function esc(s){return String(s==null?'':s).replace(/[&<>"'`]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;','`':'&#96;'}[c]));}

/* ---- DASHBOARD ---- */
function fmtBytes2(n){
  n=Number(n)||0;
  if(n<1024)return n+' Б';
  const units=['КБ','МБ','ГБ','ТБ'];
  for(const u of units){n/=1024;if(n<1024)return (n>=100?n.toFixed(0):n.toFixed(1))+' '+u;}
  return n.toFixed(1)+' ТБ';
}
function kpiCard(title, value, sub, color){
  color = color || 'gray';
  const colors={
    gray:'border-gray-700 bg-gray-800',
    green:'border-green-500/30 bg-green-600/10',
    blue:'border-blue-500/30 bg-blue-600/10',
    yellow:'border-yellow-500/30 bg-yellow-600/10',
    red:'border-red-500/30 bg-red-600/10',
    purple:'border-purple-500/30 bg-purple-600/10',
  };
  const cls=colors[color]||colors.gray;
  return `<div class="${cls} rounded-2xl p-4 border">
    <div class="text-xs text-gray-400 uppercase tracking-wider">${esc(title)}</div>
    <div class="text-2xl font-bold mt-1">${esc(value)}</div>
    ${sub?`<div class="text-xs text-gray-500 mt-1">${esc(sub)}</div>`:''}
  </div>`;
}
async function loadDashboard(){
  const g=document.getElementById('dashboard-grid');
  g.innerHTML='<div class="text-gray-500 col-span-full text-center py-8">Загрузка...</div>';
  let j;
  try{ j=await(await fetch('/admin/api/dashboard')).json(); }
  catch(e){ g.innerHTML='<div class="text-red-400 col-span-full text-center py-8">Ошибка сети</div>'; return; }
  if(j.status!=='ok'){g.innerHTML='<div class="text-red-400 col-span-full text-center py-8">'+esc(j.msg||'Ошибка')+'</div>';return;}
  const u=j.users||{}, inc=j.income||{}, pay=j.payments||{}, dev=j.devices||{},
        srv=j.servers||{}, tr=j.traffic||{}, sp=j.spend||{};
  const parts=[
    kpiCard('Пользователей', u.total||0,
      `TG ${u.tg||0} · email ${u.email||0} · login ${u.login||0}`, 'gray'),
    kpiCard('Активных 30 дн.', u.active_30d||0,
      'с пополнениями за период', 'green'),
    kpiCard('Доход 7 дн.', (inc.d7||0).toFixed(2)+' ₽',
      `30 дн.: ${(inc.d30||0).toFixed(2)} ₽`, 'green'),
    kpiCard('Pending платежей', pay.pending||0,
      pay.pending>5?'требует внимания':'нормально',
      (pay.pending||0)>5?'yellow':'gray'),
    kpiCard('Запросов возврата', pay.refund_pending||0,
      'ожидают решения админа',
      (pay.refund_pending||0)>0?'red':'gray'),
    kpiCard('Устройств', dev.active||0,
      `за историю всего: ${dev.history||0}`, 'blue'),
    kpiCard('Серверы', `${srv.active||0} / ${srv.total||0}`,
      'активные / всего',
      (srv.active||0)<(srv.total||0)?'yellow':'green'),
    kpiCard('Трафик 30 дн.', fmtBytes2(tr.d30_bytes||0),
      `всего за историю: ${fmtBytes2(tr.total_bytes||0)}`, 'purple'),
    // A.1: доля юзеров-халявщиков (тратят только бонусы) + ARPU по реально платящим.
    // Считается с даты внедрения A.1 (старые списания без split не учитываются).
    kpiCard('% на бонусах', (sp.pct_on_bonus||0)+'%',
      `${sp.bonus_only_users||0} только бонус / ${sp.paying_users||0} платящих (30д)`,
      (sp.pct_on_bonus||0)>=50?'yellow':'gray'),
    kpiCard('ARPU платящих 30д', (sp.arpu_payers_30d||0).toFixed(2)+' ₽',
      `расход: осн. ${(sp.main_burn_30d||0).toFixed(0)}₽ · бонус ${(sp.bonus_burn_30d||0).toFixed(0)}₽`,
      'green'),
    kpiCard('Ошибки 24 ч.', j.errors_24h||0,
      (j.errors_24h||0)>0?'проверьте журнал':'тихо',
      (j.errors_24h||0)>0?'red':'gray'),
  ];
  g.innerHTML=parts.join('');
  // Графики и топ-5 — вторым запросом, чтобы KPI отрисовались быстрее.
  loadDashboardCharts();
}

// C.4: кэш экземпляров Chart чтобы destroy() при повторной загрузке
// (иначе новые датасеты накладываются на старые в canvas).
const _dashCharts = {};

async function loadDashboardCharts(){
  let j;
  try{ j=await(await fetch('/admin/api/dashboard/charts')).json(); }
  catch(e){ return; }
  if(j.status!=='ok'){ return; }
  // Подписи оси X: короткая форма DD.MM
  const labels = (j.labels||[]).map(s => {
    const [y,m,d] = s.split('-'); return d+'.'+m;
  });
  // Если Chart.js ещё не загрузился (defer) — ждём.
  if(typeof Chart === 'undefined'){
    setTimeout(loadDashboardCharts, 200); return;
  }
  drawDashChart('chart-topups', 'bar', labels, [
    {label:'Пополнения, ₽', data:j.topups_by_day||[],
     backgroundColor:'rgba(34,197,94,0.55)', borderColor:'rgba(34,197,94,1)', borderWidth:1}
  ], {yFormat:'money'});
  drawDashChart('chart-traffic', 'line', labels, [
    {label:'Upload', data:(j.traffic_up_by_day||[]).map(v=>v/1e9),
     borderColor:'rgba(59,130,246,1)', backgroundColor:'rgba(59,130,246,0.2)',
     fill:true, tension:0.25, borderWidth:2, pointRadius:0},
    {label:'Download', data:(j.traffic_down_by_day||[]).map(v=>v/1e9),
     borderColor:'rgba(168,85,247,1)', backgroundColor:'rgba(168,85,247,0.2)',
     fill:true, tension:0.25, borderWidth:2, pointRadius:0}
  ], {yFormat:'gb'});
  drawDashChart('chart-regs', 'bar', labels, [
    {label:'Регистрации', data:j.registrations_by_day||[],
     backgroundColor:'rgba(234,179,8,0.55)', borderColor:'rgba(234,179,8,1)', borderWidth:1}
  ], {yFormat:'int'});
  renderTop5('top5-balance',  j.top5_by_balance,  v => v.toFixed(2)+' ₽');
  renderTop5('top5-traffic',  j.top5_by_traffic,  v => fmtBytes2(v));
  renderTop5('top5-topup',    j.top5_by_topup,    v => v.toFixed(0)+' ₽');
  // П.10: глобальные предпочтения (топ сервер / топ inbound / топ inbound
  // на топ-сервере). Отдельным запросом чтобы не раздувать основной charts.
  loadTrafficPreferences();
}

// П.10 v3: топ сервер по трафику. Топ inbound убран — 3x-ui clients/list
// не отдаёт per-inbound разбивку, данных нет.
async function loadTrafficPreferences(){
  let j;
  try{ j = await(await fetch('/admin/api/dashboard/traffic_preferences')).json(); }
  catch(e){ return; }
  if (j.status !== 'ok') return;
  const ts = j.top_server;
  if (ts){
    document.getElementById('pref-top-server-name').innerText  = ts.name;
    document.getElementById('pref-top-server-total').innerText = fmtBytes2(ts.total_bytes);
  } else {
    document.getElementById('pref-top-server-name').innerText  = 'нет данных';
    document.getElementById('pref-top-server-total').innerText = 'копится с даты сброса';
  }
  renderPrefRanking('pref-servers-list', (j.servers||[]).map(s => ({
    label: s.name, value: s.total_bytes,
  })));
}

function renderPrefRanking(containerId, items){
  const el = document.getElementById(containerId);
  if (!el) return;
  if (!items.length){
    el.innerHTML = '<div class="text-gray-500 text-xs py-2 text-center">Нет данных</div>';
    return;
  }
  el.innerHTML = items.map((it, idx) => {
    return '<div class="flex items-center justify-between gap-2 py-1 border-b border-gray-700/40 last:border-0">'
         +   '<div class="min-w-0 flex items-center gap-2">'
         +     '<span class="text-xs font-bold text-gray-500 w-4 text-right">'+(idx+1)+'.</span>'
         +     '<span class="truncate text-gray-200" title="'+esc(it.label)+'">'+esc(it.label)+'</span>'
         +   '</div>'
         +   '<span class="text-xs font-mono text-white whitespace-nowrap">'+fmtBytes2(it.value||0)+'</span>'
         + '</div>';
  }).join('');
}

// П.10: системные метрики хоста через psutil. Polling каждые 5 сек только
// когда вкладка Dashboard активна (иначе трафика на api зря пилится).
let _sysMetricsTimer = null;

function _fmtBps(bps){
  // Bytes/сек → удобная строка. Показываем биты (bit/s) — привычнее для
  // сетевой скорости, но за основу берём bytes из psutil.
  const bits = bps * 8;
  if (bits < 1000) return bits.toFixed(0)+' бит/с';
  if (bits < 1_000_000) return (bits/1000).toFixed(1)+' Кбит/с';
  if (bits < 1_000_000_000) return (bits/1_000_000).toFixed(1)+' Мбит/с';
  return (bits/1_000_000_000).toFixed(2)+' Гбит/с';
}

function _barColor(pct){
  if (pct >= 90) return 'bg-red-500';
  if (pct >= 75) return 'bg-yellow-500';
  return null;  // оставляем базовый цвет карточки
}

async function loadSysMetrics(){
  let j;
  try{ j = await(await fetch('/admin/api/system/metrics')).json(); }
  catch(e){ return; }
  if (j.status !== 'ok'){
    // psutil не установлен — прячем блок целиком.
    const grid = document.getElementById('sys-metrics-grid');
    if (grid) grid.innerHTML =
      '<div class="col-span-full text-xs text-yellow-400 py-2 text-center">'
      + esc(j.msg||'Метрики недоступны') + '</div>';
    return;
  }
  const c = j.cpu || {}, r = j.ram || {}, d = j.disk || {}, n = j.net || {};
  // CPU
  document.getElementById('sys-cpu-pct').innerText = c.percent.toFixed(0);
  document.getElementById('sys-cpu-detail').innerText =
    `${c.cores_physical} физ. / ${c.cores_logical} лог. · load ${c.load_1}/${c.load_5}/${c.load_15}`;
  const cpuBar = document.getElementById('sys-cpu-bar');
  cpuBar.style.width = Math.min(100, c.percent) + '%';
  const cpuOver = _barColor(c.percent);
  cpuBar.className = 'h-full transition-all ' + (cpuOver || 'bg-emerald-500');
  // RAM
  document.getElementById('sys-ram-pct').innerText = r.percent.toFixed(0);
  document.getElementById('sys-ram-detail').innerText =
    `${fmtBytes2(r.used)} / ${fmtBytes2(r.total)}`;
  const ramBar = document.getElementById('sys-ram-bar');
  ramBar.style.width = Math.min(100, r.percent) + '%';
  const ramOver = _barColor(r.percent);
  ramBar.className = 'h-full transition-all ' + (ramOver || 'bg-blue-500');
  // Disk
  document.getElementById('sys-disk-pct').innerText = d.percent.toFixed(0);
  document.getElementById('sys-disk-detail').innerText =
    `${fmtBytes2(d.used)} / ${fmtBytes2(d.total)}`;
  const diskBar = document.getElementById('sys-disk-bar');
  diskBar.style.width = Math.min(100, d.percent) + '%';
  const diskOver = _barColor(d.percent);
  diskBar.className = 'h-full transition-all ' + (diskOver || 'bg-purple-500');
  // Net
  document.getElementById('sys-net-in').innerText  = _fmtBps(n.in_bps||0);
  document.getElementById('sys-net-out').innerText = _fmtBps(n.out_bps||0);
  // Timestamp
  const now = new Date();
  const hh = String(now.getHours()).padStart(2,'0');
  const mm = String(now.getMinutes()).padStart(2,'0');
  const ss = String(now.getSeconds()).padStart(2,'0');
  document.getElementById('sys-updated').innerText = 'обновлено ' + hh+':'+mm+':'+ss;
}

function startSysMetricsPoll(){
  loadSysMetrics();
  if (_sysMetricsTimer) clearInterval(_sysMetricsTimer);
  _sysMetricsTimer = setInterval(loadSysMetrics, 5000);
}

function stopSysMetricsPoll(){
  if (_sysMetricsTimer){ clearInterval(_sysMetricsTimer); _sysMetricsTimer = null; }
}

function drawDashChart(canvasId, type, labels, datasets, opts){
  const ctx = document.getElementById(canvasId);
  if(!ctx) return;
  if(_dashCharts[canvasId]){ _dashCharts[canvasId].destroy(); }
  const yFormat = (opts && opts.yFormat) || 'int';
  const tickCb = yFormat === 'money' ? (v => v+' ₽')
              : yFormat === 'gb'    ? (v => v.toFixed(1)+' GB')
              : (v => v);
  _dashCharts[canvasId] = new Chart(ctx, {
    type, data:{labels, datasets},
    options:{
      responsive:true, maintainAspectRatio:false,
      plugins:{legend:{display: datasets.length>1, labels:{color:'#9ca3af', boxWidth:10}}},
      scales:{
        x:{ticks:{color:'#6b7280', maxRotation:0, autoSkipPadding:16},
           grid:{color:'rgba(75,85,99,0.15)'}},
        y:{beginAtZero:true, ticks:{color:'#6b7280', callback:tickCb},
           grid:{color:'rgba(75,85,99,0.15)'}}
      }
    }
  });
}

function renderTop5(containerId, items, valueFormatter){
  const el = document.getElementById(containerId);
  if(!el) return;
  if(!items || !items.length){
    el.innerHTML = '<div class="text-gray-500 text-center py-4">Нет данных</div>';
    return;
  }
  el.innerHTML = items.map((it, idx) => {
    const badge = idx===0 ? 'bg-yellow-500/20 text-yellow-300'
                : idx===1 ? 'bg-gray-500/30 text-gray-200'
                : idx===2 ? 'bg-orange-500/20 text-orange-300'
                          : 'bg-gray-700 text-gray-400';
    return '<div class="flex items-center justify-between gap-2 py-1 border-b border-gray-700/40 last:border-0">'
         +   '<div class="flex items-center gap-2 min-w-0">'
         +     '<span class="text-xs font-bold w-6 h-6 rounded-full flex items-center justify-center '+badge+'">'+(idx+1)+'</span>'
         +     '<span class="truncate text-gray-200" title="'+esc(it.name||'')+'">'+esc(it.name||'—')+'</span>'
         +   '</div>'
         +   '<span class="text-sm font-semibold text-white whitespace-nowrap">'+valueFormatter(it.value||0)+'</span>'
         + '</div>';
  }).join('');
}

loadDashboard();
startSysMetricsPoll();

// ──────────── Debug-ключи (проверка выдачи /sub) ────────────
// UA-примеры на каждый client_kind (incy/happ/generic). v2raytun = generic
// (ванильный xray). Curl с этим UA вернёт сырой вывод бэкенда (мастер-прямая, в
// обход CDN/домена) — изолирует бэкенд от проблем CDN. Боевую ссылку см. выше.
const DBG_UA = {
  incy:     'INCY/1.0 iOS',
  happ:     'Happ/4.3.0/Android',
  v2raytun: 'v2RayTun/2.0 iOS',
  generic:  'curl/8',
};
let _dbgPlans = [];

async function loadDebugKeys(){
  // тарифы для селектора
  try{
    const pj = await (await fetch('/admin/api/debug/plans')).json();
    _dbgPlans = (pj.plans)||[];
    const sel = document.getElementById('dbg-plan');
    if(sel){
      sel.innerHTML = _dbgPlans.length
        ? _dbgPlans.map(p=>'<option value="'+p.id+'">'+esc(p.name)+(p.is_bypass?' 🏳️':'')+' ('+esc(p.billing_period)+')</option>').join('')
        : '<option value="">нет тарифов</option>';
    }
  }catch(e){}
  // список ключей
  const box=document.getElementById('debugkeys-list');
  if(box) box.innerHTML='<div class="text-gray-500 text-center py-8">Загрузка...</div>';
  let j;
  try{ j = await (await fetch('/admin/api/debug/list')).json(); }
  catch(e){ if(box) box.innerHTML='<div class="text-red-400 py-4">Ошибка загрузки</div>'; return; }
  const keys=(j.keys)||[];
  if(!box) return;
  if(!keys.length){ box.innerHTML='<div class="text-gray-500 text-center py-8">Пока нет debug-ключей. Создай выше.</div>'; return; }
  box.innerHTML = keys.map(renderDebugKey).join('');
}

function renderDebugKey(k){
  const sub = k.sub_url;                        // боевая ссылка (реальный домен + SUB_PATH)
  const subMaster = k.sub_url_master || sub;    // мастер-прямая (сырой вывод бэкенда)
  const curls = Object.keys(DBG_UA).map(kind=>{
    const cmd = "curl -s -A '"+DBG_UA[kind]+"' '"+subMaster+"'";
    return '<div class="flex items-center gap-2 mt-1">'
      + '<span class="text-[10px] uppercase w-16 text-gray-400">'+kind+'</span>'
      + '<code class="text-[11px] bg-black/40 px-2 py-1 rounded flex-1 overflow-x-auto whitespace-nowrap">'+esc(cmd)+'</code>'
      + '<button onclick="copyText(\''+encodeURIComponent(cmd)+'\',this)" class="text-xs bg-gray-700 hover:bg-gray-600 px-2 py-1 rounded"><i class="fa-regular fa-copy"></i></button>'
      + '</div>';
  }).join('');
  return '<div class="bg-gray-800/60 border border-gray-700/60 rounded-2xl p-4">'
    + '<div class="flex flex-wrap items-center justify-between gap-2 mb-2">'
    +   '<div><span class="font-bold">'+esc(k.plan_name)+'</span> '
    +     '<span class="text-xs text-gray-400">'+esc(k.device_short||'')+' · '+esc(k.os||'')+(k.is_bypass?' · 🏳️обход':'')+' · '+esc(k.billing_period)+'</span></div>'
    +   '<button onclick="delDebugKey(\''+esc(k.device_id)+'\')" class="text-xs bg-red-600/80 hover:bg-red-600 px-3 py-1.5 rounded-lg"><i class="fa-solid fa-trash mr-1"></i>Удалить</button>'
    + '</div>'
    + '<div class="flex items-center gap-2 mb-2">'
    +   '<code class="text-[11px] bg-black/40 px-2 py-1 rounded flex-1 overflow-x-auto whitespace-nowrap">'+esc(sub)+'</code>'
    +   '<button onclick="copyText(\''+encodeURIComponent(sub)+'\',this)" class="text-xs bg-gray-700 hover:bg-gray-600 px-2 py-1 rounded"><i class="fa-regular fa-copy"></i></button>'
    + '</div>'
    + (subMaster && subMaster!==sub ? '<div class="flex items-center gap-2 mb-2">'
    +   '<span class="text-[10px] text-gray-500 whitespace-nowrap" title="Прямая на мастер в обход CDN/домена — сырой вывод бэкенда для диагностики">мастер (raw)</span>'
    +   '<code class="text-[11px] bg-black/25 px-2 py-1 rounded flex-1 overflow-x-auto whitespace-nowrap text-gray-400">'+esc(subMaster)+'</code>'
    +   '<button onclick="copyText(\''+encodeURIComponent(subMaster)+'\',this)" class="text-xs bg-gray-700 hover:bg-gray-600 px-2 py-1 rounded"><i class="fa-regular fa-copy"></i></button>'
    + '</div>' : '')
    + '<details class="mt-1"><summary class="text-xs text-blue-300 cursor-pointer">curl по клиентам (UA) — сырой вывод бэкенда</summary>'+curls+'</details>'
    + '<div class="mt-3 border-t border-gray-700/50 pt-2">' + appLinkPanel(k.device_id) + '</div>'
    + _dbgExperimentBlock(k)
    + '</div>';
}

// Пер-ключ ЭКСПЕРИМЕНТАЛЬНЫЙ конфиг debug-ключа (применяется только к нему в /sub).
function _dbgExperimentBlock(k){
  const id = esc(k.device_id);
  const dc = k.debug_config || {};
  const geoChecked = dc.disable_geo_strip ? ' checked' : '';
  const coStr = dc.container_override ? JSON.stringify(dc.container_override, null, 2) : '';
  const isJson = (k.sub_format === 'json');
  return '<details class="mt-3 border-t border-gray-700/50 pt-2">'
    + '<summary class="text-xs text-amber-300 cursor-pointer">⚙️ Эксперимент (конфиг этого ключа)</summary>'
    + '<div class="mt-2 space-y-2">'
    +   (isJson ? '' : '<div class="text-[11px] text-amber-400">⚠️ тариф ключа — <b>'+esc(k.sub_format||'plain')+'</b>; гео/скелет-эксперимент действует только на JSON-тарифе</div>')
    +   '<label class="text-xs flex items-center gap-2"><input type="checkbox" id="dbg-geo-'+id+'"'+geoChecked+'> Не резать гео (полный Xray-конфиг — для v2raytun desktop, проверка ядра/голоса)</label>'
    +   '<label class="text-xs flex items-center gap-2"><input type="checkbox" id="dbg-nocache-'+id+'"'+(dc.no_cache?' checked':'')+'> Обходить кэш /sub (живой тест правок; выкл = как у обычных, из кэша)</label>'
    +   '<label class="text-xs flex items-center gap-2">Лимит устройств (HWID): <input type="number" min="0" max="6" id="dbg-devlim-'+id+'" value="'+(dc.device_limit||0)+'" class="inp text-xs w-16"> <span class="text-gray-500">0 = безлимит</span></label>'
    +   '<div><label class="text-[10px] text-gray-400 block mb-0.5">Оверрайд скелета контейнера (JSON, ключи inbounds/log/policy; пусто = нет)</label>'
    +     '<textarea id="dbg-co-'+id+'" rows="4" class="inp text-xs font-mono w-full" placeholder=\'{"log":{"loglevel":"debug"}}\'>'+esc(coStr)+'</textarea></div>'
    +   '<div class="flex items-center gap-2"><button onclick="saveDebugConfig(\''+id+'\')" class="text-xs bg-green-600 hover:bg-green-500 px-3 py-1.5 rounded-lg"><i class="fa-solid fa-floppy-disk mr-1"></i>Сохранить эксперимент</button>'
    +     '<span id="dbg-co-msg-'+id+'" class="text-xs"></span></div>'
    +   '<div class="text-[11px] text-gray-500">Применяется только к этому ключу. По умолчанию debug ведёт себя как обычный ключ (из кэша) — правка здесь флашит кэш, видно сразу. «Обходить кэш» = пересборка на каждый /sub (для отладки самого кэша).</div>'
    + '</div></details>';
}

async function saveDebugConfig(device_id){
  const disable_geo_strip = document.getElementById('dbg-geo-'+device_id).checked;
  const container_override = document.getElementById('dbg-co-'+device_id).value.trim();
  const no_cache = (document.getElementById('dbg-nocache-'+device_id)||{}).checked||false;
  const device_limit = parseInt((document.getElementById('dbg-devlim-'+device_id)||{}).value)||0;
  const msg = document.getElementById('dbg-co-msg-'+device_id);
  if(msg){ msg.textContent='…'; msg.className='text-xs text-gray-400'; }
  let j;
  try{
    j = await (await fetch('/admin/api/debug/config',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({device_id, disable_geo_strip, container_override, no_cache, device_limit})})).json();
  }catch(e){ if(msg){ msg.textContent='ошибка сети'; msg.className='text-xs text-red-400'; } return; }
  if(j.status!=='ok'){ if(msg){ msg.textContent=j.msg||'ошибка'; msg.className='text-xs text-red-400'; } return; }
  if(msg){ msg.textContent='сохранено ✓'; msg.className='text-xs text-green-400'; }
}

async function createDebugKey(){
  const plan_id = document.getElementById('dbg-plan').value;
  const os = document.getElementById('dbg-os').value;
  if(!plan_id){ alert('Выбери тариф'); return; }
  const j = await (await fetch('/admin/api/debug/create',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({plan_id:Number(plan_id),os})})).json();
  if(j.status!=='ok'){ alert(j.msg||'Ошибка'); return; }
  loadDebugKeys();
}

async function delDebugKey(device_id){
  if(!await uiConfirm('Удалить debug-ключ? Клиент снимется с серверов.')) return;
  const j = await (await fetch('/admin/api/debug/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({device_id})})).json();
  if(j.status!=='ok'){ alert(j.msg||'Ошибка'); return; }
  loadDebugKeys();
}

// Панель «зашифрованная ссылка приложения» — ОДНА вёрстка на два места:
// карточка debug-ключа и карточка подписки юзера (клиент пишет «не ставится» —
// владелец отдаёт ему готовый deeplink под его приложение).
function appLinkPanel(device_id){
  const id = esc(device_id);
  const apps = ['incy','happ','v2raytun'].map(a=>'<option value="'+a+'">'+a+'</option>').join('');
  const oss = ['android','ios','windows','macos','linux'].map(o=>'<option value="'+o+'">'+o+'</option>').join('');
  return '<div class="flex flex-wrap items-end gap-2">'
    +   '<div><label class="text-[10px] text-gray-400 block">приложение</label><select id="al-app-'+id+'" class="inp py-1 text-sm">'+apps+'</select></div>'
    +   '<div><label class="text-[10px] text-gray-400 block">ОС</label><select id="al-os-'+id+'" class="inp py-1 text-sm">'+oss+'</select></div>'
    +   '<label class="text-xs flex items-center gap-1"><input type="checkbox" id="al-crypto-'+id+'" checked> крипто</label>'
    +   '<button onclick="showAppLink(\''+id+'\');event.stopPropagation();return false" class="text-xs bg-blue-600 hover:bg-blue-500 px-3 py-1.5 rounded-lg">app-ссылка</button>'
    + '</div>'
    + '<div id="al-out-'+id+'" class="mt-2"></div>';
}

// Показать/скрыть панель под карточкой подписки в карточке юзера (ленивая вставка).
function toggleAppLink(device_id){
  const wrap = document.getElementById('al-wrap-'+device_id);
  if(!wrap) return;
  if(wrap.innerHTML.trim()){ wrap.innerHTML=''; return; }
  wrap.innerHTML = '<div class="mt-2 border-t border-gray-700/50 pt-2">'+appLinkPanel(device_id)+'</div>';
}

async function showAppLink(device_id){
  const app = document.getElementById('al-app-'+device_id).value;
  const os = document.getElementById('al-os-'+device_id).value;
  const crypto = document.getElementById('al-crypto-'+device_id).checked ? '1':'0';
  const out = document.getElementById('al-out-'+device_id);
  out.innerHTML='<span class="text-xs text-gray-500">…</span>';
  const url = '/admin/api/device/applink?device_id='+encodeURIComponent(device_id)+'&app='+app+'&os='+os+'&crypto='+crypto;
  let j;
  try{ j = await (await fetch(url)).json(); }catch(e){ out.innerHTML='<span class="text-red-400 text-xs">ошибка</span>'; return; }
  if(j.status!=='ok'){ out.innerHTML='<span class="text-red-400 text-xs">'+esc(j.msg||'ошибка')+'</span>'; return; }
  const dl = j.deeplink || j.qr_payload || '';
  out.innerHTML = '<div class="text-[11px] text-gray-400 mb-1">method: <b>'+esc(j.method)+'</b> · encrypted: '+(j.encrypted?'да':'нет')+'</div>'
    + '<div class="flex items-center gap-2"><code class="text-[11px] bg-black/40 px-2 py-1 rounded flex-1 overflow-x-auto whitespace-nowrap">'+esc(dl)+'</code>'
    + '<button onclick="copyText(\''+encodeURIComponent(dl)+'\',this)" class="text-xs bg-gray-700 hover:bg-gray-600 px-2 py-1 rounded"><i class="fa-regular fa-copy"></i></button></div>';
}


// ─────────────── Лендинг (CMS главной страницы) ───────────────
let LANDING_CFG = null;
// Схема секций: какие поля и какие поля у карточек. head:true → стандартные
// eyebrow/title/subtitle. items:null → секция без карточек (или авто).
const _L_SCHEMA = {
  hero: {title:'Hero — первый экран', fields:[
    {k:'eyebrow', label:'Плашка сверху'},
    {k:'title_line1', label:'Заголовок, строка 1'},
    {k:'title_line2', label:'Заголовок, строка 2 (градиент)'},
    {k:'subtitle', label:'Подзаголовок', ta:true},
    {k:'cta_primary', label:'Кнопка (основная)'},
    {k:'cta_secondary', label:'Кнопка (вторая)'},
    {k:'marquee', label:'Бегущая строка — по одному пункту на строку', ta:true, list:true},
  ]},
  stats: {title:'Статистика', items:{icon:false, fields:[
    {k:'value', label:'Значение'}, {k:'label', label:'Подпись'}]}},
  steps: {title:'Три шага', head:true, items:{icon:true, fields:[
    {k:'title', label:'Заголовок'}, {k:'text', label:'Текст', ta:true}]}},
  locations: {title:'Локации', head:true, items:{icon:false, fields:[
    {k:'flag', label:'Флаг (эмодзи)'}, {k:'name', label:'Название'},
    {k:'status', label:'Статус: online / off'}]}},
  ru_services: {title:'Российские сервисы', head:true, items:{icon:true, fields:[
    {k:'name', label:'Название'}]}},
  features: {title:'Преимущества', head:true, items:{icon:true, fields:[
    {k:'title', label:'Заголовок'}, {k:'text', label:'Текст', ta:true}]}},
  apps: {title:'Приложения', head:true, note:'Карточки приложений: логотип + название + ссылки на магазины. Пустая ссылка — кнопка не показывается. Если карточек нет — подтянутся автоматически из «Файлы → apps.json».', items:{icon:true, fields:[
    {k:'title', label:'Название'}, {k:'text', label:'Подпись (напр. «Клиент VPN»)'},
    {k:'link_ios', label:'Ссылка App Store (iOS и Mac)'},
    {k:'link_android', label:'Ссылка Google Play (Android)'},
    {k:'link_apk', label:'Ссылка APK (Android, прямой файл)'},
    {k:'link_win', label:'Ссылка Windows'}]}},
  pricing: {title:'Тарифы', head:true, note:'Карточки тарифов: выберите тариф (цена берётся из него), задайте бейдж, название, описание и список фич. Если карточек нет — покажутся все публичные тарифы автоматически.', items:{icon:false, fields:[
    {k:'plan_id', label:'Тариф (цена берётся отсюда)', type:'plan'},
    {k:'badge', label:'Бейдж (напр. АКЦИЯ / ХИТ)'},
    {k:'title', label:'Название карточки (пусто = имя тарифа)'},
    {k:'description', label:'Описание', ta:true},
    {k:'features', label:'Список фич — по одной на строку', ta:true, list:true},
    {k:'highlight', label:'Выделить карточку (рамка)', type:'bool'}]}},
  faq: {title:'FAQ', head:true, items:{icon:false, fields:[
    {k:'q', label:'Вопрос'}, {k:'a', label:'Ответ', ta:true}]}},
  footer: {title:'Футер', fields:[{k:'text', label:'Текст футера'}]},
};

function _lAttr(s){ return esc(s==null?'':String(s)).replace(/"/g,'&quot;'); }

let LANDING_PLANS = [];
async function loadLanding(){
  const box = document.getElementById('landing-editor');
  box.innerHTML = '<div class="text-gray-500 text-sm">Загрузка…</div>';
  try {
    const j = await (await fetch('/admin/api/landing')).json();
    if (j.status !== 'ok'){ box.innerHTML = '<div class="text-red-400 text-sm">Ошибка загрузки</div>'; return; }
    LANDING_CFG = j.config || {};
    LANDING_PLANS = j.plans || [];
    renderLanding();
  } catch(e){ box.innerHTML = '<div class="text-red-400 text-sm">Сбой сети</div>'; }
}

// Поле карточки нужного типа: plan (select тарифов) / bool (галка) / list
// (textarea → массив) / ta (textarea) / текст.
function _lItemField(id, f, it){
  const lbl = '<label class="block text-xs text-gray-400 mb-1 mt-1">'+esc(f.label)+'</label>';
  if (f.type==='plan'){
    let opts = '<option value="">— выберите тариф —</option>';
    LANDING_PLANS.forEach(p=>{
      const sel = (String(it[f.k])===String(p.id))?' selected':'';
      const per = p.billing_period==='month'?' · мес':' · день';
      opts += '<option value="'+p.id+'"'+sel+'>'+esc(p.name)+per+'</option>';
    });
    return lbl+'<select id="'+id+'" class="w-full bg-black/50 border border-gray-700 rounded-lg px-3 py-2 text-sm">'+opts+'</select>';
  }
  if (f.type==='bool'){
    return '<label class="inline-flex items-center gap-2 text-xs text-gray-300 mt-2 cursor-pointer">'
      +'<input type="checkbox" id="'+id+'" '+(it[f.k]?'checked':'')+' class="accent-green-500 w-4 h-4"> '+esc(f.label)+'</label>';
  }
  let v = it[f.k];
  if (f.list) v = Array.isArray(v)?v.join('\n'):(v||'');
  if (f.ta){
    return lbl+'<textarea id="'+id+'" rows="'+(f.list?4:2)+'" class="w-full bg-black/50 border border-gray-700 rounded-lg px-3 py-2 text-sm">'+esc(v||'')+'</textarea>';
  }
  return lbl+'<input id="'+id+'" value="'+_lAttr(v||'')+'" class="w-full bg-black/50 border border-gray-700 rounded-lg px-3 py-2 text-sm">';
}

function _lField(sec, f){
  const val = ((LANDING_CFG[sec]||{})[f.k]);
  const id = 'l-f-'+sec+'-'+f.k;
  let v = val;
  if (f.list) v = Array.isArray(val) ? val.join('\n') : (val||'');
  if (f.ta){
    return '<label class="block text-xs text-gray-400 mb-1 mt-2">'+esc(f.label)+'</label>'
      +'<textarea id="'+id+'" rows="'+(f.list?4:2)+'" class="w-full bg-black/50 border border-gray-700 rounded-lg px-3 py-2 text-sm">'+esc(v||'')+'</textarea>';
  }
  return '<label class="block text-xs text-gray-400 mb-1 mt-2">'+esc(f.label)+'</label>'
    +'<input id="'+id+'" value="'+_lAttr(v)+'" class="w-full bg-black/50 border border-gray-700 rounded-lg px-3 py-2 text-sm">';
}

function _lItemRow(sec, it, idx, spec){
  let h = '<div class="bg-black/30 border border-gray-700 rounded-xl p-3 mb-2">';
  h += '<div class="flex items-center justify-between mb-2">'
    + '<span class="text-[11px] text-gray-500 uppercase tracking-wider">Карточка '+(idx+1)+'</span>'
    + '<div class="flex gap-1">'
    + '<button onclick="lMoveItem(\''+sec+'\','+idx+',-1)" class="text-gray-400 hover:text-white px-2 py-0.5 text-xs" title="Вверх">↑</button>'
    + '<button onclick="lMoveItem(\''+sec+'\','+idx+',1)" class="text-gray-400 hover:text-white px-2 py-0.5 text-xs" title="Вниз">↓</button>'
    + '<button onclick="lDelItem(\''+sec+'\','+idx+')" class="text-red-400 hover:text-red-300 px-2 py-0.5 text-xs" title="Удалить"><i class="fa-solid fa-trash"></i></button>'
    + '</div></div>';
  if (spec.icon){
    const img = (it.image||'').trim();
    h += '<div class="flex items-end gap-2 mb-1">'
      + '<div class="flex-1"><label class="block text-xs text-gray-400 mb-1">Эмодзи / иконка</label>'
      + '<input id="l-it-'+sec+'-'+idx+'-icon" value="'+_lAttr(it.icon||'')+'" class="w-full bg-black/50 border border-gray-700 rounded-lg px-3 py-2 text-sm" placeholder="напр. 💳"></div>';
    if (img){
      h += '<img src="'+_lAttr(img)+'" class="w-10 h-10 object-contain rounded border border-gray-700">'
        + '<button onclick="lClearImg(\''+sec+'\','+idx+')" class="text-xs text-red-400 hover:text-red-300 pb-2">убрать</button>';
    } else {
      h += '<label class="text-xs bg-gray-700 hover:bg-gray-600 rounded-lg px-3 py-2 cursor-pointer whitespace-nowrap"><i class="fa-solid fa-image mr-1"></i>Картинка'
        + '<input type="file" accept="image/*" class="hidden" onchange="lUploadImg(\''+sec+'\','+idx+',this)"></label>';
    }
    h += '</div><div class="text-[10px] text-gray-500 mb-1">Если задана картинка — она вместо эмодзи (≤512 КБ).</div>';
  }
  (spec.fields||[]).forEach(f=>{
    h += _lItemField('l-it-'+sec+'-'+idx+'-'+f.k, f, it);
  });
  return h+'</div>';
}

function renderLanding(){
  const box = document.getElementById('landing-editor');
  let h='';
  Object.keys(_L_SCHEMA).forEach(sec=>{
    const spec=_L_SCHEMA[sec];
    const cur=LANDING_CFG[sec]||{};
    const on = cur.visible !== false;
    h += '<div class="bg-gray-800 rounded-2xl border border-gray-700 p-4">';
    h += '<div class="flex items-center justify-between mb-2">'
      + '<h3 class="font-bold text-white">'+esc(spec.title)+'</h3>'
      + '<label class="inline-flex items-center gap-2 text-xs text-gray-300 cursor-pointer">'
      + '<input type="checkbox" id="l-vis-'+sec+'" '+(on?'checked':'')+' class="accent-green-500 w-4 h-4"> Показывать</label>'
      + '</div>';
    if (spec.note) h += '<p class="text-[11px] text-gray-500 mb-2">'+esc(spec.note)+'</p>';
    if (spec.head){
      [{k:'eyebrow',label:'Плашка сверху'},{k:'title',label:'Заголовок'},{k:'subtitle',label:'Подзаголовок',ta:true}].forEach(f=>{ h+=_lField(sec,f); });
    }
    (spec.fields||[]).forEach(f=>{ h+=_lField(sec,f); });
    if (spec.items){
      const items = Array.isArray(cur.items)?cur.items:[];
      h += '<div class="mt-3 space-y-1">';
      items.forEach((it,i)=>{ h+=_lItemRow(sec,it,i,spec.items); });
      h += '</div>';
      h += '<button onclick="lAddItem(\''+sec+'\')" class="mt-2 text-sm bg-gray-700 hover:bg-gray-600 text-gray-100 px-3 py-1.5 rounded-lg"><i class="fa-solid fa-plus mr-1"></i>Добавить карточку</button>';
    }
    h += '</div>';
  });
  box.innerHTML = h;
}

// Считать текущие значения из DOM в LANDING_CFG (перед структурными операциями
// и сохранением — иначе несохранённый ввод потеряется при перерисовке).
function collectLanding(){
  if(!LANDING_CFG) return;
  Object.keys(_L_SCHEMA).forEach(sec=>{
    const spec=_L_SCHEMA[sec];
    const cur = LANDING_CFG[sec] = LANDING_CFG[sec]||{};
    const vis=document.getElementById('l-vis-'+sec);
    if(vis) cur.visible = vis.checked;
    const rd=(id)=>{ const el=document.getElementById(id); return el?el.value:undefined; };
    if(spec.head){
      ['eyebrow','title','subtitle'].forEach(k=>{ const v=rd('l-f-'+sec+'-'+k); if(v!==undefined) cur[k]=v; });
    }
    (spec.fields||[]).forEach(f=>{
      const v=rd('l-f-'+sec+'-'+f.k);
      if(v===undefined) return;
      cur[f.k] = f.list ? v.split('\n').map(s=>s.trim()).filter(Boolean) : v;
    });
    if(spec.items){
      const items = Array.isArray(cur.items)?cur.items:[];
      items.forEach((it,i)=>{
        if(spec.items.icon){ const ic=rd('l-it-'+sec+'-'+i+'-icon'); if(ic!==undefined) it.icon=ic; }
        (spec.items.fields||[]).forEach(f=>{
          const id='l-it-'+sec+'-'+i+'-'+f.k;
          const el=document.getElementById(id);
          if(!el) return;
          if(f.type==='bool'){ it[f.k]=el.checked; }
          else if(f.list){ it[f.k]=el.value.split('\n').map(s=>s.trim()).filter(Boolean); }
          else { it[f.k]=el.value; }
        });
      });
    }
  });
}

function lAddItem(sec){
  collectLanding();
  const cur=LANDING_CFG[sec]=LANDING_CFG[sec]||{};
  if(!Array.isArray(cur.items)) cur.items=[];
  cur.items.push({});
  renderLanding();
}
function lDelItem(sec,i){
  collectLanding();
  const cur=LANDING_CFG[sec]||{};
  if(Array.isArray(cur.items)) cur.items.splice(i,1);
  renderLanding();
}
function lMoveItem(sec,i,dir){
  collectLanding();
  const cur=LANDING_CFG[sec]||{}; const a=cur.items;
  if(!Array.isArray(a)) return;
  const j=i+dir; if(j<0||j>=a.length) return;
  const t=a[i]; a[i]=a[j]; a[j]=t;
  renderLanding();
}
function lClearImg(sec,i){
  collectLanding();
  const it=(LANDING_CFG[sec]||{}).items[i]; if(it) it.image='';
  renderLanding();
}
function lUploadImg(sec,i,input){
  const file=input.files&&input.files[0]; if(!file) return;
  if(file.size>512*1024){ alert('Файл больше 512 КБ'); return; }
  const reader=new FileReader();
  reader.onload=async function(){
    try{
      const j=await(await fetch('/admin/api/landing/upload',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({mime:file.type, data_base64:reader.result})})).json();
      if(j.status==='ok'&&j.url){ collectLanding(); const it=(LANDING_CFG[sec]||{}).items[i]; if(it) it.image=j.url; renderLanding(); }
      else alert(j.msg||'Ошибка загрузки');
    }catch(e){ alert('Сбой сети при загрузке'); }
  };
  reader.readAsDataURL(file);
}

async function saveLanding(){
  collectLanding();
  const st=document.getElementById('landing-status');
  st.textContent='Сохранение…'; st.className='text-sm mb-3 text-gray-400';
  try{
    const j=await(await fetch('/admin/api/landing',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({config:LANDING_CFG})})).json();
    if(j.status==='ok'){ st.textContent='✓ Сохранено. Изменения уже на сайте.'; st.className='text-sm mb-3 text-green-400'; }
    else { st.textContent=j.msg||'Ошибка'; st.className='text-sm mb-3 text-red-400'; }
  }catch(e){ st.textContent='Сбой сети'; st.className='text-sm mb-3 text-red-400'; }
}

/* ===================== Домены доступа (эпик разделения доменов/IP) =====================
   Реестр edge_domains: site/tg_app/sub/cdn → целевые IP (ноды+мастер). A-записи: Selectel
   вручную (показываем нужные), Cloudflare — через API (позже). Серт на ноды+мастер —
   отдельным шагом. Эндпоинты зовут чистый stores/edge_domains (валидация/анти-локаут). */
let edgeDomains=[], edgePlans=[], edgeServers=[], edgeMasterIps=[];
let masterIpRows=[], mipDraft=[];

// ── IP мастера: сводка + модалка с галочками входящий/исходящий ──
function renderMasterIpsSummary(){
  const el=document.getElementById('master-ips-summary'); if(!el) return;
  const rows=masterIpRows||[];
  if(!rows.length){ el.innerHTML='<span class="text-yellow-500">IP мастера не заданы.</span> Нажми «Настроить» и добавь (можно взять из EDGE_MASTER_IPS).'; return; }
  el.innerHTML=rows.map(r=>{
    const inb=r.inbound?'<span class="text-green-400" title="попадает в авто-A-записи"><i class="fa-solid fa-arrow-down"></i> вход</span>':'<span class="text-gray-600" title="не в A-записях"><i class="fa-solid fa-arrow-down"></i> вход</span>';
    const outb=r.outbound?'<span class="text-blue-400" title="выход в интернет"><i class="fa-solid fa-arrow-up"></i> выход</span>':'<span class="text-gray-600"><i class="fa-solid fa-arrow-up"></i> выход</span>';
    return '<div class="flex items-center gap-3 flex-wrap py-0.5"><code class="text-gray-200">'+esc(r.ip)+'</code> '+inb+' '+outb+'</div>';
  }).join('');
}
async function openMasterIpsModal(){
  // Тянем свежий реестр (+ легаси-подсказку, если пусто).
  let j; try{ j=await(await fetch('/admin/api/master-ips')).json(); }catch(e){ alert('Сбой сети'); return; }
  let rows=(j&&j.items)||[];
  if(!rows.length && j && (j.legacy_ips||[]).length){
    rows=j.legacy_ips.map(ip=>({ip:ip,inbound:true,outbound:true}));   // предзаполнить из EDGE_MASTER_IPS
  }
  mipDraft=rows.map(r=>({ip:r.ip,inbound:r.inbound!==false,outbound:r.outbound!==false}));
  renderMipRows();
  const err=document.getElementById('mip-err'); if(err) err.classList.add('hidden');
  const m=document.getElementById('master-ips-modal'); if(m){ m.classList.remove('hidden'); m.classList.add('flex'); }
}
function closeMasterIpsModal(){ const m=document.getElementById('master-ips-modal'); if(m){ m.classList.add('hidden'); m.classList.remove('flex'); } }
function mipAdd(){
  const inp=document.getElementById('mip-new'); const ip=(inp.value||'').trim();
  if(!ip) return;
  if(mipDraft.some(r=>r.ip===ip)){ inp.value=''; return; }
  mipDraft.push({ip:ip,inbound:true,outbound:true}); inp.value=''; renderMipRows();
}
function mipDel(i){ mipDraft.splice(i,1); renderMipRows(); }
function mipToggle(i,field){
  mipDraft[i][field]=!mipDraft[i][field]; renderMipRows();
}
function renderMipRows(){
  const box=document.getElementById('mip-rows'); if(!box) return;
  const single=mipDraft.length===1;
  // Сколько входящих/исходящих — чтобы не дать снять последний.
  const nIn=mipDraft.filter(r=>r.inbound).length, nOut=mipDraft.filter(r=>r.outbound).length;
  if(!mipDraft.length){ box.innerHTML='<div class="text-gray-500 text-sm py-3">Нет IP. Добавь хотя бы один.</div>'; return; }
  box.innerHTML=mipDraft.map((r,i)=>{
    // Один IP → галочки форсированы и залочены. Иначе нельзя снять последний вход/выход.
    const inLock = single || (r.inbound && nIn<=1);
    const outLock= single || (r.outbound && nOut<=1);
    const chk=(on,lock,field,label,color)=>'<label class="inline-flex items-center gap-1 text-xs '+(lock?'opacity-60':'cursor-pointer')+'">'
      +'<input type="checkbox" '+(on?'checked':'')+' '+(lock?'disabled':'')+' onchange="mipToggle('+i+',\''+field+'\')"> <span class="'+color+'">'+label+'</span></label>';
    return '<div class="flex items-center gap-3 flex-wrap bg-gray-900/40 border border-gray-700 rounded-lg px-3 py-2">'
      +'<code class="text-gray-200 flex-1 min-w-[140px] break-all">'+esc(r.ip)+'</code>'
      +chk(r.inbound,inLock,'inbound','входящий','text-green-300')
      +chk(r.outbound,outLock,'outbound','исходящий','text-blue-300')
      +'<button onclick="mipDel('+i+')" class="text-gray-500 hover:text-red-400 text-sm" title="Удалить IP"'+(single?' disabled':'')+'><i class="fa-solid fa-trash"></i></button>'
      +'</div>';
  }).join('')
    + (single?'<div class="text-xs text-gray-500 mt-1">Один IP — обе галочки обязательны (снять нельзя).</div>':'');
}
async function mipSave(){
  const err=document.getElementById('mip-err');
  const btn=document.getElementById('mip-save');
  if(err) err.classList.add('hidden');
  if(!mipDraft.length){ if(err){err.textContent='Нужен хотя бы один IP.';err.classList.remove('hidden');} return; }
  if(btn){ btn.disabled=true; btn.classList.add('opacity-50'); }
  let j;
  try{ j=await(await fetch('/admin/api/master-ips/save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({ips:mipDraft})})).json(); }
  catch(e){ if(err){err.textContent='Сбой сети';err.classList.remove('hidden');} if(btn){btn.disabled=false;btn.classList.remove('opacity-50');} return; }
  if(btn){ btn.disabled=false; btn.classList.remove('opacity-50'); }
  if(j.status!=='ok'){ if(err){err.textContent=j.msg||'Ошибка';err.classList.remove('hidden');} return; }
  closeMasterIpsModal(); loadEdgeDomains();   // перечитать сводку + A-record подсказки
}
const EDGE_PURPOSES={site:'Сайт',tg_app:'TG Mini App',sub:'Подписка',cdn:'CDN-обход'};
const EDGE_PROVIDERS={selectel:'Selectel (вручную)',cloudflare:'Cloudflare (API)',manual:'Другой (вручную)'};

async function loadEdgeDomains(){
  const box=document.getElementById('edgedomains-list');
  if(box) box.innerHTML='<div class="text-gray-500 text-center py-8">Загрузка...</div>';
  try{
    const [dj,pj,sj]=await Promise.all([
      fetch('/admin/api/edge-domains').then(r=>r.json()),
      fetch('/admin/api/plans').then(r=>r.json()),
      fetch('/admin/api/servers').then(r=>r.json()),
    ]);
    edgeDomains=dj.items||[]; edgePlans=pj.items||[]; edgeServers=sj.servers||[]; edgeMasterIps=dj.master_ips||[];
    masterIpRows=dj.master_ip_rows||[];
  }catch(e){ if(box) box.innerHTML='<div class="text-red-400 text-center py-8">Сбой загрузки</div>'; return; }
  renderMasterIpsSummary();
  if(!box) return;
  const hdr=edgeMasterHeader();
  if(!edgeDomains.length){ box.innerHTML=hdr+'<div class="text-gray-500 text-center py-8">Пусто. Добавьте домен и выберите, на какие IP (ноды + мастер) он указывает.</div>'; return; }
  box.innerHTML=hdr+edgeDomains.map(edgeDomainCard).join('');
}
// IP мастера (идут в A-записи site/tg_app при «Заполнить из нод»). Правятся в
// Файлы → business_settings → EDGE_MASTER_IPS (мастер не является нодой в servers).
function edgeMasterHeader(){
  const ips=edgeMasterIps||[];
  const list=ips.length?('<code class="text-gray-300">'+ips.map(esc).join(', ')+'</code>'):'<span class="text-yellow-500">не заданы</span>';
  return `<div class="bg-gray-800/60 border border-gray-700 rounded-xl p-3 mb-4 text-xs text-gray-400">
    <i class="fa-solid fa-server mr-1"></i>IP мастера (в A-записи site/tg_app при «Заполнить из нод»): ${list}
    <span class="text-gray-600"> · правится в Файлы → business_settings → <code>EDGE_MASTER_IPS</code></span></div>`;
}
function edgeServerName(sid){
  if(sid==null) return 'мастер';
  const s=edgeServers.find(x=>x.id===sid);
  return s?(s.display_name||s.name||('#'+sid)):('#'+sid);
}
function edgeDomainCard(d){
  const dot=d.enabled?'bg-green-500':'bg-gray-600';
  const targets=(d.targets||[]).map(t=>
    `<span class="inline-flex items-center gap-1 bg-gray-700/70 rounded-lg px-2 py-1 text-xs">
       <span class="text-gray-200">${esc(t.ip)}</span><span class="text-gray-500">(${esc(edgeServerName(t.server_id))})</span>
       <button onclick="edgeRemoveTarget(${d.id},'${esc(t.ip)}')" class="text-red-400 hover:text-red-300 ml-1"><i class="fa-solid fa-xmark"></i></button>
     </span>`).join(' ')||'<span class="text-xs text-gray-500">нет целей — добавьте IP</span>';
  const arec=(d.a_records&&d.a_records.length)?
    `<div class="text-xs text-gray-400 mt-2">A-записи для DNS: <code class="text-gray-300">${d.a_records.map(esc).join(', ')}</code>${d.dns_provider==='selectel'?' <span class="text-yellow-500">← вбить в Selectel вручную</span>':''}</div>`:'';
  let plansBlock='';
  if(d.has_plans){
    const chosen=new Set((d.plan_ids||[]).map(Number));
    const checks=edgePlans.map(p=>
      `<label class="inline-flex items-center gap-1 text-xs mr-3"><input type="checkbox" data-edge-plan="${d.id}" value="${p.id}" ${chosen.has(Number(p.id))?'checked':''}> ${esc(p.name||('#'+p.id))}</label>`).join('');
    plansBlock=`<div class="mt-3 border-t border-gray-700/60 pt-2">
      <div class="text-xs text-gray-500 mb-1">Для каких тарифов слать ссылку подписки через этот домен (пусто = для всех):</div>
      <div>${checks||'<span class="text-xs text-gray-600">нет тарифов</span>'}</div>
      <button onclick="edgeSavePlans(${d.id})" class="mt-2 text-xs bg-blue-500/20 text-blue-300 hover:bg-blue-500/30 px-2 py-1 rounded">Сохранить тарифы</button></div>`;
  }
  const srvOpts=['<option value="master">мастер</option>'].concat(
    edgeServers.map(s=>`<option value="${s.id}">${esc(s.display_name||s.name||('#'+s.id))}</option>`)).join('');
  return `<div class="bg-gray-800 rounded-2xl p-4 border border-gray-700">
    <div class="flex items-center justify-between gap-3">
      <div class="min-w-0">
        <div class="font-bold flex items-center gap-2"><span class="w-2.5 h-2.5 rounded-full ${dot}"></span> ${esc(d.name)}</div>
        <div class="text-xs text-gray-500 mt-1">${esc(EDGE_PURPOSES[d.purpose]||d.purpose)} · ${esc(EDGE_PROVIDERS[d.dns_provider]||d.dns_provider)}${d.proxied?' · proxied':''}${d.serve_lk?' · <span class="text-cyan-400">🖥 ссылка ЛК</span>':''}${(d.purpose==='sub'&&typeof d.device_count==='number')?' · 📱 '+d.device_count+' устр.':''}${d.enabled?'':' · выключен'}${d.notes?' · '+esc(d.notes):''}</div>
      </div>
      <div class="flex items-center gap-2 flex-shrink-0">
        <button onclick="openEdgeDomainModal(${d.id})" class="bg-gray-700 hover:bg-gray-600 w-9 h-9 rounded-lg"><i class="fa-solid fa-pen"></i></button>
        <button onclick="edgeDeleteDomain(${d.id})" class="bg-red-600/20 text-red-400 hover:bg-red-600/30 w-9 h-9 rounded-lg"><i class="fa-solid fa-trash-can"></i></button>
      </div>
    </div>
    <div class="mt-3"><div class="text-xs text-gray-500 mb-1">Целевые IP (A-записи):</div><div class="flex flex-wrap gap-2 items-center">${targets}</div></div>
    ${arec}
    <div class="mt-2 flex flex-wrap gap-2 items-center">
      <input id="edge-ip-${d.id}" placeholder="IP (напр. 1.2.3.4)" class="bg-gray-900 border border-gray-700 rounded px-2 py-1 text-xs w-44">
      <select id="edge-srv-${d.id}" class="bg-gray-900 border border-gray-700 rounded px-2 py-1 text-xs">${srvOpts}</select>
      <button onclick="edgeAddTarget(${d.id})" class="text-xs bg-green-600/20 text-green-300 hover:bg-green-600/30 px-2 py-1 rounded"><i class="fa-solid fa-plus mr-1"></i>IP</button>
      <button onclick="edgeFillFromNodes(${d.id})" class="text-xs bg-indigo-500/20 text-indigo-300 hover:bg-indigo-500/30 px-2 py-1 rounded" title="Пустить через ноды: авто-добавить IP из нод. site/tg_app — все включённые ноды (вкл. origin) + IP мастера; sub/cdn — ноды без origin. Существующее не трогает."><i class="fa-solid fa-wand-magic-sparkles mr-1"></i>Заполнить из нод</button>
    </div>
    ${plansBlock}
    ${d.dns_provider==='cloudflare'?`<div class="mt-3 border-t border-gray-700/60 pt-2 flex flex-wrap items-center gap-2">
      <span class="text-xs text-gray-500">${d.cname_target?('CNAME → <code class="text-gray-300">'+esc(d.cname_target)+'</code>'):'A-записи'} в Cloudflare${d.proxied?' (proxied)':' (DNS-only)'}:</span>
      <button onclick="edgeDnsPush(${d.id},true)" class="text-xs bg-blue-500/20 text-blue-300 hover:bg-blue-500/30 px-2 py-1 rounded">Dry-run</button>
      <button onclick="edgeDnsPush(${d.id},false)" class="text-xs bg-green-600/20 text-green-300 hover:bg-green-600/30 px-2 py-1 rounded">${d.cname_target?'Пушнуть CNAME':'Пушнуть A-записи'}</button>
    </div>`:''}
    <div class="mt-3 border-t border-gray-700/60 pt-2 flex flex-wrap items-center gap-2">
      <span class="text-xs text-gray-500">Серт на мастере (Let's Encrypt, DNS-01 CF):</span>
      <button onclick="edgeIssueCert(${d.id},true)" class="text-xs bg-blue-500/20 text-blue-300 hover:bg-blue-500/30 px-2 py-1 rounded">Dry-run</button>
      <button onclick="edgeIssueCert(${d.id},false)" class="text-xs bg-green-600/20 text-green-300 hover:bg-green-600/30 px-2 py-1 rounded">Выпустить серт</button>
    </div>
    <div class="mt-3 border-t border-gray-700/60 pt-2 flex flex-wrap items-center gap-2">
      <span class="text-xs text-gray-500">Раскатать серт+прокси на целевые НОДЫ:</span>
      <button onclick="edgeDeploy(${d.id},{dry:true})" class="text-xs bg-blue-500/20 text-blue-300 hover:bg-blue-500/30 px-2 py-1 rounded">Dry-run</button>
      <button onclick="edgeDeploy(${d.id},{dry:false})" class="text-xs bg-green-600/20 text-green-300 hover:bg-green-600/30 px-2 py-1 rounded">Раскатать живьём</button>
      <button onclick="edgeDeploy(${d.id},{dry:false,remove:true})" class="text-xs bg-red-600/20 text-red-400 hover:bg-red-600/30 px-2 py-1 rounded">Снять</button>
    </div>
    <div class="mt-3 border-t border-gray-700/60 pt-2 flex flex-wrap items-center gap-2">
      <span class="text-xs text-gray-500" title="Проверяет, что каждая нода реально отдаёт этот домен: верный серт (не маскировка) + запрос доходит до мастера (не 502/не петля). Запускается curl'ом --resolve с мастера. Делай ПЕРЕД постановкой A-записей в DNS.">Pre-flight (проверка нод перед A-записями):</span>
      <button onclick="edgePreflight(${d.id},'targets')" class="text-xs bg-amber-500/20 text-amber-300 hover:bg-amber-500/30 px-2 py-1 rounded"><i class="fa-solid fa-stethoscope mr-1"></i>Проверить цели</button>
      <button onclick="edgePreflight(${d.id},'candidates')" class="text-xs bg-amber-500/10 text-amber-200 hover:bg-amber-500/20 px-2 py-1 rounded" title="Проверить ноды, которые добавит «Заполнить из нод» (ещё до их добавления в цели)">Проверить кандидатов</button>
    </div>
    <pre id="edge-deploy-${d.id}" class="hidden mt-2 text-xs bg-black/40 border border-gray-700 rounded-lg p-2 overflow-x-auto text-gray-300 max-h-64 overflow-y-auto whitespace-pre-wrap"></pre>
  </div>`;
}
async function edgeDeploy(did,opt){
  opt=opt||{};
  if(opt.remove && !await uiConfirm('Снять edge-домен (серт+прокси) с целевых нод?'))return;
  if(opt.dry===false && !opt.remove && !await uiConfirm('Раскатать ЖИВЬЁМ на целевые ноды? (запишет nginx-блок+серт, nginx -t+reload). Требует NODE_SSH_ENABLED и обновлённый node-agent.'))return;
  const res=document.getElementById('edge-deploy-'+did);
  if(res){res.classList.remove('hidden');res.textContent='Выполняю…';}
  let j;
  try{ j=await(await fetch('/admin/api/edge-domain/deploy',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({domain_id:did,dry_run:opt.dry!==false,remove:!!opt.remove})})).json(); }
  catch(e){ if(res)res.textContent='Сбой сети'; return; }
  if(j.status!=='ok'){ if(res)res.textContent=j.msg||'Ошибка'; return; }
  if(res){
    let txt=(j.results||[]).map(r=>{
      const dm=(r.data&&r.data.msg)?r.data.msg:'';
      return '['+(r.ok?'OK':'FAIL')+'] '+(r.ip||r.server_id||'')+' '+(r.error||dm);
    }).join('\n');
    if(j.master_note) txt+='\n\n'+j.master_note;
    res.textContent=txt||'нет результатов';
  }
}
// «Пустить через ноды»: авто-добавить целевые IP домена из инвентаря нод.
// site/tg_app → все включённые ноды (вкл. origin) + IP мастера; sub/cdn → ноды без
// origin. ADD идемпотентный (существующее не трогает; лишнее удаляешь вручную ✗).
async function edgeFillFromNodes(did){
  const d=edgeDomains.find(x=>x.id===did);
  const p=d&&d.purpose;
  const rule=p==='cdn'?'только origin-ноды'
    :(p==='site'?'все включённые ноды (вкл. origin) + IP мастера'
    :'включённые ноды без origin + IP мастера');
  if(!await uiConfirm('Заполнить целевые IP из нод?\n\nДобавит: '+rule+'.\nСуществующие цели не трогает — лишнее удалишь вручную (✗).'))return;
  let j;
  try{ j=await(await fetch('/admin/api/edge-domain/fill-from-nodes',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({domain_id:did})})).json(); }
  catch(e){ alert('❌ Сбой сети: '+e.message); return; }
  if(j.status!=='ok'){ alert('❌ '+(j.msg||'Ошибка')); return; }
  alert('✅ '+(j.msg||'Готово'));
  loadEdgeDomains();
}
// Pre-flight: проверить, что проксирование домена через каждую цель/кандидата
// работает (верный серт + запрос доходит до мастера, не 502/петля). curl --resolve
// с мастера. Делать ПЕРЕД постановкой A-записей — чтобы не поймать битую ноду в бою
// (напр. мульти-IP ноду с неверным сертом → cert_fail). Вывод — в общий <pre>.
async function edgePreflight(did,scope){
  const res=document.getElementById('edge-deploy-'+did);
  if(res){res.classList.remove('hidden');res.textContent='Проверяю ноды (curl --resolve с мастера)…';}
  let j;
  try{ j=await(await fetch('/admin/api/edge-domain/preflight',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({domain_id:did,scope:scope||'targets'})})).json(); }
  catch(e){ if(res)res.textContent='❌ Сбой сети: '+e.message; return; }
  if(j.status!=='ok'){ if(res)res.textContent='❌ '+(j.msg||'Ошибка'); return; }
  const ic={ok:'✅',cert_fail:'🔴',proxy_fail:'🔴',unreachable:'⚠️',http_other:'⚠️'};
  const lines=(j.results||[]).map(r=>(ic[r.status]||'•')+' '+(r.ip||'')+(r.name?(' ('+r.name+')'):'')+' — '+r.reason);
  const s=j.summary||{};
  const head=(s.all_ok?'✅ Все цели ОК':('⚠️ Проблемные: '+(s.fail||0)+' из '+(s.total||0)))
    +'  ·  проба: '+(j.probe||'/')+'  ·  '+(j.scope||'targets');
  const tail=s.all_ok
    ?'\n\nМожно ставить A-записи этих нод в DNS.'
    :'\n\n🔴 cert_fail = мульти-IP/битый серт (перераскатай edge-блок на ноду обновлённым node-agent). 🔴 proxy_fail = петля/мастер лёг. ⚠️ unreachable = нода недоступна. НЕ ставь A-запись сломанной ноды.';
  if(res)res.textContent=head+'\n\n'+(lines.join('\n')||'нет целей')+tail;
}
// Выпустить серт домена НА МАСТЕРЕ (Let's Encrypt, DNS-01 CF, без nginx-блока).
// На успехе бэкенд проставит master_cert_dir → «Раскатать серт+прокси» найдёт серт.
async function edgeIssueCert(did,dry){
  if(!dry && !await uiConfirm('Выпустить Let\'s Encrypt серт домена НА МАСТЕРЕ?\n\ncertbot DNS-01 Cloudflare (нужен /etc/letsencrypt/cloudflare.ini с CF-токеном). На успехе проставит «путь серта на мастере» домену. Сначала прогони Dry-run.'))return;
  const res=document.getElementById('edge-deploy-'+did);
  if(res){res.classList.remove('hidden');res.textContent='Выпускаю серт (до ~2 мин, DNS-01 propagation)… не закрывай.';}
  let j;
  try{ j=await(await fetch('/admin/api/edge-domain/issue-cert',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({domain_id:did,dry_run:dry})})).json(); }
  catch(e){ if(res)res.textContent='❌ Сбой сети: '+e.message; return; }
  const r=j.result||{};
  let txt=(j.status==='ok'?'✅ ':'❌ ')+(j.msg||(j.status==='ok'?'Готово':'Ошибка'));
  if(r.cert_dir) txt+='\nmaster_cert_dir: '+r.cert_dir+(dry?'':' (проставлен домену)');
  if(r.method) txt+='\nметод: '+r.method;
  if(res)res.textContent=txt;
  // alert — чтобы результат НЕ стёрся при перерисовке карточек (reload ниже).
  alert(txt);
  if(j.status==='ok'&&!dry) loadEdgeDomains();   // подтянуть обновлённый master_cert_dir
}
// 2.4-CF: пуш A-записей в Cloudflare (только cloudflare-домены). Dry-run показывает
// план (создать/обновить/удалить/без изменений), живьём — применяет. Вывод — в тот
// же <pre id="edge-deploy-*">. Ошибки не глотаем (status + errors).
async function edgeDnsPush(did,dry){
  if(!dry && !await uiConfirm('Пушнуть A-записи в Cloudflare ЖИВЬЁМ?\n\nСоздаст/обновит/удалит A-записи зоны по целевым IP домена. Сначала прогони Dry-run.'))return;
  const res=document.getElementById('edge-deploy-'+did);
  if(res){res.classList.remove('hidden');res.textContent='Выполняю…';}
  let j;
  try{ j=await(await fetch('/admin/api/edge-domain/dns-push',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({domain_id:did,dry_run:dry})})).json(); }
  catch(e){ if(res)res.textContent='Сбой сети: '+e.message; return; }
  const r=j.result||{};
  let txt=(j.status==='ok'?'✅ ':'❌ ')+(j.msg||(j.status==='ok'?'Готово':'Ошибка'));
  if(r.plan){
    const p=r.plan;
    txt+='\nСоздать: '+((p.create||[]).join(', ')||'—')
       +'\nОбновить: '+((p.update||[]).join(', ')||'—')
       +'\nУдалить: '+((p.delete||[]).join(', ')||'—')
       +'\nБез изменений: '+((p.unchanged||[]).join(', ')||'—');
  }
  if(r.errors&&r.errors.length) txt+='\n\nОшибки:\n'+r.errors.join('\n');
  if(res)res.textContent=txt;
}
function openEdgeDomainModal(id){
  const d=id?edgeDomains.find(x=>x.id===id):null;
  document.getElementById('ed-id').value=d?d.id:'';
  const nm=document.getElementById('ed-name'); nm.value=d?d.name:''; nm.disabled=!!d;
  document.getElementById('ed-purpose').value=d?d.purpose:'sub';
  document.getElementById('ed-provider').value=d?d.dns_provider:'selectel';
  document.getElementById('ed-proxied').checked=d?!!d.proxied:false;
  document.getElementById('ed-enabled').checked=d?!!d.enabled:true;
  document.getElementById('ed-notes').value=d?(d.notes||''):'';
  document.getElementById('ed-mcert').value=d?(d.master_cert_dir||''):'';
  document.getElementById('ed-cname').value=d?(d.cname_target||''):'';
  const slk=document.getElementById('ed-serve-lk'); if(slk) slk.checked=d?!!d.serve_lk:false;
  document.getElementById('ed-modal-title').textContent=d?('Домен: '+d.name):'Новый домен';
  showModal('edge-domain-modal');
}
async function saveEdgeDomain(){
  const body={
    id:document.getElementById('ed-id').value||null,
    name:document.getElementById('ed-name').value.trim(),
    purpose:document.getElementById('ed-purpose').value,
    dns_provider:document.getElementById('ed-provider').value,
    proxied:document.getElementById('ed-proxied').checked,
    enabled:document.getElementById('ed-enabled').checked,
    notes:document.getElementById('ed-notes').value.trim(),
    master_cert_dir:document.getElementById('ed-mcert').value.trim(),
    cname_target:document.getElementById('ed-cname').value.trim(),
    serve_lk:(document.getElementById('ed-serve-lk')||{}).checked||false,
  };
  if(!body.name){alert('Укажите имя домена');return;}
  const j=await(await fetch('/admin/api/edge-domain/save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json();
  if(j.status==='ok'){closeModal();loadEdgeDomains();}else alert(j.msg||'Ошибка');
}
async function edgeDeleteDomain(id){
  if(!await uiConfirm('Удалить домен? СНАЧАЛА снимет: A-записи в Cloudflare + edge-блоки нод + master-блок. '
    +'Если что-то не снимется — домен НЕ удалится (чтобы не осталось висящих записей). Продолжить?'))return;
  await _edgeDoDelete(id,false);
}
// Строгое удаление: cleanup сперва, при провале — показать причины и предложить force.
async function _edgeDoDelete(id,force){
  let j;
  try{ j=await(await fetch('/admin/api/edge-domain/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id,force})})).json(); }
  catch(e){ alert('❌ Сбой сети: '+e.message); return; }
  const rm=j.removed||{};
  const _dns=()=>{ const x=rm.dns; if(!x) return ''; if(x.ok===true) return 'A-записи CF сняты ('+(x.removed||0)+')'; if(x.ok===null) return 'A-записи: '+(x.msg||'вручную'); return 'A-записи CF ✗ ('+(x.msg||'ошибка')+')'; };
  const _nodes=()=>{ const a=rm.nodes||[]; if(!a.length) return ''; const ok=a.filter(n=>n.ok===true).length, skip=a.filter(n=>n.ok===null).length; return 'ноды '+ok+'/'+a.length+(skip?(' ('+skip+' пропущено)'):''); };
  const _master=()=>{ const x=rm.master; return x?('мастер '+(x.ok?'✓':'✗')):''; };
  const parts=[_dns(),_nodes(),_master()].filter(Boolean);
  if(j.status!=='ok'){
    const errs=(j.errors||[]).map(e=>'• '+e).join('\n');
    if(j.can_force){
      if(await uiConfirm('❌ '+(j.msg||'Снятие не прошло — домен НЕ удалён.')+'\n\n'+errs
        +'\n\nУдалить ПРИНУДИТЕЛЬНО (строку из реестра), оставив неснятый мусор на снятие вручную?')){
        await _edgeDoDelete(id,true);
      }
      return;
    }
    alert('❌ '+(j.msg||'Ошибка')+(errs?('\n\n'+errs):''));
    return;
  }
  const forced=j.forced?' ⚠️ ПРИНУДИТЕЛЬНО (остался мусор — снимите вручную)':'';
  alert('✅ Домен удалён'+forced+'.'+(parts.length?('\nСнято: '+parts.join(', ')+'.'):''));
  loadEdgeDomains();
}
async function edgeAddTarget(did){
  const ip=(document.getElementById('edge-ip-'+did).value||'').trim();
  const srv=document.getElementById('edge-srv-'+did).value;
  if(!ip){alert('Укажите IP');return;}
  const j=await(await fetch('/admin/api/edge-domain/target/add',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({domain_id:did,ip:ip,server_id:srv})})).json();
  if(j.status==='ok')loadEdgeDomains();else alert(j.msg||'Ошибка');
}
async function edgeRemoveTarget(did,ip){
  const j=await(await fetch('/admin/api/edge-domain/target/remove',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({domain_id:did,ip:ip})})).json();
  if(j.status==='ok')loadEdgeDomains();else alert(j.msg||'Ошибка');
}
async function edgeSavePlans(did){
  const ids=[...document.querySelectorAll('input[data-edge-plan="'+did+'"]:checked')].map(c=>Number(c.value));
  const j=await(await fetch('/admin/api/edge-domain/plans',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({domain_id:did,plan_ids:ids})})).json();
  if(j.status==='ok')loadEdgeDomains();else alert(j.msg||'Ошибка');
}

/* ---- 2.1: версия прода (read-only, вкладка «Система») ---- */
async function loadProdVersion(){
  const el=document.getElementById('prod-version');
  if(!el) return;
  try{
    const j=await(await fetch('/admin/api/system/version')).json();
    if(j.status!=='ok'){el.textContent='н/д';return;}
    const dirty=j.dirty?'<span class="text-yellow-400"> · есть незакоммиченные правки</span>':'';
    el.innerHTML=`<div><b class="text-gray-200">${esc(j.commit)}</b> <span class="text-gray-400">(${esc(j.branch)})</span>${dirty}</div>
      <div class="text-gray-400 mt-1">${esc(j.subject||'')}</div>
      <div class="text-gray-500 mt-1">${esc(j.committed_at||'')}</div>
      ${j.prod_ok_tag?`<div class="text-gray-500 mt-1">тег: ${esc(j.prod_ok_tag)}</div>`:''}
      ${j.rollback_point?`<div class="text-gray-500 mt-1">точка отката: <code>${esc(j.rollback_point)}</code></div>`:''}`;
  }catch(e){ el.textContent='сбой'; }
}

/* ===================== Откат бэкенда (ноя-2026) ===================== */
let _rbTarget=null, _rbEnabled=false;
async function loadRollback(){
  const box=document.getElementById('rollback-list');
  if(!box) return;
  box.innerHTML='<div class="text-gray-500">Загрузка версий…</div>';
  _rbTarget=null;
  let j;
  try{ j=await(await fetch('/admin/api/rollback/versions')).json(); }
  catch(e){ box.innerHTML='<div class="text-red-400">Сбой загрузки версий</div>'; return; }
  if(j.status!=='ok'){ box.innerHTML='<div class="text-red-400">'+esc(j.msg||'Ошибка')+'</div>'; return; }
  _rbEnabled=!!j.enabled;
  const vers=j.versions||[];
  if(!vers.length){ box.innerHTML='<div class="text-gray-500">Нет версий (prod-ok тегов). Появятся после первого деплоя через deploy.sh.</div>'; }
  else { box.innerHTML=vers.map(rollbackRow).join(''); }
  // Блок запуска показываем только если фича включена .env-гейтом.
  const runBox=document.getElementById('rollback-run-box');
  if(runBox) runBox.classList.toggle('hidden', !_rbEnabled);
  if(!_rbEnabled){
    box.innerHTML += '<div class="mt-3 text-xs text-amber-300/90 bg-amber-900/20 border border-amber-800/40 rounded-lg p-2">'
      + 'Откат из админки <b>выключен</b> (<code>ADMIN_ROLLBACK_ENABLED=false</code> в .env — осознанный гейт). '
      + 'Закреплять ⭐ можно уже сейчас. Включить: задать <code>ADMIN_ROLLBACK_ENABLED=true</code> в .env + <code>systemctl restart sihaadmin</code>. '
      + 'Всегда доступен SSH-откат: <code>sudo scripts/ops/rollback.sh --list</code>.</div>';
  }
  const sel=document.getElementById('rollback-selected'); if(sel) sel.textContent='';
  const out=document.getElementById('rollback-out'); if(out) out.classList.add('hidden');
}
function rollbackRow(v){
  const star=v.pinned
    ? '<i class="fa-solid fa-star text-amber-400"></i>'
    : '<i class="fa-regular fa-star text-gray-500"></i>';
  const cur=v.is_current
    ? '<span class="text-xs bg-green-500/20 text-green-300 px-2 py-0.5 rounded-full whitespace-nowrap"><i class="fa-solid fa-location-dot mr-1"></i>вы здесь</span>'
    : '';
  // Выбрать для отката можно только НЕ-текущую версию и только если фича включена.
  const pick=(!v.is_current && _rbEnabled)
    ? `<button onclick="selectRollbackTarget('${esc(v.tag)}')" class="rb-pick text-xs bg-amber-500/20 text-amber-300 hover:bg-amber-500/30 px-2 py-1 rounded whitespace-nowrap" data-tag="${esc(v.tag)}">Выбрать</button>`
    : '';
  return `<div class="rb-row flex items-start gap-3 bg-gray-900/40 border border-gray-700 rounded-lg p-2" data-tag="${esc(v.tag)}">
    <button onclick="togglePin('${esc(v.tag)}')" title="Закрепить ⭐ (не удаляется из архива)" class="pt-0.5 flex-shrink-0">${star}</button>
    <div class="min-w-0 flex-1">
      <div class="flex items-center gap-2 flex-wrap">
        <code class="text-gray-200">${esc(v.sha||'')}</code>
        <span class="text-gray-500 text-xs">${esc(v.date||'')}</span>
        ${cur}
      </div>
      <div class="text-gray-400 text-xs mt-0.5 break-words">${esc(v.subject||'')}</div>
      <div class="text-gray-600 text-[11px] mt-0.5 font-mono">${esc(v.tag)}</div>
    </div>
    <div class="flex-shrink-0">${pick}</div>
  </div>`;
}
async function togglePin(tag){
  let j;
  try{ j=await(await fetch('/admin/api/rollback/pin',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({tag})})).json(); }
  catch(e){ alert('Сбой сети'); return; }
  if(j.status!=='ok'){ alert(j.msg||'Ошибка'); return; }
  loadRollback();
}
function selectRollbackTarget(tag){
  _rbTarget=tag;
  document.querySelectorAll('.rb-row').forEach(r=>{
    r.classList.toggle('ring-2', r.dataset.tag===tag);
    r.classList.toggle('ring-amber-500', r.dataset.tag===tag);
  });
  const sel=document.getElementById('rollback-selected');
  if(sel) sel.innerHTML='Выбрана версия для отката: <code class="text-amber-300">'+esc(tag)+'</code>';
}
async function runRollback(){
  if(!_rbEnabled){ alert('Откат из админки выключен (ADMIN_ROLLBACK_ENABLED).'); return; }
  if(!_rbTarget){ alert('Сначала выбери версию кнопкой «Выбрать».'); return; }
  const pwd=(document.getElementById('rollback-pwd')||{}).value||'';
  if(!pwd){ alert('Введи пароль администратора.'); return; }
  if(!await uiConfirm('Откатить прод на '+_rbTarget+'?\n\nПрод перезапустится (~минуту панель может быть недоступна). БД НЕ откатывается (миграции аддитивны).')) return;
  const btn=document.getElementById('rollback-run-btn');
  const out=document.getElementById('rollback-out');
  if(btn){ btn.disabled=true; btn.classList.add('opacity-50'); }
  if(out){ out.classList.remove('hidden'); out.textContent='Запускаю откат…'; }
  let j;
  try{ j=await(await fetch('/admin/api/rollback/run',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({target:_rbTarget,password:pwd})})).json(); }
  catch(e){ if(out)out.textContent='Сбой сети (возможно, прод уже перезапускается — подожди и обнови страницу).'; return; }
  const pwdEl=document.getElementById('rollback-pwd'); if(pwdEl) pwdEl.value='';
  if(j.status!=='ok'){
    if(out)out.textContent=(j.msg||'Ошибка')+(j.unit?('\n\nДиагностика: journalctl -u '+j.unit+' -f'):'');
    if(btn){ btn.disabled=false; btn.classList.remove('opacity-50'); }
    return;
  }
  if(out)out.textContent=(j.msg||'Откат запущен.')+'\n\nОбновлю карточку версии через ~45с…';
  // Прод (включая sihaadmin) вот-вот рестартнёт — запрос может оборваться. Через
  // ~45с перечитываем версию (к этому моменту health обычно зелёный).
  setTimeout(()=>{ loadProdVersion(); loadRollback(); if(btn){ btn.disabled=false; btn.classList.remove('opacity-50'); } }, 45000);
}

/* ===================== Токены заведения нод (2.2) ===================== */
let nodeTokens=[];
async function loadNodeTokens(){
  const box=document.getElementById('nodetokens-list');
  if(box) box.innerHTML='<div class="text-gray-500 text-center py-8">Загрузка...</div>';
  let j;
  try{ j=await(await fetch('/admin/api/node-tokens')).json(); }
  catch(e){ if(box) box.innerHTML='<div class="text-red-400 text-center py-8">Сбой загрузки</div>'; return; }
  nodeTokens=j.items||[];
  const baseEl=document.getElementById('nt-base'); if(baseEl) baseEl.textContent=(j.dir_base||'')+'/<TOKEN>';
  if(!box) return;
  if(!nodeTokens.length){ box.innerHTML='<div class="text-gray-500 text-center py-8">Токенов нет ('+esc(j.dir_base||'')+'). «Добавить токен» — создать первый (или node-cmd.sh / publish.sh на мастере).</div>'; return; }
  box.innerHTML=nodeTokens.map(nodeTokenCard).join('');
}
function nodeTokenCard(t){
  const pk=t.has_pubkey?'<span class="text-xs text-green-400"><i class="fa-solid fa-key mr-1"></i>pubkey в раздаче</span>':'<span class="text-xs text-gray-500">pubkey не положен</span>';
  const tok=esc(t.token);
  const pwRow = t.has_password
    ? `<span class="text-xs text-amber-300"><i class="fa-solid fa-lock mr-1"></i>пароль установлен</span>
       <button onclick="tokenPwReset('${tok}')" class="text-xs bg-amber-500/20 text-amber-200 hover:bg-amber-500/30 px-2 py-1 rounded">Сбросить пароль</button>
       <button onclick="tokenPwRemove('${tok}')" class="text-xs bg-gray-600/30 text-gray-300 hover:bg-gray-600/50 px-2 py-1 rounded">Убрать пароль</button>`
    : `<span class="text-xs text-gray-500"><i class="fa-solid fa-lock-open mr-1"></i>без пароля</span>
       <button onclick="tokenPwSet('${tok}')" class="text-xs bg-amber-500/20 text-amber-200 hover:bg-amber-500/30 px-2 py-1 rounded">Поставить пароль</button>`;
  return `<div class="bg-gray-800 rounded-2xl p-4 border border-gray-700">
    <div class="flex items-center justify-between gap-3 flex-wrap">
      <div class="min-w-0"><div class="font-mono text-sm text-gray-200 break-all">${tok}</div><div class="mt-1">${pk}</div></div>
      <div class="flex items-center gap-2 flex-shrink-0">
        <button onclick="publishToken('${tok}')" class="text-sm bg-green-600/20 text-green-300 hover:bg-green-600/30 px-3 py-1.5 rounded-lg font-semibold"><i class="fa-solid fa-upload mr-1"></i> Опубликовать</button>
        <button onclick="deleteToken('${tok}')" class="text-sm bg-red-600/20 text-red-300 hover:bg-red-600/30 px-3 py-1.5 rounded-lg font-semibold" title="Удалить токен (revoke)"><i class="fa-solid fa-trash"></i></button>
      </div>
    </div>
    <div class="mt-3 flex flex-wrap items-center gap-2">
      <input id="nt-label-${tok}" value="${esc(t.label||'')}" placeholder="метка (напр. Финляндия)" class="bg-gray-900 border border-gray-700 rounded px-2 py-1 text-xs w-48">
      <label class="text-xs text-gray-300 inline-flex items-center gap-1"><input type="checkbox" id="nt-ssh-${tok}" ${t.enroll_ssh?'checked':''}> подключать по SSH (класть pubkey)</label>
      <button onclick="saveToken('${tok}')" class="text-xs bg-blue-500/20 text-blue-300 hover:bg-blue-500/30 px-2 py-1 rounded">Сохранить</button>
    </div>
    <div class="mt-2 flex flex-wrap items-center gap-2">
      <input id="nt-baseurl-${tok}" value="${esc(t.base_url||'')}" placeholder="BASE_URL раздачи (напр. https://deploy.invalid/appaz-deploy)" class="bg-gray-900 border border-gray-700 rounded px-2 py-1 text-xs flex-1 min-w-[260px]">
      <span class="text-xs text-gray-500" title="Пусто = глобальный APPAZ_PUBLISH_BASE_URL. Задай deploy-домен (A-записи = IP зарубежных нод, проксируют на мастер) для бека с заблокированным IP: команда ноды и нода→мастер API пойдут через него."><i class="fa-solid fa-circle-info"></i> для бека (deploy-домен)</span>
    </div>
    <div class="mt-2 flex flex-wrap items-center gap-2">${pwRow}</div>
    <div class="mt-2 text-xs text-gray-500">Команда ноды: <code class="text-gray-300 break-all">${esc(t.oneliner||'')}</code>
      <button onclick="navigator.clipboard&&navigator.clipboard.writeText('${esc(t.oneliner||'')}')" class="ml-1 text-gray-400 hover:text-white" title="Копировать"><i class="fa-solid fa-copy"></i></button></div>
  </div>`;
}
async function createToken(){
  const le=document.getElementById('nt-new-label');
  const label=le?le.value.trim():'';
  const bue=document.getElementById('nt-new-baseurl');
  const base_url=bue?bue.value.trim():'';
  const res=document.getElementById('nt-result');
  if(res){res.classList.remove('hidden');res.textContent='Создаю токен…';}
  let j;
  try{ j=await(await fetch('/admin/api/node-token/create',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({label:label,base_url:base_url})})).json(); }
  catch(e){ if(res)res.textContent='Сбой сети'; return; }
  if(j.status!=='ok'){ if(res)res.textContent=j.msg||'Ошибка'; return; }
  if(le)le.value=''; if(bue)bue.value='';
  if(res)res.textContent='Токен создан: '+j.token+'\n\n'+((j.publish&&j.publish.output)||'');
  loadNodeTokens();
}
async function deleteToken(token){
  if(!await uiConfirm('Удалить токен '+token+'?\nКаталог раздачи будет снесён — bootstrap (404) и TG-реле (403) этого токена перестанут работать. Уже поднятые ноды не трогаются.'))return;
  let j;
  try{ j=await(await fetch('/admin/api/node-token/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({token:token})})).json(); }
  catch(e){ toast('Сбой сети','err'); return; }
  if(j.status==='ok'){ toast('Токен удалён','ok'); loadNodeTokens(); } else toast(j.msg||'Ошибка','err');
}
let _ntpwToken=null,_ntpwKind=null;
function _ntpwOpen(token,kind){
  _ntpwToken=token; _ntpwKind=kind;
  const titles={set:'Поставить пароль токена',reset:'Сбросить пароль токена',remove:'Убрать пароль токена'};
  const hints={
    set:'Задайте пароль. После подтверждения по ссылке из письма поднятие ноды этим токеном будет требовать пароль.',
    reset:'Задайте новый пароль (если старый забыт). Применится после подтверждения по ссылке из письма.',
    remove:'Снять пароль с токена '+token+' — поднятие ноды перестанет его требовать. Нужно подтверждение по ссылке из письма.'};
  document.getElementById('ntpw-title').textContent=titles[kind]||'Пароль токена';
  document.getElementById('ntpw-hint').textContent=hints[kind]||'';
  document.getElementById('ntpw-new').value='';
  document.getElementById('ntpw-admin').value='';
  document.getElementById('ntpw-new-row').style.display=(kind==='remove')?'none':'';
  document.getElementById('ntpw-admin-row').style.display=(kind==='reset')?'none':'';
  const r=document.getElementById('ntpw-result'); if(r){r.classList.add('hidden');r.textContent='';}
  showModal('nodetoken-pw-modal');
}
function tokenPwSet(token){ _ntpwOpen(token,'set'); }
function tokenPwReset(token){ _ntpwOpen(token,'reset'); }
function tokenPwRemove(token){ _ntpwOpen(token,'remove'); }
async function tokenPwModalSubmit(){
  const kind=_ntpwKind,token=_ntpwToken,body={};
  const r=document.getElementById('ntpw-result');
  const warn=(m)=>{ if(r){r.classList.remove('hidden');r.textContent=m;} };
  // Валидация — ИНЛАЙН в модалке (не блокирующий alert): видно рядом с полем.
  if(kind!=='remove'){ const pw=document.getElementById('ntpw-new').value; if((pw||'').length<6){warn('Пароль токена — минимум 6 символов');return;} body.new_password=pw; }
  if(kind!=='reset'){ const ap=document.getElementById('ntpw-admin').value; if(!ap){warn('Введите пароль админки');return;} body.admin_password=ap; }
  warn('Отправляю…');
  let j;
  try{ j=await(await fetch('/admin/api/node-token/password/request',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(Object.assign({token:token,kind:kind},body))})).json(); }
  catch(e){ warn('Сбой сети'); return; }
  // Успех — закрываем модалку + исчезающий toast (вместо браузерной «системной модалки»).
  if(j.status==='ok'){ closeModal(); toast(j.msg||'Письмо отправлено — подтвердите по ссылке','ok',6000); }
  else warn(j.msg||'Ошибка');
}
async function saveToken(token){
  const label=document.getElementById('nt-label-'+token).value.trim();
  const enroll=document.getElementById('nt-ssh-'+token).checked;
  const buEl=document.getElementById('nt-baseurl-'+token);
  const base_url=buEl?buEl.value.trim():'';
  const j=await(await fetch('/admin/api/node-token/toggle',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({token:token,label:label,enroll_ssh:enroll,base_url:base_url})})).json();
  if(j.status==='ok'){ toast('Сохранено','ok'); loadNodeTokens(); } else toast(j.msg||'Ошибка','err');
}
async function publishToken(token){ await _publishTokens({token:token}); }
async function publishAllTokens(){ if(!await uiConfirm('Опубликовать ВСЕ токены? (перепакует раздачу каждого)'))return; await _publishTokens({}); }
async function _publishTokens(extra){
  const res=document.getElementById('nt-result');
  if(res){res.classList.remove('hidden');res.textContent='Публикую…';}
  const pull=document.getElementById('nt-pull').checked;
  let j;
  try{ j=await(await fetch('/admin/api/node-token/publish',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(Object.assign({pull:pull},extra))})).json(); }
  catch(e){ if(res)res.textContent='Сбой сети'; return; }
  if(j.status!=='ok'){ if(res)res.textContent=j.msg||'Ошибка'; return; }
  if(res) res.textContent=(j.results||[]).map(r=>`[${r.ok?'OK':'FAIL'}] ${r.token}\n${r.output||''}`).join('\n\n--------\n\n');
  loadNodeTokens();
}

/* ===================== Флаги серверов (клиентские имена карточек) ===================== */
let serverFlags=[];
async function loadServerFlags(){
  const box=document.getElementById('serverflags-list'); if(!box)return;
  let j;
  try{ j=await(await fetch('/admin/api/server-flags')).json(); }
  catch(e){ box.innerHTML='<div class="text-red-400 text-sm py-2">Сбой загрузки</div>'; return; }
  serverFlags=j.items||[];
  box.innerHTML = serverFlags.length ? serverFlags.map(serverFlagRow).join('')
    : '<div class="text-gray-500 text-sm py-2">Флагов нет. Добавьте первый (напр. «🇳🇱 Нидерланды»).</div>';
}
function serverFlagRow(f){
  const fid=f.id;
  return `<div class="flex items-center gap-2 bg-gray-800 rounded-lg p-2 border border-gray-700">
    <span class="text-xs text-gray-500 w-6 text-right">${fid}</span>
    <input id="sf-label-${fid}" value="${esc(f.label||'')}" class="flex-1 bg-gray-900 border border-gray-700 rounded px-2 py-1 text-sm">
    <input id="sf-order-${fid}" type="number" value="${f.sort_order!=null?f.sort_order:0}" title="Порядок сортировки" class="w-16 bg-gray-900 border border-gray-700 rounded px-2 py-1 text-sm">
    <button onclick="saveServerFlag(${fid})" class="text-xs bg-blue-500/20 text-blue-300 hover:bg-blue-500/30 px-2 py-1 rounded">Сохранить</button>
    <button onclick="deleteServerFlag(${fid})" class="text-xs bg-red-600/20 text-red-300 hover:bg-red-600/30 px-2 py-1 rounded" title="Удалить"><i class="fa-solid fa-trash"></i></button>
  </div>`;
}
async function _saveServerFlag(body){
  let j;
  try{ j=await(await fetch('/admin/api/server-flags/save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json(); }
  catch(e){ alert('Сбой сети'); return; }
  if(j.status==='ok')loadServerFlags(); else alert(j.msg||'Ошибка');
}
function addServerFlag(){
  const le=document.getElementById('sf-new-label'); const label=(le?le.value:'').trim();
  if(!label){ alert('Введите метку флага (эмодзи+страна)'); return; }
  if(le)le.value='';
  _saveServerFlag({label:label});
}
function saveServerFlag(id){
  const label=(document.getElementById('sf-label-'+id)?.value||'').trim();
  const order=parseInt(document.getElementById('sf-order-'+id)?.value||'0',10)||0;
  if(!label){ alert('Метка не может быть пустой'); return; }
  _saveServerFlag({id:id,label:label,sort_order:order});
}
async function deleteServerFlag(id){
  if(!await uiConfirm('Удалить флаг?'))return;
  let j;
  try{ j=await(await fetch('/admin/api/server-flags/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:id})})).json(); }
  catch(e){ alert('Сбой сети'); return; }
  if(j.status==='ok')loadServerFlags(); else alert(j.msg||'Ошибка');
}

/* ===================== Шаблоны подключений (эпик ноя-2026) ===================== */
let connTemplates=[];
const CT_OS=['*','android','ios','windows','macos','linux'];
const CT_APP=['*','happ','incy','generic'];

async function loadConnTemplates(){
  const box=document.getElementById('conntemplates-list');
  if(box) box.innerHTML='<div class="text-gray-500 text-center py-8">Загрузка...</div>';
  let j;
  try{ j=await(await fetch('/admin/api/conn-templates')).json(); }
  catch(e){ if(box) box.innerHTML='<div class="text-red-400 text-center py-8">Сбой загрузки</div>'; return; }
  connTemplates=j.items||[];
  if(box){
    box.innerHTML = connTemplates.length ? connTemplates.map(ctTemplateCard).join('')
      : '<div class="text-gray-500 text-center py-8">Шаблонов нет. «Новый шаблон» — создать первый.</div>';
  }
  ctRenderFpGrid('ct-fallback-grid', ctFpRowsFromJson(j.fallback_fp_rules||''));
}
function ctTemplateCard(t){
  const on=!!t.enabled;
  let proto='',port='';
  try{ const b=JSON.parse(t.inbound_json||'{}'); proto=b.protocol||''; port=b.port||''; }catch(e){}
  const nFp=ctFpRowsFromJson(t.fp_rules_json||'').length;
  return `<div class="bg-gray-800 rounded-2xl p-4 border border-gray-700">
    <div class="flex items-center justify-between gap-3 flex-wrap">
      <div class="min-w-0">
        <div class="font-semibold text-gray-200 break-all">${esc(t.name||'(без имени)')} <span class="text-xs text-gray-500">#${t.id}</span></div>
        <div class="text-xs text-gray-500 mt-1">${esc(proto)}${port?(' :'+esc(''+port)):''} · маркер <code class="text-gray-400">@tpl${t.id}</code> · fp-правил: ${nFp}</div>
      </div>
      <div class="flex items-center gap-2 flex-shrink-0">
        <label class="text-xs text-gray-300 inline-flex items-center gap-1"><input type="checkbox" ${on?'checked':''} onchange="ctToggleTemplate(${t.id}, this.checked)"> включён</label>
        <button onclick="ctOpenEditor(${t.id})" class="text-xs bg-blue-500/20 text-blue-300 hover:bg-blue-500/30 px-2.5 py-1 rounded">Изменить</button>
        <button onclick="ctDeleteTemplate(${t.id})" class="text-xs bg-red-500/20 text-red-300 hover:bg-red-500/30 px-2.5 py-1 rounded">Удалить</button>
      </div>
    </div>
  </div>`;
}

// ── fp-грид (строки ОС/приложение/fp-веса) ──
function ctFpRowsFromJson(s){
  let arr=[]; try{ arr=JSON.parse(s||'[]'); }catch(e){ return []; }
  if(!Array.isArray(arr)) return [];
  return arr.map(r=>({
    os:(r&&r.os)||'*', app:(r&&r.app)||'*',
    fp: Array.isArray(r&&r.fp) ? r.fp.map(x=>Array.isArray(x)?(x[0]+':'+(x[1]==null?1:x[1])):(''+x)).join(', ') : ''
  })).filter(r=>r.fp);
}
function _ctSel(opts, val){
  return opts.map(o=>`<option value="${o}" ${o===val?'selected':''}>${o}</option>`).join('');
}
function ctFpRowHtml(row){
  row=row||{os:'*',app:'*',fp:''};
  return `<div class="ct-fp-row flex flex-wrap items-center gap-2">
    <select class="ct-os inp !py-1 !w-auto text-xs">${_ctSel(CT_OS,row.os)}</select>
    <select class="ct-app inp !py-1 !w-auto text-xs">${_ctSel(CT_APP,row.app)}</select>
    <input class="ct-fp inp !py-1 text-xs flex-1 min-w-[160px]" placeholder="chrome:3, qq:1" value="${esc(row.fp||'')}">
    <button onclick="this.closest('.ct-fp-row').remove()" class="text-red-300 hover:text-red-200 text-xs px-2"><i class="fa-solid fa-xmark"></i></button>
  </div>`;
}
function ctRenderFpGrid(gridId, rows){
  const g=document.getElementById(gridId); if(!g) return;
  g.innerHTML=(rows&&rows.length?rows:[]).map(ctFpRowHtml).join('');
}
function ctAddFpRow(gridId, row){
  const g=document.getElementById(gridId); if(!g) return;
  g.insertAdjacentHTML('beforeend', ctFpRowHtml(row));
}
function _ctParseFpText(txt){
  // "chrome:3, qq:1" | "safari" → [["chrome",3],["qq",1]] | [["safari",1]]
  const out=[];
  (txt||'').split(',').forEach(part=>{
    part=part.trim(); if(!part) return;
    const i=part.lastIndexOf(':');
    let name=part, w=1;
    if(i>0){ name=part.slice(0,i).trim(); const n=parseInt(part.slice(i+1),10); if(!isNaN(n)) w=n; }
    if(name) out.push([name, w<0?0:w]);
  });
  return out;
}
function ctGridToJson(gridId){
  const g=document.getElementById(gridId); if(!g) return '';
  const rows=[];
  g.querySelectorAll('.ct-fp-row').forEach(r=>{
    const fp=_ctParseFpText(r.querySelector('.ct-fp').value);
    if(!fp.length) return;
    rows.push({os:r.querySelector('.ct-os').value, app:r.querySelector('.ct-app').value, fp:fp});
  });
  return rows.length?JSON.stringify(rows):'';
}

// ── модалка редактора ──
function ctOpenEditor(id){
  const t = id ? connTemplates.find(x=>x.id===id) : null;
  document.getElementById('ct-editor-title').textContent = t?('Шаблон #'+t.id):'Новый шаблон подключения';
  document.getElementById('ct-id').value = t?t.id:'';
  document.getElementById('ct-name').value = t?(t.name||''):'';
  document.getElementById('ct-sort').value = t?(t.sort_order||0):0;
  document.getElementById('ct-enabled').checked = t?!!t.enabled:true;
  document.getElementById('ct-inbound').value = t?(t.inbound_json||''):'';
  document.getElementById('ct-client-stream').value = t?(t.client_stream_json||''):'';
  ctRenderFpGrid('ct-fp-grid', t?ctFpRowsFromJson(t.fp_rules_json||''):[]);
  document.getElementById('ct-editor').classList.remove('hidden');
}
function ctCloseEditor(){ document.getElementById('ct-editor').classList.add('hidden'); }
async function ctSaveTemplate(){
  const body={
    id: document.getElementById('ct-id').value||null,
    name: document.getElementById('ct-name').value.trim(),
    sort_order: parseInt(document.getElementById('ct-sort').value,10)||0,
    enabled: document.getElementById('ct-enabled').checked,
    inbound_json: document.getElementById('ct-inbound').value,
    fp_rules_json: ctGridToJson('ct-fp-grid'),
    client_stream_json: document.getElementById('ct-client-stream').value,
  };
  if(!body.name){ alert('Укажите имя'); return; }
  let j;
  try{ j=await(await fetch('/admin/api/conn-template/save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json(); }
  catch(e){ alert('Сбой сети'); return; }
  if(j.status==='ok'){ ctCloseEditor(); loadConnTemplates(); } else alert(j.msg||'Ошибка');
}
async function ctToggleTemplate(id, enabled){
  const j=await(await fetch('/admin/api/conn-template/toggle',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:id,enabled:enabled})})).json();
  if(j.status!=='ok'){ alert(j.msg||'Ошибка'); loadConnTemplates(); }
}
async function ctDeleteTemplate(id){
  if(!await uiConfirm('Удалить шаблон #'+id+'? (инбаунды на нодах НЕ трогаются)')) return;
  const j=await(await fetch('/admin/api/conn-template/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:id})})).json();
  if(j.status==='ok') loadConnTemplates(); else alert(j.msg||'Ошибка');
}
async function ctSaveFallback(){
  const j=await(await fetch('/admin/api/conn-template/fallback',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({fp_rules_json:ctGridToJson('ct-fallback-grid')})})).json();
  if(j.status==='ok') alert('Глобальный fp-fallback сохранён'); else alert(j.msg||'Ошибка');
}

// Поле поиска юзеров (#u-search) НЕ должно переживать перезагрузку / «назад-вперёд»:
// Chromium/Yandex восстанавливают последнее введённое значение (напр. «admin»)
// даже при autocomplete=off. Чистим явно на загрузке и на pageshow (bfcache-возврат).
// Внутрисессионный ввод не трогаем (pageshow не срабатывает при обычной навигации по вкладкам).
function _clearUserSearch(){ try{ const el=document.getElementById('u-search'); if(el) el.value=''; }catch(e){} }
window.addEventListener('pageshow', _clearUserSearch);
_clearUserSearch();

async function editTrial(save = false) {
  const form = document.getElementById('trial-form');
  const fields = form.elements;
  const output = form.querySelector('output');
  const group = form.querySelector('fieldset');
  if (form.dataset.busy) return;
  const options = {cache:'no-store'};
  if (save) {
    const [rub, fraction = ''] = fields.price.value.split(/[.,]/);
    const price = Number(rub + fraction.padEnd(2, '0'));
    if (!Number.isSafeInteger(price)) {
      output.textContent = 'Проверьте цену.';
      return;
    }
    options.method = 'POST';
    options.headers = {'Content-Type':'application/json'};
    options.body = JSON.stringify({enabled:fields.enabled.checked,
      duration_days:fields.days.valueAsNumber, price_kopecks:price});
  }
  form.dataset.busy = '1';
  group.disabled = true;
  output.textContent = save ? 'Сохраняем…' : 'Загружаем…';
  try {
    const response = await fetch('/admin/api/config/trial', options);
    const data = await response.json();
    if (!response.ok || data.status !== 'ok') throw new Error();
    const trial = data.trial;
    fields.enabled.checked = trial.enabled;
    fields.days.value = trial.duration_days;
    fields.price.value = String(trial.price_kopecks).padStart(3, '0').replace(/(..)$/, ',$1');
    output.textContent = save ? 'Настройки сохранены.' : '';
    group.disabled = false;
  } catch {
    output.textContent = save ? 'Не удалось сохранить. Проверьте данные и повторите попытку.'
                              : 'Не удалось загрузить настройки. Откройте раздел ещё раз.';
    group.disabled = !save;
  } finally {
    delete form.dataset.busy;
  }
}
document.getElementById('trial-form').addEventListener('submit', event => {
  event.preventDefault();
  editTrial(true);
});
