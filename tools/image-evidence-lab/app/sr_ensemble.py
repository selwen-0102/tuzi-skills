"""双分类器的保守融合。分数不是概率，未知不解释为未超分。"""
from pathlib import Path
import hashlib,json,time
ROOT=Path(__file__).resolve().parent
MODEL_DIR=ROOT/'models/sr-ensemble'


def load_models(directory,card):
    import cv2
    loaded={}
    for name in ('forest.xml.gz','boost.xml.gz'):
        path=directory/name
        if not path.is_file() or path.stat().st_size>8*1024*1024:raise ValueError('模型文件不完整或超限')
        with path.open('rb') as stream:
            digest=hashlib.file_digest(stream,'sha256').hexdigest()
        if digest!=card['weights'].get(name):raise ValueError('模型校验失败')
        loaded[name]=cv2.ml.RTrees_load(str(path)) if name.startswith('forest') else cv2.ml.Boost_load(str(path))
    return loaded['forest.xml.gz'],loaded['boost.xml.gz']


def classify(features,texture,forest,boost,card,neural=None):
    import cv2,numpy as np
    from sr_features import consensus
    v=forest.getVotes(features,0);labels=v[0].astype(int);match=np.flatnonzero(labels==1)
    if len(match)!=1:raise ValueError('模型标签无效')
    rf=v[1:,match[0]]/np.maximum(v[1:].sum(axis=1),1)
    _,output=boost.predict(features,flags=cv2.ml.DTREES_PREDICT_SUM)
    margin=output.ravel()*card['thresholds']['boostDirection']
    a=consensus(rf,card['thresholds']['forest'],texture>=3)
    b=consensus(margin,card['thresholds']['boost'],texture>=3)
    supports=[a,b]
    models=[{'name':'随机森林：残差、色彩与频谱','supports':a,'score':round(float(np.median(rf)),5),'threshold':card['thresholds']['forest'],'patchScores':[round(float(x),5) for x in rf],'scoreMeaning':'树投票比例，不是超分概率'},
            {'name':'提升树：非线性特征组合','supports':b,'score':round(float(np.median(margin)),5),'threshold':card['thresholds']['boost'],'patchScores':[round(float(x),5) for x in margin],'scoreMeaning':'提升树分类分数，不是超分概率'}]
    positive=a and b
    if card.get('modelCount')==3:
        if neural is None or not np.isfinite(neural).all():raise ValueError('神经模型结果缺失')
        c=consensus(neural,card['thresholds']['neural'],texture>=3);supports.append(c)
        models.append({'name':'残差神经网络：直接检查像素痕迹','supports':c,'score':round(float(np.median(neural)),5),'threshold':card['thresholds']['neural'],'patchScores':[round(float(x),5) for x in neural],'scoreMeaning':'神经网络分类分数，不是超分概率'})
        policy=card.get('fusion')
        if policy=='rf_cnn':positive=a and c
        elif policy=='boost_cnn':positive=b and c
        elif policy=='all_three':positive=a and b and c
        elif policy=='two_of_three':positive=sum(supports)>=2
        else:raise ValueError('未验证的融合规则')
    return {'decision':'suspected_ai_sr' if positive else 'uncertain',
            'agreement':'both_support' if positive else 'conflict' if any(supports) else 'neither_support',
            'supportCount':sum(supports),'fusion':card.get('fusion','forest_and_boost'),'models':models}


