# Плагин MAG

Инструменты MAG для Claude Code и Codex: задачи, решения, чаты, файлы, медиатека и реклама. Для сотрудников с доступом к MAG; без рабочего аккаунта плагин ничего не покажет.

Работает на macOS, Windows и Linux. Нужен Git.

## Бриф следующего теста

«Подготовь бриф следующего теста LearnLink в Meta по итогам теста [ID]. Что стоит изменить в ролике и как это проверить?»

Навык mag-next-test готовит внутренний черновик в чате. Он сверяет окно завершённого теста, канон, выводы Ads и доступные материалы DAM. В брифе будут одна гипотеза, варианты A и B, критерий решения и пробелы в данных. После вашего согласия бриф станет задачей MAG. Запуск рекламы в этот сценарий не входит.

## Claude Code

```
claude plugin marketplace remove mag
claude plugin marketplace add magcore-team/mag-plugin
claude plugin install mag@mag
claude mcp login plugin:mag:hub
```

Проще поставить через сам Claude Code: готовый текст для него — на https://dash.magcore.fyi/?connect=claude-code. Он сразу включит и автообновление.

Если ставили командами, включите автообновление сами: в сессии введите `/plugin`, откройте вкладку Marketplaces, выберите `mag` и включите auto-update. Для сторонних каталогов оно по умолчанию выключено. Обновление скачивается в фоне и работает со следующего запуска. После повторной установки включите его снова.

## Codex

```
codex plugin marketplace remove mag
codex plugin marketplace add magcore-team/mag-plugin
codex plugin add mag@mag
codex mcp login mag
```

Откроется браузер: войдите рабочим Google и нажмите «Разрешить». Затем начните новую сессию. Первая команда убирает прежнюю версию; если её не было, сообщение об этом можно пропустить. Те же команды обновляют плагин. Если раньше MAG ставили в папку проекта Codex, удалите из её `.codex/config.toml` блок от `# MAG project plugin` до `# End MAG project plugin`.

Вход действует 30 дней, повторить его можно последней командой. Токен хранит сама программа. Отключить доступ — https://dash.magcore.fyi/?connect=ai.

## Видео и большие файлы

Загрузка в медиатеку и скачивание на диск (инструменты `local_*`) работают на macOS, Windows и Linux, нужен Python 3.9+. FFmpeg добавляет параметры видео и поиск копий по кадрам. При первой загрузке браузер попросит отдельный вход. Без Python сервер `local` не запустится («Connection closed»), остальное работает.

На Windows нужна команда `python3`. Её даёт [Python Install Manager](https://docs.python.org/3/using/windows.html); обычный установщик Python и заглушка Microsoft Store не подходят. В PowerShell:

```
winget install 9NQ7512CXL7T -e --accept-package-agreements
winget install Gyan.FFmpeg -e
python3 --version
```

Последняя команда при первом запуске сама скачает Python и покажет его версию. Если вместо этого открывается Microsoft Store или команда не найдена, откройте «Пуск» → «Управление псевдонимами выполнения приложений» и включите псевдонимы Python (default). Затем начните новую сессию Claude Code или Codex.

Репозиторий собирается автоматически, правки сюда не вносятся.
