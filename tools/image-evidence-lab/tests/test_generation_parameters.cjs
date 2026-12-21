const fs=require('fs'),vm=require('vm'),assert=require('assert');
let source=fs.readFileSync('tests/test_generation_simple.cjs','utf8');source=source.slice(0,source.indexOf('(async()=>{await tick();'));
const fields=[
 {path:'model',label:'模型',type:'string',required:true},
 {path:'prompt',label:'提示词',type:'string',required:true},
 {path:'size',label:'尺寸',type:'string',default:'auto',enum:['auto','1024x1024','2160x3840'],enabledByDefault:true},
 {path:'quality',label:'质量',type:'string',default:'high',enum:['low','high','max'],enabledByDefault:true},
 {path:'output_format',label:'输出格式',type:'string',default:'png',enum:['png','jpeg','webp'],enabledByDefault:true},
 {path:'output_compression',label:'压缩',type:'integer',default:80,min:0,max:100,enabledByDefault:true,condition:{path:'output_format',equals:['jpeg','webp']}},
 {path:'background',label:'背景',type:'string',default:'auto',enum:['auto','transparent'],enabledByDefault:false},
 {path:'n',label:'数量',type:'integer',default:1,min:1,max:4,enabledByDefault:true},
 {path:'user',label:'用户标识',type:'string',default:'test-user'},
 {path:'extra',label:'扩展对象',type:'object',default:{x:1}},
 {path:'tags',label:'标签数组',type:'array',default:['one']},
 {path:'stream',label:'流式',type:'boolean',default:false,unsupportedReason:'暂不支持真实流式'},
 {path:'mask',label:'遮罩',type:'file',unsupportedReason:'暂不支持遮罩文件'}
];
const profiles=[{id:'generic',protocols:['images'],title:'通用图片参数',source:'https://docs.example.com/images',defaultBody:{quality:'high',size:'auto',output_format:'png',n:1},fields},{id:'host-specific',protocols:['images'],hosts:['xuanshutang.com'],modelPattern:'gpt-image',title:'供应商图片参数',source:'https://xuanshutang.com/docs',defaultBody:{quality:'max',size:'2160x3840',output_format:'png',n:1},fields}];
source=source.replace("{templates,models:Object.keys(routes),routes}","{templates,models:Object.keys(routes),routes,parameterProfiles:PROFILES}");
source=source.replace("const ctx={", "const ctx={PROFILES,");
source=source.replace("vm.createContext(ctx);", "ctx.PROFILES=PROFILES;vm.createContext(ctx);");
// Run mock harness in same lexical scope with injected schema variable.
const program=`const PROFILES=${JSON.stringify(profiles)};\n`+source+String.raw`
const rowFor=path=>all().find(e=>e.className==='gen-param-row'&&e.children.some(x=>x.tag==='code'&&x.textContent===path));
const toggleFor=path=>rowFor(path).children[0].children.find(x=>x.tag==='input');
const controlFor=path=>aria('参数 '+fieldsMap[path]);
const fieldsMap={'quality':'质量','size':'尺寸','output_format':'输出格式','output_compression':'压缩','background':'背景','n':'数量','extra':'扩展对象','tags':'标签数组','user':'用户标识'};
(async()=>{await tick();const bodyArea=area('生成请求 JSON 正文'),read=()=>JSON.parse(bodyArea.value),base=label('服务商 URL'),key=label('API Key'),model=aria('选择生成模型');
assert.equal(all().filter(e=>e.className==='gen-param-row').length,13);assert.equal(read().n,1);assert.equal(read().output_format,'png');assert(!Object.hasOwn(read(),'output_compression'));assert(!Object.hasOwn(read(),'background'));assert(toggleFor('model').disabled);assert.equal(aria('参数 模型').disabled,false);
base.value='https://xuanshutang.com/v1';base.listeners.input();assert.equal(read().quality,'max');assert.equal(read().size,'2160x3840');assert.equal(read().model,'gpt-image-2');assert.equal(read().prompt,'a red apple, minimal style');
let toggle=toggleFor('background');toggle.checked=true;toggle.listeners.change();assert.equal(read().background,'auto');let control=controlFor('background');control.value=JSON.stringify('transparent');control.listeners.change();assert.equal(read().background,'transparent');toggle=toggleFor('background');toggle.checked=false;toggle.listeners.change();assert(!Object.hasOwn(read(),'background'));
control=controlFor('output_format');control.value=JSON.stringify('jpeg');control.listeners.change();toggle=toggleFor('output_compression');toggle.checked=true;toggle.listeners.change();assert.equal(read().output_compression,80);control=controlFor('output_compression');control.value='77';control.listeners.change();assert.equal(read().output_compression,77);control=controlFor('output_format');control.value=JSON.stringify('png');control.listeners.change();assert(!Object.hasOwn(read(),'output_compression'));assert(toggleFor('output_compression').disabled);
for(const path of ['extra','tags']){toggle=toggleFor(path);toggle.checked=true;toggle.listeners.change();}assert.deepEqual(read().extra,{x:1});assert.deepEqual(read().tags,['one']);control=controlFor('extra');control.value='[]';control.listeners.change();assert.deepEqual(read().extra,{x:1},'invalid object not committed');
bodyArea.value=JSON.stringify({...read(),quality:'low',n:2,user:'manual-user',unknown_extra:{keep:true},prompt:'manual prompt'});bodyArea.listeners.change();assert.equal(read().quality,'low');assert.equal(read().n,2);assert.equal(controlFor('quality').value,JSON.stringify('low'));label('提示词').value='changed prompt';label('提示词').listeners.input();assert.deepEqual(read().unknown_extra,{keep:true});assert.equal(read().quality,'low');assert.equal(read().n,2);
key.value='test-secret';key.listeners.input();bodyArea.value=JSON.stringify({...read(),stream:true});bodyArea.listeners.change();await btn('生成图片').onclick();assert.equal(calls.length,0,'real stream blocked');bodyArea.value=JSON.stringify({...read(),stream:false,mask:'/tmp/fake.png'});bodyArea.listeners.change();await btn('生成图片').onclick();assert.equal(calls.length,0,'fake file paths blocked');
btn('恢复完整默认参数').onclick();assert.equal(read().n,1);assert.equal(read().quality,'max');assert(!read().unknown_extra);assert(!read().mask);assert(read().stream!==true);assert.equal(calls.length,0,'reset never submits');await btn('生成图片').onclick();assert.equal(calls.length,1);assert.equal(calls[0].body.n,1);assert.equal(calls[0].body.quality,'max');assert.equal(calls[0].key,'test-secret');bodyArea.value=JSON.stringify({...read(),quality:'provider_maximum'});bodyArea.listeners.change();await btn('生成图片').onclick();assert.equal(calls.length,2,'provider-specific quality enum is not rejected by reference schema');assert.equal(calls[1].body.quality,'provider_maximum');assert.equal(aria('参数 质量').value,'provider_maximum');console.log('PASS parameter schema UI:13 fields, host/model profile priority, safe default merge+dynamic source, optional inclusion, enums/types, conditional removal, direct JSON preservation, unknown fields, stream/fakefile blocked, explicit reset, no automatic call/key change');
})().catch(e=>{console.error(e);process.exit(1)});
`;
const temp='tests/.test_generation_parameters_runtime.cjs';require('./compile.cjs')(program,temp);
