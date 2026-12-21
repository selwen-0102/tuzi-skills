"""C2PA详细查看器的数据层；沿用已验证SDK结果，不把可读取当可信。"""
import json

RAW_LIMIT=512*1024
DETAIL_LIMIT=128*1024
ACTION_NAMES={
 'c2pa.created':'创建','c2pa.edited':'编辑','c2pa.resized':'调整尺寸','c2pa.cropped':'裁剪',
 'c2pa.opened':'打开','c2pa.placed':'置入素材','c2pa.published':'发布','c2pa.converted':'转换格式',
 'c2pa.drawing':'绘制','c2pa.filtered':'应用滤镜','c2pa.color_adjustments':'调整颜色',
 'c2pa.repackaged':'重新封装','c2pa.transcoded':'转码','c2pa.removed':'移除内容',
}
CHECK_NAMES={
 'claimSignature.validated':'签名校验通过','claimSignature.mismatch':'签名不匹配',
 'claimSignature.insideValidity':'签名处于证书有效期内','claimSignature.outsideValidity':'签名不在证书有效期内',
 'assertion.dataHash.match':'文件内容摘要匹配','assertion.dataHash.mismatch':'文件内容摘要不匹配',
 'assertion.bmffHash.match':'媒体内容摘要匹配','assertion.bmffHash.mismatch':'媒体内容摘要不匹配',
 'assertion.hashedURI.match':'断言引用摘要匹配','assertion.hashedURI.mismatch':'断言引用摘要不匹配',
 'signingCredential.trusted':'签发者信任验证通过','signingCredential.untrusted':'签发者不在当前受信任范围',
 'signingCredential.ocsp.skipped':'未进行在线吊销检查','timeStamp.validated':'时间戳校验通过',
 'timeStamp.trusted':'时间戳证书受信任','timeStamp.untrusted':'时间戳证书信任未通过',
}


def text(value,limit=1000):
 if isinstance(value,(dict,list)):value=json.dumps(value,ensure_ascii=False,separators=(',',':'))
 return str(value).replace('\x00','')[:limit] if value is not None else ''


def software_name(agent):
 if isinstance(agent,str):return text(agent,500)
 if isinstance(agent,dict):return ' '.join(text(agent.get(k),300) for k in ('name','version') if agent.get(k))
 return ''


