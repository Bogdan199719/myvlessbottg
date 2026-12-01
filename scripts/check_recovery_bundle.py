"""Exercise a Docker release capture and restore using synthetic data only."""

import argparse
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import time

from recovery_bundle import capture, docker, verify


def health(container):
    for _ in range(90):
        result = subprocess.run(
            ["docker", "exec", container, "python", "-c",
             "import urllib.request; urllib.request.urlopen('http://127.0.0.1:1488/healthz',timeout=2).read()"],
            capture_output=True,
        )
        if result.returncode == 0:
            return
        time.sleep(1)
    raise RuntimeError("Isolated application did not become healthy")


def check_code_rollback(project, old_image, old_source):
    database = project / "users.db"
    with sqlite3.connect(database) as db:
        db.execute(
            "INSERT INTO users(telegram_id,username) VALUES(124,'fixture-after-release')"
        )
        db.execute(
            "INSERT INTO transactions(payment_id,user_id,status,amount_rub) "
            "VALUES('fixture-new-paid',124,'paid',200)"
        )
        db.execute(
            """INSERT INTO vpn_keys(user_id,host_name,xui_client_uuid,key_email,expiry_date)
               VALUES(124,'fixture','unchanged-uuid','fixture-key','2099-01-01')"""
        )

    previous = docker(
        "run", "-d", "--network", "none",
        "-v", f"{project}:/app/project",
        "-v", f"{old_source}:/app/project/src:ro",
        old_image,
    ).strip()
    try:
        health(previous)
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as db:
            assert db.execute("SELECT COUNT(*) FROM users").fetchone() == (2,)
            assert db.execute("SELECT SUM(amount_rub) FROM transactions").fetchone() == (300,)
            assert db.execute("SELECT xui_client_uuid,expiry_date FROM vpn_keys").fetchone() == (
                "unchanged-uuid", "2099-01-01",
            )
    finally:
        docker("stop", "--timeout", "8", previous)
        docker("rm", previous)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--rollback-image")
    parser.add_argument("--rollback-source", type=Path)
    args = parser.parse_args()
    if bool(args.rollback_image) != bool(args.rollback_source):
        parser.error("--rollback-image and --rollback-source must be supplied together")
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="stopurban-recovery-test-") as directory:
        root = Path(directory)
        project = root / "fixture"
        project.mkdir()
        (project / ".env").write_text("FIXTURE_ONLY=1\n")
        uid, gid = (int(value) for value in docker(
            "run", "--rm", "--network", "none", "--entrypoint", "sh", args.image,
            "-c", "id -u; id -g",
        ).split())
        for path in (project, project / ".env"):
            os.chown(path, uid, gid)

        seed = (
            "from shop_bot.data_manager import database as db;"
            "db.initialize_db(); db.register_user_if_not_exists(123,'fixture',None);"
            "import sqlite3;"
            "conn=sqlite3.connect(db.DB_FILE);"
            "conn.execute(\"INSERT INTO transactions(payment_id,user_id,status,amount_rub) "
            "VALUES('fixture-paid',123,'paid',100)\"); conn.commit()"
        )
        # Mount a small writable state directory. Use code and scripts from
        # the image, copied out through a network-disabled disposable container.
        seed_id = docker("create", "--network", "none", args.image).strip()
        try:
            for folder in ("src", "scripts"):
                docker("cp", f"{seed_id}:/app/project/{folder}", str(project / folder))
        finally:
            docker("rm", seed_id)
        for file in project.rglob("*"):
            os.chown(file, uid, gid)
            if file.is_dir():
                file.chmod(0o700)
            elif file.is_file():
                file.chmod(0o600)
        binding = f"{project}:/app/project"
        docker("run", "--rm", "--network", "none", "-v", binding, "--entrypoint", "python", args.image, "-c", seed)
        original = docker(
            "run", "-d", "--network", "none", "-v", binding,
            "-v", f"{project}/src:/app/project/src:ro",
            "-v", f"{project}/scripts:/app/project/scripts:ro", "--env-file", str(project / ".env"),
            "-e", "FIXTURE_RAW=literal#value $fixture", args.image,
        ).strip()
        try:
            health(original)
            bundle = root / "bundle"
            capture(original, project / "users.db", project / ".env", bundle)
        finally:
            docker("rm", "-f", original)

        manifest = verify(bundle)
        config = json.loads((bundle / "compose.json").read_text())
        config["services"]["bot"]["network_mode"] = "none"
        # Restore from a separate copy. The verified bundle remains pristine.
        recovery = root / "restore"
        shutil.copytree(bundle / "project", recovery / "project", copy_function=shutil.copy2)
        for file in [recovery / "project", *(recovery / "project").rglob("*")]:
            os.chown(file, uid, gid)
        (recovery / "compose.json").write_text(json.dumps(config))
        docker("image", "load", "--input", str(bundle / "image.tar"))
        docker("image", "tag", manifest["image_id"], manifest["release_tag"])
        compose = (
            "compose", "-p", "stopurban-recovery-" + root.name.rsplit("-", 1)[-1],
            "-f", str(recovery / "compose.json"),
        )
        try:
            docker(*compose, "up", "-d", "--no-build", "--pull", "never")
            restored = docker(*compose, "ps", "-q", "bot").strip()
            health(restored)
            result = docker(
                "exec", restored, "python", "-c",
                "import os,sqlite3; "
                "assert os.environ['FIXTURE_RAW']=='literal#value $fixture'; "
                "assert sqlite3.sqlite_version=='3.54.1'; "
                "with_db=sqlite3.connect(os.environ['DB_PATH']); "
                "assert with_db.execute('select status,amount_rub from transactions').fetchall()==[('paid',100)]",
            )
            assert result == ""
            verify(bundle)
            with (bundle / "compose.json").open("a") as output:
                output.write("\n")
            try:
                verify(bundle)
            except ValueError:
                pass
            else:
                raise AssertionError("Modified bundle was accepted")
        finally:
            docker(*compose, "down", "--timeout", "8")
        if args.rollback_image:
            check_code_rollback(recovery / "project", args.rollback_image, args.rollback_source.resolve())
            print("Previous release started on the updated database without losing new data")
    print("Docker image, sources, environment, database and recovery startup: OK")


if __name__ == "__main__":
    main()
