#!/usr/bin/env python3
"""本机/局域网图片检测服务；流式上传、单分析进程、临时文件自动删除。"""
from __future__ import annotations
import argparse, base64, hashlib, hmac, ipaddress, json, os, re, secrets, socket, subprocess, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit, parse_qs, unquote
ROOT=Path(__file__).resolve().parent
MAX_FILE=40*1024*1024
ANALYSIS_LOCK=threading.BoundedSemaphore(1)
GENERATION_LOCK=threading.BoundedSemaphore(1)
MODEL_LIST_LOCK=threading.BoundedSemaphore(1)
HTTP_LOCK=threading.BoundedSemaphore(8)
SETTINGS_LOCK=threading.Lock()
SETTINGS={'google_key':os.environ.get('GOOGLE_CLOUD_VISION_API_KEY',''),'openai_key':os.environ.get('OPENAI_API_KEY','')}
_restart_token=os.environ.get('TUJI_ACCESS_TOKEN','')
if _restart_token and (not 32<=len(_restart_token)<=128 or not all(c.isascii() and (c.isalnum() or c in '-_') for c in _restart_token)):
    raise ValueError('重启访问令牌格式不合法')
TOKEN=_restart_token or secrets.token_urlsafe(32)

def google_search(path):
    with SETTINGS_LOCK:key=SETTINGS['google_key']
    if not key:return {'status':'not_configured','summary':'未配置 Google Cloud Vision API 密钥；未进行网络来源搜索。','candidates':[]}
    if path.stat().st_size>10*1024*1024:return {'status':'skipped','summary':'网络搜索限 10 MB，未自动缩图或外传；本地检测仍已执行。','candidates':[]}
    import requests
    try:
        with path.open('rb') as f:encoded=base64.b64encode(f.read()).decode('ascii')
        payload={'requests':[{'image':{'content':encoded},'features':[{'type':'WEB_DETECTION','maxResults':20}]}]}
        with requests.post('https://vision.googleapis.com/v1/images:annotate',headers={'X-Goog-Api-Key':key},json=payload,timeout=(8,35),stream=True) as response:
            content=bytearray()
            for block in response.iter_content(65536):
                content.extend(block)
                if len(content)>2*1024*1024:raise ValueError('响应超过安全上限')
            if response.status_code!=200:return {'status':'failed','summary':f'Google Web Detection 调用失败（HTTP {response.status_code}），未作为无匹配处理。','candidates':[]}
        result=json.loads(content).get('responses',[{}])[0]
        if 'error' in result:return {'status':'failed','summary':'Google Web Detection 返回服务错误，请检查权限、配额和计费。','candidates':[]}
        web=result.get('webDetection',{});candidates=[]
        for page in web.get('pagesWithMatchingImages',[])[:20]:
            exact=bool(page.get('fullMatchingImages'))
            candidates.append({'name':page.get('pageTitle') or page.get('url','未命名页面'),'url':page.get('url',''),'kind':'网络匹配页面','status':'相同图片匹配' if exact else '部分图片匹配','evidence':[page.get('url',''),'由 Google Web Detection 返回；'+('包含 fullMatchingImages' if exact else '包含部分匹配图片')],'reason':'发现收录页面不等于确认原创作者、最早发布时间或版权归属；搜索索引覆盖有限。'})
        for match in web.get('fullMatchingImages',[])[:10]:
            candidates.append({'name':match.get('url','图片地址'),'url':match.get('url',''),'kind':'网络相同图片','status':'搜索服务匹配','evidence':[match.get('url','')],'reason':'匹配图片地址不能独立确认原始发布者与发布时间。'})
        return {'status':'completed','summary':f'Google Web Detection 返回 {len(candidates)} 个图片或页面候选；不是全网完整索引。','candidates':candidates,'labels':[x.get('label') for x in web.get('bestGuessLabels',[]) if x.get('label')]}
    except Exception:
        return {'status':'failed','summary':'网络搜索超时、连接或响应解析失败；未视为无来源。请检查服务和网络。','candidates':[]}

