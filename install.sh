#!/usr/bin/env bash
# Installs, reports on and uninstalls tm and its Claude Code plugin at one version.
#   ./install.sh [install|status|uninstall] [--ref <git ref>] [--from <checkout>]
#   curl -fsSL https://raw.githubusercontent.com/TaigoPedrosa/TaskManager/main/install.sh | bash -s -- [args]
set -euo pipefail

REPO=TaigoPedrosa/TaskManager
PLUGIN=taskmanager@taskmanager
MARKETPLACE=taskmanager
CODEGRAPH_FIX="npm install -g @colbymchenry/codegraph"
# Script-level, not local: the EXIT trap runs after install() returns.
WORK=
trap 'rm -rf "${WORK:-}"' EXIT

usage() {
    cat <<EOF
Usage: install.sh [install|status|uninstall] [--ref <git ref>] [--from <checkout>]

  install     install tm (uv tool) and the Claude Code plugin at one version (default)
  status      report tm, the plugin, its marketplace source, the Gemini link and codegraph;
              non-zero when tm or the plugin is missing or their versions differ
  uninstall   remove what install created

  --ref <ref>       git ref of $REPO to install (default: main)
  --from <path>     install from a local checkout instead of GitHub; --ref is ignored

The plugin goes into the Claude Code profile CLAUDE_CONFIG_DIR names (~/.claude when unset).
EOF
}

say() { printf '%s\n' "$*"; }
fail() {
    printf 'install.sh: %s\n' "$*" >&2
    exit 1
}

COMMAND=install
DEFAULT_REF=main
REF=$DEFAULT_REF
FROM=
while [ $# -gt 0 ]; do
    case "$1" in
        install | status | uninstall) COMMAND=$1 ;;
        --ref)
            [ $# -ge 2 ] || fail "--ref needs a git ref"
            REF=$2
            shift
            ;;
        --from)
            [ $# -ge 2 ] || fail "--from needs a checkout path"
            FROM=$2
            shift
            ;;
        -h | --help)
            usage
            exit 0
            ;;
        *)
            usage >&2
            exit 2
            ;;
    esac
    shift
done

if [ -n "$FROM" ]; then
    FROM=$(cd "$FROM" 2>/dev/null && pwd) || fail "--from: no such directory"
    [ -f "$FROM/pyproject.toml" ] || fail "--from $FROM: not a TaskManager checkout (no pyproject.toml)"
    TOOL_SOURCE=$FROM
    MARKETPLACE_SOURCE=$FROM
else
    TOOL_SOURCE=
    MARKETPLACE_SOURCE="https://github.com/$REPO.git#$REF"
fi

PROFILE=${CLAUDE_CONFIG_DIR:-$HOME/.claude}
GEMINI_DIR=$HOME/.gemini/extensions
GEMINI_LINK=$GEMINI_DIR/taskmanager
# Present only when install made GEMINI_DIR, so uninstall never removes a folder it did not create.
GEMINI_MARKER=$GEMINI_DIR/.taskmanager-created
# The target install last linked GEMINI_LINK to, so a link the user made is never repointed or removed.
GEMINI_OWNED=$GEMINI_DIR/.taskmanager-link

has() { command -v "$1" >/dev/null 2>&1; }

tm_bin() {
    if has uv; then
        printf '%s/tm\n' "$(uv tool dir --bin)"
    else
        command -v tm || true
    fi
}

tm_version() {
    local bin
    bin=$(tm_bin)
    [ -n "$bin" ] && [ -x "$bin" ] || return 0
    "$bin" --version 2>/dev/null | awk '{print $NF}' || true
}

# Reads the version off `claude plugin list --json`, pretty-printed or compact.
plugin_version() {
    has claude || return 0
    claude plugin list --json 2>/dev/null | tr -d '\n' | tr '{}' '\n' \
        | grep "\"$PLUGIN\"" | sed -n 's/.*"version": *"\([^"]*\)".*/\1/p' | head -n 1 || true
}

# Claude Code caches a plugin by version and leaves a cached copy of the same version alone, so a
# fix pushed without a version bump never reaches a profile that cached the earlier files.
refresh_cached_plugin() {
    local version cached fresh
    version=$(plugin_version)
    [ -n "$version" ] || return 0
    cached=$PROFILE/plugins/cache/$MARKETPLACE/${PLUGIN%@*}/$version
    # A directory marketplace is read in place, so there is no copy under the profile.
    fresh=${FROM:+$FROM/plugin}
    fresh=${fresh:-$PROFILE/plugins/marketplaces/$MARKETPLACE/plugin}
    [ -d "$cached" ] && [ -d "$fresh" ] || return 0
    # Claude Code writes .in_use/<pid> and .orphaned_at into the cache itself; they are no file of the plugin.
    ! diff -rq -x .in_use -x .orphaned_at "$fresh" "$cached" >/dev/null 2>&1 || return 0
    say "plugin: refreshing the cached $PLUGIN $version from the marketplace copy, so Claude Code resets its saved options and data"
    claude plugin uninstall "$PLUGIN"
    claude plugin install "$PLUGIN"
}

