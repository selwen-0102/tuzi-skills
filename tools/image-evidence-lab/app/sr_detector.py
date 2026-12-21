"""实验性像素分类器。只分析原生局部，分数不是历史事实或概率。"""
from pathlib import Path
import hashlib
import json
import math
import time

ROOT = Path(__file__).resolve().parent
MODEL_DIR = ROOT / 'models' / 'sr-experimental'
FEATURE_VERSION = 'residual-spectrum-v1'
PATCH = 96


def extract_features(rgb):
    import cv2
    import numpy as np
    y = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY).astype(np.float32) / 255
    y = y[:PATCH, :PATCH]
    if y.shape != (PATCH, PATCH):
        raise ValueError('局部不足96像素')
    dx = np.diff(y, axis=1)
    dy = np.diff(y, axis=0)
    residual = y - cv2.GaussianBlur(y, (5, 5), 1)
    feats = []
    for a in (dx, dy, residual, cv2.Laplacian(y, cv2.CV_32F)):
        flat = a.ravel()
        scale = float(np.std(flat)) + 1e-6
        norm = flat / scale
        feats.extend([math.log(scale), float(np.mean(np.abs(norm))), float(np.mean(norm ** 3)), float(np.mean(np.minimum(norm ** 4, 100)))])
        feats.extend(np.quantile(np.abs(flat), [.1, .25, .5, .75, .9, .99]).tolist())
        for step in (1, 2, 3, 4):
            for axis in (0, 1):
                x = a[:-step, :] if axis == 0 else a[:, :-step]
                z = a[step:, :] if axis == 0 else a[:, step:]
                feats.append(float(np.mean(x*z)) / (scale*scale))
    for d in (np.abs(dx), np.abs(dy)):
        for p in (2, 3, 4):
            means = [float(d[k::p, :].mean()) for k in range(p)] + [float(d[:, k::p].mean()) for k in range(p)]
            denom = float(d.mean()) + 1e-6
            feats.extend(sorted(v/denom for v in means))
    spec = np.abs(np.fft.rfft2(residual * np.outer(np.hanning(PATCH), np.hanning(PATCH)))) ** 2
    fy = np.fft.fftfreq(PATCH)[:, None]
    fx = np.fft.rfftfreq(PATCH)[None, :]
    radius = np.sqrt(fx*fx+fy*fy)
    total = float(spec.sum()) + 1e-12
    for lo, hi in zip(np.linspace(0, .72, 13)[:-1], np.linspace(0, .72, 13)[1:]):
        feats.append(float(spec[(radius >= lo) & (radius < hi)].sum())/total)
    return np.asarray(feats, dtype=np.float32)


def image_features(rgb):
    import cv2
    import numpy as np
    h,w = rgb.shape[:2]
    if min(h,w) < 256:
        raise ValueError('需要至少256×256像素的中心局部')
    y,x=(h-256)//2,(w-256)//2
    roi=rgb[y:y+256,x:x+256]
    patches = [roi[y:y+PATCH, x:x+PATCH] for x,y in ((16,16),(144,16),(16,144),(144,144))]
    features = np.asarray([extract_features(p) for p in patches])
    texture = min(float(np.std(cv2.cvtColor(p,cv2.COLOR_RGB2GRAY))) for p in patches)
    return features, texture


def is_positive(scores, threshold, applicable=True):
    import numpy as np
    return bool(applicable and float(np.median(scores)) >= threshold and int(np.sum(np.asarray(scores) >= threshold)) >= 3)


def votes(model, features):
    import numpy as np
    v = model.getVotes(features, 0)
    labels = v[0].astype(int)
    columns = v[1:].astype(np.float32)
    match = np.where(labels == 1)[0]
    if len(match) != 1:
        raise ValueError('模型标签异常')
    return columns[:, match[0]] / np.maximum(columns.sum(axis=1), 1)


def detect(path):
    result = {'status':'unavailable','decision':'uncertain','title':'实验检测模型尚未就绪',
              'reason':'没有通过验收的模型，未编造检测分数。','experimental':True}
    config_path = MODEL_DIR/'model-card.json'
    if not config_path.is_file():
        return result
    try:
        import cv2
        import numpy as np
        from PIL import Image
        cv2.setNumThreads(1)
        card = json.loads(config_path.read_text())
        result.update(model=card['model'], scope=card['scope'], validation=card['testSummary'])
        if card.get('featureVersion') != FEATURE_VERSION or not card.get('enabled'):
            result.update(status='not_validated',title='识别模型还不够准，本次未使用',reason=card.get('disabledReason','模型未通过验收，未启用推理。'))
            return result
        model_path = MODEL_DIR/'classifier.xml.gz'
        if model_path.stat().st_size > 8*1024*1024:
            raise ValueError('权重超过8MB限制')
        with model_path.open('rb') as f:
            if hashlib.file_digest(f,'sha256').hexdigest() != card['sha256']:
                raise ValueError('模型校验失败')
        start=time.monotonic()
        with Image.open(path) as im:
            # 仅解码一张图；不放大、不全幅转float，不持有全图numpy副本。
            # 不全幅复制旋转图像；此模型直接取文件原生像素局部。
            w,h=im.size
            if min(w,h)<256:
                return {**result,'status':'not_applicable','title':'本图不适用实验模型','reason':'图片小于256×256，无法取得模型所需的中心局部。'}
            x,y=(w-256)//2,(h-256)//2
            roi=im.crop((x,y,x+256,y+256)).convert('RGBA')
            transparent=bool(np.any(np.asarray(roi)[:,:,3]<250))
            features,texture=image_features(np.asarray(roi.convert('RGB')))
            if transparent or texture<3:
                return {**result,'status':'not_applicable','title':'本图不适用实验模型','reason':'中心局部透明或纹理过少，超出实验模型有效范围。'}
        model=cv2.ml.RTrees_load(str(model_path))
        scores=votes(model,np.asarray(features,dtype=np.float32))
        score=float(np.median(scores))
        positive=is_positive(scores,card['threshold'])
        result.update(status='completed',decision='suspected_ai_sr' if positive else 'uncertain',
                      title='发现类似 FSRCNN 超分的像素特征 · 实验线索' if positive else '未检出所测模型的明显超分特征',
                      reason='像素特征与所测FSRCNN样本相似；普通处理或其他内容也可能误报，不能确认工具或历史。' if positive else '没有达到实验阈值。不能据此认定未超分，Real-ESRGAN、Topaz等未验证工具仍可能漏检。',
                      score=round(score,4),threshold=card['threshold'],patchScores=[round(float(x),4) for x in scores],
                      scoreMeaning='随机森林投票比例，不是超分概率',elapsedMs=round((time.monotonic()-start)*1000,1))
    except Exception as e:
        result.update(status='failed',title='实验模型未完成',reason='模型读取或计算失败（'+type(e).__name__+'）；不作为未超分。')
    return result
