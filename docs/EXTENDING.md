# Расширение проекта

## Новый известный код

Добавьте значение в `app/codebooks.py`. Отчёты, фильтры и подробная транзакция
автоматически используют новую подпись. Добавьте тест в `tests/test_codebooks.py`.

## Новый фильтр

1. Добавьте `FilterSpec` в `app/reporting.py`.
2. Для обычного столбца укажите SQL-выражение.
3. Для вычисляемого признака добавьте ветку в `_special_filter_clause()`.
4. Добавьте подпись в `FILTER_TITLES` и при необходимости справочник в
   `FILTER_CODEBOOKS`.
5. Добавьте интеграционный тест SQLite.

Обе страницы статистики строят фильтры из `filter_specs`, поэтому дублировать
HTML не требуется.

## Новый показатель

1. Добавьте выражение в `AGGREGATE_SELECT`.
2. Добавьте нулевое значение в `ZERO_METRICS`.
3. При необходимости расширьте `validate_aggregate()`.
4. Выведите показатель в нужной отдельной таблице.
5. Добавьте тест количества и процента.

## Нестандартная таблица photos

Переопределите поля в `config.yml`:

```yaml
mariadb_defaults:
  photos:
    enabled: true
    table: photos
    id_column: photo_pk
    blob_columns: [jpeg_blob]
    mime_columns: [content_type]
    time_columns: [created_at]
    match_columns:
      vehicleuuid: [vehicle_uuid]
      transaction_id: [transaction_fk]
```

Имена SQL-объектов проходят проверку и не подставляются из HTTP-запроса.

## Комментарии

Публичные классы и функции должны иметь короткий информативный docstring на
русском языке. Комментарий описывает причину решения, а не повторяет код.

## Добавление пакета

Добавьте имя DEB/RPM-пакета в `package_versions.packages`. После перезапуска
`lane-package-version-collector` создаст текущее состояние и первую запись
истории. Схему SQLite изменять не требуется.

## Добавление системной службы

Добавьте запись в `service_monitor.services`. Обязательны безопасные поля `id`
и `unit`; журнал по умолчанию читается через `journalctl -u unit`.

```yaml
service_monitor:
  services:
    - id: docker
      name: Docker
      unit: docker.service
      log:
        source: journal
        lines: 300
```

Для файлового журнала задайте абсолютный путь:

```yaml
      log:
        source: file
        path: /var/log/example/service.log
        lines: 500
        use_sudo: true
```

Новые действия должны использовать `submit_task()` и белый список значений из
проверенной конфигурации. Нельзя принимать имя systemd-службы напрямую из
HTTP-параметра.
