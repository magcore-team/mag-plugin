# Плагин MAG

Инструменты MAG для Claude Code и Codex: задачи, решения, чаты, файлы, медиатека и реклама. Для сотрудников с доступом к MAG; без рабочего аккаунта плагин ничего не покажет.

Работает на macOS, Windows и Linux. Нужен Git.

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

Загрузка в медиатеку и скачивание на диск (инструменты `local_*`) работают на macOS и Linux, нужны Python 3.9+ и FFmpeg. При первой загрузке браузер попросит отдельный вход. На Windows или без Python сервер `local` не запустится, остальное работает.

Репозиторий собирается автоматически, правки сюда не вносятся.
