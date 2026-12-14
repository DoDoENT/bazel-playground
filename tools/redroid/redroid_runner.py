#!/usr/bin/env python3
"""Run Redroid directly on a Linux host without Docker or Podman.

The runner uses a user namespace (for unprivileged users), a private mount
namespace, a private network namespace, and an overlayfs root assembled from the
Bazel-provided Redroid image. Android's ``/init`` is started as PID 1 of a child
PID namespace.

Only two host facilities are required:

* a kernel with binder support (binderfs preferred, /dev/binder as fallback);
* util-linux ``unshare`` with ``--map-auto`` for unprivileged users, plus the
  usual ``/etc/subuid`` and ``/etc/subgid`` ranges (or run the test as root).

No container runtime, daemon, image loading, or network helper is used. ADB is
forwarded through an abstract Unix socket from the container's private network
namespace to a loopback port on the host.
"""

import argparse
import contextlib
import ctypes
import fcntl
import hashlib
import json
import os
import random
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tarfile
import threading
import time
import traceback

REDROID_INIT_ARGS = [
    "qemu=1",
    "androidboot.hardware=redroid",
    "androidboot.use_memfd=1",
    "androidboot.redroid_gpu_mode=guest",
]

DEVICE_NODES = ["null", "zero", "full", "random", "urandom", "tty"]
OPTIONAL_DEVICE_NODES = ["ashmem", "ion", "fuse"]
BINDER_DEVICES = ["binder", "hwbinder", "vndbinder"]
GUEST_ADB_PORT = 5555

MS_RDONLY = 1
MS_NOSUID = 2
MS_NODEV = 4
MS_NOEXEC = 8
MS_REMOUNT = 32
MS_BIND = 4096
MS_REC = 16384

SIOCGIFFLAGS = 0x8913
SIOCSIFFLAGS = 0x8914
IFF_UP = 0x1
IFF_RUNNING = 0x40

CLONE_NEWPID = 0x20000000
PR_SET_PDEATHSIG = 1

READY_DEADLINE_SECONDS = 180
CACHE_ROOT = os.environ.get("REDROID_ROOTFS_CACHE_DIR", "/tmp")

_libc = ctypes.CDLL(None, use_errno=True)
_libc.mount.argtypes = [
    ctypes.c_char_p,
    ctypes.c_char_p,
    ctypes.c_char_p,
    ctypes.c_ulong,
    ctypes.c_char_p,
]
_libc.mount.restype = ctypes.c_int
_libc.umount2.argtypes = [ctypes.c_char_p, ctypes.c_int]
_libc.umount2.restype = ctypes.c_int
_libc.unshare.argtypes = [ctypes.c_int]
_libc.unshare.restype = ctypes.c_int
_libc.prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
_libc.prctl.restype = ctypes.c_int


def _fail(message):
    print(message, file=sys.stderr)
    sys.exit(1)


def _mount(source, target, fstype=None, flags=0, data=None):
    result = _libc.mount(
        source.encode() if source is not None else None,
        target.encode(),
        fstype.encode() if fstype is not None else None,
        flags,
        data.encode() if data is not None else None,
    )
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), "{} -> {}".format(source, target))


def _ensure_dir(path):
    os.makedirs(path, exist_ok=True)
    return path


def _ensure_file(path):
    if not os.path.exists(path):
        with open(path, "a", encoding="utf-8"):
            pass
    return path


def _bind_file(source, target):
    _ensure_file(target)
    _mount(source, target, flags=MS_BIND)


def _bind_dir(source, target):
    _ensure_dir(target)
    _mount(source, target, flags=MS_BIND | MS_REC)


def _safe_remove(path):
    try:
        if os.path.islink(path) or os.path.isfile(path):
            os.unlink(path)
        elif os.path.isdir(path):
            shutil.rmtree(path)
    except FileNotFoundError:
        pass


