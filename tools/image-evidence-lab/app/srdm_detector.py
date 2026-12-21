"""SRDM单帧ResNet适配。无权重不运行，不把原始分数并入现有总结。"""
from pathlib import Path
import hashlib,json,time,warnings
ROOT=Path(__file__).resolve().parent
MODEL_DIR=ROOT/'models/srdm'
MAX_PIXELS=32_000_000
MAX_SIDE=16384
MAX_BYTES=40*1024*1024
MAX_MODEL=128*1024*1024


def prepare_input(path,max_side=512):
    import cv2,numpy as np
    from PIL import Image,ImageOps
    path=Path(path)
    if not path.is_file() or path.stat().st_size>MAX_BYTES:raise ValueError('文件不存在或超过40MB，未解码。')
    Image.MAX_IMAGE_PIXELS=MAX_PIXELS
    with warnings.catch_warnings():
        warnings.simplefilter('error',Image.DecompressionBombWarning)
        with Image.open(path) as im:
            w,h=im.size
            if im.format not in ('PNG','JPEG','WEBP') or getattr(im,'is_animated',False):raise ValueError('仅支持PNG、JPEG和静态WebP。')
            if w*h>MAX_PIXELS or max(w,h)>MAX_SIDE:raise ValueError('图片超过32MP或单边16384像素上限，未解码。')
            if min(w,h)<224:raise ValueError('图片小于224×224，SRDM本机适配不分析此尺寸。')
            cw,ch=min(w,max_side),min(h,max_side);x,y=(w-cw)//2,(h-ch)//2
            # 只对有界局部应用方向，避免全幅EXIF转置产生第二份大图。
            roi=ImageOps.exif_transpose(im.crop((x,y,x+cw,y+ch))).convert('RGBA')
            pixels=np.asarray(roi)
            if bool(np.any(pixels[:,:,3]<250)):raise ValueError('检测局部包含透明像素，不适用当前SRDM适配。')
            rgb=pixels[:,:,:3].astype(np.float32)/255.0
            rgb=(rgb-np.asarray([.485,.456,.406],np.float32))/np.asarray([.229,.224,.225],np.float32)
            blob=np.ascontiguousarray(rgb.transpose(2,0,1)[None])
            return blob,{'width':w,'height':h,'cropBox':[x,y,x+cw,y+ch],'inputShape':list(blob.shape),'cropped':cw!=w or ch!=h,'resized':False,'orientation':'EXIF applied to sampled region'}


def detect(path):
    result={'engine':'SRDM','status':'unavailable','decision':'unknown','contributesToSummary':False,
            'experimental':True,'title':'SRDM没有运行','reason':'缺少可验证的SRDM单帧权重，未执行检测。没有分数不代表没有超分。',
            'source':'https://github.com/msu-video-group/SRDM','scoreMeaning':'类1 softmax模型分数，不是实际超分历史概率。'}
    cardpath=MODEL_DIR/'model-card.json'
    if not cardpath.is_file():return result
    try:
        if cardpath.stat().st_size>64*1024:raise ValueError('模型说明文件超限')
        card=json.loads(cardpath.read_text())
        result.update(checkpoint=card.get('checkpointName'),source=card.get('sourceURL',result['source']),inputFrames=card.get('inputFrames'))
        if not card.get('installed'):
            result['reason']=card.get('reason',result['reason']);return result
        if card.get('inputFrames')!=1:
            return {**result,'status':'not_applicable','title':'这份SRDM权重需要真实连续帧，不能用于当前单图检测','reason':'未将同一图片复制多次，也未修改权重通道冒充单帧模型。'}
        if card.get('adapterVersion')!='srdm-native-v1':raise ValueError('模型适配版本不匹配')
        modelpath=MODEL_DIR/'srdm-resnet.onnx'
        if not modelpath.is_file() or modelpath.stat().st_size>MAX_MODEL:raise ValueError('模型权重缺失或超过128MB')
        with modelpath.open('rb') as stream:digest=hashlib.file_digest(stream,'sha256').hexdigest()
        if digest!=card.get('onnxSHA256'):raise ValueError('模型权重SHA256校验失败')
        import cv2,numpy as np
        cv2.setNumThreads(1)
        start=time.monotonic()
        try:blob,sampling=prepare_input(path)
        except ValueError as error:return {**result,'status':'not_applicable','title':'这张图不适用SRDM本机适配','reason':str(error)}
        net=cv2.dnn.readNetFromONNX(str(modelpath));net.setPreferableBackend(cv2.dnn.DNN_BACKEND_OPENCV);net.setPreferableTarget(cv2.dnn.DNN_TARGET_CPU)
        net.setInput(blob);logits=np.asarray(net.forward(),np.float64).reshape(-1)
        if logits.shape!=(2,) or not np.isfinite(logits).all():raise ValueError('模型输出不是两个有限类别分数')
        logits-=logits.max();scores=np.exp(logits);score=float(scores[1]/scores.sum());positive=score>.5
        result.update(status='completed',decision='model_supports_upscale' if positive else 'no_positive_signal',score=round(score,6),threshold=.5,
                      title='SRDM发现了超分相关特征（独立实验结果）' if positive else 'SRDM未发现足够的超分特征，仍不能排除超分',
                      reason='这是SRDM单帧权重的本机适配输出；尚未完成本机独立准确率验收，不参与左侧是否超分的总判断。',
                      sampling=sampling,elapsedMs=round((time.monotonic()-start)*1000,1),
                      limitations=['最多使用512×512原生像素；不缩放。大图中心裁剪不同于官方全图测试。','模型只判上采样相关类别，不证明具体工具、倍率或AI/普通插值。','不套用论文单图成绩，也不将softmax当真实历史概率。'])
    except Exception as error:
        message=str(error)[:240] if type(error) is ValueError else '模型读取或计算失败（'+type(error).__name__+'）'
        result.update(status='failed',title='SRDM没有完成检测',reason=message+'；本次没有得到可用分数，不能当成没有超分。')
    return result
