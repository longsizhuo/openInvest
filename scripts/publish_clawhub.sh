#!/usr/bin/env bash
# 发布 openInvest 到 ClawHub——两个条目一次发齐：
#   1. bundle-plugin 供 OpenClaw 用户安装，包含四个技能和 MCP 声明。
#   2. 独立技能直接使用 plugin/skills/invest 的内容。
#
# 版本单一可信源 = plugin/skills/invest/SKILL.md frontmatter 的 version:
# （release-please 管理）。按公开官方注册表的精确版本核对；列表缺项不得视为缺版。
#
# 用法：
#   scripts/publish_clawhub.sh --dry-run   # 预览（会先真实盖章版本号）
#   scripts/publish_clawhub.sh             # 真实发布
#
# 前置：clawhub login 已完成；HEAD 已 push（溯源 commit 必须在 GitHub 上真实存在）。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

command -v clawhub >/dev/null || { echo "缺 clawhub CLI：npm i -g clawhub" >&2; exit 1; }
# ClawHub 0.23 only packed text in standalone skills. Refuse a publisher
# that would silently drop the icon files referenced by agents/openai.yaml.
cli_version="$(clawhub --cli-version)"
if [[ ! "$cli_version" =~ ^v?([0-9]+)\.([0-9]+)\.([0-9]+) ]] || (( BASH_REMATCH[1] == 0 && BASH_REMATCH[2] < 28 )); then
  echo "ClawHub CLI 0.28.0 or newer is required to include standalone skill icons." >&2
  exit 1
fi

command -v jq >/dev/null || { echo "缺 jq" >&2; exit 1; }

VERSION=$(grep -m1 '^version:' plugin/skills/invest/SKILL.md | sed 's/version:[[:space:]]*//; s/[[:space:]]*#.*//')
[ -n "$VERSION" ] || { echo "从 SKILL.md 读不到 version" >&2; exit 1; }

# 盖章两个 JSON（幂等：已一致则无 diff）
for f in plugin/openclaw.plugin.json plugin/package.json; do
  jq --arg v "$VERSION" '.version = $v' "$f" > "$f.tmp" && mv "$f.tmp" "$f"
done
echo "版本盖章: $VERSION → plugin/openclaw.plugin.json, plugin/package.json"

# porcelain 同时覆盖 modified + untracked（git diff 看不见 untracked——
# 新文件没 commit 时溯源 commit 里根本不含它们，必须拦）
if [ -n "$(git status --porcelain -- plugin/openclaw.plugin.json plugin/package.json)" ]; then
  echo "⚠️ 两个 manifest 有未提交状态——先 commit + push 再发布（溯源 commit 必须包含它们）" >&2
  git status --short -- plugin/openclaw.plugin.json plugin/package.json >&2
  exit 1
fi

COMMIT=$(git rev-parse HEAD)
if ! git merge-base --is-ancestor "$COMMIT" "$(git rev-parse origin/main 2>/dev/null || echo "$COMMIT")"; then
  echo "⚠️ HEAD 未 push 到 origin/main——溯源 commit 必须在 GitHub 上存在" >&2
  exit 1
fi

# Use the official registry for both publisher-scoped discovery and actual publication.
REGISTRY=https://clawhub.ai
dry_run=false
for arg in "$@"; do
  case "$arg" in
    --dry-run) dry_run=true ;;
    --registry|--registry=*|--site|--site=*) echo "Only the official ClawHub registry is supported." >&2; exit 1 ;;
  esac
done

# Same-name metadata can point to the standalone skill. Verify the scoped identity before inspecting its versions.
_version_state() {
  local channel=$1
  jq -esj --arg target "$VERSION" --arg channel "$channel" '
    if length != 1 or (.[0].versions | type) != "array"
       or .[0].owner.handle != "longsizhuo"
       or (if $channel == "package"
           then (.[0].package.name != "openinvest" or .[0].package.family != "bundle-plugin")
           else .[0].skill.slug != "openinvest" end) then
      error("ClawHub identity or version list invalid")
    else
      .[0].versions |
      if any(.[]; (.version | type) != "string" or .version == "") then
        error("ClawHub version record invalid")
      elif any(.[]; .version == $target) then "present"
      else "check_exact" end
    end'
}

# The CLI discards pagination metadata (skill inspect additionally clamps limit to 25).
# Only a verified exact-version 404 is missing. All other failures abort both uploads.
_exact_state() {
  local channel=$1 encoded response status body endpoint
  encoded=$(jq -nr --arg version "$VERSION" '$version|@uri')
  if [[ $channel == package ]]; then
    endpoint="$REGISTRY/api/v1/packages/openinvest/versions/$encoded"
  else
    endpoint="$REGISTRY/api/v1/skills/openinvest/versions/$encoded?ownerHandle=longsizhuo"
  fi
  response=$(curl --silent --show-error --max-time 30 --write-out $'\n%{http_code}' -- "$endpoint") || return 1
  status="${response##*$'\n'}"
  body="${response%$'\n'*}"
  if [[ "$status" == 404 && "$body" == "Version not found" ]]; then
    printf missing
  elif [[ "$status" == 200 ]]; then
    jq -esj --arg target "$VERSION" --arg channel "$channel" '
      if length == 1 and .[0].version.version == $target
         and (if $channel == "package"
              then (.[0].package.name == "openinvest" and .[0].package.family == "bundle-plugin")
              else .[0].skill.slug == "openinvest" end)
      then "present" else error("ClawHub exact version identity invalid") end' <<< "$body"
  else
    echo "ClawHub exact-version check failed ($channel, HTTP $status)" >&2
    return 1
  fi
}

package_state=preview
skill_state=preview
if [[ "$dry_run" == false ]]; then
  command -v curl >/dev/null || { echo "curl is required for exact ClawHub checks." >&2; exit 1; }
  package_state=$(clawhub --registry "$REGISTRY" package inspect @longsizhuo/openinvest --versions --limit 100 --json | _version_state package)
  skill_state=$(clawhub --registry "$REGISTRY" inspect @longsizhuo/openinvest --versions --limit 100 --json | _version_state skill)
  if [[ "$package_state" == check_exact ]]; then package_state=$(_exact_state package); fi
  if [[ "$skill_state" == check_exact ]]; then skill_state=$(_exact_state skill); fi
fi

# ---- 1. bundle-plugin ----
if [[ "$package_state" == present ]]; then
  echo "⏭  bundle-plugin openinvest@$VERSION 已在远端，跳过"
else
  clawhub --registry "$REGISTRY" package publish plugin \
    --family bundle-plugin \
    --name openinvest \
    --display-name "openInvest" \
    --version "$VERSION" \
    --categories tools \
    --topics "Finance,Investing" \
    --source-repo longsizhuo/openInvest \
    --source-commit "$COMMIT" \
    --source-path plugin \
    "$@"
fi

# ---- 2. standalone skill ----
# SKILL.md 源文件已是英文（2026-07-16 起，正文英文 + 双语触发短语），
# 直接从 repo 原样发布，无需任何 description 替换。
if [[ "$skill_state" == present ]]; then
  echo "⏭  skill openinvest@$VERSION 已在远端，跳过"
else
  clawhub --registry "$REGISTRY" skill publish plugin/skills/invest \
    --slug openinvest \
    --name "openInvest" \
    --version "$VERSION" \
    --topics "Finance,Investing,Trading" \
    --source-repo longsizhuo/openInvest \
    --source-commit "$COMMIT" \
    --source-path plugin/skills/invest \
    "$@"
fi

echo "✅ ClawHub 发布检查完毕（skill + bundle-plugin @ ${VERSION}）"