def _write_json_atomic(path, value):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as output:
        json.dump(value, output, indent=2, sort_keys=True)
    os.replace(temporary, path)


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as source:
            return json.load(source)
    except (FileNotFoundError, json.JSONDecodeError):
        return None


@contextlib.contextmanager
def _file_lock(path):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _remove_path(path):
    _safe_remove(path)


def _extract_layer(layer_file, destination):
    with tarfile.open(fileobj=layer_file, mode="r|*") as layer:
        for member in layer:
            name = member.name
            if name.startswith("/"):
                continue
            parts = [part for part in name.split("/") if part not in ("", ".")]
            if not parts or ".." in parts:
                continue
            base = parts[-1]
            parent = os.path.join(destination, *parts[:-1])
            if base == ".wh..wh..opq":
                if os.path.isdir(parent):
                    for entry in os.listdir(parent):
                        _remove_path(os.path.join(parent, entry))
                continue
            if base.startswith(".wh."):
                _remove_path(os.path.join(parent, base[len(".wh."):]))
                continue
            layer.extract(member, destination, filter="fully_trusted", numeric_owner=True)


def _extract_redroid_image(image_tar, destination):
    with tarfile.open(image_tar) as outer:
        try:
            manifest = json.loads(outer.extractfile("manifest.json").read())
            layers = manifest[0].get("Layers", [])
        except (KeyError, IndexError, TypeError):
            manifest = json.loads(outer.extractfile("index.json").read())
            layers = []
            for descriptor in manifest.get("manifests", []):
                layer_manifest = json.loads(
                    outer.extractfile("blobs/" + descriptor["digest"].replace(":", "/")).read()
                )
                layers.extend(
                    "blobs/" + layer["digest"].replace(":", "/")
                    for layer in layer_manifest.get("layers", [])
                )
        if not layers:
            raise RuntimeError("No filesystem layers found in {}".format(image_tar))
        for layer_name in layers:
            _extract_layer(outer.extractfile(layer_name), destination)


def _ensure_rootfs(image_tar, image_tag):
    digest = hashlib.sha256(image_tag.encode("utf-8")).hexdigest()[:16]
    cache_dir = os.path.join(CACHE_ROOT, "bazel-redroid-rootfs-{}-{}".format(os.getuid(), digest))
    lock_path = cache_dir + ".lock"
    marker_path = os.path.join(cache_dir, ".complete")
    marker_value = "v2:" + image_tag
    with _file_lock(lock_path):
        if os.path.isfile(marker_path):
            try:
                with open(marker_path, encoding="utf-8") as marker:
                    if marker.read().strip() == marker_value:
                        return cache_dir
            except OSError:
                pass
        print("Extracting Redroid image into {}...".format(cache_dir), file=sys.stderr)
        _remove_tree(cache_dir)
        os.makedirs(cache_dir)
        try:
            if os.geteuid() == 0:
                _extract_redroid_image(image_tar, cache_dir)
            else:
                subprocess.run(
                    [
                        "unshare",
                        "--user",
                        "--map-auto",
                        "--map-root-user",
                        sys.executable,
                        os.path.abspath(__file__),
                        "_extract_rootfs",
                        "--image-tar",
                        image_tar,
                        "--destination",
                        cache_dir,
                    ],
                    check=True,
                    stdin=subprocess.DEVNULL,
                    stdout=2,
                    stderr=2,
                )
            with open(marker_path, "w", encoding="utf-8") as marker:
                marker.write(marker_value + "\n")
        except Exception:
            _remove_tree(cache_dir)
            raise
    return cache_dir


def _pump(left, right):
    sockets = [left, right]
    try:
        while True:
            readable, _, _ = select.select(sockets, [], [], 30)
            if not readable:
                continue
            for source in readable:
                data = source.recv(65536)
                if not data:
                    return
                destination = right if source is left else left
                destination.sendall(data)
    except OSError:
        return
    finally:
        for sock in sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()


