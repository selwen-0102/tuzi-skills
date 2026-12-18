"""v2低内存共享取样与像素特征；模型和训练共用，不读取元数据。"""
import math
import numpy as np
import cv2
from sr_detector import extract_features as legacy_features
VERSION='residual-color-interpolation-v2'
SIZE=256


def patch_features(rgb):
    f=legacy_features(rgb).tolist()
    rgb=rgb.astype(np.float32)/255
    gray=cv2.cvtColor(rgb,cv2.COLOR_RGB2GRAY)
    # 插值对照仅作训练特征，本身不构成历史处理证据。
    for scale in (2,3,4):
        for method in (cv2.INTER_LINEAR,cv2.INTER_CUBIC):
            low=cv2.resize(gray,(96//scale,96//scale),interpolation=cv2.INTER_AREA)
            restore=cv2.resize(low,(96,96),interpolation=method)
            d=gray[5:-5,5:-5]-restore[5:-5,5:-5]
            sd=float(np.std(d))+1e-7
            f.extend((math.log(sd),float(np.mean(np.abs(d)))/sd,float(np.mean(np.minimum((d/sd)**4,100)))))
    residual=rgb-cv2.GaussianBlur(rgb,(5,5),.9)
    for c in range(3):
        a=residual[:,:,c];std=float(np.std(a))+1e-7
        f.extend((math.log(std),float(np.mean(np.abs(a)))/std))
    for a,b in ((0,1),(1,2),(0,2)):
        x=residual[:,:,a].ravel();y=residual[:,:,b].ravel()
        f.append(float(np.mean(x*y))/(float(np.std(x)*np.std(y))+1e-8))
    # 每相位残差方差记录上采样网格；对各相位排序减少裁剪起点影响。
    for p in (2,3,4):
        scales=[float(np.std(residual[i::p,j::p])) for i in range(p) for j in range(p)]
        denom=float(np.mean(scales))+1e-7
        f.extend(sorted(x/denom for x in scales))
    return np.asarray(f,np.float32)


def image_features(rgb):
    h,w=rgb.shape[:2]
    if min(h,w)<SIZE:raise ValueError('需要至少256×256像素')
    y,x=(h-SIZE)//2,(w-SIZE)//2
    roi=rgb[y:y+SIZE,x:x+SIZE,:3]
    patches=[roi[y:y+96,x:x+96] for x,y in ((16,16),(144,16),(16,144),(144,144))]
    features=np.asarray([patch_features(p) for p in patches],np.float32)
    texture=min(float(np.std(cv2.cvtColor(p,cv2.COLOR_RGB2GRAY))) for p in patches)
    return features,texture


def consensus(scores,threshold,applicable=True):
    return bool(applicable and np.count_nonzero(np.asarray(scores)>=threshold)>=3 and np.median(scores)>=threshold)
