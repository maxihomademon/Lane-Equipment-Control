# Переход на 9.3

Версия добавляет независимый контроль systemd-служб полос.

## Сохраняемые данные

Обновление не удаляет `statistics.db`, `runtime.db`, историю пакетов, `.env`,
SSH-ключи и существующую конфигурацию оборудования.

## Новая секция config.yml

Добавьте перед `lanes:` секцию `service_monitor` из `config/config.example.yml`.
Минимальный патч делает это автоматически только при отсутствии секции.

## Новый контейнер

После обновления должен работать:

```text
lane-service-status-collector
```

Проверка:

```bash
sudo docker compose ps
sudo docker compose logs -f lane-service-status-collector
```

## Права sudo

Для перезапуска служб пользователь SSH должен иметь разрешение на конкретные
`systemctl restart`. Чтение `systemctl status` обычно не требует sudo. Для
`journalctl` или файловых журналов установите `use_sudo: true`, только если это
действительно требуется.
