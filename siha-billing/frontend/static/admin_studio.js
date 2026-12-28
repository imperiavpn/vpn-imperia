"use strict";

function catalogOf(kind){
  return catalogItems.filter(x=>x.kind===kind).sort((a,b)=>
    (a.settings.sort_order||0)-(b.settings.sort_order||0)||a.name.localeCompare(b.name));
}
async function studioData(){
  const [nodes,catalog]=await Promise.all([adminRequest("nodes"),adminRequest("nodes/catalog")]);
  registry=nodes.items;
  catalogItems=catalog.items;
}
function flagOptions(){
  return catalogOf("flag").filter(c=>c.settings.enabled!==false).map(c=>[c.name,c.settings.label||c.name]);
}
function selectedNodes(){
  const ids=picked("members-list");
  byId("selected-nodes").replaceChildren(element("small","Выбрано · "+ids.length),...ids.map(id=>
    action(poolMembers.find(n=>n.id===id).label+" ×",()=>{
      byId("members-list").querySelector('input[value="'+id+'"]').checked=false;
      selectedNodes();
    })));
  byId("member-filter").oninput();
}
byId("members-list").onchange=selectedNodes;
function poolMode(){
  const kind=poolForm.elements.pool_kind.value;
  byId("pool-config").querySelector("[data-field=inbound_protocol]").parentElement.hidden=kind==="server";
  byId("pool-config").querySelector("[data-field=balancer_strategy]").parentElement.hidden=kind!=="server";
  byId("pool-config").querySelector("[data-field=lifeline_enabled]").parentElement.hidden=kind!=="lifeline";
  for(const field of byId("pool-connections").querySelectorAll("[data-field=conn_type]")){
    for(const option of field.options)option.disabled=kind==="lifeline"&&option.value!=="vless-ws";
    if(kind==="lifeline")field.value="vless-ws";
  }
  byId("conn-details").hidden=kind==="server";
  byId("conn-details").open=kind!=="server";
  for(const key of ["conn_type2","split_primary"])
    for(const input of poolForm.querySelectorAll("[data-field="+key+"]")) input.parentElement.hidden=kind!=="split";
}
poolForm.elements.pool_kind.onchange=poolMode;
function listEditor(kind,refresh){
  const form=byId(kind+"-form"),f=form.elements;
  let active;
  form.onreset=()=>{active=null;};
  handleForm(form,async()=>{
    const settings={label:f.label.value.trim(),enabled:f.enabled.checked};
    if(kind==="flag")settings.sort_order=f.sort.valueAsNumber;
    else Object.assign(settings,{host:f.host.value.trim(),port:f.port.valueAsNumber||null});
    const name=active?.name||crypto.randomUUID();
    await adminRequest("nodes/catalog",{name,kind,settings,revision:active?.revision});
    form.reset();
    await refresh();
    return "Сохранено";
  });
  return ()=>{
    form.reset();
    const list=byId(kind+"-list");
    list.replaceChildren(...catalogOf(kind).map(entry=>{
      const s=entry.settings,row=element("div","","fleet-bar");
      row.append(element("span",[s.label||entry.name,s.host,s.port,s.enabled===false?"Выключен":""].filter(Boolean).join(" · ")),
        action("Изменить",()=>{
          active=entry;
          f.label.value=s.label||entry.name;
          f.enabled.checked=s.enabled!==false;
          if(kind==="flag")f.sort.value=s.sort_order||0;
          else {f.host.value=s.host;f.port.value=s.port||"";}
          f.label.focus();
        }),action("Удалить",async()=>{
          if(!confirm("Удалить "+(s.label||entry.name)+"?"))return;
          try{await adminRequest("nodes/catalog",{...entry,remove:true});await refresh();}
          catch(e){row.append(element("output",e.message));}
        }));
      return row;
    }));
  };
}
const showFlags=listEditor("flag",loadTokens),showDomains=listEditor("domain",loadInputs);
const countryPicker=byId("country-picker");
const countryNames=new Intl.DisplayNames(["ru"],{type:"region",fallback:"none"});
const regions="AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS BT BV BW BY BZ CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO FR GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU ID IE IL IM IN IO IQ IR IS IT JE JM JO JP KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO MP MQ MR MS MT MU MV MW MX MY MZ NA NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO TR TT TV TW TZ UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW".split(" ");
countryPicker.add(new Option("Свой вариант",""));
for(const code of regions.sort((a,b)=>(countryNames.of(a)||a).localeCompare(countryNames.of(b)||b,"ru"))){
  const emoji=Array.from(code,c=>String.fromCodePoint(c.charCodeAt(0)+127397)).join("");
  const label=emoji+" "+(countryNames.of(code)||code);
  countryPicker.add(new Option(label,code));
}
countryPicker.onchange=()=>{if(countryPicker.value)byId("flag-form").elements.label.value=countryPicker.selectedOptions[0].text;};
async function loadTokens(){
  try{
    await studioData();
    showFlags();
    channelForm.reset();
    for(const form of [channelForm,enroll]){
      form.elements.flag.replaceChildren(new Option(form===enroll?"Из канала или отчёта":"Без флага",""),
        ...flagOptions().map(([id,title])=>new Option(title,id)));
    }
    await channels();
    await refreshTickets();
  }catch(e){channelStatus.textContent=e.message;}
}
byId("publish-channels").onclick=()=>operation("publish-all");

