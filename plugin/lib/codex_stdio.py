"""Адаптер stdio для Codex. Все запросы обслуживает тот же хаб, что и в Claude Code."""
import json
from pathlib import Path
import sys
import urllib.error
import urllib.request

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import login  # noqa: E402

METHODS = {"initialize", "ping", "tools/list", "tools/call"}


class Transport:
    def __init__(self):
        self.opener = urllib.request.build_opener(login.NoRedirect)

    def send(self, payload, rejected=None):
        auth = login.headers(login.URL, rejected)
        request = urllib.request.Request(login.URL, data=json.dumps(payload, ensure_ascii=False).encode(),
            headers={**auth, "Content-Type":"application/json", "Accept":"application/json"})
        try:
            with self.opener.open(request, timeout=60) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            # 401 — отказ до выполнения, запись не повторится.
            if error.code != 401 or not auth or rejected:
                raise
            error.close()
        return self.send(payload, auth["Authorization"][7:])


def handle(msg, send):
    def fail(code, text):
        return {"jsonrpc":"2.0", "id":msg.get("id"), "error":{"code":code, "message":text}}
    if "id" not in msg:
        return None
    if msg.get("jsonrpc") != "2.0" or msg.get("method") not in METHODS:
        return fail(-32601, "Нет такого метода MAG")
    try:
        # Не повторяем записи автоматически даже при потере ответа.
        return send(msg)
    except login.NeedLogin:
        return fail(-32001, "Вход в MAG не выполнен или истёк. Предложи человеку войти и вызови local_login.")
    except urllib.error.HTTPError as error:
        if error.code == 401:
            return fail(-32001, "Вход в MAG истёк. Предложи человеку войти и вызови local_login.")
        if error.code == 403:
            return fail(-32001, "Нет доступа к MAG. Доступ выдаёт владелец или администратор.")
        return fail(-32002, "Сервис MAG недоступен. Проверьте результат перед повтором.")
    except Exception:
        return fail(-32002, "Проверьте сеть. Перед повтором записи перечитайте MAG.")


def main():
    transport = Transport()
    for line in sys.stdin.buffer:
        try:
            reply = handle(json.loads(line), transport.send)
        except Exception:
            reply = {"jsonrpc":"2.0","id":None,"error":{"code":-32700,"message":"Нужно сообщение JSON-RPC"}}
        if reply is not None:
            print(json.dumps(reply, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
