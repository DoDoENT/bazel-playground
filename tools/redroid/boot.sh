#!/usr/bin/env bash
# Only the namespace setup needs host privileges. The guest runs as mapped
# UIDs and the SDK tools and instrumentation run as the Bazel user.
set -euo pipefail

fail() {
    echo "ReDroid: $*" >&2
    exit 1
}

start_android() {
    [[ $$ == 1 ]] || fail "Android needs its own PID namespace"
    ip link set lo up
    # The mapped UID cannot walk back through the runner's home directory.
    # Mount from the inherited working directory using a relative source.
    mount --no-canonicalize --rbind root /mnt
    cd /mnt
    tar -xzf - --numeric-owner --same-permissions --xattrs --xattrs-include=security.capability <&3

    # Enter Android's second stage directly. Its first stage normally makes
    # these mounts. Property files need xattrs owned by the guest user namespace.
    mkdir -p dev/{__properties__,pts,socket,dm-user,vm} sys/fs/{cgroup,fuse/connections}
    mount -t tmpfs -o mode=0711,size=32M tmpfs dev/__properties__
    mount -t proc -o hidepid=2,gid=3009,nosuid,nodev,noexec proc proc
    mount -t devpts -o newinstance,ptmxmode=0666 devpts dev/pts
    mount -t tmpfs -o mode=0755,gid=1000,nosuid,nodev,noexec tmpfs mnt
    mkdir -p mnt/{vendor,product}

    # Give init writable, private substitutes for the global kernel settings.
    touch dev/kptr_restrict dev/vm/mmap_rnd{,_compat}_bits
    mount --bind dev/kptr_restrict proc/sys/kernel/kptr_restrict
    mount --bind dev/vm proc/sys/vm
    cpu=sys/devices/system/cpu
    mkdir -p "$cpu"/cpu{0,1}
    for list in online possible present; do echo 0-1 >"$cpu/$list"; done
    awk '/^processor[[:space:]]*:/ && ++n > 2 {exit} {print}' proc/cpuinfo >dev/cpuinfo
    mount --bind dev/cpuinfo proc/cpuinfo

    # Android allocates all three devices in its own binderfs. It cannot
    # request global stats, use host hotplug events or raise host rlimits.
    sed -i -e '/mount binder binder /s/ stats=global//' \
        -e '/^    start ueventd$/d' -e '/^service ueventd /a\    disabled' system/etc/init/hw/init.rc
    sed -i '/^    rlimit memlock /d' system/etc/init/bpfloader.rc
    sed -i '/^    rlimit rtprio /d' system/etc/init/cameraserver.rc
    sed -i '/name="android\.hardware\.bluetooth"/d' vendor/etc/permissions/handheld_core_hardware.xml
    mv .clock.so system/lib64/libguestclock.so
    sed -i '/^service zygote /a\    setenv LD_PRELOAD /system/lib64/libguestclock.so' system/etc/init/hw/init.zygote64.rc

    touch .ready
    umask 000
    exec ./.enter /system/bin/init second_stage qemu=1 androidboot.hardware=redroid \
        androidboot.use_memfd=1 androidboot.redroid_gpu_mode=guest </dev/null
}

if [[ "$1" == --init ]]; then
    start_android
fi

outputs="${TEST_UNDECLARED_OUTPUTS_DIR:-${TEST_TMPDIR:?}}"
log="$outputs/redroid.log"
init_log="$outputs/redroid-init.log"

