// Persistence regression: uses fake IndexedDB, no real provider calls.
const fs=require('fs'),assert=require('assert');
let harness=fs.readFileSync('tests/test_generation_simple.cjs','utf8');
harness=harness.slice(0,harness.indexOf('(async()=>{await tick();'));
const source=fs.readFileSync('app/generation_ui.js','utf8');
const run=new Function('require','source',harness+String.raw`
return (async()=>{
 await tick();
 label('服务商 URL').value='https://api.example.com/v1';label('服务商 URL').listeners.input();
 label('API Key').value='THIS_IS_A_FAKE_KEY_ONLY';label('API Key').listeners.input();
 aria('选择生成模型').value='gpt-image-2';aria('选择生成模型').listeners.change();
 await btn('生成图片').onclick();
 assert.equal(calls.length,1,'exactly one generated request');
 const entry=resultStore.get('latest');assert(entry);assert.equal(entry.images.length,1);
 assert(entry.images[0].blob instanceof Blob);assert.equal(entry.images[0].sourceUrl,mockSourceUrl);
 assert(!JSON.stringify(entry.record).includes('FAKE_KEY'),'Key is not persisted');
 const before=calls.length;vm.runInContext(source,ctx);await tick();await tick();
 assert.equal(calls.length,before,'reload restoration must not call generation');
 assert(all().some(e=>e.tag==='a'&&e.textContent===mockSourceUrl),'original upstream URL is restored');
 assert(all().some(e=>e.textContent==='已恢复最近一次生成结果，没有重新请求上游。'));
 assert.equal(queued.length,2,'restored image returns to analysis queue');
 ctx.window.clearGeneration();await tick();assert.equal(resultStore.has('latest'),false,'clear removes persisted result');
 console.log('PASS IndexedDB latest-result persistence: blob and original URL restored after reload; no regeneration or Key persistence; clear deletes');
})().catch(e=>{console.error(e);process.exit(1)});
`);
run(require,source).catch(e=>{console.error(e);process.exitCode=1;});
