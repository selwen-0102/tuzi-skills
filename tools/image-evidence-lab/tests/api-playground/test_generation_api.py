"""Only mocked network, test credentials, no billable requests."""
import base64,contextlib,importlib.util,io,json,socket,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from PIL import Image
ROOT=Path(__file__).resolve().parents[2]
spec=importlib.util.spec_from_file_location('generation_api',ROOT/'app/generation_api.py');g=importlib.util.module_from_spec(spec);spec.loader.exec_module(g)
stream=io.BytesIO();Image.new('RGB',(12,12),(33,80,120)).save(stream,format='PNG');PNG=stream.getvalue();B64=base64.b64encode(PNG).decode()
PUBLIC=[(socket.AF_INET,socket.SOCK_STREAM,6,'',('93.184.216.34',443))]
class Response:
 def __init__(self,obj=None,raw=None,mime='application/json',status=200):
  self.data=raw if raw is not None else json.dumps(obj).encode();self.headers={'Content-Type':mime};self.status_code=status;self.closed=False
 def iter_content(self,size):
  for p in range(0,len(self.data),min(size,13)):yield self.data[p:p+min(size,13)]
 def close(self):self.closed=True
class Tests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.calls=[]
  self.dns=patch.object(g.socket,'getaddrinfo',return_value=PUBLIC);self.dns.start()
 def tearDown(self):self.dns.stop();self.tmp.cleanup()
 def run_call(self,responses,extra=None):
  config={'protocol':'images','url':'https://api.example/v1/images/generations','key':'TEST_ONLY_SECRET_NOT_REAL','auth':'bearer','method':'POST','action':'submit','body':{'model':'demo','prompt':'draw'}};config.update(extra or {})
  @contextlib.contextmanager
  def stub(method,url,headers,data,deadline,endpoint=True,key=''):
   # Stub preserves URL validation, never opens a socket.
   g._url(url,key,endpoint);self.calls.append({'method':method,'url':url,'headers':dict(headers),'data':data})
   if not responses:raise AssertionError('Unexpected request')
   r=responses.pop(0)
   if r.status_code>=300:raise g.GenerationError('上游 HTTP '+str(r.status_code))
   yield r
  with patch.object(g,'_request',stub):return g.call(config,self.root)
 def test_catalog(self):
  c=g.catalog();self.assertEqual(len(c),12);self.assertTrue(all(all(k in x for k in ['id','name','path','body','method','multipart','doc']) for x in c));c[0]['body']['model']='changed';self.assertNotEqual(g.catalog()[0]['body']['model'],'changed')
 def test_openai_base64_exact_original_bytes(self):
  r=self.run_call([Response({'data':[{'b64_json':B64}],'model':'server-model'})]);self.assertEqual(r['kind'],'image');self.assertEqual(r['images'][0]['path'].read_bytes(),PNG);self.assertEqual(r['responseModel'],'server-model');self.assertEqual(len(list(self.root.iterdir())),1)
 def test_gemini_two_variants(self):
  for inline in [{'inlineData':{'mimeType':'image/png','data':B64}},{'inline_data':{'mime_type':'image/png','data':B64}}]:
   r=self.run_call([Response({'candidates':[{'content':{'parts':[{'text':'caption'},inline]}}]})],{'protocol':'gemini'});self.assertEqual(r['kind'],'image');self.assertIn('caption',r['text'])
 def test_chat_image_url_download_no_key(self):
  r=self.run_call([Response({'choices':[{'message':{'images':[{'type':'image_url','image_url':{'url':'https://cdn.example/result.png'}}]}}]}),Response(raw=PNG,mime='image/png')],{'protocol':'chat'});self.assertEqual(r['kind'],'image');self.assertNotIn('Authorization',self.calls[1]['headers']);self.assertNotIn('x-key',self.calls[1]['headers'])
 def test_original_upstream_image_url_for_images_chat_and_gemini(self):
  source='https://cdn.example/original-upstream.png?sig=fixture-only'
  payloads=[
   ('images',{'data':[{'url':source}]}),
   ('chat',{'choices':[{'message':{'images':[{'type':'image_url','image_url':{'url':source}}]}}]}),
   ('gemini',{'candidates':[{'content':{'parts':[{'fileData':{'mimeType':'image/png','fileUri':source}}]}}]}),
  ]
  for protocol,payload in payloads:
   with self.subTest(protocol=protocol):
    self.calls.clear();result=self.run_call([Response(payload),Response(raw=PNG,mime='image/png')],{'protocol':protocol})
    self.assertEqual(result['images'][0]['sourceUrl'],source)
    self.assertEqual(self.calls[1]['method'],'GET')
    self.assertNotIn('Authorization',self.calls[1]['headers'])
  inline=self.run_call([Response({'data':[{'b64_json':B64}]})])
  self.assertEqual(inline['images'][0]['sourceUrl'],'')
 def test_chat_markdown_and_data_uri(self):
  r=self.run_call([Response({'choices':[{'message':{'content':f'![image](data:image/png;base64,{B64})'}}]})],{'protocol':'chat'});self.assertEqual(r['kind'],'image')
 def test_svg_text_safe(self):
  svg='<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20"><circle cx="10" cy="10" r="8" fill="red"/></svg>'
  r=self.run_call([Response({'choices':[{'message':{'content':'```svg\n'+svg+'\n```'}}]})],{'protocol':'svg'});self.assertEqual(r['images'][0]['mime'],'image/svg+xml');self.assertEqual(r['images'][0]['path'].read_text(),svg);self.assertIn('仅支持',r['message'])
 def test_svg_unsafe_rejected_cleanup(self):
  for bad in ['<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>','<svg xmlns="http://www.w3.org/2000/svg"><image href="https://x.example/a"/></svg>','<!DOCTYPE svg [<!ENTITY x SYSTEM "file:///etc/passwd">]><svg>&x;</svg>','<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>']:
   with self.assertRaises(g.GenerationError):g._safe_svg(bad.encode())
  with self.assertRaises(g.GenerationError):self.run_call([Response({'choices':[{'message':{'content':'<svg><script>bad</script></svg>'}}]})],{'protocol':'svg'})
  self.assertEqual(list(self.root.iterdir()),[])
 def test_multipart_stream_and_headers(self):
  r=self.run_call([Response({'data':[{'b64_json':B64}]})],{'protocol':'edits','url':'https://api.example/v1/images/edits','body':{'model':'demo','prompt':'edit'},'image':{'name':'user.png','mime':'image/png','data':B64}})
  body=self.calls[0]['data'];self.assertIsInstance(body,g._Multipart);self.assertIn('multipart/form-data',self.calls[0]['headers']['Content-Type']);self.assertNotIn('Transfer-Encoding',self.calls[0]['headers']);self.assertEqual(len(list(self.root.iterdir())),1)
 def test_multipart_iter_actual_data(self):
  p=self.root/'input.png';p.write_bytes(PNG);body=g._Multipart({'prompt':'x','n':1},p,'image/png');result=b''.join(body);self.assertEqual(len(result),len(body));self.assertIn(PNG,result);self.assertIn(b'name="image"',result)
 def test_bfl_task_poll_download(self):
  r=self.run_call([Response({'id':'flux_123','status':'Pending'})],{'protocol':'bfl','url':'https://api.example/flux/v1/flux-3-image'});self.assertEqual(r['kind'],'task')
  self.calls.clear();r=self.run_call([Response({'id':'flux_123','status':'Ready','result':{'sample':'https://cdn.example/x'}}),Response(raw=PNG,mime='image/png')],{'protocol':'bfl','url':'https://api.example/flux/v1/flux-3-image','action':'poll','taskId':'flux_123'});self.assertEqual(self.calls[0]['method'],'GET');self.assertEqual(self.calls[0]['url'],'https://api.example/flux/v1/get_result?id=flux_123');self.assertEqual(r['kind'],'image')
 def test_async_wrapped_data(self):
  r=self.run_call([Response({'data':{'id':'job1','status':'queued'}})],{'protocol':'async'});self.assertEqual(r['taskId'],'job1')
  self.calls.clear();r=self.run_call([Response({'data':{'id':'job1','status':'completed','result':{'url':'https://cdn.example/x'}}}),Response(raw=PNG,mime='image/png')],{'protocol':'async','action':'poll','taskId':'job1'});self.assertEqual(self.calls[0]['url'],'https://api.example/v1/videos/job1');self.assertEqual(r['kind'],'image')
 def test_mj_codes_and_mode_poll(self):
  for code in [1,21,22]:
   r=self.run_call([Response({'code':code,'result':'mj123'})],{'protocol':'mj_imagine','url':'https://api.example/relax/mj/submit/imagine'});self.assertEqual(r['kind'],'task')
  self.calls.clear();r=self.run_call([Response({'id':'mj123','status':'SUCCESS','imageUrl':'https://cdn.example/mj.png','buttons':[{'label':'U1','customId':'MJ::JOB::upsample::1::uuid'}]}),Response(raw=PNG,mime='image/png')],{'protocol':'mj_upscale','url':'https://api.example/relax/mj/submit/action','action':'poll','taskId':'mj123'});self.assertEqual(self.calls[0]['url'],'https://api.example/relax/mj/task/mj123/fetch');self.assertEqual(r['buttons'][0]['label'],'U1')
 def test_business_errors_no_raw_key(self):
  for payload in [{'error':{'message':'TEST_ONLY_SECRET_NOT_REAL sk-dangerous123'}},{'code':500,'message':'sk-dangerous123'},{'status':'FAILED','failReason':'TEST_ONLY_SECRET_NOT_REAL'}]:
   with self.assertRaises(g.GenerationError) as e:self.run_call([Response(payload)])
   self.assertNotIn('TEST_ONLY',str(e.exception));self.assertNotIn('sk-',str(e.exception))
 def test_text_scrub(self):
  r=self.run_call([Response({'choices':[{'message':{'content':'TEST_ONLY_SECRET_NOT_REAL sk-testprivate123 https://x.example?token=leak '+('长'*10000)}}]})],{'protocol':'chat'});self.assertEqual(r['kind'],'text');self.assertNotIn('TEST_ONLY_SECRET',r['text']);self.assertNotIn('sk-',r['text']);self.assertNotIn('token=leak',r['text']);self.assertLessEqual(len(r['text'].encode()),8192)
 def test_completed_without_media_not_success(self):
  with self.assertRaises(g.GenerationError):self.run_call([Response({'id':'job','status':'completed'})],{'protocol':'async','action':'poll','taskId':'job'})
 def test_zero_candidates(self):
  with self.assertRaises(g.GenerationError):self.run_call([Response({'candidates':[],'promptFeedback':{'blockReason':'SAFETY'}})],{'protocol':'gemini'})
 def test_more_than_four_and_cleanup(self):
  with self.assertRaises(g.GenerationError):self.run_call([Response({'data':[{'b64_json':B64+str(i)} for i in range(5)]})])
  self.assertEqual(list(self.root.iterdir()),[])
 def test_partial_media_failure_cleans_all(self):
  with self.assertRaises(g.GenerationError):self.run_call([Response({'data':[{'b64_json':B64},{'b64_json':'invalid'}]})])
  self.assertEqual(list(self.root.iterdir()),[])
 def test_auth_modes(self):
  for auth in ['bearer','x-goog-api-key','x-key','none']:
   self.calls.clear();self.run_call([Response({'text':'ok'})],{'protocol':'chat','auth':auth});h=self.calls[0]['headers'];self.assertEqual('Authorization' in h,auth=='bearer');self.assertEqual('x-key' in h,auth=='x-key');self.assertEqual('x-goog-api-key' in h,auth=='x-goog-api-key')
 def test_url_and_task_abuse(self):
  for u in ['http://public.example/x','https://u:p@public.example/x','https://localhost/x','https://x.local/x','https://public.example/x?api_key=test','https://public.example:444/x','https://public.example/x#secret','https://public.example/x?anything=TEST_ONLY_SECRET_NOT_REAL']:
   with self.assertRaises(g.GenerationError):self.run_call([] ,{'url':u})
  for id in ['../123','https://x','a/b','x?token=z','sk-dontreturn123','TEST_ONLY_SECRET_NOT_REAL']:
   with self.assertRaises(g.GenerationError):self.run_call([Response({'id':id})],{'protocol':'async'})
 def test_dns_rejects_any_private_answer(self):
  self.dns.stop();self.dns=patch.object(g.socket,'getaddrinfo',return_value=PUBLIC+[(socket.AF_INET,socket.SOCK_STREAM,6,'',('127.0.0.1',443))]);self.dns.start()
  with self.assertRaises(g.GenerationError):g._url('https://public.example/test')
 def test_limits_json_and_media(self):
  with patch.object(g,'MAX_JSON',10):
   with self.assertRaises(g.GenerationError):self.run_call([Response({'data':[{'b64_json':B64}]})])
  with patch.object(g,'MAX_MEDIA',5):
   with self.assertRaises(g.GenerationError):self.run_call([Response(raw=PNG,mime='image/png')])
 def test_direct_image(self):
  r=self.run_call([Response(raw=PNG,mime='image/png')]);self.assertEqual(r['images'][0]['path'].read_bytes(),PNG)
 def test_https_pin_and_disable_proxy_redirect_retry(self):
  response=Response({'text':'ok'})
  sessions=[]
  class Session:
   def __init__(self):self.trust_env=True;sessions.append(self)
   def mount(self,prefix,adapter):self.adapter=adapter
   def request(self,*args,**kw):self.kw=kw;return response
   def close(self):self.adapter.close()
  with patch.object(g.requests,'Session',Session):
   with g._request('GET','https://public.example/x',{},None,g.time.monotonic()+10) as r:self.assertIs(r,response)
  self.assertFalse(sessions[0].trust_env);self.assertFalse(sessions[0].kw['allow_redirects']);self.assertTrue(sessions[0].kw['verify']);self.assertEqual(sessions[0].kw['proxies'],{});self.assertEqual(sessions[0].adapter.max_retries.total,0)
  pool=sessions[0].adapter.pool;conn=pool.ConnectionCls(host='public.example',port=443,timeout=2)
  with patch.object(g,'create_connection',return_value=object()) as cc:conn._new_conn();self.assertEqual(cc.call_args.args[0],('93.184.216.34',443))
 def test_redirect_rejected_real_transport(self):
  class S:
   def mount(self,*a):pass
   def request(self,*a,**kw):return Response({},status=302)
   def close(self):pass
  with patch.object(g.requests,'Session',S):
   with self.assertRaises(g.GenerationError):
    with g._request('POST','https://public.example/x',{'Authorization':'Bearer fake'},b'{}',g.time.monotonic()+10):pass
 def test_pending_preview_is_not_generation_success(self):
  cases=[('mj_imagine',{'status':'IN_PROGRESS','imageUrl':'https://cdn.example/preview.png'}),('async',{'status':'queued','output':'https://cdn.example/preview.png'}),('bfl',{'status':'Pending','result':{'sample':'https://cdn.example/preview.png'}})]
  for protocol,payload in cases:
   self.calls.clear();r=self.run_call([Response(payload)],{'protocol':protocol,'url':'https://api.example/mj/submit/imagine' if protocol.startswith('mj') else 'https://api.example/submit','action':'poll','taskId':'job123'})
   self.assertEqual(r['kind'],'task');self.assertEqual(r['taskId'],'job123');self.assertEqual(len(self.calls),1)
 def test_nested_request_id_and_explicit_poll(self):
  r=self.run_call([Response({'data':{'request_id':'req123','status':'pending'}})])
  self.assertEqual(r['taskId'],'req123');self.calls.clear()
  r=self.run_call([Response({'status':'processing'})],{'action':'poll','taskId':'req123'})
  self.assertEqual(r['kind'],'task');self.assertEqual(self.calls[0]['url'],'https://api.example/v1/images/generations/result?request_id=req123')
 def test_media_key_echo_is_rejected_and_cleaned(self):
  raw=PNG+b'TEST_ONLY_SECRET_NOT_REAL'
  with self.assertRaises(g.GenerationError):self.run_call([Response({'data':[{'b64_json':base64.b64encode(raw).decode()}]})])
  self.assertEqual(list(self.root.iterdir()),[])
  svg='<svg xmlns="http://www.w3.org/2000/svg"><text>TEST_ONLY_SECRET_NOT_REAL</text></svg>'
  with self.assertRaises(g.GenerationError):self.run_call([Response({'data':[{'b64_json':base64.b64encode(svg.encode()).decode()}]})])
  self.assertEqual(list(self.root.iterdir()),[])
 def test_chunk_boundary_secret_guard(self):
  target=self.root/'part'
  with self.assertRaises(g.GenerationError):g._write_media(target,[b'XXXTEST',b'_ONLY',b'_SECRET',b'_NOT_REALYYY'],'TEST_ONLY_SECRET_NOT_REAL',4096,g.time.monotonic()+10)
  self.assertNotIn(b'TEST_ONLY_SECRET_NOT_REAL',target.read_bytes())
 def test_mask_not_silently_ignored(self):
  with self.assertRaises(g.GenerationError):self.run_call([],{'protocol':'edits','body':{'prompt':'edit','mask':'@mask.png'},'image':{'mime':'image/png','data':B64}})
  self.assertEqual(len(self.calls),0)
 def test_transition_ipv6_dns_rejected(self):
  self.dns.stop();self.dns=patch.object(g.socket,'getaddrinfo',return_value=[(socket.AF_INET6,socket.SOCK_STREAM,6,'',('64:ff9b::7f00:1',443,0,0))]);self.dns.start()
  with self.assertRaises(g.GenerationError):g._url('https://public.example/test')
 def test_seedream_native_template_and_base64_response(self):
  item=next(x for x in g.catalog() if x['id']=='seedream');self.assertEqual(item['path'],'/api/v3/images/generations');self.assertNotIn('pollPath',item)
  r=self.run_call([Response({'data':[{'b64_json':B64}]})],{'protocol':'seedream','url':'https://api.example/api/v3/images/generations','body':item['body']})
  self.assertEqual(r['kind'],'image')
 def test_layer_count_preflight_no_billable_call(self):
  for body in [{'layer_decomposition':True},{'layer_decomposition':True,'layer_decomposition_options':{}},{'layer_decomposition_options':{'max_images':30}},{'layer_decomposition_options':{'max_images':5}},{'layer_decomposition_options':{'max_images':True}},{'n':5},{'n':'5'},{'generationConfig':{'candidateCount':5}}]:
   self.calls.clear()
   with self.assertRaises(g.GenerationError):self.run_call([],{'protocol':'seedream','body':body})
   self.assertEqual(self.calls,[])
 def test_layer_duplicate_urls_preserved(self):
  r=self.run_call([Response({'data':[{'b64_json':B64,'z_index':0},{'b64_json':B64,'z_index':1}]})],{'protocol':'seedream','body':{'layer_decomposition':True,'layer_decomposition_options':{'max_images':2}}})
  self.assertEqual(len(r['images']),2)
 def test_edit_input_has_server_side_eight_mb_limit(self):
  encoded='A'*(((8*1024*1024+2)//3)*4+4)
  with self.assertRaises(g.GenerationError):self.run_call([],{'protocol':'edits','image':{'data':encoded,'mime':'image/png'}})
  self.assertEqual(self.calls,[])
 def run_models(self,response,extra=None):
  config={'url':'https://api.example','key':'TEST_ONLY_SECRET_NOT_REAL','auth':'bearer'};config.update(extra or {})
  @contextlib.contextmanager
  def stub(method,url,headers,data,deadline,endpoint=True,key=''):
   g._url(url,key,endpoint);self.calls.append({'method':method,'url':url,'headers':dict(headers),'data':data,'remaining':deadline-g.time.monotonic()})
   if response.status_code>=300:raise g.GenerationError('上游 HTTP '+str(response.status_code)+'，未展示错误正文。')
   yield response
  with patch.object(g,'_request',stub):return g.list_models(config)
 def test_model_directory_normalization_and_one_get(self):
  for value,expected in [('https://api.example','https://api.example/v1/models'),('https://api.example/v1','https://api.example/v1/models'),('https://api.example/v1/models','https://api.example/v1/models'),('https://api.example/v1/images/generations','https://api.example/v1/models'),('https://api.example/v1beta/models/gemini-image:generateContent','https://api.example/v1/models'),('https://api.example/gateway/v1','https://api.example/gateway/v1/models'),('https://api.example/fast/mj/submit/imagine','https://api.example/v1/models')]:
   self.calls.clear();r=self.run_models(Response({'data':[{'id':'gpt-image-1'}]}),{'url':value})
   self.assertEqual(len(self.calls),1);self.assertEqual(self.calls[0]['url'],expected);self.assertEqual(self.calls[0]['method'],'GET');self.assertIsNone(self.calls[0]['data']);self.assertLessEqual(self.calls[0]['remaining'],20);self.assertEqual(r['models'][0]['id'],'gpt-image-1');self.assertEqual(r['models'][0]['protocols'],[])
 def test_model_directory_explicit_gemini_only(self):
  data={'models':[{'name':'models/gemini-image','displayName':'Gemini Image','supportedGenerationMethods':['generateContent','countTokens']},{'name':'models/embedding','supportedGenerationMethods':['embedContent']},{'name':'models/no_methods'}]}
  r=self.run_models(Response(data),{'url':'https://api.example/v1beta','protocol':'gemini','auth':'x-goog-api-key'})
  self.assertEqual(self.calls[0]['url'],'https://api.example/v1beta/models');self.assertIn('x-goog-api-key',self.calls[0]['headers']);self.assertNotIn('Authorization',self.calls[0]['headers']);self.assertEqual(len(r['models']),1);self.assertEqual(r['models'][0]['id'],'gemini-image');self.assertEqual(r['models'][0]['protocols'],['gemini'])
 def test_model_directory_explicit_metadata_no_name_guess(self):
  r=self.run_models(Response({'data':[{'id':'unmapped-name','supported_endpoint_types':['image-generation','unrecognized','openai']},{'id':'other','endpoints':[{'path':'/v1/chat/completions'},'/v1/images/edits','https://external.example/route']},{'id':'generic-mj','endpoints':['/mj/submit/action']},{'id':'models/keep-exact-id'}]}))
  self.assertEqual(r['models'][0]['protocols'],['images','chat']);self.assertEqual(set(r['models'][1]['protocols']),{'chat','edits'});self.assertEqual(r['models'][2]['protocols'],[]);self.assertEqual(r['models'][3]['id'],'models/keep-exact-id')
 def test_model_directory_secret_and_links_removed(self):
  r=self.run_models(Response({'data':[{'id':'clean','display_name':'TEST_ONLY_SECRET_NOT_REAL sk-testprivate123 https://external.example/model'},{'id':'sk-secretprivate123'},{'id':'TEST_ONLY_SECRET_NOT_REAL'},{'id':'https://external.example/model'}],'nextPageToken':'TEST_ONLY_SECRET_NOT_REAL'}))
  rendered=json.dumps(r);self.assertNotIn('TEST_ONLY_SECRET_NOT_REAL',rendered);self.assertNotIn('sk-testprivate123',rendered);self.assertNotIn('https://',rendered);self.assertEqual(len(r['models']),1);self.assertTrue(r['truncated'])
 def test_model_directory_errors_do_not_fallback_or_echo(self):
  for response in [Response({'error':'TEST_ONLY_SECRET_NOT_REAL sk-private123'}),Response(raw=b'not JSON TEST_ONLY_SECRET_NOT_REAL'),Response({'data':[]},status=401)]:
   self.calls.clear()
   with self.assertRaises(g.GenerationError) as e:self.run_models(response)
   self.assertEqual(len(self.calls),1);self.assertNotIn('TEST_ONLY_SECRET_NOT_REAL',str(e.exception));self.assertNotIn('sk-private',str(e.exception))
 def test_model_directory_limits(self):
  with patch.object(g,'MODEL_JSON_LIMIT',30):
   with self.assertRaises(g.GenerationError):self.run_models(Response({'data':[{'id':'x'*100}]}))
  self.calls.clear();r=self.run_models(Response({'data':[{'id':'model-'+str(i)} for i in range(2100)]}));self.assertEqual(len(r['models']),2000);self.assertTrue(r['truncated']);self.assertEqual(len(self.calls),1)
  with patch.object(g,'MODEL_DEADLINE',-1):
   with self.assertRaises(g.GenerationError):self.run_models(Response({'data':[{'id':'x'}]}))
 def test_model_directory_private_or_query_key_before_request(self):
  for url in ['https://localhost','https://public.example/v1?key=TEST_ONLY_SECRET_NOT_REAL','https://u:p@public.example/v1','http://public.example']:
   self.calls.clear()
   with self.assertRaises(g.GenerationError):self.run_models(Response({'data':[]}),{'url':url})
   self.assertEqual(self.calls,[])
 def test_model_directory_tuzi_explicit_metadata_aliases(self):
  aliases={'generate':'images','edit':'edits','gemini generateContent':'gemini','banana 谷歌 端点':'gemini','flux 官方格式':'bfl','seedream-native':'seedream','midjourney-proxy':'mj_imagine','OpenAI-Chat':'chat','openai':'chat'}
  r=self.run_models(Response({'data':[{'id':'example-'+str(i),'supported_endpoint_types':[a]} for i,a in enumerate(aliases)]}))
  self.assertEqual([x['protocols'] for x in r['models']],[[v] for v in aliases.values()])
 def test_same_record_alternates_only_one_inline_image(self):
  r=self.run_call([Response({'data':[{'b64_json':B64,'base64':B64,'url':'https://cdn.example/not-image.html'}]})])
  self.assertEqual(len(r['images']),1);self.assertEqual(len(self.calls),1);self.assertEqual(r['images'][0]['path'].read_bytes(),PNG)
 def test_inline_local_alternatives_and_no_url_fallback(self):
  r=self.run_call([Response({'data':[{'b64_json':'invalid','base64':B64,'url':'https://cdn.example/not-image.html'}]})])
  self.assertEqual(len(r['images']),1);self.assertEqual(len(self.calls),1)
  self.calls.clear()
  with self.assertRaises(g.GenerationError) as e:self.run_call([Response({'data':[{'b64_json':'invalid','url':'https://cdn.example/not-image.html'}]})])
  self.assertEqual(e.exception.diagnostics['reason'],'invalid_base64');self.assertEqual(len(self.calls),1)
 def test_distinct_records_identical_base64_remain_two(self):
  r=self.run_call([Response({'data':[{'b64_json':B64},{'b64_json':B64}]})])
  self.assertEqual(len(r['images']),2)
 def test_download_result_errors_safe_diagnostic_and_recovery(self):
  cases=[(b'', 'empty_media'),(b'<!doctype html><html><body>sk-upstream-secret123</body></html>','html_response'),(b'{"url":"https://example.invalid/private","key":"TEST_ONLY_SECRET_NOT_REAL"}','json_response'),(b'not an image TEST_ONLY_SECRET_NOT_REAL','text_response'),(b'%PDF-1.7\nnot-image','unsupported_type')]
  for raw,reason in cases:
   self.calls.clear()
   with self.assertRaises(g.GenerationError) as e:self.run_call([Response({'data':[{'url':'https://cdn.example/result'}]}),Response(raw=raw,mime='text/plain')],{'key':'different-test-secret'})
   err=e.exception;self.assertEqual(err.diagnostics['reason'],reason);self.assertEqual(err.diagnostics['phase'],'download');self.assertEqual(err.diagnostics['bytes'],len(raw));self.assertEqual(err.media_url,'https://cdn.example/result');self.assertNotIn('TEST_ONLY_SECRET',str(err));self.assertNotIn('sk-upstream',str(err));self.assertEqual(list(self.root.iterdir()),[])
 def test_png_strict_integrity_preserved(self):
  import struct,zlib
  typ=b'tEXt';content=b'Software\0Gateway';crc=(zlib.crc32(typ+content)^1)&0xffffffff
  broken=PNG[:-12]+struct.pack('>I',len(content))+typ+content+struct.pack('>I',crc)+PNG[-12:]
  for raw in [broken,PNG[:-12]]:
   self.calls.clear()
   with self.assertRaises(g.GenerationError) as e:self.run_call([Response({'data':[{'url':'https://cdn.example/raw.png'}]}),Response(raw=raw,mime='image/png')])
   self.assertEqual(e.exception.diagnostics['reason'],'png_integrity');self.assertIn('完整性校验失败',str(e.exception));self.assertEqual(e.exception.media_url,'https://cdn.example/raw.png');self.assertEqual(list(self.root.iterdir()),[])
 def test_wrong_mime_does_not_reject_real_png(self):
  for mime in ['text/plain','application/json','image/svg+xml']:
   self.calls.clear();r=self.run_call([Response({'data':[{'url':'https://cdn.example/raw'}]}),Response(raw=PNG,mime=mime)])
   self.assertEqual(r['images'][0]['path'].read_bytes(),PNG);self.assertEqual(r['images'][0]['mime'],'image/png')
 def test_unsupported_http_compression_diagnostic(self):
  from urllib3.response import HTTPResponse
  for encoding in [x for x in ['br','zstd'] if x not in HTTPResponse.CONTENT_DECODERS]:
   response=Response(raw=PNG,mime='image/png');response.headers['Content-Encoding']=encoding
   with self.assertRaises(g.GenerationError) as e:self.run_call([Response({'data':[{'url':'https://cdn.example/result'}]}),response])
   self.assertEqual(e.exception.diagnostics['reason'],'unsupported_encoding');self.assertEqual(e.exception.media_url,'https://cdn.example/result');self.assertEqual(list(self.root.iterdir()),[])
 def test_standard_gzip_download_decoded_by_requests(self):
  import gzip,requests,urllib3
  response=requests.Response();response.status_code=200;response.headers={'Content-Type':'image/png','Content-Encoding':'gzip'};response.raw=urllib3.response.HTTPResponse(body=io.BytesIO(gzip.compress(PNG)),headers=response.headers,preload_content=False,decode_content=False)
  r=self.run_call([Response({'data':[{'url':'https://cdn.example/result'}]}),response]);self.assertEqual(r['images'][0]['path'].read_bytes(),PNG);self.assertEqual(r['images'][0]['sourceUrl'],'https://cdn.example/result')
 def test_explicit_download_only_one_get_ignores_key_and_protocol(self):
  r=self.run_call([Response(raw=PNG,mime='image/png')],{'action':'download','url':'https://cdn.example/result.png','protocol':None,'key':{'must-not-be-read':'fake'},'auth':'bearer','method':'POST','body':{'model':'MUST_NOT_SUBMIT'}})
  self.assertEqual(len(self.calls),1);self.assertEqual(self.calls[0]['method'],'GET');self.assertEqual(self.calls[0]['url'],'https://cdn.example/result.png');self.assertIsNone(self.calls[0]['data']);self.assertNotIn('Authorization',self.calls[0]['headers']);self.assertNotIn('x-key',self.calls[0]['headers']);self.assertEqual(r['responseModel'],'');self.assertIn('未提交生成',r['message'])
 def test_download_json_error_does_not_recursively_fetch(self):
  with self.assertRaises(g.GenerationError) as e:self.run_call([Response({'data':[{'url':'https://other.example/result.png'}]})],{'action':'download','url':'https://cdn.example/old-result'})
  self.assertEqual(len(self.calls),1);self.assertEqual(self.calls[0]['method'],'GET');self.assertEqual(e.exception.diagnostics['reason'],'json_response');self.assertEqual(e.exception.media_url,'https://cdn.example/old-result');self.assertEqual(list(self.root.iterdir()),[])
 def test_no_recovery_url_for_unvetted_or_api_key_url(self):
  for url in ['https://localhost/result','https://cdn.example/result?key=TEST_ONLY_SECRET_NOT_REAL']:
   with self.assertRaises(g.GenerationError) as e:self.run_call([Response({'data':[{'url':url}]})])
   self.assertIsNone(e.exception.media_url)
 def test_generation_error_diagnostics_whitelist(self):
  error=g.GenerationError('safe',{'phase':'untrusted phase KEY','reason':'raw text KEY','mime':'text/TEST_ONLY_SECRET_NOT_REAL?leak','bytes':'40','url':'https://evil.example','raw':'KEY'})
  self.assertEqual(error.diagnostics,{});self.assertIsNone(error.media_url)
 def test_nullable_image_count_retains_upstream_default(self):
  r=self.run_call([Response({'data':[{'b64_json':B64}]})],{'body':{'model':'demo','prompt':'draw','n':None}})
  self.assertEqual(r['kind'],'image');self.assertIsNone(json.loads(self.calls[0]['data'])['n'])
 def test_optional_null_multipart_fields_are_omitted(self):
  path=self.root/'input.png';path.write_bytes(PNG)
  body=b''.join(g._Multipart({'model':'demo','prompt':'edit','n':None,'background':None,'flag':False},path,'image/png'))
  self.assertNotIn(b'name="n"',body);self.assertNotIn(b'name="background"',body)
  self.assertIn(b'name="flag"',body);self.assertIn(b'false',body);self.assertIn(PNG,body)
if __name__=='__main__':unittest.main(verbosity=2)
