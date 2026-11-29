#!/usr/bin/env bash
# 一致性判据的可证伪测试。基线必须先绿，再逐个变异要求变红。
set -uo pipefail

REPO="${REPO:-$(cd "$(dirname "$0")/../.." && pwd)}"
CHECKER="$REPO/scripts/check_version_consistency.sh"
# 本次运行的全部临时物（夹具、notes、shim、bare 远程）都住在这个父目录下。
# 以前只写 FIX="$(mktemp -d)/fixture"，父目录没人收，跑一次留一个（实测攒了 90 个）。
TMPROOT="$(mktemp -d)"
trap 'rm -rf "$TMPROOT"' EXIT
FIX="$TMPROOT/fixture"
# 夹具的 bare 远程；名字必须与 release.sh 的默认 REMOTE 同源，否则"打印的远程名"与
# "实际存在的远程"是两回事，T5 的复制粘贴验证就抓不到写错远程名的缺陷。
REMOTE_BARE="$TMPROOT/fixture-remote.git"
RELEASE_REMOTE_DEFAULT="${RELEASE_REMOTE:-andy}"
FAILED=0

pass() { echo "  ok   - $1"; }
bad()  { echo "  FAIL - $1"; FAILED=$((FAILED+1)); }

# 变红还不够：必须"因预期判据变红"。仍绿 = 判据没生效；红了但没点名判据 = 因崩溃等
# 错误原因而死，只断言退出码的测试照样会打 ok。读调用方刚捕获的 rc/out；只有原因对
# 了才返回 0，调用方随后追加更细的断言并自己 pass，保证每条变异只计一次。
assert_red_because() {
  local label="$1" reason="$2"
  [ "$rc" -ne 0 ] || { bad "${label}：本该变红却仍绿（判据没生效）"; return 1; }
  [[ "$out" == *"$reason"* ]] || { bad "${label}：红了，但原因不是「${reason}」：$out"; return 1; }
}

# 造一个最小夹具：$FIX/frontend/package.json + CHANGELOG.md + 版本承载文件
make_fixture() {
  local ver="$1" top="$2"
  rm -rf "$FIX"; mkdir -p "$FIX/frontend/src/config" "$FIX/backend/app" "$FIX/scripts"
  printf '{"name":"fe","version":"%s"}\n' "$ver" > "$FIX/frontend/package.json"
  # Unreleased 之下必须留一条正文：Task 6 变异 M 用它证明 prepare 只"插新小节"，
  # 从不碰 [Unreleased] 的内容。
  printf '# Changelog\n\n## [Unreleased]\n\n- pending item\n\n## [%s]\n\n- x\n' "$top" > "$FIX/CHANGELOG.md"
  : > "$FIX/backend/.env.example"
  # 判据 3 逐条 check_absent 的文件必须都在，否则"找不到文件"会把基线染红
  : > "$FIX/backend/app/config.py"
  : > "$FIX/backend/app/__init__.py"
  : > "$FIX/frontend/src/config/version.ts"
  cp "$CHECKER" "$FIX/scripts/check_version_consistency.sh"
  # 真实 bare 远程，名字就是 release.sh 默认要 push 的那个（andy）。有了它，
  # "不 push"才是可观测事实：push 会真的成功，所以远程空着 = 确实没人 push 过，
  # 而不是"夹具没配远程，push 必然失败"那种假绿。
  rm -rf "$REMOTE_BARE"; git init -q --bare "$REMOTE_BARE"
  # 必须显式 -b main：release.sh 的 prepare 要求当前分支是 main，
  # 若夹具落在 master，prepare 会因"分支不对"而死，变异 J 就会因错误原因被判通过。
  # 先写仓库级身份：prepare 自己会 commit，不能依赖操作机的全局 user.email
  # （全局身份缺失时 prepare 会死在 commit 上，正向用例便因错误原因变红）。
  ( cd "$FIX" && git init -q -b main \
    && git config user.email t@t && git config user.name t \
    && git remote add "$RELEASE_REMOTE_DEFAULT" "$REMOTE_BARE" \
    && git add -A && git -c user.email=t@t -c user.name=t commit -qm init )
}

echo "== T1 锚定字面量检查 =="

# 每个变异前重置夹具：make_fixture 会 rm -rf 重建，变异之间必须互不污染，
# 否则变异 A 抄进 version.ts 的字面量会残留到反向用例 C/D，让它们因错误原因变红。
# tag v2.0.0 一并重建，保证判据 1/2 介入后 T1 的反向用例仍是"只有判据 3 在说话"。
reset_fixture() { make_fixture 2.0.0 2.0.0; ( cd "$FIX" && git tag v2.0.0 ); }

# 基线：干净夹具必须绿
reset_fixture
if bash "$CHECKER" --root "$FIX" >/dev/null 2>&1; then pass "基线全绿"; else bad "基线本该绿却红了"; fi

# 变异 A：把兜底号抄回 version.ts → 必须红
reset_fixture
printf 'export const v = import.meta.env.VITE_APP_VERSION || %s;\n' "'1.5.4'" > "$FIX/frontend/src/config/version.ts"
out="$(bash "$CHECKER" --root "$FIX" 2>&1)"; rc=$?
# 计划 Step 3 备注要求：报错里能看到具体行号
if assert_red_because "抄回兜底号" "version.ts 不许有版本字面量兜底"; then
  grep -qE '^[0-9]+:' <<< "$out" && pass "抄回兜底号被挡" || bad "抄回兜底号红了，但报错里没有具体行号：$out"
fi

# 变异 B：.env.example 声明 APP_VERSION → 必须红
reset_fixture
printf 'APP_VERSION=1.5.4\n' >> "$FIX/backend/.env.example"
out="$(bash "$CHECKER" --root "$FIX" 2>&1)"; rc=$?
if assert_red_because ".env.example 声明 APP_VERSION" ".env.example 不许声明 APP_VERSION"; then
  grep -qE '^[0-9]+:' <<< "$out" && pass ".env.example 声明 APP_VERSION 被挡" || bad ".env.example 声明 APP_VERSION 红了，但报错里没有具体行号：$out"
fi

# 反向用例 C：.env.example 非 APP_VERSION 字段及注释行不得误伤（证明只锚未注释 ^APP_VERSION=）
reset_fixture
printf 'APP_NAME=AIFictionForge\nAPP_HOST=0.0.0.0\n# APP_VERSION=1.5.4\n' >> "$FIX/backend/.env.example"
if bash "$CHECKER" --root "$FIX" >/dev/null 2>&1; then pass ".env.example 无关配置与注释未误伤"; else bad ".env.example 判据过宽，误伤普通配置或注释"; fi

# 变异 K：把兜底号抄回 config.py 的 app_version 默认值 → 必须红
reset_fixture
printf '    app_version: str = "1.5.4"\n' >> "$FIX/backend/app/config.py"
out="$(bash "$CHECKER" --root "$FIX" 2>&1)"; rc=$?
if assert_red_because "config.py 抄回 app_version 字面量" "config.py 不许有 app_version 字面量默认"; then
  grep -qE '^[0-9]+:' <<< "$out" && pass "config.py app_version 字面量被挡" || bad "config.py app_version 字面量红了，但报错里没有具体行号：$out"
fi

# 变异 L：包级 __version__ 复活 → 必须红
reset_fixture
printf '__version__ = "1.5.4"\n' >> "$FIX/backend/app/__init__.py"
out="$(bash "$CHECKER" --root "$FIX" 2>&1)"; rc=$?
if assert_red_because "__init__.py __version__ 字面量" "__init__.py 不许有 __version__ 字面量"; then
  grep -qE '^[0-9]+:' <<< "$out" && pass "__init__.py __version__ 字面量被挡" || bad "__init__.py __version__ 字面量红了，但报错里没有具体行号：$out"
fi

# 反向用例 M：config.py 里与 app_version 无关的 semver 形状字面量不得误伤
# （K 只锚左值 app_version；换成别的左值就必须绿——这正是"非全文件扫描"的证明）
reset_fixture
printf 'MIN_CONTEXT_WINDOW_TOKENS: int = 900000\nUPSTREAM_CLIENT_FLOOR = "1.2.3"\napp_version_note = "9.9.9"\n' >> "$FIX/backend/app/config.py"
if bash "$CHECKER" --root "$FIX" >/dev/null 2>&1; then pass "config.py 无关 semver 未误伤"; else bad "config.py 判据过宽，成了全文件 semver 扫描"; fi

# 反向用例 N：__version_info__ 这类近亲标识符不得被 __version__ 判据牵连
reset_fixture
printf '__version_info__ = "1.5.4"\nOTHER = __version__\n' >> "$FIX/backend/app/__init__.py"
if bash "$CHECKER" --root "$FIX" >/dev/null 2>&1; then pass "__version_info__ 未被牵连"; else bad "__version__ 判据过宽，牵连 __version_info__"; fi

# 变异 O（评审漏网形状 1）：字面量被 Field(default=...) 包一层后曾完全躲过判据
reset_fixture
printf '    app_version: str = Field(default="1.5.4")\n' >> "$FIX/backend/app/config.py"
out="$(bash "$CHECKER" --root "$FIX" 2>&1)"; rc=$?
assert_red_because "config.py Field 包住的 app_version 字面量" "config.py 不许有 app_version 字面量默认" \
  && pass "config.py Field(default=..) 字面量被挡"

