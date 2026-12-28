"use strict";

const nodeForm=byId("node"), nf=nodeForm.elements;
let editing, registry=[], knownPools=[], catalogItems=[], snapshot;
const choose=(list)=>list.map(x=>typeof x==="string" ? [x,x] : x);
function control(box,key,label,initial="",options=null,kind="text") {
  const wrap=element("label",label);
  const input=element(options ? "select" : kind==="json" ? "textarea" : "input");
  if(options) for(const [value,title] of choose(options)) input.add(new Option(title,value));
  else if(kind!=="json") input.type=kind;
  input.dataset.field=key;
  if(kind==="checkbox") { input.checked=initial;wrap.prepend(input); }
  else {
    input.value=kind==="json"? JSON.stringify(initial,null,2) : initial ?? "";
    wrap.append(input);
  }
  box.append(wrap);
  return input;
}
function values(box) {
  const result={};
  for(const field of box.querySelectorAll("[data-field]")){
    result[field.dataset.field]=field.dataset.field==="template_id"?Number(field.value)||null:field.type==="checkbox"?field.checked:field.type==="number"?
      field.valueAsNumber|| (field.value==="0"?0:null) :field.tagName==="TEXTAREA"?
        JSON.parse(field.value||"{}"):field.value.trim();
  }
  return result;
}
function group(id) {
  const box=element("div","","node-grid subrow");
  byId(id).append(box);
  box.append(action("Убрать",()=>box.remove()));
  return box;
}
function domainRow(r={}) {
  const b=group("node-domains");
  control(b,"host","Адрес",r.host).required=true;
  control(b,"label","Метка",r.label);
  control(b,"port","Порт",r.port,null,"number");
  control(b,"enabled","Включён",r.enabled??true,null,"checkbox");
}
function inboundRow(r={},id="node-inbounds",domains=rows("node-domains")) {
  const b=group(id);
  control(b,"id","ID",r.id,null,"number").required=true;
  control(b,"enabled","Включён",r.enabled??r.enable??true,null,"checkbox");
  const remark=control(b,"remark","Метка",r.remark);
  control(b,"protocol","Протокол",r.protocol||"vless");
  control(b,"network","Транспорт",r.network||"tcp");
  control(b,"security","Защита",r.security);
  control(b,"panel_port","Порт панели 3x-ui · Inbound",r.panel_port,null,"number");
  const host=control(b,"domain","Домен или IP",r.domain);
  const port=control(b,"port","Порт для клиента",r.port,null,"number");
  const choices=[...domains,...catalogOf("domain").map(d=>d.settings)].filter(d=>d.enabled&&d.host);
  const select=control(b,"address","Из доступных адресов","",[["","Выбрать"],["reset","Свой адрес ноды"],
    ...choices.map((d,i)=>[i,[d.label,d.host,d.port].filter(Boolean).join(" · ")])]);
  delete select.dataset.field;select.dataset.address="";
  select.onchange=()=>{
    if(!select.value)return;
    const d=choices[select.value];
    host.value=d?.host||"";port.value=d?.port||"";select.value="";
  };
  control(b,"port_hop","Диапазон портов",r.port_hop);
  control(b,"hop_interval","Интервал",r.hop_interval);
  control(b,"url_params","Параметры подключения",r.url_params||{},null,"json");
  const tid=String(r.template_id||/@tpl(\d+)/.exec(remark.value)?.[1]||"");
  const options=catalogOf("inbound").map(x=>[x.name,x.settings.remark||"№ "+x.name]);
  if(tid&&!options.some(o=>o[0]===tid))options.push([tid,"Недоступен · "+tid]);
  const template=control(b,"template_id","Шаблон",tid,[["","По метке @tpl"],...options]);
  const mode=control(b,"client_stream_mode","Источник настроек",r.client_stream_mode||"",
    [["","Автоматически"],["manual","Вручную"],["template","Из шаблона"],["default","По умолчанию с ноды"]]);
  const stream=control(b,"client_stream","Клиентский streamSettings",r.client_stream||{},null,"json");
  stream.oninput=()=>mode.value="manual";
  template.onchange=()=>mode.value="template";
  b.append(action("Скопировать из шаблона",()=>{
    const key=template.value||/@tpl(\d+)/.exec(remark.value)?.[1];
    const record=catalogOf("inbound").find(x=>x.name===key);
    if(!record)return alert("Сначала выберите шаблон.");
    stream.value=JSON.stringify(record.settings.client_stream||{},null,2);
    mode.value="manual";
  }),action("Сбросить к настройкам ноды",()=>{mode.value="default";stream.value="{}";}));
}
function rows(id){return Array.from(byId(id).children,values);}
function updateRoute(){
  const origin=nf.role.value==="origin";
  byId("node-back").hidden=origin;
  byId("node-exits").hidden=!origin;
  byId("exit-picker").hidden=nf.all_exits.checked;
  const route=byId("route-map");
  const poolCount=picked("node-membership").length;
  byId("membership-label").textContent="Пулы · "+poolCount;
  route.replaceChildren();
  const next=origin ? nf.all_exits.checked?"Все Exit":"Exit · "+picked("exit-list").length :
    nf.bek_host.value ? nf.bek_name.value||nf.bek_host.value : "Прямой выход";
  route.append(element("span",nf.label.value||"Нода"),element("b","→"),element("span",next));
  const login=nf.auth_type.value==="login";
  nf.login.parentElement.hidden=nf.password.parentElement.hidden=!login;
  nf.api_token.parentElement.hidden=login;
}
function nodeBody(){
  const profile={};
  for(const key of ["display_name","auto_suffix","scheme","host","client_host","base_path","auth_type","login",
    "ssh_host","ssh_user","agent_profile","front_ip","front_domain","bek_host","bek_name"]) profile[key]=nf[key].value.trim();
  for(const key of ["port","ssh_port","bek_ssh_port"]) profile[key]=nf[key].valueAsNumber||null;
  profile.is_origin=nf.role.value==="origin";
  if(profile.is_origin) Object.assign(profile,{bek_host:"",bek_name:"",bek_ssh_port:null});
  profile.via_exit=nf.via_exit.value==="relay";
  profile.all_exits=nf.all_exits.checked;
  profile.domains=rows("node-domains");
  profile.inbounds=rows("node-inbounds");
  profile.clear_credentials=nf.clear_credentials.checked;
  const key=profile.auth_type==="login"?"password":"api_token";
  if(nf[key].value && !profile.clear_credentials) profile[key]=nf[key].value;
  return {id:editing?.id,revision:editing?.revision,profile,
    label:nf.label.value.trim(),origin:nf.origin.value.trim(),enabled:nf.enabled.checked,
    pool_ids:picked("node-membership"),previous_pools:editing?.pool_ids||[],
    exit_ids:profile.is_origin&&!profile.all_exits?picked("exit-list"):[]};
}
function editNode(node){
  editing=node;
  nodeForm.reset();
  const p={port:2053,scheme:"https",login:"admin",auth_type:"token",ssh_user:"imperia-agent",agent_profile:"default",
    ...node?.profile};
  for(const [k,v] of Object.entries(p)) if(nf[k] && nf[k].type!=="checkbox") nf[k].value=v??"";
  nf.label.value=node?.label||"";
  nf.enabled.checked=!!node?.enabled;
  nf.origin.value=node?.origin||"";
  nf.role.value=p.is_origin?"origin":"exit";
  nf.via_exit.value=p.via_exit===false?"direct":"relay";
  nf.all_exits.checked=p.all_exits??true;
  byId("node-info").textContent=node?"№ "+node.id+"  ·  Версия "+node.revision:"";
  byId("display-names").replaceChildren(...Array.from(new Set([...registry.map(n=>n.profile?.display_name),
    ...flagOptions().map(c=>c[1])].filter(Boolean)),v=>new Option(v,v)));
  byId("credential-status").textContent=node?.has_credentials?"Секрет сохранён. Оставьте поле пустым, чтобы сохранить его для той же панели.":"Секрет не задан.";
  byId("clear-secret").hidden=!node?.has_credentials;
  byId("linked-exits").textContent="Связаны · "+(Object.keys(node?.state?.links||{}).join(", ")||"нет данных");
  byId("back-status").textContent=node?.bek_up_at?"Подключён · "+new Date(node.bek_up_at).toLocaleString("ru-RU"):
    "Сохраните адрес, затем примените привязку.";
  picker("node-membership",knownPools,node?.pool_ids);
  picker("exit-list",registry.filter(n=>!n.profile?.is_origin && n.id!==node?.id),node?.exit_ids);
  for(const id of ["node-inbounds","node-domains"]) byId(id).replaceChildren();
  (p.domains||[]).forEach(domainRow);
  (p.inbounds||[]).forEach(r=>inboundRow(r));
  for (const [id,verbs] of [["back-tools",["egress-back","detach","update-back","stabilize-back"]],
    ["origin-tools",["link-origin","clean-exits","sync-inbounds","set-sub-proxy"]],
    ["ssh-tools",["status","audit-ssh","update-agent","stabilize-net"]],
    ["node-tools",[...p.is_origin?[]:["make-exit","repoint","migrate-sockets"],"make-lifeline","list-ips",
      "set-ingress-ip","set-egress-ip","set-panel-proxy","apply-templates","unhide-inbounds","edge-site",
      "preview-json","flush-cache","restart-xui","ping","fw-status"]]]) {
    byId(id).replaceChildren(...(node?verbs.map(v=>action(verbsRu[v],()=>operation(v,node))):[]));
  }
  byId("node-ops").hidden=!node;
  byId("test-panel").onclick=()=>operation("panel-test",node,true);
  byId("read-inbounds").onclick=()=>operation("panel-test",node,true);
  updateRoute();
  openEditor(nodeForm,node?"Изменить ноду":"Новая нода");
  nodeForm.scrollIntoView({block:"start"});
  snapshot=JSON.stringify(nodeBody());
}
byId("add-domain").onclick=()=>domainRow();
byId("add-inbound").onclick=()=>inboundRow();
byId("exit-filter").oninput=e=>filterRows("exit-list",e.target.value);
byId("membership-filter").oninput=e=>filterRows("node-membership",e.target.value);
nodeForm.oninput=updateRoute;
nodeForm.addEventListener("invalid",e=>{const box=e.target.closest("details");if(box)box.open=true;},true);
handleForm(nodeForm,async()=>{
  await adminRequest("nodes",nodeBody());
  nodeForm.reset();
  await loadNodes();
});
byId("new-node").onclick=()=>editNode();
async function loadNodes(){
  nodeForm.hidden=true;
  nodeForm.reset();
  editing=null;
  snapshot="";
  batch();
  const list=byId("node-list"),create=byId("new-node");
  create.disabled=true;
  list.textContent="Загрузка…";
  try{
    const [nodes,pools,catalog]=await Promise.all(["nodes","pools","nodes/catalog"].map(p=>adminRequest(p)));
    registry=nodes.items;
    knownPools=pools.items;
    catalogItems=catalog.items;
    showCatalog();
    list.textContent=registry.length?"":"Добавьте первую ноду.";
    for(const n of registry){
      const card=element("article"),p=n.profile||{};
      const labels={unknown:"Нет проверки",disabled:"Отключена",isolated:"Проверка изолирована",
        simulated:"Имитатор · JSON получен",ready:"JSON доступен",failed:"JSON недоступен"};
      const state=element("small",n.enabled?labels[n.status]:labels.disabled,n.status==="ready"?"active":"");
      const pools=knownPools.filter(pool=>pool.node_ids.includes(n.id));
      card.append(state,element("h3",n.label),element("small","№ "+n.id+"  ·  "+(p.is_origin?"Origin":"Exit")+
          (p.display_name?"  ·  "+p.display_name:"")),element("small",n.origin+"/json/"));
      if(p.host) card.append(element("small","API · "+p.scheme+"://"+p.host+":"+p.port+"/"+p.base_path+
        "\nКлиент · "+(p.client_host||p.host)+"\nSSH · "+(p.ssh_host||p.host)+":"+(p.ssh_port||22)));
      card.append(element("small",pools.map(x=>x.label).join(" · ")||"Без пулов"));
      if(p.is_origin||p.bek_host) card.append(element("span",p.is_origin?"→ "+(p.all_exits?"Все Exit":n.exit_ids.length+" Exit"):
        "→ "+(p.bek_name||p.bek_host)+(n.bek_up_at?" · подключён":" · сохранён"),"route-chip"));
      if(n.checked_at)card.append(element("small",new Date(n.checked_at).toLocaleString("ru-RU")));
      card.append(element("small","Назначений · "+(n.clients||0)+"     Трафик за 24 ч · "+
        (n.traffic==null?"—":(n.traffic/1e9).toLocaleString("ru-RU",{maximumFractionDigits:3})+" ГБ")));
      const buttons=element("div","","pair");
      const change=async(path,data)=>{
        try{await adminRequest(path,{id:n.id,revision:n.revision,...data});await loadNodes();}
        catch(e){state.textContent=e.message;}
      };
      const check=action("Проверить",()=>change("nodes/check",{}));
      check.disabled=!n.enabled;
      buttons.append(action("Изменить",()=>editNode(n)),check,
        action("Оркестратор",()=>{editNode(n);byId("node-ops").open=true;byId("node-ops").scrollIntoView();}),
        action(n.enabled?"Отключить":"Включить",()=>{if(confirm("Изменить доступность ноды «"+n.label+"»?"))
          change("nodes",{label:n.label,origin:n.origin,enabled:!n.enabled});}));
      card.append(buttons,removeItem("nodes",n,loadNodes));
      list.append(card);
    }
    filterRows("node-list",byId("node-filter").value);
    create.disabled=false;
  }catch(e){list.textContent=e.message;}
}
const verbsRu={
  "remove-device":"Отвязать устройство","preview-json":"Предпросмотр JSON","edge-preflight":"Проверка Edge","dns-push":"Синхронизация DNS",
  "link-origin":"Связать с Exit","clean-exits":"Очистить и пересвязать","make-exit":"Создать Exit · Vision",
  "repoint":"Обновить связи на мостах","make-lifeline":"Создать Lifeline","migrate-sockets":"Перейти на сокеты",
  "status":"Статус агента","ping":"Проверить SSH","fw-status":"Файрвол","audit-ssh":"Аудит SSH",
  "sync-inbounds":"Настроить xHTTP моста","set-sub-proxy":"Прокси подписки","set-panel-proxy":"Панель через 443",
  "apply-templates":"Применить шаблоны","unhide-inbounds":"Показать скрытые входы",
  "list-ips":"Список IP","set-ingress-ip":"Входящий IP","set-egress-ip":"Исходящий IP",
  "egress-back":"Привязать бек","detach":"Отвязать бек","stabilize-back":"Сеть бека","update-back":"Агент бека",
  "stabilize-net":"Сеть ноды","update-agent":"Обновить агент","restart-xui":"Перезапустить x-ui",
  "panel-test":"Проверка 3x-ui","flush-cache":"Сбросить кэш ноды","edge-site":"Edge-домен",
  "health":"Доступность панелей","harden-ssh":"Аудит и защита SSH","stabilize-all":"Стабилизировать сеть",
  "update-backs":"Обновить агенты беков","panel-all":"Прокси панелей","realip-sync":"Синхронизация Real IP",
  "flush-all":"Сбросить кэш","resync":"Синхронизация устройств","rebalance":"Перебалансировка",
  "restart-waves":"Рестарт группами","issue-cert":"Выпустить сертификат","publish-all":"Опубликовать сборки"
};
const dialog=byId("op-dialog"), steps=byId("op-steps"), apply=byId("op-apply"), preview=byId("op-preview");
byId("op-close").onclick=()=>dialog.close();
const outcomeText={simulated:"Имитатор",applied:"Выполнено",planned:"План",isolated:"Подключение не настроено",
  failed:"Ошибка",running:"Выполняется",interrupted:"Прервано"};
