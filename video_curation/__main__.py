# -*- coding: utf-8 -*-
"""命令行入口：python -m video_curation <review|apply|finalize|manual-import> ..."""

from __future__ import annotations

import sys


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help"):
        print(
            "video_curation 子命令：\n"
            "  review         逐帧比对隔离簇，生成 review JSON\n"
            "  apply          执行 review JSON 的保留/替换/合并/导入决策\n"
            "  finalize       收尾人工已审簇（导入、继承星数标签、清理）\n"
            "  manual-import  导入手工合并/重剪的簇输出并入库\n\n"
            "各子命令参数见：python -m video_curation <子命令> --help"
        )
        return 0
    cmd, rest = argv[0], argv[1:]
    if cmd == "review":
        from .review import main as fn
    elif cmd == "apply":
        from .apply import main as fn
    elif cmd == "finalize":
        from .finalize import main as fn
    elif cmd in ("manual-import", "manual_import"):
        from .manual_import import main as fn
    else:
        print(f"未知子命令: {cmd}", file=sys.stderr)
        return 2
    return fn(rest)


if __name__ == "__main__":
    sys.exit(main())