function fingerprintRow(target,r={}){
  const box=group(target);
  const os=control(box,"os","Система",r.os||"*",["*","android","ios","windows","linux","macos"]);
  const app=control(box,"app","Приложение",r.app||"*",["*","happ","incy","v2raytun","v2rayng","v2rayn","nekobox","streisand","hiddify","sing-box"]);
  for(const [input,value] of [[os,r.os],[app,r.app]])if(!input.value&&value)input.add(new Option(value,value,true,true));
  const weights=element("div","","weights");
  function weight(name="",count=1){
    const row=element("div","","tier");
    const id=control(row,"fp","Fingerprint",name);
    id.placeholder="chrome";id.required=true;
    const value=control(row,"weight","Вес",count,null,"number");
    value.min="1";value.max="10000";value.required=true;
    row.append(action("×",()=>row.remove()));
    weights.append(row);
  }
  for(const [name,count] of r.fp||[["chrome",1]])weight(name,count);
  box.append(weights,action("+ Fingerprint",()=>weight()));
}
function readRules(id){
  return [...byId(id).children].map(box=>{
    const fp=[...box.querySelectorAll(".weights .tier")].map(row=>{const data=values(row);return [data.fp,data.weight];});
    if(!fp.length)throw Error("Укажите fingerprint и вес.");
    const {os,app}=values(box);
    return {os,app,fp};
  });
}
byId("rule-add").onclick=()=>fingerprintRow("template-rules");
byId("fallback-add").onclick=()=>fingerprintRow("fallback-rules");
const templateForm=byId("template-form"),templateStatus=byId("template-status");
function editTemplate(item,clone=false){
  const f=templateForm.elements;
  const {remark,enabled,sort_order,client_stream,fp_rules,...spec}=item?.settings||
    {protocol:"vless",port:8443,settings:{clients:[]},streamSettings:{network:"tcp"}};
  f.title.value=(remark||"")+(clone?" · копия":"");
  f.enabled.checked=enabled!==false;
  f.sort.value=sort_order||0;
  f.spec.value=JSON.stringify(spec,null,2);
  f.stream.value=client_stream?JSON.stringify(client_stream,null,2):"";
  byId("template-rules").replaceChildren();
  (fp_rules||[]).forEach(rule=>fingerprintRow("template-rules",rule));
  const previous=clone?null:item;
  openEditor(templateForm,previous?"Шаблон · @tpl"+item.name:"Новый шаблон");
  handleForm(templateForm,async()=>{
    const raw=JSON.parse(f.spec.value);
    if(!raw?.protocol||!Number.isInteger(raw.port))throw Error("Укажите protocol и port в JSON.");
    const settings={...raw,remark:f.title.value.trim(),sort_order:f.sort.valueAsNumber,enabled:f.enabled.checked,
      fp_rules:readRules("template-rules"),client_stream:JSON.parse(f.stream.value||"{}")};
    const name=previous?.name||String(Date.now());
    await adminRequest("nodes/catalog",{kind:"inbound",name,settings,revision:previous?.revision});
    await loadTemplates();
  });
}
byId("new-template").onclick=()=>editTemplate();
async function loadTemplates(){
  templateForm.hidden=true;
  templateStatus.textContent="";
  try{
    await studioData();
    const list=byId("template-list");
    const templates=catalogOf("inbound");
    list.textContent=templates.length?"":"Создайте первый шаблон для 3x-ui.";
    for(const entry of templates){
      const s=entry.settings,card=element("article"),buttons=element("div","","pair");
      const save=async remove=>{
        if(remove&&!confirm("Удалить шаблон? Уже созданные входы останутся в 3x-ui."))return;
        try{
          await adminRequest("nodes/catalog",{...entry,remove,settings:{...s,enabled:s.enabled===false}});
          await loadTemplates();
        }catch(e){card.append(element("output",e.message));}
      };
      card.append(element("small",s.enabled===false?"Отключён":"Включён",s.enabled===false?"":"active"),
        element("h3",s.remark||s.protocol),element("small",[s.protocol,s.streamSettings?.network,s.port,"@tpl"+entry.name].filter(Boolean).join(" · ")),
        element("small","Правил · "+(s.fp_rules?.length||0)+"     Порядок · "+(s.sort_order||0)));
      buttons.append(action("Изменить",()=>editTemplate(entry)),action("Копия",()=>editTemplate(entry,true)),
        action(s.enabled===false?"Включить":"Отключить",()=>save(false)),action("Удалить",()=>save(true)));
      card.append(buttons);list.append(card);
    }
    const fallback=catalogOf("fingerprint").find(c=>c.name==="default");
    byId("fallback-rules").replaceChildren();
    for(const r of fallback?.settings.rules||[])fingerprintRow("fallback-rules",r);
    handleForm(byId("fallback-form"),async()=>{
      await adminRequest("nodes/catalog",{kind:"fingerprint",name:"default",revision:fallback?.revision,
        settings:{rules:readRules("fallback-rules")}});
      await loadTemplates();return "Сохранено";
    });
    byId("template-node").replaceChildren(...registry.map(n=>new Option(n.label,n.id)));
    byId("template-apply").disabled=!registry.length||!templates.some(t=>t.settings.enabled!==false);
  }catch(e){templateStatus.textContent=e.message;}
}
byId("template-apply").onclick=()=>operation("apply-templates",registry.find(n=>n.id===Number(byId("template-node").value)));

