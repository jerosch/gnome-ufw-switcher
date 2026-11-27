#!/bin/sh
# install-auto-rule.sh — install/remove the Polkit rule that lets
# UFW Switcher apply previously authorized profiles without prompting.
#
# Run as root (via pkexec from the extension preferences).
# Usage: install-auto-rule.sh install|remove

set -eu

RULE_DIR="/etc/polkit-1/rules.d"
RULE_PATH="${RULE_DIR}/80-org.gnome.ufw-switcher.rules"

case "${1:-}" in
  install)
    mkdir -p "$RULE_DIR"
    cat > "$RULE_PATH" <<'EOF'
// UFW Switcher: allow unattended application of profiles that were
// previously applied with full authorization (ApplyAutoProfile).
// Profile content is validated by the daemon; this rule only skips the
// confirmation prompt for local, active sessions.
// Managed by the UFW Switcher preferences window; remove it there.
// Note: polkit >= 126 evaluates rules with Duktape, which rejects
// "#" comments. Only "//" and "/* */" are valid JavaScript here.
polkit.addRule(function(action, subject) {
    if (action.id === "org.gnome.ufw-switcher.apply-auto" &&
        subject.local && subject.active) {
        return polkit.Result.YES;
    }
});
EOF
    chown root:root "$RULE_PATH"
    chmod 644 "$RULE_PATH"
    echo "Installed: $RULE_PATH"
    ;;
  remove)
    rm -f "$RULE_PATH"
    echo "Removed: $RULE_PATH"
    ;;
  *)
    echo "Usage: $0 install|remove" >&2
    exit 2
    ;;
esac