function operation(verb,n,test=false) {
  const box=byId("op-options");
  const read=["edge-preflight","preview-json","panel-test","status","list-ips","fw-status","ping","audit-ssh","health"].includes(verb);
  steps.textContent="";
  box.replaceChildren();
  byId("op-title").textContent=verbsRu[verb];
  byId("op-target").textContent=test?"Параметры формы":n?n.label+" · № "+n.id:"Парк серверов";
  dialog.showModal();
  apply.hidden=read;
  preview.hidden=false;
  preview.textContent=read?"Проверить":"Показать план";
  let changed=false;
  try { changed=n&&!test&&!byId("view-nodes").classList.contains("hidden")&&!nodeForm.hidden&&JSON.stringify(nodeBody())!==snapshot; }
  catch { changed=true; }
  if(changed){
    apply.hidden=preview.hidden=true;
    steps.textContent="Сначала сохраните изменения в карточке.";
    return;
  }
  if(verb==="clean-exits"){
    control(box,"relink","Связать активные заново",true,null,"checkbox");
    control(box,"force_all","Пересоздать все связи",false,null,"checkbox");
    control(box,"exit_id","Или номер одного Exit",null,null,"number");
  }
  if(["stabilize-back","update-back"].includes(verb))
    control(box,"via_exit_id","Через какую Exit-ноду",n.id,null,"number");
  if(verb.startsWith("stabilize"))control(box,"accept_ra_off","Отключить приём RA",false,null,"checkbox");
  if(verb==="stabilize-all")control(box,"include_beks","Включая беки",true,null,"checkbox");
  if(["set-ingress-ip","set-egress-ip"].includes(verb)){
    const input=control(box,"ip","IPv4");
    const choices=element("datalist");
    choices.id="ip-options";
    input.setAttribute("list",choices.id);
    box.append(choices);
    adminRequest("nodes/operation",{id:n.id,revision:n.revision,action:"list-ips",dry_run:true}).then(data=>{
      const ips=verb==="set-ingress-ip"?data.result.free:data.result.ips;
      for(const value of ips||[])choices.append(new Option(value,value));
    }).catch(()=>{input.placeholder="Введите IPv4";});
  }
  if(verb==="sync-inbounds")control(box,"template","Шаблон",catalogOf("inbound").find(c=>c.settings.enabled!==false&&["xhttp","splithttp"].includes(c.settings.streamSettings?.network)&&c.settings.streamSettings?.xhttpSettings)?.name,catalogOf("inbound").filter(c=>c.settings.enabled!==false&&["xhttp","splithttp"].includes(c.settings.streamSettings?.network)&&c.settings.streamSettings?.xhttpSettings).map(c=>[c.name,c.settings.remark||c.name]));
  if(verb==="sync-inbounds"&&!box.querySelector("select").value){
    steps.textContent="Добавьте включённый шаблон с network xhttp и xhttpSettings.";
    preview.hidden=apply.hidden=true;return;
  }
  if(["set-panel-proxy","set-sub-proxy","panel-all","edge-site"].includes(verb))
    control(box,"remove","Снять настройку",false,null,"checkbox");
  if(["edge-site","issue-cert","edge-preflight","dns-push"].includes(verb))control(box,"domain","Домен");
  if(verb==="edge-site")control(box,"purpose","Назначение","sub",["sub","site","tg_app"]);
  if(["resync","rebalance","remove-device"].includes(verb)){
    control(box,"subscription_id",verb==="remove-device"?"Подписка":"Подписка · все, если пусто",null,null,"number");
    control(box,"device_num","Номер устройства",null,null,"number");
  }
  const execute=async dry=>{
    if(!dry&&!confirm(verbsRu[verb]+" · "+(n?n.label:"парк серверов")+"?"))return;
    apply.disabled=preview.disabled=byId("op-close").disabled=true;
    dialog.oncancel=e=>e.preventDefault();
    steps.textContent="Выполняется…";
    try{
      const payload={id:n?.id,revision:n?.revision,action:verb==="detach"?"egress-back":verb,
        remove:verb==="detach",dry_run:dry,...values(box)};
      const data=test?await adminRequest("nodes/test-panel",nodeBody()):await adminRequest("nodes/operation",payload);
      const result=data.result;
      steps.replaceChildren(element("strong",outcomeText[data.outcome]||data.outcome));
      if(result.error) steps.append(element("p",result.error==="isolated"?"Нужна серверная привязка.":result.error));
      if(result.tunnel)steps.append(element("p","IPIP · "+result.tunnel.exit+" ↔ "+result.tunnel.back));
      if(result.msg) steps.append(element("p",result.msg));
      if(result.steps?.length) for(const [i,s] of result.steps.entries())
        steps.append(element("div",(i+1)+" · "+s.verb+(s.server_id?"  № "+s.server_id:"")+(s.ok===false?"  ×":"")));
      if(result.inbounds?.length) {
        steps.append(action("Добавить новые в карточку",()=>{
          const used=rows("node-inbounds").map(r=>r.id);
          result.inbounds.filter(r=>!used.includes(r.id)).forEach(r=>inboundRow({...r,panel_port:r.port,port:null}));
          dialog.close();
        }));
      }
      const info=element("details");
      info.append(element("summary","Подробности"),element("pre",JSON.stringify(result,null,2)));
      info.open=!result.steps?.length;
      steps.append(info);
      if(!dry && n && !byId("view-nodes").classList.contains("hidden")){
        apply.hidden=preview.hidden=true;
        const updated=await adminRequest("nodes");
        registry=updated.items;
        const active=registry.find(item=>item.id===n.id);
        if(active)editNode(active);
      }
    }catch(e){steps.textContent=e.message;}
    finally{apply.disabled=preview.disabled=byId("op-close").disabled=false;dialog.oncancel=null;}
  };
  preview.onclick=()=>execute(true);
  apply.onclick=()=>execute(false);
  if(read)execute(true);
}
for(const v of ["health","update-backs","stabilize-all","harden-ssh","restart-waves","panel-all","realip-sync","issue-cert",
                "flush-all","resync","rebalance","remove-device","edge-preflight","dns-push","publish-all"])
  byId("fleet-tools").append(action(verbsRu[v],()=>operation(v)));
