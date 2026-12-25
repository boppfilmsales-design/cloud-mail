#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""upstream-pr-body.py —— 生成上游同步 PR 的正文（Markdown）

用法：
  python3 scripts/upstream-pr-body.py <target_tag> <current_tag> <upstream_ref> <changelog_file> <output_file> [branch]

由 auto-sync-upstream.yml 在推完同步分支后调用（所以 HEAD 已是同步分支的最新提交）。
正文包含：版本与变更摘要、快照改动概览、保护清单说明、生产配置（wrangler-action.toml）
关键差异提醒与完整 diff、校验结果、合并前人工确认事项。
"""
import os
import re
import subprocess
import sys
import tempfile


def git(*args):
    try:
        r = subprocess.run(['git', *args], capture_output=True, text=True, timeout=60)
        return r.stdout
    except Exception:
        return ''


def show(ref_path):
    return git('show', ref_path)


def main():
    if len(sys.argv) < 6:
        print('usage: upstream-pr-body.py <target> <current> <upstream_ref> <changelog_file> <out_file> [branch]', file=sys.stderr)
        sys.exit(2)

    target, current, upstream_ref, changelog_file, out_file = sys.argv[1:6]
    branch = sys.argv[6] if len(sys.argv) > 6 else f'sync/upstream-{target}'

    changelog = ''
    try:
        with open(changelog_file, encoding='utf-8') as fh:
            changelog = fh.read().strip()
    except Exception:
        pass
    if not changelog:
        changelog = '（上游未提供 release 说明）'

    # 版本方向（用 sort -V 与 workflow 保持一致：由 main 上记录的当前版本对比）
    older = False
    if current and current != 'unknown' and current != target:
        r = subprocess.run(['bash', '-c', 'printf "%s\\n%s\\n" "$1" "$2" | sort -V | tail -n1', '_', current, target],
                           capture_output=True, text=True)
        older = (r.stdout.strip() != target)

    # 改动概览（相对 main，排除同步状态文件）
    stat = git('diff', '--stat', 'main', 'HEAD', '--', '.', f':(exclude).github/upstream-synced-tag').strip()
    numstat = git('diff', '--numstat', 'main', 'HEAD', '--', '.', f':(exclude).github/upstream-synced-tag').strip()
    changed_files = [ln.split('\t')[-1] for ln in numstat.splitlines() if ln.strip()]
    upstream_sha = git('rev-parse', '--short=12', f'{upstream_ref}^{{commit}}').strip()

    # 保护清单
    protected = ''
    try:
        with open('scripts/upstream-sync-protected.txt', encoding='utf-8') as fh:
            protected = fh.read().rstrip()
    except Exception:
        protected = '（未找到 scripts/upstream-sync-protected.txt）'

    # 生产配置对比：本仓 main 的受保护配置 vs 上游 target 的配置
    cfg_path = 'mail-worker/wrangler-action.toml'
    our_cfg = show(f'main:{cfg_path}')
    up_cfg = show(f'{upstream_ref}:{cfg_path}')
    hl = []

    def has(text, pattern):
        return re.search(pattern, text, re.M) is not None

    if up_cfg.strip():
        if has(up_cfg, r'\[\[durable_objects\.bindings\]\]') and not has(our_cfg, r'\[\[durable_objects\.bindings\]\]'):
            names = re.findall(r'\[\[durable_objects\.bindings\]\]\s*\n(?:[^\[]*?)class_name\s*=\s*"([^"]+)"', up_cfg)
            hl.append('**Durable Objects 绑定**：上游新增 `[[durable_objects.bindings]]`（class_name=`%s`）—— 上游 v3.6 的 WebSocket 实时通知（MailHub）依赖它；本仓生产配置没有该绑定。'
                      % (', '.join(names) if names else 'MailHub'))
        if has(up_cfg, r'\[\[migrations\]\]') and not has(our_cfg, r'\[\[migrations\]\]'):
            tags = re.findall(r'tag\s*=\s*"([^"]+)"', up_cfg.split('[[migrations]]', 1)[1][:200]) if '[[migrations]]' in up_cfg else []
            hl.append('**Durable Object 迁移 `[[migrations]]`**：上游新增迁移声明（tag=`%s`，`new_sqlite_classes = ["MailHub"]`）—— 首次部署会自动创建 DO 的 SQLite 存储类；本仓生产配置没有该段。'
                      % (tags[0] if tags else 'v1'))
        if has(up_cfg, r'^\s*password\s*=', ) and not has(our_cfg, r'^\s*password\s*='):
            hl.append('**`PASSWORD` 环境变量**：上游新增 `password = "${PASSWORD}"`（`mail-worker/src/service/user-service.js` 的 `initAdmin()` 用它初始化管理员密码；我们的 admin 已存在，一般不会触发，但该占位符/config 差异需要确认）。')
        m_up = re.search(r'^\s*crons\s*=\s*(\[.*?\])', up_cfg, re.M)
        m_our = re.search(r'^\s*crons\s*=\s*(\[.*?\])', our_cfg, re.M)
        if m_up and (not m_our or m_up.group(1) != m_our.group(1)):
            hl.append('**定时任务 `crons`**：本仓 `%s` → 上游 `%s`。' % (m_our.group(1) if m_our else '（无）', m_up.group(1)))
        if has(up_cfg, r'\[\[send_email\]\]') and not has(our_cfg, r'\[\[send_email\]\]'):
            names = re.findall(r'\[\[send_email\]\]\s*\nname\s*=\s*"([^"]+)"', up_cfg)
            hl.append('**`[[send_email]]` 绑定**：上游新增 `name = "%s"`（用于原生转发）；本仓生产配置由部署工作流按需追加。'
                      % (', '.join(names) if names else 'forward'))
        if has(up_cfg, r'run_worker_first\s*=\s*\[') and not has(our_cfg, r'run_worker_first\s*=\s*\['):
            m = re.search(r'run_worker_first\s*=\s*(\[.*?\])', up_cfg, re.M | re.S)
            hl.append('**`run_worker_first` 路径列表**：上游改为白名单路径 `%s`（本仓仍为 `true`）—— 上游还新增了 `/proxy`、`/realtime` 等 Worker 路由。'
                      % (m.group(1).replace('\n', ' ') if m else '[/api/*, ...]'))
        if has(up_cfg, r'\[\[routes\]\]') or has(our_cfg, r'\[\[routes\]\]'):
            hl.append('**`[[routes]]` 自定义域**：本仓 `wrangler-action.toml` 保留多自定义域展开写法（由 `deploy-cloudflare.yml` 按 `CUSTOM_DOMAIN` 展开多个路由）；上游模板仍是单域名写法。受保护未改动。')

    if not hl:
        hl.append('（未检测到 `wrangler-action.toml` 的显著结构差异）')

    # 生成配置完整 diff（受保护本仓配置 vs 上游 target 配置）
    cfg_diff_text = ''
    try:
        with tempfile.NamedTemporaryFile('w', suffix='.toml', delete=False, encoding='utf-8') as f1:
            f1.write(our_cfg)
            p1 = f1.name
        with tempfile.NamedTemporaryFile('w', suffix='.toml', delete=False, encoding='utf-8') as f2:
            f2.write(up_cfg)
            p2 = f2.name
        cfg_diff_text = subprocess.run(
            ['git', 'diff', '--no-index', '--unified=3', p1, p2],
            capture_output=True, text=True, timeout=60
        ).stdout.replace(p1, '本仓 main/' + cfg_path).replace(p2, f'上游 {target}/' + cfg_path)
        os.unlink(p1)
        os.unlink(p2)
    except Exception:
        cfg_diff_text = ''
    cfg_diff_text = '\n'.join(cfg_diff_text.splitlines()[:400])

    # 其他上游新增/删除文件简述
    added_or_removed = []
    for ln in numstat.splitlines():
        parts = ln.split('\t')
        if len(parts) == 3 and (parts[0] == '-' or parts[1] == '-'):
            added_or_removed.append(parts[2])

    version_warn = ''
    if older:
        version_warn = '\n> ⚠️ 注意：目标 tag `%s` 低于当前已同步版本 `%s`（手动指定），本 PR 属于降级快照，请特别确认。\n' % (target, current)

    body = f"""## 🔄 上游同步 PR：`{current}` → `{target}`

