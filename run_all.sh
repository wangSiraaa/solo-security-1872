#!/usr/bin/env bash
# 完全离线的共享光纤教具：一键复跑（仅依赖 Python3 标准库）。
set -euo pipefail
cd "$(dirname "$0")"

echo
echo "== 0/5 自测数值核心（分数单纯形 + 多面体） =="
python3 tests/test_lp_core.py
python3 tests/test_framing.py

echo
echo "== 1/5 由虚构真值生成区间观测（仅生成器与最终核验可读真值） =="
python3 tools/make_observations.py

echo
echo "== 2/5 维护分析：区间观测 -> 损耗可行多面体 -> 签发维护依据 =="
python3 src/patrol_analysis.py

echo
echo "== 3/5 接入台：门禁 + 双方案调度 + 双驱动 + 重组核验 + 两笔反事实 =="
python3 src/verify.py

echo
echo "== 3b/5 接入台用移交半平面独立重建复核 =="
python3 src/access_desk_check.py

echo
echo "== 4/5 救护演练：分片签收链 + 错箱/缺帧 + 唯一兑付（两机制）+ 付款门禁 =="
python3 src/relief_verify.py
python3 tests/test_relief.py

echo
echo "== 5/5 端到端回归断言 =="
python3 tests/test_end_to_end.py

echo
echo "全部完成。产物见 outputs/ ："
ls -1 outputs/