# 变异 P（评审漏网形状 2）：带类型标注的模块级 __version__ 曾躲过（旧模式不接受 ": str"）
reset_fixture
printf '__version__: str = "1.5.4"\n' >> "$FIX/backend/app/__init__.py"
out="$(bash "$CHECKER" --root "$FIX" 2>&1)"; rc=$?
assert_red_because "__init__.py 带标注的 __version__ 字面量" "__init__.py 不许有 __version__ 字面量" \
  && pass "__init__.py 带标注 __version__ 字面量被挡"

# 反向用例 Q：放宽到 Field/标注之后，解释历史版本号的纯注释行仍必须为绿
# （行首锚定的价值所在：注释里出现 app_version + 1.5.4 不是赋值）
reset_fixture
printf '# 历史兜底号 1.5.4 曾写死在 app_version 默认值里，现由 version 文件解析\n' >> "$FIX/backend/app/config.py"
printf '# __version__ 曾在此写死 1.5.4，已删\n' >> "$FIX/backend/app/__init__.py"
if bash "$CHECKER" --root "$FIX" >/dev/null 2>&1; then pass "解释历史版本号的注释未误伤"; else bad "判据过宽，注释行被当成赋值"; fi

echo "== T2 三源一致 / 可达锚点 / 形状 =="

# 基线（make_fixture 已含 tag v2.0.0 且三处一致）
make_fixture 2.0.0 2.0.0; ( cd "$FIX" && git tag v2.0.0 )
if bash "$CHECKER" --root "$FIX" >/dev/null 2>&1; then pass "三源一致为绿"; else bad "一致态被判红"; fi

# 变异 E：package.json 与 CHANGELOG 小节不等 → 红
# 只断言退出码的话，夹具被无关原因搞崩（比如根目录校验不过而 exit 2）也会算通过。
make_fixture 2.0.1 2.0.0; ( cd "$FIX" && git tag v2.0.0 )
out="$(bash "$CHECKER" --root "$FIX" --ignore-tag-anchor 2>&1)"; rc=$?
assert_red_because "两源不等" "真源与 CHANGELOG 不等" && pass "两源不等被挡"

# 变异 F：小节号带 v 前缀 → 红（形状违规必须在 prepare 阶段挡住）
# 只断言退出码不够：夹具里 2.0.1 != v2.0.1，删掉形状判据后两源不等仍会让它红，
# F 就永远测不到形状判据（装饰性断言）。必须点名形状文案，见 A/B 同型处理。
make_fixture 2.0.1 v2.0.1
out="$(bash "$CHECKER" --root "$FIX" --ignore-tag-anchor 2>&1)"; rc=$?
assert_red_because "v 前缀小节" "顶部小节号形状非法" && pass "v 前缀小节被挡"

# 变异 G：锚点存在但与真源不等，且未传 --ignore-tag-anchor → 红
# 同 F：断言原因，避免被其它判据的红灯"顶包"。
make_fixture 2.0.1 2.0.1; ( cd "$FIX" && git tag v9.9.9 )
out="$(bash "$CHECKER" --root "$FIX" 2>&1)"; rc=$?
assert_red_because "锚点不等" "真源与可达锚点不等" && pass "锚点不等被挡"

# 变异 H：反向证明「可达性过滤」真在工作——造一个 HEAD 不可达的 tag，必须仍绿
make_fixture 2.0.0 2.0.0; ( cd "$FIX" && git tag v2.0.0 && git checkout -qb orphan && git commit -q --allow-empty -m x && git tag v9.9.9 && git checkout -q - )
if bash "$CHECKER" --root "$FIX" >/dev/null 2>&1; then pass "不可达 tag 不参与比较"; else bad "不可达 tag 被算进锚点"; fi

# 变异 I：零可达 tag 且未传 --ignore-tag-anchor → 必须报错（不得静默当成"无锚点=绿"）
# 同 E：断言原因，且用只出现在报错行（不出现在降级提示行）的片段。
make_fixture 2.0.0 2.0.0
out="$(bash "$CHECKER" --root "$FIX" 2>&1)"; rc=$?
assert_red_because "零锚点未显式降级" "阶段必须显式传 --ignore-tag-anchor" && pass "零锚点要求显式 --ignore-tag-anchor"

# --- 判据查询子命令（M1：release.sh 的锚点与顶部小节都从这里取，判据只有一份）---
# 退出码必须三态：0=取到值 / 3=确实没有 / 2=取值的命令本身失败。
# 只断言"非 0"等于没断言：把 2 和 3 揉成一团正是 M2 要修的缺陷，故三态各自成条。
# 原始值走 stdout、失败原因走 stderr，两者分开捕获——混在一起时"值为空"和"值为报错文本"
# 就分不出来了。
run_query() {
  local errf
  errf="$(mktemp -t queryerr)"
  q="$(bash "$CHECKER" "$@" 2>"$errf")"; rc=$?
  q_reason="$(cat "$errf")"; rm -f "$errf"
}
assert_query_state() {
  local label="$1" want_rc="$2" want_val="$3" want_reason="$4"
  [ "$rc" -eq "$want_rc" ] \
    || { bad "${label}：rc 应为 ${want_rc} 实为 ${rc}（0/3/2 三态混用＝把命令失败读成查无此项）"; return 1; }
  [ "$q" = "$want_val" ] \
    || { bad "${label}：原始值应为「${want_val}」实为「${q}」"; return 1; }
  [ -z "$want_reason" ] || [[ "$q_reason" == *"$want_reason"* ]] \
    || { bad "${label}：rc 与值都对，但原因不是「${want_reason}」: ${q_reason}"; return 1; }
  return 0
}

# 让 git tag 单独失败的最小 shim：其余子命令原样转发给真 git，所以夹具其它部分照常工作，
# 只有"取值命令本身"这一条路径受影响——正是 M2 的场景。
REAL_GIT="$(command -v git)"
SHIM="$(dirname "$FIX")/gitshim"
mkdir -p "$SHIM"
printf '#!/usr/bin/env bash\nfor a in "$@"; do [ "$a" = tag ] && { echo "shim: git tag 坏了" >&2; exit 128; }; done\nexec "%s" "$@"\n' \
  "$REAL_GIT" > "$SHIM/git"
chmod +x "$SHIM/git"
if [ "$(PATH="$SHIM:$PATH" git -C "$REPO" rev-parse --is-inside-work-tree 2>/dev/null)" = "true" ]; then
  pass "shim 只拦 tag，其它 git 子命令仍转发（探针本身没坏）"
else
  bad "shim 把 git 整个弄坏了，后面几条 rc=2 断言会因错误原因通过"
fi

make_fixture 2.0.0 2.0.0; ( cd "$FIX" && git tag v2.0.0 )
run_query --root "$FIX" --print-anchor
assert_query_state "--print-anchor 有锚点" 0 "v2.0.0" "" && pass "--print-anchor 吐出可达锚点原始值"
# 反向：rc=2（命令失败）绝不允许长得像 rc=3（确实没有）
PATH_ORIG="$PATH"
PATH="$SHIM:$PATH"; run_query --root "$FIX" --print-anchor; PATH="$PATH_ORIG"
assert_query_state "--print-anchor 遇 git 故障" 2 "" "git tag --merged HEAD 执行失败" \
  && pass "git tag 失败被判为 rc=2 并带出 git 自己的报错，不是 rc=3 的空值"
make_fixture 2.0.0 2.0.0
run_query --root "$FIX" --print-anchor
assert_query_state "--print-anchor 零锚点" 3 "" "" && pass "无可达 tag 时 --print-anchor 报 rc=3（合法的「没有」）"
# 可达但悬空的 tag 不算锚点（查询模式与判据 2 同源，故同样要过可达性过滤）
make_fixture 2.0.0 2.0.0
( cd "$FIX" && git checkout -qb orphan && git commit -q --allow-empty -m x && git tag v9.9.9 && git checkout -q main )
run_query --root "$FIX" --print-anchor
assert_query_state "--print-anchor 忽略不可达 tag" 3 "" "" && pass "不可达 tag 不会被 --print-anchor 当成锚点"

make_fixture 2.0.0 2.0.0
run_query --root "$FIX" --print-top-section
assert_query_state "--print-top-section" 0 "2.0.0" "" && pass "--print-top-section 吐顶部小节原始值"
printf '# Changelog\n\n## [Unreleased]\n\n- only unreleased\n' > "$FIX/CHANGELOG.md"
run_query --root "$FIX" --print-top-section
assert_query_state "--print-top-section 无已发布小节" 3 "" "" && pass "全是 Unreleased 时 --print-top-section 报 rc=3"
rm -f "$FIX/CHANGELOG.md"
run_query --root "$FIX" --print-top-section
assert_query_state "--print-top-section 文件不存在" 2 "" "找不到" \
  && pass "CHANGELOG 缺失时 --print-top-section 报 rc=2，不冒充「无小节」"
