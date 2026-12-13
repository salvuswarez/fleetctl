#!/usr/bin/env bash
# Check the ring-rule gaps that tests/unit/test_architecture.py does not cover.
#
#   1. Device vocabulary in src/fleetctl/core/ that FORBIDDEN_IN_CORE does not list.
#   2. Data files (yml/yaml/json/toml) under core/ naming a pack or app id; the test parses only .py.
#   3. src/fleetctl/agent/ and src/fleetctl/mcp/ reaching a pack or app directly
#      (they must go through the registry), which no architecture test scans.
#
# Run from the repo root. Prints one line per hit as path:line: text, grouped by
# check. Exits 1 if check 1, check 2 or the direct-import check finds anything. Bare
# mentions of a pack or app id in agent/ and mcp/ are listed for review only
# (comment lines dropped): most are docstrings naming a workflow, which is fine.
set -u

if [ ! -f tests/unit/test_architecture.py ]; then
    echo "ring_gaps: run from the fleetctl repo root" >&2
    exit 2
fi

FOUND=0
report() {
    local title="$1" out="$2"
    if [ -n "$out" ]; then
        FOUND=1
        echo "== $title"
        printf '%s\n' "$out"
    else
        echo "== $title: clean"
    fi
}
review() {
    local title="$1" out="$2"
    if [ -n "$out" ]; then
        echo "== $title (review only, does not fail)"
        printf '%s\n' "$out"
    else
        echo "== $title: clean"
    fi
}

# Pack and app ids come from the entry points, so a new pack is covered without editing this script.
IDS=$(awk '/^\[/{in_ep = ($0 ~ /entry-points\."fleetctl\.(packs|apps)"/); next} in_ep && /^[a-z_]+ = /{print $1}' pyproject.toml | paste -sd'|' -)

# Terms already in FORBIDDEN_IN_CORE are enforced by the test; check only the rest. Every pack and app
# id is included, so a new pack's name is checked in core/ before anyone adds it to the test.
FORBIDDEN=$(sed -n 's/^FORBIDDEN_IN_CORE = (\(.*\))$/\1/p' tests/unit/test_architecture.py | tr -d '" ' | tr ',' '\n')
TERMS=""
for term in nvidia steamos flatpak com.amazon "pm disable-user" $(printf '%s' "$IDS" | tr '|' ' '); do
    printf '%s\n' "$FORBIDDEN" | grep -qx -- "$term" || TERMS="$TERMS|$term"
done
TERMS=${TERMS#|}

if [ -n "$TERMS" ]; then
    report "core/ vocabulary not in FORBIDDEN_IN_CORE ($TERMS)" \
        "$(grep -rniE --include='*.py' -- "$TERMS" src/fleetctl/core || true)"
fi

DIRECT=$(grep -rnE --include='*.py' -- 'from fleetctl\.(packs|apps)|import fleetctl\.(packs|apps)' src/fleetctl/agent src/fleetctl/mcp 2>/dev/null || true)
report "agent/ and mcp/ importing a pack or app directly" "$DIRECT"
if [ -n "$IDS" ]; then
    # The architecture test parses only .py, so data shipped from core/ is never checked. A built-in
    # workflow there that names an app step puts app knowledge in the kernel (core rule 1).
    report "core/ data files naming a pack or app id ($IDS)" \
        "$(grep -rnwE --include='*.yml' --include='*.yaml' --include='*.json' --include='*.toml' -- "$IDS" src/fleetctl/core 2>/dev/null || true)"
    review "agent/ and mcp/ naming a pack or app id ($IDS) — check each is registry-mediated" \
        "$(grep -rnwE --include='*.py' -- "$IDS" src/fleetctl/agent src/fleetctl/mcp 2>/dev/null | grep -vE '^[^:]+:[0-9]+:[[:space:]]*#' || true)"
fi

exit $FOUND
