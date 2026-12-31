// Treat every Telegram phrase as untrusted text, including in confirmations and errors.
window.BotPhrases=(()=>{
  const root=document.getElementById('bot-phrases');
  const pages={unknown:1,rules:1};
  const panels={};
  let actions={},serial=0;
  const make=(tag,text='',cls='')=>{
    const el=document.createElement(tag);
    el.className=cls;
    el.textContent=text;
    return el;
  };
  const button=(label,fn,cls='')=>{
    const b=make('button',label,'bp-button '+cls);
    b.type='button';
    b.onclick=fn;
    return b;
  };
  const status=make('p','','bp-info');
  status.role='status';
  const api=async(section,page,change)=>{
    const options={cache:'no-store',signal:AbortSignal.timeout(12000)};
    if(change)Object.assign(options,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(change)});
    const response=await fetch('/admin/api/bot/phrases?section='+section+'&page='+page,options);
    const data=await response.json();
    if(!response.ok||data.status!=='ok')throw Error(data.msg||'Проверьте выбранное действие.');
    return data;
  };
  function edit(row,op){
    const remove=op==='delete',adding=op==='add';
    const title=remove?(row.action?'Удалить правило?':'Удалить фразу из журнала?'):
      adding?'Новое правило':row.action?'Изменить команду':'Назначить команду';
    const dlg=make('dialog','','bp-dialog'),form=make('form'),error=make('p','','bp-error');
    error.role='alert';
    form.append(make('h3',title));
    const input=make('input'),select=make('select');
    if(adding){
      input.required=true;input.maxLength=64;input.autocomplete='off';
      form.append(AdminHelp.field('Фраза',input,'До 64 символов без ссылок и переноса строки. Регистр и лишние пробелы не учитываются. Промокоды проверяются первыми.'));
    }else form.append(make('p',row.phrase,'bp-phrase'));
    if(remove){
      form.append(make('p',row.action?'При следующем обращении эта фраза снова попадёт в журнал.':
                  'Счётчик удалится. Если фразу напишут снова, отсчёт начнётся заново.','bp-info'));
    }else{
      for(const [key,name] of Object.entries(actions))select.add(new Option(name,key));
      select.value=row?.action||'home';
      form.append(AdminHelp.field('Команда',select,'Бот будет открывать этот раздел вместо ответа о неизвестной фразе. Чтобы отключить команду, удалите правило.'));
    }
    const controls=make('div','','bp-line');
    const cancel=button('Отмена',()=>dlg.close());
    const submit=make('button',remove?'Удалить':'Сохранить','bp-button '+(remove?'bp-danger':'bp-main'));
    submit.type='submit';controls.append(cancel,submit);form.append(error,controls);
    form.onsubmit=async ev=>{
      ev.preventDefault();
      if(submit.disabled)return;
      submit.disabled=true;
      try{
        await api('unknown',1,{op,row_id:row?.id,expected:row?.action,action:remove?null:select.value,
                              phrase:adding?input.value:undefined});
        dlg.close();await refresh();
      }catch(e){error.textContent=e.name==='TimeoutError'?'Нет подтверждения. Обновите список.':e.message;}
      finally{submit.disabled=false;}
    };
    dlg.append(form);root.append(dlg);dlg.onclose=()=>dlg.remove();dlg.showModal();
  }
  function draw(key,data){
    const section=panels[key],unknown=key==='unknown';
    actions=data.actions;pages[key]=data.page;
    const top=make('div','','bp-line');
    top.append(make('h3',unknown?'Нераспознанные':'Назначенные команды'),make('span',String(data.total),'bp-badge'));
    section.replaceChildren(top);
    if(!data.items.length)section.append(make('p',unknown?'Новых фраз пока нет.':'Правил пока нет.','bp-empty'));
    const list=make('ul');
    for(const row of data.items){
      const entry=make('li'),lead=make('div','','bp-line'),controls=make('div','','bp-line');
      lead.append(make('b',row.phrase,'bp-phrase'));
      if(unknown)lead.append(make('span','× '+row.count,'bp-badge'));
      entry.append(lead,make('div',unknown?'Последнее обращение · '+ImperiaTime.format(row.last_seen,'full'):
                   data.actions[row.action],'bp-caption'));
      controls.append(button(unknown?'Назначить команду':'Изменить команду',()=>edit(row,'assign')),
                      button('Удалить',()=>edit(row,'delete'),'bp-remove'));
      entry.append(controls);list.append(entry);
    }
    section.append(list);
    if(data.pages>1){
      const nav=make('div','','bp-line bp-pages');
      const prev=button('Назад',()=>{pages[key]--;refresh();}),next=button('Далее',()=>{pages[key]++;refresh();});
      prev.disabled=data.page===1;next.disabled=data.page===data.pages;
      nav.append(prev,make('span',data.page+' из '+data.pages),next);
      section.append(nav);
    }
  }
  async function refresh(){
    const id=++serial;
    status.textContent='Обновляем…';
    const keys=['unknown','rules'];
    const results=await Promise.allSettled(keys.map(key=>api(key,pages[key])));
    if(id!==serial)return;
    const failures=[];
    results.forEach((result,i)=>{
      const key=keys[i];
      if(result.status==='fulfilled')draw(key,result.value);
      else {
        failures.push(key);
        panels[key].replaceChildren(make('p','Не удалось загрузить список. Повторите запрос.','bp-error'));
      }
    });
    status.textContent=failures.length?'Часть данных недоступна.':'Сначала проверяются промокоды. В журнале сверху — самые частые фразы. Время указано для вашего часового пояса.';
  }
  function open(){
    const bar=make('div','','bp-line bp-heading'),grid=make('div','','bp-columns');
    bar.append(make('h2','Фразы пользователей'),button('Обновить',refresh),button('+ Правило',()=>edit(null,'add'),'bp-main'));
    for(const key of ['unknown','rules']){
      panels[key]=make('section','','bp-panel');panels[key].id='bp-'+key;
      grid.append(panels[key]);
    }
    root.replaceChildren(bar,status,grid);
    return refresh();
  }
  return {open};
})();
