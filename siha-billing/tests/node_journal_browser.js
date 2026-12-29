// Playwright. The test injects local assets and mocks only the admin API.
async function testJournal(page, js, css) {
  const assert = require('node:assert/strict');
  const errors = [];
  page.on('pageerror', e => errors.push(e.message));
  await page.setContent('<section id="install-presets"></section>');
  await page.addStyleTag({content:css});
  await page.evaluate(() => {
    window.fetch=async (_,opts)=>{
      const {page=1,op}=opts.body?JSON.parse(opts.body):{};
      const result=op==='journal'?{page,pages:2,total:21,installs:['warning','error','done','running','expired'].map((status,i)=>({
        id:page*100+i,status,role:i?'exit':'bek',domain:'node.invalid',ip:'192.0.2.1',created:'2026-12-29T05:30:00Z',
        finished:i===0||i===2,expired:i===1||i===4,warnings:i?0:1,errors:i===1?1:0,
        stages:[{label:'Привязка',level:i?'error':'warning',details:'setup-egress.sh rc=1 <img src=x>'}]
      }))}:{preset:{zones:[]},allocations:[],active:[],master:'192.0.2.2'};
      return {ok:true,json:async()=>result};
    };
  });
  await page.addScriptTag({content:js});
  await page.evaluate(()=>window.loadInstallPresets());
  await page.locator('#np-history > summary').click();
  const open=page.locator('#np-journal details[open]');
  for(const [button,id] of [[null,100],['refresh',100],['next',200],['prev',100]]) {
    if(button) await page.locator(button==='refresh'?'#np-journal-refresh':'#np-'+button).click();
    const row=page.locator('[data-install-id="'+id+'"]');
    await row.waitFor();
    assert.equal(await open.count(),0);
    assert.match(await row.locator('summary').innerText(),/BACK.*С предупреждениями.*⚠ 1/s);
    assert.equal(await row.locator('.np-detail').isVisible(),false);
    await row.locator('summary').click();
    assert.equal(await row.locator('.np-detail').isVisible(),true);
    assert.equal(await row.locator('img').count(),0);
    assert.match(await row.locator('.np-detail').innerText(),/rc=1/);
    const bad=page.locator('[data-install-id="'+(id+1)+'"]');
    assert.match(await bad.locator('summary').innerText(),/EXIT.*Ошибка.*✖ 1/s);
    await bad.locator('summary').click();
    const color=loc=>loc.evaluate(el=>getComputedStyle(el).color);
    assert.notEqual(await color(row.locator('.np-event')),await color(bad.locator('.np-event')));
    assert.equal(await page.locator('[data-install-id="'+(id+3)+'"] .np-delete').count(),0);
  }
  assert.deepEqual(errors,[]);
}
module.exports=testJournal;