# 破坏性用例（删文件 / 改写 CHANGELOG）用完必须立刻重建夹具：T3 开头三条 notes 前置校验
# 沿用夹具当前状态，缺 CHANGELOG 会让它们全死在 release.sh 的文件存在性检查上——
# 红了，但因完全错误的原因。
make_fixture 2.0.0 2.0.0
# 互斥：同时问两个值无从判断该吐哪个
run_query --root "$FIX" --print-anchor --print-top-section
assert_query_state "两个查询互斥" 2 "" "互斥" && pass "--print-anchor 与 --print-top-section 互斥"

echo "== T3 prepare 的号规则与失败不留半成品 =="
# 计划 Task 6 的变异编号（J/K/L/M）与 T1 里的 K/L/M 无关，别横向对照。
RELEASE="$REPO/scripts/release.sh"
# notes 一律写在夹具仓库之外：夹具内多出一个未跟踪文件会让"工作树不干净"先死，
# 于是 J/K/L 的"因预期理由被拒"断言会因完全错误的原因变红。
NOTEDIR="$(dirname "$FIX")"

# prepare 被拒后必须像没跑过一样：仍在 main、无半截分支、工作树干净
assert_no_release_residue() {
  local label="$1" b
  b="$(cd "$FIX" && git rev-parse --abbrev-ref HEAD)"
  # ${b} 必须带花括号：bash 5.3 + UTF-8 locale 下紧跟的全角"）"会被吞进变量名，
  # 未绑定的变量直接崩掉整条测试，回滚残留便永远报不出来（写这条时实测踩过）。
  [ "$b" = main ] || { bad "${label}：被拒后不在 main（当前 ${b}）"; return; }
  [ -z "$(cd "$FIX" && git branch --format='%(refname:short)' | grep chore/release || true)" ] \
    || { bad "${label}：被拒后留下半截分支"; return; }
  [ -z "$(cd "$FIX" && git status --porcelain)" ] \
    || { bad "${label}：被拒后工作树不干净: $(cd "$FIX" && git status --porcelain | head -3)"; return; }
}

# 前置校验：notes 文件不存在 / 为空 / 没有 '- ' 条目，都必须在动仓库之前响
printf '' > "$NOTEDIR/notes-empty.md"
out="$(bash "$RELEASE" --root "$FIX" prepare 2.0.0 --notes-file "$NOTEDIR/no-such-file.md" 2>&1)"; rc=$?
assert_red_because "notes 文件不存在" "找不到 notes 文件" && pass "notes 文件不存在被拒（理由正确）"
out="$(bash "$RELEASE" --root "$FIX" prepare 2.0.0 --notes-file "$NOTEDIR/notes-empty.md" 2>&1)"; rc=$?
assert_red_because "notes 文件为空" "notes 文件为空" && pass "空 notes 被拒（理由正确）"
printf '### Added\n\n没有条目行\n' > "$NOTEDIR/notes-nobody.md"
out="$(bash "$RELEASE" --root "$FIX" prepare 2.0.0 --notes-file "$NOTEDIR/notes-nobody.md" 2>&1)"; rc=$?
assert_red_because "notes 无 '- ' 条目" "notes 里没有以" && pass "notes 缺条目行被拒（理由正确）"

# 变异 J：零可达锚点时传 bump 关键字必须被拒（否则会从继承来的 1.5.4 派生出 1.6.0）
make_fixture 1.5.4 1.5.4
printf '### Added\n\n- something users see\n' > "$NOTEDIR/notes-ok.md"
out="$(bash "$RELEASE" --root "$FIX" prepare minor --notes-file "$NOTEDIR/notes-ok.md" 2>&1)"; rc=$?
assert_red_because "无锚点派生号" "尚无版本锚点" \
  && pass "无锚点只接受绝对号（报的就是锚点理由，不是别的 die 分支）"
assert_no_release_residue "无锚点派生号"

# 静态单源守卫：判据被抄回 release.sh 就是 M1 回退（行为证明见下面两条 shim/wrapper 用例）
dup_judgment="$( { grep -nF -- '--merged' "$RELEASE"; grep -nF -- 'sub(/^## \[' "$RELEASE"; } || true )"
[ -z "$dup_judgment" ] \
  && pass "release.sh 里没有第二份锚点/顶部小节判据（只向 checker 查询）" \
  || bad "判据被抄回 release.sh，M1 回退: ${dup_judgment}"

# 变异 J2（M2 本体）：锚点查询命令本身失败时，prepare 必须响，
# 绝不允许把"git 坏了"读成"本线无锚点"然后在错误前提上改号。
# 旧写法 `anchor="$(git tag ... | head -1 || true)"` 在这里会得到空锚点 →
# 报"尚无版本锚点"并 rc=1，下面三条断言（理由 / rc=2 / 不得出现无锚点文案）会同时红。
make_fixture 2.5.0 2.5.0; ( cd "$FIX" && git tag v2.5.0 )
out="$(PATH="$SHIM:$PATH" bash "$RELEASE" --root "$FIX" prepare patch --notes-file "$NOTEDIR/notes-ok.md" 2>&1)"; rc=$?
assert_red_because "锚点查询命令失败" "判据查询失败" \
  && pass "prepare 因判据查询失败而拒（理由是查询失败，不是别的 die 分支）"
[ "$rc" -eq 2 ] \
  && pass "查询失败按 rc=2 退出（属于「什么都没动过」那一档）" \
  || bad "查询失败退了 ${rc}，应为 2（什么都没动过）"
case "$out" in
  *"尚无版本锚点"*) bad "git 故障仍被当成「本线尚无版本锚点」，M2 未修" ;;
  *) pass "报错没有伪装成「本线尚无版本锚点」" ;;
esac
assert_no_release_residue "锚点查询失败"

# 变异 J3（委托的可证伪面）：checker 只在一个查询上出错（rc=7，不在 0/3 之内）时，
# ship 必须同样响，且不得先把 tag 打上——证明 release.sh 真在听 checker，而非各自算。
make_fixture 2.6.0 2.6.0; ( cd "$FIX" && git tag v2.5.0 \
  && git commit -q --allow-empty -m "chore(release): v2.6.0" )
printf '#!/usr/bin/env bash\nfor a in "$@"; do [ "$a" = --print-top-section ] && { echo "wrapper: 顶部小节查询坏了" >&2; exit 7; }; done\nexec bash "%s" "$@"\n' \
  "$CHECKER" > "$FIX/scripts/check_version_consistency.sh"
( cd "$FIX" && git add -A && git commit -qm poison-checker )
out="$(bash "$RELEASE" --root "$FIX" ship 2.6.0 2>&1)"; rc=$?
assert_red_because "顶部小节查询失败" "判据查询失败" \
  && pass "ship 因判据查询失败而拒（理由正确）"
[ "$rc" -eq 2 ] || bad "ship 查询失败退了 ${rc}，应为 2"
case "$out" in
  *"CHANGELOG 顶部小节是"*) bad "查询失败被伪装成「顶部小节为空/号不对」" ;;
  *) pass "报错没有伪装成小节号不符" ;;
esac
[ -z "$(cd "$FIX" && git tag --list 'v2.6.0')" ] \
  && pass "查询失败时没打 tag" || bad "判据查询失败却打出了 tag"

# 变异 K：notes 为空必须被拒，且不留分支/commit
out="$(bash "$RELEASE" --root "$FIX" prepare 2.0.0 --notes-file "$NOTEDIR/notes-empty.md" 2>&1)"; rc=$?
assert_red_because "空 notes 无残留" "notes 文件为空" && pass "空 notes 被拒后无残留分支"
assert_no_release_residue "空 notes"

# 变异 L：目标号不大于锚点必须被拒（notes 必须合法非空，否则会先死在 notes 校验上）
make_fixture 2.5.0 2.5.0; ( cd "$FIX" && git tag v2.5.0 )
out="$(bash "$RELEASE" --root "$FIX" prepare 2.4.0 --notes-file "$NOTEDIR/notes-ok.md" 2>&1)"; rc=$?
assert_red_because "回退号" "必须严格大于" && pass "回退号被拒（理由正确）"
assert_no_release_residue "回退号"
# 与锚点同号同样必须被拒（0 号增量不是发版，gt 的 != 那一半靠这条覆盖）
out="$(bash "$RELEASE" --root "$FIX" prepare 2.5.0 --notes-file "$NOTEDIR/notes-ok.md" 2>&1)"; rc=$?
assert_red_because "重复号" "必须严格大于" && pass "与锚点同号被拒（理由正确）"
# 带 v 前缀的输入必须被形状规则挡下（小节号永不带 v）
out="$(bash "$RELEASE" --root "$FIX" prepare v2.6.0 --notes-file "$NOTEDIR/notes-ok.md" 2>&1)"; rc=$?
assert_red_because "v 前缀目标号" "目标号形状非法" && pass "v 前缀目标号被拒（理由正确）"
# 上游在本线留了 50 个不可达 tag：v2.6.0 不可达（锚点仍是 v2.5.0）但同名 tag 存在时，
# ship 迟早撞 git tag，必须在 prepare 就拒——故这条查的是 tag 是否存在，不是是否可达。
( cd "$FIX" && git checkout -qb orphan && git commit -q --allow-empty -m y && git tag v2.6.0 && git checkout -q main )
out="$(bash "$RELEASE" --root "$FIX" prepare 2.6.0 --notes-file "$NOTEDIR/notes-ok.md" 2>&1)"; rc=$?
assert_red_because "同名 tag 已存在" "tag v2.6.0 已存在" && pass "同名 tag（含不可达）已存在被拒（理由正确）"
assert_no_release_residue "同名 tag"

