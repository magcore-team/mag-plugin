"""Вызов инструмента хаба MAG (/mcp, JSON-RPC tools/call) из хука плагина, со входом login.py.

  mag_call.py context  — вводная (context_get) в stdout; без сети — короткие правила. Код всегда 0.
"""
from pathlib import Path
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from hub import Hub, Refused  # noqa: E402

FALLBACK = """# MAG — вводная недоступна ({why})

Правила MAG, пока вводной нет: числа о тратах — только с запросом и временем загрузки источника; данных пользователей
в MAG нет; бюджеты, кампании и объявления в Meta и Google не меняем; прод, IAM, деньги и доступы людей — решение владельца.
Когда хаб доступен — вызови `context_get`."""


def main():
    if sys.argv[1:] != ["context"]:
        print(__doc__, file=sys.stderr)
        return
    try:
        print(Hub().tool("context_get", {}, raw=True))
    except Exception as e:  # хук не должен мешать началу сессии
        print(FALLBACK.format(why=e if isinstance(e, Refused) else type(e).__name__))


if __name__ == "__main__":
    main()