def _serve_abstract(abstract_name, ready_fd):
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind("\0" + abstract_name)
    listener.listen(32)
    os.write(ready_fd, b"1")
    os.close(ready_fd)

    while True:
        client, _ = listener.accept()

        def handle(connection):
            try:
                upstream = socket.create_connection(("127.0.0.1", GUEST_ADB_PORT), timeout=5)
            except OSError:
                connection.close()
                return
            threading.Thread(target=_pump, args=(connection, upstream), daemon=True).start()

        threading.Thread(target=handle, args=(client,), daemon=True).start()


def _set_loopback_up():
    control = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        request = struct.pack("16sH", b"lo", 0)
        response = fcntl.ioctl(control.fileno(), SIOCGIFFLAGS, request)
        flags = struct.unpack("16sH", response)[1]
        request = struct.pack("16sH", b"lo", flags | IFF_UP | IFF_RUNNING)
        fcntl.ioctl(control.fileno(), SIOCSIFFLAGS, request)
    finally:
        control.close()


def _fake_cgroup(dev, name, files, subdirs):
    base = _ensure_dir(os.path.join(dev, name))
    for filename, value in files.items():
        with open(os.path.join(base, filename), "w", encoding="utf-8") as output:
            output.write(value)
    for subdir, subfiles in subdirs.items():
        path = _ensure_dir(os.path.join(base, subdir))
        for filename, value in subfiles.items():
            with open(os.path.join(path, filename), "w", encoding="utf-8") as output:
                output.write(value)


def _setup_fake_cgroups(dev):
    # Android 8.1 expects cgroup v1. Hosts using the unified hierarchy cannot
    # provide it inside an unprivileged user namespace. A writable file tree is
    # enough for init and libprocessgroup to assign processes; the actual
    # scheduling policy is not needed by instrumentation tests.
    task_files = {"tasks": ""}
    cpuset_files = {"cpuset.cpus": "0-3\n", "cpuset.mems": "0\n", "tasks": ""}
    cpuset_subdirs = {}
    for name in ("foreground", "background", "system-background", "top-app", "camera-daemon"):
        cpuset_subdirs[name] = dict(cpuset_files)
    cpuset_subdirs["foreground/boost"] = dict(cpuset_files)
    _fake_cgroup(dev, "cpuset", cpuset_files, cpuset_subdirs)

    stune_subdirs = {}
    for name in ("background", "foreground", "rt", "top-app"):
        stune_subdirs[name] = dict(task_files)
    _fake_cgroup(dev, "stune", task_files, stune_subdirs)

    for name in ("blkio", "memory", "freezer"):
        _fake_cgroup(dev, name, task_files, {})


