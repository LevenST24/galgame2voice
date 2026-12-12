#!/usr/bin/env bash
# SessionStart hook: commits in this repository must be authored and committed
# by a maintainer. Cloud sessions start as "Claude <noreply@anthropic.com>", and
# a squash merge then credits Claude on main through a Co-authored-by trailer,
# which puts Claude in the contributors list. A maintainer identity is left
# alone; any other identity is replaced with LevenST24's. See CLAUDE.md.

name='LevenST24'
email='128229102+LevenST24@users.noreply.github.com'

cd "${CLAUDE_PROJECT_DIR:-.}" 2>/dev/null || exit 0
git rev-parse --git-dir >/dev/null 2>&1 || exit 0

is_maintainer() {
  case "$1" in
    *'<128229102+LevenST24@users.noreply.github.com>'*) return 0 ;;
    *'<zako0721@users.noreply.github.com>'*) return 0 ;;
  esac
  return 1
}

identities_ok() {
  is_maintainer "$(git var GIT_AUTHOR_IDENT 2>/dev/null)" &&
    is_maintainer "$(git var GIT_COMMITTER_IDENT 2>/dev/null)"
}

identities_ok && exit 0

git config user.name "$name"
git config user.email "$email"

if [ -n "${CLAUDE_ENV_FILE:-}" ]; then
  # GIT_AUTHOR_* / GIT_COMMITTER_* variables beat git config, so set them for
  # every later command of the session as well.
  {
    echo "export GIT_AUTHOR_NAME='$name'"
    echo "export GIT_AUTHOR_EMAIL='$email'"
    echo "export GIT_COMMITTER_NAME='$name'"
    echo "export GIT_COMMITTER_EMAIL='$email'"
  } >>"$CLAUDE_ENV_FILE"
elif ! identities_ok; then
  echo "Commit identity is still overridden by GIT_AUTHOR_*/GIT_COMMITTER_* variables." \
    "Commit with: GIT_AUTHOR_NAME=$name GIT_AUTHOR_EMAIL=$email" \
    "GIT_COMMITTER_NAME=$name GIT_COMMITTER_EMAIL=$email git commit ..."
  exit 0
fi

echo "Commit identity for this repository: $name <$email>. Add no Co-authored-by or other attribution lines (see CLAUDE.md)."