const logBox=byId("fleet-log");
byId("fleet-tools").append(action("Ключ бека",async()=>{
  try{logBox.textContent=(await adminRequest("nodes/egress-key")).authorized;}
  catch(e){logBox.textContent=e.message;}
}),action("Журнал операций",async()=>{
  try{
    const data=await adminRequest("nodes/operations");
    logBox.replaceChildren(...data.items.map(r=>element("div",new Date(r.started_at).toLocaleString("ru-RU")+
      " · "+(r.node_id?"№ "+r.node_id:"Парк")+" · "+verbsRu[r.verb]+" · "+outcomeText[r.outcome])));
    if(!data.items.length)logBox.textContent="Операций пока нет.";
  }catch(e){logBox.textContent=e.message;}
}));

const catForm=byId("catalog-form"),cf=catForm.elements;
let catRevision=null;
const examples={inbound:{protocol:"vless",port:8443,remark:"NL",settings:{clients:[]}},cdn:{node_stream:{xhttpSettings:{}},client_stream:{}},
  front:{origin_id:1,method:"GET",role_sub:false,role_bypass:true,enabled:true,sort_order:0,params:{}},
  master:{enabled:true},edge:{node_ids:[],purpose:"sub",tariff_ids:[]},fingerprint:{rules:[]},routing:{rules:[]},flag:{sort_order:0,enabled:true}};