def detect(path):
    result={'status':'unavailable','decision':'uncertain','title':'超分识别模型尚未就绪','reason':'未完成有效模型检查，不能判断有没有超分。','experimental':True}
    candidate=ROOT/'models/sr-candidate/model-card.json'
    if candidate.is_file() and candidate.stat().st_size<=128*1024:
        try:
            info=json.loads(candidate.read_text())
            if isinstance(info,dict) and info.get('status')=='new_test_completed' and not info.get('enabled'):
                result['candidateValidation']={'title':'新增三模型暂未启用','reason':info.get('disabledReason','独立测试未达到预设要求。'),'validation':info.get('testSummary'),'model':info.get('version'),'note':'保留当前已验收核心；新增模型失败没有当作这张图片未超分。'}
        except (OSError,ValueError,TypeError):pass
    path=Path(path)
    if not path.is_file() or path.stat().st_size>40*1024*1024:
        return {**result,'status':'not_applicable','title':'文件超限或不存在','reason':'未解码超出40MB的文件。'}
    cardpath=MODEL_DIR/'model-card.json'
    if not cardpath.is_file():
        from sr_detector import detect as old_detect
        return old_detect(path)
    try:
        import cv2,numpy as np
        from PIL import Image
        from sr_features import VERSION,image_features
        cv2.setNumThreads(1)
        if cardpath.stat().st_size>128*1024:raise ValueError('模型说明超限')
        card=json.loads(cardpath.read_text())
        count=card.get('modelCount',2)
        if count not in (2,3):raise ValueError('模型数量无效')
        result.update(model=card['version'],scope=card['scope'],validation=card.get('testSummary'),modelCount=count)
        if card.get('featureVersion')!=VERSION:raise ValueError('模型特征版本不匹配')
        if not card.get('enabled'):
            return {**result,'status':'not_validated','title':'现有识别仍不够准，本次没有用模型下结论','reason':card.get('disabledReason','独立测试未达预设要求，模型未启用。')}
        started=time.monotonic()
        with Image.open(path) as im:
            w,h=im.size
            if w*h>32_000_000 or max(w,h)>16_384:raise ValueError('图片超过解码上限')
            if min(w,h)<256:return {**result,'status':'not_applicable','title':'这张图太小，模型无法可靠检查','reason':'至少需要256×256原生像素；不把先放大的图当成更多有效细节。'}
            x,y=(w-256)//2,(h-256)//2
            roi=im.crop((x,y,x+256,y+256)).convert('RGBA')
            if bool(np.any(np.asarray(roi)[:,:,3]<250)):return {**result,'status':'not_applicable','title':'透明区域不适合当前模型','reason':'检测中心局部含透明像素，超出已测模型范围。'}
            rgb=np.asarray(roi.convert('RGB'))
            features,texture=image_features(rgb)
        if texture<3:return {**result,'status':'not_applicable','title':'图片细节太少，无法可靠检查','reason':'四个局部中有纹理过少的区域，模型容易把平滑画面误当成超分，故保留不确定。'}
        if not np.isfinite(features).all():raise ValueError('像素特征异常')
        forest,boost=load_models(MODEL_DIR,card)
        neural=None
        if count==3:
            from sr_neural import patches,scores,VERSION as NEURAL_VERSION
            if card.get('neuralFeatureVersion')!=NEURAL_VERSION:raise ValueError('神经输入版本不匹配')
            modelpath=MODEL_DIR/'residual-sr.onnx'
            if not modelpath.is_file() or modelpath.stat().st_size>2*1024*1024:raise ValueError('神经模型缺失或超限')
            with modelpath.open('rb') as stream:digest=hashlib.file_digest(stream,'sha256').hexdigest()
            if digest!=card['weights'].get(modelpath.name):raise ValueError('神经模型校验失败')
            net=cv2.dnn.readNetFromONNX(str(modelpath));net.setPreferableBackend(cv2.dnn.DNN_BACKEND_OPENCV);net.setPreferableTarget(cv2.dnn.DNN_TARGET_CPU)
            neural=scores(net,patches(rgb))
        pred=classify(features,texture,forest,boost,card,neural)
        result.update(pred,status='completed',elapsedMs=round((time.monotonic()-started)*1000,1))
        if pred['decision']=='suspected_ai_sr':
            result.update(title='疑似经过AI超分 · 多模型发现所测特征' if count==3 else '疑似经过AI超分 · 两个模型均发现所测特征',reason='至少两个模型在多个局部发现与所测超分样本相似的特征，并满足校准时固定的融合规则。具体算法支持范围见下方；这不能证明实际软件、倍率或完整处理历史。')
        elif pred['agreement']=='conflict':
            result.update(title='检测模型意见不一致，无法确定有没有超分',reason='部分模型发现相关特征，但没有满足经过校准的融合规则；普通缩放、锐化、压缩或超出训练范围都可能造成分歧，本次不强行判断。')
        else:
            result.update(title='未发现所测AI超分的明显特征，仍不能排除超分',reason='本次模型都没有达到超分提示阈值。这不等于没有超分；其他工具、重复压缩和不同内容仍可能漏检。')
    except Exception as error:
        detail=str(error) if isinstance(error,ValueError) else '读取或计算出现异常（'+type(error).__name__+'）'
        result.update(status='failed',title='模型检查没有完成',reason=detail[:100]+'；因此本次无法判断有没有超分，没有把失败当作未超分。')
    return result
