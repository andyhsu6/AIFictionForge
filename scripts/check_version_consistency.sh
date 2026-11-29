#!/usr/bin/env bash
# 版本号一致性判据的唯一实现。release.sh 与人工都调它，禁止再出现第二份口径。
# 用法: check_version_consistency.sh [--root <dir>] [--ignore-tag-anchor]
#       check_version_consistency.sh [--root <dir>] --print-anchor        # 只吐可达锚点原始值
#       check_version_consistency.sh [--root <dir>] --print-top-section   # 只吐顶部小节原始值
# 退出码: 0=绿 1=有任一判据失败 2=参数/前置条件不成立（判据根本没跑，不得当成绿）
# 查询模式复用同一份判据，退出码另有含义: 0=取到值 3=确实没有 2=取值命令本身失败。
# 3 与 2 必须分开：调用方把"git 报错了"当成"没有锚点"继续跑，就会在错误前提上发版。
set -uo pipefail

usage() {
  echo "用法: check_version_consistency.sh [--root <dir>] [--ignore-tag-anchor]" >&2
  echo "      check_version_consistency.sh [--root <dir>] --print-anchor | --print-top-section" >&2
}

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
IGNORE_TAG_ANCHOR=0
PRINT_ANCHOR=0
PRINT_TOP_SECTION=0
while [ $# -gt 0 ]; do
  case "$1" in
    --root)
      [ $# -ge 2 ] || { echo "错误: --root 后面缺少目录参数" >&2; usage; exit 2; }
      ROOT="$2"; shift 2 ;;
    --ignore-tag-anchor) IGNORE_TAG_ANCHOR=1; shift ;;
    --print-anchor) PRINT_ANCHOR=1; shift ;;
    --print-top-section) PRINT_TOP_SECTION=1; shift ;;
    *) echo "未知参数: $1" >&2; usage; exit 2 ;;
  esac
done
# --root 必须归一化并确认它本身就是仓库根，否则三处会静默出错：
# 相对路径让下面的 node -p require() 解析不到文件；git -C 会从传入目录向上走到任何
# 外层仓库、拿别人的 tag 判绿；而 git 的 --show-toplevel 返回**物理**路径（macOS 上
# /tmp、/var/folders 都是符号链接），所以两边统一用 pwd -P 再比较。
ROOT_ABS="$(cd "$ROOT" 2>/dev/null && pwd -P)" \
  || { echo "错误: --root 不可进入: $ROOT" >&2; exit 2; }
[ "$(git -C "$ROOT_ABS" rev-parse --show-toplevel 2>/dev/null)" = "$ROOT_ABS" ] \
  || { echo "错误: --root 不是 git 仓库根: ${ROOT_ABS}（判据会借用外层仓库的 tag）" >&2; exit 2; }
ROOT="$ROOT_ABS"

PKG="$ROOT/frontend/package.json"
LOG="$ROOT/CHANGELOG.md"
ERRORS=0
err() { echo "  ✗ $1" >&2; ERRORS=$((ERRORS+1)); }

# --- 判据实现（只此一份；release.sh 走 --print-* 查询，禁止自己再算一遍）---
# 返回码: 0=取到值（stdout 一行原始值） 3=确实没有 2=取值的命令本身失败（stderr 已带原因）
# 2 与 3 分开是硬要求：调用方用 `|| true` 把两者揉成一团时，一次 git 故障会被读成
# "本线还没有锚点"，prepare 便会在完全错误的前提上继续改号。
find_anchor() {
  local err rc out
  err="$(mktemp -t anchorerr)" || { echo "错误: 无法创建临时文件" >&2; return 2; }
  out="$(git -C "$ROOT" tag --merged HEAD --sort=-v:refname 'v*' 2>"$err")"; rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "git tag --merged HEAD 执行失败（rc=${rc}）: $(head -3 "$err" | tr '\n' ' ')" >&2
    rm -f "$err"; return 2
  fi
  rm -f "$err"
  # 取"第一行"必须让读端把管道读到 EOF。`head -1` 读到一行就关管道，printf 吃到 EPIPE，
  # 整条管道的 rc 变成 141。本脚本没有 set -e，所以今天这个 141 是被**静静吞掉**的：
  # 值看着仍然对，但"管道坏过"这件事没有任何人知道——而 release.sh 的 ship 里同型写法
  # （`git log | awk '… exit'`）在 753 提交的历史上就是直接零输出中止的。
  # 故两件事一起做：改用读到 EOF 的 sed -n '1p'，并把管道状态显式化成 rc=2，
  # 绝不允许拿一条被截断过的结果去判版本锚点。
  if ! out="$(printf '%s\n' "$out" | sed -n '1p')"; then
    echo "读取 git tag --merged HEAD 的输出失败（管道没读到 EOF，结果可能被截断）" >&2; return 2
  fi
  [ -n "$out" ] || return 3
  printf '%s\n' "$out"
}

