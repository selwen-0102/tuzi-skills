"""Explicit, bounded image-API playground. No automatic submits/retries/pollers.

Credentials live only in call-local variables. Output files contain returned
media bytes, never a fabricated model/source metadata assertion. Network calls
resolve/vet all DNS answers, pin one public IP for the TLS connection while
retaining the original TLS server name and certificate verification. Proxies,
redirects, retries and cross-origin credential propagation are disabled.
"""
from __future__ import annotations
import base64
import binascii
import contextlib
import copy
import io
import ipaddress
import json
from pathlib import Path
import re
import secrets
import socket
import time
from urllib.parse import urlsplit, urlunsplit, parse_qsl, quote, unquote
import xml.etree.ElementTree as ET

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPSConnection
from urllib3.connectionpool import HTTPSConnectionPool
from urllib3.util.connection import create_connection
from PIL import Image

MAX_JSON=32*1024*1024
MAX_MEDIA=40*1024*1024
MAX_IMAGES=4
MAX_TEXT=8192
DEADLINE=120
DOC='https://apius.tu-zi.com/docs/api/'


class GenerationError(ValueError):
    """Sanitized public error; never embed an upstream exception/body."""

    def __init__(self,message,diagnostics=None):
        super().__init__(message)
        self.media_url=None
        self.diagnostics={}
        if not isinstance(diagnostics,dict):return
        if diagnostics.get('phase') in ('response','download','input','validation'):
            self.diagnostics['phase']=diagnostics['phase']
        reasons={'empty_media','html_response','json_response','text_response','png_integrity',
                 'image_integrity','unsupported_type','unsupported_encoding','media_too_large',
                 'invalid_base64','http_error','network_error','timeout','invalid_media'}
        if diagnostics.get('reason') in reasons:self.diagnostics['reason']=diagnostics['reason']
        mime=_safe_mime(diagnostics.get('mime',''))
        if mime:self.diagnostics['mime']=mime
        size=diagnostics.get('bytes')
        if isinstance(size,int) and not isinstance(size,bool) and size>=0:self.diagnostics['bytes']=size


def _safe_mime(value,key=''):
    if not isinstance(value,str):return ''
    mime=value.split(';',1)[0].strip().lower()
    if len(mime)>80 or not re.fullmatch(r'[a-z0-9.+-]+/[a-z0-9.+-]+',mime):return ''
    if key and key.casefold() in mime.casefold():return ''
    if re.search(r'\bsk-[a-z0-9_-]{4,}',mime,re.I):return ''
    return mime


def _diagnostic_error(message,reason,phase='validation',mime='',size=0,key=''):
    return GenerationError(message,{'phase':phase,'reason':reason,
                                   'mime':_safe_mime(mime,key),'bytes':size})


def _check_encoding(response,phase='response',key=''):
    # requests.iter_content already decodes supported gzip/deflate encodings.
    # Do not mistake compressed br/zstd bytes for a malformed PNG when the
    # optional decoder is absent. No content snippets or raw headers escape.
    from urllib3.response import HTTPResponse
    supported={value.lower() for value in HTTPResponse.CONTENT_DECODERS}|{'identity'}
    encodings=response.headers.get('Content-Encoding','')
    if not isinstance(encodings,str):encodings='unknown'
    if any(token.strip().lower() not in supported for token in encodings.split(',') if token.strip()):
        raise _diagnostic_error('上游响应使用当前未支持的 HTTP 压缩编码，未得到可验证的图片字节。',
                                'unsupported_encoding',phase,response.headers.get('Content-Type',''),key=key)


def _recoverable_error(error,url,key='',mime='',size=0):
    """Attach a transient public result URL, never an API credential or raw body."""
    error.diagnostics['phase']='download'
    error.diagnostics.setdefault('reason','invalid_media')
    error.diagnostics.setdefault('bytes',max(0,int(size)))
    safe=_safe_mime(mime,key)
    if safe:error.diagnostics['mime']=safe
    try:_url(url,key,False)
    except Exception:return error
    error.media_url=url
    return error


def _item(id,name,path,body,doc,poll=None,multipart=False):
    d={'id':id,'name':name,'path':path,'body':body,'method':'POST','multipart':multipart,'doc':DOC+doc}
    if poll:d['pollPath']=poll
    return d


_CATALOG=[
 _item('images','OpenAI 图片生成','/v1/images/generations',{'model':'YOUR_MODEL','prompt':'A white ceramic cup'},'reference-relay-image-generation','/v1/images/generations/result?request_id={taskId}'),
 _item('edits','OpenAI 图片编辑（文件上传）','/v1/images/edits',{'model':'YOUR_MODEL','prompt':'Add a blue background'},'reference-relay-image-edit',multipart=True),
 _item('gemini','Gemini 原生图片','/v1beta/models/YOUR_MODEL:generateContent',{'contents':[{'parts':[{'text':'Draw a cat'}]}],'generationConfig':{'responseModalities':['TEXT','IMAGE']}},'reference-relay-gemini-image'),
 _item('seedream','豆包 Seedream 原生图片','/api/v3/images/generations',{'model':'doubao-seedream-5-5-261028','prompt':'一只坐在窗边的橘猫','size':'1K','response_format':'url','stream':False},'images'),
 _item('bfl','FLUX 3 原生异步图片','/flux/v1/flux-3-image',{'prompt':'A white ceramic cup'},'reference-relay-bfl-image','/flux/v1/get_result?id={taskId}'),
 _item('async','本站异步图片（仅支持此协议的图片模型）','/v1/videos',{'model':'YOUR_MODEL','prompt':'A white ceramic cup','response_format':'url'},'reference-relay-image-generation-async','/v1/videos/{taskId}'),
 _item('mj_imagine','Midjourney 绘图','/mj/submit/imagine',{'prompt':'A blue cat, clean illustration'},'reference-relay-midjourney','/mj/task/{taskId}/fetch'),
 _item('mj_upscale','Midjourney U1 按钮放大','/mj/submit/action',{'taskId':'YOUR_SOURCE_TASK_ID','customId':'COPY_U1_CUSTOM_ID_FROM_SOURCE_TASK'},'reference-relay-mj-button-upscale','/mj/task/{taskId}/fetch'),
 _item('mj_variation','Midjourney 高变化按钮','/mj/submit/action',{'taskId':'YOUR_TASK_ID','customId':'COPY_CUSTOM_ID_FROM_SOURCE_TASK_BUTTONS'},'reference-relay-midjourney-high-variation','/mj/task/{taskId}/fetch'),
 _item('mj_pan','Midjourney 扩图按钮','/mj/submit/action',{'taskId':'YOUR_TASK_ID','customId':'COPY_CUSTOM_ID_FROM_SOURCE_TASK_BUTTONS'},'reference-relay-midjourney-pan','/mj/task/{taskId}/fetch'),
 _item('chat','Chat 图片响应兼容','/v1/chat/completions',{'model':'YOUR_MODEL','messages':[{'role':'user','content':'Draw a cat'}],'stream':False},'reference-relay-openai'),
 _item('svg','Chat 生成安全 SVG 文本','/v1/chat/completions',{'model':'YOUR_MODEL','messages':[{'role':'user','content':'Return only a standalone safe SVG of a cat, no scripts, no external resources.'}],'stream':False},'reference-relay-openai'),
]
ALIASES={'image-generation':'images','openai-images':'images','image-edit':'edits','gemini-image':'gemini','bfl-image':'bfl','flux':'bfl','image-generation-async':'async','midjourney':'mj_imagine','mj-button-upscale':'mj_upscale','midjourney-high-variation':'mj_variation','midjourney-pan':'mj_pan','chat-completions':'chat'}


