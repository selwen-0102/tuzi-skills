"""主流来源证据与已核实的官方渠道。未接私有检测不等于检测未命中。"""
from pathlib import Path
import json,re,secrets,time

GOOGLE_HELP='https://support.google.com/gemini/answer/16722517?hl=en'
GOOGLE_API_DOC='https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/ai-content-detection'
OPENAI_DOC='https://developers.openai.com/api/docs/guides/content-provenance'
PLATFORMS=[
 ('google','Google / Gemini / Imagen',r'\b(?:gemini|imagen|google(?: ai| deepmind)?|nano[ -]?banana)\b','https://gemini.google.com/','Gemini 官方核验；通用检测API为非公开预览。'),
 ('openai','OpenAI / ChatGPT / DALL·E / Sora',r'\b(?:openai|chatgpt|dall[· -]?e|gpt[ -]?image|sora)\b','https://openai.com/verify/','官方 Content Provenance API 需API密钥和接口权限，只验证支持的OpenAI信号。'),
 ('adobe','Adobe Firefly / Photoshop',r'\b(?:adobe|firefly|photoshop)\b','https://contentcredentials.org/','本机检查其附带的C2PA或声明；不保证每张图都保留凭证。'),
 ('microsoft','Microsoft Designer / Bing Image Creator',r'\b(?:microsoft designer|bing image creator|bingimagecreator|mai[ -]?image)\b','https://designer.microsoft.com/','本机读取可用凭证和声明；没有私有水印核验结果。'),
 ('midjourney','Midjourney',r'\bmidjourney\b','https://www.midjourney.com/','本机读取文件声明；未接入该平台私有来源检测。'),
 ('stability','Stable Diffusion / SDXL',r'\b(?:stable[ _-]?diffusion|sdxl|automatic1111|a1111)\b','https://stability.ai/','本机读取模型、参数和工作流声明；通用AI分类不能确认具体平台。'),
 ('bfl','FLUX / Black Forest Labs',r'\b(?:flux[. _-]?[12]|flux[.-](?:dev|schnell|pro)|black forest labs)\b','https://bfl.ai/','本机读取可用凭证、模型和工作流声明。'),
 ('bytedance','字节跳动 / 豆包 / 即梦 / Seedream',r'字节跳动|豆包|即梦|\b(?:bytedance|doubao|jimeng|seedream)\b','https://jimeng.jianying.com/','读取AIGC生产者、软件和模型声明；不把机构代码猜成具体平台。'),
 ('alibaba','阿里 / 通义万相 / Qwen Image',r'通义万相|通义千问|阿里巴巴|\b(?:wanx|qwen[ _-]?image|tongyi|alibaba)\b','https://tongyi.aliyun.com/','读取AIGC生产者、模型和文件声明；未验证平台私有水印。'),
 ('tencent','腾讯 / 混元 / Hunyuan',r'腾讯|混元|\b(?:tencent|hunyuan(?:[ _-]?image(?:[ _-]?[0-9.]+)?)?)\b','https://hunyuan.tencent.com/','读取AIGC生产者、模型和文件声明；未验证平台私有水印。'),
 ('baidu','百度 / 文心 / ERNIE',r'百度|文心|\b(?:baidu|ernie(?:[ _-]?image)?|irag)\b','https://yiyan.baidu.com/','读取AIGC生产者、模型和文件声明；未验证平台私有水印。'),
 ('kuaishou','快手 / 可灵 / Kolors',r'快手|可灵|\b(?:kuaishou|kling|kolors)\b','https://klingai.com/','读取AIGC生产者、模型和文件声明；未验证平台私有水印。'),
 ('minimax','MiniMax / 海螺',r'海螺|\bminimax\b','https://www.minimax.io/','本机读取文件声明；未接入平台私有来源检测。'),
 ('ideogram','Ideogram',r'\bideogram\b','https://ideogram.ai/','本机读取文件声明；未接入平台私有来源检测。'),
 ('recraft','Recraft',r'\brecraft\b','https://www.recraft.ai/','本机读取文件声明；未接入平台私有来源检测。'),
 ('leonardo','Leonardo AI',r'\bleonardo(?:[ ._-]?ai)?\b','https://leonardo.ai/','本机读取文件声明；未接入平台私有来源检测。'),
 ('canva','Canva',r'\bcanva\b','https://www.canva.com/','设计平台声明不等于最初生成来源。'),
 ('meitu','美图 / 醒图',r'美图|醒图|\b(?:meitu|xingtu)\b','https://www.meitu.com/','编辑软件声明不等于最初生成来源。'),
]
EXTRA_RULES=[(name,'生成平台' if ident not in ('canva','meitu') else '编辑软件',pattern)
             for ident,name,pattern,_,_ in PLATFORMS if ident in ('microsoft','bytedance','alibaba','tencent','baidu','kuaishou','minimax','ideogram','recraft','leonardo')]
