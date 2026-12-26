#!/bin/sh
# 全量自检（并行版）—— 所有套件各自独立 cwd 运行，互不干扰日志与临时文件。
#
# 用法：
#   sh run_tests.sh                     # 使用现有 PYTHONPATH 里的 KiraAI 框架
#   KIRA_FW=/path/to/KiraAI sh run_tests.sh
#
# 说明：
#   - 框架日志会写 <cwd>/data/log.log；每个套件用独立临时 cwd，避免并发写同一个日志文件。
#   - 任何套件失败或被 timeout 杀掉都会让脚本以非 0 退出（不会假绿）。
#   - 串行模式：XMLFIX_TEST_SEQUENTIAL=1 sh run_tests.sh
#   - 并发默认 2 路（Android 沙箱进程数有限，开太多会被系统杀；本机 10 套约 20 秒）
set -u
cd "$(dirname "$0")" || exit 1
ROOT=$(pwd)

if [ -n "${KIRA_FW:-}" ]; then
  if [ -d "$KIRA_FW/core" ]; then
    PYTHONPATH="$KIRA_FW${PYTHONPATH:+:$PYTHONPATH}"
    export PYTHONPATH
  else
    echo "[warn] KIRA_FW=$KIRA_FW 不像 KiraAI 框架目录（缺 core/），仍按原样尝试"
  fi
fi

TESTS="
tests/test_fixer.py
tests/test_migration.py
tests/test_orphan_debris.py
tests/test_stream_peers.py
tests/test_tool_rescue.py
tests/test_unregistered_tags.py
tests/test_v170.py
tests/test_property.py
tests/test_v352_rescue_lifecycle.py
tests/verify_design_intent.py
tests/verify_no_slow_path.py
"

WORK=$(mktemp -d "${TMPDIR:-/tmp}/xmlfix_tests.XXXXXX") || exit 1
trap 'rm -rf "$WORK"' EXIT INT TERM

run_one() {
  t="$1"
  name=$(basename "$t" .py)
  d="$WORK/$name"
  mkdir -p "$d/data"
  ( cd "$d" && timeout -k 5 "${XMLFIX_TEST_TIMEOUT:-180}" python3 "$ROOT/$t" ) \
    > "$WORK/$name.log" 2>&1
  echo $? > "$WORK/$name.rc"
}

JOBS=${XMLFIX_TEST_JOBS:-2}
case "$JOBS" in ''|*[!0-9]*) JOBS=2 ;; esac
[ "$JOBS" -ge 1 ] || JOBS=1

if [ "${XMLFIX_TEST_SEQUENTIAL:-0}" = "1" ]; then
  for t in $TESTS; do run_one "$t"; done
else
  # 分批并行（默认 4 路）：proot 沙箱里 10 路并发会互相拖慢甚至超时
  batch=""
  n=0
  for t in $TESTS; do
    run_one "$t" &
    batch="$batch $!"
    n=$((n + 1))
    if [ "$n" -ge "$JOBS" ]; then
      wait $batch
      batch=""; n=0
    fi
  done
  [ -n "$batch" ] && wait $batch
fi

fail=0
total=0
echo "════ xml_tag_fixer 全量自检 ════"
for t in $TESTS; do
  total=$((total + 1))
  name=$(basename "$t" .py)
  rc=$(cat "$WORK/$name.rc" 2>/dev/null || echo 1)
  if [ "$rc" = "0" ]; then
    line=$(tail -3 "$WORK/$name.log" | tr '\n' ' ')
    printf '✅ %-32s rc=0  %s\n' "$name" "$line"
  else
    fail=$((fail + 1))
    printf '❌ %-32s rc=%s\n' "$name" "$rc"
    tail -15 "$WORK/$name.log" | sed 's/^/     /'
  fi
done

if [ "$fail" -gt 0 ]; then
  echo "结果：$((total - fail))/$total 通过，$fail 失败"
  exit 1
fi
echo "结果：$total/$total 全部通过"
exit 0
