// A revoked session must leave the dashboard even when the next request is a background refresh.
(() => {
  const request = window.fetch.bind(window);
  window.fetch = async (...args) => {
    const response = await request(...args);
    if (response.headers.get('X-Imperia-Reauth') === '1' &&
        new URL(response.url).origin === location.origin) {
      location.replace('/admin/login');
    }
    return response;
  };
})();

// System / owner controls. All dynamic values are assigned via textContent or value.
window.loadOwner = (() => {
  const panel = document.getElementById('owner-panel');
  const endpoint = '/admin/api/system/owner';
  const el = (tag, text, cls) => {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  };
  const button = (text, fn, cls='') => {
    const b = el('button', text, cls);
    b.type = 'button';
    b.onclick = () => run(fn, b);
    return b;
  };
  function field(parent, label, name, type='text', value='', placeholder='') {
    const wrap = el('label',label), input = el('input');
    Object.assign(input,{name,type,value,placeholder,required:true,autocomplete:type==='password'?'new-password':'off'});
    wrap.append(input); parent.append(wrap); return input;
  }
  async function run(fn, b) {
    b.disabled = true;
    const target = b.closest('dialog') || panel;
    const message = target.querySelector('[role=alert]');
    message.textContent = '';
    try { await fn(); }
    catch (err) { message.textContent = err.message; message.scrollIntoView({block:'nearest'}); }
    finally { b.disabled = false; }
  }
  async function request(data) {
    const response = await fetch(endpoint,data?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)}:{});
    if (response.status===401) { location.href='/admin/login'; return; }
    const result = await response.json();
    if (!response.ok || result.status!=='ok') throw Error(result.msg||'Не удалось сохранить изменения.');
    return result;
  }
  function message() {
    const msg=el('p','','op-error'); msg.role='alert'; return msg;
  }
  function dialog(title, confirm, onSubmit) {
    const box=el('dialog'), form=el('form'), body=el('div'), actions=el('div',undefined,'op-line');
    const cancel=button('Отмена',()=>box.close()), submit=el('button',confirm,'op-primary');
    actions.append(cancel,submit); form.append(el('h3',title),body,message(),actions); box.append(form);
    panel.append(box); box.onclose=()=>box.remove();
    form.onsubmit=e=>{
      e.preventDefault();
      run(async()=>{
        if (await onSubmit(Object.fromEntries(new FormData(form)),body,submit)===false) return;
        box.close(); await load();
      },submit);
    };
    return {box,body,submit};
  }
  function card(title, hint) {
    const box=el('article');
    box.append(el('h3',title),el('p',hint,'op-note'));
    return box;
  }
  function secretStatus(parent,service,key) {
    if(!service) return;
    const set=service.secrets[key];
    const line=el('div',undefined,'op-secret');
    line.append(el('span',set?'Задано':'Не задано'));
    if(set) line.append(button('Удалить секрет',async()=>{
      if(!confirm('Удалить этот секрет и выключить сервис? Несохранённые изменения формы будут потеряны.')) return;
      await request({action:'service',kind:service.kind,op:'clear',values:{field:key}});
      parent.closest('dialog').close();
      await load();
    },'op-danger'));
    parent.append(line);
  }
  function gitFields(fields, service) {
    const current=service?.values || {};
    const repo=field(fields,'URL репозитория','repository','text',current.repository || 'https://github.com/imperiavpn/vpn-imperia.git');
    repo.spellcheck=false;
    const branch=field(fields,'Рабочая ветка (необязательно)','branch','text',current.branch || '','Авто · текущая ветка сервера');
    branch.required=false;
    branch.spellcheck=false;
    const authors=el('div',undefined,'op-author');
    field(authors,'Имя автора · user.name','author','text',current.author);
    field(authors,'Email автора · user.email','email','email',current.email);
    fields.append(authors);
    const label=el('label','Авторизация'), method=el('select');
    method.name='method';
    method.add(new Option('Personal Access Token (PAT)','pat'));
    method.add(new Option('SSH-ключ','ssh'));
    method.value=current.method || 'pat';
    label.append(method);
    const secret=el('div'), status=el('p','','op-badge');
    status.hidden=true; status.role='status';
    const renderSecret=()=>{
      secret.replaceChildren();
      const keep=current.method===method.value && service?.secrets.secret;
      const hint=keep?'Оставьте пустым, чтобы сохранить текущий секрет':'';
      if(method.value==='ssh'){
        const label=el('label','Закрытый SSH-ключ'), input=el('textarea');
        Object.assign(input,{name:'secret',rows:4,spellcheck:false,autocomplete:'off',required:!keep,
          placeholder:hint||'Вставьте ключ OpenSSH или PEM без парольной фразы'});
        label.append(input);
        secret.append(label,el('p','Используйте отдельный ключ GitHub. Для подключения используется git@github.com.','op-note'));
      }else{
        const token=field(secret,'Personal Access Token','secret','password','',hint||'Введите токен GitHub');
        token.required=!keep;
        secret.append(el('p',keep?'Сохранённый токен не отображается.':'Для чтения публичной ветки можно проверить URL без токена. Для сохранения нужен PAT.','op-note'));
      }
      if(current.method===method.value) secretStatus(secret,service,'secret');
      status.hidden=true;
    };
    method.onchange=renderSecret;
    renderSecret();
    const test=button('Проверить подключение',async()=>{
      const form=fields.closest('form');
      const values=Object.fromEntries(new FormData(form));
      status.hidden=true;
      test.textContent='Проверяем…';
      try {
        const res=await request({action:'service',kind:'git',op:'test',values});
        const now=new FormData(form);
        if(Object.entries(values).every(([k,v])=>v===now.get(k))){
          status.textContent=res.branch+' · '+res.msg; status.hidden=false;
        }
      } finally {test.textContent='Проверить подключение';}
    });
    fields.oninput=()=>{status.hidden=true;};
    fields.append(label,secret,test,status,el('p','Проверка читает ветку через git ls-remote. Она не меняет файлы и не проверяет право на запись. Пустое поле выбирает текущую ветку сервера. Для pull и push указанная ветка должна совпадать с локальной.','op-note'));
  }
  function edit(data, service) {
    const adding = !service;
    const type = service?.kind.startsWith('custom-')?'custom':service?.kind;
    const {box,body,submit}=dialog(adding?'Добавить сервис':data.catalog[type][0],'Сохранить',
      values=>request({action:'service',op:'save',kind:service?.kind||select.value,values}));
    const select=el('select'), fields=el('div');
    select.setAttribute('aria-label','Тип сервиса');
    for (const [kind,[name]] of Object.entries(data.catalog)) {
      if(adding && data.services.some(x=>x.kind===kind)) continue;
      select.add(new Option(name,kind));
    }
    if(!adding) select.value=type;
    select.hidden=!adding;
    const update=()=>{
      fields.replaceChildren();
      box.classList.toggle('op-git',select.value==='git');
      if(select.value==='git') return gitFields(fields,service);
      if(select.value==='custom') fields.append(el('p','Профиль для нового API. Для отправки запросов понадобится адаптер этого сервиса.','op-note'));
      for(const [key,[label,type]] of Object.entries(data.catalog[select.value][1])) {
        const keep=type==='password' && service?.secrets[key];
        const input=field(fields,label,key,type,service?.values[key]??'',keep?'Оставьте пустым, чтобы сохранить текущий':'');
        input.required=!keep;
        if(type==='password') secretStatus(fields,service,key);
      }
      const kind=select.value;
      if(kind==='cloudflare'||kind==='install-log'){
        const report=el('p','','op-note');
        const test=button(kind==='cloudflare'?'Проверить подключение':'Отправить тестовое сообщение',async()=>{
          report.textContent='';
          const values=Object.fromEntries(new FormData(fields.closest('form')));
          const r=await request({action:'service',kind,op:'test',values});
          report.textContent=r.msg+(r.zones?' '+r.zones.join(', '):'');
        });
        fields.oninput=()=>{report.textContent='';};
        fields.append(test,report);
        if(kind==='cloudflare') fields.append(el('p','Запросы выполняет мастер напрямую. Доступ нод к зонам настраивается в «Токенах нод».','op-note'));
      }
    };
    select.onchange=update;
    body.append(select,fields,el('p',adding?'Новый сервис будет выключен. Включите его после проверки данных.':'Сохранённые секреты не отображаются.','op-note'));
    update();box.showModal();
  }
  function emailDialog() {
    const {box,body}=dialog('Подтверждение входа','Отправить код',async(values,body,submit)=>{
      if(!values.code){
        await request({action:'email-start',email:values.email});
        body.querySelector('input').readOnly=true;
        const code=field(body,'Код из письма','code');code.inputMode='numeric';code.maxLength=6;
        submit.textContent='Подтвердить'; code.focus(); return false;
      }
      await request({action:'email-enable',...values});
    });
    field(body,'Почта владельца','email','email');
    body.append(el('p','Включится после проверки кода. Другие сеансы завершатся.','op-note'));
    box.showModal();
  }
  async function load() {
    const data=await request();
    if(!data) return;
    const grid=el('div',undefined,'op-grid'), access=card('Белый список','Разрешённые IP и подсети IPv4 или IPv6.');
    access.append(el('div','Ваш IP · '+data.ip,'op-badge'));
    const form=el('form',undefined,'op-line');
    const ip=field(form,'IP или CIDR','network','text','','203.0.113.8 или 203.0.113.0/24');
    const submit=el('button','Добавить','op-primary');form.append(submit);
    form.onsubmit=e=>{e.preventDefault();run(async()=>{await request({action:'add',network:ip.value});await load();},submit);};
    access.append(form);
    for(const network of data.networks){
      const row=el('div',undefined,'op-row');
      row.append(el('code',network),button('Удалить',async()=>{
        if(confirm('Удалить правило '+network+'?')){await request({action:'remove',network});await load();}
      },'op-danger'));
      access.append(row);
    }
    const email=card('Подтверждение по email','Запрашивать код после ввода постоянного пароля.');
    const activeMail=data.services.some(s=>s.enabled&&['resend','smtp','unisender'].includes(s.kind));
    const toggle=button(data.email?'Включено':'Выключено',async()=>{
      if(!data.email) return emailDialog();
      if(confirm('Отключить подтверждение входа по email?')) { await request({action:'email-disable'}); await load(); }
    },'op-switch');
    toggle.role='switch';toggle.setAttribute('aria-checked',String(Boolean(data.email)));
    toggle.disabled=!activeMail&&!data.email;
    email.append(toggle,el('p',data.email||(activeMail?'Подтвердите адрес владельца.':'Сначала добавьте и включите почтовый сервис ниже.'),'op-note'));
    grid.append(access,email);
    const integrations=card('Интеграции / Сервисы','Git, почта, платёжные системы и Telegram. На тестовом стенде боты и приём платежей не запущены.');
    const add=button('+ Добавить сервис',()=>edit(data),'op-primary');
    integrations.append(add);
    if(!data.services.length) integrations.append(el('div','Сервисы ещё не подключены','op-empty'));
    for(const s of data.services){
      const row=el('div',undefined,'op-row'), name=el('div',undefined,'op-name');
      const title=s.values.name||data.catalog[s.kind][0];
      name.append(el('strong',title),el('small',s.values.endpoint||Object.values(s.values)[0]||''));
      if(s.kind==='git'){
        name.lastChild.textContent=s.values.repository+' · '+(s.values.branch || 'Авто')+' · '+s.values.method.toUpperCase();
        const result=el('small','');
        name.append(result);
        name.append(button('Проверить подключение',async()=>{
          result.textContent='';
          const check=await request({action:'service',kind:'git',op:'test'});
          result.textContent=check.branch+' · '+check.msg;
        },'op-test'));
      }
      const change=async op=>{await request({action:'service',kind:s.kind,op});await load();};
      const sw=button(s.enabled?'Включён':'Выключен',()=>change(s.enabled?'disable':'enable'),'op-switch');
      const missing=Object.values(s.secrets).some(set=>!set);
      if(missing) name.append(el('small','Задайте недостающие секреты для включения.'));
      sw.disabled=missing && !s.enabled;
      sw.role='switch';sw.setAttribute('aria-checked',String(s.enabled));
      row.append(name,sw,button('Изменить',()=>edit(data,s)),button('Удалить',async()=>{
        if(confirm('Удалить '+title+' и его секреты?'))await change('delete');
      },'op-danger'));
      integrations.append(row);
    }
    panel.replaceChildren(el('h2','Доступ и сервисы'),message(),grid,integrations);
  }
  return ()=>load().catch(()=>{panel.textContent='Не удалось загрузить параметры доступа. Откройте раздел снова.';});
})();