def bounded(value,budget,depth=0):
 """只用于详情展示，完整SDK JSON另有独立512KB上限与明确缺失状态。"""
 if budget[0]<=0:return '【详情展示预算已用完】'
 if depth>10:return '【层级过深，详见原始JSON】'
 if isinstance(value,dict):
  result={}
  for i,(key,child) in enumerate(value.items()):
   if i>=80 or budget[0]<=0:result['展示提示']='后续字段未展开，详见原始JSON';break
   name=text(key,150);budget[0]-=len(name.encode('utf-8'))
   result[name]=bounded(child,budget,depth+1)
  return result
 if isinstance(value,list):return [bounded(x,budget,depth+1) for x in value[:80]]+(['【后续条目详见原始JSON】'] if len(value)>80 else [])
 if value is None or isinstance(value,(int,float,bool)):budget[0]-=16;return value
 result=text(value,min(2000,max(0,budget[0]//3)))
 budget[0]-=len(result.encode('utf-8'))+8
 return result+('…【长文本已缩略】' if len(str(value))>len(result) else '')


def describe(store,summary):
 manifests=store.get('manifests') or {};active=store.get('active_manifest');budget=[DETAIL_LIMIT]
 cards=[];timeline=[];ai_types=[];signing_software=[]
 labels=([active] if active in manifests else [])+[key for key in manifests if key!=active][:29]
 for label in labels:
  manifest=manifests[label]
  if not isinstance(manifest,dict):continue
  is_active=label==active;signature=manifest.get('signature_info') or {};assertions=[];actions=[]
  for assertion in (manifest.get('assertions') or [])[:80]:
   if not isinstance(assertion,dict):continue
   name=text(assertion.get('label'),250);data=assertion.get('data')
   assertions.append({'label':name,'kind':text(assertion.get('kind'),80),'data':bounded(data,budget),'displayOnly':True})
   if isinstance(data,dict):
    if isinstance(data.get('digitalSourceType'),str):ai_types.append((is_active,data['digitalSourceType']))
    for action in (data.get('actions') or [])[:100]:
     if not isinstance(action,dict):continue
     action_code=text(action.get('action'),300);agent=software_name(action.get('softwareAgent'));source=text(action.get('digitalSourceType'),600)
     item={'action':action_code,'label':ACTION_NAMES.get(action_code,action_code or '未命名动作'),'software':agent,
           'when':text(action.get('when'),200),'digitalSourceType':source,'parameters':bounded(action.get('parameters') or {},budget),
           'manifest':text(label,500),'active':is_active}
     actions.append(item)
     if len(timeline)<200:timeline.append(item)
     if source:ai_types.append((is_active,source))
     if is_active and agent:signing_software.append(agent)
  ingredients=[]
  for ing in (manifest.get('ingredients') or [])[:50]:
   if not isinstance(ing,dict):continue
   ingredients.append({key:bounded(ing.get(key),budget) for key in ('title','format','relationship','instance_id','document_id','active_manifest','validation_status') if ing.get(key) is not None})
  card={'label':text(label,500),'title':text(manifest.get('title'),300),'active':is_active,'format':text(manifest.get('format'),100),
        'instanceId':text(manifest.get('instance_id'),500),'claimVersion':manifest.get('claim_version'),
        'claimGenerator':text(manifest.get('claim_generator'),1000),'claimGeneratorInfo':bounded(manifest.get('claim_generator_info') or [],budget),
        'signer':{'name':text(signature.get('common_name'),300),'issuer':text(signature.get('issuer'),500),
                  'algorithm':text(signature.get('alg'),80),'signedAt':text(signature.get('time'),200),'serialNumber':text(signature.get('cert_serial_number'),300)},
        'assertions':assertions,'actions':actions[:100],'ingredients':ingredients}
  cards.append(card)
 declarations=[value.rstrip('/').rsplit('/',1)[-1] for current,value in ai_types if current]
 if 'trainedAlgorithmicMedia' in declarations:ai='活动凭证声明：使用生成式AI创建'
 elif 'compositeWithTrainedAlgorithmicMedia' in declarations:ai='活动凭证声明：含生成式AI编辑或合成'
 elif 'algorithmicMedia' in declarations:ai='活动凭证声明：算法生成，不一定是生成式AI'
 elif 'digitalCapture' in declarations:ai='活动凭证声明：数字设备采集；不排除后续处理'
 else:ai='活动凭证未给出明确的AI来源声明；不能据此排除AI'
 checks=[]
 for item in summary.get('validationStatuses',[])[:400]:
  code=item.get('code','');warning=code.startswith(('signingCredential.','timeStamp.')) and item.get('bucket')=='failure'
  checks.append({**item,'label':CHECK_NAMES.get(code,code),'level':'warning' if warning else 'failed' if item.get('bucket')=='failure' else 'passed' if item.get('bucket')=='success' else 'info'})
 raw=json.dumps(store,ensure_ascii=False,separators=(',',':'));raw_bytes=len(raw.encode('utf-8'));complete=raw_bytes<=RAW_LIMIT
 return {'engine':'现有 c2pa-python / c2pa-rs 同源验证结果','aiDisclosure':ai,
         'identityNotice':'签名有效、文件摘要匹配与签发者身份受信任是三项独立检查。凭证声明不等于内容事实真实。',
         'software':list(dict.fromkeys(signing_software))[:30],'manifests':cards,'timeline':timeline,'checks':checks,
         'rawAvailable':complete,'rawBytes':raw_bytes,'rawLimit':RAW_LIMIT,'rawStore':store if complete else None,
         'rawNotice':'原始SDK JSON完整可用。' if complete else '原始SDK JSON超过512KB展示上限，未提供完整原文；分项摘要可能缩略。',
         'detailsBudgetBytes':DETAIL_LIMIT,'detailsMayBeShortened':budget[0]<=0,
         'historyNotice':'历史清单和成分资料不自动继承活动清单的签名、内容绑定或身份信任结论。'}
