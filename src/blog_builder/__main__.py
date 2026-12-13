"""``python -m blog_builder`` 入口（详设 §6.1 命令总表）。"""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
