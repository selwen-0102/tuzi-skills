// Independent mock-only regression: real parameter schema; never contacts a provider.
const fs=require('fs'),assert=require('assert');
let harness=fs.readFileSync('tests/test_generation_simple.cjs','utf8');
harness=harness.slice(0,harness.indexOf('(async()=>{await tick();'));
harness=harness.replace('{templates,models:Object.keys(routes),routes}',
  '{templates,models:Object.keys(routes),routes,parameterProfiles:PROFILES}');
harness=harness.replace('const ctx={','const ctx={PROFILES,');
harness=harness.replace('return result();}};',
  "if(failGeneration)return Response.json({error:'fixture upstream rejection'},{status:400});return result();}};");
harness=harness.replace('vm.createContext(ctx);',
  "ctx.localStorage=ctx.sessionStorage=ctx.window.localStorage=ctx.window.sessionStorage={setItem(){throw Error('Key persistence forbidden');},getItem(){return null;},removeItem(){}};vm.createContext(ctx);");
const profiles=JSON.parse(fs.readFileSync('app/generation_parameters.json','utf8')).profiles;
const run=new Function('require','PROFILES','let failGeneration=false;\n'+harness+String.raw`
return (async()=>{
 await tick();
 const bodyArea=area('生成请求 JSON 正文'),read=()=>JSON.parse(bodyArea.value),format=label('请求格式'),
       main=aria('选择生成模型'),customID=aria('自定义模型 ID'),endpoint=label('完整 HTTPS 接口地址'),
       key=label('API Key'),prompt=label('提示词');
 const changeFormat=mode=>{format.value=mode;format.onchange();};
 const changeID=id=>{main.value='__custom__';main.listeners.change();customID.value=id;customID.listeners.change();};
 const send=async()=>{const before=calls.length;await btn('生成图片').onclick();assert.equal(calls.length,before+1,all().find(e=>e.attrs.role==='status')?.textContent);return calls.at(-1);};
 assert.deepEqual(format.options.map(o=>o.value),['auto','images','chat_messages','chat_prompt','gemini','gemini_snake','custom']);
 assert.equal(calls.length,0,'Loading catalog must not generate');
 key.value='TEST_FLEXIBLE_KEY_NOT_REAL';key.listeners.input();
 changeID('vendor-arbitrary-future-model');
 changeFormat('images');
 assert.equal(main.value,'vendor-arbitrary-future-model');
 assert.equal(read().model,'vendor-arbitrary-future-model');
 assert.equal(endpoint.value,'https://apius.tu-zi.com/v1/images/generations');
 let call=await send();assert.equal(call.body.model,'vendor-arbitrary-future-model');
 // The model parameter is editable and synchronizes with the main selection.
 changeID('gpt-image-2');changeFormat('images');
 let modelParam=aria('参数 模型 ID')||aria('参数 模型');assert(modelParam&&!modelParam.disabled,'Model parameter must be editable');
 modelParam.value='gpt-image-provider-custom';modelParam.listeners.change();
 assert.equal(main.value,'gpt-image-provider-custom');assert.equal(read().model,main.value);
 let promptParam=aria('参数 提示词');assert(promptParam&&!promptParam.disabled);
 promptParam.value='edited through schema';promptParam.listeners.change();
 assert.equal(prompt.value,'edited through schema');assert.equal(read().prompt,prompt.value);
 // Unknown Nano Banana IDs must work through every explicitly selected shape.
 changeID('nano-banana-vendor-arbitrary');
 for(const mode of ['images','chat_messages','chat_prompt','gemini','gemini_snake']){
  changeFormat(mode);
  const b=read();
  if(mode==='images'){assert.equal(b.model,main.value);assert.equal(typeof b.prompt,'string');assert(!b.messages&&!b.contents);}
  if(mode==='chat_messages'){assert.equal(b.model,main.value);assert(Array.isArray(b.messages));assert(!Object.hasOwn(b,'prompt'));}
  if(mode==='chat_prompt'){assert.equal(b.model,main.value);assert.equal(typeof b.prompt,'string');assert(!Object.hasOwn(b,'messages'));}
  if(mode==='gemini'||mode==='gemini_snake'){
   assert(Array.isArray(b.contents));assert(!Object.hasOwn(b,'model'));
   assert(endpoint.value.endsWith('/models/nano-banana-vendor-arbitrary:generateContent'));
   if(mode==='gemini'){assert(b.generationConfig);assert(!b.generation_config);}
   else{assert(b.generation_config);assert(!b.generationConfig);}
  }
  call=await send();assert.deepEqual(call.body,b,'Submit must preserve selected format body');
 }
 // Main ID edits in native mode update URL without inventing a top-level model.
 changeID('brand-new-banana-native');assert(endpoint.value.endsWith('/models/brand-new-banana-native:generateContent'));
 assert(!Object.hasOwn(read(),'model'));
 // Custom JSON is authoritative, including unknown fields and nested vendor arrays.
 changeFormat('custom');
 const custom={model:'json-model-different-from-main',prompt:'keep original JSON prompt',
  generation_config:{response_modalities:['IMAGE'],image_config:{aspect_ratio:'3:2',image_size:'2K'}},
  contents:[{parts:[{text:'vendor snake case survives'}]}],
  provider_extension:{array:[false,0,null,{stream:'vendor-metadata',n:9}],unknown_model:'anything'},
  layer_decomposition:true,background:'transparent',output_format:'png',output_compression:83,stream:false};
 const raw=JSON.stringify(custom,null,3)+'\n';bodyArea.value=raw;bodyArea.listeners.change();
 prompt.value='must not overwrite custom';prompt.listeners.input();
 assert.equal(bodyArea.value,raw);
 key.value='TEST_FLEXIBLE_CHANGED_KEY_NOT_REAL';key.listeners.input();assert.equal(bodyArea.value,raw);
 const customMain=main.value;
 await btn('读取模型').onclick();assert.equal(bodyArea.value,raw,'Directory lookup must preserve custom JSON');
 assert.equal(main.value,customMain,'Directory lookup must preserve explicit custom model selection');
 const beforeSwitch=calls.length;changeFormat('images');changeFormat('custom');
 assert.equal(bodyArea.value,raw,'Returning to Custom must restore exact draft text');
 assert.equal(calls.length,beforeSwitch,'Changing format must never generate');
 call=await send();assert.deepEqual(call.body,custom,'Custom payload must not be merged, trimmed, or synchronized');
 assert.equal(call.key,'TEST_FLEXIBLE_CHANGED_KEY_NOT_REAL');
 // Only actual top-level streaming is rejected; a nested extension is opaque.
 bodyArea.value=JSON.stringify({...custom,stream:true});bodyArea.listeners.change();
 let before=calls.length;await btn('生成图片').onclick();assert.equal(calls.length,before,'Actual streaming must be blocked');
 for(const invalid of ['[]','null','true','not JSON']){
  bodyArea.value=invalid;bodyArea.listeners.change();await btn('生成图片').onclick();assert.equal(calls.length,before,'Non-object JSON must be blocked');
 }
 bodyArea.value=raw;bodyArea.listeners.change();failGeneration=true;
 await btn('生成图片').onclick();assert.equal(calls.length,before+1);
 await tick();assert.equal(calls.length,before+1,'Errors must not trigger retry or route fallback');
 assert.equal(format.value,'custom');assert.equal(bodyArea.value,raw);
 assert(!all().some(e=>e.textContent.includes(key.value)),'Key must not appear in rendered text');
 ctx.window.clearGeneration();assert.equal(key.value,'');
 console.log('PASS independent flexible formats: arbitrary models; editable schema; five Banana shapes; native URL; authoritative Custom JSON; draft/key/directory preservation; no automatic paid calls/retries/storage');
})();
`);
run(require,profiles).catch(e=>{console.error(e);process.exitCode=1;});
