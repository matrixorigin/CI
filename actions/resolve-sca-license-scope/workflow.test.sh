#!/usr/bin/env bash
set -euo pipefail

root="$(cd "$(dirname "$0")/../.." && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

# Run the workflow step itself, including its defaults and license-eye arguments.
awk '
  /^      - name: Static Code Analysis$/ { step = 1; next }
  step && !run && /^      - / { exit }
  step && /^        run: \|$/ { run = 1; next }
  run && NF && !/^          / { exit }
  run { print substr($0, 11) }
' "$root/.github/workflows/ci.yaml" > "$work/step.sh"
test -s "$work/step.sh"

export GITHUB_WORKSPACE="$work"
printf 'fixture policy\n' > "$work/.licenserc.yml"
printf 'install-static-check-tools:\n\tfixture tools\n\n' > "$work/recipe"
cp "$work/recipe" "$work/Makefile"
printf 'static-check-analysis:\n' >> "$work/Makefile"
printf 'pkg/example.go\0' > "$work/paths"

# Supply the reviewed digests offline, only for the intended hash inputs.
policy_input="$(sha256sum < "$work/.licenserc.yml")"
recipe_input="$(sha256sum < "$work/recipe")"
sha256sum() {
  case "$(cat "$@" | command sha256sum)" in
    "$policy_input") printf '%s  .licenserc.yml\n' "$fixture_policy" ;;
    "$recipe_input") printf '%s  -\n' "$fixture_recipe" ;;
    *) echo "Unexpected hash input" >&2; return 1 ;;
  esac
}
license-eye() { echo "$*" >> "$work/calls"; }
make() { echo "$1" >> "$work/calls"; }

full='-c .licenserc.yml header check'
targeted="$full -- pkg/example.go"
dependency='-c .licenserc.yml dep check'

check() {
  local fixture_policy="$1" fixture_recipe="$2" expected="$5"
  local SCA_LICENSE_HEADER_FULL="$3" SCA_LICENSE_DEPENDENCY_CHECK="$4"
  local SCA_LICENSE_PATHS_FILE="${6-$work/paths}"
  : > "$work/calls"
  (source "$work/step.sh") > "$work/log"
  expected+=$'\nstatic-check-analysis'
  if [[ "$(cat "$work/calls")" != "$expected" ]]; then
    printf 'policy=%s recipe=%s header=%s dep=%s\nExpected:\n%s\nActual:\n' \
      "$fixture_policy" "$fixture_recipe" "$3" "$4" "$expected" >&2
    cat "$work/calls" "$work/log" >&2
    exit 1
  fi
}

# Independent fixtures catch accidental changes to either half of a reviewed pair.
pairs=(
  # main
  87e60eaaf0bbc55ee49b609a3f6c2eca25f7f66fdf3d2d90cfefe35b8c892f3b:597f5f28b8b32cdf68d6a5e431e64bce11b7ec8207e288d53e0b0bb8adf50e77
  # 4.2-dev
  2b030e9c0bc1b65b062e9039a4ff5efc185b9f7189ec658b147aaeed9652559c:16f233e8b83183889fa284d3b354fbf08c2d2b3630e87f93c7c0e9a67d1548f1
  # Previously validated pair
  0d7fbab69ced8ee9a79ab07a0bcd18b9000b76b6068c417e0ba2ace654409588:4e79f64050864c9c411fc7a6cc6c206788d5480c8f3164e71ee6993231b2a5cb
)
unknown="$(printf '%064d' 0)"
both="$full"$'\n'"$dependency"

check_fallback() {
  local header dep
  for header in true false; do
    for dep in true false; do
      check "$1" "$2" "$header" "$dep" "$both"
    done
  done
}

for pair in "${pairs[@]}"; do
  policy="${pair%:*}"
  recipe="${pair#*:}"
  check "$policy" "$recipe" false false "$targeted"
  check "$policy" "$recipe" false true "$targeted"$'\n'"$dependency"
  check "$policy" "$recipe" true false "$full"
  check "$policy" "$recipe" true true "$both"
  check "$policy" "$recipe" '' '' "$both" ''
  check "$policy" "$recipe" false false "$full" "$work/missing"

  for other in "${pairs[@]}"; do
    if [[ "$other" != "$pair" ]]; then
      check_fallback "$policy" "${other#*:}"
    fi
  done
  check_fallback "$policy" "$unknown"
  check_fallback "$unknown" "$recipe"
done
check_fallback "$unknown" "$unknown"
echo 'SCA license workflow checks passed'
