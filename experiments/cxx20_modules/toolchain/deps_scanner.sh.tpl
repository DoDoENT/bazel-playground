#!/bin/bash
# C++20 module dependency scanner for apple_support's Xcode toolchain.
#
# Xcode does not ship clang-scan-deps, so the hermetic LLVM's clang-scan-deps
# scans the very command line Xcode's clang++ will get. Like wrapped_clang, it
# resolves apple_support's __BAZEL_* path placeholders first.
set -euo pipefail

scanner="%{scanner}"
cxx="${DEVELOPER_DIR}/Toolchains/XcodeDefault.xctoolchain/usr/bin/clang++"

expand() {
    local a="$1"
    a="${a//__BAZEL_XCODE_DEVELOPER_DIR__/$DEVELOPER_DIR}"
    a="${a//__BAZEL_XCODE_SDKROOT__/$SDKROOT}"
    a="${a//__BAZEL_EXECUTION_ROOT_CANONICAL__/$PWD}"
    a="${a//__BAZEL_EXECUTION_ROOT__/$PWD}"
    printf '%s' "$a"
}

args=()
add() {
    case "$1" in
        STRIP_DEBUG_SYMBOLS | LINKED_BINARY=* | DSYM_HINT_*) ;;
        *) args+=("$(expand "$1")") ;;
    esac
}

for a in "$@"; do
    if [[ "$a" == @* && -f "${a#@}" ]]; then
        while IFS= read -r line || [[ -n "$line" ]]; do add "$line"; done <"${a#@}"
    else
        add "$a"
    fi
done

# Ask Xcode clang for its resource dir (stdarg.h & co.); the scanner is a newer LLVM.
"$scanner" -format=p1689 -resource-dir-recipe=invoke-compiler -- "$cxx" "${args[@]}" >"$DEPS_SCANNER_OUTPUT_FILE"
