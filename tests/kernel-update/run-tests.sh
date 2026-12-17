#!/usr/bin/env bash
set -euo pipefail

here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
root=$(cd -- "$here/../.." && pwd)

work=$(mktemp -d "${TMPDIR:-/tmp}/ku-tests.XXXXXX")
trap 'rm -rf "$work"' EXIT

python_failures=0
# -B: the scripts load as modules here, and leave no __pycache__.
python3 -B -m unittest discover --buffer --start-directory "$here" --top-level-directory "$here" ||
    python_failures=1

total=0
failures=0

ok() {
    total=$((total + 1))
    printf 'ok   %s\n' "$1"
}

bad() {
    total=$((total + 1))
    failures=$((failures + 1))
    printf 'FAIL %s\n' "$1"
    shift
    local line
    for line in "$@"; do
        printf '       %s\n' "$line"
    done
}

contains() { # name haystack needle
    case $2 in
        *"$3"*) ok "$1" ;;
        *) bad "$1" "missing: $3" ;;
    esac
}

expect_status() { # name want cmd...
    local name=$1 want=$2 got=0
    shift 2
    "$@" >/dev/null 2>&1 || got=$?
    if [ "$got" -eq "$want" ]; then
        ok "$name"
    else
        bad "$name" "expected status $want, got $got"
    fi
}

# --- decode-app-key.sh ---------------------------------------------------
decode_out=$work/github-output
pem=$(printf -- '-----BEGIN TEST KEY-----\nQUJDREVGRw==\n-----END TEST KEY-----')
run_decode() { # secret
    : >"$decode_out"
    SECRET_VALUE=$1 GITHUB_OUTPUT=$decode_out \
        "$root/scripts/kernel-update/decode-app-key.sh"
}
expect_status "decode_app_key takes a raw PEM key" 0 run_decode "$pem"
contains "decode_app_key writes the raw key" "$(cat "$decode_out")" "$pem"
contains "decode_app_key names the output" "$(cat "$decode_out")" "private-key<<pk_"
expect_status "decode_app_key takes a base64 key" 0 run_decode \
    "$(printf '%s' "$pem" | base64 | tr -d '\n')"
contains "decode_app_key writes the decoded key" "$(cat "$decode_out")" "$pem"
expect_status "decode_app_key exits 1 on an empty secret" 1 run_decode ""
expect_status "decode_app_key exits 1 when the value is no PEM key" 1 run_decode \
    "$(printf 'not a key' | base64 | tr -d '\n')"

printf '\n%s shell tests, %s failures\n' "$total" "$failures"
[ "$failures" -eq 0 ] && [ "$python_failures" -eq 0 ]