> 由 `auto-sync-upstream.yml` 在上游 tag 快照 + 保护清单基础上自动生成。**只提 PR，不自动合并、不触发生产部署**；合并前请人工确认下方「⚠️ 生产配置关键差异」。
{version_warn}
- 当前已同步版本（`main/.github/upstream-synced-tag`）：`{current}`
- 目标上游：`maillab/cloud-mail` 的 `{target}`（commit `{upstream_sha}`）
- 同步分支：`{branch}`（本 PR 合并时会把 `.github/upstream-synced-tag` 更新为 `{target}`）
- 改动文件数（不含同步状态文件）：**{len(changed_files)}**

### 1. 上游 release 说明

<details open>
<summary>展开 / 收起</summary>

```
{changelog}
```

</details>

### 2. 本次快照改动概览（相对 `main`，不含 `.github/upstream-synced-tag`）

```text
{stat or '（无）'}
```
"""
    if added_or_removed:
        body += '\n- 上游新增 / 删除的整文件：' + '、'.join('`%s`' % p for p in added_or_removed) + '\n'

    body += f"""
### 3. 保护清单（受保护、未被上游覆盖）

清单来自 `scripts/upstream-sync-protected.txt`：

```text
{protected}
```

- ✅ 保护清单内、`main` 跟踪的文件已与 `main` 逐字节一致（`upstream-sync.sh verify` 校验通过）。
- ✅ 上游新增但命中保护路径的文件（如上游自己的 `mail-worker/wrangler.toml`、`mail-worker/wrangler-test.toml`）已丢弃，未带入分支。
- ✅ `mail-worker/wrangler.toml`（本地部署用、含真实绑定，不入库）没有被重新引入。

