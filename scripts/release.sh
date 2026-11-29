#!/usr/bin/env bash
# 发版流程唯一实体，也是本仓库唯一允许写版本号的地方。任何子命令都不自动 push。
# 用法: release.sh [--root <dir>] prepare <major|minor|patch|X.Y.Z> --notes-file <path>
#       release.sh [--root <dir>] ship <X.Y.Z> [--with-release]
# 退出码: 0=成功  1=被拒/自检未过  2=参数用法错误、判据查询命令本身失败、或同主题发版提交不唯一
#         （三种都什么都没动过）
set -euo pipefail

usage() {
  echo "用法: release.sh [--root <dir>] prepare <major|minor|patch|X.Y.Z> --notes-file <path>" >&2
  echo "      release.sh [--root <dir>] ship <X.Y.Z> [--with-release]" >&2
}
die() { echo "✗ $1" >&2; exit 1; }
bad_args() { echo "✗ $1" >&2; usage; exit 2; }

# --root 只允许出现在子命令之前；默认取脚本所在仓库的上一级
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
if [ "${1:-}" = "--root" ]; then
  [ $# -ge 2 ] || bad_args "--root 后面缺少目录参数"
  ROOT="$2"; shift 2
fi
# 与判据脚本同源的前置校验：必须归一化成物理路径且本身就是 git 仓库根。
# 否则 git -C 会从传入目录向上走到任何外层仓库，把 commit/branch/tag 打在别人的仓库上——
# 这比对出错误版本号严重得多，所以 release.sh 不能只依赖判据脚本兜住这一条。
ROOT_ABS="$(cd "$ROOT" 2>/dev/null && pwd -P)" || bad_args "--root 不可进入: $ROOT"
[ "$(git -C "$ROOT_ABS" rev-parse --show-toplevel 2>/dev/null)" = "$ROOT_ABS" ] \
  || bad_args "--root 不是 git 仓库根: ${ROOT_ABS}（release.sh 会 commit 与 tag，禁止借用外层仓库）"
ROOT="$ROOT_ABS"

SUBCMD="${1:-}"
[ -n "$SUBCMD" ] || bad_args "缺少子命令（prepare / ship）"
shift || true

REMOTE="${RELEASE_REMOTE:-andy}"
# 打印下一步命令时必须自带绝对路径：本仓库同时挂了多个 worktree，shell 的 cwd 会在
# 它们之间漂移，裸 `release.sh` 可能把 ship 打到另一个 checkout 上（项目约定即如此）。
SELF="$(cd "$(dirname "$0")" && pwd -P)/$(basename "$0")"
# 本 checkout 的 origin 是上游 xiamuceer-j/MuMuAINovel，自己的远程叫 andy。
# 打印出去的 gh 命令若不写 --repo，gh 会按当前仓库的 origin 建 PR —— 那是在给别人的
# 仓库提 PR。故目标写死在变量里（将来改名只动这一行，可用 GH_REPO 覆盖）。
GH_REPO="${GH_REPO:-andyhsu6/AIFictionForge}"
# 可选代理前缀：公开仓库默认留空；需要代理时通过环境变量注入，如
# RELEASE_PROXY_PREFIX="https_proxy=http://<host>:<port>"
PROXY_PREFIX="${RELEASE_PROXY_PREFIX:-}"
PROXY_LEAD="${PROXY_PREFIX:+${PROXY_PREFIX} }"
PKG="$ROOT/frontend/package.json"
LOG="$ROOT/CHANGELOG.md"
CHECKER="$ROOT/scripts/check_version_consistency.sh"

[ -f "$PKG" ] || die "找不到真源 $PKG"
[ -f "$LOG" ] || die "找不到 $LOG"
[ -f "$CHECKER" ] || die "找不到一致性判据 ${CHECKER}（prepare/ship 都以它为准，不许绕过）"

current_branch="$(git -C "$ROOT" symbolic-ref --quiet --short HEAD || true)"
[ -n "$current_branch" ] || die "$ROOT 处于 detached HEAD，先回到 main"

# 严格大于：sort -V 取最小者，最小的是 $2（锚点）且两者不等 → $1 更大。
# 用算术比较不行：2.10.0 与 2.9.0 的段序必须按版本语义判。
gt() { [ "$(printf '%s\n%s\n' "$2" "$1" | sort -V | head -1)" = "$2" ] && [ "$1" != "$2" ]; }
SEMVER_RE='^[0-9]+\.[0-9]+\.[0-9]+$'

# 判据只有一份实现：可达锚点与 CHANGELOG 顶部小节都向 check_version_consistency.sh 查询，
# release.sh 不再自己 git tag / 自己 awk（那会是第二份口径，改一处漏一处）。
# 返回码区分是这条 helper 存在的全部理由：3 = "确实没有"（合法前提，调用方可继续），
# 其它非 0 = "取值的命令本身失败"（git/awk 坏了），必须立刻退出 2。
# 旧写法 `anchor="$(git ... | head -1 || true)"` 把两者揉成"空"，一次 git 故障会被读成
# "本线尚无锚点"，prepare 便在完全错误的前提上改号发版。
QUERY_VALUE=""
ask_judgment() {
  local rc=0
  QUERY_VALUE="$(bash "$CHECKER" --root "$ROOT" "$@")" || rc=$?
  case "$rc" in
    0) return 0 ;;
    3) QUERY_VALUE=""; return 1 ;;
    *) echo "✗ 判据查询失败: ${CHECKER} $*（rc=${rc}）——上面是它自己的报错。这不代表「查无此项」，而是取值命令没跑成，release.sh 拒绝在错误前提上继续" >&2
       exit 2 ;;
  esac
}