def _setup_devices(root, state_dir):
    dev = _ensure_dir(os.path.join(root, "dev"))
    _mount("tmpfs", dev, "tmpfs", MS_NOSUID, "mode=755")
    _setup_fake_cgroups(dev)

    for node in DEVICE_NODES:
        source = "/dev/" + node
        if os.path.exists(source):
            _bind_file(source, os.path.join(dev, node))

    for node in OPTIONAL_DEVICE_NODES:
        source = "/dev/" + node
        if os.path.exists(source):
            _bind_file(source, os.path.join(dev, node))

    # Android init logs to /dev/kmsg. Keep that as a normal file inside the
    # test's state directory so the log survives the namespace.
    init_log = _ensure_file(os.path.join(state_dir, "android-init.log"))
    _bind_file(init_log, os.path.join(dev, "kmsg"))
    _bind_file(init_log, os.path.join(dev, "kmsg_debug"))
    _bind_file(init_log, os.path.join(dev, "console"))

    for node in ("dma_heap", "dri"):
        source = "/dev/" + node
        if os.path.isdir(source):
            _bind_dir(source, os.path.join(dev, node))

    pts = _ensure_dir(os.path.join(dev, "pts"))
    _mount("devpts", pts, "devpts", 0, "newinstance,ptmxmode=0666,mode=0620")
    ptmx = os.path.join(dev, "ptmx")
    _safe_remove(ptmx)
    os.symlink("pts/ptmx", ptmx)

    shm = _ensure_dir(os.path.join(dev, "shm"))
    _mount("tmpfs", shm, "tmpfs", MS_NOSUID | MS_NODEV, "mode=1777")

    mqueue = _ensure_dir(os.path.join(dev, "mqueue"))
    try:
        _mount("mqueue", mqueue, "mqueue", MS_NOSUID | MS_NODEV | MS_NOEXEC, None)
    except OSError:
        pass

    binderfs = _ensure_dir(os.path.join(dev, "binderfs"))
    binderfs_mounted = False
    try:
        _mount("binder", binderfs, "binder", 0, None)
        binderfs_mounted = True
    except OSError as error:
        print(
            "binderfs could not be mounted ({}); falling back to host /dev/binder nodes.".format(error),
            file=sys.stderr,
        )

    for device in BINDER_DEVICES:
        source = os.path.join(binderfs, device) if binderfs_mounted else ""
        target = os.path.join(dev, device)
        if binderfs_mounted and os.path.exists(source):
            os.symlink("binderfs/" + device, target)
        elif os.path.exists("/dev/" + device):
            _bind_file("/dev/" + device, target)
        else:
            print(
                "Warning: no {} device is available. Redroid usually needs all of "
                "binder, hwbinder, and vndbinder.".format(device),
                file=sys.stderr,
            )


def _patch_rc_files(root):
    # Unprivileged user namespaces cannot lower nice values or set block I/O
    # priorities. Android init treats these as best-effort options, but the
    # services themselves can abort when the attributes are missing. Remove
    # only those two tuning directives; everything else stays as shipped.
    directories = [
        root,
        os.path.join(root, "system", "etc", "init"),
        os.path.join(root, "vendor", "etc", "init"),
        os.path.join(root, "system_ext", "etc", "init"),
    ]
    for directory in directories:
        if not os.path.isdir(directory):
            continue
        for name in os.listdir(directory):
            path = os.path.join(directory, name)
            if not os.path.isfile(path) or not (name.endswith(".rc") or name.startswith("init.")):
                continue
            try:
                with open(path, encoding="utf-8") as source:
                    lines = source.readlines()
            except (OSError, UnicodeDecodeError):
                continue
            patched = [
                line
                for line in lines
                if not line.lstrip().startswith(("priority ", "ioprio ", "start console"))
            ]
            if patched != lines:
                with open(path, "w", encoding="utf-8") as target:
                    target.writelines(patched)


