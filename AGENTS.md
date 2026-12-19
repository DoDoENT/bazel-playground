## Build commands
- `bazel test //:host` - Run all host-tests 
- `bazel test //:wasm-all --config=wasm` - Run all WebAssembly tests.
- `bazel build //:android --config=android` - Build android tests.
- `bazel test //:android-emulator --config=android` - Runs android tests on emulator.
- `bazel test //:android-redroid --config=android --local_test_jobs=1 --nocache_test_results` - Run Android tests locally on Linux x86_64 with Binder (see README).
- `bazel test //:ios --config=ios_simulator` - Run iOS simulator tests (requires MacOS with Xcode).
- add `--config=release` to the above commands to build or test in release mode.

## Maven lock files
- Maven dependencies are pinned in `*_maven_install.json`. After changing `maven.install(...)` artifacts or repositories in `MODULE.bazel`, repin the affected lock file(s) and commit them (`REPIN=1 bazel run @android_test_deps//:pin`; for `android_ide_common_30_1_3` and `rules_android_maven` use the canonical `@@rules_jvm_external++maven+<repo>//:pin` targets, see README).
- The build fails if `MODULE.bazel` and the corresponding Maven lock file are out of sync.

## Workflow
- Ensure host, android, and wasm tests are passing after making changes.
- If running on MacOS, ensure iOS simulator tests are passing after making changes.
- If making changes specific to a platform (e.g. Android), it's sufficient to run tests for that platform only.