find_top_section() {
  local rc value
  [ -f "$LOG" ] || { echo "找不到 $LOG" >&2; return 2; }
  value="$(awk '/^## \[/ && $0 !~ /^## \[Unreleased\]/ { sub(/^## \[/,""); sub(/\].*$/,""); print; exit }' "$LOG")"; rc=$?
  [ "$rc" -eq 0 ] || { echo "awk 读取 $LOG 失败（rc=${rc}）" >&2; return 2; }
  [ -n "$value" ] || return 3
  printf '%s\n' "$value"
}

# --- 查询模式：只吐原始值，不参与一致性判定（也不要求 node / package.json 可读）---
if [ "$PRINT_ANCHOR" -eq 1 ] || [ "$PRINT_TOP_SECTION" -eq 1 ]; then
  { [ "$PRINT_ANCHOR" -eq 1 ] && [ "$PRINT_TOP_SECTION" -eq 1 ]; } \
    && { echo "错误: --print-anchor 与 --print-top-section 互斥" >&2; usage; exit 2; }
  if [ "$PRINT_ANCHOR" -eq 1 ]; then
    query_value="$(find_anchor)" || exit $?
  else
    query_value="$(find_top_section)" || exit $?
  fi
  printf '%s\n' "$query_value"
  exit 0
fi

# --- 判据 1: 真源 == CHANGELOG 顶部小节 == 可达锚点 ---
[ -f "$PKG" ] || { echo "找不到 $PKG" >&2; exit 1; }
[ -f "$LOG" ] || { echo "找不到 $LOG" >&2; exit 1; }

# node 缺失或 package.json 语法坏掉时必须响：把 stderr 丢掉只会得到一个空的 pkg_ver，
# 然后报出一条指向错误方向的"不是纯 SemVer（读到: ''）"。
command -v node >/dev/null 2>&1 || { echo "错误: 找不到 node，无法读取真源 version" >&2; exit 2; }
node_err="$(mktemp -t vercheck)" || { echo "错误: 无法创建临时文件" >&2; exit 2; }
pkg_ver="$(node -e 'const v = require(process.argv[1]).version; if (typeof v === "string") process.stdout.write(v);' "$PKG" 2>"$node_err")"
# node 的 SyntaxError 在第 5 行（前 3 行只有 "throw err" 噪音），所以取 6 行
[ -s "$node_err" ] && { echo "  · node 读取 $PKG 的 stderr：" >&2; head -6 "$node_err" >&2; }
rm -f "$node_err"
if [ -z "$pkg_ver" ]; then
  err "从 package.json 读不到 version（node 失败或字段缺失，见上面 stderr）"
elif ! printf '%s' "$pkg_ver" | grep -qE '^[0-9]+\.[0-9]+\.[0-9]+$'; then
  err "package.json 的 version 不是纯 SemVer（读到: '$pkg_ver'）"
fi

# 第一个非 Unreleased 的 ## [..] 小节号（判据实现见上面的 find_top_section，与 --print-top-section 同源）
top_sec="$(find_top_section)"; top_rc=$?
if [ "$top_rc" -eq 2 ]; then
  err "CHANGELOG 顶部小节无法判定（读取失败，原因见上面 stderr）"
elif [ -z "$top_sec" ]; then
  err "CHANGELOG 里找不到任何已发布小节"
elif ! printf '%s' "$top_sec" | grep -qE '^[0-9]+\.[0-9]+\.[0-9]+$'; then
  err "CHANGELOG 顶部小节号形状非法（要求不带 v 的 SemVer，读到: '$top_sec'）"
fi

[ -n "$pkg_ver" ] && [ -n "$top_sec" ] && [ "$pkg_ver" != "$top_sec" ] \
  && err "真源与 CHANGELOG 不等: package.json=$pkg_ver / CHANGELOG=$top_sec"

# --- 判据 2: 锚点必须取 HEAD 可达 tag（本仓库上游 tag 全部悬空）---
# 判据实现见上面的 find_anchor，与 --print-anchor 同源；rc=2 是"git 本身失败"，
# 绝不能和 rc=3"确实没有可达 tag"混成一条——后者是合法的降级前提，前者不是。
anchor="$(find_anchor)"; anchor_rc=$?
if [ "$anchor_rc" -eq 2 ]; then
  err "可达锚点无法判定（git tag 报错，原因见上面 stderr），本次未做 tag 环比较"
elif [ -z "$anchor" ]; then
  if [ "$IGNORE_TAG_ANCHOR" -eq 1 ]; then
    echo "  · 无可达 tag 锚点，已按 --ignore-tag-anchor 跳过 tag 比较（仅适用于首个可达 tag 之前窗口或 prepare 阶段）"
  else
    err "无可达 tag 锚点。首个可达 tag 之前窗口或 prepare 阶段必须显式传 --ignore-tag-anchor"
  fi
