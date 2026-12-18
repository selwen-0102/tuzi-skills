"""只提取显式 GPT Image 型号声明；与签名有效性、像素模型猜测分别呈现。"""
import re
from platform_sources import claim_fields
from c2pa_view import software_name

PATTERN = re.compile(r'(?<![\w])gpt[ _-]?image[ _-]+(?:(\d+(?:[._]\d+)*)([-_][a-z][a-z0-9]*(?:[-_][a-z0-9]+)*)?|([a-z][a-z0-9]*(?:[-_][a-z0-9]+)*))(?![\w.]|-\d)', re.I)
DEFAULTS = ('gpt-image-2', 'gpt-image-2.5-sunburst', 'gpt-image-2.5-flare',
            'gpt-image-2.6-sunburst', 'gpt-image-2.6-flare')
MODEL_KEYS = re.compile(r'^(?:model(?:_?name|_?id)?|generator|software|softwareagent|engine)$', re.I)
ALIAS_KEYS = re.compile(r'^(?:model(?:[ _-]?(?:name|id|alias|variant))?|alias|variant|codename|modelversion)$', re.I)


def labels(value):
    if not isinstance(value, str):
        return []
    found=[]
    for match in PATTERN.finditer(value[:6000]):
        if match.group(1):
            tag = match.group(1).replace('_', '.') + (match.group(2) or '').replace('_', '-').lower()
        else:
            tag = match.group(3).replace('_', '-').lower()
        if len(tag)<=100:found.append('gpt-image-'+tag)
    return list(dict.fromkeys(found))[:12]