def _install_zygote_wrappers(root):
    local_tmp = _ensure_dir(os.path.join(root, "data", "local", "tmp"))
    debug = os.environ.get("REDROID_DEBUG_ZYGOTE") == "1"
    wrappers = {
        "zygote": "/system/bin/app_process64 -Xzygote /system/bin --zygote --start-system-server --socket-name=zygote",
        "zygote64": "/system/bin/app_process64 -Xzygote /system/bin --zygote --start-system-server --socket-name=zygote",
        "zygote32": "/system/bin/app_process32 -Xzygote /system/bin --zygote --socket-name=zygote_secondary --enable-lazy-preload",
    }
    for name, command in wrappers.items():
        redirection = " >/data/local/tmp/{}.log 2>&1".format(name) if debug else ""
        inner = os.path.join(local_tmp, name + "-inner.sh")
        with open(inner, "w", encoding="utf-8") as script:
            script.write("#!/system/bin/sh\ntrap '' HUP\nset -m\n")
            script.write("{} {} &\n".format(command, redirection))
            script.write("child=$!\nwait \"$child\"\nexit $?\n")
        os.chmod(inner, 0o755)
        path = os.path.join(local_tmp, name + "-wrapper.sh")
        with open(path, "w", encoding="utf-8") as wrapper:
            wrapper.write("#!/system/bin/sh\ntrap '' HUP\n")
            wrapper.write("exec /system/bin/setsid /data/local/tmp/{}-inner.sh\n".format(name))
        os.chmod(path, 0o755)
    for rc_name in ("init.zygote64_32.rc", "init.zygote32_64.rc", "init.zygote32.rc"):
        path = os.path.join(root, rc_name)
        if not os.path.isfile(path):
            continue
        with open(path, encoding="utf-8") as source:
            content = source.read()
        content = content.replace(
            "service zygote /system/bin/app_process64",
            "service zygote /data/local/tmp/zygote-wrapper.sh",
        ).replace(
            "service zygote /system/bin/app_process32",
            "service zygote /data/local/tmp/zygote32-wrapper.sh",
        ).replace(
            "service zygote_secondary /system/bin/app_process64",
            "service zygote_secondary /data/local/tmp/zygote64-wrapper.sh",
        ).replace(
            "service zygote_secondary /system/bin/app_process32",
            "service zygote_secondary /data/local/tmp/zygote32-wrapper.sh",
        )
        with open(path, "w", encoding="utf-8") as target:
            target.write(content)


def _setup_root(rootfs, state_dir):
    root = _ensure_dir(os.path.join(state_dir, "merged"))
    upper = _ensure_dir(os.path.join(state_dir, "upper"))
    work = _ensure_dir(os.path.join(state_dir, "work"))
    _mount(
        "overlay",
        root,
        "overlay",
        0,
        "lowerdir={},upperdir={},workdir={},userxattr".format(rootfs, upper, work),
    )

    data = os.path.join(root, "data")
    if os.path.isdir(data):
        try:
            os.chown(data, 1000, 1000)
            os.chmod(data, 0o771)
        except OSError:
            pass

    _patch_rc_files(root)
    _install_zygote_wrappers(root)

    _setup_devices(root, state_dir)

    sys_dir = _ensure_dir(os.path.join(root, "sys"))
    _bind_dir("/sys", sys_dir)

    _ensure_dir(os.path.join(root, "proc"))

    # Android init treats several writes to global, non-namespaced sysctls as
    # fatal. Give the child mount namespace private writable stand-ins before
    # executing init.
    fake_sysctl_dir = _ensure_dir(os.path.join(state_dir, "fake-sysctl"))
    fake_sysctls = {}
    for name, value in {
        "kptr_restrict": "2\n",
        "mmap_rnd_bits": "28\n",
        "mmap_rnd_compat_bits": "16\n",
        "sysrq": "1\n",
        "oom_score_adj": "0\n",
    }.items():
        path = os.path.join(fake_sysctl_dir, name)
        with open(path, "w", encoding="utf-8") as fake:
            fake.write(value)
        fake_sysctls[name] = path
    return root, fake_sysctls


def _sysctl_targets(root):
    return {
        "kptr_restrict": os.path.join(root, "proc", "sys", "kernel", "kptr_restrict"),
        "mmap_rnd_bits": os.path.join(root, "proc", "sys", "vm", "mmap_rnd_bits"),
        "mmap_rnd_compat_bits": os.path.join(root, "proc", "sys", "vm", "mmap_rnd_compat_bits"),
        "sysrq": os.path.join(root, "proc", "sys", "kernel", "sysrq"),
        "oom_score_adj": os.path.join(root, "proc", "1", "oom_score_adj"),
    }


