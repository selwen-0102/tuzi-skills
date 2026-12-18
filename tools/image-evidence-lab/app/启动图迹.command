#!/bin/bash
set -e
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  echo '缺少运行环境，请先阅读 使用说明.md 配置 Python 3.12 与依赖。'
  read -r -p '按回车关闭'
  exit 1
fi
exec .venv/bin/python server.py --host 0.0.0.0 --port 8917