case "$SUBCMD" in
prepare)
  KIND="${1:-}"
  [ -n "$KIND" ] || bad_args "prepare 需要 <major|minor|patch|X.Y.Z>"
  shift || true
  NOTES=""
  while [ $# -gt 0 ]; do
    case "$1" in
      --notes-file)
        [ $# -ge 2 ] || bad_args "--notes-file 后面缺少路径"
        NOTES="$2"; shift 2 ;;
      *) bad_args "prepare 未知参数: $1" ;;
    esac
  done

  # --- 参数级校验：全部排在碰仓库之前，坏参数不得留下任何分支/commit ---
  [ -n "$NOTES" ] || die "缺 --notes-file：prepare 必须带发版说明文件，其内容原样插进 CHANGELOG 新小节"
  [ -f "$NOTES" ] || die "找不到 notes 文件: $NOTES"
  [ -s "$NOTES" ] || die "notes 文件为空: $NOTES"
  grep -qE '^- ' "$NOTES" || die "notes 里没有以 '- ' 开头的条目，格式应为 ### Added/Changed/Fixed + 条目"

  # --- 仓库级前置条件 ---
  [ "$current_branch" = main ] || die "prepare 必须在 main 上跑，当前 $current_branch"
  [ -z "$(git -C "$ROOT" status --porcelain)" ] || die "工作树不干净，先处理未提交改动"

  # --- 号规则：锚点一律取 HEAD 可达 tag（本线上游 tag 全部悬空）---
  # 查询本身失败 → ask_judgment 直接 exit 2；返回 1 才是"确实没有可达 tag"。
  if ask_judgment --print-anchor; then anchor="$QUERY_VALUE"; else anchor=""; fi
  if [ -z "$anchor" ]; then
    printf '%s' "$KIND" | grep -qE "$SEMVER_RE" || die \
      "本线尚无版本锚点（可达 tag = 0），不接受 major/minor/patch 派生：那会从 package.json 里继承来的号推出错误版本。请显式给绝对号（首发如 1.7.0）"
    base="0.0.0"; target="$KIND"
  else
    base="${anchor#v}"
    case "$KIND" in
      major) target="$(( 10#${base%%.*} + 1 )).0.0" ;;
      minor) target="$(( 10#${base%%.*} )).$(( 10#$(printf '%s' "$base" | cut -d. -f2) + 1 )).0" ;;
      patch) target="$(( 10#${base%%.*} )).$(( 10#$(printf '%s' "$base" | cut -d. -f2) )).$(( 10#$(printf '%s' "$base" | cut -d. -f3) + 1 ))" ;;
      *)     target="$KIND" ;;
    esac
  fi
  printf '%s' "$target" | grep -qE "$SEMVER_RE" \
    || die "目标号形状非法: '$target'（要求 X.Y.Z，不带 v 前缀，不带 prerelease/build 后缀）"
  gt "$target" "$base" || die "目标号 $target 必须严格大于锚点 ${base}（来自可达 tag ${anchor:-无}）"
  git -C "$ROOT" rev-parse -q --verify "refs/tags/v${target}" >/dev/null \
    && die "tag v${target} 已存在（哪怕对本线不可达），不能重复发同一个号"

  branch="chore/release-v${target}"
  git -C "$ROOT" show-ref --verify --quiet "refs/heads/$branch" \
    && die "分支 $branch 已存在，先删掉它或换号（别把上次的半截流程当基线）"

  lockfile_pre=0
  [ -f "$ROOT/frontend/package-lock.json" ] && lockfile_pre=1
  git -C "$ROOT" checkout -q -b "$branch"

  # prepare 的入口条件之一是"工作树干净"，故回到 main 并强制丢弃跟踪文件的改动即全量回滚；
  # npm 可能顺手生成此前不存在的 lockfile，按入口快照单独清掉。
  committed=0
  rollback() {
    committed=1
    git -C "$ROOT" checkout -q -f main 2>/dev/null || true
    git -C "$ROOT" branch -q -D "$branch" 2>/dev/null || true
    if [ "$lockfile_pre" -eq 0 ] && [ -f "$ROOT/frontend/package-lock.json" ]; then
      rm -f "$ROOT/frontend/package-lock.json"
    fi
  }

  # --- 写 CHANGELOG：新小节插在首个已发布小节之前，[Unreleased] 留在顶部且正文不动 ---
  # 临时片段必须在仓库之外，否则它自己就把"工作树干净"这条前置条件污染掉。
  SEC="$(mktemp -t releasesection)"
  NEW="$(mktemp -t changelognew)"
  trap 'rm -f "${SEC:-}" "${NEW:-}"; [ "${committed:-1}" -eq 0 ] && rollback' EXIT
  {
    printf '## [%s] - %s\n\n' "$target" "$(date '+%Y-%m-%d')"
    # 去掉 notes 尾部的空行，保证小节之间恰好一个空行（keep-a-changelog 形状）
    awk '{ lines[NR] = $0 }
         END { last = NR; while (last > 0 && lines[last] ~ /^[[:space:]]*$/) last--
               for (i = 1; i <= last; i++) print lines[i] }' "$NOTES"
  } > "$SEC"

  if grep -qE '^## \[[0-9]' "$LOG"; then
    # sec 已以换行结尾，故用 printf "%s" 再补一个 print "" —— 恰好一个空行，不会双空行
    awk -v f="$SEC" '
      BEGIN { while ((getline l < f) > 0) sec = sec l "\n" }
      !done && /^## \[[0-9]/ { printf "%s", sec; print ""; done = 1 }
      { print }
      END { if (!done) printf "%s", sec }' "$LOG" > "$NEW" \
      || { rollback; die "CHANGELOG 插入失败，已回滚"; }
    cat "$NEW" > "$LOG" \
      || { rollback; die "CHANGELOG 写入失败，已回滚"; }
  else
    { printf '\n'; cat "$SEC"; printf '\n'; } >> "$LOG" \
      || { rollback; die "CHANGELOG 追加失败，已回滚"; }
  fi

  ( cd "$ROOT/frontend" && npm version "$target" --no-git-tag-version >/dev/null ) \
    || { rollback; die "npm version 失败，真源未改号，已回滚"; }

  # 新 tag 此刻还不存在，拿它比锚点是必红的假失败，故本阶段显式跳过 tag 环
  bash "$CHECKER" --root "$ROOT" --ignore-tag-anchor \
    || { rollback; die "一致性自检未过，已回滚（prepare 阶段 tag 环不参与比较）"; }

  paths=(CHANGELOG.md frontend/package.json)
  [ -f "$ROOT/frontend/package-lock.json" ] && paths+=("frontend/package-lock.json")
  git -C "$ROOT" add -A -- "${paths[@]}" \
    || { rollback; die "git add 失败，已回滚"; }
  git -C "$ROOT" commit -q -m "chore(release): v${target}" \
    || { rollback; die "git commit 失败，已回滚"; }
  committed=1

  # 真源号不再用 node 回读：判据脚本刚刚核过 package.json == 新小节号，
  # 而在 commit 成功之后因为 node 缺失退出 1 会把一次好发版报成失败。
  echo "✓ 分支 $branch 已就绪（commit $(git -C "$ROOT" rev-parse --short HEAD)，CHANGELOG 小节 ## [${target}]，真源 frontend/package.json 已同步为 ${target}）。"
  echo "→ 本脚本不 push。需人工确认后执行（下面每行都可直接整行复制，路径已加引号）："
  echo "   ${PROXY_LEAD}git -C \"$ROOT\" push $REMOTE $branch"
  echo "   ${PROXY_LEAD}gh pr create --repo $GH_REPO --base main --head $branch \\"
  echo "       --title 'chore(release): v${target}' \\"
  echo "       --body-file <归纳条目 + 建议号理由 + 本批提交清单 + refs #<issue>>"
  echo "→ PR 合并后回到 main 再跑: bash \"$SELF\" --root \"$ROOT\" ship ${target}"
  ;;
