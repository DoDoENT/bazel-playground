#!/usr/bin/env bash

set -xeuo pipefail

if [[ -n "${TEST_TOTAL_SHARDS:-}" && -z "${TEST_SHARD_INDEX:-}" ]] || [[ -z "${TEST_TOTAL_SHARDS:-}" && -n "${TEST_SHARD_INDEX:-}" ]]; then
  echo "TEST_TOTAL_SHARDS and TEST_SHARD_INDEX must be set together." >&2
  exit 1
fi

adb="%(adb)s"
aapt2="%(aapt2)s"
redroid_image="%(redroid_image)s"
redroid_tags="%(redroid_tags)s"
redroid_runner="%(redroid_runner)s"
test_host_apk="%(test_host_apk)s"
instrumentation_apk="%(instrumentation_apk)s"
instrumentation_runner="%(instrumentation_runner)s"
coverage=false
redroid_port=""
redroid_port_explicit=false

while [[ $# -gt 0 ]]; do
  arg="$1"
  case "$arg" in
    --instrumentation_apk=*)
      instrumentation_apk="${arg##*=}"
      ;;
    --test_host_apk=*)
      test_host_apk="${arg##*=}"
      ;;
    --redroid_port=*)
      redroid_port="${arg##*=}"
      redroid_port_explicit=true
      ;;
    --coverage)
      coverage=true
      ;;
  esac
  shift
done

resolve_runfile() {
  local path="$1"
  if [[ -z "$path" ]]; then
    return 1
  elif [[ -e "$path" ]]; then
    printf '%s\n' "$path"
  elif [[ -n "${RUNFILES_DIR:-}" && -e "${RUNFILES_DIR}/$path" ]]; then
    printf '%s\n' "${RUNFILES_DIR}/$path"
  elif [[ -n "${TEST_SRCDIR:-}" && -n "${TEST_WORKSPACE:-}" && -e "${TEST_SRCDIR}/${TEST_WORKSPACE}/$path" ]]; then
    printf '%s\n' "${TEST_SRCDIR}/${TEST_WORKSPACE}/$path"
  elif [[ -n "${TEST_SRCDIR:-}" && -e "${TEST_SRCDIR}/$path" ]]; then
    printf '%s\n' "${TEST_SRCDIR}/$path"
  else
    echo "missing runfile: $path" >&2
    exit 1
  fi
}

adb="$(resolve_runfile "$adb")"
aapt2="$(resolve_runfile "$aapt2")"
redroid_image="$(resolve_runfile "$redroid_image")"
redroid_tags="$(resolve_runfile "$redroid_tags")"
redroid_runner="$(resolve_runfile "$redroid_runner")"
instrumentation_apk="$(resolve_runfile "$instrumentation_apk")"
if [[ -n "$test_host_apk" ]]; then
  test_host_apk="$(resolve_runfile "$test_host_apk")"
fi
image_tag="$(head -n 1 "$redroid_tags" | tr -d '\r')"
if [[ -z "$image_tag" ]]; then
  echo "No Redroid image tag found in $redroid_tags." >&2
  exit 1
fi

test_tmpdir="${TEST_TMPDIR:-$(mktemp -d)}"
state_dir="${test_tmpdir}/redroid"
redroid_state="${state_dir}/state.json"
redroid_log="${TEST_UNDECLARED_OUTPUTS_DIR:-$test_tmpdir}/redroid.log"
port_lock_root="${REDROID_PORT_LOCK_ROOT:-/tmp/bazel-redroid-ports}"
adb_server_port="${ANDROID_ADB_SERVER_PORT:-}"
adb_cmd=()
allocated_port_locks=()
instrumentation_app_id=""
test_host_app_id=""

is_integer() {
  [[ "$1" =~ ^[0-9]+$ ]]
}

is_port_available() {
  local port="$1"
  if ! is_integer "$port"; then
    return 1
  fi
  # 127.0.0.1 is IPv4 loopback on the host running this script, not inside the
  # Android guest. The services launched here share this network namespace,
  # including on a remote Bazel worker. The literal address avoids localhost
  # resolving to IPv6; this probe intentionally checks only IPv4 listeners.
  # This is best-effort: a failed connection does not prove bind() will succeed
  # (e.g. IPv6-only listeners, bound sockets not yet listening, or startup races).
  if (echo >"/dev/tcp/127.0.0.1/${port}") >/dev/null 2>&1; then
    return 1
  fi
  return 0
}

