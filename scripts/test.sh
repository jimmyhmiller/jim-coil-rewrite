#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
mkdir -p build
MACOSX_DEPLOYMENT_TARGET="$(python3 scripts/macos.py)"  # as scripts/build.py does
export MACOSX_DEPLOYMENT_TARGET
# --jit=native repeats Coil.toml's `jit`, which coil 451caf843 ignores.
coil build --jit=native  # the package build also produces build/jim-session, build/jim-coalition and build/bin/jimc
python3 scripts/widget_cache.py  # widgets built ahead of time, which the widget tests load
coil test --jit=native
# Links the service's terminal library, which Jim and so the other suites don't.
coil test tests/session_restore.coil --jit=native \
  --link-flag "$(python3 scripts/ghostty/link-flags.py vt)"

python3 tests/session_test.py
python3 tests/jimc_test.py
python3 tests/remote_terminal_test.py
python3 tests/bus_test.py
