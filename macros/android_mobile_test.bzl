load("//macros:mobile_library.bzl", "mobile_library")
load("//test-support/android-test/android_instrumentation_test:android_instrumentation_test.bzl", "android_instrumentation_test")
load("//test-support/android-test/android_instrumentation_test:android_emulator_instrumentation_test.bzl", "android_emulator_instrumentation_test")
load("//test-support/android-test/android_instrumentation_test:android_redroid_instrumentation_test.bzl", "android_redroid_instrumentation_test")
load(":android_build_config.bzl", "android_build_config")
load(":android_utils.bzl", "SANITIZER_SUPPORT_LIBS")
load(":constants.bzl", "TAG_ANDROID", "TAG_ANDROID_EMULATOR", "TAG_ANDROID_REDROID")
load(":test_utils.bzl", "prepare_assets")
load("@rules_android//android:rules.bzl", "android_binary")

def _android_mobile_test_impl(name, visibility, srcs, copts, conlyopts, cxxopts, linkopts, deps, args, tags, data, skip_packaging_deps_runfiles, defines, local_defines, deploy_resources, size, timeout, shard_count, target_compatible_with):
    # Always use the same package name, as this makes it easier to monitor test runs with ADB and it's not
    # possible to run multiple tests simultaneously anyway (they would conflict on the device).
    package_name = "com.example.testrunner"

    mobile_library(
        name = name + "-srcs",
        srcs = srcs + [
            Label("//test-support/android-test/GoogleTestLauncher:GoogleTestLauncherCppSources"),
        ],
        deps = deps + [
            Label("//macros/android-helpers/exerunner/PathProvider"),
            Label("@googletest//:gtest_main"),
        ],
        copts = copts,
        conlyopts = conlyopts,
        cxxopts = cxxopts,
        additional_linker_inputs = [
            Label("@playground//macros/android-helpers/exerunner:LinkerVersionScript"),
        ],
        linkopts = linkopts + [
            "-landroid",
            "-llog",
            "-Wl,--version-script=$(execpath @playground//macros/android-helpers/exerunner:LinkerVersionScript)",
        ],
        testonly = True,
        alwayslink = True,
        linkstatic = False,
        local_defines = local_defines,
        defines = defines,
        tags = ["manual"],
        target_compatible_with = [
            "@platforms//os:android",
        ],
    )

    android_build_config(
        name = name + "-build-config",
        package = package_name,
        application_id = package_name,
        build_config_fields = {
            "TEST_ARGS": ["String[]", 'new String[]{' + ",".join(['"' + x + '"' for x in args]) + '}'],
            "NATIVE_LIB_NAME": ["String", '"' + name + '-test-app"'],
            "DEPLOY_RESOURCES": ["boolean", "true" if deploy_resources else "false"],
            "PKG_ROOT": ["String", '"' + native.package_name().split("/")[0] + '"'],
        },
    )

    prepare_assets(
        name = name + "-assets",
        data = data,
        deps_runfiles = [] if skip_packaging_deps_runfiles else deps + srcs,
        testonly = True,
    )

    android_binary(
        name = name + "-test-app",
        srcs = [
            native.package_relative_label(":" + name + "-build-config"),
            Label("//test-support/android-test/GoogleTestLauncher:GoogleTestLauncherJavaSources"),
        ],
        custom_package = package_name,
        manifest = Label("//test-support/android-test/GoogleTestLauncher:GoogleTestLauncherManifest"),
        manifest_values = {
            "applicationId": package_name,
            "minSdkVersion": "21",
            "targetSdkVersion": "31",
            "targetPackage": package_name,
            "package": package_name,
        },
        incremental_dexing = 0,
        deps = [
            native.package_relative_label(":" + name + "-srcs"),
            Label("@android_test_deps//:junit_junit"),
            Label("@android_test_deps//:androidx_test_rules"),
            Label("@android_test_deps//:androidx_test_ext_junit"),
            # GoogleTestLauncher uses InstrumentationRegistry directly, so it must be a direct dep (strict Java deps)
            Label("@android_test_deps//:androidx_test_monitor"),
        ] + SANITIZER_SUPPORT_LIBS,
        testonly = True,
        assets = [
            native.package_relative_label(":" + name + "-assets"),
        ],
        resource_files = [
            Label("//test-support/android-test/GoogleTestLauncher:GoogleTestLauncherResources"),
        ],
        assets_dir = name + "-assets",
        tags = ["manual"],
    )

    # to run the test, use --test_arg=--device_id=device-id
    android_instrumentation_test(
        name = name,
        visibility = visibility,
        test_app = native.package_relative_label(":" + name + "-test-app"),
        tags = tags + [TAG_ANDROID, "exclusive", "no-remote-exec"],  # need to be exclusive to prevent parallel invocation on the same device
        size = size,
        timeout = timeout,
        shard_count = shard_count,
        target_compatible_with = target_compatible_with,
    )

    android_emulator_instrumentation_test(
        name = name + "-emulator",
        system_image = select({
            "@platforms//os:macos": "@androidsdk//:emulator_images_android_24_arm64-v8a",
            "//platforms/linux:is_any_intel": "@androidsdk//:emulator_images_android_24_x86_64",
        }),
        system_image_qemu2_extra = select({
            "@platforms//os:macos": "@androidsdk//:emulator_images_android_24_arm64-v8a_qemu2_extra",
            "//platforms/linux:is_any_intel": "@androidsdk//:emulator_images_android_24_x86_64_qemu2_extra",
        }),
        tags = tags + [TAG_ANDROID_EMULATOR, "cpu:2"],  # emulators require 2 CPU cores to run, so we reserve them to prevent overcommit
        test_app = native.package_relative_label(":" + name + "-test-app"),
        shard_count = shard_count,
    )

    android_redroid_instrumentation_test(
        name = name + "-redroid",
        tags = tags + [TAG_ANDROID_REDROID, "no-sandbox", "cpu:2"],
        test_app = native.package_relative_label(":" + name + "-test-app"),
        shard_count = shard_count,
        target_compatible_with = target_compatible_with + [
            Label("@platforms//os:linux"),
        ],
    )