def _sysctl_fixer(root, fake_sysctls):
    _libc.prctl(PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        for name, target in _sysctl_targets(root).items():
            if os.path.exists(target):
                try:
                    _mount(fake_sysctls[name], target, flags=MS_BIND)
                except OSError:
                    pass
        time.sleep(0.005)


def _namespace_main(args):
    forwarder_pid = None
    fixer_pid = None
    try:
        root, fake_sysctls = _setup_root(args.rootfs, args.state_dir)
        _set_loopback_up()

        # The forwarder must be a separate process: creating a thread after
        # unshare(CLONE_NEWPID) is rejected by the kernel, and forking a process
        # that already has threads is not safe.
        ready_read, ready_write = os.pipe()
        forwarder_pid = os.fork()
        if forwarder_pid == 0:
            try:
                _libc.prctl(PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0)
                os.close(ready_read)
                _serve_abstract(args.abstract_socket, ready_write)
            except Exception:
                traceback.print_exc()
            os._exit(1)

        os.close(ready_write)
        ready = os.read(ready_read, 1)
        os.close(ready_read)
        if ready != b"1":
            raise RuntimeError("ADB forwarder did not become ready")

        # Android init remounts /proc during first stage, which would hide the
        # fake sysctl files. Keep putting them back in the shared mount
        # namespace while init gets through its early actions.
        fixer_pid = os.fork()
        if fixer_pid == 0:
            try:
                _sysctl_fixer(root, fake_sysctls)
            except Exception:
                traceback.print_exc()
            os._exit(1)

        if _libc.unshare(CLONE_NEWPID) != 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), "unshare(CLONE_NEWPID)")

        child_pid = os.fork()
        if child_pid == 0:
            try:
                _libc.prctl(PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0)
                os.dup2(2, 1)
                _mount(
                    "proc",
                    os.path.join(root, "proc"),
                    "proc",
                    MS_NOSUID | MS_NODEV | MS_NOEXEC,
                    None,
                )
                # These sysctls are global, not namespaced. Android init treats
                # failure to read or write them as fatal, so provide private
                # writable stand-ins in this mount namespace.
                for name, target in {
                    "kptr_restrict": os.path.join(root, "proc", "sys", "kernel", "kptr_restrict"),
                    "mmap_rnd_bits": os.path.join(root, "proc", "sys", "vm", "mmap_rnd_bits"),
                    "mmap_rnd_compat_bits": os.path.join(root, "proc", "sys", "vm", "mmap_rnd_compat_bits"),
                    "sysrq": os.path.join(root, "proc", "sys", "kernel", "sysrq"),
                    "oom_score_adj": os.path.join(root, "proc", "1", "oom_score_adj"),
                }.items():
                    if os.path.exists(target):
                        try:
                            _mount(fake_sysctls[name], target, flags=MS_BIND)
                        except OSError:
                            pass
                os.chroot(root)
                os.chdir("/")
                os.execv("/init", ["/init"] + REDROID_INIT_ARGS)
            except Exception:
                traceback.print_exc()
            os._exit(1)

        print("ready", flush=True)
        os.dup2(2, 1)
        _, status = os.waitpid(child_pid, 0)
        if os.WIFEXITED(status):
            return os.WEXITSTATUS(status)
        if os.WIFSIGNALED(status):
            return 128 + os.WTERMSIG(status)
        return 1
    except Exception:
        traceback.print_exc()
        return 1
    finally:
        for helper_pid in (forwarder_pid, fixer_pid):
            if helper_pid:
                try:
                    os.kill(helper_pid, signal.SIGTERM)
                except OSError:
                    pass
                try:
                    os.waitpid(helper_pid, 0)
                except OSError:
                    pass


def _listener_on(port):
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", port))
    listener.listen(32)
    listener.settimeout(0.25)
    return listener


def _host_proxy(listener, abstract_name, stop_event):
    def forward(client):
        try:
            upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            upstream.settimeout(5)
            upstream.connect("\0" + abstract_name)
        except OSError:
            client.close()
            return
        _pump(client, upstream)

    while not stop_event.is_set():
        try:
            client, _ = listener.accept()
        except socket.timeout:
            continue
        except OSError:
            return
        threading.Thread(target=forward, args=(client,), daemon=True).start()