class LimitedServer(ThreadingHTTPServer):
    daemon_threads=True
    request_queue_size=8
    allow_reuse_address=True
    def process_request(self,request,client_address):
        if not HTTP_LOCK.acquire(False):
            try:request.sendall(b'HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\nContent-Length: 0\r\n\r\n')
            finally:self.shutdown_request(request)
            return
        try:super().process_request(request,client_address)
        except Exception:HTTP_LOCK.release();raise
    def process_request_thread(self,request,client_address):
        try:super().process_request_thread(request,client_address)
        finally:HTTP_LOCK.release()

class Handler(BaseHTTPRequestHandler):
    protocol_version='HTTP/1.1'
    server_version='TujiLocal/2.0'
    def setup(self):super().setup();self.connection.settimeout(60)
    def log_message(self,format,*args):
        # 不记录含访问令牌的 URL、文件名或密钥。
        sys.stderr.write(f'[{time.strftime("%H:%M:%S")}] {self.client_address[0]} {self.command}\n')
    def security(self):
        self.send_header('Cache-Control','no-store')
        self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Referrer-Policy','no-referrer')
        self.send_header('Content-Security-Policy',"default-src 'none'; script-src 'self' 'unsafe-inline' blob:; style-src 'self' 'unsafe-inline'; img-src blob: data:; worker-src blob:; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
    def reply(self,status,data,kind='application/json; charset=utf-8'):
        if isinstance(data,dict):data=json.dumps(data,ensure_ascii=False,allow_nan=False).encode()
        elif isinstance(data,str):data=data.encode()
        self.send_response(status);self.security();self.send_header('Content-Type',kind);self.send_header('Content-Length',str(len(data)));self.send_header('Connection','close');self.end_headers();self.close_connection=True
        try:self.wfile.write(data)
        except (BrokenPipeError,ConnectionResetError):pass
    def authorized(self):
        supplied=self.headers.get('X-Tuji-Token','')
        return supplied.isascii() and hmac.compare_digest(supplied,TOKEN)
    def generation_failure(self,error,config=None):
        """Only typed diagnostics and a vetted media link; never upstream bodies."""
        payload={'error':str(error)}
        key=config.get('key','') if isinstance(config,dict) else ''
        if not isinstance(key,str):key=''
        diagnostics=getattr(error,'diagnostics',None)
        if isinstance(diagnostics,dict):
            safe={}
            if isinstance(diagnostics.get('phase'),str) and diagnostics['phase'] in {'response','download','input','validation'}:safe['phase']=diagnostics['phase']
            if isinstance(diagnostics.get('reason'),str) and diagnostics['reason'] in {'empty_media','html_response','json_response','text_response','png_integrity','image_integrity','unsupported_type','unsupported_encoding','media_too_large','invalid_base64','http_error','network_error','timeout','invalid_media'}:safe['reason']=diagnostics['reason']
            mime=diagnostics.get('mime','')
            if isinstance(mime,str) and len(mime)<=80 and re.fullmatch(r'[a-z0-9.+-]+/[a-z0-9.+-]+',mime) and not (key and key in mime):safe['mime']=mime
            count=diagnostics.get('bytes')
            if isinstance(count,int) and not isinstance(count,bool) and 0<=count<=40*1024*1024:safe['bytes']=count
            if safe:payload['diagnostics']=safe
        media=getattr(error,'media_url',None)
        if isinstance(media,str) and len(media)<=8192 and not re.search(r'[\x00-\x20\x7f\\]|\bsk-[A-Za-z0-9_-]{4,}',media):
            try:
                parsed=urlsplit(media)
                host=(parsed.hostname or '').lower().rstrip('.')
                public_host=bool(host) and host!='localhost' and not host.endswith(('.localhost','.local','.internal','.home','.lan'))
                try:
                    address=ipaddress.ip_address(host)
                    public_host=public_host and address.is_global and not (getattr(address,'ipv4_mapped',None) and not address.ipv4_mapped.is_global)
                except ValueError:pass
                if public_host and parsed.scheme=='https' and parsed.username is None and parsed.password is None and parsed.port in (None,443) and not parsed.fragment and not (key and (key in media or key in unquote(media))):payload['mediaUrl']=media
            except ValueError:pass
        return self.reply(400,payload)
    def generation_models(self):
        from generation_api import list_models,GenerationError
        if self.headers.get('Transfer-Encoding'):return self.reply(400,{'error':'模型目录请求需提供 Content-Length。'})
        try:length=int(self.headers.get('Content-Length','0'))
        except ValueError:return self.reply(400,{'error':'请求长度无效。'})
        if not 2<=length<=16384:return self.reply(413,{'error':'模型目录配置超过 16 KB。'})
        if not MODEL_LIST_LOCK.acquire(False):return self.reply(429,{'error':'正在读取模型目录，请稍后。'})
        try:
            raw=self.rfile.read(length)
            if len(raw)!=length:return self.reply(400,{'error':'模型目录配置上传不完整，未访问上游。'})
            config=json.loads(raw);del raw
            if not isinstance(config,dict):return self.reply(400,{'error':'模型目录配置必须为对象。'})
            result=list_models(config)
            return self.reply(200,result)
        except GenerationError as e:return self.reply(400,{'error':str(e)})
        except (ValueError,UnicodeError):return self.reply(400,{'error':'模型目录配置不是有效 JSON。'})
        except (TimeoutError,socket.timeout):return self.reply(504,{'error':'读取模型目录超时；未提交生成请求。'})
        except Exception:return self.reply(502,{'error':'未能读取模型目录，请检查 URL、Key 与服务商是否开放模型列表；未提交生成请求。'})
        finally:MODEL_LIST_LOCK.release()
    def generation(self):
        if self.headers.get('Transfer-Encoding'):return self.reply(400,{'error':'生成请求需提供 Content-Length。'})
        try:length=int(self.headers.get('Content-Length','0'))
        except ValueError:return self.reply(400,{'error':'请求长度无效。'})
        if not 2<=length<=12*1024*1024:return self.reply(413,{'error':'生成配置过大；编辑输入限 8 MB。'})
        if not GENERATION_LOCK.acquire(False):return self.reply(429,{'error':'另一个生成请求尚未结束，请稍后查询；不要重复提交。'})
        started=False
        try:
            from generation_api import call,GenerationError
            raw=self.rfile.read(length)
            if len(raw)!=length:return self.reply(400,{'error':'请求未完整上传，未提交上游。'})
            data=json.loads(raw);del raw
            if not isinstance(data,dict):return self.reply(400,{'error':'调用配置必须为 JSON 对象。'})
            with tempfile.TemporaryDirectory(prefix='tuji-generation-') as temp:
                result=call(data,Path(temp))
                # 不保留密钥、提示词、完整请求或上游响应正文。
                del data
                descriptors=[];parts=[];boundary='tuji-'+secrets.token_hex(24)
                for i,media in enumerate(result.pop('images',[])):
                    name=f'generated-{i+1}'+media['extension'];field=f'image_{i}';file=media['path']
                    descriptors.append({'field':field,'name':name,'mime':media['mime'],'size':file.stat().st_size,
                                        'sourceUrl':media.get('sourceUrl','')})
                    head=(f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="{name}"\r\nContent-Type: {media["mime"]}\r\n\r\n').encode()
                    parts.append((head,file))
                result['images']=descriptors
                meta=json.dumps(result,ensure_ascii=False,allow_nan=False).encode()
                prefix=(f'--{boundary}\r\nContent-Disposition: form-data; name="meta"\r\n\r\n').encode()+meta+b'\r\n'
                suffix=(f'--{boundary}--\r\n').encode()
                total=len(prefix)+len(suffix)+sum(len(h)+p.stat().st_size+2 for h,p in parts)
                started=True
                self.send_response(200);self.security();self.send_header('Content-Type','multipart/form-data; boundary='+boundary);self.send_header('Content-Length',str(total));self.send_header('Connection','close');self.end_headers();self.close_connection=True
                self.wfile.write(prefix)
                for head,file in parts:
                    self.wfile.write(head)
                    with file.open('rb') as stream:
                        while block:=stream.read(65536):self.wfile.write(block)
                    self.wfile.write(b'\r\n')
                self.wfile.write(suffix)
        except GenerationError as e:self.generation_failure(e,locals().get('data'))
        except (BrokenPipeError,ConnectionResetError):pass
        except (TimeoutError,socket.timeout):
            if not started:self.reply(504,{'error':'生成调用超时；可能已被上游受理，请先检查任务，避免重复扣费。'})
        except (ValueError,UnicodeError):self.reply(400,{'error':'调用配置不是有效 JSON。'})
        except Exception:self.reply(502,{'error':'生成调用未完成；未展示可能包含密钥的上游正文。请检查地址、协议和参数。'})
        finally:GENERATION_LOCK.release()
    def do_GET(self):
        path=urlsplit(self.path).path
        if path in ('/','/index.html'):
            self.reply(200,(ROOT/'index.html').read_bytes(),'text/html; charset=utf-8')
        elif path in ('/generation_ui.js','/generation_ui.css'):
            self.reply(200,(ROOT/path[1:]).read_bytes(),'text/javascript; charset=utf-8' if path.endswith('.js') else 'text/css; charset=utf-8')
        elif path=='/api/generation/catalog':
            if not self.authorized():return self.reply(401,{'error':'访问令牌无效。'})
            from generation_api import catalog
            model_info=json.loads((ROOT/'generation_models.json').read_text())
            parameter_info=json.loads((ROOT/'generation_parameters.json').read_text())
            self.reply(200,{'templates':catalog(),'models':model_info['models'],'routes':model_info.get('routes',{}),'parameterProfiles':parameter_info['profiles'],'parameterVersion':parameter_info['version'],'modelSource':model_info['source'],'modelsCheckedAt':model_info['checkedAt']})
        elif path=='/api/status':
            if not self.authorized():return self.reply(401,{'error':'访问令牌无效，请用启动时显示的完整地址打开。'})
            with SETTINGS_LOCK:configured=bool(SETTINGS['google_key'])
            self.reply(200,{'version':'2.0','googleConfigured':configured,'c2pa':True,'exiftool':True,'brisque':True,'openaiConfigured':bool(SETTINGS['openai_key']),'sourceProvidersVersion':1,'externalUploadLimit':10*1024*1024})
        else:self.reply(404,{'error':'未找到页面。'})
    def do_POST(self):
        if not self.authorized():return self.reply(401,{'error':'访问令牌无效；请求未处理。'})
        path=urlsplit(self.path).path
        if path=='/api/generation/models':return self.generation_models()
        if path=='/api/generate':return self.generation()
        if path=='/api/settings':
            try:
                n=int(self.headers.get('Content-Length','0'))
                if not 0<n<=4096:return self.reply(413,{'error':'配置请求过大或缺少长度。'})
                data=json.loads(self.rfile.read(n))
                if not isinstance(data,dict) or not any(k in data for k in ('googleKey','openaiKey')):return self.reply(400,{'error':'缺少配置字段。'})
                updates={}
                for field,target in (('googleKey','google_key'),('openaiKey','openai_key')):
                    if field not in data:continue
                    if not isinstance(data[field],str):return self.reply(400,{'error':'密钥必须是文本。'})
                    key=data[field].strip()
                    if len(key)>512 or any(ord(c)<32 for c in key):return self.reply(400,{'error':'密钥格式不合法。'})
                    updates[target]=key
                with SETTINGS_LOCK:
                    SETTINGS.update(updates)
                    configured={'googleConfigured':bool(SETTINGS['google_key']),'openaiConfigured':bool(SETTINGS['openai_key'])}
                return self.reply(200,{'ok':True,**configured,'message':'密钥仅存于当前服务进程内存，重启后清除；只有勾选对应授权才向该平台发送图片。'})
            except Exception:return self.reply(400,{'error':'无法读取配置。'})
        if path!='/api/analyze':return self.reply(404,{'error':'未知接口。'})
        if self.headers.get('Transfer-Encoding'):return self.reply(400,{'error':'请提供 Content-Length，不接受分块上传。'})
        try:length=int(self.headers.get('Content-Length','0'))
        except ValueError:return self.reply(400,{'error':'文件长度无效。'})
        if not 24<=length<=MAX_FILE:return self.reply(413,{'error':'文件需在 24 字节到 40 MB 之间。'})
        if not ANALYSIS_LOCK.acquire(False):return self.reply(429,{'error':'服务正在分析其他图片，请稍后重试。'})
        try:
            with tempfile.TemporaryDirectory(prefix='tuji-image-') as temp:
                file=Path(temp)/'upload.bin';sha=hashlib.sha256()
                with file.open('wb') as stream:
                    left=length
                    while left:
                        block=self.rfile.read(min(left,65536))
                        if not block:raise ValueError('上传未完成。')
                        stream.write(block);sha.update(block);left-=len(block)
                name=unquote(self.headers.get('X-File-Name','image'))[:240]
                env=os.environ.copy();env.update({'OMP_NUM_THREADS':'1','OPENBLAS_NUM_THREADS':'1','VECLIB_MAXIMUM_THREADS':'1'})
                result=subprocess.run([sys.executable,str(ROOT/'analyzer.py'),str(file),'--name',name],stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=80,env=env)
                if result.returncode!=0:return self.reply(422,{'error':'图片解析失败，请检查 PNG/JPEG/静态 WebP 格式、文件完整性、40 MB / 32 百万像素 / 单边 16,384 的安全限制。'})
                if len(result.stdout)>8*1024*1024:return self.reply(422,{'error':'分析报告超过安全上限。'})
                report=json.loads(result.stdout)
                if report.get('error'):return self.reply(422,{'error':report['error']})
                report['sha256']=sha.hexdigest()
                from platform_sources import openai_check,platform_reports
                with SETTINGS_LOCK:openai_key=SETTINGS['openai_key']
                official=openai_check(file,openai_key,self.headers.get('X-Provenance-Consent')=='openai',report['file']['format'])
                report['officialChecks']={'openai':official,'google':{'status':'manual_required','summary':'Google SynthID本次未自动核验；需在Gemini官方登录复核。'}}
                from model_labels import identify
                report['modelLabels']=identify(report['metadata'],report['c2pa'],official)
                report['source']['candidates'].extend(official.get('candidates',[]))
                if official.get('candidates'):report['source']['summary']='官方验证检测到OpenAI支持的来源信号；所有其他文件线索仍列作候选，不能据此确认完整处理历史。'
                report['platformVerification']=platform_reports(report['metadata'],report['source']['candidates'],official)
                report['coverage']['watermark']='OpenAI：'+official['summary']+' Google：需官方网页复核。其他平台私有水印未接入。'
                if self.headers.get('X-External-Consent')=='google-web':report['network']=google_search(file)
                else:report['network']={'status':'not_requested','summary':'未授权外部搜图；图片仅在本机服务处理。','candidates':[]}
                report['source']['candidates'].extend(report['network'].get('candidates',[]))
                self.reply(200,report)
        except subprocess.TimeoutExpired:self.reply(504,{'error':'分析超过 80 秒，计算进程已终止，临时文件已删除。'})
        except (TimeoutError,socket.timeout):self.reply(408,{'error':'上传超时，临时文件已删除。'})
        except Exception:self.reply(422,{'error':'分析未完成，可能为损坏、超限或不受支持的文件；未视为阴性。'})
        finally:ANALYSIS_LOCK.release()

def main():
    parser=argparse.ArgumentParser();parser.add_argument('--host',default='0.0.0.0');parser.add_argument('--port',default=8917,type=int);args=parser.parse_args()
    server=LimitedServer((args.host,args.port),Handler)
    print(f'本机访问：http://127.0.0.1:{args.port}/#token={TOKEN}',flush=True)
    try:
        probe=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);probe.connect(('8.8.8.8',80));lan=probe.getsockname()[0];probe.close()
        print(f'局域网访问：http://{lan}:{args.port}/#token={TOKEN}',flush=True)
    except OSError:pass
    print('按 Ctrl+C 停止。访问令牌只对本次启动有效；不要公开分享完整链接。',flush=True)
    try:server.serve_forever()
    except KeyboardInterrupt:pass
    finally:server.server_close()
if __name__=='__main__':main()
