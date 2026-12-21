"""本机像素来源分类；与元数据、签名和官方水印结果分别记录。"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parent
MODEL = ROOT / 'models/source-classifier/multi-provider-source-v10.npz'
MODEL_SHA256 = 'b3eb961cc68cf283b399bebf11cdf61b2bf41b98fabca0579f8b61d9141f695f'
MODEL_URL = 'https://huggingface.co/wiltodelta/raiw-source-classify'
MAX_PIXELS = 8_000_000
MAX_RSS = 896 * 1024 * 1024
TIMEOUT = 25
PROVIDERS = {
    'openai': 'OpenAI / ChatGPT / DALL·E',
    'google': 'Google / Gemini / Imagen',
    'bytedance': '字节跳动 / 豆包 / 即梦',
    'flux': 'FLUX / Black Forest Labs',
    'stable_diffusion': 'Stable Diffusion / SDXL',
    'meta': 'Meta AI',
    'midjourney': 'Midjourney',
    'ideogram': 'Ideogram',
    'firefly': 'Adobe Firefly',
    'xai': 'xAI / Grok',
}


def _base():
    return {'engine': 'RAIW v10 · 像素来源模型', 'modelRevision': 'multi-provider-source-v10',
            'sourceURL': MODEL_URL, 'status': 'unavailable', 'label': 'unknown',
            'title': '来源像素模型未运行', 'reason': '', 'candidates': [], 'providers': [],
            'watermarkStatus': '未验证；像素分类模型不检测隐藏水印',
            'accuracy': '尚未完成本工具的独立准确率评测；模型分数不是识别正确率。',
            'scope': '只比较这10类生成与导出特征；不能排除未覆盖的平台或混合编辑。'}


def interpret(raw):
    """只采纳上游最终分类，不以任意最高分强行归属。"""
    result = _base()
    if not isinstance(raw, dict) or raw.get('model_revision') != 'multi-provider-source-v10':
        raise ValueError('模型返回格式或版本不匹配')
    label = raw.get('label')
    if label not in (*PROVIDERS, 'unknown'):
        raise ValueError('未知来源标签')
    if raw.get('reason') == 'insufficient_image_size':
        return {**result, 'status': 'not_applicable', 'title': '图片太小，来源模型未给出判断',
                'reason': '原生宽高均需至少256像素；没有把放大后的像素当成原始证据。'}
    margins, thresholds = raw.get('margins', {}), raw.get('thresholds', {})
    rows = []
    for ident, name in PROVIDERS.items():
        margin, threshold = margins.get(ident), thresholds.get(ident)
        if (isinstance(margin, bool) or isinstance(threshold, bool)
                or not isinstance(margin, (int, float)) or not isinstance(threshold, (int, float))
                or not math.isfinite(margin) or not math.isfinite(threshold)):
            raise ValueError('来源模型分数不完整或非有限值')
        rows.append({'id': ident, 'name': name, 'support': round(margin - threshold, 6),
                     'selected': ident == label,
                     'reason': '模型接受该来源；尚无官方水印佐证' if ident == label else
                               '未被模型选为首位；仍是可疑候选，未经官方验证' if margin >= threshold else
                               '该模型认为支持不足；不能据此排除该来源'})
    rows.sort(key=lambda row: row['support'], reverse=True)
    if label != 'unknown' and (raw.get('reason') != 'classified' or rows[0]['id'] != label or rows[0]['support'] < 0):
        raise ValueError('来源模型标签与判定门槛不一致')
    if label == 'unknown' and raw.get('reason') != 'abstained':
        raise ValueError('来源模型未完成有效判断')
    if label == 'unknown' and rows[0]['support'] >= 0:
        raise ValueError('模型未知标签与判定门槛不一致')
    synthetic = raw.get('synthetic_detected')
    if not isinstance(synthetic, bool):
        raise ValueError('模型未返回有效AI检测状态')
    if label != 'unknown':
        title = '疑似来自 ' + PROVIDERS[label]
        reason = '图片像素特征通过了该模型的来源判定门槛；没有经过官方水印验证，仍可能误判。'
        candidate = {'name': PROVIDERS[label], 'kind': '像素来源推断', 'evidenceType': 'pixel_model',
                     'status': '模型推断 · 未经官方验证',
                     'evidence': ['RAIW v10对原文件像素分类，接受的来源标签：' + label,
                                  '本机CPU运行；未使用文件名、用户告知的来源或网络搜图结果。'],
                     'reason': '统计特征可能受转码、压缩和编辑影响；未检测隐藏水印，不能确认为该平台。'}
        result['candidates'] = [candidate]
    else:
        title = '疑似AI生成，具体来源未确认' if synthetic else '模型未找到足够的AI来源特征'
        reason = ('模型发现AI相关像素特征，但没有一个来源通过判定门槛。' if synthetic else
                  '10类来源均未通过模型判定门槛；这不能证明它是实拍，也不能排除AI处理。')
    result.update(status='completed', label=label, title=title, reason=reason, providers=rows,
                  syntheticSignal=synthetic, raw=raw)
    return result


def _rss_bytes(pid):
    try:
        if sys.platform.startswith('linux'):
            with open('/proc/' + str(pid) + '/statm') as handle:
                return int(handle.read(128).split()[1]) * os.sysconf('SC_PAGE_SIZE')
        if sys.platform == 'darwin':
            out = subprocess.run(['/bin/ps', '-o', 'rss=', '-p', str(pid)],
                                 capture_output=True, timeout=1, check=False)
            return int(out.stdout.strip()) * 1024 if out.returncode == 0 else 0
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        pass
    return 0


def detect(path):
    result = _base()
    if not MODEL.is_file():
        return {**result, 'reason': '来源模型权重缺失；本次没有执行像素来源判断。'}
    started = time.monotonic()
    env = os.environ.copy()
    env.update(OMP_NUM_THREADS='1', OPENBLAS_NUM_THREADS='1', VECLIB_MAXIMUM_THREADS='1',
               RAIW_ORT_DISABLE_ARENA='1', HF_HUB_OFFLINE='1', PYTHONDONTWRITEBYTECODE='1')
    try:
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
            with subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '--worker', str(path)],
                                  stdin=subprocess.DEVNULL, stdout=output, stderr=errors, env=env) as process:
                failure = None
                try:
                    while process.poll() is None:
                        if time.monotonic() - started > TIMEOUT:
                            failure = '来源模型超过25秒，已终止；不是“未发现来源”。'
                        elif os.fstat(output.fileno()).st_size > 128 * 1024 or os.fstat(errors.fileno()).st_size > 64 * 1024:
                            failure = '模型输出超过上限，已终止；未给出来源结论。'
                        elif _rss_bytes(process.pid) > MAX_RSS:
                            failure = '来源模型超过896MB内存预算，已终止；未给出来源结论。'
                        if failure:
                            break
                        time.sleep(.15)
                finally:
                    if process.poll() is None:
                        process.kill()
                    process.wait(timeout=3)
                if failure:
                    return {**result, 'status': 'failed', 'title': '来源像素检测未完成', 'reason': failure}
                if process.returncode or os.fstat(output.fileno()).st_size > 128 * 1024:
                    raise ValueError('来源模型进程未正常完成')
                output.seek(0)
                payload = json.loads(output.read(128 * 1024))
        if payload.get('status') in ('unavailable', 'not_applicable', 'failed'):
            return {**result, **payload}
        result = interpret(payload['prediction'])
        result.update(elapsedMs=round((time.monotonic() - started) * 1000, 1),
                      peakRSSMiB=payload.get('peakRSSMiB'), inputPolicy='原始像素；不先缩放；单图不超过8MP')
        return result
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return {**result, 'status': 'failed', 'title': '来源像素检测未完成',
                'reason': '模型进程、依赖或返回格式出错；不能当成没有AI来源。'}


def worker(path):
    # 子进程退出后回收全部模型内存；没有远程下载或上传回退。
    import signal
    import socket
    import warnings
    if hasattr(signal, 'alarm'):
        signal.alarm(TIMEOUT + 2)
    def no_network(*args, **kwargs):
        raise OSError('来源模型只允许离线运行')
    socket.socket.connect = no_network
    socket.socket.connect_ex = no_network
    socket.create_connection = no_network
    try:
        from PIL import Image
        file = Path(path)
        if not file.is_file() or file.stat().st_size > 40 * 1024 * 1024:
            raise ValueError('文件缺失或超过40MB')
        Image.MAX_IMAGE_PIXELS = 32_000_000
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(file) as image:
                w, h = image.size
                if image.format not in ('PNG', 'JPEG', 'WEBP') or getattr(image, 'is_animated', False):
                    raise ValueError('仅支持PNG、JPEG、静态WebP')
                if w * h > MAX_PIXELS or max(w, h) > 8192 or min(w, h) < 256:
                    return {'status': 'not_applicable', 'title': '当前尺寸不适用来源像素模型',
                            'reason': '该模型本机入口限256像素以上、8MP以内、单边8192以内；未缩图后强行判断。元数据和凭证仍可检查。'}
                if 'A' in image.getbands() or 'transparency' in image.info:
                    return {'status': 'not_applicable', 'title': '透明图片暂不使用来源像素模型',
                            'reason': '透明背景会影响像素特征；未经本机验证，没有强行给出平台。'}
        if MODEL.stat().st_size > 80 * 1024 * 1024:
            raise ValueError('来源模型文件超限')
        with MODEL.open('rb') as handle:
            if hashlib.file_digest(handle, 'sha256').hexdigest() != MODEL_SHA256:
                raise ValueError('来源模型SHA256不匹配')
        sys.path.insert(0, str(ROOT / 'vendor/source-classifier'))
        from raiw_source_classify import classify_source
        import cv2
        cv2.setNumThreads(1)
        prediction = classify_source(file, weights_path=MODEL).to_dict()
        import resource
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return {'prediction': prediction, 'peakRSSMiB': round(rss / (1024 * 1024 if sys.platform == 'darwin' else 1024), 1)}
    except ImportError:
        return {'status': 'unavailable', 'title': '来源像素模型缺少运行依赖',
                'reason': '需要随工具安装的分类器及ONNX Runtime；本次未执行，不能当成没有来源。'}
    except Exception as error:
        return {'status': 'failed', 'title': '来源像素检测未完成',
                'reason': '来源模型未完成（' + type(error).__name__ + '）；不是阴性结果。'}


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--worker':
        print(json.dumps(worker(sys.argv[2]), ensure_ascii=False, allow_nan=False))
    else:
        raise SystemExit('此模块由本机图片分析服务调用。')