TECH_KEY=re.compile(r'Software|CreatorTool|Generator|Model|Producer|Application|AppName|ServiceName|AIInfo|AIGC|Parameters|UserComment',re.I)


def claim_fields(metadata):
    """提示词里提到Gemini不是来源证据；仅保留技术字段和工作流中的技术节点。"""
    fields=[]
    for f in metadata.get('fields',[]):
        key=f.get('key','');value=f.get('value','')
        if key.lower()=='aigc':
            try:
                obj=json.loads(value);producer=obj.get('ContentProducer') if isinstance(obj,dict) else None
                if isinstance(producer,str):fields.append({**f,'key':'AIGC.ContentProducer','value':producer[:600]})
            except (ValueError,TypeError,RecursionError):pass
        elif TECH_KEY.search(key):
            if key.lower()=='parameters' and 'Steps:' in value:value=value[value.rfind('Steps:'):]
            fields.append({**f,'value':value})
        elif key.lower() in ('prompt','workflow'):
            try:
                obj=json.loads(value)
                if not isinstance(obj,dict):continue
                tokens=[]
                for node in list(obj.values())[:300]:
                    if not isinstance(node,dict):continue
                    if isinstance(node.get('class_type'),str):tokens.extend(('ComfyUI',node['class_type']))
                    ins=node.get('inputs') or {}
                    if isinstance(ins,dict):
                        for name in ('ckpt_name','model_name','unet_name','lora_name','software','generator'):
                            if isinstance(ins.get(name),str):tokens.append(ins[name][:400])
                if tokens:fields.append({**f,'key':key+'（技术节点）','value':' / '.join(tokens)[:6000]})
            except (ValueError,TypeError,RecursionError):pass
    return fields


def aigc_records(metadata):
    records=[];flat={}
    for f in metadata.get('fields',[]):
        key=f.get('key','');value=f.get('value','')
        if key.lower()=='aigc':
            try:
                obj=json.loads(value)
                if isinstance(obj,dict):records.append({str(k):str(v)[:600] for k,v in obj.items() if k in ('Label','ContentProducer','ProduceID','ContentPropagator','PropagateID')})
            except (TypeError,ValueError,RecursionError):pass
        elif key in ('Label','ContentProducer','ProduceID','ContentPropagator','PropagateID') and 'aigc' in f.get('container','').lower():flat[key]=value[:600]
    if flat:records.append(flat)
    return records[:8]


def aigc_candidates(metadata):
    result=[]
    for record in aigc_records(metadata):
        producer=record.get('ContentProducer','').strip()
        if not producer:continue
        matches=[name for _,name,pattern,_,_ in PLATFORMS if re.search(pattern,producer,re.I)]
        name='；'.join(matches) if matches else '存在AIGC生产者标识，具体平台未确认'
        result.append({'name':name,'kind':'生成平台' if matches else 'AIGC生产者声明','status':'AIGC声明 · 未验证',
                       'evidence':['文件AIGC生产者：'+producer,'标识内容：'+json.dumps(record,ensure_ascii=False)],
                       'reason':'AIGC字段可以被复制或修改，不能替代签名验证。' if matches else '生产者值可能是机构代码，缺少经过核实的映射；没有猜测具体平台。'})
    return result


def platform_reports(metadata,candidates,official=None):
    tech='\n'.join(f['key']+' '+f['value'] for f in claim_fields(metadata))
    rows=[]
    for ident,name,pattern,url,reason in PLATFORMS:
        rx=re.compile(pattern,re.I)
        hits=[c for c in candidates if rx.search(c.get('name','')) and c.get('kind')!='文件内网页线索' and c.get('evidenceType')!='pixel_model']
        found=bool(hits or rx.search(tech))
        row={'id':ident,'name':name,'localStatus':'发现文件声明或凭证线索' if found else '未发现本地线索','reason':reason,
             'officialStatus':'未接平台私有检测；仅检查文件证据','url':url,'hasLocalEvidence':found}
        if ident=='google':row.update(officialStatus='待在Gemini官方核验',helpUrl=GOOGLE_HELP,apiStatus='非公开预览，需申请权限',apiDoc=GOOGLE_API_DOC)
        if ident=='openai':row.update(officialStatus=(official or {}).get('summary','官方API未调用；需密钥和单次授权'),helpUrl=OPENAI_DOC)
        rows.append(row)
    return rows