# 变异 M（正向）：合法 prepare 必须真的插好小节、改好号、只落一个 commit
# 这是唯一覆盖那段 CHANGELOG 插入 awk 的断言，别因为"已有三条反向"就省掉。
# 注意：夹具现在配了真实 bare 远程，所以"prepare 没报错"不再是不 push 的证据
# （push 会真的成功）——那一件事交给 T5 用远程侧 refs 来证，这里只管产出形状。
make_fixture 2.5.0 2.5.0; ( cd "$FIX" && git tag v2.5.0 )
out="$(bash "$RELEASE" --root "$FIX" prepare 2.6.0 --notes-file "$NOTEDIR/notes-ok.md" 2>&1)"; rc=$?
if [ "$rc" -eq 0 ]; then
  pass "合法 prepare 通过"
  grep -qE '^## \[2\.6\.0\] - [0-9]{4}-[0-9]{2}-[0-9]{2}$' "$FIX/CHANGELOG.md" \
    && pass "小节已带日期插入" || bad "prepare 成功但 CHANGELOG 没插进带日期的小节: $out"
  [ "$(node -p "require('$FIX/frontend/package.json').version")" = "2.6.0" ] \
    && pass "真源已改号" || bad "真源没改到 2.6.0"
  [ "$(cd "$FIX" && git rev-list --count v2.5.0..HEAD)" = "1" ] \
    && pass "只落了一个发版 commit" || bad "commit 数不是 1，插入逻辑有副作用"
  # 顺序必须是 Unreleased → 2.6.0 → 2.5.0（新小节插在首个已发布小节之前，不是追加到尾部）
  [ "$(grep -E '^## \[' "$FIX/CHANGELOG.md" | sed -E 's/ - [0-9]{4}-[0-9]{2}-[0-9]{2}$//' | tr '\n' '|')" \
      = "## [Unreleased]|## [2.6.0]|## [2.5.0]|" ] \
    && pass "小节顺序为 Unreleased→新号→旧号" || bad "小节顺序被插乱了: $(grep -E '^## \[' "$FIX/CHANGELOG.md" | tr '\n' ' ')"
  pend="$(grep -n 'pending item' "$FIX/CHANGELOG.md" | cut -d: -f1)"
  new="$(grep -nE '^## \[2\.6\.0\]' "$FIX/CHANGELOG.md" | cut -d: -f1)"
  if [ -n "$pend" ] && [ -n "$new" ] && [ "$pend" -lt "$new" ]; then pass "Unreleased 正文未被触碰"
  else bad "Unreleased 正文被动过（pending item 不在新小节之上）"; fi
  [ "$(cd "$FIX" && git log -1 --format=%s)" = "chore(release): v2.6.0" ] \
    && pass "发版 commit 标题可被 ship 检索" || bad "commit 标题不是 chore(release): v2.6.0"
  [ "$(cd "$FIX" && git rev-parse --abbrev-ref HEAD)" = "chore/release-v2.6.0" ] \
    && pass "改动落在 release 分支上" || bad "没建 release 分支"
  [ -z "$(cd "$FIX" && git status --porcelain)" ] \
    && pass "prepare 后工作树干净（无临时文件泄漏）" || bad "prepare 泄漏了未跟踪文件: $(cd "$FIX" && git status --porcelain | head -3)"
  case "$out" in
    *push*chore/release-v2.6.0*) pass "prepare 只打印 push 指引" ;;
    *) bad "prepare 没打印下一步 push 指引: $out" ;;
  esac
else
  bad "合法 prepare 被拒: $out"
fi

# 变异 M2（正向）：有可达锚点时 bump 关键字必须能用，且算的是锚点的下一级
# （J 只证明了无锚点被拒，没证明 minor 的号算对了——那三个 case 分支要靠这条盖）
make_fixture 2.5.0 2.5.0; ( cd "$FIX" && git tag v2.5.0 )
if bash "$RELEASE" --root "$FIX" prepare minor --notes-file "$NOTEDIR/notes-ok.md" >/dev/null 2>&1; then
  [ "$(cd "$FIX" && git rev-parse --abbrev-ref HEAD)" = "chore/release-v2.6.0" ] \
    && pass "minor 从可达锚点派生出 2.6.0" || bad "minor 派生出的分支名不对: $(cd "$FIX" && git rev-parse --abbrev-ref HEAD)"
else
  bad "有锚点时 minor 被拒"
fi

# 变异 N（回滚）：prepare 末尾的一致性自检红时必须完全回滚
# 夹具里的字面量让判据 3 红（不是号不一致），故这条也证明回滚走的是自检分支。
make_fixture 2.5.0 2.5.0; ( cd "$FIX" && git tag v2.5.0 )
printf "export const v = import.meta.env.VITE_APP_VERSION || '1.5.4';\n" > "$FIX/frontend/src/config/version.ts"
( cd "$FIX" && git add -A && git -c user.email=t@t -c user.name=t commit -qm poison )
before="$(cd "$FIX" && git rev-parse HEAD)"
out="$(bash "$RELEASE" --root "$FIX" prepare 2.6.0 --notes-file "$NOTEDIR/notes-ok.md" 2>&1)"; rc=$?
assert_red_because "自检红回滚" "一致性自检未过" && pass "自检未过被拒（理由正确）"
assert_no_release_residue "自检红回滚"
[ "$(cd "$FIX" && git rev-parse HEAD)" = "$before" ] \
  && pass "回滚后没有多出 commit" || bad "回滚后仍留下 commit"

echo "== T4 ship 打 tag 与三源收口 =="
# 正向夹具走完整流程：prepare → 模拟 release PR 的 merge commit → ship。
# 故意让发版提交是 HEAD^2（本项目 PR 用 merge commit）：若 ship 打在 HEAD 上，
# 下面"tag 落在发版提交上"这条就会红——这是唯一能钉死"不打错 tag"的形状。
make_fixture 2.5.0 2.5.0; ( cd "$FIX" && git tag v2.5.0 )
if ! bash "$RELEASE" --root "$FIX" prepare 2.6.0 --notes-file "$NOTEDIR/notes-ok.md" >/dev/null 2>&1; then
  bad "T4 夹具 prepare 失败，后续 ship 断言失去前置条件"
fi
# prepare 完还在 release 分支上时 ship 必须拒（tag 只能打在 main 上，防手滑）
out="$(bash "$RELEASE" --root "$FIX" ship 2.6.0 2>&1)"; rc=$?
assert_red_because "非 main 上 ship" "ship 必须在 main" && pass "release 分支上 ship 被拒（理由正确）"
[ -z "$(cd "$FIX" && git tag --list 'v2.6.0')" ] && pass "被拒的 ship 没打 tag" || bad "非 main 的 ship 竟打出了 tag"
( cd "$FIX" && git checkout -q main && git merge -q --no-ff -m "Merge release PR" chore/release-v2.6.0 )
rel="$(cd "$FIX" && git rev-parse HEAD^2)"
[ "$(cd "$FIX" && git rev-parse HEAD)" != "$rel" ] \
  && pass "夹具成立：发版提交不是 HEAD" || bad "夹具坏了（发版提交就是 HEAD），本组正向断言无效"
out="$(bash "$RELEASE" --root "$FIX" ship 2.6.0 2>&1)"; rc=$?
if [ "$rc" -eq 0 ]; then
  [ "$(cd "$FIX" && git rev-list -n1 v2.6.0)" = "$rel" ] \
    && pass "tag 打在那条 chore(release) 提交上" || bad "ship 声称成功但 tag 指向 $(cd "$FIX" && git rev-parse v2.6.0 2>/dev/null)，不是 $rel"
  [ "$(cd "$FIX" && git cat-file -t "v2.6.0")" = "tag" ] \
    && pass "tag 是带说明的 annotated tag" || bad "tag 是轻量 tag，GitHub Release 页会缺说明"
  # 与 find_anchor 同型：读到 EOF 的 sed -n '1p'，不许用会提前关管道的 head -1（T6-c 就在 tag 规模上跑）
  [ "$(cd "$FIX" && git tag --merged HEAD --sort=-v:refname 'v*' | sed -n '1p')" = "v2.6.0" ] \
    && pass "新 tag 可达，会成为下次发版的锚点" || bad "新 tag 对 HEAD 不可达"
  if bash "$CHECKER" --root "$FIX" >/dev/null 2>&1; then pass "ship 后完整一致性（含 tag 环）为绿"; else bad "ship 声称成功但完整判据仍红"; fi
  case "$out" in *push*--follow-tags*) pass "ship 只打印 push 指引" ;; *) bad "ship 没打印 push 指引: $out" ;; esac
  case "$out" in *"npm run build"*) pass "ship 提醒重建 8008 单端口产物" ;; *) bad "ship 没提醒重新构建单端口产物: $out" ;; esac