def catalog():
    result=copy.deepcopy(_CATALOG)
    for item in result:
        if item['id']=='seedream':
            item['doc']='https://apius.tu-zi.com/pricing'
            item['notes']='文档已公开，未发真实计费请求；拆图须显式 max_images 2–4，单次最多 4 张。'
    return result


def _scrub(value,key='',limit=MAX_TEXT):
    s=str(value)
    if key:s=s.replace(key,'[REDACTED]')
    s=re.sub(r'\bsk-[A-Za-z0-9_\-]{4,}', '[REDACTED]',s)
    s=re.sub(r'(?i)(bearer\s+)[A-Za-z0-9._~+/=\-]+',r'\1[REDACTED]',s)
    s=re.sub(r'(?i)((?:api[_-]?key|authorization|access[_-]?token)\s*[=:]\s*)[^\s,;"<>]+',r'\1[REDACTED]',s)
    # API text may echo signed media URLs; these do not belong in public text/logs.
    s=re.sub(r'https?://[^\s<>"\x27]+', '[外部链接已省略]',s)
    return s.encode('utf-8')[:limit].decode('utf-8','ignore')


def _url(url,key='',endpoint=True):
    if not isinstance(url,str) or len(url)>8192 or re.search(r'[\x00-\x20\x7f\\]',url):
        raise GenerationError('URL 格式无效。')
    try:p=urlsplit(url);port=p.port
    except ValueError:raise GenerationError('URL 格式无效。') from None
    if p.scheme!='https' or not p.hostname or p.username is not None or p.password is not None or p.fragment:
        raise GenerationError('仅允许无账号密码、无片段的公网 HTTPS URL。')
    if port not in (None,443):raise GenerationError('仅允许 HTTPS 443 端口。')
    if key and (key in url or key in unquote(url) or quote(key,safe='') in url):
        raise GenerationError('禁止在 URL 中放置调用密钥。')
    if re.search(r'\bsk-[A-Za-z0-9_\-]{4,}',url):raise GenerationError('禁止在 URL 中放置调用密钥。')
    try:pairs=parse_qsl(p.query,keep_blank_values=True,max_num_fields=50)
    except ValueError:raise GenerationError('URL 查询参数无效。') from None
    if endpoint and any(re.search(r'key|token|secret|password|authorization|credential|signature',k,re.I) for k,v in pairs):
        raise GenerationError('接口 URL 不接受密钥／认证查询参数，请使用鉴权请求头。')
    host=p.hostname.rstrip('.').encode('idna').decode('ascii')
    if host.lower()=='localhost' or host.lower().endswith(('.localhost','.local','.internal','.home','.lan')):
        raise GenerationError('禁止访问本地或私有网络。')
    try:
        answers=socket.getaddrinfo(host,443,type=socket.SOCK_STREAM)
    except (OSError,UnicodeError):raise GenerationError('公网域名解析失败。') from None
    ips=[]
    for answer in answers:
        try:ip=ipaddress.ip_address(answer[4][0])
        except ValueError:raise GenerationError('DNS 地址无效。') from None
        transition = isinstance(ip,ipaddress.IPv6Address) and (ip in ipaddress.ip_network('64:ff9b::/96') or ip in ipaddress.ip_network('64:ff9b:1::/48') or ip.sixtofour is not None or ip.teredo is not None)
        if transition or not ip.is_global or (getattr(ip,'ipv4_mapped',None) and not ip.ipv4_mapped.is_global):
            raise GenerationError('DNS 包含非公网地址，已拒绝请求。')
        ips.append(str(ip))
    if not ips:raise GenerationError('公网域名没有可连接地址。')
    return p,ips[0]


class _PinnedAdapter(HTTPAdapter):
    def __init__(self,host,ip):
        self.pinned_host=host
        pinned_ip=ip
        class Connection(HTTPSConnection):
            def _new_conn(self):
                # Destination is numeric vetted IP: DNS cannot rebind between vet and connect.
                return create_connection((pinned_ip,self.port),timeout=self.timeout,
                                         source_address=self.source_address,socket_options=self.socket_options)
        class Pool(HTTPSConnectionPool):
            ConnectionCls=Connection
        self.pool=Pool(host,port=443,maxsize=1,block=True)
        super().__init__(max_retries=0,pool_connections=1,pool_maxsize=1)

    def get_connection_with_tls_context(self,request,verify,proxies=None,cert=None):
        if urlsplit(request.url).hostname.rstrip('.')!=self.pinned_host:
            raise GenerationError('连接目标与已校验主机不一致。')
        return self.pool

    def get_connection(self,url,proxies=None):
        if urlsplit(url).hostname.rstrip('.')!=self.pinned_host:
            raise GenerationError('连接目标与已校验主机不一致。')
        return self.pool

    def close(self):
        self.pool.close()
        super().close()


