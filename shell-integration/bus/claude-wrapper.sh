# Shell integration for jim-bus (works in both zsh and bash).
# Automatically attaches `--channels plugin:jim@jim-local` to interactive `claude`
# sessions (including aliases like `cld`) without breaking subcommands or `-p` print mode.
# Set JIM_BUS_NO_CHANNELS=1 to bypass.
claude() {
    if [ -n "${JIM_BUS_NO_CHANNELS:-}" ] || [ ! -t 0 ] || [ ! -t 1 ] || \
       [ ! -x "$HOME/.local/bin/jim-bus" ] || \
       ! command grep -q '"jim@jim-local"' "$HOME/.claude/plugins/installed_plugins.json" 2>/dev/null; then
        command claude "$@"
        return
    fi

    case "${1:-}" in
        plugin|mcp|update|upgrade|doctor|config|setup-token|migrate-installer|auth|login|logout|install|help)
            command claude "$@"
            return
            ;;
    esac

    for _jim_arg in "$@"; do
        case "$_jim_arg" in
            -p|--print|-h|--help|-v|--version|--channels|--channels=*|--dangerously-load-development-channels)
                command claude "$@"
                return
                ;;
        esac
    done

    command claude --channels plugin:jim@jim-local "$@"
}
