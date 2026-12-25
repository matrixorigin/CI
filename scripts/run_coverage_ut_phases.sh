#!/usr/bin/env bash
# Run coverage UT as two sequential go test passes: every package that does
# not start an embedded MO cluster, then the embedded-cluster packages on
# their own with bounded parallelism. Running everything in one `go test -p N`
# let embedded clusters overlap with heavy packages and with the linking of
# other coverage binaries, so a cluster's CN could see the runner's free
# memory fall below its admission reserve and reject trivial statements
# (matrixorigin/matrixone#33077). The caller plans the passes from the
# dependencies of the same non-race test binaries that we run here.
#
# stdout carries only `go test -json` events: the caller stores it as the JSON
# report. Diagnostics go to the phase-timing file.
#
# Usage:
#   run_coverage_ut_phases.sh --profile FILE --phase-timing FILE \
#     --parallelism N --embedded-parallelism M \
#     --ordinary FILE --embedded FILE -- GO_TEST_FLAGS...
#
# --ordinary and --embedded list disjoint test packages, one per line.
# An empty file skips that pass. GO_TEST_FLAGS must not include -p,
# -coverprofile or package arguments.
set -uo pipefail

profile=''
phase_timing=''
parallelism=''
embedded_parallelism=''
ordinary_file=''
embedded_file=''
while (( $# > 0 )); do
  case "$1" in
    --profile) profile=$2; shift 2 ;;
    --phase-timing) phase_timing=$2; shift 2 ;;
    --parallelism) parallelism=$2; shift 2 ;;
    --embedded-parallelism) embedded_parallelism=$2; shift 2 ;;
    --ordinary) ordinary_file=$2; shift 2 ;;
    --embedded) embedded_file=$2; shift 2 ;;
    --) shift; break ;;
    *) echo "run_coverage_ut_phases.sh: unknown argument: $1" >&2; exit 2 ;;
  esac
done
if [[ -z "${profile}" || -z "${phase_timing}" || -z "${ordinary_file}" || -z "${embedded_file}" ]] ||
  ! [[ "${parallelism}" =~ ^[1-9][0-9]*$ && "${embedded_parallelism}" =~ ^[1-9][0-9]*$ ]] ||
  (( $# == 0 )); then
  echo "run_coverage_ut_phases.sh: invalid arguments" >&2
  exit 2
fi
go_test_flags=("$@")

mapfile -t ordinary < "${ordinary_file}" || exit 1
mapfile -t embedded < "${embedded_file}" || exit 1
(( ${#ordinary[@]} + ${#embedded[@]} > 0 )) || exit 1

log_phase() {
  echo "$*" >> "${phase_timing}"
}

# run_pass NAME PARALLELISM PROFILE PACKAGES... runs one go test pass and
# records its result. A pass with no packages is skipped.
run_pass() {
  local name=$1 pass_parallelism=$2 pass_profile=$3
  shift 3
  if (( $# == 0 )); then
    log_phase "phase=coverage_ut_${name} status=skipped packages=0"
    return 0
  fi
  local started=${SECONDS} status
  log_phase "phase=coverage_ut_${name} status=started packages=$# parallelism=${pass_parallelism}"
  rm -f "${pass_profile}" || return 1
  # -coverpkg names every package, so a pass warns once for each one that no
  # package in that pass imports. The single pass never did; drop the warning
  # so the report stays pure JSON, and pass any other stderr through.
  {
    go test "${go_test_flags[@]}" -p "${pass_parallelism}" -coverprofile="${pass_profile}" "$@" 2>&1 1>&3 3>&- |
      grep --line-buffered -v '^warning: no packages being tested depend on matches for pattern ' >&2
    status=${PIPESTATUS[0]}
  } 3>&1
  log_phase "phase=coverage_ut_${name} status=${status} elapsed_seconds=$((SECONDS - started))"
  return "${status}"
}

ordinary_profile="${profile}.ordinary"
embedded_profile="${profile}.embedded"
run_pass ordinary "${parallelism}" "${ordinary_profile}" ${ordinary[@]+"${ordinary[@]}"}
ordinary_status=$?
# A signal means the caller is stopping the run; do not start another pass.
if (( ordinary_status > 128 )); then
  exit "${ordinary_status}"
fi
# The cluster admission pool lets this many processes hold a cluster at once;
# keep it equal to the pass parallelism so every running package can proceed.
MO_TEST_CLUSTER_ADMISSION_POOL_SIZE="${embedded_parallelism}" \
  run_pass embedded "${embedded_parallelism}" "${embedded_profile}" ${embedded[@]+"${embedded[@]}"}
embedded_status=$?
if (( ordinary_status != 0 )); then
  exit "${ordinary_status}"
fi
exit "${embedded_status}"