def parse_openai(payload):
    if not isinstance(payload,dict) or payload.get('object')!='content_provenance_check' or not isinstance(payload.get('results'),list):raise ValueError('返回格式不符')
    checks=[];warnings=[];detected=[]
    for item in payload['results'][:10]:
        if not isinstance(item,dict) or item.get('type') not in ('c2pa','synthid') or item.get('outcome') not in ('detected','not_detected'):continue
        row={k:str(item[k])[:500] if item.get(k) is not None else None for k in ('type','outcome','validation_state','issuer','model','generated_at')}
        checks.append(row)
        if item['outcome']=='detected':
            if item['type']=='c2pa' and (item.get('validation_state') not in ('trusted','valid') or not re.match(r'^OpenAI\b',str(item.get('issuer','')),re.I)):
                warnings.append('C2PA检测结果与可信状态或签发者不一致，未据此归属OpenAI。')
            else:detected.append(row)
    if not checks:raise ValueError('没有受支持的逐项结果')
    candidate=[]
    if detected:
        candidate=[{'name':'OpenAI / ChatGPT（官方来源信号）','kind':'生成平台','status':'官方验证 · 检测到支持的来源信号',
                    'evidence':['官方检测：'+json.dumps(r,ensure_ascii=False) for r in detected],
                    'reason':'发现OpenAI支持的凭证或水印，不证明整张图片全部由其生成、不代表完整处理历史，也不透露账号或提示词。'}]
    return {'status':'partial' if warnings else 'completed','summary':'检测到OpenAI支持的来源信号' if candidate else '官方返回的凭证状态存在矛盾，未能确认来源；不作为未命中' if warnings else '未检测到受支持的OpenAI信号；不能排除OpenAI或其他AI来源',
            'checks':checks,'warnings':warnings,'candidates':candidate}


class MultipartStream:
    """requests按迭代器发送，不把完整文件或Base64载入内存。"""
    def __init__(self,stream,size,mime,suffix):
        boundary='tuji-'+secrets.token_hex(16);self.stream=stream
        self.prefix=(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="upload.{suffix}"\r\nContent-Type: {mime}\r\n\r\n').encode('ascii')
        self.tail=(f'\r\n--{boundary}--\r\n').encode('ascii');self.size=size
        self.content_type='multipart/form-data; boundary='+boundary
    def __len__(self):return len(self.prefix)+self.size+len(self.tail)
    def __iter__(self):
        yield self.prefix
        while True:
            block=self.stream.read(65536)
            if not block:break
            yield block
        yield self.tail


def openai_check(path,key,consent=False,image_format='PNG'):
    base={'provider':'openai','candidates':[],'checks':[]}
    if not consent:return {**base,'status':'not_requested','summary':'本次未授权OpenAI官方验证；图片未发往OpenAI。'}
    if not key:return {**base,'status':'not_configured','summary':'未配置OpenAI API密钥，官方验证未执行。'}
    path=Path(path)
    if not path.is_file() or path.stat().st_size>40*1024*1024:return {**base,'status':'skipped','summary':'文件超过40MB或不存在，未外传。'}
    formats={'PNG':('image/png','png'),'JPEG':('image/jpeg','jpg'),'WEBP':('image/webp','webp')}
    if image_format not in formats:return {**base,'status':'skipped','summary':'文件格式未经本机确认，未外传。'}
    import requests
    try:
        started=time.monotonic();mime,suffix=formats[image_format]
        with path.open('rb') as stream:
            body=MultipartStream(stream,path.stat().st_size,mime,suffix)
            with requests.post('https://api.openai.com/v1/content_provenance_checks',data=body,
                               headers={'Authorization':'Bearer '+key,'Content-Type':body.content_type,'Content-Length':str(len(body))},
                               timeout=(8,25),stream=True,allow_redirects=False) as response:
                if response.status_code!=200:
                    messages={400:'文件不支持或被拒绝',401:'密钥无效',403:'当前组织没有权限',404:'当前组织未获接口访问权限',429:'调用频率或配额受限'}
                    return {**base,'status':'failed','summary':f'OpenAI官方验证未完成：{messages.get(response.status_code,"服务返回错误")}（HTTP {response.status_code}）；未作为无来源。'}
                output=bytearray()
                for chunk in response.iter_content(32768):
                    output.extend(chunk)
                    if len(output)>1024*1024 or time.monotonic()-started>40:raise ValueError('响应超限')
        return {**base,**parse_openai(json.loads(output))}
    except Exception as error:
        return {**base,'status':'failed','summary':'OpenAI官方验证未完成（'+type(error).__name__+'）；连接、响应或解析失败不代表没有来源。'}