def identify(metadata, c2pa, official=None):
    evidence = {}
    family_records = []

    def add(value, origin, state, location):
        if isinstance(value, str) and re.search(r'(?<!\w)gpt[ _-]?image\b', value[:6000], re.I):
            item = {'origin': origin, 'state': state, 'location': location[:300], 'value': value[:700]}
            if item not in family_records and len(family_records) < 12:
                family_records.append(item)
        matches=labels(value)
        for label in matches:
            if label not in evidence and len(evidence)>=24:
                continue
            rows = evidence.setdefault(label, [])
            record = {'origin': origin, 'state': state, 'location': location[:300], 'value': value[:700]}
            if record not in rows and len(rows) < 8:
                rows.append(record)

    for field in claim_fields(metadata)[:600]:
        # ExifTool 的JUMBF镜像字段不提升可信度，只做可读标签记录。
        add(field.get('value', ''), 'metadata', 'unsigned',
            str(field.get('container', '')) + ' / ' + str(field.get('key', '')))
    for field in metadata.get('fields',[])[:600]:
        if ALIAS_KEYS.fullmatch(str(field.get('key',''))) and not MODEL_KEYS.fullmatch(str(field.get('key',''))):
            add(field.get('value',''),'metadata','unsigned',str(field.get('container',''))+' / '+str(field.get('key','')))

    integrity = (c2pa.get('status') in ('verified', 'integrity_valid')
                 and c2pa.get('signatureValid') is True and c2pa.get('contentBindingValid') is True)
    for manifest in c2pa.get('manifests', [])[:30]:
        active = manifest.get('label') == c2pa.get('activeManifest')
        state = ('trusted_record' if c2pa.get('identityTrusted') else 'signed_record') if active and integrity else 'unverified_record' if active else 'history'
        location = ('当前清单 ' if active else '历史清单 ') + str(manifest.get('label', ''))
        for value in manifest.get('generators', [])[:30]:
            add(value, 'c2pa', state, location + ' / 凭证生成工具')
        for action in manifest.get('actions', [])[:100]:
            agent=action.get('softwareAgent')
            add(software_name(agent), 'c2pa', state, location + ' / ' + str(action.get('action', '')))
            if isinstance(agent,dict):
                add(agent.get('version',''),'c2pa',state,location+' / softwareAgent.version')
            params = action.get('parameters')
            if isinstance(params, dict):
                for key, value in list(params.items())[:80]:
                    if MODEL_KEYS.fullmatch(str(key)) or ALIAS_KEYS.fullmatch(str(key)):
                        add(software_name(value) if isinstance(value, dict) else value,
                            'c2pa', state, location + ' / parameters.' + str(key))

    # 只采纳已由官方响应解析器接受的检测项；未调用/失败不生成型号。
    if official and official.get('status') in ('completed', 'partial') and official.get('candidates'):
        for check in official.get('checks', [])[:10]:
            if check.get('outcome') != 'detected':
                continue
            if check.get('type') == 'c2pa' and (check.get('validation_state') not in ('trusted', 'valid') or not re.match(r'^OpenAI\b', str(check.get('issuer', '')), re.I)):
                continue
            if check.get('type') in ('c2pa', 'synthid'):
                add(check.get('model'), 'official', 'official', 'OpenAI 官方返回 model')

    priority = {'official': 0, 'trusted_record': 1, 'signed_record': 2, 'unverified_record': 3, 'unsigned': 4, 'history': 5}
    status_text = {'official': '官方返回型号', 'trusted_record': '可信凭证中的型号声明',
                   'signed_record': '签名覆盖的型号声明 · 身份未确认', 'unverified_record': '凭证标签 · 未验证',
                   'unsigned': '发现型号标签 · 未验证', 'history': '仅历史记录提及'}
    reasons = {'official': '官方接口明确返回该型号；不保证所有编辑历史完整。',
               'trusted_record': '当前可信凭证明确记录该型号；这是签名者的声明。',
               'signed_record': '标签随当前文件通过签名和绑定检查，但签发者身份尚未确认。',
               'unverified_record': '读到型号声明，但当前凭证未通过完整验证。',
               'unsigned': '文件技术字段写有该型号，文字可修改，不能当作签名认证。',
               'history': '只在上游或历史清单出现，不能当作当前图片使用的型号。'}
    ordered = list(DEFAULTS) + sorted(set(evidence) - set(DEFAULTS))[:12]
    rows = []
    for label in ordered:
        records = sorted(evidence.get(label, []), key=lambda e: priority[e['state']])
        match_type='exact' if records else 'none'
        state = records[0]['state'] if records else 'not_found'
        numbered=re.fullmatch(r'(gpt-image-\d+(?:\.\d+)*)(?:-(.+))?',label)
        reason=reasons.get(state, '文件未明确记录该型号；不能由此排除它。')
        text=status_text.get(state, '未发现明确标签')
        rows.append({'model': label, 'status': state, 'label': text,'matchType':match_type,
                     'baseModel':numbered.group(1) if numbered else None,
                     'suffix':numbered.group(2) if numbered else '',
                     'reason': reason, 'evidence': records})
    current = [r['model'] for r in rows if r['matchType']=='exact' and r['status'] not in ('not_found', 'history')]
    signed = [r['model'] for r in rows if r['matchType']=='exact' and r['status'] in ('official', 'trusted_record', 'signed_record')]
    selected = signed or current
    active_manifest = next((m for m in c2pa.get('manifests', []) if m.get('label') == c2pa.get('activeManifest')), {})
    signature = active_manifest.get('signature') or {}
    return {'summary': '；'.join(selected) if selected else '未记录具体 GPT Image 型号',
            'status': 'multiple' if len(selected) > 1 else 'declared' if selected else 'unknown',
            'rows': rows, 'currentLabels': current,
            'family': 'GPT Image（文件标签）' if family_records else '未发现 GPT Image 标签',
            'familyEvidence': family_records,
            'signature': {'algorithm': signature.get('alg', ''), 'signer': active_manifest.get('commonName', ''),
                          'issuer': active_manifest.get('issuer', ''), 'signatureValid': c2pa.get('signatureValid') is True,
                          'contentBindingValid': c2pa.get('contentBindingValid') is True,
                          'identityTrusted': c2pa.get('identityTrusted') is True, 'status': c2pa.get('status', 'unavailable')},
            'notice': '按完整型号精确匹配；不拆出后缀作为独立型号，不把同系列或其他后缀算作命中。签名有效性与型号声明分别判断，不依据签名算法猜型号。'}