# Directory locks coordinate copies sharing this lock root; they do not reserve
# OS sockets or prevent unrelated processes from taking a port before startup.
reserve_port() {
  local port="$1"
  local lock_dir="${port_lock_root}/${port}.lock"
  mkdir -p "$port_lock_root"
  if mkdir "$lock_dir" 2>/dev/null; then
    printf '%s\n' "$$" >"${lock_dir}/pid"
    allocated_port_locks+=("$lock_dir")
    return 0
  fi
  if [[ -f "${lock_dir}/pid" ]]; then
    local lock_pid
    lock_pid="$(cat "${lock_dir}/pid")"
    if is_integer "$lock_pid" && ! kill -0 "$lock_pid" >/dev/null 2>&1; then
      rm -f "${lock_dir}/pid"
      rmdir "$lock_dir" >/dev/null 2>&1 || true
      if mkdir "$lock_dir" 2>/dev/null; then
        printf '%s\n' "$$" >"${lock_dir}/pid"
        allocated_port_locks+=("$lock_dir")
        return 0
      fi
    fi
  fi
  return 1
}

release_port() {
  local port="$1"
  local lock_dir="${port_lock_root}/${port}.lock"
  local kept_locks=()
  local existing_lock
  rm -f "${lock_dir}/pid"
  rmdir "$lock_dir" >/dev/null 2>&1 || true
  for existing_lock in "${allocated_port_locks[@]}"; do
    if [[ "$existing_lock" != "$lock_dir" ]]; then
      kept_locks+=("$existing_lock")
    fi
  done
  allocated_port_locks=("${kept_locks[@]}")
}

release_port_locks() {
  local lock_dir
  for lock_dir in "${allocated_port_locks[@]}"; do
    rm -f "${lock_dir}/pid"
    rmdir "$lock_dir" >/dev/null 2>&1 || true
  done
}

chosen_port=""
choose_port() {
  local offset_base="$1"
  local offset port
  for offset in $(seq 0 16383); do
    port=$((49152 + (($$ + offset_base + offset) % 16384)))
    if is_port_available "$port" && reserve_port "$port"; then
      chosen_port="$port"
      return
    fi
  done
  echo "Failed to find an available port." >&2
  exit 1
}

choose_adb_server_port() {
  choose_port 0
  adb_server_port="$chosen_port"
}

choose_redroid_port() {
  local requested="$1"
  if [[ -n "$requested" ]]; then
    if ! is_integer "$requested" || ((requested < 1024 || requested > 65535)); then
      echo "Invalid --redroid_port. Expected an integer in the 1024..65535 range, got: $requested" >&2
      exit 1
    fi
    if is_port_available "$requested" && reserve_port "$requested"; then
      redroid_port="$requested"
      return
    fi
    echo "Requested Redroid ADB port is not available: ${requested}" >&2
    exit 1
  fi
  choose_port 8192
  redroid_port="$chosen_port"
}

print_redroid_prerequisites() {
  cat >&2 <<'EOF'

Redroid requires an Android binder driver on the host kernel. The runner mounts
its own binderfs instance; if binderfs is unavailable it falls back to
/dev/binder, /dev/hwbinder, and /dev/vndbinder.

Typical binder setup:
  sudo modprobe binder_linux devices="binder,hwbinder,vndbinder"
  # Optional on kernels older than 5.18; this rule passes use_memfd=1 instead.
  sudo modprobe ashmem_linux

Current experimental limitation: stock Redroid images do not finish booting in
an unprivileged user namespace. Android init/zygote depend on cgroup-v1 mounts,
global sysctls, process priorities, and process-group semantics that an
unprivileged user namespace cannot provide. The launcher can start init, but a
complete boot currently requires host root/privileged execution (or a patched
Redroid image).

No Docker, Podman, or other container runtime is used. BuildBuddy Cloud and the
default Firecracker guest kernels cannot run Redroid because their kernels do
not provide binder.
EOF
}

print_redroid_log() {
  if [[ -f "$redroid_state" ]]; then
    "$redroid_runner" logs --state "$redroid_state" --tail 300 >&2 || true
  fi
}

cleanup_package() {
  local pkg_id="$1"
  "${adb_cmd[@]}" shell am force-stop "$pkg_id" >/dev/null 2>&1 || true
  "${adb_cmd[@]}" shell pm uninstall --user all "$pkg_id" >/dev/null 2>&1 || true
  "${adb_cmd[@]}" uninstall "$pkg_id" >/dev/null 2>&1 || true

  if "${adb_cmd[@]}" shell pm path "$pkg_id" 2>/dev/null | grep -q "package:"; then
    echo "Warning: $pkg_id still exists in PackageManager database. Forcing deep clear..." >&2
    "${adb_cmd[@]}" shell pm clear "$pkg_id" >/dev/null 2>&1 || true
    "${adb_cmd[@]}" shell pm uninstall --user all "$pkg_id" >/dev/null 2>&1 || true
  fi
}

