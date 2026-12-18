"""超分专用残差网络的有界像素取样；生产推理只使用 OpenCV。"""
import numpy as np

VERSION = 'native-rgb64-fourpatch-v3'


def patches(rgb):
    h, w = rgb.shape[:2]
    if min(h, w) < 256:
        raise ValueError('至少需要256像素，不放大凑输入')
    y, x = (h - 256) // 2, (w - 256) // 2
    roi = rgb[y:y + 256, x:x + 256, :3]
    return np.stack([roi[y:y + 64, x:x + 64].transpose(2, 0, 1)
                     for x, y in ((32, 32), (160, 32), (32, 160), (160, 160))])


def scores(net, data):
    if data.shape != (4, 3, 64, 64) or data.dtype != np.uint8:
        raise ValueError('输入取样不匹配')
    net.setInput(data.astype(np.float32) / 255.0)
    output = net.forward().reshape(-1)
    if output.shape != (4,) or not np.isfinite(output).all():
        raise ValueError('神经模型输出无效')
    # 输出为分类margin，保持原数值；不把sigmoid解释为历史概率。
    return output
