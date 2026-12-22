# Диагностика

## Контейнеры

```bash
sudo docker compose ps
sudo docker compose logs --tail=200 lane-equipment-control
sudo docker compose logs --tail=300 lane-statistics-collector
```

## Поиск по полям структурированного лога

```bash
sudo docker compose logs lane-statistics-collector | grep 'level=ERROR'
sudo docker compose logs lane-statistics-collector | grep 'lane=23'
sudo docker compose logs lane-equipment-control | grep 'event=photo.fetch.error'
```

## MariaDB и photos

```bash
sudo docker compose run --rm --no-deps \
  lane-equipment-control python \
  /app/scripts/check_mariadb.py
```

Проверка структуры вручную:

```sql
SHOW COLUMNS FROM lane.photos;
```

Если фотографии недоступны, страница транзакции показывает определённую схему
и текст ошибки. Отсутствие `photos` не останавливает сбор статистики.

## SQLite

```bash
sudo docker compose run --rm --no-deps \
  lane-equipment-control python \
  /app/scripts/init_statistics_db.py
```

Ожидается `journal_mode=wal`. Для проверки целостности добавьте `--quick-check`. На большой базе запланируйте это на период низкой нагрузки.

## Медленная страница

1. Проверьте активный backfill в разделе «Операции».
2. Убедитесь, что фильтр периода не охватывает лишний год.
3. Проверьте индексы через `PRAGMA index_list(transactions);`.
4. Посмотрите `duration_ms` для `event=http.request`.

## Длительная подготовка SQLite

Создание отсутствующих индексов на большой архивной базе выполняется сборщиком
после запуска веб-интерфейса. Прогресс доступен в разделе «Операции» и в логе:

```bash
sudo docker compose logs -f lane-statistics-collector
```

`PRAGMA quick_check` запускается только вручную:

```bash
sudo docker compose run --rm --no-deps \
  lane-equipment-control python \
  /app/scripts/init_statistics_db.py --quick-check
```

## Сборщик версий пакетов

```bash
sudo docker compose logs -f lane-package-version-collector
```

Фильтрация завершённых циклов:

```bash
sudo docker compose logs lane-package-version-collector |
grep 'event=packages.cycle.complete'
```

Проверка отдельной полосы:

```bash
sudo docker compose logs lane-package-version-collector |
grep 'lane=24'
```

## Сборщик статусов служб

```bash
sudo docker compose logs -f lane-service-status-collector
```

Завершённые циклы:

```bash
sudo docker compose logs lane-service-status-collector |
grep 'event=services.cycle.complete'
```

Проверка одной полосы:

```bash
sudo docker compose logs lane-service-status-collector | grep 'lane=24'
```

Текущая база:

```bash
sudo docker compose exec -T --user app lane-equipment-control python - <<'PY'
import sqlite3
conn = sqlite3.connect('/data/service_statuses.db')
for row in conn.execute('SELECT lane_id,service_name,status,checked_at FROM service_status_current ORDER BY lane_id,service_name'):
    print(row)
conn.close()
PY
```

## Диагностика физических петель

Проверка наличия строк на контроллере полосы:

```bash
grep -aE 'LOOP TOGGLED|lane state:|EXIT_LOOP_OFF|push vehicle in history' \
  /var/log/driveway/driveway.log | tail -n 100
```

В карточке транзакции классификация `short_pulse`, `rapid_repeat`,
`orphan_off`, `forced_duplicate_close` или `open` указывает на аномальную
последовательность. Значение `time_inferred` означает, что прямой UUID в
соседних строках не найден и интервал сопоставлен по времени.
