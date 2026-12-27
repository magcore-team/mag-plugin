"""Вызовы хаба MAG из локального модуля: инструменты /mcp и разрешение на передачу файлов. Вход — login.py."""
import json
import re
import threading
import time
import urllib.error
import urllib.request

import login

MEDIA = "https://media.magcore.fyi"
LOCAL = re.compile(r"http://(?:localhost|127\.0\.0\.1)(?::\d{1,5})?")

LOGIN = "Вход для больших файлов не выполнен или истёк. Предложи человеку войти и вызови local_login."


class Refused(Exception):
    """Отказ, текст которого можно показать человеку как есть."""

    def __init__(self, text, status=0, code=""):
        super().__init__(text)
        self.status, self.code = status, code


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise urllib.error.URLError("перенаправление отклонено")


class Hub:
    def __init__(self, url=None):
        self.url = url or login.URL
        self.opener = urllib.request.build_opener(NoRedirect)

    def headers(self, url=None, rejected=None):
        try:
            return login.headers(url or self.url, rejected)
        except login.NeedLogin:
            raise Refused(LOGIN, 401) from None
        except login.OtherAccount:
            raise Refused("Вход для файлов сменили во время работы. Она остановлена, повтори вызов.", 401) from None
        except OSError:
            raise Refused("Нет связи с хабом MAG. Повторите позже.") from None
        except ValueError:
            raise Refused("Проверьте адрес хаба.") from None

    def post(self, url, body, timeout=60, rejected=None):
        auth = self.headers(url, rejected)
        request = urllib.request.Request(url, data=json.dumps(body, ensure_ascii=False).encode(), method="POST",
                                         headers={**auth, "Content-Type": "application/json", "Accept": "application/json"})
        try:
            with self.opener.open(request, timeout=timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            with error:
                try:
                    text = json.load(error).get("error")
                except Exception:
                    text = None
            # 401 — отказ до выполнения: вход мог обновить соседний клиент, повтор ничего не дублирует.
            if error.code == 401 and auth and not rejected:
                return self.post(url, body, timeout, auth["Authorization"][7:])
            if error.code == 401 or not isinstance(text, str) or text == "invalid_request":  # /mcp описывает отказ объектом
                text = {401: LOGIN, 403: "Нет доступа к MAG. Доступ выдаёт владелец или администратор.",
                        413: "Слишком большой запрос."}.get(error.code, "Хаб MAG недоступен. Повторите позже.")
            raise Refused(text, error.code) from None
        except (OSError, ValueError):
            raise Refused("Нет связи с хабом MAG. Повторите позже.") from None

    def tool(self, name, args, raw=False):
        reply = self.post(self.url, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
        if "error" in reply:
            raise Refused("В хабе MAG нет этого действия. Каталог DAM ещё не включён или плагин новее хаба.")
        result = reply.get("result") or {}
        text = "".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")
        if result.get("isError"):
            raise Refused(text or "Ошибка MAG.")
        return text if raw else json.loads(text)

    def has(self, name):
        """Есть ли действие у хаба. Отказ связи — исключение, а не «нет»."""
        reply = self.post(self.url, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, 20)
        return any(t.get("name") == name for t in (reply.get("result") or {}).get("tools", []))

    def grant(self, **claims):
        reply = self.post(re.sub(r"/mcp$", "/dam/grant", self.url), claims)
        origin = str(reply.get("url", ""))
        # Содержимое файлов уходит только в Media MAG; локальный адрес допустим лишь вместе с локальным хабом.
        if origin != MEDIA and not (LOCAL.fullmatch(origin) and LOCAL.match(self.url)):
            raise Refused("Хаб вернул незнакомый адрес хранилища. Передача остановлена.")
        return origin, reply["grant"]


class Dam:
    """Запросы к хранилищу по разрешению хаба. Разрешение живёт 15 минут, поэтому обновляется по ходу передачи."""

    def __init__(self, hub, **claims):
        self.hub, self.claims = hub, claims
        self.lock = threading.Lock()
        self.base, self.token, self.until = "", "", 0

    def access(self):
        with self.lock:
            if self.until < time.monotonic():
                self.base, self.token = self.hub.grant(**self.claims)
                self.until = time.monotonic() + 600
            return self.base, self.token

    def open(self, method, path, body=None, headers=None, timeout=120):
        base, token = self.access()
        request = urllib.request.Request(base + path, data=body, method=method, headers={"x-mag-grant": token, **(headers or {})})
        try:
            return self.hub.opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as error:
            with error:
                try:
                    detail = json.load(error)["error"]
                except Exception:
                    detail = {}
            raise Refused(detail.get("message") or f"Хранилище ответило {error.code}.", error.code, detail.get("code", "")) from None

    def json(self, method, path, body=None):
        with self.open(method, path, json.dumps(body).encode() if body is not None else None, {"Content-Type": "application/json"}) as response:
            return json.load(response)["data"]