const inputForm=byId("input-form"),inputInfo=byId("inputs-info");
function editInputs(node,entries){
  byId("input-rows").replaceChildren();
  const add=r=>inboundRow(r,"input-rows",node.profile?.domains||[]);
  entries.forEach(add);
  byId("input-add").onclick=()=>add({});
  openEditor(inputForm,node.label+" · Inbounds");
  inputForm.scrollIntoView({block:"start"});
  handleForm(inputForm,async()=>{
    const {id,label,enabled,origin,revision,exit_ids}=node;
    await adminRequest("nodes",{id,label,enabled,origin,revision,exit_ids,profile:{...node.profile,inbounds:rows("input-rows")}});
    await loadInputs();
    inputInfo.textContent="Настройки для подписок сохранены. Состав панели не изменён.";
  });
}
function renderInputList(){
  const list=byId("input-list");
  list.replaceChildren();
  for(const node of registry){
    const group=element("details","","fleet-panel"),entries=node.pending||node.profile?.inbounds||[];
    group.append(element("summary",node.label+" · "+(node.profile?.host||node.origin)+" · "+entries.length));
    const controls=element("div","","fleet-bar");
    controls.append(action("Изменить входы",()=>editInputs(node,entries)),
      action("Загрузить из 3x-ui",()=>inspectAll([node])),action("Показать JSON",()=>operation("preview-json",node)));
    group.append(controls);
    if(node.inspectStatus)group.append(element("small",node.inspectStatus));
    for(const r of entries){
      const card=element("article","","subrow");
      card.append(element("strong",r.remark||"Inbound № "+r.id),
        element("small",[r.protocol,r.network,r.security,r.enabled===false?"Выключен":"",r.domain||node.profile?.client_host||node.profile?.host,
          r.port||r.panel_port,r.client_stream_mode||"auto"].filter(Boolean).join(" · ")));
      group.append(card);
    }
    if(!entries.length)group.append(element("small","Загрузите входы из панели или добавьте вручную."));
    list.append(group);
  }
  byId("inputs-filter").oninput();
}
async function inspectAll(nodes){
  const button=byId("inputs-refresh");
  if(button.disabled)return;
  button.disabled=true;
  let missed=0;
  try{
    const fetched=new Map();
    if(nodes.length>1){
      inputInfo.textContent="Читаем входы с "+nodes.length+" нод…";
      const {result}=await adminRequest("nodes/operation",{action:"inbounds",dry_run:true});
      const collect=r=>{if(r.id)fetched.set(r.id,r);else r.results?.forEach(collect);};
      collect(result);
    }
    for(const [index,n] of nodes.entries()){
      inputInfo.textContent="Читаем "+(index+1)+" / "+nodes.length+" · "+n.label;
      try{
        const data=nodes.length>1?{result:fetched.get(n.id)||{}}:await adminRequest("nodes/operation",{action:"panel-test",id:n.id,revision:n.revision,dry_run:true});
        if(data.result.revision&&data.result.revision!==n.revision)throw Error("Карточка изменилась. Откройте Inbounds заново.");
        if(!data.result.ok||!Array.isArray(data.result.inbounds))throw Error("Панель недоступна");
        const rows=n.profile?.inbounds||[];
        const next=data.result.inbounds.map(r=>{
          const old=rows.find(item=>item.id===r.id);
          return {...old,id:r.id,protocol:r.protocol,network:r.network,security:r.security,remark:r.remark,
            enabled:r.enable!==false&&(old?.enabled??true),panel_port:r.port};
        });
        n.pending=next.concat(rows.filter(r=>!next.some(x=>x.id===r.id)));
        n.inspectStatus="В панели · "+next.length+"   Сохраните изменения в редакторе входов.";
      }catch(e){n.inspectStatus=e.message;missed++;}
    }
    renderInputList();
    inputInfo.textContent="Прочитано · "+(nodes.length-missed)+"   Недоступно · "+missed;
    if(nodes.length===1)byId("input-list").children[registry.indexOf(nodes[0])]?.setAttribute("open","");
  }catch(e){inputInfo.textContent=e.message;}finally{button.disabled=false;}
}
byId("inputs-filter").oninput=()=>filterRows("input-list",byId("inputs-filter").value);
byId("inputs-refresh").onclick=()=>inspectAll(registry.filter(n=>n.enabled));
byId("inputs-expand").onclick=e=>{
  const groups=[...byId("input-list").children].filter(g=>!g.hidden);
  const expanded=groups.some(g=>!g.open);
  groups.forEach(g=>g.open=expanded);
  e.target.textContent=expanded?"Свернуть все":"Развернуть все";
};
async function loadInputs(){
  inputForm.hidden=true;
  inputInfo.textContent="";
  try{await studioData();showDomains();renderInputList();}
  catch(e){inputInfo.textContent=e.message;}
}

