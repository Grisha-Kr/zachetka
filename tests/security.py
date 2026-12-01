"""Проверка прав доступа на отдельной временной базе.

Запуск в облачной среде: python3 tests/security.py /путь/к/pocketbase
Используется PocketBase 0.40.3. Сторонние пакеты не нужны.
"""

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import ProxyHandler, Request, build_opener
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]
# Вымышленное изображение размером 1×1.
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNw"
    "aPgPAALDAcBv0mA2AAAAAElFTkSuQmCC"
)
DOCUMENT = "Вымышленный документ".encode()
SETUP_CODE = secrets.token_hex(32)
COLLECTIONS = {
    "institutions": "name",
    "subjects": "name",
    "tasks": "title",
    "sessions": "title",
    "theses": "topic",
    "stages": "title",
    "notes": "text",
    "attachments": "name",
}


def records(collection, record_id=None):
    path = f"/api/collections/{collection}/records"
    return f"{path}/{record_id}" if record_id else path


def file_path(record, filename):
    return f'/api/files/{record["collectionId"]}/{record["id"]}/{filename}'


class Server:
    def __init__(self, base):
        self.base = base
        self.opener = build_opener(ProxyHandler({}))

    def open(self, method, path, *, token=None, data=None, content_type=None, timeout=30):
        headers = {}
        if token:
            headers["Authorization"] = token
        if data is not None:
            if content_type is None:
                content_type = "application/json"
                data = json.dumps(data).encode()
            headers["Content-Type"] = content_type
        return self.opener.open(
            Request(self.base + path, data=data, headers=headers, method=method),
            timeout=timeout,
        )

    def request(self, method, path, expected=200, **options):
        try:
            response = self.open(method, path, **options)
        except HTTPError as error:
            response = error
        with response:
            allowed = (expected,) if isinstance(expected, int) else expected
            if response.status not in allowed:
                route = urlsplit(path).path
                raise AssertionError(f"{method} {route}: получен HTTP {response.status}, ожидался {expected}")
            body = response.read()
            return json.loads(body) if body and response.headers.get_content_type() == "application/json" else body

    def upload(self, method, path, token, fields, file_field, filename, content, mime, expected=200):
        boundary = secrets.token_hex(16)
        parts = [
            (f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n').encode()
            for key, value in fields.items()
        ]
        parts.append(
            (f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; filename="{filename}"'
             f'\r\nContent-Type: {mime}\r\n\r\n').encode()
            + content + f"\r\n--{boundary}--\r\n".encode()
        )
        return self.request(method, path, expected, token=token, data=b"".join(parts),
                            content_type=f"multipart/form-data; boundary={boundary}")


@contextmanager
def temporary_server(binary, *, setup_code=SETUP_CODE, source=ROOT, data_dir=None):
    version = subprocess.check_output([binary, "--version"], text=True).strip()
    if version != "pocketbase version 0.40.3":
        raise RuntimeError("Для этой проверки нужен PocketBase 0.40.3.")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    server = Server(f"http://127.0.0.1:{port}")
    with TemporaryDirectory(prefix="zachetka-security-") as directory:
        path = Path(directory)
        with (path / "server.log").open("w+") as log:
            command = [binary, "serve", "--http", f"127.0.0.1:{port}",
                       "--dir", str(data_dir or path / "pb_data"), "--publicDir", str(source / "pb_public"),
                       "--hooksDir", str(source / "pb_hooks"), "--migrationsDir", str(source / "pb_migrations")]
            environment = {"PATH": os.defpath, "APP_URL": server.base, "APP_TZ_OFFSET": "0",
                           "OWNER_NAME": "Вымышленный оператор", "CONTACT_EMAIL": "contact@example.invalid",
                           "SETUP_CODE": setup_code, "USER_QUOTA_MB": "1"}
            process = subprocess.Popen(command, cwd=path, env=environment, stdout=log, stderr=log)
            try:
                for _ in range(100):
                    if process.poll() is not None:
                        break
                    try:
                        server.request("GET", "/api/health")
                    except URLError:
                        time.sleep(0.1)
                    else:
                        break
                else:
                    raise RuntimeError("PocketBase не успел запуститься.")
                if process.poll() is not None:
                    log.seek(0)
                    raise RuntimeError(f"PocketBase не запустился:\n{log.read()}")
                yield server
            finally:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def parallel(inputs, fn):
    barrier = Barrier(len(inputs))

    def worker(value):
        barrier.wait(timeout=5)
        return fn(value)

    with ThreadPoolExecutor(max_workers=len(inputs)) as pool:
        return list(pool.map(worker, inputs))


def accounts(api):
    setup = api.request("GET", "/api/zachetka/setup")
    assert set(setup) == {"firstRun", "owner", "contact"} and setup["firstRun"]
    password = secrets.token_urlsafe(24)

    def register(name, expected=200, **extra):
        email = f"{name}@example.invalid"
        api.request("POST", records("users"), expected, data={
            "email": email, "name": name, "password": password, "passwordConfirm": password, **extra,
        })
        if expected == 200:
            return api.request("POST", "/api/collections/users/auth-with-password",
                               data={"identity": email, "password": password})

    register("setup-missing", 400)
    register("setup-invalid", 400, setup_code="вымышленный неверный код")
    admin = register("owner", setup_code=SETUP_CODE)
    assert admin["record"]["role"] == "admin"
    assert not api.request("GET", "/api/zachetka/setup")["firstRun"]
    register("no-invite", 400)
    register("invalid-invite", 400, invite="INVALID")
    invite_code = secrets.token_hex(8).upper()
    expired_code = secrets.token_hex(8).upper()
    token = admin["token"]
    invite = api.request("POST", records("invites"), token=token,
                         data={"code": invite_code, "max_uses": 2, "access_period": "7d"})
    api.request("POST", records("invites"), token=token, data={"code": expired_code, "expires": "2000-01-01"})
    register("expired-invite", 400, invite=expired_code)
    register("invalid-password-confirm", 400, invite=invite_code, passwordConfirm="другой пароль")
    assert api.request("GET", records("invites", invite["id"]), token=token)["uses"] == 0
    first = register("first", invite=invite_code.lower())
    second = register("second", invite=invite_code)
    assert first["record"]["role"] == second["record"]["role"] == "user"
    assert first["record"]["access_until"] and second["record"]["access_until"]
    register("used-invite", 400, invite=invite_code)
    assert api.request("GET", records("invites", invite["id"]), token=token)["uses"] == 2
    for actor in (None, first["token"]):
        assert api.request("GET", records("invites"), token=actor)["items"] == []
        api.request("GET", records("invites", invite["id"]), 404, token=actor)
        api.request("POST", records("invites"), 400, token=actor, data={"code": "OTHER"})
    limited = api.request("POST", records("invites"), token=token,
                          data={"code": "TEST-CONCURRENT", "max_uses": 2})

    def simultaneous(index):
        return api.request("POST", records("users"), (200, 400), data={
            "email": f"parallel-{index}@example.invalid", "password": password,
            "passwordConfirm": password, "invite": limited["code"],
        })

    results = parallel(list(range(8)), simultaneous)
    assert sum(result.get("role") == "user" for result in results) == 2, results
    assert api.request("GET", records("invites", limited["id"]), token=token)["uses"] == 2
    print("Начальная настройка, приглашения и параллельная регистрация: пройдено")
    return admin, first, second


def create_fixtures(api, account, label):
    token = account["token"]
    owner = account["record"]["id"]

    def add(collection, **fields):
        return api.request("POST", records(collection), token=token, data={
            "owner": owner, COLLECTIONS[collection]: f"{label} {collection}", **fields,
        })

    inst = add("institutions")
    subject = add("subjects", instId=inst["id"], grade=f"{label} оценка", order=1)
    task = add("tasks", subjectId=subject["id"], body=f"{label} текст задания")
    session = add("sessions", instId=inst["id"],
                  exams=[{"subjectId": subject["id"], "date": "2090-01-01", "place": f"{label} аудитория"}])
    thesis = add("theses", instId=inst["id"])
    stage = add("stages", thesisId=thesis["id"])
    note = add("notes", thesisId=thesis["id"])
    attachment = api.upload("POST", records("attachments"), token,
                            {"owner": owner, "taskId": task["id"], "name": f"{label} документ"},
                            "file", "test.txt", DOCUMENT, "text/plain")
    return {
        "institutions": inst, "subjects": subject, "tasks": task, "sessions": session,
        "theses": thesis, "stages": stage, "notes": note, "attachments": attachment,
    }


def data_access(api, admin, first, second, first_data, second_data):
    for name, field in COLLECTIONS.items():
        first_id = first_data[name]["id"]
        second_id = second_data[name]["id"]
        for actor, own_ids, hidden_id in (
            (None, [], first_id),
            (admin["token"], [], first_id),
            (first["token"], [first_id], second_id),
            (second["token"], [second_id], first_id),
        ):
            items = api.request("GET", records(name), token=actor)["items"]
            assert [item["id"] for item in items] == own_ids, name
            hidden = records(name, hidden_id)
            api.request("GET", hidden, 404, token=actor)
            api.request("PATCH", hidden, 404, token=actor, data={field: "Посторонняя правка"})
            api.request("DELETE", hidden, 404, token=actor)
        assert api.request("GET", records(name, first_id), token=first["token"])[field] == first_data[name][field]

    first_owner = first["record"]["id"]
    api.request("POST", records("institutions"), 400, data={"owner": first_owner, "name": "Запись гостя"})
    api.request("POST", records("institutions"), 400, token=second["token"],
                data={"owner": first_owner, "name": "Чужой владелец"})
    api.request("PATCH", records("institutions", first_data["institutions"]["id"]), 404,
                token=first["token"], data={"owner": second["record"]["id"]})
    api.request("POST", records("subjects"), 400, token=first["token"], data={
        "owner": first_owner, "name": "Предмет", "instId": second_data["institutions"]["id"],
    })
    api.request("PATCH", records("tasks", first_data["tasks"]["id"]), 404, token=first["token"],
                data={"subjectId": second_data["subjects"]["id"]})

    later = api.request("POST", records("subjects"), token=first["token"], data={
        "owner": first_owner, "name": "Второй предмет", "order": 2, "instId": first_data["institutions"]["id"],
    })
    query = urlencode({"filter": "instId.name = 'Первый institutions'", "sort": "-order,instId.name",
                       "expand": "instId,owner"})
    path = records("subjects") + "?" + query
    items = api.request("GET", path, token=first["token"])["items"]
    assert [item["id"] for item in items] == [later["id"], first_data["subjects"]["id"]]
    assert all(item["expand"]["instId"]["id"] == first_data["institutions"]["id"] for item in items)
    for actor in (None, second["token"]):
        assert api.request("GET", path, token=actor)["items"] == []
    print("Восемь коллекций, связанные записи, фильтры, сортировка и права записи: пройдено")


def files_and_profiles(api, admin, first, second, data):
    token = first["token"]
    user_id = first["record"]["id"]
    user_path = records("users", user_id)
    own = api.request("GET", user_path, token=token)
    assert own["email"] == "first@example.invalid"
    for actor in (None, second["token"], admin["token"]):
        api.request("GET", user_path, 404, token=actor)
        assert all(item["id"] != user_id for item in api.request("GET", records("users"), token=actor)["items"])
    api.request("PATCH", user_path, 404, token=second["token"], data={"name": "Чужая правка"})
    api.request("DELETE", user_path, 404, token=second["token"])
    api.request("PATCH", user_path, 404, token=token, data={"role": "admin"})
    api.request("PATCH", user_path, 404, token=token, data={"access_until": "2090-01-01", "suspended": False})
    profile = api.upload("PATCH", user_path, token, {}, "avatar", "avatar.png", PNG, "image/png")
    assert profile["avatar"]

    photo = api.upload("POST", records("attachments"), token,
                       {"owner": user_id, "subjectId": data["subjects"]["id"], "name": "Фото"},
                       "file", "photo.png", PNG, "image/png")
    file_token = api.request("POST", "/api/files/token", token=token)["token"]
    other_token = api.request("POST", "/api/files/token", token=second["token"])["token"]
    owner_query = "?" + urlencode({"token": file_token})
    avatar = file_path(profile, profile["avatar"])
    admin_file_token = api.request("POST", "/api/files/token", token=admin["token"])["token"]
    for actor in (file_token, admin_file_token):
        query = urlencode({"token": actor, "thumb": "96x96"})
        with api.open("GET", avatar + "?" + query) as response:
            assert response.headers["Cache-Control"] == "private, no-store"
            assert response.headers.get_content_type() == "image/png" and response.read()
    for query in ("", "?" + urlencode({"thumb": "96x96"}), "?" + urlencode({"token": other_token})):
        api.request("GET", avatar + query, 404)
    api.request("POST", "/api/files/token", 401)
    for record, content in ((data["attachments"], DOCUMENT), (photo, PNG)):
        path = file_path(record, record["file"])
        assert api.request("GET", path + owner_query) == content
        api.request("GET", path, 404)
        api.request("GET", path + "?" + urlencode({"token": other_token}), 404)
    print("Профили, почта, защищённые вложения и фото во вложениях: пройдено")


def replacement_quota(api, admin, first, data):
    token = first["token"]
    fields = {"owner": first["record"]["id"], "subjectId": data["subjects"]["id"], "name": "Квота"}
    other = api.upload("POST", records("attachments"), token, fields,
                       "file", "other.txt", b"b" * 300_000, "text/plain")
    target = api.upload("POST", records("attachments"), token, fields,
                        "file", "original.txt", b"a" * 400_000, "text/plain")
    path = records("attachments", target["id"])

    def replace(size, expected=200):
        return api.upload("PATCH", path, token, {"size": "1"},
                          "file", "replacement.txt", b"c" * size, "text/plain", expected=expected)

    grown = replace(600_000)
    assert grown["size"] == 600_000
    replace(800_000, 400)
    assert api.request("GET", path, token=token)["file"] == grown["file"]
    assert api.request("PATCH", path, token=token, data={"caption": "Подпись", "size": 1})["size"] == 600_000
    smaller = replace(100_000)
    assert smaller["size"] == 100_000
    assert api.request("POST", "/api/files/token", token=token).get("token")
    admin_users = api.request("GET", "/api/zachetka/admin/users", token=admin["token"])["users"]
    actual = sum(record["size"] for record in api.request("GET", records("attachments"), token=token)["items"])
    assert next(user["files_size"] for user in admin_users if user["id"] == fields["owner"]) == actual
    api.request("DELETE", path, 204, token=token)
    api.request("DELETE", records("attachments", other["id"]), 204, token=token)
    print("Лимит места, замена файла и подсчёт объёма: пройдено")


def timed_access(api, admin, first, data):
    token = first["token"]
    uid = first["record"]["id"]
    path = "/api/zachetka/admin/access"
    admin_users = "/api/zachetka/admin/users"
    api.request("GET", "/api/zachetka/access", 401)
    api.request("GET", admin_users, 401)
    api.request("GET", admin_users, 403, token=token)
    api.request("POST", path, 403, token=token, data={"action": "unlimited", "user": uid})
    listed = api.request("GET", admin_users, token=admin["token"])["users"]
    assert any(user["id"] == uid and user["email"] == "first@example.invalid" for user in listed)
    api.request("GET", records("access_log"), 403, token=admin["token"])
    api.request("GET", "/api/collections", 403, token=admin["token"])
    today = api.request("GET", "/api/zachetka/access", token=token)["today"]
    api.request("POST", path, token=admin["token"], data={"action": "set", "user": uid, "date": today})
    assert api.request("GET", "/api/zachetka/access", token=token)["active"]
    attachment = data["attachments"]
    download = file_path(attachment, attachment["file"])
    for action, reason in (("suspend", "suspended"), ("set", "expired")):
        api.request("POST", path, token=admin["token"], data={"action": action, "user": uid, "date": "2000-01-01"})
        state = api.request("GET", "/api/zachetka/access", token=token)
        assert state["reason"] == reason and not state["active"]
        for name, record in data.items():
            entry = records(name, record["id"])
            assert api.request("GET", entry, token=token)["id"] == record["id"]
            api.request("PATCH", entry, 403, token=token, data={COLLECTIONS[name]: "Правка"})
            api.request("DELETE", entry, 403, token=token)
        api.request("POST", records("institutions"), 403, token=token, data={"owner": uid, "name": "Нет доступа"})
        api.request("PATCH", records("users", uid), token=token, data={"name": "Вымышленное имя"})
        file_token = api.request("POST", "/api/files/token", token=token)["token"]
        assert api.request("GET", download + "?" + urlencode({"token": file_token})) == DOCUMENT
    print("Права администратора, пауза и окончание срока доступа: пройдено")


def event(stream):
    name = None
    while line := stream.readline():
        if line.startswith(b"event:"):
            name = line.partition(b":")[2].strip().decode()
        if line.startswith(b"data:"):
            return name, json.loads(line.partition(b":")[2])
    raise AssertionError("Поток подписки неожиданно закрыт")


def realtime(api, first, second, first_data, second_data):
    a_id = first_data["tasks"]["id"]
    b_id = second_data["tasks"]["id"]
    subscriptions = ["tasks/*", f"tasks/{a_id}", f"tasks/{b_id}"]
    with ExitStack() as stack:
        streams = {}
        for label, token in (("guest", None), ("first", first["token"]), ("second", second["token"])):
            stream = stack.enter_context(api.open("GET", "/api/realtime", timeout=2))
            name, connected = event(stream)
            assert name == "PB_CONNECT"
            api.request("POST", "/api/realtime", 204, token=token, data={
                "clientId": connected["clientId"], "subscriptions": subscriptions,
            })
            streams[label] = stream
        for account, task_id in ((first, a_id), (second, b_id)):
            api.request("PATCH", records("tasks", task_id), token=account["token"], data={"status": "done"})
        for label, task_id in (("guest", None), ("first", a_id), ("second", b_id)):
            received = set()
            while True:
                try:
                    name, notification = event(streams[label])
                except TimeoutError:
                    break
                assert notification["record"]["id"] == task_id, label
                assert notification["action"] == "update"
                received.add(name)
            assert received == ({"tasks/*", f"tasks/{task_id}"} if task_id else set()), label
    print("Подписки на коллекцию и отдельную запись: пройдено")


def ai_access(api, admin, first, second, first_data, second_data):
    token = first["token"]
    other = second["token"]
    redirect_uri = "http://127.0.0.1/callback"
    resource = api.base + "/mcp"
    assert api.request("GET", "/.well-known/oauth-protected-resource")["resource"] == resource
    client = api.request("POST", "/oauth/register", 201, data={
        "client_name": "Вымышленный помощник", "redirect_uris": [redirect_uri],
    })
    verifier = secrets.token_urlsafe(48)
    params = {
        "client_id": client["client_id"], "redirect_uri": redirect_uri, "response_type": "code",
        "code_challenge": base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("="),
        "code_challenge_method": "S256", "resource": resource, "state": secrets.token_hex(8),
    }
    assert "Подключение нейросети".encode() in api.request("GET", "/oauth/authorize?" + urlencode(params))
    api.request("POST", "/oauth/approve", 401, data=params)
    approval = api.request("POST", "/oauth/approve", token=token, data=params)
    callback = parse_qs(urlsplit(approval["redirect"]).query)
    assert callback["state"] == [params["state"]]
    exchange = {"grant_type": "authorization_code", "client_id": client["client_id"],
                "code": callback["code"][0], "redirect_uri": redirect_uri, "code_verifier": verifier}
    invalid = api.request("POST", "/oauth/token", 400, data={**exchange, "code_verifier": "invalid"})
    assert invalid["error"] == "invalid_grant"

    def one_token_response(body):
        results = parallel(list(range(8)), lambda _: api.request(
            "POST", "/oauth/token", (200, 400), data=urlencode(body).encode(),
            content_type="application/x-www-form-urlencoded",
        ))
        issued = [result for result in results if "access_token" in result]
        assert len(issued) == 1, results
        assert sum(result.get("error") == "invalid_grant" for result in results) == 7
        return issued[0]

    connection = one_token_response(exchange)
    api.request("POST", "/oauth/token", 400, data=exchange)

    def mcp(access_token, method, parameters=None, expected=200):
        return api.request("POST", "/mcp", expected,
                           token=f"Bearer {access_token}" if access_token else None,
                           data={"jsonrpc": "2.0", "id": 1, "method": method, "params": parameters or {}})

    mcp(None, "initialize", expected=401)
    mcp(token, "initialize", expected=401)
    access_token = connection["access_token"]
    assert mcp(access_token, "initialize")["result"]["serverInfo"]["name"] == "zachetka"
    tools = mcp(access_token, "tools/list")["result"]["tools"]
    assert all(not tool["name"].startswith("delete") for tool in tools)

    def tool(name, **arguments):
        return mcp(access_token, "tools/call", {"name": name, "arguments": arguments})["result"]

    thesis = tool("get_thesis")["content"][0]["text"]
    assert first_data["notes"]["text"] in thesis and second_data["notes"]["text"] not in thesis
    assert tool("update_task", task_id=first_data["tasks"]["id"], status="done")["isError"]  # Срок уже истёк.
    api.request("POST", "/api/zachetka/admin/access", token=admin["token"],
                data={"action": "unlimited", "user": first["record"]["id"]})
    assert tool("update_task", task_id=second_data["tasks"]["id"], status="done")["isError"]
    assert not tool("update_task", task_id=first_data["tasks"]["id"], status="done").get("isError")

    grants = api.request("GET", records("ai_grants"), token=token)["items"]
    assert len(grants) == 1 and not {"access_hash", "refresh_hash"}.intersection(grants[0])
    grant = records("ai_grants", grants[0]["id"])
    for actor in (None, other):
        assert api.request("GET", records("ai_grants"), token=actor)["items"] == []
        api.request("GET", grant, 404, token=actor)
        api.request("DELETE", grant, 404, token=actor)
    for collection in ("ai_clients", "ai_codes"):
        api.request("GET", records(collection), 403, token=token)
    refresh = {"grant_type": "refresh_token", "client_id": client["client_id"],
               "refresh_token": connection["refresh_token"]}
    new_connection = one_token_response(refresh)
    api.request("POST", "/oauth/token", 400, data=refresh)
    mcp(access_token, "initialize", expected=401)
    approval = api.request("POST", "/oauth/approve", token=token, data=params)
    new_code = parse_qs(urlsplit(approval["redirect"]).query)["code"][0]
    reconnected = api.request("POST", "/oauth/token", data={**exchange, "code": new_code})
    mcp(new_connection["access_token"], "initialize", expected=401)
    mcp(reconnected["access_token"], "initialize")
    grants = api.request("GET", records("ai_grants"), token=token)["items"]
    assert len(grants) == 1
    api.request("DELETE", records("ai_grants", grants[0]["id"]), 204, token=token)
    mcp(reconnected["access_token"], "initialize", expected=401)
    print("OAuth, доступ помощника к данным, продление и отзыв подключения: пройдено")


def setup_lock(api, configured):
    password = secrets.token_urlsafe(24)
    payload = {"email": "new-owner@example.invalid", "password": password, "passwordConfirm": password,
               "setup_code": SETUP_CODE}
    if not configured:
        api.request("POST", records("users"), 400, data=payload)
        return
    results = parallel(list(range(6)), lambda i: api.request("POST", records("users"), (200, 400), data={
        **payload, "email": f"owner-{i}@example.invalid",
    }))
    owners = [i for i, record in enumerate(results) if record.get("role") == "admin"]
    assert len(owners) == 1, results
    account = api.request("POST", "/api/collections/users/auth-with-password",
                          data={"identity": f"owner-{owners[0]}@example.invalid", "password": password})
    api.request("DELETE", records("users", account["record"]["id"]), 204, token=account["token"])
    assert not api.request("GET", "/api/zachetka/setup")["firstRun"]
    api.request("POST", records("users"), 400, data=payload)


def example_docx():
    types = "http://schemas.openxmlformats.org/package/2006/content-types"
    package = "http://schemas.openxmlformats.org/package/2006/relationships"
    rels = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    word = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", f"""
<Types xmlns="{types}">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="png" ContentType="image/png"/>
  <Override PartName="/word/document.xml"
    ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
</Types>""")
        archive.writestr("_rels/.rels", f"""
<Relationships xmlns="{package}">
  <Relationship Id="document" Type="{rels}/officeDocument" Target="word/document.xml"/>
</Relationships>""")
        archive.writestr("word/_rels/document.xml.rels", f"""
<Relationships xmlns="{package}">
  <Relationship Id="web" Type="{rels}/hyperlink" Target="https://example.invalid/fixture" TargetMode="External"/>
  <Relationship Id="ftp" Type="{rels}/hyperlink" Target="ftp://example.invalid/fixture" TargetMode="External"/>
  <Relationship Id="photo" Type="{rels}/image" Target="media/photo.png"/>
</Relationships>""")
        archive.writestr("word/document.xml", f"""
<w:document xmlns:w="{word}" xmlns:r="{rels}" xmlns:v="urn:schemas-microsoft-com:vml">
  <w:body>
    <w:p><w:r><w:rPr><w:b/></w:rPr><w:t>Проверка документа</w:t></w:r></w:p>
    <w:p><w:hyperlink r:id="web"><w:r><w:t>Веб-ссылка</w:t></w:r></w:hyperlink></w:p>
    <w:p><w:hyperlink r:id="ftp"><w:r><w:t>Ссылка FTP</w:t></w:r></w:hyperlink></w:p>
    <w:tbl><w:tr><w:tc><w:p><w:r><w:t>Ячейка</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
    <w:p><w:r><w:pict><v:shape><v:imagedata r:id="photo"/></v:shape></w:pict></w:r></w:p>
  </w:body>
</w:document>""")
        archive.writestr("word/media/photo.png", PNG)
    return buffer.getvalue()


def browser_previews(api, first, data, chromium):
    from playwright.sync_api import expect, sync_playwright

    task = data["tasks"]["id"]
    document = api.upload("POST", records("attachments"), first["token"],
                          {"owner": first["record"]["id"], "taskId": task, "name": "Проверка.docx"},
                          "file", "test.docx", example_docx(),
                          "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chromium)
        page = browser.new_page(service_workers="block")
        outside = []
        page.on("request", lambda request: outside.append(request.url) if "example.invalid" in request.url else None)
        page.add_init_script("localStorage.setItem('pocketbase_auth', " + json.dumps(json.dumps(first)) + ");")
        # Имитируем уже открытую вкладку с предыдущим номером версии.
        html = (ROOT / "pb_public" / "index.html").read_text()
        version = re.search(r"/app\.js\?v=(\d+)", html)
        old_html = html.replace(version[0], f"/app.js?v={int(version[1]) - 1}")
        page.route(api.base + "/", lambda route: route.fulfill(
            content_type="text/html; charset=utf-8", body=old_html
        ))
        page.goto(api.base + "/")
        expect(page.locator("#me-ava img")).to_be_visible(timeout=10_000)
        page.locator('button[data-tab="tasks"]').click()
        page.locator(f'button[data-act="task"][data-id="{task}"]').first.click()
        page.locator(f'button.fname[data-key="{document["id"]}"]').click()
        view = page.locator("#v-body .doc-view")
        expect(view.locator("strong")).to_have_text("Проверка документа")
        expect(view.locator("td")).to_have_text("Ячейка")
        expect(view.get_by_text("Веб-ссылка")).to_have_attribute("rel", "noopener noreferrer")
        assert view.get_by_text("Ссылка FTP").get_attribute("href") is None
        image = view.locator("img")
        expect(image).to_be_visible()
        assert image.evaluate("el => el.naturalWidth") == 1
        assert outside == []
        page.locator("#v-close").click()
        # Закрываем форму задания, чтобы проверить появление плашки поверх страницы.
        page.keyboard.press("Escape")
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        expect(page.locator("#update-bar")).to_be_visible()
        browser.close()
    print("Chromium: фото профиля, безопасный просмотр DOCX и плашка обновления: пройдено")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path, help="исполняемый файл PocketBase 0.40.3")
    parser.add_argument("--chromium", help="исполняемый файл Chromium для проверки интерфейса через Playwright")
    args = parser.parse_args()
    binary = args.binary.resolve(strict=True)
    with temporary_server(binary, setup_code="") as api:
        setup_lock(api, False)
    with temporary_server(binary) as api:
        setup_lock(api, True)
    print("Блокировка настройки без кода и после его использования: пройдено")
    with temporary_server(binary) as api:
        admin, first, second = accounts(api)
        first_data = create_fixtures(api, first, "Первый")
        second_data = create_fixtures(api, second, "Второй")
        data_access(api, admin, first, second, first_data, second_data)
        files_and_profiles(api, admin, first, second, first_data)
        replacement_quota(api, admin, first, first_data)
        if args.chromium:
            browser_previews(api, first, first_data, args.chromium)
        realtime(api, first, second, first_data, second_data)
        timed_access(api, admin, first, first_data)
        ai_access(api, admin, first, second, first_data, second_data)


if __name__ == "__main__":
    main()