cf.kind.onchange=()=>{
  const example={...examples[cf.kind.value]};
  if(cf.kind.value==="edge")example.node_ids=registry.filter(n=>n.enabled).map(n=>n.id);
  cf.settings.value=JSON.stringify(example,null,2);
};
catForm.onreset=()=>{catRevision=null;cf.name.readOnly=cf.kind.disabled=false;setTimeout(cf.kind.onchange,0);};
cf.kind.onchange();
function showCatalog(){
  byId("catalog-list").replaceChildren(...catalogItems.filter(x=>["routing","master","edge"].includes(x.kind)).map(entry=>{
    const row=element("div","","fleet-bar");
    row.append(element("span",entry.kind+" · "+entry.name),action("Изменить",()=>{
      cf.name.value=entry.name;
      cf.kind.value=entry.kind;
      cf.name.readOnly=cf.kind.disabled=true;
      catRevision=entry.revision;
      cf.settings.value=JSON.stringify(entry.settings,null,2);
      cf.settings.focus();
    }),action("Удалить",async()=>{
      if(!confirm("Удалить "+entry.name+"?"))return;
      try{await adminRequest("nodes/catalog",{...entry,remove:true});catForm.reset();await loadNodes();}
      catch(e){catForm.querySelector("output").textContent=e.message;}
    }));
    return row;
  }));
}
handleForm(catForm,async()=>{
  await adminRequest("nodes/catalog",{kind:cf.kind.value,name:cf.name.value.trim(),revision:catRevision,
    settings:JSON.parse(cf.settings.value)});
  catForm.reset();
  await loadNodes();
});
function poolConfig(settings={}){
  const box=byId("pool-config");
  box.replaceChildren();
  poolForm.elements.description.value=settings.description||"";
  poolForm.elements.pool_kind.value=settings.pool_kind||"server";
  control(box,"lifeline_enabled","Lifeline после истечения срока · только ранее привязанные устройства, отдельный вход WS",settings.lifeline_enabled??false,null,"checkbox");
  const modes=["","leastPing","leastLoad","random","roundRobin"];
  control(box,"balancer_strategy","Балансировщик",settings.balancer_strategy,modes);
  for(const [key,text] of Object.entries({routing_ref:"Маршрут",observatory_interval:"Интервал проверки",
    observatory_interval_happ:"Интервал клиента Happ",observatory_timeout:"Таймаут",
    policy_uplink_only:"Uplink only",policy_downlink_only:"Downlink only",sort_order:"Порядок",
    inbound_protocol:"Протокол входа",split_primary:"Главный транспорт TCP / UDP"}))
    control(box,key,text,settings[key]??(key==="sort_order"?0:""),key==="inbound_protocol"?["","mixed","socks","http"]:null,key.startsWith("policy_")||key==="sort_order"?"number":"text");
  control(box,"container_json","Контейнер JSON",settings.container_json||{},null,"json");
  byId("pool-connections").replaceChildren();
  (settings.connections||[]).forEach(r=>connectionRow(r));
  byId("unselected").checked=false;
  poolMode();
}
function connectionRow(r={}){
  const box=group("pool-connections");
  const types=["","vless-ws","vless-grpc","vless-xhttp","vless-httpupgrade","vless-reality","vless-tcp","hysteria"];
  control(box,"server_id","Сервер",r.server_id||picked("members-list")[0]||poolMembers[0]?.id,
    poolMembers.map(x=>[x.id,x.label]));
  control(box,"display_name","Название",r.display_name);
  control(box,"conn_type","Транспорт / UDP",r.conn_type,types);
  control(box,"conn_type2","Второй / TCP",r.conn_type2,types);
  control(box,"sort_order","Порядок",r.sort_order??0,null,"number");
  control(box,"enabled","Включено",r.enabled??true,null,"checkbox");
}
function readPool(){
  const connectionRows=rows("pool-connections").map(c=>({...c,server_id:Number(c.server_id)}));
  if(connectionRows.some(c=>!picked("members-list").includes(c.server_id)))throw new Error("Добавьте сервер подключения в пул.");
  return {...values(byId("pool-config")),description:poolForm.elements.description.value,
    lifeline_enabled:poolForm.elements.pool_kind.value==="lifeline"&&byId("pool-config").querySelector("[data-field=lifeline_enabled]").checked,
    pool_kind:poolForm.elements.pool_kind.value,connections:connectionRows};
}
byId("add-connection").onclick=()=>{connectionRow();poolMode();};
byId("member-filter").oninput=byId("unselected").onchange=()=>{
  filterRows("members-list",byId("member-filter").value);
  if(byId("unselected").checked)for(const item of byId("members-list").children)
    if(item.querySelector("input").checked)item.hidden=true;
};

