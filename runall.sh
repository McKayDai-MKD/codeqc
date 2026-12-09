#!/usr/bin/env bash
# 全部测试。任何一项失败即退出。
#
# 不需要 OCR 模型的测试先跑（快，CI 也跑这些）；
# 需要模型的放后面（慢，且依赖 paddleocr 已安装）。

set -u
cd "$(dirname "$0")"

PY=${PYTHON:-python3}
[ -x "/opt/codeqc/venv/bin/python" ] && PY="/opt/codeqc/venv/bin/python"

export PYTHONPATH="$PWD/src"
PASS=0
FAIL=0
FAILED=()

echo "════════════════════════════════════════════"
echo "  codeqc 全套测试"
echo "  解释器：$PY"
echo "════════════════════════════════════════════"
echo

run_py() {
  local f="$1"
  if [ ! -f "$f" ]; then
    echo "▶ $f  （不存在，跳过）"
    return
  fi
  echo "▶ $f"
  if out=$("$PY" "$f" 2>&1); then
    echo "$out" | grep -E "^通过|全部通过" | tail -2
    PASS=$((PASS + 1))
  else
    echo "$out" | tail -25
    FAIL=$((FAIL + 1))
    FAILED+=("$f")
  fi
  echo
}

# 不依赖 OCR 模型的（顺序无关，快）
run_py tests/test_config.py
run_py tests/test_trigger.py
run_py tests/test_engine.py
run_py tests/test_io_comm.py
run_py tests/test_record.py
run_py tests/test_camera.py

# 质量量化：纯 CPU，不需要 OCR 模型
# 走 pytest（这两个文件是标准 pytest 写法，不是脚本式）
echo "▶ tests/test_quality.py + test_quality_regressions.py"
if out=$(PYTHONPATH="$PWD/src" "$PY" -m pytest tests/test_quality.py \
        tests/test_quality_regressions.py tests/test_quality_standards.py \
        tests/test_verifier.py tests/test_baseline.py tests/test_alerting.py tests/test_record_metrics.py -q 2>&1); then
  echo "$out" | tail -2
  PASS=$((PASS + 1))
else
  echo "$out" | tail -25
  FAIL=$((FAIL + 1))
  FAILED+=("tests/test_quality*.py")
fi
echo

# 依赖 OCR 模型的（慢）
run_py tests/test_ocr.py
run_py tests/test_ocv.py
run_py tests/test_code_reader.py
run_py tests/test_preprocess.py
run_py tests/test_inference.py
run_py tests/test_worker.py
run_py tests/test_ui.py
run_py tests/test_fullchain.py
run_py tests/test_e2e.py

# 运维层
run_py tests/test_upgrade.py
run_py tests/test_agent.py

echo "════════════════════════════════════════════"
if [ "$FAIL" -eq 0 ]; then
  echo "  全部套件通过 ✅  ($PASS 个文件)"
else
  echo "  $FAIL 个套件失败 ❌"
  for f in "${FAILED[@]}"; do echo "    - $f"; done
fi
echo "════════════════════════════════════════════"
exit $([ "$FAIL" -eq 0 ] && echo 0 || echo 1)
