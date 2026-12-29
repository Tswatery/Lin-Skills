#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")" && pwd)"

if [[ "${1:-}" == "--update" ]]; then
  echo "==> Updating all upstream submodules..."
  git -C "$REPO_DIR" submodule update --init --recursive --remote
fi

AGENTS_DIR="$HOME/.agents/skills"
TARGETS=(
  "$HOME/.claude/skills"
  "$HOME/.codex/skills"
  "$HOME/.gemini/config/skills"
)

mkdir -p "$AGENTS_DIR"
for t in "${TARGETS[@]}"; do
  mkdir -p "$t"
done

# 仅替换已有软链或指向旧副本的目录（保留非本清单管理的本地私有/宿主技能）
link_skill() {
  local name="$1"
  local src="$2"
  if [[ ! -d "$src" ]]; then
    echo "WARN: source missing for $name ($src), skipping"
    return
  fi

  local canonical="$AGENTS_DIR/$name"
  if [[ -L "$canonical" ]]; then
    rm -f "$canonical"
  elif [[ -d "$canonical" ]]; then
    # 如果本地是旧拷贝目录，备份后替换为软链，保证唯一源在 Lin-Skills
    local backup_dir="$HOME/.agents/.skills-backup-$(date +%Y%m%d)"
    mkdir -p "$backup_dir"
    mv "$canonical" "$backup_dir/$name"
  fi
  ln -s "$src" "$canonical"

  for t in "${TARGETS[@]}"; do
    local dst="$t/$name"
    if [[ -L "$dst" ]]; then
      rm -f "$dst"
    elif [[ -d "$dst" ]]; then
      rm -rf "$dst"
    fi
    ln -s "$canonical" "$dst"
  done
  echo "  [OK] $name -> $src"
}

echo "==> Linking personal skills (my-skills/)..."
for d in "$REPO_DIR"/my-skills/*; do
  [[ -d "$d" && -f "$d/SKILL.md" ]] || continue
  link_skill "$(basename "$d")" "$d"
done

echo "==> Linking upstream vendor skills (vendor/)..."
# 1. HKUSTDial/Supervisor-Skills (12 skills)
for d in "$REPO_DIR"/vendor/Supervisor-Skills/skills/* "$REPO_DIR"/vendor/Supervisor-Skills/others/*; do
  [[ -d "$d" && -f "$d/SKILL.md" ]] || continue
  link_skill "$(basename "$d")" "$d"
done

# 2. GoogleChrome/modern-web-guidance
link_skill "modern-web-guidance" "$REPO_DIR/vendor/modern-web-guidance/skills/modern-web-guidance"

# 3. vercel-labs/skills (find-skills)
link_skill "find-skills" "$REPO_DIR/vendor/vercel-skills/skills/find-skills"

# 4. morluto/rea (reverse-engineer-anything)
link_skill "reverse-engineer-anything" "$REPO_DIR/vendor/rea/.agents/skills/reverse-engineer-anything"

# 5. jackwener/wechat-article-to-markdown
link_skill "wechat-article-to-markdown" "$REPO_DIR/vendor/wechat-article-to-markdown"

# 7. backnotprop/pstack (selected skills + teach deps: how, why)
for s in reframe unslop technical-writing teach how why; do
  link_skill "$s" "$REPO_DIR/vendor/pstack/skills/$s"
done

# 8. JimLiu/baoyu-skills
for d in "$REPO_DIR"/vendor/baoyu-skills/skills/*; do
  [[ -d "$d" && -f "$d/SKILL.md" ]] || continue
  link_skill "$(basename "$d")" "$d"
done

echo "==> Done. All managed skills synced to ~/.agents/skills and Claude/Codex/Gemini."