def _read_ready_line(stream, deadline):
    while time.monotonic() < deadline:
        ready, _, _ = select.select([stream], [], [], 1)
        if not ready:
            continue
        line = stream.readline()
        if not line:
            return None
        if line.strip() == b"ready":
            return True
    return False


def _supervisor_main(args):
    stop_event = threading.Event()
    child = None
    listener = None
    try:
        rootfs = _ensure_rootfs(args.image_tar, args.image_tag)
        listener = _listener_on(args.host_port)
        abstract_name = "bazel-redroid-{}-{}-{}".format(os.getuid(), os.getpid(), random.randrange(1 << 30))

        namespace_command = [
            "unshare",
            "--mount",
            "--propagation",
            "private",
            "--net",
            "--uts",
            "--ipc",
        ]
        if os.geteuid() != 0:
            namespace_command.extend(["--user", "--map-auto", "--map-root-user"])
        namespace_command.extend(
            [
                sys.executable,
                os.path.abspath(__file__),
                "_namespace",
                "--rootfs",
                rootfs,
                "--state-dir",
                args.state_dir,
                "--abstract-socket",
                abstract_name,
            ]
        )

        child = subprocess.Popen(
            namespace_command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=2,
        )
        deadline = time.monotonic() + READY_DEADLINE_SECONDS
        ready = _read_ready_line(child.stdout, deadline)
        if not ready:
            print("Redroid namespace did not become ready.", file=sys.stderr)
            return 1

        threading.Thread(
            target=_host_proxy,
            args=(listener, abstract_name, stop_event),
            daemon=True,
        ).start()

        _write_json_atomic(
            args.state,
            {
                "pid": os.getpid(),
                "ready": True,
                "host_port": args.host_port,
                "init_log": os.path.join(args.state_dir, "android-init.log"),
                "log": args.log,
                "state_dir": args.state_dir,
                "tag": args.image_tag,
            },
        )
        print("ready", flush=True)
        status = child.wait()
        return status
    except Exception:
        traceback.print_exc()
        return 1
    finally:
        stop_event.set()
        if listener is not None:
            try:
                listener.close()
            except OSError:
                pass
        if child is not None and child.poll() is None:
            try:
                os.killpg(child.pid, signal.SIGTERM)
            except OSError:
                pass


