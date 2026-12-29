#!/bin/bash
# 双击通过 macOS「终端」只读读取当前企业微信窗口（避免重启 Kimi）
cd "$(dirname "$0")" || exit 1
export PYTHONPATH="$PWD"
export no_proxy="127.0.0.1,localhost"
export NO_PROXY="127.0.0.1,localhost"
echo "==================================================="
echo "  企业微信真实窗口只读读取（终端桥接）"
echo "  首次运行请在弹出的权限提示中授权给【终端 Terminal】"
echo "  全程只读，不会点击审批按钮，不会修改任何单据"
echo "==================================================="
.venv/bin/python tools/mac_wecom_reader.py
echo ""
