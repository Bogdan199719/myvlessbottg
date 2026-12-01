#!/usr/bin/env python3
"""Capture or verify a private, independently restorable StopUrban release."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True)


def inventory(root):
    return {
        file.relative_to(root).as_posix(): digest(file)
        for file in sorted(root.rglob("*"))
        if file.is_file() and file != root / "manifest.json"
    }


def digest(file):
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def check_database(path):
    if not path.is_file():
        raise ValueError("Database snapshot is missing")
    with sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("SQLite integrity check failed")
        for table in ("users", "vpn_keys", "transactions", "bot_settings"):
            db.execute(f"SELECT 1 FROM {table} LIMIT 0")


def capture(container_name, database, env_file, destination):
    if destination.exists():
        raise FileExistsError("Recovery destination already exists")
    container = json.loads(docker("inspect", "--type=container", container_name))[0]
    if not container["State"]["Running"]:
        raise ValueError("Select the running release container")
    container_id = container["Id"]
    working_dir = Path(container["Config"]["WorkingDir"])
    if working_dir != Path("/app/project"):
        raise ValueError("Unexpected StopUrban working directory")
    runtime_env = dict(entry.split("=", 1) for entry in container["Config"]["Env"])
    path_in_container = working_dir / runtime_env.get("DB_PATH", "users.db")
    for mount in sorted(container["Mounts"], key=lambda item: len(item["Destination"]), reverse=True):
        target = Path(mount["Destination"])
        if path_in_container.is_relative_to(target):
            expected_database = Path(mount["Source"]) / path_in_container.relative_to(target)
            break
    else:
        raise ValueError("The live database is not on a mounted path")
    if database != expected_database.resolve():
        raise ValueError("The supplied database is not the container database")
    uid = int(docker("exec", container_id, "id", "-u"))
    gid = int(docker("exec", container_id, "id", "-g"))
    image_id = container["Image"]
    release_tag = "stopurban-recovery:" + image_id.removeprefix("sha256:")[:24]
    host = container["HostConfig"]
    bindings = host["PortBindings"] or {}
    if set(bindings) - {"1488/tcp"} or any(
        item["HostIp"] != "127.0.0.1" for item in bindings.get("1488/tcp", [])
    ):
        raise ValueError("Unexpected listener bindings for the StopUrban container")

    with tempfile.TemporaryDirectory(prefix=".recovery-", dir=destination.parent) as temp:
        root = Path(temp) / "bundle"
        project = root / "project"
        project.mkdir(parents=True, mode=0o700)
        shutil.copyfile(env_file, project / ".env")
        # Save the effective environment instead of reinterpreting .env on a
        # new host. The manifest and this file need the same protection as .env.
        with (project / "runtime.env").open("w") as env:
            for key, value in runtime_env.items():
                if key == "DB_PATH":
                    continue
                if "\n" in value or "\r" in value:
                    raise ValueError("Multiline environment requires a dedicated restore procedure")
                env.write(f"{key}={value}\n")

        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as source:
            with sqlite3.connect(project / "users.db") as target:
                source.backup(target)
                target.execute("PRAGMA journal_mode=DELETE")
        check_database(project / "users.db")

        for folder in ("src", "scripts"):
            (project / folder).mkdir()
            docker("cp", f"{container_id}:/app/project/{folder}/.", str(project / folder))
        if any(path.is_symlink() for path in project.rglob("*")):
            raise ValueError("Unexpected symbolic link in the release")
        # Docker binds project as the image user. Keep state private and
        # writable by that same user on the restored host.
        for path in [project, *project.rglob("*")]:
            os.chown(path, uid, gid, follow_symlinks=False)
        docker("image", "save", "--output", str(root / "image.tar"), image_id)
        health = container["Config"].get("Healthcheck") or {}
        compose_health = {}
        if health.get("Test"):
            compose_health["test"] = health["Test"]
            for original, name in (
                ("Interval", "interval"), ("Timeout", "timeout"),
                ("StartPeriod", "start_period"), ("StartInterval", "start_interval"),
            ):
                if health.get(original):
                    compose_health[name] = f"{health[original]}ns"
            if health.get("Retries"):
                compose_health["retries"] = health["Retries"]
        bot = {
            "image": release_tag,
            "working_dir": container["Config"]["WorkingDir"],
            "user": container["Config"]["User"],
            "command": container["Config"]["Cmd"],
            "entrypoint": container["Config"]["Entrypoint"],
            "restart": host["RestartPolicy"]["Name"],
            "volumes": [
                "./project:/app/project",
                "./project/src:/app/project/src:ro",
                "./project/scripts:/app/project/scripts:ro",
            ],
            "env_file": [{"path": "./project/runtime.env", "format": "raw"}],
            "environment": {"DB_PATH": "/app/project/users.db"},
            "logging": {"driver": host["LogConfig"]["Type"], "options": host["LogConfig"]["Config"]},
        }
        if bindings:
            bot["ports"] = [f"127.0.0.1:{item['HostPort']}:1488" for item in bindings["1488/tcp"]]
        for field, value in (("dns", host["Dns"]), ("sysctls", host.get("Sysctls")), ("healthcheck", compose_health)):
            if value:
                bot[field] = value
        (root / "compose.json").write_text(json.dumps({"services": {"bot": bot}}, indent=2))
        (root / "manifest.json").write_text(json.dumps({
            "format": 1,
            "image_id": image_id,
            "release_tag": release_tag,
            "files": inventory(root),
        }, indent=2))
        current = json.loads(docker("inspect", "--type=container", container_id))[0]
        if not current["State"]["Running"] or current["State"]["StartedAt"] != container["State"]["StartedAt"]:
            raise ValueError("Container changed during capture")
        root.rename(destination)


def verify(root):
    manifest = json.loads((root / "manifest.json").read_text())
    if manifest["format"] != 1 or manifest["files"] != inventory(root):
        raise ValueError("Recovery bundle is incomplete or a file checksum differs")
    check_database(root / "project/users.db")
    return manifest


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    pack = commands.add_parser("capture")
    pack.add_argument("--container", required=True)
    pack.add_argument("--database", type=Path, required=True)
    pack.add_argument("--env-file", type=Path, required=True)
    pack.add_argument("bundle", type=Path)
    for action in ("verify", "load-image"):
        commands.add_parser(action).add_argument("bundle", type=Path)
    args = parser.parse_args()
    root = args.bundle.resolve()
    if args.action == "capture":
        capture(args.container, args.database.resolve(), args.env_file.resolve(), root)
    else:
        manifest = verify(root)
        if args.action == "load-image":
            docker("image", "load", "--input", str(root / "image.tar"))
            docker("image", "tag", manifest["image_id"], manifest["release_tag"])
    print(f"Recovery bundle {args.action}: OK")


if __name__ == "__main__":
    main()
