# Плагин MAG

Инструменты MAG для Claude Code и Codex: задачи, решения, чаты, файлы, медиатека и реклама. Для сотрудников с доступом к MAG; без рабочего аккаунта плагин ничего не покажет.

Нужны macOS или Linux, Git и Python 3.9+, для загрузки видео — FFmpeg.

## Claude Code

```bash
claude plugin marketplace remove mag 2>/dev/null
claude plugin marketplace add magcore-team/mag-plugin &&
claude plugin install mag@mag &&
python3 -I ~/.claude/plugins/marketplaces/mag/plugin/lib/login.py
```

## Codex

```bash
codex plugin marketplace remove mag 2>/dev/null
codex plugin marketplace add magcore-team/mag-plugin &&
codex plugin add mag@mag &&
python3 -I ~/.codex/.tmp/marketplaces/mag/plugin/lib/login.py
```

Откроется браузер: войдите рабочим Google и нажмите «Разрешить». Если вход на этом компьютере уже есть, браузер не откроется. Затем начните новую сессию. Те же команды обновляют плагин. Если раньше MAG ставили в папку проекта Codex, удалите из её `.codex/config.toml` блок от `# MAG project plugin` до `# End MAG project plugin`.

Вход действует 30 дней и общий для обоих приложений; повторить его можно фразой «Войди в MAG». Отключить компьютер — https://dash.magcore.fyi/?connect=ai.

Токены хранятся в `~/.local/state/mag/login.json`, файл доступен только вам. Не пересылайте его.

Репозиторий собирается автоматически, правки сюда не вносятся.
