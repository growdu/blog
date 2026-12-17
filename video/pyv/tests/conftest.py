import sys
from pathlib import Path

# video/pyv/tests/conftest.py → parents[2] 是仓库根
REPO_ROOT = Path(__file__).resolve().parents[3]
for extra in (REPO_ROOT / "video",):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))
