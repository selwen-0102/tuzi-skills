# 第三方组件与模型

本工具的 MIT 许可不替代下列组件的原许可。源码、模型来源与必要声明随分支保留。

| 组件／文件 | 原项目与许可 | 说明 |
| --- | --- | --- |
| `app/vendor/Image-ExifTool/` | [ExifTool](https://exiftool.org/)，与 Perl 相同的双许可（GPL 或 Artistic） | 原始 LICENSE、README、exiftool 与 lib 保留；未修改源码，省略测试和 HTML 文档 |
| `app/vendor/source-classifier/` | [raiw-source-classify](https://huggingface.co/wiltodelta/raiw-source-classify)，Apache-2.0 | 保留 LICENSE、NOTICE；仅独立分类包，未包含水印移除工具 |
| `app/models/source-classifier/multi-provider-source-v10.npz` | 同上，Apache-2.0 | SHA-256、上游模型卡和指标保留；指标是上游报告，不当成本工具总体准确率 |
| `app/models/brisque_*_live.yml` | [opencv_contrib quality samples](https://github.com/opencv/opencv_contrib/tree/master/modules/quality/samples)，Apache-2.0 | 许可见 `app/models/LICENSE.OpenCV`；模型未修改 |
| `app/models/sr-ensemble/` | 本项目训练的随机森林／提升树，MIT | 附模型卡、权重哈希、验证范围和失败／未知边界；不附第三方训练原图或生成器权重 |

运行依赖通过 pip 安装，未把已安装包或 Python 环境打入仓库。c2pa-python、OpenCV、Pillow、requests、ONNX Runtime 分别遵循其发行包许可；详细依赖锁定见 `app/requirements.txt`。

未分发许可未核实的 SRDM 模型、第三方生成器权重、私有样本、浏览器截图、训练集或本机访问快捷方式。