const copyForm=byId("copy-form"),copyFields=byId("copy-fields"),copyNote=byId("copy-note");
let published,draft,sectionKey="hero";
const copyTitles={hero:"Главная",features:"Преимущества",pricing:"Тарифы",steps:"Инструкции",faq:"FAQ",
  terms:"Соглашение",privacy:"Конфиденциальность",bot:"Telegram-бот"};
const copyLabels={title_line1:"Заголовок · первая строка",title_line2:"Вторая строка",subtitle:"Описание",
  buy_button:"Кнопка выбора тарифа",login_button:"Кнопка входа",guide_button:"Ссылка на инструкцию",
  title:"Заголовок",text:"Описание",question:"Вопрос",answer:"Ответ",
  welcome:"Приветствие",menu_button:"Главное меню",pay_button:"Кнопка оплаты · {amount} — сумма",
  cabinet_button:"Кабинет",renew_button:"Продление",active:"Активная подписка · {date} — дата",
  expired:"Подписка истекла",reminder:"Напоминание · {date} — дата",paid:"Платёж получен",
  support:"Поддержка · приветствие",attachment:"Поддержка · формат обращения",unavailable:"Поддержка · ошибка"};
const changedCopy=()=>Object.keys(draft).filter(k=>JSON.stringify(draft[k])!==JSON.stringify(published.sections[k]));
function copyPreview(){
  const box=byId("copy-preview"),section=draft[sectionKey];
  box.replaceChildren();
  for(const [k,v] of Object.entries(section)){
    if(k==="items"){
      for(const row of v)box.append(element("strong",row.question||row.title),element("p",row.answer||row.text));
    }else{
      if(sectionKey==="bot")box.append(element("small",copyLabels[k]||k));
      box.append(element(k.endsWith("_button")?"span":k.startsWith("title")?"h3":"p",
        v.replaceAll("{amount}","350").replaceAll("{date}","31 декабря"),k.endsWith("_button")?"route-chip":""));
    }
  }
  const changed=changedCopy();
  copyNote.textContent=changed.length?"Будут опубликованы · "+changed.map(k=>copyTitles[k]).join(", "):"Изменений нет";
  copyForm.querySelector("button[type=submit]").disabled=!changed.length;
}
function editCopy(key){
  sectionKey=key;
  const section=draft[key];
  copyForm.hidden=false;
  copyForm.querySelector("output").textContent="";
  byId("copy-title").textContent=copyTitles[key];
  byId("copy-tabs").replaceChildren(...Object.keys(draft).map(k=>{
    const button=action(copyTitles[k],()=>editCopy(k));
    button.setAttribute("aria-pressed",String(k===key));return button;
  }));
  function field(row,k,box){
    const label=element("label",copyLabels[k]||k);
    const input=element(["title","title_line1","title_line2"].includes(k)||k.endsWith("_button")?"input":"textarea");
    if(input.tagName==="TEXTAREA")input.rows=3;
    input.maxLength=k.endsWith("_button")?48:k.startsWith("title")?160:3500;
    input.required=true;input.value=row[k];input.dataset.copy=k;
    input.oninput=()=>{row[k]=input.value;copyPreview();};
    label.append(input);box.append(label);
  }
  copyFields.replaceChildren();
  for(const k in section)if(k!=="items")field(section,k,copyFields);
  if(section.items){
    const items=section.items;
    items.forEach((row,i)=>{
      const box=element("div","","subrow"),controls=element("div","","fleet-bar");
      controls.append(element("small",String(i+1)));
      for(const [title,offset] of [["↑",-1],["↓",1]]){
        const move=action(title,()=>{
          items.splice(i+offset,0,...items.splice(i,1));editCopy(key);
          copyFields.querySelectorAll(".subrow")[i+offset].querySelector("input,textarea").focus();
        });
        move.disabled=!items[i+offset];controls.append(move);
      }
      const del=action("Удалить",()=>{items.splice(i,1);editCopy(key);});
      del.disabled=items.length===1;controls.append(del);box.append(controls);
      for(const k in row)field(row,k,box);
      copyFields.append(box);
    });
    const add=action(key==="faq"?"+ Вопрос":"+ Блок",()=>{
      items.push(key==="faq"?{question:"",answer:""}:{title:"",text:""});
      editCopy(key);
      [...copyFields.querySelectorAll(".subrow")].at(-1).querySelector("input,textarea").focus();
    });
    add.disabled=items.length>=60;copyFields.append(add);
  }
  copyPreview();
}
handleForm(copyForm,async()=>{
  for(const [key,section] of Object.entries(draft)){
    if(Object.values(section).some(v=>typeof v==="string"?!v.trim():v.some(r=>Object.values(r).some(x=>!x.trim())))){
      editCopy(key);throw Error("Заполните пустые поля.");
    }
  }
  published=await adminRequest("content",{revision:published.revision,sections:draft});
  draft=structuredClone(published.sections);editCopy(sectionKey);return "Изменения опубликованы";
});
byId("copy-undo").onclick=()=>{draft[sectionKey]=structuredClone(published.sections[sectionKey]);editCopy(sectionKey);};
byId("copy-default").onclick=()=>{draft[sectionKey]=structuredClone(published.defaults[sectionKey]);editCopy(sectionKey);};
byId("copy-reload").onclick=()=>{
  if(!draft||!changedCopy().length||confirm("Отменить все неопубликованные изменения?"))loadCopy(true);
};
async function loadCopy(force=false){
  if(!force&&draft&&changedCopy().length)return;
  const status=byId("copy-status");
  status.textContent="";
  try{
    published=await adminRequest("content");
    draft=structuredClone(published.sections);
    editCopy(sectionKey);
  }catch(e){status.textContent=e.message;}
}
window.addEventListener("beforeunload",e=>{
  if(draft&&changedCopy().length){e.preventDefault();e.returnValue=true;}
});

