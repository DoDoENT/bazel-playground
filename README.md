# My Bazel Playground

This repository contains macros that enable C++ build and unit testing on Mac, Linux, iOS, Android, and WebAssembly.

Examples are based on [bazel-examples](https://github.com/bazelbuild/examples) for C++ (Stage 3), but extended to also work on mobile devices.

## Query all targets:

```
bazel query //...
```

## Run all tests on host machine

```
bazel test //:host 
```

## Run all tests on attached iOS device

```
bazel test //:ios --test_arg=--destination=platform=ios_device,id=<device_id> --config=ios_device
```

## Run all tests on iOS simulator

```
bazel test //:ios --config=ios_simulator
```

## Run all tests on attached Android device

```
bazel test //:android --test_arg=--device_id=<device_id> --config=android
```

## Run all tests on Android emulator

```
bazel test //:android-emulator --config=android
```

## Run all tests on Redroid (Linux, no KVM required)

Redroid runs Android userspace in a local privileged container on the host
kernel, so it works on machines without KVM (including GitHub Actions x86_64
runners). The container image is pinned and downloaded by Bazel; the test starts
an ephemeral local instance with a temporary data directory and a random ADB
port.

```
bazel test //:android-redroid --config=android
```

Prerequisites:

- Linux with Android binder kernel support, e.g.
  `sudo modprobe binder_linux devices="binder,hwbinder,vndbinder"`.
  `ashmem` is optional because the test passes `androidboot.use_memfd=1`.
- A local Docker-compatible Unix socket (such as `/var/run/docker.sock`) or
  `docker`, `podman`, or `nerdctl` on `PATH`. Override detection with
  `REDROID_CONTAINER_RUNTIME` or `--test_arg=--container_runtime=<runtime>`.

For remote execution, the action needs access to a Docker-compatible socket.
Self-hosted BuildBuddy workers can expose the host socket with
`--executor.docker_sibling_containers` (together with the normal Docker socket
configuration); BuildBarn can do the equivalent through its Docker runner. The
worker host kernel must provide binder. BuildBuddy Cloud shared executors and
the default Firecracker guest kernels cannot run Redroid because their guest
kernels do not include `CONFIG_ANDROID_BINDER_IPC`.

## Run all WebAssembly tests on Google Chrome

```
bazel test //:wasm-all --config=wasm
```
