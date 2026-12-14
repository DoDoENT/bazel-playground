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

## Redroid instrumentation tests (experimental, not enabled in CI)

An `android_redroid_instrumentation_test` rule, an `android-redroid` test suite,
and Bazel-pinned Redroid 8.1 images are available:

```
bazel test //:android-redroid --config=android
```

The image is pulled by Bazel with `rules_img`; the test needs neither Docker nor
Podman. It extracts the image with its original ownership, creates a private
overlayfs root, mounts a private `binderfs`, starts Android in private
PID/mount/network namespaces, and forwards ADB through a loopback port.

**Current status:** the unprivileged launcher reaches Android `init` and starts
services, but stock Redroid does not finish booting inside an unprivileged user
namespace. Android 8.1 `zygote` aborts because it depends on cgroup-v1 mounts,
global sysctls, process priorities, and process-group semantics that an
unprivileged user namespace cannot provide. Android 12 and 16 fail earlier on
`SO_RCVBUFFORCE`/uevent and mount-namespace setup respectively. Binder support
itself is not the blocker.

A working backend therefore currently needs either:

- host root/privileged execution on a binder-capable kernel, or
- a patched Redroid image that removes the global AOSP assumptions.

KVM is not required. BuildBuddy Cloud shared executors and the default
Firecracker guest kernels cannot run Redroid because their guest kernels do not
include `CONFIG_ANDROID_BINDER_IPC`. A self-hosted BuildBuddy/BuildBarn worker
would need a binder-capable host and either privileged actions or a patched
image. Because of the current limitation, the target is intentionally not part
of the GitHub Actions matrix yet.

## Run all WebAssembly tests on Google Chrome

```
bazel test //:wasm-all --config=wasm
```