const installer=byId("bootstrap"), installFields=installer.elements;
function resetCommand(){
  byId("bootstrap-line").value="";
  byId("command-box").hidden=true;
  installer.querySelector("output").textContent="";
}
function chooseRole(){
  const back=installFields.role.value==="back";
  byId("parent-box").hidden=!back;
  installFields.parent.required=back;
  installFields.parent.disabled=!back;
}
installFields.role.onchange=chooseRole;
for (const [button,field] of [["copy-bootstrap","bootstrap-line"],["copy-agent-key","agent-public"]]) {
  const trigger=byId(button),label=trigger.textContent;
  trigger.onclick=async()=>{
    const input=byId(field);
    try {
      await navigator.clipboard.writeText(input.value);
      trigger.textContent="Скопировано";
    }catch{
      input.focus();input.select();
      trigger.textContent="Выделено · скопируйте вручную";
    }
    setTimeout(()=>{trigger.textContent=label;},2200);
  };
}
async function refreshTickets(){
  const data=await adminRequest("nodes/bootstrap");
  const ready=!!data.public_key;
  installer.querySelector("fieldset").disabled=!ready;
  byId("backend-key").hidden=!ready;
  byId("agent-public").value=data.public_key;
  if(!ready)installer.querySelector("output").textContent="Установка доступна на защищённом стенде.";
  const old=installFields.country.value;
  installFields.country.replaceChildren(new Option("Выберите страну",""),
    ...flagOptions().map(([,label])=>new Option(label,label)),
    ...[...countryPicker.options].slice(1).map(o=>new Option(o.text,o.text)));
  installFields.country.value=old;
  installFields.parent.replaceChildren(new Option(data.parents.length?"Выберите Exit":"Сначала установите Exit",""),
    ...data.parents.map(p=>new Option(p.label,p.id)));
  chooseRole();
  const states={new:"Ждёт запуска",claimed:"Установка",done:"Готово",expired:"Истёк"};
  const labels={origin:"Origin",exit:"Exit",back:"Бек"};
  byId("issued").replaceChildren(...data.items.map(item=>{
    const row=element("article");
    row.append(element("small",states[item.state],item.state==="done"?"active":""),element("h3",item.label),
      element("span",item.country+" · "+labels[item.role]),
      element("small",item.node?"Нода № "+item.node:"До "+new Date(item.expires).toLocaleString("ru-RU")));
    if(!item.node)row.append(action("Отозвать",async()=>{
      if(!confirm("Отозвать команду для «"+item.label+"»?"))return;
      try{
        await adminRequest("nodes/bootstrap",{action:"revoke",name:item.name});
        resetCommand();await refreshTickets();
      }catch(e){row.append(element("output",e.message));}
    }));
    return row;
  }));
}
byId("refresh-tickets").onclick=()=>refreshTickets().catch(e=>{installer.querySelector("output").textContent=e.message;});
handleForm(installer,async f=>{
  resetCommand();
  const result=await adminRequest("nodes/bootstrap",{action:"create",country:f.country.value,
    role:f.role.value,label:f.label.value.trim(),parent:f.role.value==="back"?Number(f.parent.value):null});
  if(byId("view-tokens").classList.contains("hidden"))return;
  byId("bootstrap-line").value=result.command;
  byId("command-box").hidden=false;
  byId("command-box").scrollIntoView({block:"nearest"});
  await refreshTickets();
  return "Запустите на VPS до "+new Date(result.expires).toLocaleTimeString("ru-RU")+".";
});
window.addEventListener("pagehide",resetCommand);