marketplace_added() {
    claude plugin marketplace list --json 2>/dev/null | tr -d ' \n' \
        | grep -q "\"name\":\"$MARKETPLACE\""
}

json_field() { sed -n "s/.*\"$1\": *\"\([^\"]*\)\".*/\1/p"; }

# The source the marketplace was added from, as a directory or `<git url>[#<ref>]`. Reads the
# entry flat or with its source nested as an object, and a github `repo` as its https url.
marketplace_source() {
    local entry path url repo ref
    entry=$(claude plugin marketplace list --json 2>/dev/null | tr -d '\n' \
        | sed 's/"source": *{\([^{}]*\)}/\1/g' | tr '{}' '\n' \
        | grep "\"name\": *\"$MARKETPLACE\"" | head -n 1) || return 0
    path=$(printf "%s" "$entry" | json_field path)
    url=$(printf "%s" "$entry" | json_field url)
    repo=$(printf "%s" "$entry" | json_field repo)
    ref=$(printf "%s" "$entry" | json_field ref)
    [ -z "$repo" ] || url="https://github.com/$repo.git"
    if [ -n "$path" ]; then
        printf '%s\n' "$path"
    else
        printf '%s\n' "$url${ref:+#$ref}"
    fi
}

# A marketplace with no ref tracks the default branch, the same as one pinned to it.
is_install_source() {
    [ "$1" = "$MARKETPLACE_SOURCE" ] \
        || { [ -z "$FROM" ] && [ "$REF" = "$DEFAULT_REF" ] && [ "$1" = "https://github.com/$REPO.git" ]; }
}

# A link install made: it points where install last pointed it, or at the marketplace copy.
gemini_link_is_ours() {
    local target
    [ -L "$GEMINI_LINK" ] || return 1
    target=$(readlink "$GEMINI_LINK")
    [ "$target" = "$PROFILE/plugins/marketplaces/$MARKETPLACE" ] \
        || { [ -f "$GEMINI_OWNED" ] && [ "$(cat "$GEMINI_OWNED")" = "$target" ]; }
}

gemini_source() {
    if [ -n "$FROM" ]; then
        printf '%s\n' "$FROM"
    elif [ -f "$PROFILE/plugins/marketplaces/$MARKETPLACE/gemini-extension.json" ]; then
        printf '%s\n' "$PROFILE/plugins/marketplaces/$MARKETPLACE"
    fi
}

report_codegraph() {
    if has codegraph; then
        say "codegraph: $(command -v codegraph)"
    else
        say "codegraph: absent (optional): $CODEGRAPH_FIX"
    fi
}