ship)
  TARGET="${1:-}"
  [ -n "$TARGET" ] || bad_args "ship 需要绝对号，如 ship 1.7.0"
  shift || true
  WITH_RELEASE=0
  while [ $# -gt 0 ]; do
    case "$1" in
      --with-release) WITH_RELEASE=1; shift ;;
      *) bad_args "ship 未知参数: $1" ;;
    esac
  done
  # GitHub Release（发布页 + 产物上传）刻意不在本范围内：占位参数必须显式拒，
  # 绝不允许静默忽略——否则使用者会以为 Release 已经发出去了。
  [ "$WITH_RELEASE" -eq 1 ] \
    && die "--with-release（GitHub Release 发布页与产物）not enabled in this scope：本流程只负责打 tag，Release 由人工按 CHANGELOG 小节在网页发布"

  printf '%s' "$TARGET" | grep -qE "$SEMVER_RE" \
    || die "ship 需要绝对号（X.Y.Z，不带 v 前缀），读到: '${TARGET}'"
  [ "$current_branch" = main ] || die "ship 必须在 main 上跑，当前 $current_branch"
  [ -z "$(git -C "$ROOT" status --porcelain)" ] || die "工作树不干净，先处理未提交改动"
  git -C "$ROOT" rev-parse -q --verify "refs/tags/v${TARGET}" >/dev/null \
    && die "tag v${TARGET} 已存在，说明这个号已经发过（重复 ship 无意义，也不许挪动已发布的 tag）"

  # 只认 prepare 当初写下的那条发版提交：真实流程里它是 release PR 的 merge 提交的第二父，
  # git log 默认遍历父提交，故同样能取到；按主题精确匹配，避免"顺手给 HEAD 打个 tag"。
  #
  # 下面三点缺一不可，别"顺手简化"掉任意一条：
  # 1) 判据是"主题整行相等"，不能改成 git 内部过滤
  #    `git log -E --grep='^chore\(release\): v9\.9\.9$'`。
  #    -E 是这条例子成立的前提，不是装饰：--grep 默认走 BRE，那里的 `\(` `\)` 是**分组界定符**，
  #    整个模式连"字面量 chore(release)"都拼不出来，实测对下面这条正文命中的提交零命中——
  #    写成不带 -E 的形式等于自己把结论举没了（本注释先前就错过在这一条上）。
  #    ERE 下 git 的 --grep 匹配的是**整条 commit message**，且带 REG_NEWLINE——^...$ 锚的是
  #    "任意一行"而不是"主题行"。实测：一条正文里写了 `chore(release): v9.9.9`（主题毫不相干）
  #    的无关提交会被选中，而且因为它更新还抢在真正的发版提交前面命中（T6-b 有专门用例钉住这个方向）。
  #    主题以该字面量结尾的干扰项锚定形式抓不到，只有把 ^...$ 也去掉才会命中——那是另一种放宽。
  # 2) 管道的下游绝不允许提前退出。`awk '... exit'` 与 `| grep … | head -1` 是同一个形状：
  #    读端一关，上游下次写入就吃 EPIPE；会不会真炸只取决于"读端退出时上游还剩多少要写"，
  #    所以那是偶发、不是免疫。而在这里是必然：git 的写入吃到 EPIPE → 命令替换返回 141 →
  #    第 6 行的 set -e 把整个 ship 静默中止——真实 753 提交的历史上实测 rc=141、零输出、
  #    tag 也不会打，等于"照着 docs 走完了流程但版本根本没发出去"。
  #    小夹具结构上抓不到它：git log 的全部输出还装不满 64KB 管道缓冲，awk 退出时 git 早写完了。
  #    所以这里 awk 读到 EOF，顺便把命中数与全部命中 sha 一起带出来（计数与拼串都发生在
  #    同一个已经读到 EOF 的 awk 里，成本是零）。
  # 3) 命中数必须恰好为 1，不许"多条里挑最新那条"。同一主题 `chore(release): v<X.Y.Z>` 出现
  #    两条以上是真实可达状态（release 分支被 cherry-pick、PR 重复合并、发版提交被重新应用），
  #    git log 新→旧，"取最新"会在毫无凭据的情况下选中后出现的那条；tag 一旦落错就是已发布
  #    锚点，而且 ship 之后的一致性自检读的是工作树，事后根本区分不了两条同主题提交。
  #    故这里宁可拒绝：rc=2、什么都不动，把 sha 清单交给操作者人工判断。
  lookup_rc=0
  lookup="$(git -C "$ROOT" log --format='%H%x09%s' \
    | awk -F'\t' -v m="chore(release): v${TARGET}" '
        NF == 2 && $2 == m { c++; shas = shas (c > 1 ? " " : "") $1 }
        END { printf "%d%s%s\n", c + 0, (c ? " " : ""), shas }')" || lookup_rc=$?
  # "查询本身失败"与"确实没有这条提交"必须分开：前者不许被读成后者（那会退化成
  # "找不到发版提交"这种指错方向的报错），也不能被 set -e 悄悄吞成零输出中止。
  [ "$lookup_rc" -eq 0 ] || { echo "✗ 定位发版提交的查询失败（git log|awk rc=${lookup_rc}）——这不代表「找不到提交」，而是取值命令本身没跑成，release.sh 拒绝在错误前提上继续" >&2; exit 2; }
  match_count="${lookup%% *}"
  match_shas="${lookup#"$match_count"}"; match_shas="${match_shas# }"
  case "$match_count" in
    ''|*[!0-9]*) echo "✗ 定位发版提交的查询输出形状异常（「${lookup}」）——这不代表「找不到提交」，而是计数那一步没跑成，release.sh 拒绝在错误前提上继续" >&2; exit 2 ;;
  esac
  if [ "$match_count" -gt 1 ]; then
    echo "✗ main 上有 ${match_count} 条提交的主题都恰为 'chore(release): v${TARGET}'（sha 按 git log 新→旧：${match_shas}）——ship 拒绝猜哪一条才是本次的发版提交：没有别的凭据可区分它们，而 tag 落错提交就是撤不动的已发布锚点。" >&2
    echo "→ 请人工确认哪条才是真正的发版提交并直接打 tag（重跑 ship 只会同样拒绝）：git -C \"$ROOT\" tag -a v${TARGET} <其中的 sha> -m \"v${TARGET}\"；或把多余那条的主题改掉后再回来 ship。" >&2
    exit 2
  fi
  commit="${match_shas%% *}"
  [ -n "$commit" ] \
    || die "main 上找不到发版提交 'chore(release): v${TARGET}'：先确认 release PR 已合并，再 git fetch 并回到合并后的 main"

  # 顶部已发布小节必须就是这个号，否则小节顺序错了 / 号与提交对不上
  # （同一份判据：向 checker 查询，不许 release.sh 再写一遍 awk）
  if ask_judgment --print-top-section; then top_sec="$QUERY_VALUE"; else top_sec=""; fi
  [ "$top_sec" = "$TARGET" ] \
    || die "CHANGELOG 顶部小节是 '${top_sec:-空}'，不是 ${TARGET}，顺序不对（发版小节必须是最新的那个）"

  git -C "$ROOT" tag -a "v${TARGET}" "$commit" -m "v${TARGET}"
  # tag 落地下一步才可比：三源一致（含可达锚点环）红就撤掉自己刚建的 tag，
  # 别在仓库里留下一个指向错误提交、还会被 --follow-tags 推出去的锚点。
  bash "$CHECKER" --root "$ROOT" \
    || { git -C "$ROOT" tag -d "v${TARGET}" >/dev/null; die "三源一致性未过，已撤本地 tag（未推远程，无需善后；修好再 ship）"; }

  echo "✓ tag v${TARGET} 已打在 ${commit}（$(git -C "$ROOT" log -1 --format=%s "$commit")）。"
  echo "→ 本脚本不 push、不构建。需人工确认后执行（远程名与引号都已写全，可整行复制）："
  echo "   ${PROXY_LEAD}git -C \"$ROOT\" push $REMOTE main --follow-tags"
  echo "   cd \"$ROOT/frontend\" && npm run build     # 让 8008 单端口反映新版本号（static 不入库）"
  ;;
*) bad_args "未知子命令: $SUBCMD" ;;
esac