android_mobile_test = macro(
    implementation = _android_mobile_test_impl,
    attrs = {
        "srcs": attr.label_list(
            allow_files = True,
            mandatory = True,
            doc = "Source files for the Android mobile test.",
        ),
        "copts": attr.string_list(
            default = [],
            doc = "Compiler options for the Android mobile test.",
        ),
        "conlyopts": attr.string_list(
            default = [],
            doc = "C compiler options for the Android mobile test.",
        ),
        "cxxopts": attr.string_list(
            default = [],
            doc = "C++ compiler options for the Android mobile test.",
        ),
        "linkopts": attr.string_list(
            default = [],
            doc = "Linker options for the Android mobile test.",
        ),
        "deps": attr.label_list(
            allow_files = True,
            default = [],
            doc = "Dependencies for the Android mobile test.",
        ),
        "args": attr.string_list(
            default = [],
            doc = "Arguments for the Android mobile test.",
            configurable = False,
        ),
        "tags": attr.string_list(
            default = [],
            doc = "Arguments for the Android mobile test.",
            configurable = False,
        ),
        "data": attr.label_list(
            allow_files = True,
            default = [],
            doc = "Test data files",
        ),
        "skip_packaging_deps_runfiles": attr.bool(
            default = False,
            configurable = False,
            doc = "If true, runfiles from dependencies will not be automatically included in the generated ios/android/WASM packages. This is useful if `collect_resources` has been used to repackage all necessary runfiles into a single target that is then added as a data dependency.",
        ),
        "defines": attr.string_list(
            default = [],
            doc = "Preprocessor defines for the Android mobile test.",
        ),
        "local_defines": attr.string_list(
            default = [],
            doc = "Preprocessor defines for the Android mobile test that should not be propagated to dependents.",
        ),
        "deploy_resources": attr.bool(
            default = False,
            doc = "If true, resources from 'data' will be deployed to internal storage before launching the test.",
            configurable = False,
        ),
        "size": attr.string(
            default = "medium",
            doc = "Size of the test: small, medium, large, or enormous.",
            configurable = False
        ),
        "timeout": attr.string(
            default = "moderate",
            doc = "Timeout for the test: short, moderate, long, or eternal.",
            configurable = False
        ),
        "shard_count": attr.int(
            default = 0,
            doc = "Number of test shards; 0 disables sharding.",
        ),
        "target_compatible_with": attr.label_list(
            default = [],
            doc = "Compatibility constraints for the Android mobile test.",
        ),
    },
)
