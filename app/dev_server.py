"""兼容 `npm run dev -- --port 7100` 的本地预览入口（纯 Python，无 Node 依赖）。"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.config import load_config  # noqa: E402


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "7100")))
    args, _unknown = parser.parse_known_args()
    from app.server import serve

    serve(load_config(), host=args.host, port=args.port, open_browser=False)


if __name__ == "__main__":
    main()