@contextlib.contextmanager
def _request(method,url,headers,data,deadline,endpoint=True,key=''):
    p,ip=_url(url,key,endpoint)
    remaining=deadline-time.monotonic()
    if remaining<=0:raise GenerationError('调用已超过总时限。')
    session=requests.Session();session.trust_env=False
    adapter=_PinnedAdapter(p.hostname.rstrip('.').encode('idna').decode('ascii'),ip)
    session.mount('https://',adapter)
    response=None
    try:
        response=session.request(method,url,headers=headers,data=data,stream=True,
                                 timeout=(min(10,remaining),min(110,remaining)),allow_redirects=False,
                                 verify=True,proxies={})
        if 300<=response.status_code<400:raise GenerationError('上游返回重定向，已拒绝转发认证信息。')
        if not 200<=response.status_code<300:
            raise _diagnostic_error('上游 HTTP '+str(response.status_code)+'，未展示错误正文。',
                                    'http_error','response' if endpoint else 'download',
                                    response.headers.get('Content-Type',''),key=key)
        yield response
    except GenerationError:raise
    except requests.Timeout:raise _diagnostic_error('上游请求超时；未自动重新提交。','timeout','response' if endpoint else 'download') from None
    except requests.RequestException:raise _diagnostic_error('上游网络或 TLS 错误；未展示原始异常。','network_error','response' if endpoint else 'download') from None
    finally:
        if response is not None:response.close()
        session.close()


def _read_response(response,limit,deadline):
    raw_length=response.headers.get('Content-Length','')
    if raw_length.isdigit() and int(raw_length)>limit:raise GenerationError('上游响应超过大小限制。')
    out=bytearray()
    for chunk in response.iter_content(65536):
        if time.monotonic()>deadline:raise GenerationError('调用已超过总时限。')
        if chunk:
            if len(out)+len(chunk)>limit:raise GenerationError('上游响应超过大小限制。')
            out.extend(chunk)
    return out


