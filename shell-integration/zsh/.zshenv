# Jim's session service points ZDOTDIR here for a zsh it starts (src/session/server.coil),
# so that zsh reads this file in place of the user's .zshenv. Put ZDOTDIR back, read the
# user's .zshenv as zsh would have, then add Jim's shell integration to an interactive
# shell. Everything that could be an alias is quoted.

if [[ -n "${JIM_ZSH_ZDOTDIR+X}" ]]; then
    'builtin' 'export' ZDOTDIR="$JIM_ZSH_ZDOTDIR"
    'builtin' 'unset' 'JIM_ZSH_ZDOTDIR'
else
    'builtin' 'unset' 'ZDOTDIR'
fi

{
    # zsh reads $HOME's when ZDOTDIR is unset, and skips one it cannot read.
    'builtin' 'typeset' _jim_file="${ZDOTDIR-$HOME}/.zshenv"
    [[ ! -r "$_jim_file" ]] || 'builtin' 'source' '--' "$_jim_file"
} always {
    if [[ -o 'interactive' ]]; then
        # The directory this file is in.
        'builtin' 'typeset' _jim_file="${${(%):-%x}:A:h}/jim-integration"
        [[ ! -r "$_jim_file" ]] || 'builtin' 'source' '--' "$_jim_file"
    fi
    'builtin' 'unset' '_jim_file'
}