def _process_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _cmd_start(args):
    log = os.path.abspath(args.log)
    os.makedirs(os.path.dirname(log), exist_ok=True)
    state = os.path.abspath(args.state)
    args.state = state
    args.log = log
    args.state_dir = os.path.abspath(args.state_dir)
    args.image_tar = os.path.abspath(args.image_tar)
    _ensure_dir(args.state_dir)

    with open(log, "ab") as log_file:
        process = subprocess.Popen(
            [
                sys.executable,
                os.path.abspath(__file__),
                "_supervise",
                "--state",
                state,
                "--log",
                log,
                "--state-dir",
                args.state_dir,
                "--image-tar",
                args.image_tar,
                "--image-tag",
                args.image_tag,
                "--host-port",
                str(args.host_port),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=log_file,
            start_new_session=True,
        )

    _write_json_atomic(
        state,
        {
            "pid": process.pid,
            "ready": False,
            "host_port": args.host_port,
            "init_log": os.path.join(args.state_dir, "android-init.log"),
            "log": log,
            "state_dir": args.state_dir,
            "tag": args.image_tag,
        },
    )

    deadline = time.monotonic() + READY_DEADLINE_SECONDS
    while time.monotonic() < deadline:
        if not _process_alive(process.pid):
            print("Redroid launcher exited during startup.", file=sys.stderr)
            return 1
        current = _read_json(state) or {}
        if current.get("ready"):
            return 0
        time.sleep(0.1)

    print("Timed out waiting for the Redroid launcher to become ready.", file=sys.stderr)
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except OSError:
        pass
    return 1


def _cmd_status(args):
    state = _read_json(args.state)
    if not state:
        return 2
    if not _process_alive(state.get("pid", -1)):
        return 1
    return 0


def _tail_file(path, count):
    try:
        with open(path, "rb") as source:
            lines = source.readlines()
            for line in lines[-count:]:
                sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()
    except OSError as error:
        print("Could not read Redroid log {}: {}".format(path, error), file=sys.stderr)


def _cmd_logs(args):
    state = _read_json(args.state)
    if not state:
        return 0
    if state.get("log"):
        _tail_file(state["log"], args.tail)
    if state.get("init_log"):
        _tail_file(state["init_log"], args.tail)
    return 0


def _remove_tree(path):
    if not path:
        return
    if os.geteuid() == 0:
        shutil.rmtree(path, ignore_errors=True)
        return
    subprocess.run(
        [
            "unshare",
            "--user",
            "--map-auto",
            "--map-root-user",
            sys.executable,
            os.path.abspath(__file__),
            "_remove_tree",
            "--path",
            path,
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _cmd_remove_tree(args):
    shutil.rmtree(args.path, ignore_errors=True)
    return 0


def _cmd_extract_rootfs(args):
    _extract_redroid_image(args.image_tar, args.destination)
    return 0


def _cmd_stop(args):
    state = _read_json(args.state)
    if not state:
        return 0
    pid = state.get("pid")
    if pid and _process_alive(pid):
        try:
            os.killpg(pid, signal.SIGTERM)
        except OSError:
            pass
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and _process_alive(pid):
            time.sleep(0.1)
        if _process_alive(pid):
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                pass
    _remove_tree(state.get("state_dir"))
    try:
        os.remove(args.state)
    except FileNotFoundError:
        pass
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    start = subparsers.add_parser("start")
    start.add_argument("--state", required=True)
    start.add_argument("--log", required=True)
    start.add_argument("--state-dir", required=True)
    start.add_argument("--image-tar", required=True)
    start.add_argument("--image-tag", required=True)
    start.add_argument("--host-port", required=True, type=int)
    start.set_defaults(func=_cmd_start)

    status = subparsers.add_parser("status")
    status.add_argument("--state", required=True)
    status.set_defaults(func=_cmd_status)

    logs = subparsers.add_parser("logs")
    logs.add_argument("--state", required=True)
    logs.add_argument("--tail", type=int, default=200)
    logs.set_defaults(func=_cmd_logs)

    stop = subparsers.add_parser("stop")
    stop.add_argument("--state", required=True)
    stop.set_defaults(func=_cmd_stop)

    remove_tree = subparsers.add_parser("_remove_tree")
    remove_tree.add_argument("--path", required=True)
    remove_tree.set_defaults(func=_cmd_remove_tree)

    extract_rootfs = subparsers.add_parser("_extract_rootfs")
    extract_rootfs.add_argument("--image-tar", required=True)
    extract_rootfs.add_argument("--destination", required=True)
    extract_rootfs.set_defaults(func=_cmd_extract_rootfs)

    supervise = subparsers.add_parser("_supervise")
    supervise.add_argument("--state", required=True)
    supervise.add_argument("--log", required=True)
    supervise.add_argument("--state-dir", required=True)
    supervise.add_argument("--image-tar", required=True)
    supervise.add_argument("--image-tag", required=True)
    supervise.add_argument("--host-port", required=True, type=int)
    supervise.set_defaults(func=_supervisor_main)

    namespace = subparsers.add_parser("_namespace")
    namespace.add_argument("--rootfs", required=True)
    namespace.add_argument("--state-dir", required=True)
    namespace.add_argument("--abstract-socket", required=True)
    namespace.set_defaults(func=_namespace_main)

    args = parser.parse_args()
    sys.exit(args.func(args))


if __name__ == "__main__":
    main()
