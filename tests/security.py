"""Проверка прав доступа на отдельной временной базе.

Запуск в облачной среде: python3 tests/security.py /путь/к/pocketbase
Используется PocketBase 0.40.3. Сторонние пакеты не нужны.
"""

import base64
import hashlib
import json
import os
import secrets
import socket
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import ProxyHandler, Request, build_opener


ROOT = Path(__file__).resolve().parents[1]
# Вымышленное изображение размером 1×1.
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
    "/x8AAwMCAO+aezsAAAAASUVORK5CYII="
)
DOCUMENT = "Вымышленный документ".encode()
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

    def open(self, method, path, *, token=None, data=None, content_type=None, timeout=5):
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

    def upload(self, method, path, token, fields, file_field, filename, content, mime):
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
        return self.request(method, path, token=token, data=b"".join(parts),
                            content_type=f"multipart/form-data; boundary={boundary}")


@contextmanager
def temporary_server(binary):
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
                       "--dir", str(path / "pb_data"), "--publicDir", str(ROOT / "pb_public"),
                       "--hooksDir", str(ROOT / "pb_hooks"),
                       "--migrationsDir", str(ROOT / "pb_migrations")]
            environment = {"PATH": os.defpath, "APP_URL": server.base, "APP_TZ_OFFSET": "0",
                           "OWNER_NAME": "Вымышленный оператор", "CONTACT_EMAIL": "contact@example.invalid"}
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

    admin = register("owner")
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
    print("Регистрация, приглашения и назначение ролей: пройдено")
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
    assert api.request("GET", file_path(profile, profile["avatar"]) + owner_query) == PNG
    api.request("POST", "/api/files/token", 401)
    for record, content in ((data["attachments"], DOCUMENT), (photo, PNG)):
        path = file_path(record, record["file"])
        assert api.request("GET", path + owner_query) == content
        api.request("GET", path, 404)
        api.request("GET", path + "?" + urlencode({"token": other_token}), 404)
    print("Профили, почта, защищённые вложения и фото во вложениях: пройдено")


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
    connection = api.request("POST", "/oauth/token", data=exchange)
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
    new_connection = api.request("POST", "/oauth/token", data=refresh)
    api.request("POST", "/oauth/token", 400, data=refresh)
    mcp(access_token, "initialize", expected=401)
    api.request("DELETE", grant, 204, token=token)
    mcp(new_connection["access_token"], "initialize", expected=401)
    print("OAuth, доступ помощника к данным, продление и отзыв подключения: пройдено")


def main():
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    binary = Path(sys.argv[1]).resolve(strict=True)
    with temporary_server(binary) as api:
        admin, first, second = accounts(api)
        first_data = create_fixtures(api, first, "Первый")
        second_data = create_fixtures(api, second, "Второй")
        data_access(api, admin, first, second, first_data, second_data)
        files_and_profiles(api, admin, first, second, first_data)
        realtime(api, first, second, first_data, second_data)
        timed_access(api, admin, first, first_data)
        ai_access(api, admin, first, second, first_data, second_data)


if __name__ == "__main__":
    main()
