#!/usr/bin/env python3
"""Manage the ephemeral Redroid container used by instrumentation tests.

The tool deliberately supports two backends:

* A Docker-compatible HTTP API over a local Unix socket. This works in remote
  execution environments that expose the host Docker socket but do not install
  a Docker/Podman CLI in the action image (for example self-hosted BuildBuddy
  workers using Docker sibling containers).
* A Docker/Podman/nerdctl command-line binary for ordinary Linux machines.

All state needed to inspect or clean up the container is stored in a JSON file
whose path is supplied by the caller.
"""

import argparse
import contextlib
import fcntl
import hashlib
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import urllib.parse

REDROID_BOOT_ARGS = [
    # ashmem was removed from modern kernels; Redroid supports memfd instead.
    "androidboot.use_memfd=1",
    # Instrumentation tests do not need GPU acceleration and guest rendering is
    # the most portable choice across CI hosts.
    "androidboot.redroid_gpu_mode=guest",
]


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path, timeout=600):
        super().__init__("localhost", timeout=timeout)
        self.socket_path = socket_path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.socket_path)


def _fail(message):
    print(message, file=sys.stderr)
    sys.exit(1)


def _parse_backend_spec(spec):
    if spec.startswith("unix://"):
        return {"type": "api", "endpoint": spec}
    if spec.startswith("tcp://") or spec.startswith("http://") or spec.startswith("https://"):
        _fail(
            "Redroid only supports local Docker-compatible Unix sockets or a local "
            "container CLI, got: {}\n"
            "A remote Docker daemon cannot expose the test's published ADB port to "
            "this machine.".format(spec)
        )
    if spec.startswith("/") and spec.endswith(".sock"):
        return {"type": "api", "endpoint": "unix://" + spec}
    return {"type": "cli", "command": spec}


def _socket_candidates():
    candidates = []
    docker_host = os.environ.get("DOCKER_HOST", "")
    if docker_host:
        candidates.append(docker_host)

    candidates.append("unix:///var/run/docker.sock")

    runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "")
    if runtime_dir:
        candidates.append("unix://" + os.path.join(runtime_dir, "podman", "podman.sock"))
        candidates.append("unix://" + os.path.join(runtime_dir, "docker.sock"))

    uid = os.getuid()
    candidates.append("unix:///run/user/{}/podman/podman.sock".format(uid))
    candidates.append("unix:///run/podman/podman.sock")
    return candidates


def _select_backend(explicit):
    if explicit:
        backend = _parse_backend_spec(explicit)
        _check_backend(backend)
        return backend

    for candidate in _socket_candidates():
        backend = _parse_backend_spec(candidate)
        if _backend_available(backend):
            return backend

    for command in ("docker", "podman", "nerdctl"):
        path = shutil.which(command)
        if path:
            backend = {"type": "cli", "command": path}
            if _backend_available(backend):
                return backend

    _fail(
        "Redroid needs a local Docker-compatible container runtime, but none was found.\n"
        "\n"
        "Provide one of the following:\n"
        "  * a local Docker/Podman Unix socket (for example /var/run/docker.sock), or\n"
        "  * docker, podman, or nerdctl on PATH, or\n"
        "  * an explicit runtime via REDROID_CONTAINER_RUNTIME.\n"
        "\n"
        "The runtime must be able to start privileged containers on a host kernel "
        "with Android binder support. The container image itself is supplied by "
        "Bazel and loaded locally, so no external Redroid deployment is used."
    )


def _backend_available(backend):
    if backend["type"] == "cli":
        return os.path.exists(backend["command"]) or shutil.which(backend["command"]) is not None
    try:
        _api_request(backend, "GET", "/_ping")
        return True
    except Exception:
        return False


def _check_backend(backend):
    if not _backend_available(backend):
        if backend["type"] == "api":
            _fail(
                "Docker-compatible socket is not reachable: {}\n"
                "Check that the daemon/service is running and that the socket is "
                "visible inside this action.".format(backend["endpoint"])
            )
        _fail("Container runtime is not executable: {}".format(backend["command"]))


