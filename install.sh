#!/bin/sh
# Install baton for this user: three symlinks, nothing copied, no settings changed.
#   ./install.sh           show what it will do, then ask
#   ./install.sh --yes     do it without asking
#   ./install.sh --remove  remove the symlinks again (only ones that point into this folder)
set -eu
here="$(cd "$(dirname "$0")" && pwd)"

links="$HOME/.local/bin/baton=$here/bin/baton
$HOME/.claude/skills/baton=$here/skills/claude/baton
$HOME/.codex/skills/baton=$here/skills/codex/baton"

if [ "${1:-}" = "--remove" ]; then
    echo "$links" | while IFS='=' read -r link target; do
        if [ -L "$link" ] && [ "$(readlink "$link")" = "$target" ]; then
            rm "$link" && echo "removed $link"
        fi
    done
    if [ -e "$HOME/Library/LaunchAgents/com.baton.app.plist" ]; then
        echo "Baton still starts when you log in. To stop that:  $here/bin/baton app --background off"
    fi
    exit 0
fi

echo "baton will create these symlinks (outside this folder):"
echo "$links" | while IFS='=' read -r link target; do
    if [ -L "$link" ] && [ "$(readlink "$link")" = "$target" ]; then state="already there"
    elif [ -e "$link" ] || [ -L "$link" ]; then state="SKIPPED: something else is already there"
    else state="new"; fi
    echo "  $link -> $target   ($state)"
done
echo "It changes no settings. Runs are saved in ~/.baton/ when you first use it."

if [ "${1:-}" != "--yes" ]; then
    printf "Go ahead? [y/N] "
    read -r answer
    [ "$answer" = "y" ] || [ "$answer" = "Y" ] || { echo "Nothing installed."; exit 1; }
fi

echo "$links" | while IFS='=' read -r link target; do
    if [ -e "$link" ] || [ -L "$link" ]; then continue; fi
    mkdir -p "$(dirname "$link")"
    ln -s "$target" "$link" && echo "linked $link"
done

case ":$PATH:" in
    *":$HOME/.local/bin:"*) ;;
    *) echo "Note: add ~/.local/bin to your PATH so 'baton' is found." ;;
esac
echo "Optional, and only if you want it (see README, 'Running from the Codex panel'):"
echo "  Codex: add  prefix_rule(pattern=[\"baton\"], decision=\"allow\")  to ~/.codex/rules/default.rules"
echo "  Claude Code: allow 'Bash(baton *)' when it first asks."
