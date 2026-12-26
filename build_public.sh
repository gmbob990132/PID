#!/bin/bash
# 生成"公开版"站点到 dist/：不含技术指标分析（页面入口、tech_api、tech_config 都不带）
set -euo pipefail
cd "$(dirname "$0")"
rm -rf dist && mkdir dist
cp index.html dist/
[ -d vendor ] && cp -r vendor dist/
for d in api valuation_api erp_api metals_api agri_api coal_api etf_api macro_api us_api flow_api; do
  [ -d "$d" ] && cp -r "$d" dist/
done
# 删掉"技术指标分析"按钮
sed -i '/const tc=document.createElement/,/bar.appendChild(tc);/d' dist/index.html
if grep -q 'textContent="技术指标分析"' dist/index.html; then echo "错误：技术指标按钮没有删干净" >&2; exit 1; fi
# 删掉"T助手"按钮（仅内部版）
sed -i '/const tz=document.createElement/,/bar.appendChild(tz);/d' dist/index.html
if grep -q 'textContent="T助手"' dist/index.html; then echo "错误：T助手按钮没有删干净" >&2; exit 1; fi
# 删掉"量化"按钮（仅内部版）
sed -i '/const qt=document.createElement/,/bar.appendChild(qt);/d' dist/index.html
if grep -q 'textContent="量化"' dist/index.html; then echo "错误：量化按钮没有删干净" >&2; exit 1; fi
# 删掉"期权作战台"按钮（仅内部版，含个人账户隐私）
sed -i '/const op=document.createElement/,/bar.appendChild(op);/d' dist/index.html
if grep -q 'textContent="期权作战台"' dist/index.html; then echo "错误：期权作战台按钮没有删干净" >&2; exit 1; fi
if ls dist | grep -q '^t_api'; then echo "错误：dist 里混进了 t_api 目录" >&2; exit 1; fi
if ls dist | grep -q '^quant'; then echo "错误：dist 里混进了 quant 目录" >&2; exit 1; fi
if ls dist | grep -q '^options'; then echo "错误：dist 里混进了 options 目录" >&2; exit 1; fi
if ls dist | grep -q '^tech'; then echo "错误：dist 里混进了 tech 目录" >&2; exit 1; fi
touch dist/.nojekyll
echo "公开版已生成：dist/（$(du -sh dist | cut -f1)）"