def _api_request(backend, method, path, body=None, headers=None, timeout=600):
    endpoint = backend["endpoint"]
    if not endpoint.startswith("unix://"):
        _fail("Unsupported Docker endpoint: {}".format(endpoint))
    socket_path = endpoint[len("unix://"):]
    conn = UnixHTTPConnection(socket_path, timeout=timeout)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        data = response.read()
        return response.status, data, response.getheader("Content-Type", "")
    finally:
        conn.close()


def _api_json(backend, method, path, payload=None):
    body = None
    headers = {}
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    status, data, _ = _api_request(backend, method, path, body=body, headers=headers)
    if status >= 300:
        raise RuntimeError(
            "Docker API {} {} failed with status {}: {}".format(
                method,
                path,
                status,
                data.decode("utf-8", errors="replace").strip(),
            )
        )
    if not data:
        return None
    try:
        return json.loads(data)
    except json.JSONDecodeError:
        return data.decode("utf-8", errors="replace")


def _api_image_exists(backend, tag):
    encoded = urllib.parse.quote(tag, safe="")
    status, _, _ = _api_request(backend, "GET", "/images/{}/json".format(encoded))
    return status == 200


def _api_load_image(backend, tarball, tag):
    if _api_image_exists(backend, tag):
        return
    size = os.path.getsize(tarball)
    with open(tarball, "rb") as image_file:
        status, data, _ = _api_request(
            backend,
            "POST",
            "/images/load",
            body=image_file,
            headers={
                "Content-Type": "application/x-tar",
                "Content-Length": str(size),
            },
        )
    if status >= 300:
        raise RuntimeError(
            "Failed to load Redroid image into the container runtime (status {}): {}".format(
                status,
                data.decode("utf-8", errors="replace").strip(),
            )
        )
    if not _api_image_exists(backend, tag):
        raise RuntimeError("Container runtime did not register image {} after loading.".format(tag))


def _cli_run(backend, args, check=True, capture=False):
    command = [backend["command"]] + args
    result = subprocess.run(
        command,
        check=False,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
    )
    if check and result.returncode != 0:
        details = ""
        if capture:
            details = "\n{}{}".format(
                (result.stdout or b"").decode("utf-8", errors="replace"),
                (result.stderr or b"").decode("utf-8", errors="replace"),
            ).strip()
        raise RuntimeError(
            "Container command failed ({}): {}{}".format(
                result.returncode,
                " ".join(command),
                "\n" + details if details else "",
            )
        )
    return result


def _cli_image_exists(backend, tag):
    return _cli_run(backend, ["image", "inspect", tag], check=False, capture=True).returncode == 0


def _cli_load_image(backend, tarball, tag):
    if _cli_image_exists(backend, tag):
        return
    _cli_run(backend, ["load", "-i", tarball])


def _container_create_payload(name, tag, data_dir, host_port):
    return {
        "Image": tag,
        "Hostname": name,
        "Cmd": REDROID_BOOT_ARGS,
        "ExposedPorts": {"5555/tcp": {}},
        "HostConfig": {
            "Privileged": True,
            "SecurityOpt": ["label=disable"],
            "Mounts": [
                {
                    "Type": "bind",
                    "Source": data_dir,
                    "Target": "/data",
                },
            ],
            "PortBindings": {
                "5555/tcp": [
                    {
                        "HostIp": "127.0.0.1",
                        "HostPort": str(host_port),
                    },
                ],
            },
        },
    }


def _api_start_container(backend, name, tag, data_dir, host_port):
    payload = _container_create_payload(name, tag, data_dir, host_port)
    encoded_name = urllib.parse.quote(name, safe="")
    created = _api_json(backend, "POST", "/containers/create?name={}".format(encoded_name), payload)
    container_id = created["Id"]
    status, data, _ = _api_request(backend, "POST", "/containers/{}/start".format(container_id))
    if status not in (204, 304):
        raise RuntimeError(
            "Failed to start Redroid container (status {}): {}".format(
                status,
                data.decode("utf-8", errors="replace").strip(),
            )
        )
    return container_id