install() {
    has uv || fail "uv is required: https://docs.astral.sh/uv/getting-started/installation/"
    has git || fail "git is required: https://git-scm.com/downloads"

    WORK=$(mktemp -d)
    local pins_dir
    if [ -n "$FROM" ]; then
        pins_dir=$FROM
    else
        pins_dir=$WORK/src
        git -C "$WORK" init -q
        git -C "$WORK" fetch -q --depth 1 "https://github.com/$REPO.git" "$REF" \
            || fail "could not fetch $REF from github.com/$REPO"
        mkdir "$pins_dir"
        git -C "$WORK" show FETCH_HEAD:pyproject.toml >"$pins_dir/pyproject.toml"
        git -C "$WORK" show FETCH_HEAD:uv.lock >"$pins_dir/uv.lock"
        # An annotated tag's FETCH_HEAD is the tag object; the install needs the commit it names.
        TOOL_SOURCE="git+https://github.com/$REPO@$(git -C "$WORK" rev-parse 'FETCH_HEAD^{commit}')"
    fi
    [ -f "$pins_dir/uv.lock" ] || fail "$TOOL_SOURCE has no uv.lock to read the pinned versions from"
    uv export --quiet --locked --no-dev --no-emit-project --no-hashes \
        --directory "$pins_dir" -o "$WORK/constraints.txt" \
        || fail "could not read the versions uv.lock pins at $TOOL_SOURCE; if uv.lock is out of date with pyproject.toml run: uv lock; if this uv is too old to read it run: uv self update"

    say "tm: uv tool install $TOOL_SOURCE with the versions uv.lock pins"
    uv tool install --force --reinstall -c "$WORK/constraints.txt" "$TOOL_SOURCE"

    if has claude; then
        say "plugin: $PLUGIN from $MARKETPLACE_SOURCE into $PROFILE"
        # Claude Code refuses to add a git source over a marketplace added from another source.
        local added
        added=$(marketplace_source)
        if [ -z "$added" ] || ! is_install_source "$added"; then
            if [ -n "$added" ]; then
                say "plugin: moving $MARKETPLACE off $added, so Claude Code resets $PLUGIN's saved options and data"
                claude plugin marketplace remove "$MARKETPLACE"
            fi
            claude plugin marketplace add "$MARKETPLACE_SOURCE"
        fi
        claude plugin marketplace update "$MARKETPLACE"
        [ -n "$(plugin_version)" ] || claude plugin install "$PLUGIN"
        claude plugin update "$PLUGIN"
        refresh_cached_plugin
    else
        say "plugin: claude is not on PATH; once it is, run:"
        say "  claude plugin marketplace add $MARKETPLACE_SOURCE"
        say "  claude plugin install $PLUGIN"
    fi

    local source
    source=$(gemini_source)
    if [ ! -d "$HOME/.gemini" ]; then
        say "gemini: skipped, ~/.gemini does not exist"
    elif [ -e "$GEMINI_LINK" ] && [ ! -L "$GEMINI_LINK" ]; then
        say "gemini: skipped, $GEMINI_LINK exists and is not a link"
    elif [ -L "$GEMINI_LINK" ] && ! gemini_link_is_ours; then
        say "gemini: skipped, $GEMINI_LINK is a link install did not make"
    elif [ -z "$source" ]; then
        say "gemini: skipped, no local copy of the extension (install the plugin or use --from)"
    else
        if [ ! -d "$GEMINI_DIR" ]; then
            mkdir "$GEMINI_DIR"
            : >"$GEMINI_MARKER"
        fi
        ln -sfn "$source" "$GEMINI_LINK"
        printf '%s\n' "$source" >"$GEMINI_OWNED"
        say "gemini: $GEMINI_LINK -> $source"
    fi

    local tm plugin
    tm=$(tm_version)
    [ -n "$tm" ] || fail "tm --version did not run from $(tm_bin)"
    plugin=$(plugin_version)
    if has claude; then
        [ -n "$plugin" ] || fail "$PLUGIN is not installed in $PROFILE"
        [ "$tm" = "$plugin" ] || fail "tm $tm differs from plugin $plugin"
    fi
    say "tm $tm installed at $(tm_bin)${plugin:+, plugin $plugin}"
    report_codegraph
}

status() {
    local rc=0 tm plugin
    tm=$(tm_version)
    if [ -n "$tm" ]; then
        say "tm: $(tm_bin) $tm"
    else
        say "tm: not installed"
        rc=1
    fi

    if ! has claude; then
        say "plugin: claude is not on PATH"
        rc=1
    else
        plugin=$(plugin_version)
        if [ -n "$plugin" ]; then
            say "plugin: $PLUGIN $plugin in $PROFILE"
        else
            say "plugin: $PLUGIN not installed in $PROFILE"
            rc=1
        fi
        if [ -n "$tm" ] && [ -n "$plugin" ] && [ "$tm" != "$plugin" ]; then
            say "mismatch: tm $tm differs from plugin $plugin"
            rc=1
        fi
        local source
        source=$(marketplace_source)
        if [ -n "$source" ]; then
            say "marketplace: $MARKETPLACE from $source"
        else
            say "marketplace: $MARKETPLACE not added"
        fi
    fi

    if [ -L "$GEMINI_LINK" ]; then
        say "gemini: $GEMINI_LINK -> $(readlink "$GEMINI_LINK")"
    else
        say "gemini: not linked"
    fi
    report_codegraph
    return "$rc"
}

uninstall() {
    if has uv && uv tool list 2>/dev/null | grep '^taskmanager ' >/dev/null; then
        uv tool uninstall taskmanager
    fi
    if has claude; then
        if [ -n "$(plugin_version)" ]; then
            claude plugin uninstall "$PLUGIN"
        fi
        if marketplace_added; then
            claude plugin marketplace remove "$MARKETPLACE"
        fi
    fi
    if gemini_link_is_ours; then
        rm "$GEMINI_LINK"
    fi
    rm -f "$GEMINI_OWNED"
    if [ -f "$GEMINI_MARKER" ]; then
        rm "$GEMINI_MARKER"
        rmdir "$GEMINI_DIR" 2>/dev/null || true
    fi
    say "uninstalled"
}

"$COMMAND"