def _decode64(data,max_bytes=MAX_MEDIA):
    if not isinstance(data,str):raise _diagnostic_error('图片 Base64 字段无效。','invalid_base64','response')
    if len(data)>((max_bytes+2)//3)*4+2048:raise _diagnostic_error('图片 Base64 超过大小限制。','media_too_large','response')
    try:
        decoded=base64.b64decode(re.sub(r'\s+','',data),validate=True)
        if len(decoded)>max_bytes:raise _diagnostic_error('图片 Base64 解码结果超过大小限制。','media_too_large','response',size=len(decoded))
        return decoded
    except GenerationError:raise
    except (ValueError,binascii.Error):raise _diagnostic_error('图片 Base64 无效。','invalid_base64','response') from None


def _safe_svg(raw):
    if len(raw)>2*1024*1024:raise GenerationError('SVG 超过 2 MB 上限。')
    try:text=bytes(raw).decode('utf-8-sig')
    except UnicodeError:raise GenerationError('SVG 必须为 UTF-8。') from None
    if re.search(r'<!DOCTYPE|<!ENTITY|<\?xml-stylesheet|url\s*\(|(?:java|vb)script\s*:|data\s*:',text,re.I):
        raise GenerationError('SVG 含不允许的活动内容或外部资源。')
    try:root=ET.fromstring(text)
    except ET.ParseError:raise GenerationError('SVG XML 格式无效。') from None
    tags={'svg','g','path','rect','circle','ellipse','line','polyline','polygon','text','tspan','title','desc','defs','linearGradient','radialGradient','stop','clipPath','mask'}
    attrs={'xmlns','id','width','height','viewBox','x','y','x1','x2','y1','y2','cx','cy','r','rx','ry','d','points','fill','stroke','stroke-width','stroke-linecap','stroke-linejoin','stroke-miterlimit','stroke-dasharray','stroke-dashoffset','opacity','fill-opacity','stroke-opacity','fill-rule','clip-rule','transform','font-family','font-size','font-weight','text-anchor','dominant-baseline','offset','stop-color','stop-opacity','gradientUnits','gradientTransform','spreadMethod','preserveAspectRatio','version'}
    if root.tag not in ('svg','{http://www.w3.org/2000/svg}svg'):raise GenerationError('不是独立 SVG 文档。')
    count=0
    for el in root.iter():
        count+=1
        if count>10000:raise GenerationError('SVG 节点超过安全上限。')
        if el.tag.startswith('{') and not el.tag.startswith('{http://www.w3.org/2000/svg}'):
            raise GenerationError('SVG 使用了不支持的命名空间。')
        if el.tag.rsplit('}',1)[-1] not in tags:raise GenerationError('SVG 含不允许的元素。')
        for k,v in el.attrib.items():
            if k not in attrs or re.search(r'(?i)(?:https?:|//|url\s*\(|javascript:|data:)',v):
                raise GenerationError('SVG 含不允许的属性或外部引用。')
    return text.encode('utf-8')


class _Multipart:
    """Known-length iterable; streams saved input file rather than requests.files buffering."""
    def __init__(self,body,path,mime):
        self.boundary='tuji-'+secrets.token_hex(20);self.path=path
        self.parts=[]
        for name,value in body.items():
            if name in ('image','mask') or value is None:continue
            if not re.fullmatch(r'[A-Za-z0-9_\[\]-]{1,100}',str(name)):
                raise GenerationError('Multipart 字段名无效。')
            text=json.dumps(value,ensure_ascii=False) if isinstance(value,(dict,list,bool)) else str(value)
            self.parts.append((f'--{self.boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'+text+'\r\n').encode())
        self.file_head=(f'--{self.boundary}\r\nContent-Disposition: form-data; name="image"; filename="input{path.suffix}"\r\nContent-Type: {mime}\r\n\r\n').encode()
        self.tail=f'\r\n--{self.boundary}--\r\n'.encode()
        self.length=sum(map(len,self.parts))+len(self.file_head)+path.stat().st_size+len(self.tail)
    def __len__(self):return self.length
    def __iter__(self):
        yield from self.parts
        yield self.file_head
        with self.path.open('rb') as stream:
            while chunk:=stream.read(65536):yield chunk
        yield self.tail


def _write_media(path,chunks,key,limit,deadline):
    """Bounded copy; reject credential echoes before writing the containing chunk."""
    secret=key.encode('utf-8') if key else b''
    tail=b'';size=0
    with path.open('xb') as output:
        for chunk in chunks:
            if time.monotonic()>deadline:raise _diagnostic_error('调用已超过总时限。','timeout',size=size)
            if not chunk:continue
            size+=len(chunk)
            if size>limit:raise _diagnostic_error('图片总量超过 40 MB。','media_too_large',size=size)
            if secret and secret in tail+chunk:
                raise GenerationError('返回媒体含敏感凭证回显，已拒绝保存。')
            output.write(chunk)
            if secret:tail=bytes((tail+chunk)[-(len(secret)-1):]) if len(secret)>1 else b''
    return size


def _validate_media(path,mime='',key=''):
    size=path.stat().st_size
    head=path.open('rb')
    with head:first=head.read(1024)
    if not first:
        raise _diagnostic_error('返回文件为空，未得到图片字节。','empty_media',mime=mime,size=size,key=key)
    stripped=first.lstrip(b'\xef\xbb\xbf \r\n\t')
    if re.match(br'(?:<!doctype\s+html\b|<html\b|<head\b|<body\b)',stripped,re.I):
        raise _diagnostic_error('图片下载返回了 HTML 网页，可能是访问限制或结果页面，未得到原图。',
                                'html_response',mime=mime,size=size,key=key)
    if stripped.startswith((b'{',b'[')):
        raise _diagnostic_error('图片下载返回了 JSON，而不是图片文件；未递归访问其中的链接。',
                                'json_response',mime=mime,size=size,key=key)
    if first.startswith((b'\x1f\x8b',b'\x28\xb5\x2f\xfd')):
        raise _diagnostic_error('返回的是压缩数据而非图片字节，请检查结果下载服务的压缩标头。',
                                'unsupported_encoding',mime=mime,size=size,key=key)
    if re.match(br'<svg\b',stripped,re.I) or (stripped.startswith(b'<?xml') and re.search(br'<svg\b',stripped,re.I)):
        raw=path.read_bytes();safe=_safe_svg(raw);path.write_bytes(safe)
        return 'image/svg+xml','.svg'
    is_png=first.startswith(b'\x89PNG\r\n\x1a\n')
    known_magic=is_png or first.startswith((b'\xff\xd8\xff',b'GIF87a',b'GIF89a',b'II*\0',b'MM\0*',b'BM')) or (first.startswith(b'RIFF') and first[8:12]==b'WEBP')
    if not known_magic:
        if first[4:8]==b'ftyp' and first[8:12] in (b'heic',b'heix',b'hevc',b'hevx',b'mif1',b'msf1'):
            raise _diagnostic_error('返回图片为当前未支持的 HEIF／HEIC 格式。',
                                    'unsupported_type',mime=mime,size=size,key=key)
        if first.startswith((b'%PDF-',b'\x00\x00\x01\x00')):
            raise _diagnostic_error('返回文件类型当前不支持图片校验。','unsupported_type',mime=mime,size=size,key=key)
        try:text=first.decode('utf-8')
        except UnicodeError:text=''
        if text and sum(ch.isprintable() or ch.isspace() for ch in text)/len(text)>.95:
            raise _diagnostic_error('图片下载返回了文本，而不是可验证的图片文件。',
                                    'text_response',mime=mime,size=size,key=key)
    try:
        with Image.open(path) as image:
            fmt=image.format
            if image.width*image.height>64_000_000:raise GenerationError('输出图片超过 64 百万像素校验上限。')
            image.verify()
    except GenerationError:raise
    except Exception:
        if is_png:
            raise _diagnostic_error('PNG 完整性校验失败，可能文件截断或校验码异常；未重编码或修改原图。',
                                    'png_integrity',mime=mime,size=size,key=key) from None
        if known_magic:
            raise _diagnostic_error('图片完整性校验失败，可能文件截断或数据损坏。',
                                    'image_integrity',mime=mime,size=size,key=key) from None
        raise _diagnostic_error('返回内容不是当前可验证的图片文件，格式可能不支持或内容已损坏。',
                                'invalid_media',mime=mime,size=size,key=key) from None
    mapping={'PNG':('image/png','.png'),'JPEG':('image/jpeg','.jpg'),'WEBP':('image/webp','.webp'),'GIF':('image/gif','.gif'),'TIFF':('image/tiff','.tif'),'BMP':('image/bmp','.bmp'),'AVIF':('image/avif','.avif')}
    if fmt not in mapping:raise _diagnostic_error('返回图片格式不在当前允许列表。','unsupported_type',mime=mime,size=size,key=key)
    return mapping[fmt]


def _extract(data,protocol,preserve_entries=False):
    """Only documented output-bearing fields; never recursively follow prompt/input URLs."""
    images=[];texts=[];visited_records=set();record_references=[]
    def add_image(value,mime=''):
        if isinstance(value,str) and value:images.append((value,mime))
    def block(part):
        if not isinstance(part,dict):return
        if isinstance(part.get('text'),str):texts.append(part['text'])
        inline=part.get('inlineData') or part.get('inline_data')
        if isinstance(inline,dict):
            mime=inline.get('mimeType') or inline.get('mime_type') or ''
            if not isinstance(mime,str) or not mime.startswith('image/'):
                raise GenerationError('Gemini inlineData 不是图片 MIME。')
            if inline.get('data'):images.append(('base64:'+inline['data'],mime))
        filedata=part.get('fileData') or part.get('file_data')
        if isinstance(filedata,dict):add_image(filedata.get('fileUri') or filedata.get('file_uri'),filedata.get('mimeType') or filedata.get('mime_type') or '')
        value=part.get('image_url')
        if isinstance(value,dict):value=value.get('url')
        add_image(value)
        if part.get('type') in ('image','output_image'):
            add_image(part.get('url'))
    def fields(obj):
        if not isinstance(obj,dict):return
        if id(obj) in visited_records:return
        visited_records.add(id(obj));record_references.append(obj)
        inline=[]
        for k in ('b64_json','base64'):
            if isinstance(obj.get(k),str) and obj[k]:inline.append(obj[k])
        if inline:
            # These are alternative representations of ONE record, not extra
            # images. Try local Base64 representations only; never turn an
            # invalid inline result into an automatic network fallback.
            for value in inline:
                try:_decode64(value)
                except GenerationError:continue
                images.append(('base64:'+value,''));return
            raise _diagnostic_error('图片记录中的内嵌 Base64 无效，未自动改用 URL 下载。',
                                    'invalid_base64','response')
        for k in ('url','imageUrl','image_url','sample'):
            v=obj.get(k)
            if isinstance(v,dict):v=v.get('url')
            if isinstance(v,str) and v:add_image(v);return
    payload=data.get('data')
    if isinstance(payload,list):
        for item in payload:
            fields(item) if isinstance(item,dict) else add_image(item)
    elif isinstance(payload,dict):fields(payload)
    fields({k:data[k] for k in ('imageUrl','image_url','b64_json') if k in data})
    result=data.get('result')
    if isinstance(result,dict):
        fields(result)
        for item in result.get('images',[]) if isinstance(result.get('images'),list) else []:
            fields(item) if isinstance(item,dict) else add_image(item)
    for obj in (data,payload if isinstance(payload,dict) else {}):
        if isinstance(obj.get('result'),dict):fields(obj['result'])
        for item in obj.get('images',[]) if isinstance(obj.get('images'),list) else []:
            fields(item) if isinstance(item,dict) else add_image(item)
        output=obj.get('output')
        if isinstance(output,str):add_image(output)
        if isinstance(output,list):
            for item in output:fields(item) if isinstance(item,dict) else add_image(item)
    for candidate in data.get('candidates',[]) if isinstance(data.get('candidates'),list) else []:
        if isinstance(candidate,dict):
            for part in (candidate.get('content') or {}).get('parts',[]):block(part)
    for choice in data.get('choices',[]) if isinstance(data.get('choices'),list) else []:
        if not isinstance(choice,dict):continue
        message=choice.get('message') or {}
        content=message.get('content')
        if isinstance(content,str):texts.append(content)
        elif isinstance(content,list):
            for part in content:block(part)
        for image in message.get('images',[]) if isinstance(message.get('images'),list) else []:
            block(image) if isinstance(image,dict) else add_image(image)
    for k in ('text','output_text'):
        if isinstance(data.get(k),str):texts.append(data[k])
    # Common chat providers return markdown image links. Only image syntax, not arbitrary hyperlinks.
    for text in texts:
        for url in re.findall(r'!\[[^\]]*\]\((https://[^\s)]+|data:image/[^\s)]+)\)',text):add_image(url)
    # Distinct data records (including layers sharing one URL) stay distinct.
    # The same result object can be visited by multiple supported wrappers;
    # visited_records above prevents that internal traversal from duplicating it.
    return images,texts


def _poll_url(p,protocol,task_id):
    if not isinstance(task_id,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,256}',task_id) or '..' in task_id:
        raise GenerationError('任务 ID 无效；只接受上游返回的任务 ID。')
    id=quote(task_id,safe='')
    if protocol=='bfl':path='/flux/v1/get_result';query='id='+id
    elif protocol=='async':path='/v1/videos/'+id;query=''
    elif protocol=='images':path='/v1/images/generations/result';query='request_id='+id
    elif protocol.startswith('mj_'):
        match=re.match(r'^(/(?:fast|relax|turbo))?/mj/',p.path)
        if not match:raise GenerationError('MJ 查询需要保留原提交的模式路径。')
        path=(match.group(1) or '')+'/mj/task/'+id+'/fetch';query=''
    else:raise GenerationError('此协议没有公开任务查询路径。')
    return urlunsplit(('https',p.netloc,path,query,''))


def _buttons(task,key):
    values=[]
    for button in task.get('buttons',[]) if isinstance(task.get('buttons'),list) else []:
        if isinstance(button,dict):values.append({k:_scrub(button[k],key,600) for k in ('label','customId') if isinstance(button.get(k),str)})
    return values[:30]


def _save_value(value,mime_hint,path,key,limit,deadline,direct=None):
    remote=not value.startswith(('direct:','base64:','svg:','data:'))
    try:
        if value=='direct:':_write_media(path,(direct,),key,limit,deadline)
        elif value.startswith('base64:'):_write_media(path,(_decode64(value[7:],limit),),key,limit,deadline)
        elif value.startswith('svg:'):_write_media(path,(_safe_svg(value[4:].encode('utf-8')),),key,limit,deadline)
        elif value.startswith('data:'):
            match=re.fullmatch(r'data:(image/[A-Za-z0-9.+-]+);base64,([\s\S]+)',value)
            if not match:raise GenerationError('不支持该图片 data URI。')
            mime_hint=match.group(1)
            _write_media(path,(_decode64(match.group(2),limit),),key,limit,deadline)
        else:
            # Only this GET can recover a failed result download; it never
            # carries the API credential and never repeats generation.
            with _request('GET',value,{'Accept':'image/*','User-Agent':'Tuji-Image-Download/1.0'},None,deadline,False,key) as result:
                mime_hint=result.headers.get('Content-Type','').split(';')[0].lower()
                _check_encoding(result,'download',key)
                _write_media(path,result.iter_content(65536),key,limit,deadline)
        return _validate_media(path,mime_hint,key)
    except GenerationError as error:
        if remote:
            size=path.stat().st_size if path.exists() else 0
            _recoverable_error(error,value,key,mime_hint,size)
        raise


def _download_existing(url,workdir):
    """Explicit, one-GET recovery. No config Key is read or sent here."""
    deadline=time.monotonic()+DEADLINE
    _url(url,'',False)
    path=workdir/('downloaded-'+secrets.token_hex(16)+'.part')
    paths=[path]
    try:
        actual,extension=_save_value(url,'',path,'',MAX_MEDIA,deadline)
        final=path.with_suffix(extension);path.replace(final);paths[-1]=final
        message='仅重新下载已有结果，未提交生成。'
        if actual not in ('image/png','image/jpeg','image/webp'):
            message+=' 此格式可下载；现有取证检测仅支持 PNG、JPEG、WebP。'
        return {'kind':'image','images':[{'path':final,'mime':actual,'extension':extension,'sourceUrl':url}],
                'text':'','responseModel':'','message':message}
    except GenerationError:
        for item in paths:item.unlink(missing_ok=True)
        raise
    except Exception:
        size=path.stat().st_size if path.exists() else 0
        error=_diagnostic_error('已有结果下载失败，未重新提交生成。','network_error','download',size=size)
        _recoverable_error(error,url,'',size=size)
        for item in paths:item.unlink(missing_ok=True)
        raise error from None


def call(config,workdir):
    """One explicit submit OR one explicit poll. Returned paths belong to workdir."""
    workdir=Path(workdir).resolve();workdir.mkdir(parents=True,exist_ok=True)
    created=[];key=''
    try:
        if not isinstance(config,dict):raise GenerationError('调用配置必须为对象。')
        if config.get('action')=='download':
            return _download_existing(config.get('url'),workdir)
        key=config.get('key') or ''
        if not isinstance(key,str) or len(key)>4096 or re.search(r'[\r\n\x00]',key):raise GenerationError('密钥格式无效。')
        protocol=ALIASES.get(config.get('protocol'),config.get('protocol'))
        if protocol not in {x['id'] for x in _CATALOG}:raise GenerationError('未知图片协议，请选择公开模板。')
        url=config.get('url');p,_=_url(url,key,True)
        action=config.get('action','submit')
        if action not in ('submit','poll'):raise GenerationError('未知调用动作。')
        method=str(config.get('method','POST')).upper()
        if method not in ('POST','GET'):raise GenerationError('只允许 POST 或 GET。')
        body=config.get('body',{})
        if not isinstance(body,dict):raise GenerationError('请求正文必须为 JSON 对象。')
        if protocol=='edits' and ('mask' in body or config.get('mask') is not None):
            raise GenerationError('当前编辑测试只支持单图；mask 尚未支持，请移除 mask。')
        # Preflight limits before a potentially billable submission, not after generation.
        counts=[body[field] for field in ('n','num_images','num_outputs','batch_size') if field in body and body[field] is not None]
        generation_options=body.get('generationConfig') or body.get('generation_config')
        if isinstance(generation_options,dict):
            counts.extend(generation_options[field] for field in ('candidateCount','candidate_count') if field in generation_options and generation_options[field] is not None)
        for count in counts:
            if isinstance(count,bool) or not isinstance(count,int) or not 1<=count<=MAX_IMAGES:
                raise GenerationError('单次图片数量必须是 1–4 的整数，请调低请求图片数量。')
        options=body.get('layer_decomposition_options')
        if body.get('layer_decomposition') or options is not None:
            maximum=options.get('max_images') if isinstance(options,dict) else None
            if not isinstance(maximum,int) or isinstance(maximum,bool) or not 2<=maximum<=MAX_IMAGES:
                raise GenerationError('拆图默认可能生成 30 张；本工具必须显式设置 layer_decomposition_options.max_images 为 2–4。')
        if protocol=='seedream' and body.get('stream') not in (None,False):
            raise GenerationError('Seedream 原生图片当前仅支持非流式请求。')
        if action=='poll':url=_poll_url(p,protocol,config.get('taskId'));method='GET';body={}
        elif method!='POST':raise GenerationError('生成请求只允许显式 POST；查询请使用 poll。')
        auth=config.get('auth','bearer')
        if auth not in ('bearer','x-goog-api-key','x-key','none'):raise GenerationError('鉴权类型无效。')
        if auth!='none' and not key:raise GenerationError('请填写调用密钥。')
        headers={'Accept':'application/json, image/*','User-Agent':'Tuji-Image-Playground/1.0'}
        if auth=='bearer':headers['Authorization']='Bearer '+key
        elif auth!='none':headers[auth]=key
        deadline=time.monotonic()+DEADLINE;data=None
        if method=='POST' and protocol=='edits':
            image=config.get('image')
            if not isinstance(image,dict):raise GenerationError('图片编辑需要上传原始文件。')
            raw=_decode64(image.get('data'),8*1024*1024)
            temp=workdir/('input-'+secrets.token_hex(12)+'.upload');created.append(temp);_write_media(temp,(raw,),key,MAX_MEDIA,deadline);del raw
            try:mime,ext=_validate_media(temp,str(image.get('mime','')),key)
            except GenerationError as error:
                error.diagnostics['phase']='input'
                raise
            if mime not in ('image/png','image/jpeg','image/webp'):raise GenerationError('编辑输入只支持 PNG、JPEG、WebP。')
            named=temp.with_suffix(ext);temp.replace(named);created[-1]=named
            data=_Multipart(body,named,mime)
            if len(data)>MAX_MEDIA:raise GenerationError('上传正文超过 40 MB。')
            headers['Content-Type']='multipart/form-data; boundary='+data.boundary
            headers['Content-Length']=str(len(data))
        elif method=='POST':
            try:data=json.dumps(body,ensure_ascii=False,allow_nan=False).encode('utf-8')
            except (ValueError,TypeError):raise GenerationError('请求 JSON 无效。') from None
            if len(data)>MAX_JSON:raise GenerationError('请求 JSON 超过 32 MB。')
            headers['Content-Type']='application/json'
        with _request(method,url,headers,data,deadline,True,key) as response:
            _check_encoding(response,'response',key)
            mime=response.headers.get('Content-Type','').split(';')[0].lower()
            if mime.startswith('image/'):
                payload=None;direct=_read_response(response,MAX_MEDIA,deadline)
            else:
                raw=_read_response(response,MAX_JSON,deadline)
                try:payload=json.loads(raw)
                except (ValueError,UnicodeError):raise GenerationError('上游未返回有效 JSON／图片；未展示原始正文。') from None
                if not isinstance(payload,dict):raise GenerationError('上游 JSON 结构不受支持。')
        # Input file never remains as a reported generated file.
        for path in created:path.unlink(missing_ok=True)
        created.clear()
        model=_scrub(payload.get('model',''),key,200) if payload else ''
        if payload:
            task=payload.get('data') if isinstance(payload.get('data'),dict) else payload
            status=str(task.get('status') or task.get('task_status') or '').lower()
            code=payload.get('code')
            if (isinstance(code,(int,float)) and not isinstance(code,bool) and (code<0 or code>=400)) or code is False:
                raise GenerationError('上游返回业务失败状态码；未展示错误正文。')
            if payload.get('success') is False or payload.get('error') or task.get('error') or status in ('error','failed','failure','cancelled','canceled','rejected'):
                raise GenerationError('上游返回业务失败；未展示可能包含敏感信息的错误正文。')
            if protocol.startswith('mj_') and action=='submit' and payload.get('code') not in (1,21,22):
                raise GenerationError('MJ 提交未受理；未自动重复提交。')
            images,texts=_extract(payload,protocol,preserve_entries=(protocol=='seedream' or bool(body.get('layer_decomposition'))))
            # Async task previews must never count as a completed generated image.
            if protocol in ('bfl','async') or protocol.startswith('mj_'):
                terminal={'ready'} if protocol=='bfl' else {'success'} if protocol.startswith('mj_') else {'completed','complete','succeeded','success','ready'}
                if status not in terminal:images=[]
        else:task={};status='';images=[('direct:','')];texts=[]
        if len(images)>MAX_IMAGES:raise GenerationError('返回图片超过 4 张，请调低请求数量。')
        joined='\n'.join(texts)
        if not images and protocol in ('chat','svg','gemini','images','edits','seedream') and '<svg' in joined:
            candidate=re.search(r'<svg\b[\s\S]*?</svg\s*>',joined,re.I)
            if candidate:images=[('svg:'+candidate.group(0),'image/svg+xml')]
        saved=[];total=0
        for value,mime_hint in images:
            path=workdir/('generated-'+secrets.token_hex(16)+'.part');created.append(path)
            actual,extension=_save_value(value,mime_hint,path,key,MAX_MEDIA-total,deadline,direct if value=='direct:' else None)
            total+=path.stat().st_size
            if total>MAX_MEDIA:raise GenerationError('图片总量超过 40 MB。')
            final=path.with_suffix(extension);path.replace(final);created[-1]=final
            # Preserve only an upstream URL that was actually downloaded and
            # validated above. Inline/base64/direct outputs have no source URL.
            source_url=value if not value.startswith(('direct:','base64:','svg:','data:')) else ''
            saved.append({'path':final,'mime':actual,'extension':extension,'sourceUrl':source_url})
        safe_text=_scrub(joined,key)
        if saved:
            message='PNG／JPEG／WebP 等位图保留原始返回字节，未注入请求模型元数据。'
            if any(x['mime']=='image/svg+xml' for x in saved):message+=' SVG 从返回文本提取或校验后以 UTF-8 保存，可能去除 BOM；不作为原图凭证取证。'
            if any(x['mime'] not in ('image/png','image/jpeg','image/webp') for x in saved):message+=' SVG／其他格式可下载；现有来源与超分检测仅支持 PNG、JPEG、WebP。'
            return {'kind':'image','images':saved,'text':safe_text,'responseModel':model,'buttons':_buttons(task,key),'message':message}
        task_id=None
        if payload:
            if protocol.startswith('mj_') and action=='submit':task_id=payload.get('result')
            else:task_id=task.get('id') or task.get('task_id') or task.get('taskId') or task.get('request_id') or payload.get('request_id')
            if not task_id and action=='poll':task_id=config.get('taskId')
        if task_id is not None and protocol in ('images','bfl','async','mj_imagine','mj_upscale','mj_variation','mj_pan'):
            task_id=str(task_id)
            if _scrub(task_id,key,300)!=task_id:raise GenerationError('任务 ID 含敏感回显，已拒绝返回。')
            _poll_url(p,protocol,task_id)  # validate before exposing ID / enabling UI poll
            if status in ('completed','complete','succeeded','success','ready'):
                raise GenerationError('任务声称完成但未找到有效图片；不能报告生成成功。')
            buttons=_buttons(task,key)
            return {'kind':'task','images':[],'taskId':task_id,'taskStatus':_scrub(status or 'accepted',key,100),'responseModel':model,'buttons':buttons[:30],'message':'仅已受理／仍在处理，尚未生成成功；请显式查询，不要重复提交。'}
        if safe_text:return {'kind':'text','images':[],'text':safe_text,'responseModel':model,'message':'仅返回文字，没有有效图片，不能认定绘图成功。'}
        raise GenerationError('响应没有有效图片、可查询任务或文本，不能认定生成成功。')
    except GenerationError:
        for path in created:path.unlink(missing_ok=True)
        raise
    except Exception:
        for path in created:path.unlink(missing_ok=True)
        raise GenerationError('调用或响应处理失败；未展示原始异常，未自动重新提交。') from None

# Read-only model directory discovery is deliberately independent of submission.
# A directory failure never triggers a probe to a second endpoint or generation.
MODEL_JSON_LIMIT=4*1024*1024
MODEL_COUNT_LIMIT=2000
MODEL_DEADLINE=20


def derive_base(url):
    """Normalize a user base or an existing known endpoint, without doing I/O.

    '/v1' and known endpoint suffixes are removed exactly once. An existing
    gateway prefix (e.g. '/gateway/v1') is preserved as '/gateway'. This helper
    only normalizes syntax; callers must use _url/_request for public-IP checks.
    Query credentials are never silently dropped into a normalized URL.
    """
    if not isinstance(url,str) or len(url)>8192 or re.search(r'[\x00-\x20\x7f\\]',url):
        raise GenerationError('供应商地址格式无效。')
    try:
        parsed=urlsplit(url)
        if parsed.scheme!='https' or not parsed.hostname or parsed.username is not None or parsed.password is not None or parsed.fragment or parsed.query or parsed.port not in (None,443):
            raise GenerationError('供应商地址须为无认证查询参数的公网 HTTPS 地址。')
    except ValueError:raise GenerationError('供应商地址格式无效。') from None
    path=parsed.path.rstrip('/')
    if re.search(r'%(?:2f|5c|2e)|(?:^|/)\.\.?(/|$)',path,re.I):
        raise GenerationError('供应商地址包含不允许的路径片段。')
    endpoint_suffixes={item['path'] for item in _CATALOG if 'YOUR_MODEL' not in item['path']}
    endpoint_suffixes.update(('/v1/models','/v1beta/models','/v1/responses','/flux/v1/get_result','/v1/images/generations/result'))
    mj=re.search(r'/(?:fast/|relax/|turbo/)?mj/(?:submit/(?:imagine|action)|task/[^/]+/fetch)$',path)
    matched=bool(mj)
    if mj:path=path[:mj.start()]
    if not matched:
        for suffix in sorted(endpoint_suffixes,key=len,reverse=True):
            if path.endswith(suffix):
                path=path[:-len(suffix)];matched=True;break
    if not matched:
        native=re.search(r'/v1beta/models/[^/]+:(?:generateContent|streamGenerateContent)$',path)
        if native:path=path[:native.start()];matched=True
    if not matched:
        mj=re.search(r'/(?:fast/|relax/|turbo/)?mj/(?:submit/(?:imagine|action)|task/[^/]+/fetch)$',path)
        if mj:path=path[:mj.start()];matched=True
    if not matched:
        for version in ('/v1beta','/v1'):
            if path.endswith(version):path=path[:-len(version)];break
    host=parsed.hostname.rstrip('.').encode('idna').decode('ascii')
    netloc='['+host+']' if ':' in host else host
    return urlunsplit(('https',netloc,path.rstrip('/'),'',''))


def _model_protocol_ids(record):
    """Translate explicit protocol metadata into catalog IDs; no model-name guessing."""
    allowed={item['id'] for item in _CATALOG}
    path_ids={item['path']:item['id'] for item in _CATALOG}
    # Shared paths cannot distinguish action variants / SVG; retain the generic
    # documented transport instead of inventing a specialized operation.
    path_ids['/v1/chat/completions']='chat'
    path_ids.pop('/mj/submit/action',None)  # Generic action path does not identify U1 vs pan vs variation.
    aliases={**ALIASES,'openai-chat':'chat','openai_chat':'chat','chat/completions':'chat',
             'images/generations':'images','image_generation':'images','image_edit':'edits',
             'gemini-native':'gemini','generateContent':'gemini','seedream-native':'seedream',
             'generate':'images','edit':'edits','gemini generateContent':'gemini',
             'banana 谷歌 端点':'gemini','flux 官方格式':'bfl','midjourney-proxy':'mj_imagine',
             'openai':'chat'}
    aliases={name.casefold():protocol for name,protocol in aliases.items()}
    found=set()
    def add(value):
        if not isinstance(value,str) or len(value)>400:return
        value=value.strip()
        canonical=path_ids.get(value) or aliases.get(value.casefold()) or (value if value in allowed else None)
        if re.fullmatch(r'/v1beta/models/[^/]+:generateContent',value):canonical='gemini'
        if canonical in allowed:found.add(canonical)
    for field in ('supported_endpoint_types','endpoint_types','supported_endpoints','endpoints','protocols','supported_protocols'):
        value=record.get(field)
        if isinstance(value,str):add(value)
        elif isinstance(value,list):
            for entry in value[:50]:
                if isinstance(entry,str):add(entry)
                elif isinstance(entry,dict):
                    for key in ('path','type','id','protocol','endpoint'):add(entry.get(key))
        elif isinstance(value,dict):
            for key,enabled in list(value.items())[:50]:
                if enabled is True:add(key)
    return [item['id'] for item in _CATALOG if item['id'] in found]


def _directory_model_id(value,key,strip_prefix=False):
    if not isinstance(value,str):return None
    if strip_prefix:value=value.removeprefix('models/')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/@+\-]{0,299}',value):return None
    if _scrub(value,key,400)!=value:return None
    return value


