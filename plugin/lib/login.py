"""Вход плагина MAG через браузер: один на компьютер для Claude Code, Codex, файлов и автоматических ответов.

  login.py          — открыть браузер, войти рабочим Google и разрешить доступ
  login.py headers  — заголовок входа для Claude Code (headersHelper)

Вход хранится в login.json, файл читает только владелец компьютера. Токен уходит только на GATEWAY.
Локальный хаб (http://localhost или 127.0.0.1, AUTH_MODE=dev) работает без входа."""
from contextlib import contextmanager
import base64
import fcntl
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

GATEWAY = "https://mag-chat-274660378052.europe-west1.run.app"
PANEL = "https://dash.magcore.fyi"
CLIENT = "mag-plugin"
URL = os.environ.get("MAG_HUB_URL") or GATEWAY + "/mcp"
LOCAL = re.compile(r"http://(?:localhost|127\.0\.0\.1)(?::\d{1,5})?(?:/[^@]*)?")
STATE = Path(os.environ.get("MAG_STATE_DIR") or Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "mag")
WAIT_S = 300


class NeedLogin(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise urllib.error.URLError("перенаправление отклонено")


@contextmanager
def locked():
    """Claude Code, Codex и загрузка файлов обновляют один вход по очереди."""
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(STATE / "login.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def load():
    try:
        saved = json.loads((STATE / "login.json").read_text())
        return saved if isinstance(saved, dict) and saved.get("refresh") else None
    except (OSError, ValueError):
        return None


def save(data):
    draft = STATE / f"login.{secrets.token_hex(8)}"
    fd = os.open(draft, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as out:
        json.dump(data, out)
    os.replace(draft, STATE / "login.json")


def exchange(**form):
    request = urllib.request.Request(GATEWAY + "/oauth/token", method="POST",
                                     data=urllib.parse.urlencode({"client_id": CLIENT, **form}).encode(),
                                     headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"})
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=25) as response:
            got = json.load(response)
    except urllib.error.HTTPError as error:
        with error:
            if error.code == 400:
                raise NeedLogin from None
            raise
    return {"access": got["access_token"], "refresh": got.get("refresh_token") or form["refresh_token"], "until": time.time() + got["expires_in"]}


def token(rejected=None):
    """Действующий токен. rejected — токен, который сервер только что отклонил."""
    with locked():
        saved = load()
        if not saved:
            raise NeedLogin
        if saved["until"] < time.time() + 300 or saved["access"] == rejected:
            try:
                saved = exchange(grant_type="refresh_token", refresh_token=saved["refresh"])
            except NeedLogin:
                (STATE / "login.json").unlink(missing_ok=True)
                raise
            save(saved)
        return saved["access"]


def headers(url, rejected=None):
    if LOCAL.fullmatch(url):
        return {}
    if url != GATEWAY + "/mcp" and url != GATEWAY + "/dam/grant":
        raise ValueError("незнакомый адрес хаба MAG")
    return {"Authorization": "Bearer " + token(rejected)}


def current():
    """Действует ли сохранённый вход: спрашивает сервер, а не файл."""
    saved = load()
    if not saved:
        return False
    try:
        token(saved["access"])
        return True
    except NeedLogin:
        return False


def login(show=print):
    """Открывает браузер и ждёт согласия до пяти минут. Если вход на этом компьютере действует, второй не создаёт."""
    if current():
        return
    verifier, state, got = secrets.token_urlsafe(48), secrets.token_urlsafe(24), {}

    class Callback(BaseHTTPRequestHandler):
        timeout = 5

        def do_GET(self):
            path, _, query = self.path.partition("?")
            answer = dict(urllib.parse.parse_qsl(query))
            mine = path == "/callback" and secrets.compare_digest(answer.get("state", "").encode(), state.encode())
            if mine:
                got.update(answer)
            page = "<!doctype html><meta charset=utf-8><title>MAG</title><p>" + (
                ("Готово. Вернитесь в приложение." if "code" in answer else "Вход отменён.") if mine else "Нет такой страницы.")
            self.send_response(200 if mine else 404)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(page.encode())

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Callback) as server:
        redirect = f"http://127.0.0.1:{server.server_port}/callback"
        link = PANEL + "/chat/authorize?" + urllib.parse.urlencode({
            "client_id": CLIENT, "redirect_uri": redirect, "response_type": "code", "state": state, "code_challenge_method": "S256",
            "code_challenge": base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()})
        show("Войдите в браузере рабочим аккаунтом Google. Если страница не открылась, откройте ссылку сами:\n" + link)
        threading.Thread(target=webbrowser.open, args=(link,), daemon=True).start()  # браузер в терминале не завершается сразу
        server.timeout, end = 1, time.monotonic() + WAIT_S
        while not got and time.monotonic() < end:
            server.handle_request()
    if "code" not in got:
        raise NeedLogin
    fresh = exchange(grant_type="authorization_code", code=got["code"], redirect_uri=redirect, code_verifier=verifier)
    with locked():
        save(fresh)


def main():
    try:
        if sys.argv[1:] == ["headers"]:
            print(json.dumps(headers(URL)))
        else:
            login(lambda text: print(text, flush=True))
            print("Вход в MAG действует. Начните новую сессию.")
    except NeedLogin:
        sys.exit("mag: вход не выполнен. Попросите «Войди в MAG» или повторите команду входа.")
    except (OSError, ValueError, KeyError) as error:
        sys.exit(f"mag: не удалось войти ({type(error).__name__}). Проверьте сеть и повторите.")
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
