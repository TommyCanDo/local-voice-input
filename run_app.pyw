"""无黑框入口脚本（由 pythonw.exe 直接运行）。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
os.chdir(ROOT_DIR)
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.main import main

if __name__ == "__main__":
    raise SystemExit(main())
