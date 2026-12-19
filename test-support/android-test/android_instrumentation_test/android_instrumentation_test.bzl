"""One APK runner for attached devices, SDK emulators and local ReDroid guests."""

load("@rules_android//providers:providers.bzl", "AndroidInstrumentationInfo", "ApkInfo")
load("@rules_img//img:providers.bzl", "ImageManifestInfo")

def _instrumentation_test_impl(ctx):
    app = ctx.attr.test_app
    apk = app[ApkInfo].signed_apk
    host = app[AndroidInstrumentationInfo].target if AndroidInstrumentationInfo in app else None
    adb = ctx.executable._adb
    aapt2 = ctx.files._aapt2[0]
    files = [apk, adb, aapt2]
    if host:
        files.append(host.signed_apk)

    emulator = hasattr(ctx.attr, "system_image")
    redroid = hasattr(ctx.attr, "_redroid")
    if emulator:
        properties = [f for f in ctx.files.system_image if f.basename == "source.properties"]
        if len(properties) != 1:
            fail("Expected one source.properties in {}".format(ctx.attr.system_image.label))
        files.extend([ctx.executable._emulator, ctx.executable._mksd])
        files.extend(ctx.files._emulator_runtime)
        files.extend(ctx.files.system_image)
        files.extend(ctx.files.system_image_qemu2_extra)

    script = ctx.actions.declare_file(ctx.label.name + ".sh")
    ctx.actions.expand_template(
        template = ctx.file._template,
        output = script,
        is_executable = True,
        substitutions = {
            "%(aapt2)s": aapt2.short_path,
            "%(adb)s": adb.short_path,
            "%(emulator)s": ctx.executable._emulator.short_path if emulator else "",
            "%(install_abi)s": "x86_64" if redroid else "",
            "%(instrumentation_apk)s": apk.short_path,
            "%(instrumentation_runner)s": ctx.attr.instrumentation_runner,
            "%(mksd)s": ctx.executable._mksd.short_path if emulator else "",
            "%(system_image_source_properties)s": properties[0].short_path if emulator else "",
            "%(test_host_apk)s": host.signed_apk.short_path if host else "",
        },
    )
    executable = script
    if redroid:
        image = ctx.attr._redroid[ImageManifestInfo]
        if image.os != "linux" or image.architecture != "amd64" or len(image.layers) != 1:
            fail("Expected a single-layer linux/amd64 ReDroid image")
        boot = [ctx.file._boot, image.layers[0].blob, ctx.executable._enter, ctx.file._alarm, adb, script]
        files.extend(boot)
        executable = ctx.actions.declare_file(ctx.label.name)
        ctx.actions.write(
            output = executable,
            content = '#!/usr/bin/env bash\nexec bash {} "$@"\n'.format(" ".join(['"{}"'.format(f.short_path) for f in boot])),
            is_executable = True,
        )

    return [DefaultInfo(
        executable = executable,
        runfiles = ctx.runfiles(files = files).merge(ctx.attr._aapt2[DefaultInfo].default_runfiles),
    )]

def _sdk_tool(name, executable = False):
    return attr.label(
        allow_files = True,
        cfg = config.exec("test"),
        default = "@androidsdk//:" + name,
        executable = executable,
    )

_COMMON = {
    "instrumentation_runner": attr.string(default = "androidx.test.runner.AndroidJUnitRunner"),
    "test_app": attr.label(mandatory = True, providers = [ApkInfo]),
    "_aapt2": _sdk_tool("aapt2"),
    "_adb": _sdk_tool("platform-tools/adb", executable = True),
    "_template": attr.label(allow_single_file = True, default = "android_instrumentation_test.template.sh"),
}

android_instrumentation_test = rule(
    implementation = _instrumentation_test_impl,
    attrs = _COMMON,
    test = True,
)

android_emulator_instrumentation_test = rule(
    implementation = _instrumentation_test_impl,
    attrs = _COMMON | {
        "system_image": attr.label(allow_files = True, mandatory = True),
        "system_image_qemu2_extra": attr.label(allow_files = True, mandatory = True),
        "_emulator": _sdk_tool("emulator", executable = True),
        "_emulator_runtime": _sdk_tool("emulator_runtime"),
        "_mksd": _sdk_tool("mksd", executable = True),
    },
    test = True,
)

# Only the preload library runs inside Android. The APK keeps its normal ABI set.
def _android_x86_64_impl(_settings, _attr):
    return {"//command_line_option:platforms": "@rules_android//:x86_64"}

_android_x86_64 = transition(
    implementation = _android_x86_64_impl,
    inputs = [],
    outputs = ["//command_line_option:platforms"],
)

android_redroid_instrumentation_test = rule(
    implementation = _instrumentation_test_impl,
    attrs = _COMMON | {
        "_alarm": attr.label(allow_single_file = True, cfg = _android_x86_64, default = "//tools/redroid:libguestclock.so"),
        "_boot": attr.label(allow_single_file = True, default = "//tools/redroid:boot.sh"),
        "_enter": attr.label(cfg = config.exec("test"), executable = True, default = "//tools/redroid:enter_guest"),
        "_redroid": attr.label(default = "@redroid_linux_amd64//:image", providers = [ImageManifestInfo]),
    },
    test = True,
)
