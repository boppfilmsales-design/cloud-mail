#!/usr/bin/env bash
# upstream-sync.sh —— 上游同步「快照 + 保护清单」工具
#
# 背景：本仓 main 与上游 maillab/cloud-mail 没有共同祖先（快照初始化），
#       `git merge upstream/vX` 既不是有效 tag 引用、也合不出结果。
#       改为「上游 tag 整树快照 + 保护清单回落本仓」：
#         1) 从 main 建同步分支 sync/upstream-<tag>
#         2) 清空工作区，摊开上游 tag 完整文件树
#         3) 保护清单 (scripts/upstream-sync-protected.txt) 命中的上游文件全部丢弃
#         4) 从 main 把保护清单内、main 实际跟踪的文件逐字节恢复
#         5) 写入 .github/upstream-synced-tag 记录本次快照对应 tag
#
# 用法：
#   bash scripts/upstream-sync.sh snapshot <target_tag> <upstream_ref>
#   bash scripts/upstream-sync.sh verify   <target_tag>
#
# snapshot：生成同步分支工作区（含 git add -A），并在 $GITHUB_OUTPUT 写入
#           snapshot_changed=true|false（对比 main 是否真的有差异，不含状态文件）
# verify  ：在补丁重放 / 测试 / 构建完成、提交之前调用，断言：
#           · 保护清单内 main 跟踪的文件与 main 逐字节一致
#           · 上游带入的保护路径（main 原本没有的）没有出现在索引中
#           · PR 改动列表里没有保护路径
#           · 除 .github/upstream-synced-tag 外，确实存在与 main 的实质差异
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PROTECTED_LIST="${PROTECTED_LIST:-scripts/upstream-sync-protected.txt}"
SYNC_STATE_FILE="${SYNC_STATE_FILE:-.github/upstream-synced-tag}"
BASE_BRANCH="${BASE_BRANCH:-main}"

