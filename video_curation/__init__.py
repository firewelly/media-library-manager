# -*- coding: utf-8 -*-
"""视频清理、去重、合集重剪与合并入库工具包。

模块：
- ``common``: 通用工具（ffprobe、MD5、废纸篓、星标文件名、标签并集）；
- ``compare``: 逐帧比对、包含关系判定、决策生成；
- ``review``: 扫描隔离目录生成 review JSON；
- ``apply``: 执行 keep_lib / replace_lib / import_new / merge_new；
- ``finalize``: 人工已审簇收尾（导入 + 星数/标签继承 + 清理）；
- ``manual_import``: 手工合并/重剪输出入库；
- ``merge``: ffmpeg 片段拼接与编码归一化。
"""

__version__ = "1.0.0"