else
  bad "ship 失败: $out"
fi
# 重复 ship 同一个号必须拒，且不得把已打好的 tag 挪走
out="$(bash "$RELEASE" --root "$FIX" ship 2.6.0 2>&1)"; rc=$?
assert_red_because "重复 ship" "tag v2.6.0 已存在" && pass "已打过 tag 时重复 ship 被拒（理由正确）"
[ "$(cd "$FIX" && git rev-list -n1 v2.6.0)" = "$rel" ] \
  && pass "被拒的重复 ship 没挪动 tag" || bad "重复 ship 把 tag 挪走了"

# 反向：main 上没有 chore(release): v<号> 提交时 ship 必须拒
make_fixture 2.6.0 2.6.0; ( cd "$FIX" && git tag v2.5.0 )
out="$(bash "$RELEASE" --root "$FIX" ship 2.6.0 2>&1)"; rc=$?
assert_red_because "无发版提交" "找不到发版提交" && pass "无发版提交被拒（理由正确）"
[ -z "$(cd "$FIX" && git tag --list 'v2.6.0')" ] && pass "无发版提交时没打 tag" || bad "无发版提交却打出了 tag"

# 反向：同主题的发版提交不止一条时，ship 必须拒绝，不许"挑最新那条"。
# 这是真实可达状态：release 分支被 cherry-pick、release PR 被重复合并、发版提交被重新应用，
# 都会在 main 可达历史里留下两条主题完全相同的提交。此时没有任何凭据能区分哪条是本号，
# 而"取最新"（git log 新→旧，首条即最新）会毫无声张地 tag 在后出现的那条上；
# tag 一旦落成锚点就撤不动，且 ship 之后的一致性自检读工作树，事后也发现不了。
make_fixture 2.6.0 2.6.0; ( cd "$FIX" && git tag v2.5.0 \
  && git commit -q --allow-empty -m "chore(release): v2.6.0" \
  && git commit -q --allow-empty -m "chore(release): v2.6.0" )
dup_old="$(cd "$FIX" && git rev-parse HEAD~1)"; dup_new="$(cd "$FIX" && git rev-parse HEAD)"
dup_hits="$(cd "$FIX" && git log --format='%s' | grep -c '^chore(release): v2\.6\.0$')"
if [ "$dup_hits" = "2" ]; then
  pass "同主题夹具成立：main 可达历史里确有 2 条主题恰为 chore(release): v2.6.0 的提交"
  out="$(bash "$RELEASE" --root "$FIX" ship 2.6.0 2>&1)"; rc=$?
  if assert_red_because "同主题多条发版提交" "拒绝猜"; then
    pass "两条同主题时 ship 拒绝猜哪条是发版提交（理由正确）"
    grep -qF '2 条提交的主题都恰为' <<< "$out" \
      && pass "报错交代了歧义的规模（2 条同主题）" || bad "报错没写明有几条同主题候选：$out"
    grep -qF -- "$dup_new" <<< "$out" && grep -qF -- "$dup_old" <<< "$out" \
      && pass "报错点名了两条候选 sha（拒绝之外还把清单交出去）" \
      || bad "报错没给出两条候选 sha（${dup_new} / ${dup_old}），操作者只能自己翻 git log：$out"
    [ "$rc" -eq 2 ] && pass "同主题歧义按 rc=2 退出（什么都没动过那一档）" \
      || bad "同主题歧义退了 ${rc}，应为 2（既不是猜一条发出去的 0，也不是被读成「找不到」的 1）"
    case "$out" in
      *"找不到发版提交"*) bad "同主题歧义被伪装成「找不到发版提交」，方向指错了" ;;
      *) pass "报错没有把歧义伪装成「找不到发版提交」" ;;
    esac
    [ -z "$(cd "$FIX" && git tag --list 'v2.6.0')" ] \
      && pass "同主题歧义时没打 tag" \
      || bad "同主题歧义却打出了 tag，指向 $(cd "$FIX" && git rev-list -n1 v2.6.0) —— 正是「最新那条」这个无凭据的猜测"
  fi
else
  bad "同主题夹具坏了：期望 2 条同主题命中，实际 ${dup_hits} 条（下面的判据无从谈起）"
fi

# 反向：发版提交在、但 CHANGELOG 顶部小节不是目标号（号与提交对不上＝顺序错了）
make_fixture 2.6.0 2.6.0; ( cd "$FIX" && git tag v2.5.0 \
  && git commit -q --allow-empty -m "chore(release): v2.7.0" )
out="$(bash "$RELEASE" --root "$FIX" ship 2.7.0 2>&1)"; rc=$?
assert_red_because "顶部小节与号不符" "CHANGELOG 顶部小节" && pass "小节号与目标号不符被拒（理由正确）"
[ -z "$(cd "$FIX" && git tag --list 'v2.7.0')" ] && pass "小节不符时没打 tag" || bad "小节不符却打出了 tag"

# 反向：tag 已打上但完整判据红（字面量兜底复活）→ 必须撤掉自己刚建的 tag
make_fixture 2.6.0 2.6.0; ( cd "$FIX" && git tag v2.5.0 )
printf "export const v = import.meta.env.VITE_APP_VERSION || '1.5.4';\n" > "$FIX/frontend/src/config/version.ts"
( cd "$FIX" && git add -A && git commit -q --allow-empty -m "chore(release): v2.6.0" )
out="$(bash "$RELEASE" --root "$FIX" ship 2.6.0 2>&1)"; rc=$?
assert_red_because "ship 自检红撤 tag" "已撤本地 tag" && pass "自检未过被拒并撤 tag（理由正确）"
[ -z "$(cd "$FIX" && git tag --list 'v2.6.0')" ] \
  && pass "撤干净：没留下指向错误提交的 tag" || bad "自检未过却留下了 v2.6.0 tag"

# --with-release 只是占位：GitHub Release 发布明确不在本范围内，必须显式拒而不是静默忽略
# 先用同形夹具证明 ship 本身会成功，否则"被拒"可能来自更早的某条 die。
make_fixture 2.6.0 2.6.0; ( cd "$FIX" && git tag v2.5.0 \
  && git commit -q --allow-empty -m "chore(release): v2.6.0" )
if bash "$RELEASE" --root "$FIX" ship 2.6.0 >/dev/null 2>&1; then
  ( cd "$FIX" && git tag --list 'v2.6.0' >/dev/null && git tag -d v2.6.0 >/dev/null )
  out="$(bash "$RELEASE" --root "$FIX" ship 2.6.0 --with-release 2>&1)"; rc=$?
  assert_red_because "--with-release 占位" "not enabled in this scope" && pass "--with-release 明确未启用（理由正确）"
  [ -z "$(cd "$FIX" && git tag --list 'v2.6.0')" ] && pass "占位参数不做任何事" || bad "--with-release 竟打出了 tag"
else
  bad "--with-release 夹具坏了：不带该参数的 ship 本身就失败"
fi

echo "== T5 不 push 的可证伪保证 + 打印命令的目标正确性 =="
# 这一组只回答一个问题：release.sh 说"我不 push、下一步交给你"，凭什么信？
# 层级 1 静态（源码里不存在会执行的发布命令）、层级 2 行为（配了真远程，东西确实没出去）、
# 层级 3 文案与可执行性（打印出来的命令自带正确目标，贴进终端就能跑）。
# 每层都配反向对照：没有对照的断言，跟只查退出码的断言是同一类缺陷。

# --- 层级 1：静态扫描 ---
# 只认"行首第一个非空 token 就是发布命令"的行：echo 出去的指引文案行首是 echo，不参与匹配。
# 于是这条抓的是"会不会被执行"，而不是"有没有提到 push"。
PUSH_LINE_RE='^[[:space:]]*(git([[:space:]]+-C[[:space:]]+[^[:space:]]+)?[[:space:]]+push|gh[[:space:]]+(pr[[:space:]]+create|release)([[:space:]]|$))'
no_push_violations() { grep -nE -- "$PUSH_LINE_RE" "$1" || true; }
viol="$(no_push_violations "$RELEASE")"
[ -z "$viol" ] \
  && pass "静态：release.sh 里没有会执行的 git push / gh pr create / gh release" \
  || bad "静态：release.sh 出现会执行的发布命令: ${viol}"
# 静态断言自身必须可证伪：把评审给的变异行插进副本，同一次扫描必须点名 git push。
MUT="$TMPROOT/release-with-push.sh"
awk '/commit -q -m/ { print; print "  git push \"$REMOTE\" \"$branch\" 2>/dev/null || true"; next } { print }' \
  "$RELEASE" > "$MUT"
if cmp -s "$RELEASE" "$MUT"; then
  bad "变异副本压根没插进 push 行，下面的证伪无效"
else
  viol="$(no_push_violations "$MUT")"
  case "$viol" in
    *"git push"*)
      pass "静态断言可证伪：副本插入 git push 后被抓 $(printf '%s\n' "$viol" | grep -c .) 行" ;;
    *) bad "静态断言是摆设：副本插入可执行 git push 仍判绿" ;;
  esac
fi