else
  anchor_ver="${anchor#v}"
  # 有锚点却主动降级同样要留痕：否则"这一次比较被跳过了"完全不可审计
  if [ "$IGNORE_TAG_ANCHOR" -eq 1 ]; then
    echo "  · 已按 --ignore-tag-anchor 跳过与可达锚点 $anchor 的比较"
  elif [ -n "$pkg_ver" ] && [ "$pkg_ver" != "$anchor_ver" ]; then
    err "真源与可达锚点不等: package.json=$pkg_ver / tag=$anchor"
  fi
fi

# --- 判据 3: 锚定字面量检查（防兜底号复活）---
# 刻意不做全文件 semver 扫描：那会命中 0.0.0.0 / 127.0.0.1（实测 .env.example 多处 IP）。
# 规则: 凡以 APP_VERSION / VITE_APP_VERSION / app_version / __version__ 为左值的赋值，
# 其默认/兜底不得是版本号字面量。
check_absent() {
  local file="$1" pattern="$2" label="$3" rc
  [ -f "$ROOT/$file" ] || { err "$label: 找不到 $file"; return; }
  grep -qE -- "$pattern" "$ROOT/$file"; rc=$?
  # rc=1 才是"没命中"（绿）；rc>=2 是"模式根本没执行"（BSD grep 对坏 ERE 报 rc=2）。
  # 用 if grep 就分不出这两者，坏模式会被当成绿——本仓库刻意没有 CI 门，这类失败必须响。
  if [ "$rc" -gt 1 ]; then
    err "$label: 模式无法执行（grep rc=${rc}）: $pattern"
  elif [ "$rc" -eq 0 ]; then
    # ${pattern} 必须带花括号：bash 5.3 在 UTF-8 locale（macOS 常态，en_US.UTF-8 /
    # zh_CN.UTF-8）下会把紧跟的全角"）"字节吞进变量名，set -u 直接以"未绑定的变量"
    # 崩掉，判据名称根本报不出来；C/POSIX 下反而没事，别把风险方向搞反。
    err "$label: $file 里出现被禁的字面量（模式 ${pattern}）"
    grep -nE -- "$pattern" "$ROOT/$file" | head -3 >&2 2>/dev/null || true
  fi
}
check_absent backend/.env.example          '^APP_VERSION='                                     '.env.example 不许声明 APP_VERSION'
# 这一条单独用双引号：字符类里要同时放单引号与双引号，漏掉双引号会让 "1.5.4" 形态逃过判据。
# 且"或"必须写成 [|][|] 不能写成 ||：BSD grep 的 ERE 把 || 当成两个空分支，直接报
# "empty (sub)expression"（rc=2）。别"顺手简化"回去——判据 3 的 rc 守卫现在会让它响，
# 但在守卫之前那样改会让 version.ts 这条静默变成抓不到东西的绿。
check_absent frontend/src/config/version.ts "VITE_APP_VERSION[[:space:]]*([|][|]|[?][?])[[:space:]]*['\"][0-9]+\.[0-9]+\.[0-9]+" 'version.ts 不许有版本字面量兜底'
# 后端两处同名兜底：它们各自抄了一份旧版本号，且真被消费（main.py 把它喂给 FastAPI →
# /docs 与 /openapi.json）。只清前端的话，空串 APP_VERSION 会让 /docs 显示空版本，
# 写死兜底号则会让后端永远报旧号。同样只锚左值，不做全文件 semver 扫描。
# 双引号理由同 version.ts：字符类里要同时出现单引号与双引号。
# 放宽处（评审发现的两个漏网形状）：等号右边允许套一层 Field(...)（含 Field(default=...)
# 与 Field("x") 位置参写法），左值名后允许类型标注（: str / : Final[str] 之类，用 [^=]*
# 吃到第一个 = 为止，所以 default_factory=resolve_app_version 这种合法形态不会命中）。
# 两条都必须 ^[[:space:]]* 锚住行首 + 紧跟左值名：这样 app_version_note / __version_info__
# 这类近亲名与文件其它位置的 semver 形状字面量不误伤，纯注释行也不会被牵连——连注释掉的
# 赋值一起放过（不值得追），因为在 config.py 写注释解释历史版本号本身必须合法。
check_absent backend/app/config.py "^[[:space:]]*app_version[[:space:]]*(:[[:space:]]*[^=]*)?[[:space:]]*=[[:space:]]*(Field[(][[:space:]]*(default[[:space:]]*=[[:space:]]*)?)?['\"][0-9]+\.[0-9]+\.[0-9]+" 'config.py 不许有 app_version 字面量默认'
check_absent backend/app/__init__.py "^[[:space:]]*__version__[[:space:]]*(:[[:space:]]*[^=]*)?[[:space:]]*=[[:space:]]*(Field[(][[:space:]]*(default[[:space:]]*=[[:space:]]*)?)?['\"][0-9]+\.[0-9]+\.[0-9]+" '__init__.py 不许有 __version__ 字面量'

if [ "$ERRORS" -gt 0 ]; then
  echo "一致性检查失败（$ERRORS 项）" >&2; exit 1
fi
echo "一致性检查通过"