mapfile -t PROTECTED_PATTERNS < <(sed -e 's/#.*$//' -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' "$PROTECTED_LIST" | grep -v '^$' || true)

is_protected() {
	local f="$1" pat
	for pat in "${PROTECTED_PATTERNS[@]}"; do
		# shellcheck disable=SC2053
		if [[ "$f" == $pat ]]; then return 0; fi
	done
	return 1
}

# main 当前实际跟踪、且命中保护清单的文件
main_protected_files() {
	git ls-tree -r --name-only "$BASE_BRANCH" | while IFS= read -r f; do
		[[ -z "$f" ]] && continue
		if is_protected "$f"; then echo "$f"; fi
	done
}

cmd_snapshot() {
	local target="${1:?target tag required}"
	local upstream_ref="${2:?upstream ref required}"
	local branch="sync/upstream-${target}"

	echo "▶ 目标上游 tag: $target（$upstream_ref）"

	# 0) 确保 main 指向最新的 origin/main
	if git rev-parse --verify --quiet "refs/remotes/origin/$BASE_BRANCH" >/dev/null; then
		git update-ref "refs/heads/$BASE_BRANCH" "refs/remotes/origin/$BASE_BRANCH"
	fi

	# 1) 从 main 建立同步分支（每次重跑都从 main 重新生成，避免上次残留）
	git checkout -B "$branch" "$BASE_BRANCH" >/dev/null

	# 2) 清空已跟踪文件，再摊开上游 tag 完整快照
	git rm -r -q --ignore-unmatch . >/dev/null

	local tmp_tar
	tmp_tar="$(mktemp)"
	git archive --format=tar "$upstream_ref" -o "$tmp_tar"
	tar -xf "$tmp_tar" -C "$ROOT"
	rm -f "$tmp_tar"

	# 3) 丢弃上游快照中命中保护清单的路径
	local upstream_files f
	upstream_files="$(git ls-tree -r --name-only "$upstream_ref")"
	while IFS= read -r f; do
		[[ -z "$f" ]] && continue
		if is_protected "$f"; then
			echo "  [保护·丢弃上游版本] $f"
			rm -f -- "$f"
		fi
	done <<< "$upstream_files"

	# 4) 从 main 恢复保护清单内、main 实际跟踪的文件
	local main_prot main_list=()
	main_prot="$(main_protected_files)"
	while IFS= read -r f; do
		[[ -z "$f" ]] && continue
		main_list+=("$f")
		git checkout "$BASE_BRANCH" -- "$f"
		echo "  [保护·保留本仓版本] $f"
	done <<< "$main_prot"

	# 5) 先把状态文件恢复成 main 的版本（若有），再判断快照本身是否带来改动
	if git cat-file -e "$BASE_BRANCH:$SYNC_STATE_FILE" 2>/dev/null; then
		git checkout "$BASE_BRANCH" -- "$SYNC_STATE_FILE"
	fi
	git add -A
	local changed=false
	if ! git diff --cached --quiet "$BASE_BRANCH"; then changed=true; fi

	# 6) 写入本次同步记录（分支内记录目标 tag，随 PR 合并后生效）
	mkdir -p "$(dirname "$SYNC_STATE_FILE")"
	printf '%s\n' "$target" > "$SYNC_STATE_FILE"
	git add "$SYNC_STATE_FILE"

	if [[ -n "${GITHUB_OUTPUT:-}" ]]; then
		echo "snapshot_changed=$changed" >> "$GITHUB_OUTPUT"
		echo "branch=$branch" >> "$GITHUB_OUTPUT"
	fi

	echo "  snapshot_changed=$changed"
	echo "  ── 快照相对 main 的改动概览（不含状态文件）──"
	git diff --cached --stat "$BASE_BRANCH" -- . ":(exclude)$SYNC_STATE_FILE" | tail -n 15 || true
}

cmd_verify() {
	local target="${1:?target tag required}"
	echo "▶ 校验同步分支（目标 $target）"
	local failures=0 f

	# 1) 保护清单内、main 跟踪的文件必须与 main 逐字节一致
	local main_prot
	main_prot="$(main_protected_files)"
	while IFS= read -r f; do
		[[ -z "$f" ]] && continue
		if ! git cat-file -e ":$f" 2>/dev/null; then
			echo "  ✗ [保护文件丢失] $f"
			failures=$((failures + 1))
		elif ! git diff --quiet --cached "$BASE_BRANCH" -- "$f" || ! git diff --quiet "$BASE_BRANCH" -- "$f"; then
			echo "  ✗ [保护文件被改动] $f"
			failures=$((failures + 1))
		fi
	done <<< "$main_prot"
	echo "  ✓ 已核对 $(printf '%s\n' "$main_prot" | grep -c . || true) 个保护文件与 main 一致"

	# 2) 索引中命中保护清单、但 main 原本没有的文件（上游新增的保护路径）必须不存在
	local idx_f
	while IFS= read -r idx_f; do
		[[ -z "$idx_f" ]] && continue
		if is_protected "$idx_f"; then
			if ! git cat-file -e "$BASE_BRANCH:$idx_f" 2>/dev/null; then
				echo "  ✗ [上游保护路径被带入] $idx_f"
				failures=$((failures + 1))
			fi
		fi
	done < <(git ls-files)

	# 3) PR 改动列表（相对 main）里不得出现保护路径
	local chg
	while IFS= read -r chg; do
		[[ -z "$chg" ]] && continue
		if is_protected "$chg"; then
			echo "  ✗ [PR 改动命中保护路径] $chg"
			failures=$((failures + 1))
		fi
	done < <(git diff --cached --name-only "$BASE_BRANCH")

	# 4) 除状态文件外必须存在实质差异（拒绝空跑）
	if git diff --cached --quiet "$BASE_BRANCH" -- . ":(exclude)$SYNC_STATE_FILE"; then
		echo "  ✗ [无实质改动] 除 $SYNC_STATE_FILE 外，同步分支与 main 完全一致"
		failures=$((failures + 1))
	fi

	if [[ "$failures" -gt 0 ]]; then
		echo "✗ 校验失败（$failures 项）"
		exit 1
	fi
	echo "✓ 保护清单与改动校验全部通过"
}

case "${1:-}" in
	snapshot) shift; cmd_snapshot "$@" ;;
	verify) shift; cmd_verify "$@" ;;
	*)
		echo "用法: $0 snapshot <target_tag> <upstream_ref>" >&2
		echo "      $0 verify <target_tag>" >&2
		exit 2
		;;
esac