def _cli_start_container(backend, name, tag, data_dir, host_port):
    args = [
        "run",
        "--detach",
        "--rm",
        "--name",
        name,
        "--privileged",
        "--security-opt",
        "label=disable",
        "--mount",
        "type=bind,source={},target=/data".format(data_dir),
        "--publish",
        "127.0.0.1:{}:5555".format(host_port),
        tag,
    ] + REDROID_BOOT_ARGS
    result = _cli_run(backend, args, capture=True)
    return result.stdout.decode("utf-8", errors="replace").strip()


@contextlib.contextmanager
def _image_load_lock(tag):
    # Multiple test actions may start concurrently on the same worker. Loading
    # the same large image into the daemon from several processes at once is
    # wasteful and can race, so serialize only the image-load step.
    lock_root = os.environ.get("TMPDIR", "/tmp")
    digest = hashlib.sha256(tag.encode("utf-8")).hexdigest()[:16]
    lock_path = os.path.join(lock_root, "bazel-redroid-image-{}.lock".format(digest))
    with open(lock_path, "a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _save_state(path, state):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as state_file:
        json.dump(state, state_file, sort_keys=True)
    os.replace(temporary, path)


def _load_state(path):
    try:
        with open(path, encoding="utf-8") as state_file:
            return json.load(state_file)
    except FileNotFoundError:
        return None


def _remove_state(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def _api_container_state(backend, name):
    encoded_name = urllib.parse.quote(name, safe="")
    status, data, _ = _api_request(backend, "GET", "/containers/{}/json".format(encoded_name))
    if status == 404:
        return None
    if status >= 300:
        raise RuntimeError(
            "Failed to inspect Redroid container (status {}): {}".format(
                status,
                data.decode("utf-8", errors="replace").strip(),
            )
        )
    payload = json.loads(data)
    return payload.get("State", {}) or {}


def _demux_docker_logs(data):
    output = []
    offset = 0
    while offset + 8 <= len(data):
        frame_type = data[offset]
        frame_size = int.from_bytes(data[offset + 4:offset + 8], "big")
        frame = data[offset + 8:offset + 8 + frame_size]
        offset += 8 + frame_size
        if frame_type == 1:
            output.append(frame)
        elif frame_type == 2:
            output.append(frame)
    if offset == 0:
        return data
    return b"".join(output)


def _api_logs(backend, name, tail):
    encoded_name = urllib.parse.quote(name, safe="")
    path = "/containers/{}/logs?stdout=1&stderr=1&tail={}".format(encoded_name, tail)
    status, data, _ = _api_request(backend, "GET", path)
    if status == 404:
        return
    if status >= 300:
        raise RuntimeError(
            "Failed to read Redroid container logs (status {}): {}".format(
                status,
                data.decode("utf-8", errors="replace").strip(),
            )
        )
    sys.stdout.buffer.write(_demux_docker_logs(data))
    sys.stdout.buffer.flush()


def _cli_container_running(backend, name):
    result = _cli_run(
        backend,
        ["inspect", "--format", "{{.State.Running}}", name],
        check=False,
        capture=True,
    )
    if result.returncode != 0:
        return None
    return (result.stdout or b"").decode("utf-8", errors="replace").strip().lower() == "true"


def _stop_container(state):
    backend = state["backend"]
    name = state["name"]
    if backend["type"] == "api":
        encoded_name = urllib.parse.quote(name, safe="")
        status, _, _ = _api_request(backend, "DELETE", "/containers/{}?force=1&v=1".format(encoded_name))
        if status not in (200, 204, 404):
            raise RuntimeError("Failed to remove Redroid container {} (status {}).".format(name, status))
    else:
        _cli_run(backend, ["rm", "--force", name], check=False, capture=True)


def _cmd_start(args):
    backend = _select_backend(args.runtime)
    data_dir = os.path.abspath(args.data_dir)
    os.makedirs(data_dir, exist_ok=True)
    tarball = os.path.abspath(args.image_tar)

    state = {
        "backend": backend,
        "name": args.name,
        "tag": args.image_tag,
    }
    _save_state(args.state, state)

    try:
        with _image_load_lock(args.image_tag):
            if backend["type"] == "api":
                _api_load_image(backend, tarball, args.image_tag)
            else:
                _cli_load_image(backend, tarball, args.image_tag)
        if backend["type"] == "api":
            state["id"] = _api_start_container(
                backend,
                args.name,
                args.image_tag,
                data_dir,
                args.host_port,
            )
        else:
            state["id"] = _cli_start_container(
                backend,
                args.name,
                args.image_tag,
                data_dir,
                args.host_port,
            )
        _save_state(args.state, state)
    except Exception as exc:
        print("Failed to start Redroid container: {}".format(exc), file=sys.stderr)
        try:
            _stop_container(state)
        except Exception:
            pass
        _remove_state(args.state)
        return 1
    return 0


def _cmd_status(args):
    state = _load_state(args.state)
    if not state:
        return 2
    backend = state["backend"]
    try:
        if backend["type"] == "api":
            container_state = _api_container_state(backend, state["name"])
            if container_state is None:
                return 2
            running = bool(container_state.get("Running", False))
            if not running:
                exit_code = container_state.get("ExitCode")
                error = container_state.get("Error") or ""
                status = container_state.get("Status") or "exited"
                print(
                    "Redroid container is {} (exit code: {}, error: {})".format(
                        status,
                        exit_code,
                        error or "<none>",
                    ),
                    file=sys.stderr,
                )
            return 0 if running else 1
        running = _cli_container_running(backend, state["name"])
        if running is None:
            return 2
        return 0 if running else 1
    except Exception as exc:
        print("Failed to inspect Redroid container: {}".format(exc), file=sys.stderr)
        return 1


def _cmd_logs(args):
    state = _load_state(args.state)
    if not state:
        return 0
    backend = state["backend"]
    try:
        if backend["type"] == "api":
            _api_logs(backend, state["name"], args.tail)
        else:
            _cli_run(backend, ["logs", "--tail", str(args.tail), state["name"]], check=False)
    except Exception as exc:
        print("Failed to read Redroid container logs: {}".format(exc), file=sys.stderr)
    return 0


def _cmd_stop(args):
    state = _load_state(args.state)
    if not state:
        return 0
    try:
        _stop_container(state)
    except Exception as exc:
        print("Failed to remove Redroid container: {}".format(exc), file=sys.stderr)
        return 1
    finally:
        _remove_state(args.state)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    start_parser = subparsers.add_parser("start")
    start_parser.add_argument("--state", required=True)
    start_parser.add_argument("--name", required=True)
    start_parser.add_argument("--image-tar", required=True)
    start_parser.add_argument("--image-tag", required=True)
    start_parser.add_argument("--data-dir", required=True)
    start_parser.add_argument("--host-port", required=True, type=int)
    start_parser.add_argument("--runtime", default=os.environ.get("REDROID_CONTAINER_RUNTIME", ""))
    start_parser.set_defaults(func=_cmd_start)

    status_parser = subparsers.add_parser("status")
    status_parser.add_argument("--state", required=True)
    status_parser.set_defaults(func=_cmd_status)

    logs_parser = subparsers.add_parser("logs")
    logs_parser.add_argument("--state", required=True)
    logs_parser.add_argument("--tail", type=int, default=200)
    logs_parser.set_defaults(func=_cmd_logs)

    stop_parser = subparsers.add_parser("stop")
    stop_parser.add_argument("--state", required=True)
    stop_parser.set_defaults(func=_cmd_stop)

    args = parser.parse_args()
    sys.exit(args.func(args))


if __name__ == "__main__":
    main()
