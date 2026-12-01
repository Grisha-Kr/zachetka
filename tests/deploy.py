"""Проверка обновления на синтетической базе с настоящими Git, tar и PocketBase.

Запуск: python3 tests/deploy.py /путь/к/pocketbase
Служба systemd и проверка её запуска моделируются в отдельном временном каталоге.
Перед и после обновления база проверяется запущенным PocketBase на 127.0.0.1.
"""

import fcntl
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlencode
from zipfile import ZipFile

from security import DOCUMENT, PNG, ROOT, records, file_path, temporary_server


LEGACY = ("1760000000_init.js", "1761100000_subject_files.js",
          "1761200000_ai_access.js", "1761300000_access.js")
OWNER = "legacy@example.invalid"
PASSWORD = secrets.token_urlsafe(24)
DAILY = "daily-synthetic.zip"


def command(*args, expected=0, **options):
    result = subprocess.run(args, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **options)
    assert result.returncode == expected, result.stdout
    return result.stdout.strip()


def git(src, *args):
    return command("git", "-C", src, *args)


def commit(src, title):
    git(src, "add", ".")
    git(src, "commit", "-m", title)
    return git(src, "rev-parse", "HEAD")


def wrappers(directory):
    scripts = {
        "id": 'if [ "$1" = -u ]; then echo 0; else exit 2; fi',
        "chgrp": '[ "$1" = zachetka ] && test -d "$2"',
        "runuser": '''
[ "$1 $2 $3" = "-u zachetka --" ] || exit 2
shift 3
exec "$@"
''',
        "systemctl": '''
case "$1" in
  stop) echo stop >> "$TEST_STATE/log"; rm -f "$TEST_STATE/active" ;;
  start) echo start >> "$TEST_STATE/log"; touch "$TEST_STATE/active" ;;
  is-active) test -f "$TEST_STATE/active" ;;
  *) exit 2 ;;
esac
''',
        "journalctl": 'echo "Журнал тестовой службы"',
        "curl": '''
[ -f "$TEST_STATE/active" ] || exit 1
[ ! -f "$TEST_SRC/fail-start.txt" ]
''',
        "sleep": ':',
        "tar": '''
if [ "$1" = -czf ] || [ "$1" = --exclude=pb_data/backups ]; then
  case "${SIMULATE:-}" in
    copy-error) printf partial > "$3"; exit 2 ;;
    corrupt) printf invalid > "$3"; exit 0 ;;
  esac
fi
exec /usr/bin/tar "$@"
''',
        "df": '''
if [ "${SIMULATE:-}" = space ]; then
  printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\nfixture 100 99 1 99%% /\n'
  exit 0
fi
exec /usr/bin/df "$@"
''',
    }
    directory.mkdir()
    for name, script in scripts.items():
        path = directory / name
        path.write_text("#!/bin/sh\nset -eu\n" + script + "\n")
        path.chmod(0o755)


def credentials(api, collection="users", email=OWNER):
    return api.request("POST", f"/api/collections/{collection}/auth-with-password",
                       data={"identity": email, "password": PASSWORD})


def seed(binary, source, data):
    panel = "test-panel@example.invalid"
    command(binary, "superuser", "upsert", panel, PASSWORD, "--dir", data)
    with temporary_server(binary, source=source, data_dir=data) as api:
        superuser = credentials(api, "_superusers", panel)["token"]
        profile = api.request("POST", records("users"), token=superuser, data={
            "email": OWNER, "password": PASSWORD, "passwordConfirm": PASSWORD, "role": "admin",
        })
        owner = profile["id"]
        token = credentials(api)["token"]
        profile = api.upload("PATCH", records("users", owner), token, {},
                             "avatar", "photo.png", PNG, "image/png")
        attachment = api.upload("POST", records("attachments"), token, {"owner": owner, "size": 1},
                                "file", "test.txt", DOCUMENT, "text/plain")
        api.request("POST", records("institutions"), token=token, data={"owner": owner, "name": "До обновления"})
    (data / "backups").mkdir(exist_ok=True)
    with ZipFile(data / "backups" / DAILY, "w") as daily:
        daily.writestr("fixture.txt", "Синтетическая ежедневная копия")
    return profile, attachment


def check_database(binary, source, data, profile, attachment, *, updated):
    with sqlite3.connect(data / "data.db") as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("SELECT size FROM attachments WHERE id = ?", (attachment["id"],)).fetchone() == (
            len(DOCUMENT) if updated else 1,
        )
        if updated:
            assert db.execute("SELECT completed FROM zachetka_setup").fetchone() == (1,)
    with temporary_server(binary, source=source, data_dir=data, setup_code="") as api:
        account = credentials(api)
        assert account["record"]["id"] == profile["id"] and account["record"]["role"] == "admin"
        token = account["token"]
        assert api.request("GET", records("institutions"), token=token)["items"][0]["name"] == "До обновления"
        file_token = api.request("POST", "/api/files/token", token=token)["token"]
        query = "?" + urlencode({"token": file_token})
        avatar = file_path(profile, profile["avatar"])
        assert api.request("GET", avatar + query) == PNG
        if updated:
            api.request("GET", avatar, 404)
        assert api.request("GET", file_path(attachment, attachment["file"]) + query) == DOCUMENT