def list_models(config):
    """One authenticated read-only directory request, never a generation probe.

    Default GET <base>/v1/models. Only explicit protocol='gemini' switches to
    <base>/v1beta/models. Returned protocols come from explicit metadata only;
    an empty list is intentionally not a guess that image generation is usable.
    """
    key=''
    try:
        if not isinstance(config,dict):raise GenerationError('模型目录配置必须为对象。')
        key=config.get('key') or ''
        if not isinstance(key,str) or len(key)>4096 or re.search(r'[\r\n\x00]',key):
            raise GenerationError('密钥格式无效。')
        deadline=time.monotonic()+MODEL_DEADLINE
        original=config.get('url')
        # Validate the supplied value before normalization: do not drop secret
        # query parameters or a private host hidden inside a complete endpoint.
        _url(original,key,True)
        base=derive_base(original)
        native=config.get('protocol')=='gemini'
        url=base+('/v1beta/models' if native else '/v1/models')
        auth=config.get('auth','bearer')
        if auth not in ('bearer','x-goog-api-key','x-key','none'):
            raise GenerationError('鉴权类型无效。')
        if auth!='none' and not key:raise GenerationError('请填写调用密钥。')
        headers={'Accept':'application/json','User-Agent':'Tuji-Image-Model-Directory/1.0'}
        if auth=='bearer':headers['Authorization']='Bearer '+key
        elif auth!='none':headers[auth]=key
        with _request('GET',url,headers,None,deadline,True,key) as response:
            raw=_read_response(response,MODEL_JSON_LIMIT,deadline)
        try:payload=json.loads(raw)
        except (ValueError,UnicodeError):
            raise GenerationError('模型目录未返回有效 JSON；未展示原始正文。') from None
        if not isinstance(payload,dict):raise GenerationError('模型目录 JSON 结构不受支持。')
        code=payload.get('code')
        if payload.get('error') or payload.get('success') is False or code is False or (isinstance(code,(int,float)) and not isinstance(code,bool) and (code<0 or code>=400)):
            raise GenerationError('模型目录返回业务错误；未展示上游正文或认证信息。')
        gemini_shape=isinstance(payload.get('models'),list) and not isinstance(payload.get('data'),list)
        records=payload.get('models') if gemini_shape else payload.get('data')
        if not isinstance(records,list):raise GenerationError('模型目录缺少 data[] 或 models[]。')
        result=[];seen=set();truncated=False;skipped=0
        for record in records:
            if time.monotonic()>deadline:raise GenerationError('模型目录查询超过 20 秒时限。')
            if not isinstance(record,dict):skipped+=1;continue
            methods=record.get('supportedGenerationMethods') or record.get('supported_generation_methods')
            if gemini_shape and (not isinstance(methods,list) or 'generateContent' not in methods):
                skipped+=1;continue
            id=_directory_model_id(record.get('id') or record.get('name'),key,strip_prefix=gemini_shape)
            if not id:skipped+=1;continue
            if id in seen:continue
            if len(result)>=MODEL_COUNT_LIMIT:truncated=True;break
            seen.add(id)
            label=record.get('displayName') or record.get('display_name') or record.get('label') or id
            if not isinstance(label,str):label=id
            protocols=_model_protocol_ids(record)
            if gemini_shape and 'gemini' not in protocols:protocols.append('gemini')
            result.append({'id':id,'name':_scrub(label,key,240),'protocols':protocols})
        truncated=truncated or bool(payload.get('nextPageToken') or payload.get('next_page_token') or payload.get('has_more'))
        message='已读取当前凭证可见的模型目录；目录列出不等于该模型支持图片。未自动试调用或更换接口。'
        if truncated:message+=' 目录有分页或超过 2,000 项，本次未自动继续请求。'
        return {'models':result,'truncated':truncated,'skipped':skipped,'message':message}
    except GenerationError:raise
    except Exception:
        raise GenerationError('模型目录查询失败；未展示原始异常、正文或密钥，未尝试替代接口。') from None
