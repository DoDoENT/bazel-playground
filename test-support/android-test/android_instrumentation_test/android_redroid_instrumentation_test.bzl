"""Android instrumentation test rule backed by a local hermetic Redroid container."""

load("@rules_android//providers:providers.bzl", "AndroidInstrumentationInfo", "ApkInfo")

def _android_redroid_instrumentation_test_impl(ctx):
    test_host_apk = None
    if AndroidInstrumentationInfo in ctx.attr.test_app:
        test_host_apk = ctx.attr.test_app[AndroidInstrumentationInfo].target

    instrumentation_apk = ctx.attr.test_app[ApkInfo]
    if not instrumentation_apk:
        fail("The 'test_app' attribute must provide an ApkInfo provider.")

    adb = ctx.executable._adb
    aapt2 = ctx.files._aapt2[0]
    container_image = ctx.file._container_image
    container_tags = ctx.file._container_tags
    container_tool = ctx.executable._container_tool

    runfiles = [
        adb,
        aapt2,
        container_image,
        container_tags,
        container_tool,
        instrumentation_apk.signed_apk,
    ]
    if test_host_apk:
        runfiles.append(test_host_apk.signed_apk)

    substitutions = {
        "%(aapt2)s": aapt2.short_path,
        "%(adb)s": adb.short_path,
        "%(container_image)s": container_image.short_path,
        "%(container_tags)s": container_tags.short_path,
        "%(container_tool)s": container_tool.short_path,
        "%(instrumentation_apk)s": instrumentation_apk.signed_apk.short_path,
        "%(instrumentation_runner)s": ctx.attr.instrumentation_runner,
        "%(test_host_apk)s": test_host_apk.signed_apk.short_path if test_host_apk else "",
    }

    instrumentation_script = ctx.actions.declare_file(ctx.label.name + ".sh")
    ctx.actions.expand_template(
        output = instrumentation_script,
        template = ctx.file._instrumentation_test_template,
        substitutions = substitutions,
        is_executable = True,
    )

    all_runfiles = ctx.runfiles(
        files = runfiles,
        transitive_files = ctx.attr._aapt2[DefaultInfo].default_runfiles.files,
    ).merge(ctx.attr._container_tool[DefaultInfo].default_runfiles)

    return [
        DefaultInfo(
            executable = instrumentation_script,
            runfiles = all_runfiles,
        ),
    ]

android_redroid_instrumentation_test = rule(
    implementation = _android_redroid_instrumentation_test_impl,
    attrs = {
        "instrumentation_runner": attr.string(
            default = "androidx.test.runner.AndroidJUnitRunner",
            doc = "Fully qualified instrumentation runner class to pass to am instrument.",
        ),
        "test_app": attr.label(
            mandatory = True,
            providers = [ApkInfo],
            doc = "The Android instrumentation application to run.",
        ),
        "_aapt2": attr.label(
            allow_files = True,
            cfg = config.exec("test"),
            default = "@androidsdk//:aapt2",
        ),
        "_adb": attr.label(
            allow_files = True,
            cfg = config.exec("test"),
            default = "@androidsdk//:platform-tools/adb",
            executable = True,
        ),
        "_container_image": attr.label(
            allow_single_file = True,
            cfg = config.exec("test"),
            default = "//tools/redroid:redroid_image",
            doc = "Docker-loadable Redroid image tarball for the execution platform.",
        ),
        "_container_tags": attr.label(
            allow_single_file = True,
            cfg = config.exec("test"),
            default = "//tools/redroid:repo_tags.txt",
            doc = "File containing the local image tag to load and run.",
        ),
        "_container_tool": attr.label(
            cfg = config.exec("test"),
            default = "//tools/redroid:redroid_container",
            executable = True,
            doc = "Helper that talks to the local Docker-compatible runtime.",
        ),
        "_instrumentation_test_template": attr.label(
            allow_single_file = True,
            default = "android_redroid_instrumentation_test.template.sh",
        ),
    },
    test = True,
    doc = "Runs an Android instrumentation APK in a local, ephemeral Redroid container.",
)
