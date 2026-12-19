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

## Run Android tests in ReDroid on Linux x86_64

The GitHub Actions Android jobs run this suite on Ubuntu 24.04 in default and
release mode. BuildBuddy can compile the APKs, but its workers lack Binder, so
Bazel runs the tests locally. Each shard boots a fresh Android 12 (API 31)
guest from the pinned `rules_img` layer with private storage, Binder devices,
loopback and ADB. No Docker, Podman or KVM is required.

The host needs non-interactive `sudo` for namespace setup, user namespaces,
binderfs, `/dev/fuse` and `/dev/dma_heap/system`. The test invokes `unshare`
with `--preserve-env`, so the sudoers entry must also grant `SETENV`.
On Ubuntu 24.04:

```bash
sudo apt-get install uidmap iproute2
sudo modprobe binder_linux

# Allow the test to run its namespace setup without a password prompt.
# SETENV is required because boot.sh preserves Bazel's TEST_* environment.
printf '%s ALL=(root) NOPASSWD: SETENV: /usr/bin/unshare\n' "$(id -un)" |
  sudo tee /etc/sudoers.d/bazel-redroid
sudo chmod 0440 /etc/sudoers.d/bazel-redroid
sudo visudo -cf /etc/sudoers.d/bazel-redroid

TEST_TMPDIR=/tmp sudo -n --preserve-env=TEST_TMPDIR unshare --version
bazel test //:android-redroid --config=android --local_test_jobs=1 --nocache_test_results
```

If `unshare` lives elsewhere on your system, use `command -v unshare` instead
of `/usr/bin/unshare`. If `binder_linux` is missing, check for
`linux-modules-extra-$(uname -r)`.
The launcher maps Android root to an unprivileged UID and runs the SDK tools
as the Bazel user. All three suites use the same signed APK and instrumentation
script. ReDroid installs the native `x86_64` libraries; the SDK emulator covers API 24.

For boot failures, look for `redroid.log` and `redroid-init.log` in the failing
shard's `test.outputs` under `bazel-testlogs/`. CI uploads the test logs as
`redroid-default` or `redroid-release` on failure.

## Run all WebAssembly tests on Google Chrome

```
bazel test //:wasm-all --config=wasm
```

## Updating pinned Maven dependencies

The Maven dependencies in `MODULE.bazel` are pinned in `*_maven_install.json`
lock files, which avoids resolving dependency metadata against Maven on every
build. If you change the `artifacts` or `repositories` of a `maven.install(...)`,
regenerate the corresponding lock file:

```bash
REPIN=1 bazel run @android_test_deps//:pin
REPIN=1 bazel run @@rules_jvm_external++maven+android_ide_common_30_1_3//:pin
REPIN=1 bazel run @@rules_jvm_external++maven+rules_android_maven//:pin
```

Commit the updated lock files. Without repinning, the build fails because the
lock file no longer matches `MODULE.bazel`.
