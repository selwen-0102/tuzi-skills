"""Validate request-format data and mocked forwarding; no external inference."""
import copy,importlib.util,json,re
from pathlib import Path
ROOT=Path(__file__).resolve().parents[2]
path=ROOT/'app/generation_parameters.json'
data=json.loads(path.read_text())
before=json.loads((ROOT/'tests/api-playground/parameters-before-request-formats.json').read_text())
byid={p['id']:p for p in data['profiles']}
assert len(byid)==len(data['profiles'])==len(before['profiles'])+5
existing_changes={'gpt-image-2','gpt-sunburst-flare','xuanshutang-gpt-image-26-flare','seedream-55','gemini-nano-banana-3'}
for old in before['profiles']:
 new=copy.deepcopy(byid[old['id']]);old=copy.deepcopy(old)
 if old['id'] in existing_changes:new.pop('requestFormats',None);old.pop('requestFormats',None)
 assert new==old,old['id']
formats={'images':'images','chat_messages':'chat','chat_prompt':'chat','gemini':'gemini','gemini_snake':'gemini'}
for fmt,proto in formats.items():
 p=next(p for p in data['profiles'] if p.get('requestFormats')==[fmt])
 assert p['protocols']==[proto] and not p.get('modelPattern') and not p.get('hosts')
 assert all('YOUR_MODEL' not in str(f.get('enum',[])) for f in p['fields'])
 fields={f['path']:f for f in p['fields']};assert len(fields)==len(p['fields'])
 def leafs(obj,prefix=''):
  for key,value in obj.items():
   name=prefix+key
   if isinstance(value,dict) and name not in fields:yield from leafs(value,name+'.')
   else:yield name,value
 for name,val in leafs(p['defaultBody']):
  assert name in fields,(fmt,name)
  f=fields[name]
  if 'enum' in f:assert val in f['enum']
  if name=='n':assert val==1
  if name=='stream':assert val is False
 for field in p['fields']:
  if 'default' in field and 'enum' in field:assert field['default'] in field['enum']
 if fmt=='chat_messages':
  assert isinstance(p['defaultBody']['messages'][0]['content'],list)
  assert set(fields['messages.0.content']['types'])=={'string','array'}
  assert 'prompt' not in p['defaultBody']
 if fmt=='chat_prompt':assert 'messages' not in p['defaultBody'] and fields['response_format']['type']=='string'
 if fmt.startswith('gemini'):
  assert len(fields)==37 and 'model' not in p['defaultBody'] and 'prompt' not in p['defaultBody']
 if fmt=='gemini_snake':
  assert 'generationConfig' not in p['defaultBody']
  assert all(not re.search('[A-Z]',f['path']) for f in p['fields'])
  assert p['defaultBody']['generation_config']['response_modalities']==['TEXT','IMAGE']
  assert fields['generation_config.logprobs']['condition']=={'path':'generation_config.response_logprobs','equals':True}
def select(fmt,proto,model,host):
 best=None;bestscore=-1
 for p in data['profiles']:
  if proto not in p['protocols']:continue
  score=0
  if 'requestFormats' in p:
   if fmt not in p['requestFormats']:continue
   score+=1000
  if p.get('hosts'):
   if not any(host==h or host.endswith('.'+h) for h in p['hosts']):continue
   score+=100
  if p.get('modelPattern'):
   if not re.search(p['modelPattern'],model,re.I):continue
   score+=10
  if score>bestscore:best=p;bestscore=score
 return best
for model in ('my-banana-v9','nano-banana-vendor-arbitrary','gemini-nano-banana-3'):
 for fmt,proto in formats.items():
  assert select(fmt,proto,model,'arbitrary-provider.example')['id'].startswith('request-format-')
 assert select('gemini_snake','gemini',model,'apius.tu-zi.com')['id']=='request-format-gemini-snake'
assert select('auto','images','gpt-image-2.6-flare','xuanshutang.com')['id']=='xuanshutang-gpt-image-26-flare'
assert select('images','images','gpt-image-2.6-flare','apius.tu-zi.com')['id']=='gpt-sunburst-flare'
assert select('auto','seedream','doubao-seedream-5-5-261028','apius.tu-zi.com')['id']=='seedream-55'
assert select('gemini','gemini','gemini-nano-banana-3','apius.tu-zi.com')['id']=='gemini-nano-banana-3'
print('PASS: 5 new formats; old bodies/fields unchanged; 37 native snake fields; defaults and auto/explicit matching')
# Reuse existing test harness. Its network request and DNS are mocked; no real Key or paid call.
spec=importlib.util.spec_from_file_location('mock_harness',ROOT/'tests/api-playground/test_generation_api.py')
harness=importlib.util.module_from_spec(spec);spec.loader.exec_module(harness)
case=harness.Tests();case.setUp()
try:
 for fmt,proto in formats.items():
  profile=next(p for p in data['profiles'] if p.get('requestFormats')==[fmt])
  body=copy.deepcopy(profile['defaultBody'])
  if 'model' in body:body['model']='my-banana-v9'
  body['untouched_vendor_data']={'false_value':False,'zero_value':0,'empty_string':'','array':[1,False,'原文']}
  original=copy.deepcopy(body);case.calls.clear()
  try:case.run_call([harness.Response({'choices':[{'message':{'content':'mock text'}}]})],{'protocol':proto,'body':body})
  except harness.g.GenerationError:pass # We validate the submitted request, not text-as-image success.
  assert len(case.calls)==1
  assert json.loads(case.calls[0]['data'])==original,fmt
  assert body==original,fmt
 print('PASS: backend mocked forwarding preserves full JSON structure/values for all 5 formats; no real inference')
finally:case.tearDown()