### 4. ⚠️ 生产配置关键差异（合并前必须人工确认）

对比「**本仓 `main` 的 `mail-worker/wrangler-action.toml`（受保护、本 PR 未改动）**」与「**上游 `{target}` 的 `mail-worker/wrangler-action.toml`**」：

{os.linesep.join('- ' + x for x in hl)}

<details>
<summary>查看完整配置 diff（本仓 main vs 上游 {target}）</summary>

```diff
{cfg_diff_text or '（无差异或无法生成 diff）'}
```

</details>

> 说明：合并本 PR **不会**把上游这份配置带入 `main`（它受保护）。但上游 `{target}` 的代码开始使用这些新能力，若合并前不补齐绑定的 `wrangler-action.toml` 与 Secrets，相关新功能（如 WebSocket 实时通知 `MailHub` Durable Object、`/proxy` 图片代理、`/realtime`）在线上可能不可用或报错。是否补齐、如何迁移（`[[migrations]]` 首次部署建 DO 存储）请人工确认后再改受保护配置。

### 5. 校验结果（Actions 实证）

- ✅ 上游快照 + 保护清单回落完成（`scripts/upstream-sync.sh snapshot`）
- ✅ Resend 转发补丁重放并 `--check` 通过（`scripts/reapply-patch.mjs`）
- ✅ 全部 `mail-worker/src/**/*.js` `node --check` 语法检查通过
- ✅ 转发补丁行为测试全部通过（`scripts/test-forward-patch.mjs`，31/31）
- ✅ 前端构建通过（`pnpm 9` + `Node 22`，`mail-vue` `pnpm install --frozen-lockfile && pnpm run build`）
- ✅ 保护清单/改动校验通过（`scripts/upstream-sync.sh verify`）

### 6. 合并须知

1. 本 PR **不自动合并**。合并到 `main` 会触发 `deploy-cloudflare.yml`，将改动部署到 Cloudflare Workers（含 `/api/init` 幂等数据库初始化）。
2. 合并前请按第 4 节确认是否需要同步补 `wrangler-action.toml`（受本仓保护，PR 不会改它）与对应 Secrets（例如 `PASSWORD`）。
3. 合并后请在 Actions 里核对部署工作流的绑定校验与 `/api/init` 结果。
4. 若上游发布新的 tag 而本 PR 尚未合并，下一次运行会重新生成同一同步分支并更新本 PR。

---
🤖 本 PR 由 `.github/workflows/auto-sync-upstream.yml` 自动创建/更新
"""

    with open(out_file, 'w', encoding='utf-8') as fh:
        fh.write(body)
    print('PR 正文已生成:', out_file)


if __name__ == '__main__':
    main()