cleanup() {
  set +e
  if ((${#adb_cmd[@]} == 0)); then
    if [[ -f "$redroid_state" ]]; then
      "$redroid_runner" stop --state "$redroid_state" >/dev/null 2>&1 || true
    fi
    release_port_locks
    return
  fi
  if [[ -n "${instrumentation_app_id:-}" ]]; then
    cleanup_package "$instrumentation_app_id"
  fi
  if [[ -n "${test_host_app_id:-}" ]]; then
    cleanup_package "$test_host_app_id"
  fi
  if [[ -f "$redroid_state" ]]; then
    "$redroid_runner" stop --state "$redroid_state" >/dev/null 2>&1 || true
  fi
  if [[ -n "$adb_server_port" ]]; then
    "$adb" -P "$adb_server_port" kill-server >/dev/null 2>&1 || true
  fi
  release_port_locks
}
trap cleanup EXIT

if [[ -z "$adb_server_port" ]]; then
  choose_adb_server_port
elif ! is_integer "$adb_server_port"; then
  echo "Invalid ANDROID_ADB_SERVER_PORT: $adb_server_port" >&2
  exit 1
fi
adb_cmd=("$adb" -P "$adb_server_port")
choose_redroid_port "$redroid_port"

echo "Starting local Redroid ${image_tag} on 127.0.0.1:${redroid_port}..." >&2
export ADB_LOCAL_TRANSPORT_MAX_PORT=0
"${adb_cmd[@]}" start-server

if ! "$redroid_runner" start \
  --state "$redroid_state" \
  --log "$redroid_log" \
  --state-dir "$state_dir" \
  --image-tar "$redroid_image" \
  --image-tag "$image_tag" \
  --host-port "$redroid_port"; then
  echo "Failed to start the local Redroid instance." >&2
  print_redroid_log
  print_redroid_prerequisites
  exit 1
fi

device_id="127.0.0.1:${redroid_port}"
adb_cmd+=(-s "$device_id")

device_connected=false
for attempt in $(seq 1 180); do
  if ! "$redroid_runner" status --state "$redroid_state" >/dev/null; then
    echo "Redroid instance exited before adb connected." >&2
    print_redroid_log
    print_redroid_prerequisites
    exit 1
  fi
  "${adb_cmd[@]}" connect "$device_id" >/dev/null 2>&1 || true
  if [[ "$("${adb_cmd[@]}" get-state 2>/dev/null || true)" == "device" ]]; then
    device_connected=true
    break
  fi
  if ((attempt % 10 == 0)); then
    echo "Waiting for Redroid adb connection (${attempt}/180)..." >&2
  fi
  sleep 1
done
if [[ "$device_connected" != true ]]; then
  echo "Redroid did not connect to adb." >&2
  print_redroid_log
  print_redroid_prerequisites
  exit 1
fi

boot_completed=false
for attempt in $(seq 1 180); do
  if [[ "$("${adb_cmd[@]}" shell getprop sys.boot_completed 2>/dev/null | tr -d '\r')" == "1" ]]; then
    boot_completed=true
    break
  fi
  if ((attempt % 10 == 0)); then
    echo "Waiting for Redroid to finish booting (${attempt}/180)..." >&2
    if ! "$redroid_runner" status --state "$redroid_state" >/dev/null; then
      echo "Redroid instance exited while booting." >&2
      print_redroid_log
      print_redroid_prerequisites
      exit 1
    fi
  fi
  sleep 1
done
if [[ "$boot_completed" != true ]]; then
  echo "Redroid did not finish booting." >&2
  print_redroid_log
  print_redroid_prerequisites
  exit 1
fi

package_manager_ready=false
for _ in $(seq 1 60); do
  if "${adb_cmd[@]}" shell pm list packages >/dev/null 2>&1; then
    package_manager_ready=true
    break
  fi
  sleep 1
done
if [[ "$package_manager_ready" != true ]]; then
  echo "Redroid PackageManager did not become ready." >&2
  print_redroid_log
  exit 1
fi

have_test_host_apk=false
if [[ -n "$test_host_apk" && -f "$test_host_apk" ]]; then
  have_test_host_apk=true
  test_host_app_id="$("$aapt2" dump packagename "$test_host_apk")"
fi
instrumentation_app_id="$("$aapt2" dump packagename "$instrumentation_apk")"

if [[ "$have_test_host_apk" == true ]]; then
  cleanup_package "$test_host_app_id"
fi
cleanup_package "$instrumentation_app_id"

install_success=false
max_install_retries=5
set +e
for retry_count in $(seq 1 "$max_install_retries"); do
  if [[ "$have_test_host_apk" == true ]]; then
    "${adb_cmd[@]}" install -r -t -g "$test_host_apk"
    test_host_install_status=$?
    if [[ "$test_host_install_status" -eq 0 ]]; then
      "${adb_cmd[@]}" install -r -t -g "$instrumentation_apk"
      instrumentation_install_status=$?
    else
      instrumentation_install_status=1
    fi
  else
    "${adb_cmd[@]}" install -r -t -g "$instrumentation_apk"
    instrumentation_install_status=$?
    test_host_install_status=0
  fi

  if [[ "$test_host_install_status" -eq 0 && "$instrumentation_install_status" -eq 0 ]]; then
    install_success=true
    break
  fi

  echo "Install failed. Retrying in 5s... ($((max_install_retries - retry_count)) attempts left)" >&2
  if [[ "$have_test_host_apk" == true ]]; then
    cleanup_package "$test_host_app_id"
  fi
  cleanup_package "$instrumentation_app_id"
  sleep 5
done
set -e

if [[ "$install_success" != true ]]; then
  echo "Installation failed after ${max_install_retries} attempts." >&2
  print_redroid_log
  exit 1
fi

if [[ "$have_test_host_apk" == true ]]; then
  "${adb_cmd[@]}" shell pm path "$test_host_app_id"
fi
"${adb_cmd[@]}" shell pm path "$instrumentation_app_id"

instrument_args=()
coverage_app_id="${test_host_app_id:-$instrumentation_app_id}"
coverage_device_file="/data/data/${coverage_app_id}/coverage.ec"
if [[ "$coverage" == true ]]; then
  instrument_args=(-e coverage true -e coverageFile "$coverage_device_file")
fi
if [[ -n "${TEST_TOTAL_SHARDS:-}" && -n "${TEST_SHARD_INDEX:-}" ]]; then
  instrument_args+=(-e gtestTotalShards "$TEST_TOTAL_SHARDS" -e gtestShardIndex "$TEST_SHARD_INDEX")
fi
if [[ -n "${TEST_SHARD_STATUS_FILE:-}" ]]; then
  instrument_args+=(-e gtestShardStatus true)
fi

"${adb_cmd[@]}" logcat -c
set +e
output="$("${adb_cmd[@]}" shell am instrument -r -w ${instrument_args[@]+"${instrument_args[@]}"} "${instrumentation_app_id}/${instrumentation_runner}" 2>&1)"
instrumentation_status=$?
set -e
log_output="$("${adb_cmd[@]}" logcat -d)"
if [[ -n "${TEST_SHARD_STATUS_FILE:-}" ]] && grep -q '^INSTRUMENTATION_STATUS: gtestShardStatus=supported' <<<"$output"; then
  touch "$TEST_SHARD_STATUS_FILE"
fi

if [[ "$coverage" == true ]]; then
  coverage_output="${TEST_UNDECLARED_OUTPUTS_DIR:-$test_tmpdir}/coverage.ec"
  if "${adb_cmd[@]}" exec-out run-as "$coverage_app_id" cat "$coverage_device_file" >"$coverage_output" \
    && [[ -s "$coverage_output" ]]; then
    echo "Coverage data copied to ${coverage_output} ($(wc -c <"$coverage_output") bytes)."
  else
    echo "Warning: no coverage data at ${coverage_device_file}." >&2
    rm -f "$coverage_output"
  fi
fi

if [[ "$instrumentation_status" -ne 0 ]]; then
  echo "$output"
  echo "$log_output"
  exit "$instrumentation_status"
fi
# adb can exit successfully even when the runner crashes. Require a completed
# test (status 0) and Activity.RESULT_OK (-1), and reject explicit failures.
if ! awk '
  /FAILURES|INSTRUMENTATION_FAILED|INSTRUMENTATION_ABORTED|shortMsg=/ { failed = 1 }
  /^INSTRUMENTATION_STATUS_CODE:/ {
    if ($0 ~ /^INSTRUMENTATION_STATUS_CODE: 0[[:space:]]*$/) {
      test_completed = 1
    } else if ($0 !~ /^INSTRUMENTATION_STATUS_CODE: (1|2|-3|-4)[[:space:]]*$/) {
      failed = 1
    }
  }
  /^INSTRUMENTATION_CODE:/ {
    result_count++
    if ($0 !~ /^INSTRUMENTATION_CODE: -1[[:space:]]*$/) {
      failed = 1
    }
  }
  END { exit (failed || !test_completed || result_count != 1) }
' <<<"$output"; then
  echo "Instrumentation failed or did not report a completed test." >&2
  echo "$output"
  echo "$log_output"
  exit 1
fi
if echo "$log_output" | grep "Fatal signal" | grep -v -q "Fatal signal 31"; then
  echo "$log_output"
  exit 1
fi
