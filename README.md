# Digital Monitoring 

Проект состоит из небольшого стека мониторинга для цифровых экранов: агент на каждом
экране отправляет heartbeats, backend на FastAPI хранит состояние в SQLite, а Telegram
бот показывает статусы и рассылает уведомления.

## Состав
- `backend/` FastAPI сервис с REST API и SQLite хранилищем.
- `agent/monitor_agent.py` Агент, который проверяет целевой процесс, читает хвосты
  логов, определяет проблемы камеры/HDMI и отправляет heartbeat.
- `bot/bot.py` Telegram бот для просмотра статусов, логов и IP, плюс алерты.
- `agent/log_analyzer.py` Анализатор people-логов (офлайн).

## Как работает
1. Агент на каждом экране шлет `/api/heartbeat` каждые `HEARTBEAT_INTERVAL`.
2. Backend обновляет запись экрана и пишет историю heartbeat.
3. Бот опрашивает `/api/status` и отправляет алерты при изменениях (offline, camera, HDMI).
4. `/api/status` считает экран `online`, если последний heartbeat моложе `HEARTBEAT_TTL`.

## Автостарт агента в интерактивном проекте
Если на экране запускается интерактивный проект, логично поднимать мониторингового
агента вместе с ним, чтобы не запускать агента отдельно и не дублировать процессы.
Добавьте запуск агента в начале `main` вашего приложения:

```python
def start_monitor_agent():
    script_dir = os.path.dirname(os.path.abspath(__file__))
    agent_path = os.path.join(script_dir, "monitor_agent.py")

    subprocess.Popen(
        [sys.executable, agent_path],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True
    )

# где-нибудь в начале
start_monitor_agent()
```

## Быстрый старт (локально)
### Backend
```bash
cd backend
python -m venv .venv
# Windows: .venv\Scripts\activate
# Linux: source .venv/bin/activate
pip install -r requirements.txt
python -m uvicorn main:app --host 0.0.0.0 --port 8000
```

### Agent
```bash
cd agent
pip install -r requirements.txt
python monitor_agent.py
```


### Bot
```bash
cd bot
pip install -r requirements.txt
python bot.py
```

## Конфигурация
Используется `python-dotenv`, поэтому можно положить `.env` в каждую папку компонента.

### Backend (.env)
```
BACKEND_DB_PATH=backend_monitoring.db
HEARTBEAT_TTL=90
DELETED_SCREEN_TTL=3600
```

### Agent (.env)
```
BACKEND_URL=http://localhost:8000/api/heartbeat
SCREEN_ID=tele2_screen_01
PROCESS_NAME=tele2_06.py
PROCESS_NAMES=tele2_06.py,tele2_21.py
HEARTBEAT_INTERVAL=15
AGENT_RESTART_DELAY=5
SYSTEM_LOG_PATH=/home/predator/tele2/tele2_system.log
PEOPLE_LOG_PATH=/home/predator/tele2/tele2_people_stats.log
SQLITE_DB_PATH=monitor_logs.db
SYSTEM_LOG_CLEAN_INTERVAL_DAYS=5
TELEGRAM_BACKUP_TOKEN=...
TELEGRAM_BACKUP_CHAT_ID=...
HDMI_CONNECTORS=HDMI-1,HDMI-2
```

Порядок определения `screen_id`:
1. `SCREEN_ID` из env
2. `agent/screen_id.txt` или `agent/.screen_id`
3. Hostname (с нормализацией)

### Bot (.env)
```
TELEGRAM_BOT_TOKEN=...
BACKEND_URL=http://localhost:8000
```

## API (Backend)
- `POST /api/heartbeat` Heartbeat от агента.
- `GET /api/status` Список экранов со статусами и флагами.
- `GET /api/health` Проверка здоровья сервиса.
- `GET /api/screen/{screen_id}` Детали по одному экрану.
- `DELETE /api/screen/{screen_id}` Удаление экрана и истории из БД.

## Хранение данных
- `backend/backend_monitoring.db` (таблицы screens, heartbeat_history, deleted_screens).
- `agent/monitor_logs.db` Локальное хранилище логов агента.

## Анализ логов
```bash
python agent/log_analyzer.py --file "C:\\logs\\*people_log.txt" --date 2025-12-17
```

## Примечания
- `screen_id` нормализуется: удаляются спецсимволы, пробелы заменяются на `_`, нижний регистр.
- Внешний IP определяется через публичные сервисы и требует интернет-доступа.
- Проверка HDMI в Linux использует `/sys/class/drm` и `xrandr`; в Windows HDMI не проверяется.