# --- 层级 2：远程侧事实 ---
remote_ref_count() {
  local n
  n="$( cd "$1" && { git show-ref 2>/dev/null || true; } | wc -l | tr -d '[:space:]' )"
  printf '%s\n' "$n"
}
remote_rev_count() {
  local n
  n="$( cd "$1" && { git rev-list --all 2>/dev/null || true; } | wc -l | tr -d '[:space:]' )"
  printf '%s\n' "$n"
}
# 只取脚本输出里那条要人执行的 git push 行（含代理前缀，原样保留，供 eval 复现粘贴）
printed_push_line() {
  printf '%s\n' "$1" | grep -F 'git -C' | grep -F ' push ' | head -1 | sed 's/^[[:space:]]*//'
}
run_printed_push() {
  local label="$1" script_out="$2" bare="$3" cmd
  cmd="$(printed_push_line "$script_out")"
  [ -n "$cmd" ] || { bad "${label}：输出里找不到可执行的 git push 行"; return 1; }
  # 在临时目录里 eval：那里不是任何 git 仓库的工作树，万一打印的行丢了 -C，
  # 也只会"not a git repository"，绝不可能推到真远程。
  ( cd "$TMPROOT" && eval "$cmd" ) >/dev/null 2>&1 \
    || { bad "${label}：打印的 push 命令无法原样执行（引号或远程名不对）→ ${cmd}"; return 1; }
  [ "$(remote_ref_count "$bare")" != "0" ] \
    || { bad "${label}：push 命令跑通了，却没写进它点名的远程 ${bare}"; return 1; }
  return 0
}

make_fixture 2.5.0 2.5.0; ( cd "$FIX" && git tag v2.5.0 )
[ "$(git -C "$FIX" remote get-url "$RELEASE_REMOTE_DEFAULT" 2>/dev/null)" = "$REMOTE_BARE" ] \
  && pass "T5 夹具的远程就是本地 bare（不可能误推到真仓库）" \
  || bad "T5 夹具远程指向异常（$(git -C "$FIX" remote get-url "$RELEASE_REMOTE_DEFAULT" 2>/dev/null)），行为断言无效"
[ "$(remote_ref_count "$REMOTE_BARE")" = "0" ] \
  || bad "bare 远程一创建就有 refs，后面「没东西出去」全无可信度"
PREP_OUT="$(unset RELEASE_PROXY_PREFIX; bash "$RELEASE" --root "$FIX" prepare 2.6.0 --notes-file "$NOTEDIR/notes-ok.md" 2>&1)"; rc=$?
[ "$rc" -eq 0 ] || bad "T5 的 prepare 失败了，远程断言失去意义: ${PREP_OUT}"
if [ "$(remote_ref_count "$REMOTE_BARE")" = "0" ] && [ "$(remote_rev_count "$REMOTE_BARE")" = "0" ]; then
  pass "prepare 之后远程仍是 0 refs / 0 objects（真的没 push）"
else
  bad "prepare 把东西推到了远程: $( cd "$REMOTE_BARE" && { git show-ref || true; } )"
fi
( cd "$FIX" && git checkout -q main && git merge -q --no-ff -m "Merge release PR" chore/release-v2.6.0 )
SHIP_OUT="$(unset RELEASE_PROXY_PREFIX; bash "$RELEASE" --root "$FIX" ship 2.6.0 2>&1)"; rc=$?
[ "$rc" -eq 0 ] || bad "T5 的 ship 失败了，远程断言失去意义: ${SHIP_OUT}"
if [ "$(remote_ref_count "$REMOTE_BARE")" = "0" ]; then
  pass "ship 之后远程仍无 refs（本地 tag 也没被顺手推出去）"
else
  bad "ship 把 tag 推到了远程: $( cd "$REMOTE_BARE" && { git show-ref || true; } )"
fi
# 正向对照：同一条远程，人工 push 必须立刻让它有 refs。缺了这条，上面的"0 refs"
# 完全可能只是"远程根本写不进去"造成的假绿。
( cd "$FIX" && git push -q "$RELEASE_REMOTE_DEFAULT" main --follow-tags >/dev/null 2>&1 )
if [ "$(remote_ref_count "$REMOTE_BARE")" != "0" ]; then
  pass "对照有效：手工 push 同一远程后 refs 非 0，探针不是摆设"
else
  bad "夹具远程写不进去 → 上面两条「远程为空」是假绿，断言必须重做"
fi

# --- 层级 3：打印出来的下一步命令自带正确目标（I2）---
# 本 checkout 的 origin 是上游仓库，gh 少了 --repo 就是给别人的仓库提 PR；
# 路径少了引号，带空格的工作树一贴就散。故既核文案，也把命令原样 eval 跑一遍。
GH_EXPECTED="${GH_REPO:-andyhsu6/AIFictionForge}"
case "$PREP_OUT" in
  *"--repo $GH_EXPECTED"*) pass "prepare 的 gh 命令显式给了 --repo ${GH_EXPECTED}" ;;
  *) bad "prepare 的 gh pr create 没有 --repo（或目标不是 ${GH_EXPECTED}）：贴上去会开到上游仓库" ;;
esac
printf '%s\n' "$PREP_OUT" | grep -qE "push $RELEASE_REMOTE_DEFAULT chore/release-v2\.6\.0" \
  && pass "prepare 的 push 点名了远程与分支" \
  || bad "prepare 的 push 没点名远程 $RELEASE_REMOTE_DEFAULT 或分支名: $(printed_push_line "$PREP_OUT")"
printf '%s\n' "$PREP_OUT" | grep -qE 'bash "/[^"]*/scripts/release\.sh" --root "[^"]*" ship 2\.6\.0' \
  && pass "prepare 打印的 ship 命令是绝对脚本路径且 --root 带引号" \
  || bad "prepare 打印的 ship 命令不是绝对路径 / 未带引号 --root"
case "$PREP_OUT" in
  *https_proxy=*|*http://*) bad "默认输出不应硬编码个人代理前缀: ${PREP_OUT}" ;;
  *) pass "默认未设 RELEASE_PROXY_PREFIX 时不硬编码代理前缀" ;;
esac
# 显式传入 RELEASE_PROXY_PREFIX 时，两条网络命令均应携带该前缀
PROXY_FIX="$TMPROOT/proxy-fixture"
rm -rf "$PROXY_FIX"; cp -R "$FIX" "$PROXY_FIX"
git -C "$PROXY_FIX" branch -D chore/release-v2.6.0 >/dev/null 2>&1 || true
git -C "$PROXY_FIX" tag -d v2.6.0 >/dev/null 2>&1 || true
PREP_PROXY_OUT="$(RELEASE_PROXY_PREFIX="https_proxy=http://proxy.example:8080" bash "$RELEASE" --root "$PROXY_FIX" prepare 2.7.0 --notes-file "$NOTEDIR/notes-ok.md" 2>&1)"; rc=$?
if [ "$rc" -eq 0 ]; then
  case "$PREP_PROXY_OUT" in
    *"https_proxy=http://proxy.example:8080 git -C"*"https_proxy=http://proxy.example:8080 gh pr create"*)
      pass "显式传入 RELEASE_PROXY_PREFIX 时两条网络命令均携带该前缀" ;;
    *) bad "显式传入 RELEASE_PROXY_PREFIX 时输出缺少预期前缀: ${PREP_PROXY_OUT}" ;;
  esac
  ( cd "$PROXY_FIX" && git checkout -q main && git merge -q --no-ff -m "Merge release PR" chore/release-v2.7.0 )
  SHIP_PROXY_OUT="$(RELEASE_PROXY_PREFIX="https_proxy=http://proxy.example:8080" bash "$RELEASE" --root "$PROXY_FIX" ship 2.7.0 2>&1)"; rc=$?
  if [ "$rc" -eq 0 ]; then
    case "$SHIP_PROXY_OUT" in
      *"https_proxy=http://proxy.example:8080 git -C"*)
        pass "显式传入 RELEASE_PROXY_PREFIX 时 ship 的 push 命令也携带该前缀" ;;
      *) bad "显式传入 RELEASE_PROXY_PREFIX 时 ship 输出缺少预期前缀: ${SHIP_PROXY_OUT}" ;;
    esac
  else
    bad "显式代理测试用 ship 失败: ${SHIP_PROXY_OUT}"
  fi
else
  bad "显式代理测试用 prepare 失败: ${PREP_PROXY_OUT}"
fi
printf '%s\n' "$SHIP_OUT" | grep -qE "push $RELEASE_REMOTE_DEFAULT main --follow-tags" \
  && pass "ship 的 push 点名了远程与 main --follow-tags" \
  || bad "ship 的 push 行不对: $(printed_push_line "$SHIP_OUT")"
printf '%s\n' "$SHIP_OUT" | grep -qE 'cd "[^"]*/frontend" && npm run build' \
  && pass "ship 的重建提示给的是带引号的绝对 frontend 路径" \
  || bad "ship 的构建提示没引号或不是绝对路径"

