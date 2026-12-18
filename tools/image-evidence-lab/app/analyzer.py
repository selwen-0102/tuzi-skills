"""图迹服务端证据分析。不给未知来源或超分历史编造概率。

CLI 用法: python analyzer.py /path/to/image.png --name original.png
网络特性仅由独立 provider 提供；本模块禁止 C2PA 远程清单 / OCSP 拉取。
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import importlib.metadata
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import warnings

from platform_sources import EXTRA_RULES, claim_fields, aigc_candidates, aigc_records, platform_reports

ROOT = Path(__file__).resolve().parent
MAX_BYTES = 40 * 1024 * 1024
MAX_PIXELS = 32_000_000
MAX_SIDE = 16_384
MAX_OUTPUT = 4 * 1024 * 1024
MAX_FIELD = 16_000

# 仅匹配结构化元数据；不是按图像风格猜测来源的分类器。
SOURCE_RULES = [
    ('OpenAI / ChatGPT / DALL·E / Sora', '生成或编辑平台', r'\b(?:openai|chatgpt|dall[· -]?e(?:[ -]?[23])?|gpt[ -]?image|sora)\b'),
    ('Google / Gemini / Imagen', '生成或编辑平台', r'\b(?:gemini|imagen(?:[ -]?\d)?|google ai|google deepmind|nano[ -]?banana)\b'),
    ('Midjourney', '生成平台', r'\bmidjourney\b'),
    ('Stable Diffusion / SDXL', '模型家族', r'\b(?:stable[ _-]?diffusion|sdxl|sd[ _-]?1\.5|sd[ _-]?3(?:\.5)?)\b'),
    ('FLUX / Black Forest Labs', '模型家族', r'\b(?:flux[. _-]?[12]|flux[.-](?:dev|schnell|pro)|black forest labs)\b'),
    ('Adobe Firefly', '生成或编辑平台', r'\bfirefly\b'),
    ('ComfyUI', '处理工作流', r'\bcomfyui\b|"class_type"\s*:'),
    ('AUTOMATIC1111 / SD WebUI', '处理工作流', r'\b(?:automatic1111|a1111)\b|Steps:\s*\d+[\s\S]*Sampler:'),
    ('Adobe Photoshop', '编辑软件', r'\bphotoshop\b'),
    ('Adobe Lightroom', '编辑软件', r'\blightroom\b'),
    ('Affinity Photo', '编辑软件', r'\baffinity photo\b'),
    ('GIMP', '编辑软件', r'\bgimp\b'),
    ('Canva', '设计平台', r'\bcanva\b'),
    ('美图 / 醒图', '编辑软件', r'美图|醒图|\b(?:meitu|xingtu)\b'),
    ('Topaz Photo AI / Gigapixel', '增强软件', r'\b(?:topaz|gigapixel)\b'),
    ('Real-ESRGAN / ESRGAN', '超分模型', r'\b(?:real[ _-]?esrgan|esrgan)\b'),
    ('Upscayl', '超分软件', r'\bupscayl\b'),
    ('SwinIR', '图像复原模型', r'\bswinir\b'),
    ('SUPIR', '图像复原模型', r'\bsupir\b'),
    ('Magnific', '增强平台', r'\bmagnific\b'),
    ('GFPGAN / CodeFormer', '人脸修复模型', r'\b(?:gfpgan|codeformer)\b'),
]
SOURCE_RULES.extend(EXTRA_RULES)
DIGITAL_TYPES = {
    'trainedAlgorithmicMedia': '生成式 AI 创建（凭证声明）',
    'compositeWithTrainedAlgorithmicMedia': '含生成式 AI 编辑／合成内容（凭证声明）',
    'algorithmicMedia': '算法生成；不必然是 AI（凭证声明）',
    'digitalCapture': '数字设备采集（凭证声明）',
    'compositeCapture': '多次采集合成（凭证声明）',
    'compositeSynthetic': '采集与合成内容组合（凭证声明）',
    'softwareImage': '软件创建图像（凭证声明）',
}
SR_RE = re.compile(r'\b(?:upscal(?:e|er|ing|ed)|super[ -]?resolution|hires[ _-]?(?:fix|upscale)|(?:real[ _-]?)?esrgan|gigapixel|upscayl|supir|magnific)\b|超分|高清修复|放大算法', re.I)


def _text(value, limit=MAX_FIELD):
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    return str(value).replace('\x00', '').strip()[:limit]


def _file_info(path: Path, original_name: str):
    from PIL import Image
    if not path.is_file() or path.stat().st_size > MAX_BYTES:
        raise ValueError('文件不存在或超过 40 MB，未解码。')
    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    with warnings.catch_warnings():
        warnings.simplefilter('error', Image.DecompressionBombWarning)
        with Image.open(path) as image:
            width, height = image.size
            if image.format not in ('PNG', 'JPEG', 'WEBP'):
                raise ValueError('仅支持 PNG、JPEG、静态 WebP。')
            if getattr(image, 'is_animated', False):
                raise ValueError('暂不分析动画图片，请先导出单帧。')
            if width < 1 or height < 1 or width * height > MAX_PIXELS or max(width, height) > MAX_SIDE:
                raise ValueError('图片超过 32 百万像素或单边 16,384 像素上限。')
            return {'name': original_name[:300], 'size': path.stat().st_size, 'format': image.format,
                    'width': width, 'height': height}


def _run_limited(command, timeout=15):
    """写入临时磁盘文件，限制外部工具输出，不用 shell 或无界 PIPE。"""
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=output,
                              stderr=errors, shell=False) as proc:
            deadline = time.monotonic() + timeout
            failure = None
            while proc.poll() is None:
                if time.monotonic() > deadline:
                    failure = '元数据工具超过运行时限，已终止。'
                    break
                if os.fstat(output.fileno()).st_size > MAX_OUTPUT or os.fstat(errors.fileno()).st_size > 128 * 1024:
                    failure = '元数据工具输出超过安全上限，已终止。'
                    break
                time.sleep(.03)
            if failure:
                proc.kill()
                proc.wait(timeout=3)
                raise RuntimeError(failure)
            if os.fstat(output.fileno()).st_size > MAX_OUTPUT:
                raise RuntimeError('元数据输出超过 4 MB，未载入内存。')
            output.seek(0)
            errors.seek(0)
            stdout = output.read(MAX_OUTPUT + 1)
            stderr = errors.read(16_384).decode('utf-8', 'replace').strip()
            if proc.returncode:
                raise RuntimeError('ExifTool 未成功完成：' + (stderr or str(proc.returncode)))
            return stdout


def read_metadata(path: Path):
    exiftool = os.environ.get('TUJI_EXIFTOOL') or shutil.which('exiftool')
    if not exiftool:
        candidate = ROOT / 'vendor' / 'Image-ExifTool' / 'exiftool'
        if candidate.is_file():
            exiftool = str(candidate)
    result = {'status': 'unavailable', 'fields': [], 'warnings': [], 'engine': 'ExifTool', 'version': None}
    if not exiftool:
        result['warnings'].append('ExifTool 未安装，未完成完整元数据检测。')
        return result
    command = [exiftool, '-j', '-G1', '-s', '-a', '-struct', '-charset', 'filename=UTF8', str(path)]
    if not os.access(exiftool, os.X_OK):
        command.insert(0, 'perl')
    try:
        records = json.loads(_run_limited(command))
        if not records or not isinstance(records[0], dict):
            raise RuntimeError('ExifTool 返回格式异常。')
        data = records[0]
        result['status'] = 'completed'
        result['version'] = data.get('ExifTool:ExifToolVersion')
        for key, value in data.items():
            # 不泄露服务器临时路径、主机时间/权限等本地文件系统信息。
            if key == 'SourceFile' or key.startswith(('System:', 'File:FileName', 'File:Directory', 'File:FileModifyDate', 'File:FileAccessDate', 'File:FileInodeChangeDate', 'File:FilePermissions')):
                continue
            if key.endswith(':Warning') or key.endswith(':Error'):
                result['warnings'].append(_text(value, 1200))
                result['status'] = 'partial'
            value_text = _text(value, MAX_FIELD + 1)
            if len(value_text) > MAX_FIELD:
                value_text = value_text[:MAX_FIELD]
                result['warnings'].append('字段 ' + key + ' 超过展示与规则分析上限，已截断。')
                result['status'] = 'partial'
            group, _, field = key.partition(':')
            if len(result['fields']) >= 1200:
                result['status'] = 'partial'
                result['warnings'].append('字段数超过 1,200，部分未分析。')
                break
            result['fields'].append({'key': field or group, 'value': value_text, 'container': group if field else 'ExifTool'})
    except Exception as error:
        result['status'] = 'failed'
        result['warnings'].append(_text(error, 1200))
    return result


def _flatten_statuses(value, bucket=None):
    """兼容 legacy validation_status 和 validation_results success/info/failure。"""
    found = []
    if isinstance(value, dict):
        if isinstance(value.get('code'), str):
            found.append({'code': value['code'], 'bucket': bucket or 'legacy',
                          'explanation': _text(value.get('explanation', ''), 500), 'url': _text(value.get('url', ''), 700)})
        for key, child in value.items():
            if isinstance(child, (dict, list)):
                found.extend(_flatten_statuses(child, key if key in ('success', 'informational', 'failure') else bucket))
    elif isinstance(value, list):
        for child in value:
            found.extend(_flatten_statuses(child, bucket))
    return found


def _manifest_summary(label, manifest, validation):
    signature = manifest.get('signature_info') or {}
    generators = []
    if manifest.get('claim_generator'):
        generators.append(_text(manifest['claim_generator'], 500))
    for info in manifest.get('claim_generator_info') or []:
        if isinstance(info, dict):
            generators.append(' '.join(_text(info.get(k, ''), 200) for k in ('name', 'version')).strip())
    actions, digital_types = [], []
    for assertion in manifest.get('assertions') or []:
        if not isinstance(assertion, dict):
            continue
        data = assertion.get('data') or {}
        if isinstance(data, dict):
            for action in data.get('actions') or []:
                if not isinstance(action, dict):
                    continue
                actions.append({key: value for key, value in action.items()
                                if key in ('action', 'digitalSourceType', 'softwareAgent', 'when', 'parameters')})
                if action.get('digitalSourceType'):
                    digital_types.append(_text(action['digitalSourceType'], 500))
            if data.get('digitalSourceType'):
                digital_types.append(_text(data['digitalSourceType'], 500))
    return {'label': label, 'title': _text(manifest.get('title', ''), 300),
            'generators': list(dict.fromkeys(generators)),
            'issuer': _text(signature.get('issuer', ''), 500),
            'commonName': _text(signature.get('common_name', ''), 500),
            'signature': {key: value for key, value in signature.items() if key in ('alg', 'issuer', 'common_name', 'time', 'cert_serial_number')},
            'actions': actions[:100], 'digitalSourceTypes': list(dict.fromkeys(digital_types)),
            'digitalSourceDescriptions': list(dict.fromkeys(DIGITAL_TYPES.get(x.rstrip('/').rsplit('/', 1)[-1], x) for x in digital_types)),
            'ingredients': [{'title': _text(x.get('title', ''), 300), 'relationship': x.get('relationship'),
                             'active_manifest': x.get('active_manifest')} for x in (manifest.get('ingredients') or [])[:50] if isinstance(x, dict)],
            'validation': validation}


def summarize_c2pa(store, trust_configured=False):
    active = store.get('active_manifest')
    manifests = store.get('manifests') or {}
    results = store.get('validation_results') or {}
    active_results = results.get('activeManifest') if isinstance(results, dict) else None
    statuses = _flatten_statuses(active_results if active_results is not None else store.get('validation_status') or [])
    # 状态去重，但不因 trust failure 把签名内容绑定成功丢掉。
    unique = {(x['code'], x['bucket'], x['explanation']): x for x in statuses}
    statuses = list(unique.values())[:400]
    codes = {x['code'] for x in statuses}
    failures = [x for x in statuses if x['bucket'] == 'failure' or
                (x['bucket'] == 'legacy' and not any(y in x['code'].lower() for y in ('validated', 'match', 'trusted')))]
    # 任何非信任／时间戳类失败均阻止整份活动凭证升级为完整性有效。
    bad_integrity = any(not re.search(r'^signingCredential\.|^timeStamp\.', x['code'], re.I) for x in failures)
    signature_valid = 'claimSignature.validated' in codes
    binding_valid = any(x in codes for x in ('assertion.dataHash.match', 'assertion.bmffHash.match', 'assertion.boxesHash.match'))
    trusted = 'signingCredential.trusted' in codes and not any(re.search(r'signingCredential|timeStamp', x['code'], re.I) for x in failures)
    # 旧 SDK 只有错误状态；零错误代表 SDK 验证通过，但没有逐项 success 证据时谨慎分档。
    integrity = bool(signature_valid and binding_valid and not bad_integrity)
    status = 'verified' if integrity and trusted else 'integrity_valid' if integrity else 'validation_failed' if bad_integrity else 'parsed'
    labels = ([active] if active in manifests else []) + [key for key in manifests if key != active][:29]
    summaries = [_manifest_summary(label, manifests[label], '活动清单' if label == active else '历史／成分清单')
                 for label in labels if isinstance(manifests[label], dict)]
    result = {'status': status, 'activeManifest': active, 'signatureValid': signature_valid,
            'contentBindingValid': binding_valid, 'identityTrusted': trusted,
            'trustAnchorsConfigured': trust_configured, 'validationStatuses': statuses,
            'manifests': summaries, 'ingredientValidationStatuses': _flatten_statuses(results.get('ingredientDeltas', []))[:200] if isinstance(results, dict) else [], 'networkPolicy': '远程清单和 OCSP 拉取均关闭，不外传图片。',
            'reason': '签名和内容绑定通过；信任状态独立呈现。' if integrity else
                      '文件内容与凭证里的摘要不匹配，可能在签名后被改动，不能用这份凭证确认当前图片的来源。' if any(x.endswith('.mismatch') and re.match(r'assertion\.(dataHash|bmffHash|boxesHash)\.', x) for x in codes) else
                      '凭证签名不匹配，不能把其中声明当作已验证来源。' if 'claimSignature.mismatch' in codes else
                      '凭证存在未通过的完整性检查，不能确认当前文件与凭证匹配；失败项目见逐项验证结果。' if bad_integrity else
                      '清单可读取；请查看逐项验证状态，不将“可读取”视为“已验证”。'}
    from c2pa_view import describe
    result['viewer'] = describe(store, result)
    return result


def read_c2pa(path: Path):
    result = {'status': 'unavailable', 'manifests': [], 'validationStatuses': [], 'reason': '',
              'signatureValid': False, 'contentBindingValid': False, 'identityTrusted': False}
    try:
        import c2pa
        config = {'verify': {'verify_after_reading': True, 'verify_trust': True,
                             'verify_timestamp_trust': True, 'remote_manifest_fetch': False, 'ocsp_fetch': False}}
        anchors_path = os.environ.get('TUJI_C2PA_TRUST_ANCHORS')
        trust_configured = False
        if anchors_path:
            with open(anchors_path, 'r', encoding='utf-8') as handle:
                anchors = handle.read(1024 * 1024 + 1)
            if len(anchors) > 1024 * 1024:
                raise ValueError('自定义信任根文件超过上限。')
            config['trust'] = {'trust_anchors': anchors}
            trust_configured = True
        with contextlib.ExitStack() as resources:
            if hasattr(c2pa, 'Context'):
                context = resources.enter_context(c2pa.Context.from_dict(config))
                reader = resources.enter_context(c2pa.Reader(str(path), context=context))
            elif hasattr(c2pa, 'load_settings'):
                # 单独 analyzer 进程内配置，禁止 SDK 默认的远程拉取。
                c2pa.load_settings(json.dumps(config), 'json')
                reader = resources.enter_context(c2pa.Reader(str(path)))
            else:
                raise RuntimeError('C2PA SDK 不提供可配置读取接口，已拒绝使用默认联网设置。')
            raw = reader.json()
            if len(raw.encode('utf-8')) > MAX_OUTPUT:
                raise ValueError('C2PA JSON 超过 4 MB 展示分析上限。')
            result = summarize_c2pa(json.loads(raw), trust_configured)
            result['engine'] = 'c2pa-python ' + importlib.metadata.version('c2pa-python')
    except ImportError:
        result['reason'] = 'c2pa-python 未安装，未执行凭证验证。'
    except Exception as error:
        message = _text(error, 1200)
        if re.search(r'JumbfNotFound|NoManifest|no (?:jumbf|manifest)|manifest not found|could not find.*manifest', message, re.I):
            result['status'] = 'not_found'
            result['reason'] = 'SDK 未找到可读取的嵌入 C2PA 清单；不能排除外部清单或已丢失凭证。'
        else:
            result['status'] = 'failed'
            result['reason'] = 'C2PA 读取／验证失败，不能视为未发现凭证：' + message
    return result


def quality_metrics(path: Path):
    result = {'status': 'unavailable', 'brisque': None, 'sampleWidth': None, 'sampleHeight': None,
              'reason': '', 'interpretation': 'BRISQUE 是无参考自然图像质量模型：通常较低表示更接近其训练分布；不是超分概率或真实细节还原率。'}
    try:
        import cv2
        import numpy as np
        cv2.setNumThreads(1)
        from PIL import Image, ImageOps
        model = ROOT / 'models' / 'brisque_model_live.yml'
        ranges = ROOT / 'models' / 'brisque_range_live.yml'
        if not model.is_file() or not ranges.is_file():
            result['reason'] = 'BRISQUE 模型或特征范围文件未安装，未计算分数。'
            return result
        # 先使用 Pillow 的 JPEG draft 减小解码，再统一控制最长边1024。
        with Image.open(path) as source:
            source.draft('RGB', (1024, 1024))
            source.thumbnail((1024, 1024), Image.Resampling.LANCZOS)
            with ImageOps.exif_transpose(source) as oriented:
                if min(oriented.size) < 32:
                    result['reason'] = '采样图边长不足 32 像素，不适合 BRISQUE 统计。'
                    return result
                if oriented.mode in ('RGBA', 'LA') or 'transparency' in oriented.info:
                    rgba = oriented.convert('RGBA')
                    white = Image.new('RGBA', rgba.size, (255, 255, 255, 255))
                    white.alpha_composite(rgba)
                    sample = np.asarray(white.convert('RGB'))
                else:
                    sample = np.asarray(oriented.convert('RGB'))
                result['sampleWidth'], result['sampleHeight'] = oriented.size
                if float(np.std(cv2.cvtColor(sample, cv2.COLOR_RGB2GRAY))) < 1.0:
                    result['status'] = 'not_applicable'
                    result['reason'] = '图像接近纯色，BRISQUE 自然图像统计不适用；不输出可能误导的低分。'
                    return result
                score = float(cv2.quality.QualityBRISQUE_compute(cv2.cvtColor(sample, cv2.COLOR_RGB2BGR), str(model), str(ranges))[0])
                if not math.isfinite(score):
                    raise ValueError('BRISQUE 返回非有限数。')
                result['brisque'] = round(score, 4)
                result['status'] = 'completed'
                result['reason'] = '真实 OpenCV BRISQUE / LIVE 模型，最长边≤1024 采样；缩放会影响数值。照片以外的插画、截图和 AI 图像可能不符合训练分布，分数不能作为绝对质量结论。'
                result['model'] = 'OpenCV BRISQUE LIVE model + range'
    except ImportError:
        result['reason'] = 'OpenCV quality 或 Pillow 依赖未安装。'
    except Exception as error:
        result['status'] = 'failed'
        result['reason'] = 'BRISQUE 计算失败，未给出替代假分数：' + _text(error, 800)
    return result


def _selfcheck_similarity(a, b):
    """RGB PSNR + grayscale Gaussian SSIM; selfcheck similarity, not ground truth."""
    import cv2
    import numpy as np
    x = a.astype(np.float32)
    y = b.astype(np.float32)
    mse = float(np.mean((x - y) ** 2))
    psnr = None if mse == 0 else round(float(10 * np.log10(65025.0 / mse)), 4)
    x = cv2.cvtColor(x, cv2.COLOR_RGB2GRAY)
    y = cv2.cvtColor(y, cv2.COLOR_RGB2GRAY)
    mu_x = cv2.GaussianBlur(x, (11, 11), 1.5)
    mu_y = cv2.GaussianBlur(y, (11, 11), 1.5)
    var_x = np.maximum(0, cv2.GaussianBlur(x * x, (11, 11), 1.5) - mu_x * mu_x)
    var_y = np.maximum(0, cv2.GaussianBlur(y * y, (11, 11), 1.5) - mu_y * mu_y)
    cov = cv2.GaussianBlur(x * y, (11, 11), 1.5) - mu_x * mu_y
    ratio = ((2 * mu_x * mu_y + 6.5025) * (2 * cov + 58.5225)) / (
        (mu_x * mu_x + mu_y * mu_y + 6.5025) * (var_x + var_y + 58.5225))
    score = float(np.mean(ratio[5:-5, 5:-5]))
    return psnr, round(min(1.0, max(-1.0, score)), 6)


def _block_repeat(patch, scale):
    """Fit same RGB block-repetition lattice in both axes; enumerate crop phase."""
    import numpy as np
    delta_x = np.max(np.abs(patch[:, 1:].astype(np.int16) - patch[:, :-1].astype(np.int16)), axis=2)
    delta_y = np.max(np.abs(patch[1:].astype(np.int16) - patch[:-1].astype(np.int16)), axis=2)
    best_x, best_y = None, None
    for phase in range(scale):
        def axis_metrics(delta, axis):
            n = delta.shape[axis]
            # Each delta at index i joins source coordinates i and i+1.
            boundaries = (np.arange(1, n + 1) - phase) % scale == 0
            within = delta[:, ~boundaries] if axis == 1 else delta[~boundaries, :]
            between = delta[:, boundaries] if axis == 1 else delta[boundaries, :]
            repeat = float(np.mean(within == 0)) if within.size else 0
            contrast = float(np.mean(between)) if between.size else 0
            ratio = contrast / max(float(np.mean(within)), .05) if within.size else 0
            return {'repeat': repeat, 'boundaryContrast': contrast,
                    'boundaryRatio': ratio, 'phase': phase}
        xx = axis_metrics(delta_x, 1)
        yy = axis_metrics(delta_y, 0)
        if best_x is None or (xx['repeat'], xx['boundaryRatio']) > (best_x['repeat'], best_x['boundaryRatio']):
            best_x = xx
        if best_y is None or (yy['repeat'], yy['boundaryRatio']) > (best_y['repeat'], best_y['boundaryRatio']):
            best_y = yy
    strong = all(d['repeat'] >= .985 and d['boundaryContrast'] >= 4 and d['boundaryRatio'] >= 8
                 for d in (best_x, best_y))
    return {'scale': scale, 'x': best_x, 'y': best_y, 'strong': strong}


def resampling_probe(path: Path):
    """Native, disjoint patches; bounded roundtrips and a separate exact-repeat check."""
    result = {'status': 'unavailable', 'title': '自动缩放检查未完成', 'reason': '',
              'evidence': [], 'roundTrips': [], 'repeatPatches': 0, 'repeatStrongPatches': 0,
              'patches': [], 'nativePixels': True, 'repeatScales': [],
              'method': '4个互不重叠的原生像素局部，边长最多192；透明合成白底；'
                        'RGB PSNR和灰度SSIM（11×11高斯窗口，sigma=1.5，边缘裁掉5像素，population covariance）；'
                        '同一局部先按2/3/4倍缩小，再恢复原局部尺寸；使用同一种插值方法。',
              'limits': '合成对照不是原图，不提供超分概率、真实还原率或实际历史倍率。'
                        '规则像素重复仅是弱线索，像素画、UI或截图也可能满足条件。'}
    try:
        import cv2
        import numpy as np
        from PIL import Image
        cv2.setNumThreads(1)
        # No thumbnail: a global resize would erase or manufacture the lattice we test.
        # One source decode, four independent bounded crops; no full-frame RGB copies.
        patches = []
        with Image.open(path) as source:
            w, h = source.size
            result['inputWidth'], result['inputHeight'] = w, h
            side = min(192, w // 2, h // 2)
            if side < 48:
                result.update(status='not_applicable', title='图片太小，自动缩放检查不适用',
                              reason='需要至少96×96像素，才能提取四个互不重叠的局部。没有结果不代表未经超分。')
                return result
            for gy in range(2):
                for gx in range(2):
                    x = min(max(0, int((gx + .5) * w / 2 - side / 2)), w - side)
                    y = min(max(0, int((gy + .5) * h / 2 - side / 2)), h - side)
                    with source.crop((x, y, x + side, y + side)) as crop:
                        with crop.convert('RGBA') as rgba:
                            alpha = np.asarray(rgba.getchannel('A'))
                            visible = float(np.mean(alpha >= 250))
                            with Image.new('RGBA', crop.size, (255, 255, 255, 255)) as white:
                                white.alpha_composite(rgba)
                                with white.convert('RGB') as rgb:
                                    patch = np.array(rgb)
                    patches.append(patch)
                    gray = cv2.cvtColor(patch, cv2.COLOR_RGB2GRAY)
                    contrast = float(np.std(gray))
                    gradient = (float(np.mean(np.abs(np.diff(patch.astype(np.float32), axis=0)))) +
                                float(np.mean(np.abs(np.diff(patch.astype(np.float32), axis=1))))) / 2
                    informative = visible >= .9 and contrast >= 8 and gradient >= 1
                    repeats = [_block_repeat(patch, k) for k in (2, 3, 4)] if informative else []
                    result['patches'].append({'x': x, 'y': y, 'size': side,
                                              'informative': informative, 'visibleFraction': round(visible, 4),
                                              'contrast': round(contrast, 4), 'gradient': round(gradient, 4),
                                              'repeatTests': repeats})
        methods = {'最近邻': cv2.INTER_NEAREST, '双线性': cv2.INTER_LINEAR,
                   '双三次': cv2.INTER_CUBIC, 'Lanczos': cv2.INTER_LANCZOS4}
        # Always generate the actual requested comparisons, even on flat images; no
        # informative texture then means the history remains unknown regardless of scores.
        for scale in (2, 3, 4):
            for name, interpolation in methods.items():
                errors, ssims = [], []
                for patch in patches:
                    dw = max(1, round(side / scale))
                    dh = max(1, round(side / scale))
                    small = cv2.resize(patch, (dw, dh), interpolation=interpolation)
                    restored = cv2.resize(small, (side, side), interpolation=interpolation)
                    delta = patch.astype(np.float32) - restored.astype(np.float32)
                    errors.append(float(np.mean(delta * delta)))
                    _, value = _selfcheck_similarity(patch, restored)
                    ssims.append(value)
                mse = float(np.mean(errors))
                result['roundTrips'].append({'scale': f'{scale}×', 'actualScale': round(side / dw, 4),
                                             'smallWidth': dw, 'smallHeight': dh, 'method': name,
                                             'psnr': None if mse == 0 else round(float(10 * np.log10(65025.0 / mse)), 4),
                                             'identical': mse == 0, 'ssim': round(float(np.mean(ssims)), 6)})
        info = [p for p in result['patches'] if p['informative']]
        result['repeatPatches'] = len(info)
        # At least 3 independent patches must agree on the SAME scale candidate.
        for scale in (2, 3, 4):
            n = sum(any(r['scale'] == scale and r['strong'] for r in p['repeatTests']) for p in info)
            if n >= 3:
                result['repeatScales'].append(scale)
            result['repeatStrongPatches'] = max(result['repeatStrongPatches'], n)
        strong = bool(result['repeatScales'])
        result['status'] = 'completed'
        result['title'] = '检测到成块重复像素；无法确认历史是否放大' if strong else '没有足够像素线索判断是否放大'
        result['reason'] = ('至少三个独立局部出现同一规则的RGB成块重复。它可能来自像素画、截图、UI、规则图案或最近邻放大；'
                            '无法据此判断这张图是否曾被放大，更不能认定AI超分。' if strong else
                            '已自动缩小、恢复并比较12组结果。没有找到稳定的规则像素重复；'
                            '这不排除双三次、AI超分、压缩后放大等处理。')
        if len(info) < 3:
            result['reason'] = ('12组缩放对照已生成，但有纹理且不透明的独立局部不足3个。'
                                '纯色、平滑或透明区域容易在缩放后保持相似，高分在这里不能支持历史判断。')
        result['evidence'] = [
            '四个独立原生像素局部，各自缩小2/3/4倍再恢复原尺寸，共测试四种插值方法、12组对照。',
            f'有效纹理局部 {len(info)} / 4 个；最多 {result["repeatStrongPatches"]} 个符合相同的规则重复结构。',
            'PSNR、SSIM只是本次合成对照的相似度，不是超分效果分数；规则和阈值未做真实世界准确率校准。']
    except Exception as error:
        result.update(status='failed', reason='自动缩放检查失败，不能当作未超分：' + _text(error, 800))
    return result


def infer_sources(metadata, c2pa_result):
    candidates = []
    integrity = c2pa_result.get('signatureValid') and c2pa_result.get('contentBindingValid') and c2pa_result['status'] in ('verified', 'integrity_valid')
    for manifest in c2pa_result.get('manifests', []):
        active = manifest['label'] == c2pa_result.get('activeManifest')
        issuer = manifest.get('issuer') or manifest.get('commonName')
        state = '可信凭证 · 签名和内容绑定有效' if integrity and active and c2pa_result.get('identityTrusted') else '签名和内容绑定有效 · 身份信任未确认' if integrity and active else 'C2PA 清单声明 · 本项未单独验证'
        entries = [(' / '.join(manifest.get('generators', [])), '凭证记录的生成／编辑工具')]
        from c2pa_view import software_name
        for action in manifest.get('actions', []):
            software = software_name(action.get('softwareAgent'))
            if not software or software.startswith(('self#', 'http://', 'https://')):
                continue
            kind = '凭证记录的创建工具' if active and action.get('action') == 'c2pa.created' else '凭证记录的处理工具' if active else '历史凭证中的处理工具'
            if (software, kind) not in entries:
                entries.append((software, kind))
        if manifest.get('digitalSourceDescriptions'):
            entries.append(('；'.join(manifest['digitalSourceDescriptions']), '凭证记录的内容来源类型'))
        if issuer:
            entries.append((issuer, '凭证签发者（不同于生成工具）'))
        for name, kind in entries:
            if not name:
                continue
            evidence = ['清单：' + manifest['label'], '记录类型：' + manifest['validation']]
            if manifest.get('digitalSourceTypes'):
                evidence.append('数字来源类型：' + '；'.join(manifest['digitalSourceTypes']))
            if manifest.get('actions'):
                evidence.append('处理动作：' + _text(manifest['actions'], 2000))
            candidates.append({'name': name, 'kind': kind, 'status': state, 'evidence': evidence,
                               'reason': '凭证只覆盖其记录的文件绑定和声明；不能保证所有历史操作完整，也不证明内容事实真实。' if integrity and active else '清单声明不等于可信身份；请结合活动清单签名、内容绑定及信任结果判断。'})
    fields = metadata.get('fields', [])
    # EXIF工具列出的 JUMBF 字段也属于可用线索，但只有 Reader 验证才能升级证据等级。
    technical_fields = claim_fields(metadata)
    for name, kind, pattern in SOURCE_RULES:
        rx = re.compile(pattern, re.I)
        hits = [f for f in technical_fields if rx.search(f['key'] + ' ' + f['value']) and f['container'] not in ('File', 'System', 'Composite')]
        if hits:
            candidates.append({'name': name, 'kind': kind, 'status': '元数据声明 · 未验证',
                               'evidence': [f"[{f['container']} / {f['key']}] {f['value'][:450]}" for f in hits[:3]],
                               'reason': '字段可被复制、修改，也可能只描述提示词或未执行工作流；不据此确认实际生成者或处理顺序。'})
    for candidate in aigc_candidates(metadata):
        existing = next((c for c in candidates if c['name'] == candidate['name'] and c.get('status') == '元数据声明 · 未验证'), None)
        if existing:
            existing['status'] = candidate['status']
            existing['evidence'] = list(dict.fromkeys(existing['evidence'] + candidate['evidence']))[:6]
            existing['reason'] = candidate['reason']
        else:
            candidates.append(candidate)
    camera_groups = {'IFD0', 'ExifIFD', 'EXIF', 'MakerNotes', 'Canon', 'Nikon', 'Sony', 'Panasonic'}
    make = next((f for f in fields if f['key'] == 'Make' and f['container'] in camera_groups), None)
    model = next((f for f in fields if f['key'] == 'Model' and f['container'] in camera_groups), None)
    if make or model:
        candidates.append({'name': ' / '.join(f['value'] for f in (make, model) if f), 'kind': '相机声明', 'status': 'EXIF 声明 · 未验证',
                           'evidence': [f"{f['key']}：{f['value']}" for f in (make, model) if f],
                           'reason': 'EXIF 相机字段可写入任何图片；不能证明是相机原片，也不能排除后续 AI 处理。'})
    urls = set()
    for field in fields:
        if re.search(r'Source|Credit|Copyright|Creator|Artist|Description|History|URL', field['key'], re.I):
            for url in re.findall(r'https?://[^\s<>"\'\x00]+', field['value']):
                if not re.match(r'https?://(?:ns\.adobe\.com|www\.w3\.org|purl\.org|iptc\.org|c2pa\.org)/', url, re.I):
                    urls.add(url[:500])
    for url in sorted(urls)[:20]:
        candidates.append({'name': url, 'kind': '文件内网页线索', 'status': '未联网核实', 'evidence': ['嵌入元数据 URL：' + url],
                           'reason': '可能是授权、工具或引用链接；未查证首次发布，不能称为原始出处。'})
    return candidates


def super_resolution(metadata, c2pa_result, quality, resampling=None, detector=None):
    records = []
    explicit_actions = []
    for manifest in c2pa_result.get('manifests', []):
        for action in manifest.get('actions', []):
            # c2pa.resized 只证明调整尺寸，不能等同AI超分。
            action_name = str(action.get('action', ''))
            raw = _text(action, 1400)
            if re.search(r'upscal|super.?resolution|超分', action_name, re.I):
                explicit_actions.append({'evidence': f"{manifest['label']}：{raw}", 'active': manifest['label'] == c2pa_result.get('activeManifest')})
            elif SR_RE.search(raw):
                records.append('C2PA 动作参数：' + raw)
    records.extend(f"[{f['container']} / {f['key']}] {f['value'][:600]}"
                   for f in metadata.get('fields', []) if SR_RE.search(f['key'] + ' ' + f['value']))
    if explicit_actions:
        trusted_record = c2pa_result['status'] == 'verified' and any(x['active'] for x in explicit_actions)
        title = '凭证记录了超分操作' if trusted_record else '凭证声明超分操作 · 信任或绑定尚未完整确认'
        reason = '图片附带的处理记录写明做过超分。验证通过只能说明这份记录与文件匹配；不能保证记录完整，也不能证明放大后的细节是真实的。'
        evidence = [('[活动清单] ' if x['active'] else '[历史／成分清单：未单独验证] ') + x['evidence'] for x in explicit_actions[:8]]
    elif records:
        title = '疑似经过超分或增强 · 存在处理声明'
        reason = '文件里出现了超分工具名称或设置，说明它可能经过放大或增强。但这些文字也可能只是预设、提示词或没有运行过的步骤，所以还不能确认真的做过。'
        evidence = records[:8]
    elif detector and detector.get('status') == 'completed' and detector.get('decision') == 'suspected_ai_sr':
        title = detector.get('title', '疑似经过AI超分 · 像素线索')
        reason = detector['reason']
        evidence = ['模型范围：' + detector.get('scope', ''), '模型分数是分类器输出，不是超分概率或历史证明。']
    elif resampling and resampling.get('status') == 'completed' and bool(resampling.get('repeatScales')):
        title = '检测到成块重复像素；无法确认历史是否放大'
        reason = '同一张图的自动检查在多个区域发现稳定的成块重复像素。像素画、截图、UI、规则图案和最近邻放大都可能产生这种结构；无法据此确认历史处理，更不能认定 AI 超分。'
        evidence = list(resampling.get('evidence', []))
    elif detector and detector.get('status') == 'completed':
        title = detector['title']
        reason = detector['reason']
        evidence = ['像素模型结果：' + detector.get('title', ''), '分歧或未检出都不等于未超分。']
    else:
        title = '无法确定是否经过超分'
        reason = '没有找到能确认超分的处理记录。现有像素检查也分不清这张图是原生图片、普通放大，还是AI超分。' if resampling and resampling.get('status') == 'completed' else '自动缩放或文件记录检查未完整完成，现有证据不足以判断是否超分。'
        if detector and detector.get('status') == 'not_validated':
            reason += ' 超分识别模型还不够准，本次没有用它判断；所以目前不能回答“有”或“没有”。'
        if metadata.get('status') not in ('completed',) or c2pa_result.get('status') in ('failed', 'unavailable'):
            reason += ' 另外，有些检查没有完成，具体失败原因列在检测详情里。'
        evidence = ['检查对象：文件里的软件与处理参数，以及图片凭证里的操作记录。没有记录或检查失败，都不能当作“没有超分”的证据。']
    if resampling and resampling.get('status') == 'completed':
        evidence.append('自动缩放自检：' + resampling.get('title', '已完成') + '；自检分数不是历史处理证明。')
    if detector:
        evidence.append('实验像素模型：' + detector.get('title', '') + '；' + detector.get('reason', ''))
    if quality.get('status') == 'completed':
        evidence.append('画质参考 BRISQUE：' + str(quality['brisque']) + '。这是模型计算值，不是百分比，不能据此确认是否超分或还原了多少细节。')
    return {'title': title, 'reason': reason, 'evidence': evidence,
            'alternatives': '只需这张图，已自动生成对照。原图、普通放大、AI超分、锐化和降噪可能呈现相近特征；无法可靠确认实际历史算法和倍率时，保留未知。'}


def analyze(path, original_name=None):
    path = Path(path).resolve()
    info = _file_info(path, original_name or path.name)
    metadata = read_metadata(path)
    c2pa_result = read_c2pa(path)
    quality = quality_metrics(path)
    resampling = resampling_probe(path)
    from sr_ensemble import detect
    detector = detect(path)
    from srdm_detector import detect as detect_srdm
    srdm = detect_srdm(path)
    candidates = infer_sources(metadata, c2pa_result)
    from source_detector import detect as detect_source
    source_detector = detect_source(path)
    candidates.extend(source_detector.get('candidates', []))
    from model_labels import identify
    model_labels = identify(metadata, c2pa_result)
    status = c2pa_result['status']
    if status == 'verified':
        summary = '活动 C2PA 凭证的签名、内容绑定及签发者信任已通过。下方分别列出记录的工具、签发者和其他候选；凭证不保证历史操作完整或内容真实。'
    elif status == 'integrity_valid':
        summary = 'C2PA 签名与内容绑定有效，可读取来源工具与处理记录；签发者身份信任尚未确认。所有有依据的候选均在下方列出。'
    elif source_detector.get('label') != 'unknown' and source_detector.get('status') == 'completed':
        summary = source_detector['title'] + '。像素模型推断，尚未获得官方水印佐证。'
    elif candidates:
        summary = f'发现 {len(candidates)} 个有依据的来源候选。凭证或元数据中的声明已列出，但尚不足以确认全部来源和处理顺序。'
    else:
        summary = source_detector['title'] + '。' + source_detector.get('reason', '') + ' 文件也未提供能归属具体来源的凭证或声明。'
    if candidates:
        # 摘要直接回答“可能来自哪里”，候选详情仍保留所有有依据的结果。
        names = [name for name in dict.fromkeys(x['name'] for x in candidates) if name not in summary]
        if names:
            summary += ' 其他线索指向：' + '；'.join(name[:160] for name in names[:6]) + (' 等，完整候选见下方。' if len(names) > 6 else '。')
    return {'version': '2.2.0', 'time': dt.datetime.now(dt.timezone.utc).isoformat(), 'file': info,
            'source': {'summary': summary, 'candidates': candidates}, 'metadata': metadata,
            'sourceDetector': source_detector,
            'modelLabels': model_labels,
            'c2pa': c2pa_result, 'quality': quality,
            'resampling': resampling, 'srDetector': detector, 'srdm': srdm,
            'platformVerification': platform_reports(metadata, candidates), 'aigcLabels': aigc_records(metadata),
            'superResolution': super_resolution(metadata, c2pa_result, quality, resampling, detector),
            'coverage': {'metadata': metadata['status'], 'c2pa': status, 'quality': quality['status'],
                         'watermark': '本机检查C2PA与文件声明；Google SynthID需在Gemini官方复核。OpenAI官方接口由服务端在单次授权后调用；其他私有水印未核验。',
                         'network': '本模块未向第三方发送图片；网络来源由外部检索 provider 独立提供。',
                         'limits': '40 MB / 32 百万像素 / 单边 16,384 / ExifTool 15 秒 / 输出 4 MB'},
            'privacy': '文件只在当前本地服务分析，不自动外传；C2PA 远程清单与 OCSP 网络拉取已关闭。'}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('path')
    parser.add_argument('--name')
    args = parser.parse_args()
    try:
        result = analyze(args.path, args.name)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    except Exception as error:
        print(json.dumps({'error': _text(error, 1500), 'source': {'summary': '分析未完成，无法确定来源。', 'candidates': []},
                          'superResolution': {'title': '无法判断是否经过超分', 'reason': _text(error, 1500), 'evidence': [], 'alternatives': '文件未成功解码或分析；不能把错误当作未超分。'}}, ensure_ascii=False))
        raise SystemExit(1)


if __name__ == '__main__':
    main()
