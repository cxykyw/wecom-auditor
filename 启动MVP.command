#!/bin/bash
# 双击即可在 Mac 上启动本地审批核验工作台
cd "$(dirname "$0")" || exit 1
export PYTHONPATH="$PWD"
export no_proxy="127.0.0.1,localhost"
export NO_PROXY="127.0.0.1,localhost"

if [ ! -x ".venv/bin/python" ]; then
  echo "未找到项目虚拟环境 .venv，请先按 README 初始化环境。"
  read -r -p "按回车关闭..."
  exit 1
fi

exec .venv/bin/python -m app.cli serve --port 8765 --open