def main():
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    binary = Path(sys.argv[1]).resolve(strict=True)
    with TemporaryDirectory(prefix="zachetka-deploy-") as temporary:
        root = Path(temporary)
        upstream = root / "upstream"
        upstream.mkdir()
        git(upstream, "init", "-b", "main")
        git(upstream, "config", "user.name", "Тест")
        git(upstream, "config", "user.email", "deploy@example.invalid")
        for folder in ("pb_migrations", "pb_hooks", "pb_public"):
            (upstream / folder).mkdir()
        for filename in LEGACY:
            shutil.copyfile(ROOT / "pb_migrations" / filename, upstream / "pb_migrations" / filename)
        legacy = commit(upstream, "Схема до обновления")
        app = root / "app"
        app.mkdir()
        src = app / "src"
        command("git", "clone", "--depth", "1", upstream.as_uri(), src)
        data = app / "pb_data"
        (app / "pocketbase").symlink_to(binary)
        profile, attachment = seed(binary, src, data)
        daily = (data / "backups" / DAILY).read_bytes()

        backups = root / "archives"
        backups.mkdir()
        script = root / "update.sh"
        script.write_text((ROOT / "deploy/update.sh").read_text()
                          .replace("APP=/opt/zachetka\n", f"APP={app}\n")
                          .replace("BACKUPS=/var/backups/zachetka-updates\n", f"BACKUPS={backups}\n"))
        bin_dir = root / "bin"
        wrappers(bin_dir)
        state = root / "state"
        state.mkdir()
        (state / "active").touch()
        env = {**os.environ, "PATH": f"{bin_dir}:{os.defpath}", "TEST_STATE": str(state), "TEST_SRC": str(src)}

        for filename in ("deploy", "pb_hooks", "pb_migrations"):
            shutil.copytree(ROOT / filename, upstream / filename, dirs_exist_ok=True)
        updated = commit(upstream, "Исправления приложения")

        def update(mode="", expected=0):
            return command("bash", script, expected=expected, env={**env, "SIMULATE": mode})

        def assert_live(revision):
            assert git(src, "rev-parse", "HEAD") == revision
            assert (data / "backups" / DAILY).read_bytes() == daily
            assert (state / "active").exists()
            assert not (backups / "in-progress").exists()

        # Блокировка и проверка места срабатывают до остановки.
        with (backups / "update.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            assert "другое обновление" in update(expected=1)
        assert "мало свободного места" in update("space", expected=1)
        assert not (state / "log").exists()
        for failure, status in (("copy-error", 2), ("corrupt", 1)):
            assert "Прежняя версия приложения снова работает" in update(failure, expected=status)
            assert_live(legacy)
            assert not list(backups.glob("update-*"))
        print("Блокировка, нехватка места, ошибка записи и проверка архива: пройдено")

        assert "Копия проверена" in update()
        assert_live(updated)
        archives = list(backups.glob("update-*"))
        assert len(archives) == 1
        snapshot = archives[0]
        assert (snapshot / "revision").read_text().strip() == legacy
        assert (snapshot / "pocketbase-version").read_text().strip() == "pocketbase version 0.40.3"
        check_database(binary, src, data, profile, attachment, updated=True)
        print("Обновление существующей базы, вход, фото и вложение: пройдено")

        restored = root / "restored"
        restored.mkdir()
        with tarfile.open(snapshot / "data.tar.gz") as archive:
            assert "pb_data/backups" not in archive.getnames()
            archive.extractall(restored, filter="data")
        old_src = root / "old_src"
        command("git", "clone", upstream, old_src)
        git(old_src, "checkout", "--detach", legacy)
        check_database(binary, old_src, restored / "pb_data", profile, attachment, updated=False)
        print("Восстановление исходной версии и архива на отдельной базе: пройдено")

        invalid_migration = upstream / "pb_migrations" / "1761500000_test_failure.js"
        invalid_migration.write_text('migrate(() => { throw new Error("Сбой тестовой миграции"); });\n')
        commit(upstream, "Тест ошибки миграции")
        assert "Сбой тестовой миграции" in update(expected=1)
        assert_live(updated)
        invalid_migration.unlink()
        (upstream / "fail-start.txt").touch()
        commit(upstream, "Тест ошибки проверки запуска")
        assert "новая версия не прошла проверку запуска" in update(expected=1)
        assert_live(updated)
        assert len(list(app.glob(".update-data.*/failed/data.db"))) == 1
        check_database(binary, src, data, profile, attachment, updated=True)
        print("Откат после ошибки миграции и неудачного запуска: пройдено")

        (upstream / "fail-start.txt").unlink()
        commit(upstream, "Исправление тестового запуска")
        for index in range(5):
            shutil.copytree(snapshot, backups / f"update-20000101T00000{index}Z-fixture0")
        (backups / "unrelated.zip").touch()
        assert "Готово" in update()
        assert len(list(backups.glob("update-*"))) == 5
        assert (backups / "unrelated.zip").exists()
        assert (data / "backups" / DAILY).read_bytes() == daily
        assert "Установлена последняя версия" in update()
        print("Хранение пяти копий обновления и сохранность ежедневных копий: пройдено")


if __name__ == "__main__":
    main()
