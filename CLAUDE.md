# CLAUDE.md

本仓库给 AI Agent 的开发规范在 [AGENTS.md](AGENTS.md)，开工前先通读。下面的提交署名规则优先于你所用工具默认的提交与署名行为。

## 提交署名（硬性规定）

仓库的贡献者列表只能出现维护者本人（LevenST24、zako0721）。GitHub 会把提交的作者、提交者和 `Co-authored-by` 里写到的人都算作贡献者，AI 工具的身份只要出现在其中任何一处，就会出现在贡献者列表里。

- 作者和提交者一律用 `LevenST24 <128229102+LevenST24@users.noreply.github.com>`。第一次提交前用 `git var GIT_AUTHOR_IDENT` 和 `git var GIT_COMMITTER_IDENT` 检查，只要有一个是 `Claude <noreply@anthropic.com>` 或其他非维护者身份，就执行 `git config user.name LevenST24` 和 `git config user.email 128229102+LevenST24@users.noreply.github.com`；如果身份来自 `GIT_AUTHOR_*` / `GIT_COMMITTER_*` 环境变量，就在每条提交命令前把这四个变量设成上面的身份。`.claude/settings.json` 的会话启动钩子会自动完成这一步，并关掉 Claude Code 的提交署名。
- 提交信息里不得出现 `Co-authored-by`、`Claude-Session`、`Generated with ...` 等任何署名行；PR 描述里也不得出现 `Co-authored-by`。
- 仓库用 squash 合并：PR 分支上只要有一个提交的作者不是维护者，GitHub 就会在 `main` 的合并提交里给他加一行 `Co-authored-by`。所以推送前分支上每个提交都必须已经是上面的身份。CI 的 `Authorship` 检查不通过的 PR 不要合并，在新分支上用正确身份重新提交后另开 PR。