# 复制粘贴安全实测：在"路径带空格"的副本上跑 prepare/ship，把它们打印的 push 行原样 eval。
SPACED="$TMPROOT/spaced repo"
rm -rf "$SPACED"; mkdir -p "$SPACED"
make_fixture 2.5.0 2.5.0; ( cd "$FIX" && git tag v2.5.0 )
cp -R "$FIX" "$SPACED/fixture"
SPACE_REMOTE="$SPACED/remote.git"
rm -rf "$SPACE_REMOTE"; git init -q --bare "$SPACE_REMOTE"
git -C "$SPACED/fixture" remote set-url "$RELEASE_REMOTE_DEFAULT" "$SPACE_REMOTE"
SPACED_PREP="$(bash "$RELEASE" --root "$SPACED/fixture" prepare 2.6.0 --notes-file "$NOTEDIR/notes-ok.md" 2>&1)"; rc=$?
if [ "$rc" -ne 0 ]; then
  bad "带空格路径的夹具上 prepare 就失败了，复制粘贴验证无从谈起: ${SPACED_PREP}"
elif run_printed_push "prepare 打印的 push" "$SPACED_PREP" "$SPACE_REMOTE"; then
  pass "prepare 打印的 push 可整行复制执行，且落在它点名的远程"
fi
SPACED_ROOT="$(cd "$SPACED/fixture" && pwd -P)"
( cd "$SPACED/fixture" && git checkout -q main && git merge -q --no-ff -m "Merge release PR" chore/release-v2.6.0 )
SPACED_SHIP="$(bash "$RELEASE" --root "$SPACED/fixture" ship 2.6.0 2>&1)"; rc=$?
if [ "$rc" -ne 0 ]; then
  bad "带空格路径的夹具上 ship 失败，复制粘贴验证无从谈起: ${SPACED_SHIP}"
elif run_printed_push "ship 打印的 push" "$SPACED_SHIP" "$SPACE_REMOTE"; then
  pass "ship 打印的 push 可整行复制执行（含空格的根路径仍在引号内）"
  [ "$(cd "$SPACE_REMOTE" && { git tag --list 'v2.6.0' || true; } | grep -c .)" != "0" ] \
    && pass "该行确实把 v2.6.0 带进了它点名的远程（--follow-tags 写全了）" \
    || bad "打印的 push 跑通了却没推 tag：--follow-tags 或远程名有出入"
fi
# 反向对照：同一条命令去掉引号必须跑不通，否则上面的"能跑通"没有区分力。
if ( cd "$TMPROOT" && eval "git -C $SPACED_ROOT push $RELEASE_REMOTE_DEFAULT main --follow-tags" ) >/dev/null 2>&1; then
  bad "去掉引号的 push 居然也成功了 → 上面的复制粘贴断言没有区分力"
else
  pass "反向对照：不带引号的同一命令跑不通，断言有区分力"
fi

echo "== T6 规模：管道不许提前关闭（SIGPIPE 回归组）=="
# 这一组存在的理由：上面所有夹具都只有几条提交，`git log` 的全部输出装不满 64KB 管道缓冲，
# 于是"下游一读到位就 exit"这种写法在本套件里永远不会暴露——而真实历史（753 提交、
# git log 输出 81KB）上它就是 rc=141、零输出、tag 也不会打。所以本组每个夹具都先**自证规模**
# （断言字面量 > PIPE_BUF，不够就判 FAIL），否则用例只是又一个小夹具。
PIPE_BUF=65536
# --- 本组的代价（诚实记录，不是待办）---
# 上面所有夹具都是几条提交的量级，跑完几乎不花时间；本组把套件从 ~17s 抬到 ~28s——
# 本机实测，同一套件去掉本组 / 含本组各跑两次：16.5s、16.9s vs 27.8s、28.1s。
# ~11s 增量全落在下面两个固定常量上：
# T6-a 的 1200+900 条 `git am` 提交（夹具共 2103 提交）、T6-c 的 6000 行 packed-refs（含真实 tag 共 6001 个）。
# 因为这两处只有到了规模才有意义：真实历史 753 提交时 ship 实测 rc=141、
# 零输出、tag 也没打，而小夹具结构上抓不到（git log 的输出装不满 64KB 管道缓冲）。
# 自证阈值就是这两个常量与 64KB 之间的余量，当前实测余量：
#   T6-a 整份 log 250068B（≈3.8×）、命中点下方 142846B（≈2.2×），两个都要 > PIPE_BUF
#   T6-c 可达 tag 列表 98900B（≈1.5×）
# 规则：谁嫌慢要缩小夹具，必须先让下面那两条"夹具成立/失效"的自证变红（它们就是为此存在的），
# 绝不允许出现"自证还绿、行为断言却已经只是在测一个小夹具"这种静默失去区分力的缩小。
# 本条只是记账：不改常量、不做优化。
MBOX="$NOTEDIR/filler.mbox"
# 1800 条提交用 git am 单进程灌进去（实测 ~6s）；逐条 `git commit --allow-empty` 要 fork
# 1800 次 ≈ 24s，会把套件拖到原来的 2.5 倍。主题长度与真实历史同量级（≈117B/行），
# 这样"提交数"与"字节数"两个维度都真的到了规模。补丁写在夹具之外，
# 否则会先撞上 release.sh 的"工作树不干净"前置条件。
# 第二个参数是起始编号：同一条 .filler 上的内容按编号递推，分批灌就要接着数。
fill_history() {
  local n="$1" start="${2:-1}"
  awk -v n="$n" -v start="$start" 'BEGIN{
    for(k=0;k<n;k++){ i=start+k;
      printf "From 0000000000000000000000000000000000000000 Mon Sep 17 00:00:00 2001\n";
      printf "From: Test Bot <t@t>\nDate: Mon, 1 Jan 2024 00:00:00 +0800\n";
      printf "Subject: [PATCH %04d] chore: filler commit number %04d with some padding text to widen the log line\n\n", i, i;
      printf "---\n .filler | 2 +-\n 1 file changed, 1 insertion(+), 1 deletion(-)\n\n";
      if(i==1) printf "diff --git a/.filler b/.filler\nnew file mode 100644\n--- /dev/null\n+++ b/.filler\n@@ -0,0 +1,1 @@\n+0001\n";
      else     printf "diff --git a/.filler b/.filler\n--- a/.filler\n+++ b/.filler\n@@ -1,1 +1,1 @@\n-%04d\n+%04d\n", i-1, i;
      printf "--\n2.55.0\n\n";
    }
  }' > "$MBOX"
  # gc.auto=0 是必需的，不是清洁癖：一次灌两千条会触发 `git gc --auto` 在后台跑，
  # 它往 .git/info/ 写 commit-graph，正好和下一次的 rm -rf 夹具抢目录（实测报
  # "Directory not empty"，夹具删不干净、还会往输出里喷错误）。
  ( cd "$FIX" && git -c gc.auto=0 -c gc.writeCommitGraph=false am -q --whitespace=nowarn "$MBOX" )
}

# --- T6-a：发版提交埋在长历史深处，ship 仍必须打得出 tag ---
# 位置有讲究，不是"够多提交"就行：git 最多只能比消费端超前一个管道缓冲，所以命中点
# **下方**（更老的提交）必须还剩 >64KB，git 才会在 awk 关管道后还有一次写入撞 EPIPE。
# 把发版提交放最底部（老到倒数第一条）实测反而复现不出来——awk 退出时 git 早写完了。
make_fixture 2.5.0 2.5.0; ( cd "$FIX" && git tag v2.5.0 )
if ! fill_history 1200; then
  bad "T6-a 夹具坏了：前半段 git am 灌提交失败"
elif ! bash "$RELEASE" --root "$FIX" prepare 2.6.0 --notes-file "$NOTEDIR/notes-ok.md" >/dev/null 2>&1; then
  bad "T6-a 夹具坏了：prepare 就失败，规模断言无从谈起"
else
  # 合成 merge，让发版提交落在 HEAD^2（与 T4 同形），再在它上面续 900 条把它压深
  ( cd "$FIX" && git checkout -q main && git merge -q --no-ff -m "Merge release PR" chore/release-v2.6.0 )
  rel_deep="$(cd "$FIX" && git rev-parse HEAD^2)"
  fill_history 900 1201 || bad "T6-a 夹具坏了：后半段 git am 灌提交失败"
  deep_n="$(cd "$FIX" && git rev-list --count HEAD)"
  # wc 读到 EOF，不会自己先把管道关掉
  deep_bytes="$(cd "$FIX" && git log --format='%H%x09%s' | wc -c | tr -d '[:space:]')"
  # 命中点下方还剩多少字节 = 发版提交的父链的全部 log 输出
  below_bytes="$(cd "$FIX" && git log --format='%H%x09%s' "${rel_deep}^" | wc -c | tr -d '[:space:]')"
  if [ "$deep_bytes" -gt "$PIPE_BUF" ] && [ "$below_bytes" -gt "$PIPE_BUF" ]; then
    pass "T6-a 夹具成立：${deep_n} 提交 / log 共 ${deep_bytes}B、命中点下方仍有 ${below_bytes}B，都 > 64KB 管道缓冲"
    out="$(bash "$RELEASE" --root "$FIX" ship 2.6.0 2>&1)"; rc=$?
    tagged="$(cd "$FIX" && git rev-list -n1 v2.6.0 2>/dev/null || echo NONE)"
    if [ "$rc" -eq 0 ]; then pass "长历史下 ship 正常退出"
    else bad "长历史下 ship 挂了：rc=${rc} —— 141 就是 git log 写管道被 EPIPE 打断、命令替换返回 141 后被 set -e 静默中止（零输出、零 tag）；实际输出「${out}」"; fi
    case "$out" in
      *"tag v2.6.0 已打在"*) pass "长历史下 ship 打印了成功文案（不是零输出中止）" ;;
      *) bad "长历史下 ship 零输出（SIGPIPE 静默中止的典型形状）：rc=${rc} 输出「${out}」" ;;
    esac
    if [ "$tagged" != "NONE" ]; then pass "长历史下 tag v2.6.0 确实打了出来"
    else bad "长历史下根本没有 tag v2.6.0 —— ship 什么都没做成（rc=${rc}），维护者照 docs 走完流程却等于没发版"; fi
    if [ "$tagged" = "$rel_deep" ]; then pass "长历史下 tag 落在深处那条 chore(release) 提交上"
    else bad "长历史下 tag 指向 ${tagged}，应为发版提交 ${rel_deep}"; fi
  else
    bad "T6-a 夹具失效：${deep_n} 提交，log 共 ${deep_bytes}B、命中点下方 ${below_bytes}B（管道缓冲 ${PIPE_BUF}B），两个都必须超过才抓得到 SIGPIPE"
  fi