if [[ "$1" == --test ]]; then
    # Only loopback exists here. Every shard can use the same ports without
    # a shared ADB server, port reservations or forwarding into the host.
    adb="$2"
    script="$3"
    shift 3
    export HOME="$TEST_TMPDIR" TMPDIR="$TEST_TMPDIR"
    export ANDROID_ADB_SERVER_PORT=5037 ADB_LOCAL_TRANSPORT_MAX_PORT=0
    serial=127.0.0.1:5555
    device=("$adb" -s "$serial")
    "$adb" start-server
    while true; do
        if booted="$(timeout 5 "${device[@]}" shell getprop sys.boot_completed 2>>"$log" | tr -d '\r')"; then
            [[ "$booted" == 1 ]] && break
        else
            timeout 5 "$adb" connect "$serial" >>"$log" 2>&1 || true
        fi
        if (( SECONDS >= 150 )) || grep -q InitFatalReboot "$init_log"; then
            grep -m 1 -B 14 -A 3 InitFatalReboot "$init_log" >&2 || tail -n 25 "$init_log" >&2
            tail -n 10 "$log" >&2
            timeout 5 "${device[@]}" shell ps -A >"$outputs/redroid-processes.txt" || true
            timeout 5 "${device[@]}" logcat -b all -d -t 1000 >"$outputs/redroid-logcat.log" || true
            fail "Android did not boot; see the test outputs"
        fi
        sleep 1
    done
    for property in ro.hardware ro.product.cpu.abi ro.build.version.sdk; do
        timeout 5 "${device[@]}" shell getprop "$property"
    done | tr -d '\r' >"$outputs/redroid-device.txt"
    [[ "$(<"$outputs/redroid-device.txt")" == $'redroid\nx86_64\n31' ]] || fail "unexpected guest: $(<"$outputs/redroid-device.txt")"
    echo "ReDroid x86_64 API 31 booted in ${SECONDS}s"
    "${device[@]}" shell ls -l /dev/binderfs/{binder,hwbinder,vndbinder}
    exec bash "$script" --device_id="$serial" "$@"
fi

if [[ "$1" != --isolated ]]; then
    [[ "$(uname -sm)" == "Linux x86_64" ]] || fail "requires a Linux x86_64 host"
    grep -qw binder /proc/filesystems || fail "load binder_linux on the host first"
    for node in /dev/fuse /dev/dma_heap/system; do
        [[ -c "$node" ]] || fail "missing $node on the host"
    done
    for arg in "${@:6}"; do
        case "$arg" in
            --device_id=*|--emulator_port=*) fail "cannot override the private guest: $arg" ;;
        esac
    done
    touch "$log" "$init_log"
    # PID 1 exiting tears down Android and adb, including on test cancellation.
    exec sudo -n --preserve-env=TEST_TMPDIR,TEST_UNDECLARED_OUTPUTS_DIR,TEST_TOTAL_SHARDS,TEST_SHARD_INDEX,TEST_SHARD_STATUS_FILE,RUNFILES_DIR \
        unshare --mount --propagation private --pid --fork --kill-child --mount-proc \
        bash "$0" --isolated "$@"
fi

[[ $$ == 1 && $EUID == 0 ]] || fail "expected an isolated launcher"
layer="$2"
enter="$3"
clock="$4"
shift 4
scratch="$TEST_TMPDIR/redroid"
mkdir "$scratch"
mount -t tmpfs -o size=4G,mode=0700,uid=100000,gid=100000 tmpfs "$scratch"

# Ubuntu's newuidmap/newgidmap require an allocation even for root. Keep
# the delegation local to this mount namespace, including on developer hosts.
echo root:100000:1000000 >"$scratch/ids"
mount --bind "$scratch/ids" /etc/subuid
mount --bind "$scratch/ids" /etc/subgid
root="$scratch/root"
mkdir -p "$root/dev/dma_heap"
install -m 755 "$enter" "$root/.enter"
install -m 644 "$clock" "$root/.clock.so"
# Copy, don't bind: Android changes ownership and mode on device nodes.
cp -a /dev/{full,fuse,null,random,tty,urandom,zero} "$root/dev/"
cp -a /dev/dma_heap/system "$root/dev/dma_heap/"
ln -s pts/ptmx "$root/dev/ptmx"
mkfifo "$root/dev/kmsg"
chown -R 100000:100000 "$root"
(head -c 524288 >"$init_log"; cat >/dev/null) <>"$root/dev/kmsg" &

(
    cd "$scratch"
    # system_server raises thread priorities after dropping privileges.
    ulimit -e 40
    exec env -i PATH="$PATH" unshare --user --map-users=0:100000:1000000 --map-groups=0:100000:1000000 \
        --setuid=0 --setgid=0 --mount --pid --fork --kill-child --mount-proc --net --ipc --uts --cgroup \
        bash -s -- --init
) <"$0" 3<"$layer" >"$log" 2>&1 &
android=$!
until [[ -f "$root/.ready" ]]; do
    if ! kill -0 "$android" 2>/dev/null || (( SECONDS >= 90 )); then
        tail -n 30 "$log" >&2
        fail "guest setup failed"
    fi
    sleep 1
done
# Keep PID 1 waiting: setpriv clears the parent-death signal set by unshare.
nsenter --net="/proc/$android/ns/net" setpriv --reuid="$SUDO_UID" --regid="$SUDO_GID" \
    --clear-groups bash "$0" --test "$@"