const channelForm=byId("channel"),enroll=byId("enroll"), channelStatus=channelForm.querySelector("output");
let selectedChannel;
async function channels(){
  const list=byId("channel-list");
  enroll.elements.card.replaceChildren(new Option("Новая нода",""),...registry.map(n=>new Option(n.label,n.id)));
  try{
    const page=await adminRequest("nodes/channels");
    enroll.elements.channel.replaceChildren(new Option("Без канала",""),...page.items.map(c=>new Option(c.label,c.name)));
    list.replaceChildren(...page.items.map(c=>{
      const row=element("div","","fleet-bar");
      const country=flagOptions().find(x=>x[0]===c.flag);
      row.append(element("span",c.label+(country?" · "+country[1]:"")+(c.enroll_ssh?" · SSH":"")+(c.protected?" · Пароль":"")+(c.published?" · Опубликован":"")));
      row.append(action("Изменить",()=>{
        selectedChannel=c;
        const f=channelForm.elements;
        f.flag.value=c.flag||"";
        f.label.value=c.label;
        f.base_url.value=c.base_url;
        f.enroll_ssh.checked=c.enroll_ssh;
        f.label.focus();
      }));
      for(const [command,title] of [["publish","Выпустить"],["rotate","Заменить токен"],
          ["password","Задать пароль"],["clear-password","Снять пароль"],["delete","Удалить"]]){
        row.append(action(title,async()=>{
          if(!confirm(title+" · "+c.label+"?"))return;
          const body={action:command,name:c.name,revision:c.revision};
          if(command.includes("password")){
            if(command==="password"){
              const input=element("input");
              input.type="password";input.autocomplete="new-password";input.placeholder="Новый пароль";
              const code=element("input");code.placeholder="Подтверждение";code.autocomplete="off";
              row.append(input,code,action("Подтвердить",()=>sendChannel({...body,password:input.value,confirmation:code.value})));
              input.focus();
              return;
            }
            body.confirmation=prompt("Код подтверждения");
          }
          await sendChannel(body);
        }));
      }
      return row;
    }));
  }catch(e){list.textContent=e.message;}
}
async function sendChannel(body){
  try{
    const result=await adminRequest("nodes/channels",body);
    channelForm.reset();
    await channels();
    channelStatus.textContent=result.token?"Скопируйте токен сейчас · "+result.token:"Готово";
    return channelStatus.textContent;
  }catch(e){channelStatus.textContent=e.message;return e.message;}
}
channelForm.onreset=()=>{selectedChannel=null;channelStatus.textContent="";};
handleForm(channelForm,fields=>sendChannel({action:selectedChannel?"save":"create",name:selectedChannel?.name,
  revision:selectedChannel?.revision,flag:fields.flag.value,label:fields.label.value,base_url:fields.base_url.value,enroll_ssh:fields.enroll_ssh.checked}));
handleForm(enroll,async fields=>{
  const n=registry.find(item=>item.id===Number(fields.card.value));
  if(n&&!confirm("Изменить параметры ноды "+n.label+"?"))return;
  const data=await adminRequest("nodes/enroll",{kind:fields.kind.value,card_id:n?.id,revision:n?.revision,
    origin:fields.origin.value.trim(),flag:fields.flag.value,channel:fields.channel.value,payload:JSON.parse(fields.payload.value)});
  enroll.reset();
  await loadTokens();
  return "Сохранено · № "+data.id;
});