fi

# --- T6-b：主题必须"整行相等"，不许被放宽成 git log --grep ---
# 两条干扰项各钉一种放宽方向，别把它们当成一回事：
#  · 正文行（主题毫不相干、正文里写了 `chore(release): v2.6.0`）：钉住**锚定版**的
#    `git log -E --grep='^chore\(release\): v2\.6\.0$'`。git 的 --grep 匹配整条 commit message
#    且带 REG_NEWLINE，^...$ 锚的是"任意一行"而不是"主题行"，故这条正文命中；它比发版提交更新，
#    tag 就打错了提交。（-E 不能省：--grep 默认走 BRE，那里的 `\(` `\)` 是分组界定符，
#    这个锚定形式对上面那条正文提交实测零命中——不带 -E 举例连缺陷都复现不出来。）
#  · 后缀行（主题 `fix: revert chore(release): v2.6.0`，字面量在行尾）：锚定版抓不到它，
#    它存在是为了钉住**再退一步**的无锚点放宽 `--grep='chore\(release\): v2\.6\.0'`——
#    一旦 ^...$ 被去掉，这种"顺带提到某个历史版本号"的提交也会算命中。
make_fixture 2.6.0 2.6.0; ( cd "$FIX" && git tag v2.5.0 \
  && git commit -q --allow-empty -m "chore(release): v2.6.0" )
rel_exact="$(cd "$FIX" && git rev-parse HEAD)"
printf 'docs: unrelated subject\n\nchore(release): v2.6.0\n' > "$NOTEDIR/msg-body.md"
( cd "$FIX" && git commit -q --allow-empty -F "$NOTEDIR/msg-body.md" \
  && git commit -q --allow-empty -m "fix: revert chore(release): v2.6.0" )
if [ "$(cd "$FIX" && git rev-list --count "${rel_exact}..HEAD")" = "2" ]; then
  pass "T6-b 夹具成立：两条干扰项都比发版提交更新（否则放宽判据也不会暴露）"
  out="$(bash "$RELEASE" --root "$FIX" ship 2.6.0 2>&1)"; rc=$?
  tag_at="$(cd "$FIX" && git rev-list -n1 v2.6.0 2>/dev/null || echo NONE)"
  [ "$rc" -eq 0 ] && pass "有正文行/后缀行干扰项时 ship 仍然成功" \
    || bad "干扰项让 ship 挂了：rc=${rc} 输出「${out}」"
  if [ "$tag_at" = "$rel_exact" ]; then pass "tag 只认主题整行相等的那条提交（正文含同一字面量、主题以它结尾的都没被选中）"
  else bad "tag 指向 ${tag_at}，应为 ${rel_exact} —— 主题匹配被放宽了（命中正文行＝锚定的 git log -E --grep；连后缀行也算命中＝连 ^...$ 都去掉了）"; fi
else
  bad "T6-b 夹具坏了：干扰项没落在发版提交之后"
fi

# --- T6-c：锚点查询在 tag 规模上同样不许提前关管道 ---
# 4000 条可达 tag 让 git tag 的输出越过 64KB（find_anchor 里那条截断管道就吃得到 EPIPE），
# 另 2000 条不可达 tag 刻意用 v9.x 的高号：可达性过滤一旦在规模下失效，锚点就会被顶成 v9。
# 直接写 packed-refs：逐条 git tag 要 fork 6000 次。
make_fixture 2.5.0 2.5.0; ( cd "$FIX" && git tag v2.5.0 )
scale_base="$(cd "$FIX" && git rev-parse main)"
( cd "$FIX" && git checkout -qb orphan && git commit -q --allow-empty -m x )
scale_orphan="$(cd "$FIX" && git rev-parse orphan)"
( cd "$FIX" && git checkout -q main \
  && { [ -f .git/packed-refs ] || printf '# pack-refs with: peeled fully-peeled sorted \n' > .git/packed-refs; } \
  && awk -v s="$scale_base" -v o="$scale_orphan" 'BEGIN{
       for(i=1;i<=4000;i++) printf "%s\trefs/tags/v1.2.%d-scale-test-tag\n", s, i;
       for(i=1;i<=2000;i++) printf "%s\trefs/tags/v9.%d.0-scale-test-tag\n", o, i }' >> .git/packed-refs )
scale_bytes="$(cd "$FIX" && git tag --merged HEAD --sort=-v:refname 'v*' | wc -c | tr -d '[:space:]')"
scale_total="$(cd "$FIX" && git tag --list | wc -l | tr -d '[:space:]')"
if [ "$scale_bytes" -gt "$PIPE_BUF" ]; then
  pass "T6-c 夹具成立：${scale_total} 个 tag，可达 tag 列表 ${scale_bytes}B > 64KB 管道缓冲"
  run_query --root "$FIX" --print-anchor
  # 值必须是 v2.5.0：既不能被 4000 条低号 tag 挤掉，也不能被 2000 条不可达的 v9 顶掉；
  # rc=0 则证明截断管道没有被"吞掉一个 141"当作成功（find_anchor 现在把非 0 判为 rc=2）。
  assert_query_state "--print-anchor 在 >64KB tag 规模下" 0 "v2.5.0" "" \
    && pass "tag 规模下 --print-anchor 仍返回 rc=0 且锚点精确等于 v2.5.0"
else
  bad "T6-c 夹具失效：可达 tag 列表只有 ${scale_bytes}B（≤ ${PIPE_BUF}B），抓不到锚点查询的截断管道"
fi

# --- T6-d：查询本身失败必须响，不许长得像"找不到发版提交"，更不许零输出静默中止 ---
# 只拦 log 子命令的最小 shim：其余 git 调用原样转发，所以受影响的只有发版提交定位这一条路径。
LOGSHIM="$(dirname "$FIX")/gitlogshim"; mkdir -p "$LOGSHIM"
printf '#!/usr/bin/env bash\nfor a in "$@"; do [ "$a" = log ] && { echo "shim: git log 坏了" >&2; exit 128; }; done\nexec "%s" "$@"\n' \
  "$REAL_GIT" > "$LOGSHIM/git"
chmod +x "$LOGSHIM/git"
if [ "$(PATH="$LOGSHIM:$PATH" git -C "$REPO" rev-parse --is-inside-work-tree 2>/dev/null)" = "true" ]; then
  pass "log shim 只拦 log，其它 git 子命令仍转发（探针本身没坏）"
else
  bad "log shim 把 git 整个弄坏了，下面几条断言会因错误原因通过"
fi
make_fixture 2.6.0 2.6.0; ( cd "$FIX" && git tag v2.5.0 \
  && git commit -q --allow-empty -m "chore(release): v2.6.0" )
out="$(PATH="$LOGSHIM:$PATH" bash "$RELEASE" --root "$FIX" ship 2.6.0 2>&1)"; rc=$?
assert_red_because "发版提交定位查询失败" "定位发版提交的查询失败" \
  && pass "ship 因定位查询失败而拒（理由点名查询失败，不是别的 die 分支）"
[ "$rc" -eq 2 ] && pass "定位查询失败按 rc=2 退出（什么都没动过那一档）" \
  || bad "定位查询失败退了 ${rc}，应为 2（既不是零输出中止的 141，也不是被当成 rc=1 的「找不到」）"
case "$out" in
  *"找不到发版提交"*) bad "git log 故障被伪装成「找不到发版提交」，方向指错了" ;;
  *) pass "报错没有伪装成「找不到发版提交」" ;;
esac
[ -z "$(cd "$FIX" && git tag --list 'v2.6.0')" ] \
  && pass "定位查询失败时没打 tag" || bad "定位查询失败却打出了 tag"

echo
if [ "$FAILED" -eq 0 ]; then echo "ALL PASS"; else echo "$FAILED FAILED"; exit 1; fi
