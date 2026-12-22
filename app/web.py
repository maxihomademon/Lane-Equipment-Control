"""Flask-интерфейс управления оборудованием и просмотра статистики."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time as monotonic_time
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from functools import partial, wraps
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import Flask, Response, abort, flash, g, jsonify, redirect, render_template, request, url_for
from flask_login import LoginManager, UserMixin, current_user, login_required, login_user, logout_user
from flask_wtf import CSRFProtect
from werkzeug.security import check_password_hash

from .antenna_report import (
    AntennaReport,
    filter_classifier_rows,
    filter_report_rows,
    render_classifier_csv_report,
    render_classifier_text_report,
    render_csv_report,
    render_text_report,
    summarize_rows,
)
from .background_tasks import operation_store
from .background_tasks import submit_task as enqueue
from .codebooks import (
    ANTENNA_CODE_NAMES,
    CLASSIFIER_CODE_NAMES,
    FILTER_TITLES,
    LANE_MODE_NAMES,
    LOOP_CLASSIFICATION_NAMES,
    LOOP_CODE_NAMES,
    LOOP_CONFIDENCE_NAMES,
    MARIADB_STATUS_NAMES,
    MOP_OBSERV_CODE_NAMES,
    MOP_TYPE_NAMES,
    PASSAGE_OBSERV_CODE_NAMES,
    PLATE_PRESENCE_NAMES,
    PLATE_RESULT_NAMES,
    code_label,
)
from .config_loader import AppConfig, ConfigurationError, load_config
from .csv_export import CsvReport
from .log_reader import parse_rows, read_window, report_ssh
from .logging_setup import clear_log_context, configure_logging, log_event, set_log_context
from .mariadb_enrichment import MariaDBStatus, enrich_rows, resolve_mariadb_config
from .mariadb_photos import fetch_photo_blob, fetch_photo_metadata
from .package_version_store import (
    history_database_path,
    lane_package_current,
    lane_package_history,
    package_history_health,
    record_package_results,
)
from .package_versions import (
    configured_packages,
    effective_lane_packages,
    load_package_results,
    package_versions_config,
    run_package_check,
    save_package_results,
    summarize_package_results,
)
from .reporting import (
    SORT_NAMES,
    SUMMARY_FILTER_FIELDS,
    query_dashboard,
    query_transaction,
    query_transactions,
)
from .service_status_store import (
    lane_service_history,
    lane_service_snapshot,
    record_service_results,
    service_status_health,
    status_database_path,
)
from .service_statuses import (
    SERVICE_STATUS_NAMES,
    get_lane_service,
    run_service_check,
    service_monitor_config,
)
from .ssh_client import (
    SSHExecutionError,
    SSHExecutor,
    SSHResult,
    log_command,
    service_restart_command,
    service_status_command,
)
from .statistics_db import (
    connect,
    database_health,
    database_path,
    query_log_event_groups,
    query_log_events,
    update_mariadb_state,
    upsert_rows,
)

LOG = logging.getLogger("lane-control")


@dataclass
class User(UserMixin):
    """Минимальная модель авторизованного пользователя Flask-Login."""

    id: str


def _bool_env(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


def _safe_web_url(equipment: dict, lane: dict | None = None) -> str | None:
    web = equipment.get("web")
    if not isinstance(web, dict):
        return None
    scheme = str(web.get("scheme", "http")).lower()
    if scheme not in {"http", "https"}:
        return None
    host_value = web.get("host")
    if not host_value and web.get("use_lane_ssh_host") and isinstance(lane, dict):
        host_value = lane.get("ssh", {}).get("host") if isinstance(lane.get("ssh"), dict) else None
    if not host_value:
        return None
    host = str(host_value).strip()
    port = web.get("port")
    path = str(web.get("path", "/"))
    if not path.startswith("/"):
        path = "/" + path
    try:
        port_part = f":{int(port)}" if port else ""
    except (TypeError, ValueError):
        return None
    candidate = f"{scheme}://{host}{port_part}{path}"
    parsed = urlsplit(candidate)
    return candidate if parsed.hostname else None


def _parse_ru_date(raw_value: str, field_name: str = "Дата") -> date:
    value = str(raw_value or "").strip()
    for fmt in ("%d.%m.%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"{field_name} должна быть указана в формате ДД.ММ.ГГГГ.")


def _report_date(raw_value: str | None, timezone_name: str) -> date:
    if raw_value:
        return _parse_ru_date(raw_value)
    try:
        tz = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        tz = ZoneInfo("UTC")
    return datetime.now(tz).date()


def _local_now(timezone_name: str) -> datetime:
    try:
        tz = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        tz = ZoneInfo("UTC")
    return datetime.now(tz).replace(tzinfo=None)


def _parse_clock(raw_value: str, field_name: str) -> time:
    value = str(raw_value or "").strip()
    for fmt in ("%H:%M", "%H:%M:%S"):
        try:
            return datetime.strptime(value, fmt).time()
        except ValueError:
            continue
    raise ValueError(f"{field_name} должно быть указано в формате ЧЧ:ММ.")


def _summary_range(timezone_name: str) -> tuple[datetime, datetime, str]:
    preset = request.args.get("range", "day")
    now = _local_now(timezone_name)
    if preset == "hour":
        return now - timedelta(hours=1), now, preset
    if preset == "week":
        monday = now.date() - timedelta(days=now.weekday())
        return datetime.combine(monday, time.min), now, preset
    if preset == "custom":
        start_date_raw = request.args.get("start_date", "")
        end_date_raw = request.args.get("end_date", "")
        start_time_raw = request.args.get("start_time", "00:00")
        end_time_raw = request.args.get("end_time", "23:59")
        if start_date_raw or end_date_raw:
            start = datetime.combine(
                _parse_ru_date(start_date_raw, "Дата начала"),
                _parse_clock(start_time_raw, "Время начала"),
            )
            end = datetime.combine(
                _parse_ru_date(end_date_raw, "Дата окончания"),
                _parse_clock(end_time_raw, "Время окончания"),
            )
        else:
            try:
                start = datetime.fromisoformat(request.args.get("start", ""))
                end = datetime.fromisoformat(request.args.get("end", ""))
            except ValueError as exc:
                raise ValueError(
                    "Для произвольного периода задайте дату и время начала и окончания."
                ) from exc
        if start.tzinfo is not None or end.tzinfo is not None:
            raise ValueError("Для отчёта укажите местное время без часового смещения.")
        if start >= end:
            raise ValueError("Начало периода должно быть раньше окончания.")
        if end - start > timedelta(days=366):
            raise ValueError("Максимальный произвольный период — 366 дней.")
        return start, end, preset
    return datetime.combine(now.date(), time.min), now, "day"


def _period_form_values(start: datetime, end: datetime) -> dict[str, str]:
    return {
        "start_date": start.strftime("%d.%m.%Y"),
        "start_time": start.strftime("%H:%M"),
        "end_date": end.strftime("%d.%m.%Y"),
        "end_time": end.strftime("%H:%M"),
    }


def _filename_period(start: datetime, end: datetime) -> str:
    return f"{start:%Y%m%d-%H%M}_{end:%Y%m%d-%H%M}"


def _restart_resource(kind: str, ssh: dict, unit: str) -> str:
    """Объединить повторные запросы из карточки оборудования и карточки службы."""
    if not kind.endswith(".restart"):
        return ""
    return json.dumps([str(ssh["host"]).lower(), int(ssh.get("port", 22)), unit.removesuffix(".service")])


def _transaction_page(db_path: Path, start: datetime, end: datetime, filters: dict, **kwargs) -> dict:
    page = max(1, min(10_000_000, request.args.get("page", 1, type=int)))
    size = 100
    result = query_transactions(
        db_path,
        start,
        end,
        filters,
        limit=size,
        offset=(page - 1) * size,
        sort=request.args.get("sort", "latest"),
        **kwargs,
    )
    pages = max(1, (result["total"] + size - 1) // size)

    if page > pages:
        page = pages
        result = query_transactions(
            db_path, start, end, filters, limit=size, offset=(page - 1) * size, sort=result["sort"], **kwargs
        )

    def page_url(number):
        params = request.args.to_dict(flat=False)
        params["page"] = [str(number)]
        return request.script_root + request.path + "?" + urlencode(params, doseq=True) + "#transactions"

    result.update(
        page=page,
        pages=pages,
        prev_url=page_url(min(page - 1, pages)) if page > 1 else None,
        next_url=page_url(page + 1) if page < pages else None,
    )
    return result


def _export_limit(total: int, limit: int) -> None:
    if total > limit:
        abort(
            422,
            description=f"Найдено {total} записей. Сузьте период или фильтры для выгрузки до {limit} записей.",
        )


def _csv_response(rows: list[list[object]], filename: str) -> Response:
    report = CsvReport()
    for row in rows:
        report.writerow(row)
    content = report.content()
    return Response(
        content,
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _json_response(payload: object, filename: str) -> Response:
    content = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    return Response(
        content,
        mimetype="application/json; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _text_response(content: str, filename: str) -> Response:
    return Response(
        content,
        mimetype="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _metric_text(values: dict, key: str) -> str:
    """Вернуть показатель в формате ``количество (процент)``."""
    count = int(values.get(key, 0) or 0)
    percent = float(values.get(f"{key}_pct", 100.0 if key == "total" and count else 0.0) or 0.0)
    return f"{count} ({percent:.2f}%)"


def _format_db_datetime(value: object) -> str:
    text = str(value or "")
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    return parsed.strftime("%d.%m.%Y %H:%M:%S")


def _transaction_text(item: dict) -> str:
    lines = [
        f"Полоса: {item.get('lane_id', '')}",
        f"Время: {_format_db_datetime(item.get('transaction_ts', ''))}",
        f"transaction_count: {item.get('transaction_count', '')}",
        f"vehicleuuid: {item.get('vehicleuuid', '')}",
        f"PAN: {item.get('mop_number', '')}",
        f"ГРНЗ: {item.get('effective_plate', '')}",
        f"Антенны: {item.get('antenna_code', '')}",
        f"Петли: {item.get('loop_code', '')} (ENTRY={item.get('loop_entry_count', 0)}, PAYMENT={item.get('loop_payment_count', 0)}, EXIT={item.get('loop_exit_count', 0)})",
        f"Классификатор: {item.get('classifier_status', '')}",
        f"MariaDB: {item.get('mariadb_status', '')}",
        f"Ошибки: {', '.join(item.get('issues', [])) or 'нет'}",
        "",
    ]
    for title, key in (
        ("Транзакция", "transaction_line"),
        ("Антенна въезд", "entry_line"),
        ("Антенна выезд", "exit_line"),
        ("ГРНЗ", "plate_line"),
        ("Pre-классификация", "pre_line"),
        ("Post-классификация", "post_line"),
        ("Сработки петель", "loop_excerpt"),
        ("MariaDB JSON", "mariadb_payload"),
    ):
        lines.extend([f"--- {title} ---", str(item.get(key) or "НЕ НАЙДЕНО"), ""])
    return "\n".join(lines)


def _safe_return_path(value: str, fallback: str) -> str:
    """Разрешить возврат только на внутренний путь текущего приложения."""
    candidate = str(value or "").strip()
    if "\\" in candidate or any(ord(char) < 32 for char in candidate):
        return fallback
    if candidate.startswith("/") and not candidate.startswith("//"):
        return candidate
    return fallback


def create_app() -> Flask:
    """Создать Flask-приложение, маршруты и интеграции."""
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=os.getenv("SECRET_KEY", "") or os.urandom(32).hex(),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=_bool_env("SESSION_COOKIE_SECURE", False),
        REMEMBER_COOKIE_HTTPONLY=True,
        REMEMBER_COOKIE_SAMESITE="Lax",
        MAX_CONTENT_LENGTH=64 * 1024,
    )
    configure_logging("lane-equipment-control")
    CSRFProtect(app)
    login_manager = LoginManager(app)
    login_manager.login_view = "login"
    login_manager.login_message = "Необходимо войти в систему."
    login_manager.login_message_category = "warning"

    @app.template_filter("ru_date")
    def ru_date_filter(value):
        if value is None:
            return "—"
        if isinstance(value, str):
            try:
                value = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return value
        if isinstance(value, datetime):
            return value.strftime("%d.%m.%Y")
        if isinstance(value, date):
            return value.strftime("%d.%m.%Y")
        return str(value)

    @app.template_filter("ru_datetime")
    def ru_datetime_filter(value, milliseconds=False):
        if value is None or value == "":
            return "—"
        if isinstance(value, str):
            try:
                value = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return value
        if not isinstance(value, datetime):
            return str(value)
        result = value.strftime("%d.%m.%Y %H:%M:%S")
        if milliseconds:
            result += f",{value.microsecond // 1000:03d}"
        return result

    @app.template_filter("metric_text")
    def metric_text_filter(values, key):
        """Отобразить показатель в едином формате: количество и процент."""
        if not isinstance(values, dict):
            return "0 (0.00%)"
        return _metric_text(values, str(key))

    try:
        config = load_config()
    except ConfigurationError as exc:
        raise RuntimeError(str(exc)) from exc
    app.extensions["lane_config"] = config
    # SQLite инициализирует сборщик после готовности веб-приложения.
    # Поэтому порт 8989 доступен даже при временной блокировке старой базы.
    db_path = database_path(config)
    app.extensions["statistics_db_path"] = db_path
    operations = operation_store()
    submit_task = partial(enqueue, store=operations)
    configured_lanes = {str(lane["id"]) for lane in config.lanes}

    def selected_lanes() -> list[str]:
        values = request.args.getlist("lane_id")
        if not values or "all" in values:
            return sorted(configured_lanes)
        return sorted(configured_lanes.intersection(values)) or [""]

    @login_manager.unauthorized_handler
    def unauthorized():
        if request.path.startswith("/api/"):
            return jsonify(error="Требуется вход"), 401
        return redirect(url_for("login"))

    @app.before_request
    def request_started():
        g.request_started_at = monotonic_time.monotonic()
        g.request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:12]
        set_log_context(operation_id=g.request_id, stage="http")

    @app.after_request
    def request_finished(response):
        """Записать длительность запроса без засорения лога healthcheck-ами."""
        duration_ms = int(
            (monotonic_time.monotonic() - getattr(g, "request_started_at", monotonic_time.monotonic())) * 1000
        )
        quiet_path = request.path == "/livez" or request.path.startswith("/static/")
        level = logging.DEBUG if quiet_path else logging.INFO
        event = "http.request"
        message = "HTTP-запрос обработан"
        if response.status_code >= 500 or duration_ms >= 3000:
            level = logging.WARNING
            event = "http.request.slow_or_failed"
            message = "Медленный или ошибочный HTTP-запрос"
        log_event(
            LOG,
            level,
            event,
            message,
            method=request.method,
            path=request.path,
            status=response.status_code,
            duration_ms=duration_ms,
            remote=request.remote_addr,
        )
        response.headers["X-Request-ID"] = getattr(g, "request_id", "")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'self'"
        )
        if request.endpoint not in {"static", "livez"}:
            response.headers["Cache-Control"] = "private, no-store"
        response.headers["Server-Timing"] = f"app;dur={duration_ms}"
        clear_log_context()
        return response

    def get_config() -> AppConfig:
        return app.extensions["lane_config"]

    @login_manager.user_loader
    def load_user(user_id: str) -> User | None:
        return (
            User(id=user_id)
            if any(str(item.get("username")) == user_id for item in get_config().users)
            else None
        )

    @app.context_processor
    def inject_globals() -> dict:
        return {
            "app_title": get_config().title,
            "app_version": get_config().version,
            "package_monitor_enabled": bool(package_versions_config(get_config()).get("enabled", True)),
            "observ_code_names": PASSAGE_OBSERV_CODE_NAMES,
            "lane_mode_names": LANE_MODE_NAMES,
            "mop_type_names": MOP_TYPE_NAMES,
            "mop_observ_code_names": MOP_OBSERV_CODE_NAMES,
            "antenna_code_names": ANTENNA_CODE_NAMES,
            "classifier_code_names": CLASSIFIER_CODE_NAMES,
            "loop_code_names": LOOP_CODE_NAMES,
            "loop_classification_names": LOOP_CLASSIFICATION_NAMES,
            "loop_confidence_names": LOOP_CONFIDENCE_NAMES,
            "plate_presence_names": PLATE_PRESENCE_NAMES,
            "plate_result_names": PLATE_RESULT_NAMES,
            "mariadb_status_names": MARIADB_STATUS_NAMES,
            "filter_titles": FILTER_TITLES,
            "transaction_sort_names": SORT_NAMES,
            "code_label_value": code_label,
        }

    @app.get("/livez")
    def livez():
        """Лёгкая проверка процесса без SSH и SQLite."""
        return {"status": "ok", "version": get_config().version}

    @app.get("/api/operations/active")
    @login_required
    def active_operations_api():
        return jsonify({"operations": [item.to_dict() for item in operations.active()]})

    @app.get("/api/operations/<operation_id>")
    @login_required
    def operation_api(operation_id: str):
        item = operations.get(operation_id)
        if item is None:
            abort(404)
        return jsonify(item.to_dict())

    @app.get("/operations")
    @login_required
    def operations_view():
        """Показать историю фоновых операций для диагностики."""
        return render_template("operations.html", operations=operations.recent(100))

    @app.get("/operations/<operation_id>")
    @login_required
    def operation_view(operation_id: str):
        item = operations.get(operation_id)
        if item is None:
            abort(404)
        return render_template("operation.html", operation=item)

    @app.get("/healthz")
    def healthz():
        key_path = str(get_config().ssh_defaults.get("key_path", "/home/app/.ssh/id_rsa"))
        try:
            key_exists = Path(key_path).is_file()
            key_readable = key_exists and os.access(key_path, os.R_OK)
        except OSError:
            key_exists = False
            key_readable = False
        stats = database_health(db_path)
        enabled = get_config().raw.get("statistics", {}).get("enabled", True)
        ready = key_readable and (not enabled or stats.get("ready"))
        status = "ok" if ready else "degraded"
        if not current_user.is_authenticated:
            return {"status": status, "version": get_config().version}, 200 if ready else 503
        lanes = get_config().lanes
        db = get_config().raw.get("mariadb_defaults") or {}
        return {
            "status": status,
            "version": get_config().version,
            "ssh_key_path": key_path,
            "ssh_key_exists": key_exists,
            "ssh_key_readable": key_readable,
            "lanes": len(lanes),
            "antenna_reports": sum(isinstance(lane.get("antenna_report"), dict) for lane in lanes),
            "statistics_database": stats,
            "mariadb_enabled": bool(db.get("enabled", False)),
            "mariadb_user_configured": bool(os.getenv(str(db.get("user_env", "LANE_DB_USER")), "")),
            "package_versions_enabled": bool(package_versions_config(get_config()).get("enabled", True)),
            "package_versions_packages": len(configured_packages(get_config())),
            "package_versions_cached": bool(load_package_results(get_config())),
            "package_version_history": package_history_health(history_database_path(get_config())),
            "service_monitor_enabled": bool(service_monitor_config(get_config()).get("enabled", True)),
            "service_status_history": service_status_health(status_database_path(get_config())),
        }, 200 if ready else 503

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if current_user.is_authenticated:
            return redirect(url_for("index"))
        if request.method == "POST":
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            selected = next((u for u in get_config().users if str(u.get("username")) == username), None)
            if selected and check_password_hash(str(selected.get("password_hash")), password):
                login_user(User(id=username), remember=False)
                log_event(
                    LOG,
                    logging.INFO,
                    "auth.login.success",
                    "Пользователь вошёл в приложение",
                    user=username,
                    remote=request.remote_addr,
                )
                return redirect(url_for("index"))
            log_event(
                LOG,
                logging.WARNING,
                "auth.login.failed",
                "Неудачная попытка входа",
                user=username,
                remote=request.remote_addr,
            )
            flash("Неверное имя пользователя или пароль.", "danger")
        return render_template("login.html")

    @app.post("/logout")
    @login_required
    def logout():
        user_id = current_user.id
        logout_user()
        log_event(
            LOG,
            logging.INFO,
            "auth.logout",
            "Пользователь вышел из приложения",
            user=user_id,
            remote=request.remote_addr,
        )
        return redirect(url_for("login"))

    @app.get("/")
    @login_required
    def index():
        return render_template("index.html", lanes=get_config().lanes)

    def _statistics_request_context(
        default_code_zero: bool,
    ) -> tuple[dict, datetime, datetime, str, dict[str, str]]:
        stats_cfg = get_config().raw.get("statistics", {})
        timezone_name = (
            str(stats_cfg.get("timezone", "Europe/Moscow"))
            if isinstance(stats_cfg, dict)
            else "Europe/Moscow"
        )
        try:
            start, end, preset = _summary_range(timezone_name)
        except ValueError as exc:
            abort(400, description=str(exc))
        summary_filters = {key: request.args.getlist(key) for key in SUMMARY_FILTER_FIELDS}
        if (
            default_code_zero
            and request.args.get("filters_applied") != "1"
            and not summary_filters.get("pasage_observ_code")
        ):
            summary_filters["pasage_observ_code"] = ["0"]
        return summary_filters, start, end, preset, _period_form_values(start, end)

    @app.get("/summary")
    @login_required
    def summary_view():
        summary_filters, start, end, preset, period_form = _statistics_request_context(True)
        stats_cfg = get_config().raw.get("statistics", {})
        lanes = get_config().lanes
        all_lane_ids = [str(lane.get("id")) for lane in lanes]
        try:
            query_started = monotonic_time.monotonic()
            dashboard = query_dashboard(db_path, start, end, all_lane_ids, summary_filters)
            details = _transaction_page(db_path, start, end, summary_filters, allowed_lanes=all_lane_ids)
            dashboard["transactions"] = details
            log_event(
                LOG,
                logging.INFO,
                "statistics.summary.ready",
                "Сводная статистика рассчитана",
                transactions=dashboard["overall_all"].get("total", 0),
                lanes=len(dashboard.get("lanes", [])),
                duration_ms=int((monotonic_time.monotonic() - query_started) * 1000),
                start=start.isoformat(),
                end=end.isoformat(),
            )
        except (FileNotFoundError, sqlite3.OperationalError) as exc:
            flash(f"Статистика временно недоступна: {exc}", "warning")
            dashboard = {
                "start": start,
                "end": end,
                "filters": summary_filters,
                "filter_options": {key: [] for key in SUMMARY_FILTER_FIELDS},
                "overall_all": {"total": 0, "total_pct": 0.0, "total_metric": "0 (0.00%)"},
                "overall_normal": {"total": 0, "total_pct": 0.0, "total_metric": "0 (0.00%)"},
                "payment_breakdown": [],
                "payment_breakdown_normal": [],
                "timeline": {"mode": "single_day", "hourly_title": "По часам", "hourly": [], "daily": []},
                "filter_labels": {key: {} for key in SUMMARY_FILTER_FIELDS},
                "filter_specs": [],
                "lanes": [],
                "states": [],
                "transactions": {
                    "rows": [],
                    "total": 0,
                    "limit": 100,
                    "offset": 0,
                    "sort": "latest",
                    "sort_names": SORT_NAMES,
                },
            }
            dashboard["filter_options"]["lane_id"] = all_lane_ids
        lane_names = {str(lane.get("id")): str(lane.get("name", lane.get("id"))) for lane in lanes}
        states = {str(item["lane_id"]): item for item in dashboard["states"]}
        package_cache = load_package_results(get_config())
        return render_template(
            "summary.html",
            dashboard=dashboard,
            lane_names=lane_names,
            states=states,
            preset=preset,
            period_form=period_form,
            refresh_minutes=int(stats_cfg.get("refresh_interval_minutes", 30))
            if isinstance(stats_cfg, dict)
            else 60,
            package_version_summary=summarize_package_results(package_cache),
            package_versions_enabled=bool(package_versions_config(get_config()).get("enabled", True)),
        )

    @app.get("/summary/package-versions")
    @login_required
    def package_versions_view():
        section = package_versions_config(get_config())
        if not section.get("enabled", True):
            flash("Проверка версий пакетов отключена в config.yml.", "warning")
            return redirect(url_for("summary_view"))
        result = load_package_results(get_config())
        return render_template(
            "package_versions.html",
            lanes=get_config().lanes,
            packages=configured_packages(get_config()),
            result=result,
            result_summary=summarize_package_results(result),
        )

    @app.post("/summary/package-versions/check")
    @login_required
    def package_versions_check():
        section = package_versions_config(get_config())
        if not section.get("enabled", True):
            flash("Проверка версий пакетов отключена в config.yml.", "warning")
            return redirect(url_for("summary_view"))
        lane_ids = request.form.getlist("lane_id")
        package_names = request.form.getlist("package")
        config_snapshot = get_config()

        def task(progress):
            payload = run_package_check(
                config_snapshot,
                lane_ids,
                package_names,
                progress_callback=progress,
            )
            progress(stage="save", message="Сохранение результатов проверки")
            changes = record_package_results(history_database_path(config_snapshot), payload)
            save_package_results(config_snapshot, payload)
            reachable = sum(1 for item in payload.get("items", []) if item.get("reachable"))
            return {"reachable": reachable, "lanes": len(payload.get("items", [])), "changes": changes}

        try:
            operation_id = submit_task(
                kind="packages.check",
                title="Проверка версий пакетов",
                task=task,
                total=max(1, len(lane_ids)),
                metadata={"lanes": lane_ids, "packages": package_names},
                result_url=url_for("package_versions_view"),
            )
        except ValueError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("package_versions_view"))
        return redirect(url_for("operation_view", operation_id=operation_id))

    @app.get("/summary/package-versions/download/<file_format>")
    @login_required
    def package_versions_download(file_format: str):
        if file_format not in {"csv", "json"}:
            abort(404)
        payload = load_package_results(get_config())
        if not payload:
            abort(404)
        checked = str(payload.get("checked_at", "")).replace(":", "").replace("-", "")[:15] or "latest"
        if file_format == "json":
            return _json_response(payload, f"package-versions-{checked}.json")
        packages = [str(value) for value in payload.get("packages", [])]
        headers: list[object] = ["Полоса", "Хост", "SSH", *packages, "Ошибка"]
        rows: list[list[object]] = [headers]
        for item in payload.get("items", []):
            package_values: list[object] = []
            for package in packages:
                info = item.get("packages", {}).get(package, {})
                status = str(info.get("status", "unknown"))
                if status == "installed":
                    package_values.append(info.get("version") or "установлен")
                elif status == "not_installed":
                    package_values.append("не установлен")
                elif status == "not_applicable":
                    package_values.append("не проверяется")
                elif status == "unsupported":
                    package_values.append("пакетный менеджер не поддерживается")
                else:
                    package_values.append("не проверено")
            rows.append(
                [
                    item.get("lane_name") or item.get("lane_id"),
                    item.get("host"),
                    "не проверялся"
                    if item.get("reachable") is None
                    else ("доступен" if item["reachable"] else "ошибка"),
                    *package_values,
                    item.get("error") or "",
                ]
            )
        return _csv_response(rows, f"package-versions-{checked}.csv")

    @app.get("/summary/download/<scope>/<file_format>")
    @login_required
    def summary_download(scope: str, file_format: str):
        if scope not in {"summary", "detail"} or file_format not in {"txt", "csv", "json"}:
            abort(404)
        filters, start, end, _preset, _form = _statistics_request_context(True)
        lanes = get_config().lanes
        lane_ids = [str(lane.get("id")) for lane in lanes]
        lane_names = {str(lane.get("id")): str(lane.get("name", lane.get("id"))) for lane in lanes}
        period = _filename_period(start, end)
        if scope == "detail":
            result = query_transactions(
                db_path,
                start,
                end,
                filters,
                limit=10000,
                include_payload=True,
                allowed_lanes=lane_ids,
                sort=request.args.get("sort", "latest"),
            )
            _export_limit(result["total"], result["limit"])
            rows = result["rows"]
            if file_format == "json":
                return _json_response(
                    {
                        "start": start,
                        "end": end,
                        "filters": filters,
                        "sort": result["sort"],
                        "total": result["total"],
                        "transactions": rows,
                    },
                    f"summary-detail-{period}.json",
                )
            headers = [
                "Полоса",
                "Время",
                "№",
                "vehicleuuid",
                "PAN",
                "ГРНЗ",
                "Антенны",
                "Петли",
                "ENTRY",
                "PAYMENT",
                "EXIT",
                "Pre",
                "Post",
                "Классификатор",
                "pasage_observ_code",
                "mop_observ_code",
                "mop_type",
                "MariaDB",
                "Ошибки",
            ]
            data = [
                [
                    lane_names.get(str(r["lane_id"]), r["lane_id"]),
                    _format_db_datetime(r["transaction_ts"]),
                    r["transaction_count"],
                    r["vehicleuuid"],
                    r["mop_number"],
                    r["effective_plate"],
                    r["antenna_code"],
                    r["loop_code"],
                    r["loop_entry_count"],
                    r["loop_payment_count"],
                    r["loop_exit_count"],
                    r["pre_class"],
                    r["post_class"],
                    r["classifier_status"],
                    r["pasage_observ_code"],
                    r["mop_observ_code"],
                    r["mop_type"],
                    r["mariadb_status"],
                    ", ".join(r["issues"]),
                ]
                for r in rows
            ]
            if file_format == "csv":
                return _csv_response([headers, *data], f"summary-detail-{period}.csv")
            text = [
                f"Детальная сводная статистика {start:%d.%m.%Y %H:%M} — {end:%d.%m.%Y %H:%M}",
                f"Всего: {result['total']}",
                "",
                " | ".join(headers),
            ]
            text.extend(" | ".join(str(value) for value in row) for row in data)
            return _text_response("\n".join(text), f"summary-detail-{period}.txt")
        dashboard = query_dashboard(db_path, start, end, lane_ids, filters)
        payload = {
            "start": start,
            "end": end,
            "filters": filters,
            "overall": dashboard["overall_all"],
            "lanes": dashboard["lanes"],
            "payment_breakdown": dashboard["payment_breakdown"],
            "timeline": dashboard["timeline"],
        }
        if file_format == "json":
            return _json_response(payload, f"summary-{period}.json")
        headers = [
            "Полоса",
            "Проезды",
            "С ГРНЗ",
            "Без ГРНЗ",
            "Въезд считан",
            "Выезд считан",
            "Обе",
            "Только въезд",
            "Только выезд",
            "Ни одна",
            "Классы совпали",
            "Ошибки классификации",
            "Все петли",
            "Часть петель",
            "Нет петель",
            "Аномалия петель",
        ]
        data = []
        for item in dashboard["lanes"]:
            values = item["all"]
            data.append(
                [
                    lane_names.get(item["lane_id"], item["lane_id"]),
                    *[
                        _metric_text(values, key)
                        for key in (
                            "total",
                            "with_plate",
                            "without_plate",
                            "entry_read",
                            "exit_read",
                            "both",
                            "entry_only",
                            "exit_only",
                            "neither",
                            "classifier_ok",
                            "classifier_problem",
                            "loop_complete",
                            "loop_partial",
                            "loop_none",
                            "loop_anomaly",
                        )
                    ],
                ]
            )
        if file_format == "csv":
            return _csv_response([headers, *data], f"summary-{period}.csv")
        text = [f"Сводная статистика {start:%d.%m.%Y %H:%M} — {end:%d.%m.%Y %H:%M}", "", " | ".join(headers)]
        text.extend(" | ".join(str(value) for value in row) for row in data)
        return _text_response("\n".join(text), f"summary-{period}.txt")

    @app.get("/log-events")
    @login_required
    def log_events_view():
        stats_cfg = get_config().raw.get("statistics", {})
        timezone_name = (
            str(stats_cfg.get("timezone", "Europe/Moscow"))
            if isinstance(stats_cfg, dict)
            else "Europe/Moscow"
        )
        try:
            start, end, preset = _summary_range(timezone_name)
        except ValueError as exc:
            abort(400, description=str(exc))
        lane_ids = selected_lanes()
        levels = request.args.getlist("level")
        try:
            result = query_log_event_groups(db_path, start, end, lane_ids=lane_ids, levels=levels, limit=500)
        except (FileNotFoundError, sqlite3.OperationalError) as exc:
            flash(f"Журнал событий временно недоступен: {exc}", "warning")
            result = {
                "summary": {
                    "total": 0,
                    "error": 0,
                    "warning": 0,
                    "total_pct": 0.0,
                    "error_pct": 0.0,
                    "warning_pct": 0.0,
                },
                "groups": [],
                "limit": 500,
            }
        return render_template(
            "log_events.html",
            result=result,
            lanes=get_config().lanes,
            selected_lanes=request.args.getlist("lane_id"),
            selected_levels=levels,
            preset=preset,
            period_form=_period_form_values(start, end),
        )

    @app.get("/log-events/download/<file_format>")
    @login_required
    def log_events_download(file_format: str):
        """Выгрузить отфильтрованные ERROR/WARNING в TXT, CSV или JSON."""
        if file_format not in {"txt", "csv", "json"}:
            abort(404)
        stats_cfg = get_config().raw.get("statistics", {})
        timezone_name = (
            str(stats_cfg.get("timezone", "Europe/Moscow"))
            if isinstance(stats_cfg, dict)
            else "Europe/Moscow"
        )
        try:
            start, end, _preset = _summary_range(timezone_name)
        except ValueError as exc:
            abort(400, description=str(exc))
        lane_ids = selected_lanes()
        levels = request.args.getlist("level")
        result = query_log_events(db_path, start, end, lane_ids=lane_ids, levels=levels, limit=50000)
        _export_limit(result["summary"]["total"], 50000)
        period = _filename_period(start, end)
        payload = {"start": start, "end": end, "filters": {"lane_id": lane_ids, "level": levels}, **result}
        if file_format == "json":
            return _json_response(payload, f"log-events-{period}.json")
        headers = ["Полоса", "Дата и время", "Уровень", "Источник", "Сообщение", "Исходная строка"]
        rows = [
            [
                item.get("lane_id"),
                _format_db_datetime(item.get("event_ts")),
                item.get("level"),
                item.get("source"),
                item.get("message"),
                item.get("raw_line"),
            ]
            for item in result["rows"]
        ]
        if file_format == "csv":
            return _csv_response([headers, *rows], f"log-events-{period}.csv")
        text = [
            f"Ошибки и предупреждения {start:%d.%m.%Y %H:%M} — {end:%d.%m.%Y %H:%M}",
            f"Всего: {_metric_text(result['summary'], 'total')}",
            f"ERROR: {_metric_text(result['summary'], 'error')}",
            f"WARNING: {_metric_text(result['summary'], 'warning')}",
            "",
        ]
        text.extend(" | ".join(str(value or "") for value in row) for row in rows)
        return _text_response("\n".join(text), f"log-events-{period}.txt")

    @app.get("/lane/<lane_id>")
    @login_required
    def lane_view(lane_id: str):
        try:
            lane = get_config().get_lane(lane_id)
        except KeyError:
            abort(404)
        config = get_config()
        package_section = package_versions_config(config)
        package_current = lane_package_current(history_database_path(config), str(lane_id))
        service_section = service_monitor_config(config)
        return render_template(
            "lane.html",
            lane=lane,
            package_current=package_current,
            package_versions_enabled=bool(
                package_section.get("enabled", True) and effective_lane_packages(config, lane)
            ),
            package_refresh_minutes=int(package_section.get("refresh_interval_minutes", 30)),
            service_monitor_enabled=bool(service_section.get("enabled", True)),
            service_refresh_minutes=int(service_section.get("refresh_interval_minutes", 30)),
            node_services=lane_service_snapshot(config, lane),
            service_status_names=SERVICE_STATUS_NAMES,
        )

    @app.get("/lane/<lane_id>/package-versions")
    @login_required
    def lane_package_versions_view(lane_id: str):
        """Показать текущие версии и историю изменений одной полосы."""
        try:
            lane = get_config().get_lane(lane_id)
        except KeyError:
            abort(404)
        config = get_config()
        path = history_database_path(config)
        packages = effective_lane_packages(config, lane)
        return render_template(
            "lane_package_versions.html",
            package_versions_enabled=bool(package_versions_config(config).get("enabled", True) and packages),
            lane=lane,
            current=lane_package_current(path, lane_id),
            history=lane_package_history(path, lane_id),
            packages=packages,
        )

    @app.post("/lane/<lane_id>/package-versions/check")
    @login_required
    def lane_package_versions_check(lane_id: str):
        """Запустить внеплановую проверку пакетов выбранной полосы."""
        try:
            lane = get_config().get_lane(lane_id)
        except KeyError:
            abort(404)
        config_snapshot = get_config()
        if not package_versions_config(config_snapshot).get("enabled", True):
            flash("Проверка версий пакетов отключена в config.yml.", "warning")
            return redirect(url_for("lane_package_versions_view", lane_id=lane_id))
        packages = effective_lane_packages(config_snapshot, lane)
        if not packages:
            flash("В config.yml не задано ни одного пакета.", "warning")
            return redirect(url_for("lane_package_versions_view", lane_id=lane_id))

        def task(progress):
            payload = run_package_check(
                config_snapshot,
                [str(lane_id)],
                packages,
                progress_callback=progress,
            )
            progress(percent=90, stage="save", message="Сохранение истории версий")
            changes = record_package_results(history_database_path(config_snapshot), payload)
            return {"lane": str(lane_id), "packages": len(packages), "changes": changes}

        operation_id = submit_task(
            kind="packages.lane.check",
            title=f"Проверка пакетов: {lane.get('name', lane_id)}",
            task=task,
            total=max(1, len(packages)),
            lane_id=str(lane_id),
            metadata={"packages": packages},
            result_url=url_for("lane_package_versions_view", lane_id=lane_id),
        )
        return redirect(url_for("operation_view", operation_id=operation_id))

    @app.get("/log-events/group")
    @login_required
    def log_event_group_view():
        """Показать сообщения одного источника только в рамках одной полосы."""
        lane_id = request.args.get("lane_id", "").strip()
        source = request.args.get("source", "")
        if not lane_id:
            abort(400)
        try:
            lane = get_config().get_lane(lane_id)
        except KeyError:
            abort(404)
        stats_cfg = get_config().raw.get("statistics", {})
        timezone_name = (
            str(stats_cfg.get("timezone", "Europe/Moscow"))
            if isinstance(stats_cfg, dict)
            else "Europe/Moscow"
        )
        try:
            start, end, preset = _summary_range(timezone_name)
        except ValueError as exc:
            abort(400, description=str(exc))
        levels = request.args.getlist("level")
        result = query_log_events(
            db_path,
            start,
            end,
            lane_ids=[lane_id],
            levels=levels,
            sources=[source],
            limit=5000,
        )
        back_query = request.args.get("return_to", "")
        return_to = _safe_return_path(back_query, url_for("log_events_view"))
        return render_template(
            "log_event_group.html",
            lane=lane,
            source=source,
            result=result,
            preset=preset,
            period_form=_period_form_values(start, end),
            selected_levels=levels,
            return_to=return_to,
        )

    @app.get("/lane/<lane_id>/statistics")
    @login_required
    def lane_statistics_view(lane_id: str):
        try:
            lane = get_config().get_lane(lane_id)
        except KeyError:
            abort(404)
        filters, start, end, preset, period_form = _statistics_request_context(False)
        filters["lane_id"] = [str(lane_id)]
        query_started = monotonic_time.monotonic()
        dashboard = query_dashboard(db_path, start, end, [str(lane_id)], filters)
        details = _transaction_page(db_path, start, end, filters, lane_id=lane_id)
        log_event(
            LOG,
            logging.INFO,
            "statistics.lane.ready",
            "Статистика полосы рассчитана",
            lane=lane_id,
            transactions=dashboard["overall_all"].get("total", 0),
            duration_ms=int((monotonic_time.monotonic() - query_started) * 1000),
            start=start.isoformat(),
            end=end.isoformat(),
        )
        state = next((item for item in dashboard["states"] if str(item.get("lane_id")) == str(lane_id)), None)
        return render_template(
            "lane_statistics.html",
            lane=lane,
            dashboard=dashboard,
            transactions=details,
            state=state,
            preset=preset,
            period_form=period_form,
        )

    @app.post("/lane/<lane_id>/statistics/sync-mariadb")
    @login_required
    def lane_mariadb_sync(lane_id: str):
        try:
            lane = get_config().get_lane(lane_id)
            start_date = _parse_ru_date(request.form.get("start_date", ""), "Дата начала")
            end_date = _parse_ru_date(request.form.get("end_date", ""), "Дата окончания")
            start = datetime.combine(
                start_date, _parse_clock(request.form.get("start_time", "00:00"), "Время начала")
            )
            end = datetime.combine(
                end_date, _parse_clock(request.form.get("end_time", "23:59"), "Время окончания")
            )
            if start >= end:
                raise ValueError("Начало периода должно быть раньше окончания.")
            if end - start > timedelta(days=31):
                raise ValueError("Разовая сверка с MariaDB ограничена 31 сутками.")
        except KeyError:
            abort(404)
        except ValueError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("lane_statistics_view", lane_id=lane_id))

        if not resolve_mariadb_config(get_config(), lane).get("enabled"):
            flash("Сверка с MariaDB отключена для этой полосы.", "warning")
            return redirect(url_for("lane_statistics_view", lane_id=lane_id))

        def task(progress):
            progress(percent=5, stage="read", message=f"Полоса {lane_id}: чтение журналов")
            report = build_live_report_window(lane, start, end)
            progress(percent=75, stage="save", message=f"Полоса {lane_id}: запись результата")
            status_obj = MariaDBStatus(**report.mariadb_status)
            if not status_obj.connected:
                raise RuntimeError(status_obj.error or "Не удалось выполнить сверку MariaDB.")
            with connect(db_path) as connection:
                count = upsert_rows(db_path, lane_id, report.rows, connection=connection)
                update_mariadb_state(db_path, lane_id, status_obj, connection=connection)
            progress(percent=95, stage="finalize", message="Формирование результата")
            return {
                "processed": count,
                "matched": (report.mariadb_status or {}).get("matched_rows", 0),
                "mismatches": (report.mariadb_status or {}).get("mismatch_rows", 0),
            }

        operation_id = submit_task(
            kind="mariadb.sync",
            title=f"Сверка MariaDB: полоса {lane_id}",
            task=task,
            total=100,
            lane_id=str(lane_id),
            metadata={"start": start.isoformat(), "end": end.isoformat()},
            result_url=url_for(
                "lane_statistics_view",
                lane_id=lane_id,
                range="custom",
                start_date=start.strftime("%d.%m.%Y"),
                start_time=start.strftime("%H:%M"),
                end_date=end.strftime("%d.%m.%Y"),
                end_time=end.strftime("%H:%M"),
                filters_applied="1",
            ),
        )
        return redirect(url_for("operation_view", operation_id=operation_id))

    @app.get("/lane/<lane_id>/statistics/download/<scope>/<file_format>")
    @login_required
    def lane_statistics_download(lane_id: str, scope: str, file_format: str):
        if scope not in {"summary", "detail"} or file_format not in {"txt", "csv", "json"}:
            abort(404)
        try:
            lane = get_config().get_lane(lane_id)
        except KeyError:
            abort(404)
        filters, start, end, _preset, _form = _statistics_request_context(False)
        filters["lane_id"] = [str(lane_id)]
        period = _filename_period(start, end)
        lane_info = {"id": lane_id, "name": lane.get("name", lane_id)}
        if scope == "detail":
            result = query_transactions(
                db_path,
                start,
                end,
                filters,
                lane_id=str(lane_id),
                limit=10000,
                include_payload=True,
                sort=request.args.get("sort", "latest"),
            )
            _export_limit(result["total"], result["limit"])
            if file_format == "json":
                return _json_response(
                    {"lane": lane_info, "start": start, "end": end, "filters": filters, **result},
                    f"lane-{lane_id}-detail-{period}.json",
                )
            headers = [
                "Время",
                "№",
                "vehicleuuid",
                "PAN",
                "ГРНЗ",
                "Антенны",
                "Петли",
                "ENTRY",
                "PAYMENT",
                "EXIT",
                "Pre",
                "Post",
                "Классификатор",
                "pasage_observ_code",
                "mop_observ_code",
                "mop_type",
                "MariaDB",
                "Ошибки",
            ]
            data = [
                [
                    _format_db_datetime(r["transaction_ts"]),
                    r["transaction_count"],
                    r["vehicleuuid"],
                    r["mop_number"],
                    r["effective_plate"],
                    r["antenna_code"],
                    r["loop_code"],
                    r["loop_entry_count"],
                    r["loop_payment_count"],
                    r["loop_exit_count"],
                    r["pre_class"],
                    r["post_class"],
                    r["classifier_status"],
                    r["pasage_observ_code"],
                    r["mop_observ_code"],
                    r["mop_type"],
                    r["mariadb_status"],
                    ", ".join(r["issues"]),
                ]
                for r in result["rows"]
            ]
            if file_format == "csv":
                return _csv_response([headers, *data], f"lane-{lane_id}-detail-{period}.csv")
            text = [
                f"{lane.get('name', lane_id)}: детальный отчёт {start:%d.%m.%Y %H:%M} — {end:%d.%m.%Y %H:%M}",
                "",
                " | ".join(headers),
            ]
            text.extend(" | ".join(str(value) for value in row) for row in data)
            return _text_response("\n".join(text), f"lane-{lane_id}-detail-{period}.txt")
        dashboard = query_dashboard(db_path, start, end, [str(lane_id)], filters)
        values = dashboard["overall_all"]
        payload = {
            "lane": lane_info,
            "start": start,
            "end": end,
            "filters": filters,
            "statistics": values,
            "payment_breakdown": dashboard["payment_breakdown"],
            "timeline": dashboard["timeline"],
        }
        if file_format == "json":
            return _json_response(payload, f"lane-{lane_id}-summary-{period}.json")
        rows = [["Показатель", "Количество", "Процент"]]
        labels = {
            "total": "Проезды",
            "with_plate": "С ГРНЗ",
            "without_plate": "Без ГРНЗ",
            "entry_read": "Считано на въезде",
            "exit_read": "Считано на выезде",
            "both": "Обе антенны",
            "entry_only": "Только въезд",
            "exit_only": "Только выезд",
            "neither": "Ни одна",
            "classifier_ok": "Классы совпали",
            "classifier_problem": "Ошибки классификации",
            "loop_complete": "Сработали все петли",
            "loop_partial": "Сработала часть петель",
            "loop_none": "Сработки петель отсутствуют",
            "loop_anomaly": "Аномалия петель",
            "loop_entry_detected": "ENTRY сработала",
            "loop_payment_detected": "PAYMENT сработала",
            "loop_exit_detected": "EXIT сработала",
        }
        for key, label in labels.items():
            rows.append(
                [
                    label,
                    values.get(key, 0),
                    values.get(f"{key}_pct", 100.0 if key == "total" and values.get(key, 0) else 0.0),
                ]
            )
        if file_format == "csv":
            return _csv_response(rows, f"lane-{lane_id}-summary-{period}.csv")
        return _text_response(
            "\n".join(" | ".join(str(v) for v in row) for row in rows), f"lane-{lane_id}-summary-{period}.txt"
        )

    @app.get("/lane/<lane_id>/statistics/transaction")
    @login_required
    def transaction_detail_view(lane_id: str):
        if lane_id not in configured_lanes:
            abort(404)
        item = query_transaction(
            db_path,
            lane_id,
            request.args.get("ts", ""),
            request.args.get("vehicleuuid", ""),
            request.args.get("transaction_count", ""),
        )
        if item is None:
            abort(404)
        try:
            lane = get_config().get_lane(lane_id)
        except KeyError:
            abort(404)
        photo_result = fetch_photo_metadata(get_config(), lane, item).as_dict()
        return_to = _safe_return_path(
            request.args.get("return_to", ""),
            url_for("lane_statistics_view", lane_id=lane_id),
        )
        return render_template(
            "transaction_detail.html",
            lane=lane,
            item=item,
            photo_result=photo_result,
            return_to=return_to,
        )

    @app.get("/lane/<lane_id>/statistics/transaction/photo")
    @login_required
    def transaction_photo_view(lane_id: str):
        """Отдать одну фотографию из MariaDB после проверки транзакции."""
        if lane_id not in configured_lanes:
            abort(404)
        item = query_transaction(
            db_path,
            lane_id,
            request.args.get("ts", ""),
            request.args.get("vehicleuuid", ""),
            request.args.get("transaction_count", ""),
        )
        if item is None:
            abort(404)
        try:
            lane = get_config().get_lane(lane_id)
            data, mime_type = fetch_photo_blob(
                get_config(),
                lane,
                item,
                request.args.get("photo_id", ""),
            )
        except KeyError:
            abort(404)
        except FileNotFoundError:
            abort(404)
        except Exception as exc:
            log_event(
                LOG,
                logging.ERROR,
                "photo.fetch.error",
                "Ошибка получения фотографии из MariaDB",
                lane=lane_id,
                error=str(exc),
            )
            abort(502)
        response = Response(data, mimetype=mime_type)
        response.headers["Cache-Control"] = "private, max-age=300"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/lane/<lane_id>/statistics/transaction/<file_format>")
    @login_required
    def transaction_download(lane_id: str, file_format: str):
        if file_format not in {"txt", "json"}:
            abort(404)
        if lane_id not in configured_lanes:
            abort(404)
        item = query_transaction(
            db_path,
            lane_id,
            request.args.get("ts", ""),
            request.args.get("vehicleuuid", ""),
            request.args.get("transaction_count", ""),
        )
        if item is None:
            abort(404)
        base = f"lane-{lane_id}-transaction-{item.get('transaction_count') or item.get('vehicleuuid')}"
        if file_format == "json":
            return _json_response(item, base + ".json")
        return _text_response(_transaction_text(item), base + ".txt")

    @app.post("/lane/<lane_id>/services/check")
    @login_required
    def lane_services_check(lane_id: str):
        """Запустить внеплановую проверку всех служб выбранной полосы."""
        config_snapshot = get_config()
        try:
            lane = config_snapshot.get_lane(lane_id)
        except KeyError:
            abort(404)
        if not service_monitor_config(config_snapshot).get("enabled", True):
            flash("Контроль служб отключён в config.yml.", "warning")
            return redirect(url_for("lane_view", lane_id=lane_id))

        def task(progress):
            payload = run_service_check(
                config_snapshot,
                [str(lane_id)],
                progress_callback=progress,
            )
            progress(percent=92, stage="save", message="Сохранение статусов служб")
            changes = record_service_results(status_database_path(config_snapshot), payload)
            services = sum(len(item.get("services", {})) for item in payload.get("items", []))
            return {"lane": str(lane_id), "services": services, "changes": changes}

        operation_id = submit_task(
            kind="services.lane.check",
            title=f"Проверка служб: {lane.get('name', lane_id)}",
            task=task,
            total=100,
            lane_id=str(lane_id),
            metadata={
                "return_url": url_for("lane_view", lane_id=lane_id),
                "return_label": "← Вернуться на карточку полосы",
            },
            result_url=url_for("lane_view", lane_id=lane_id),
        )
        return redirect(url_for("operation_view", operation_id=operation_id))

    def resolve_service(lane_id: str, service_id: str):
        """Найти независимую службу полосы или вернуть HTTP 404."""
        try:
            return get_lane_service(get_config(), lane_id, service_id)
        except KeyError:
            abort(404)

    @app.get("/lane/<lane_id>/services/<service_id>")
    @login_required
    def lane_service_view(lane_id: str, service_id: str):
        """Показать карточку службы, текущее состояние и историю переходов."""
        lane, service = resolve_service(lane_id, service_id)
        snapshot = next(
            (
                item
                for item in lane_service_snapshot(get_config(), lane)
                if str(item.get("service_id")) == service_id
            ),
            {**service, "service_id": service_id, "status": "not_checked"},
        )
        return render_template(
            "service.html",
            lane=lane,
            service=service,
            current=snapshot,
            history=lane_service_history(
                status_database_path(get_config()),
                lane_id,
                service_id,
                limit=100,
            ),
            service_status_names=SERVICE_STATUS_NAMES,
        )

    def service_action(view_func):
        """Разрешить действие только для службы из проверенной конфигурации."""

        @wraps(view_func)
        @login_required
        def wrapper(lane_id: str, service_id: str):
            lane, service = resolve_service(lane_id, service_id)
            return view_func(lane, service)

        return wrapper

    def submit_service_operation(
        lane: dict,
        service: dict,
        *,
        kind: str,
        title: str,
        command: str,
    ):
        """Поставить SSH-действие службы в очередь с отображением прогресса."""
        config_snapshot = get_config()
        lane_id = str(lane.get("id", ""))
        service_id = str(service.get("id", ""))
        ssh_settings = config_snapshot.merged_ssh(lane)
        return_url = url_for(
            "lane_service_view",
            lane_id=lane_id,
            service_id=service_id,
        )

        def task(progress):
            progress(percent=10, stage="connect", message=f"Полоса {lane_id}: подключение по SSH")
            executor = SSHExecutor(ssh_settings)
            progress(percent=30, stage="execute", message=f"{title}: выполнение команды")
            result = executor.run(command)
            progress(percent=80, stage="refresh", message="Обновление сохранённого статуса")
            try:
                payload = run_service_check(config_snapshot, [lane_id])
                record_service_results(status_database_path(config_snapshot), payload)
            except Exception:
                LOG.exception("Не удалось обновить статусы после выполнения команды")
            progress(percent=95, stage="result", message="Подготовка результата")
            return {
                "lane_id": lane_id,
                "service_id": service_id,
                "command": result.command,
                "stdout": result.stdout,
                "stderr": result.stderr,
                "exit_code": result.exit_code,
            }

        operation_id = submit_task(
            kind=kind,
            title=f"{title}: {lane.get('name', lane_id)} / {service.get('name', service_id)}",
            task=task,
            total=100,
            lane_id=lane_id,
            resource=_restart_resource(kind, ssh_settings, service["unit"]),
            metadata={
                "service_id": service_id,
                "return_url": return_url,
                "return_label": "← Вернуться к службе",
            },
        )
        return redirect(url_for("operation_view", operation_id=operation_id))

    @app.post("/lane/<lane_id>/services/<service_id>/status")
    @service_action
    def lane_service_status_action(lane: dict, service: dict):
        """Получить подробный systemctl status выбранной службы."""
        return submit_service_operation(
            lane,
            service,
            kind="service.status",
            title="Статус службы",
            command=service_status_command(str(service["unit"])),
        )

    @app.post("/lane/<lane_id>/services/<service_id>/logs")
    @service_action
    def lane_service_logs_action(lane: dict, service: dict):
        """Получить последние строки настроенного журнала службы."""
        return submit_service_operation(
            lane,
            service,
            kind="service.logs",
            title="Журнал службы",
            command=log_command(dict(service["log"]), str(service["unit"])),
        )

    @app.post("/lane/<lane_id>/services/<service_id>/restart")
    @service_action
    def lane_service_restart_action(lane: dict, service: dict):
        """Безопасно перезапустить выбранную systemd-службу."""
        return submit_service_operation(
            lane,
            service,
            kind="service.restart",
            title="Перезапуск службы",
            command=service_restart_command(
                str(service["unit"]),
                use_sudo=bool(service.get("restart_use_sudo", True)),
            ),
        )

    def resolve(lane_id: str, equipment_id: str):
        try:
            return get_config().get_equipment(lane_id, equipment_id)
        except KeyError:
            abort(404)

    @app.get("/lane/<lane_id>/equipment/<equipment_id>")
    @login_required
    def equipment_view(lane_id: str, equipment_id: str):
        lane, equipment = resolve(lane_id, equipment_id)
        return render_template(
            "equipment.html",
            lane=lane,
            equipment=equipment,
            web_url=_safe_web_url(equipment, lane),
            result=None,
            action_name=None,
        )

    def equipment_action(view_func):
        @wraps(view_func)
        @login_required
        def wrapper(lane_id: str, equipment_id: str):
            lane, equipment = resolve(lane_id, equipment_id)
            return view_func(lane, equipment)

        return wrapper

    def render_action(
        lane: dict, equipment: dict, action_name: str, result: SSHResult | None, error: str | None = None
    ):
        if error:
            flash(error, "danger")
        return render_template(
            "equipment.html",
            lane=lane,
            equipment=equipment,
            web_url=_safe_web_url(equipment, lane),
            result=result,
            action_name=action_name,
        )

    def submit_equipment_operation(
        lane: dict,
        equipment: dict,
        *,
        kind: str,
        title: str,
        command: str,
    ):
        """Поставить SSH-действие оборудования в очередь с реальным прогрессом."""
        lane_id = str(lane.get("id", ""))
        equipment_id = str(equipment.get("id", ""))
        ssh_settings = get_config().merged_ssh(lane, equipment)

        def task(progress):
            progress(percent=10, stage="connect", message=f"Полоса {lane_id}: подключение по SSH")
            executor = SSHExecutor(ssh_settings)
            progress(percent=30, stage="execute", message=f"{title}: выполнение команды")
            result = executor.run(command)
            progress(percent=90, stage="result", message="Подготовка результата")
            return {
                "lane_id": lane_id,
                "equipment_id": equipment_id,
                "command": result.command,
                "stdout": result.stdout,
                "stderr": result.stderr,
                "exit_code": result.exit_code,
            }

        operation_id = submit_task(
            kind=kind,
            title=f"{title}: {lane.get('name', lane_id)} / {equipment.get('name', equipment_id)}",
            task=task,
            total=100,
            lane_id=lane_id,
            resource=_restart_resource(kind, ssh_settings, equipment.get("service", "")),
            metadata={"equipment_id": equipment_id},
        )
        return redirect(url_for("operation_view", operation_id=operation_id))

    @app.post("/lane/<lane_id>/equipment/<equipment_id>/status")
    @equipment_action
    def status_action(lane: dict, equipment: dict):
        service = equipment.get("service")
        if not service:
            return render_action(
                lane, equipment, "Статус службы", None, "Для оборудования не задано имя службы."
            )
        return submit_equipment_operation(
            lane,
            equipment,
            kind="equipment.status",
            title="Статус службы",
            command=service_status_command(str(service)),
        )

    @app.post("/lane/<lane_id>/equipment/<equipment_id>/restart")
    @equipment_action
    def restart_action(lane: dict, equipment: dict):
        service = equipment.get("service")
        if not service:
            return render_action(
                lane, equipment, "Перезапуск службы", None, "Для оборудования не задано имя службы."
            )
        return submit_equipment_operation(
            lane,
            equipment,
            kind="equipment.restart",
            title="Перезапуск службы",
            command=service_restart_command(
                str(service),
                use_sudo=bool(equipment.get("restart_use_sudo", True)),
            ),
        )

    @app.post("/lane/<lane_id>/equipment/<equipment_id>/logs")
    @equipment_action
    def logs_action(lane: dict, equipment: dict):
        log_cfg = equipment.get("log")
        if not isinstance(log_cfg, dict):
            return render_action(
                lane, equipment, "Последние строки лога", None, "Для оборудования не настроен источник лога."
            )
        return submit_equipment_operation(
            lane,
            equipment,
            kind="equipment.logs",
            title="Чтение журнала",
            command=log_command(log_cfg, str(equipment.get("service") or "")),
        )

    def build_live_report_window(lane: dict, start: datetime, end: datetime) -> AntennaReport:
        report_cfg = lane.get("antenna_report")
        if not isinstance(report_cfg, dict):
            raise SSHExecutionError("Для полосы не настроен antenna_report.")
        timeout = int(report_cfg.get("command_timeout", 180))
        ssh = report_ssh(get_config(), lane, report_cfg, timeout)
        max_bytes = int(report_cfg.get("max_output_bytes", 64 * 1024 * 1024))
        result = read_window(ssh, report_cfg, start, end, max_bytes)
        loop_cfg = get_config().raw.get("statistics", {}).get("loop_analysis", {})
        rows = parse_rows(report_cfg, result.stdout, start, end, loop_cfg)
        rows, mariadb_status = enrich_rows(get_config(), lane, rows)
        return AntennaReport(
            selected_date=start.date(),
            rows=rows,
            raw_text=result.stdout,
            source_stderr=result.stderr,
            truncated=False,
            mariadb_status=mariadb_status.as_dict(),
        )

    def build_live_report(lane: dict, selected_date: date) -> AntennaReport:
        start = datetime.combine(selected_date, time.min)
        return build_live_report_window(lane, start, start + timedelta(days=1))

    def resolve_report_lane(lane_id: str) -> tuple[dict, dict]:
        try:
            lane = get_config().get_lane(lane_id)
        except KeyError:
            abort(404)
        report_cfg = lane.get("antenna_report")
        if not isinstance(report_cfg, dict):
            abort(404)
        return lane, report_cfg

    @app.get("/lane/<lane_id>/antenna-report")
    @login_required
    def antenna_report_view(lane_id: str):
        lane, report_cfg = resolve_report_lane(lane_id)
        selected_date = _report_date(
            request.args.get("date"), str(report_cfg.get("timezone", "Europe/Moscow"))
        )
        antenna_filter = request.args.get("antenna", "all")
        plate_filter = request.args.get("plate", "all")
        observ_filter = request.args.get("observ", "all")
        report = None
        filtered_rows = []
        filtered_summary = summarize_rows([])
        if request.args.get("run") == "1" or request.args.get("date"):
            try:
                report = build_live_report(lane, selected_date)
                filtered_rows = filter_report_rows(report.rows, antenna_filter, plate_filter, observ_filter)
                filtered_summary = summarize_rows(filtered_rows)
            except Exception as exc:
                LOG.exception("Antenna report failed")
                flash(f"Не удалось сформировать отчёт: {exc}", "danger")
        return render_template(
            "antenna_report.html",
            lane=lane,
            report_cfg=report_cfg,
            selected_date=selected_date.isoformat(),
            selected_date_display=selected_date.strftime("%d.%m.%Y"),
            report=report,
            filtered_rows=filtered_rows[:200],
            filtered_rows_total=len(filtered_rows),
            display_limit=200,
            filtered_summary=filtered_summary,
            antenna_filter=antenna_filter,
            plate_filter=plate_filter,
            observ_filter=observ_filter,
        )

    @app.get("/lane/<lane_id>/antenna-report/download/<file_format>")
    @login_required
    def antenna_report_download(lane_id: str, file_format: str):
        if file_format not in {"txt", "csv"}:
            abort(404)
        lane, report_cfg = resolve_report_lane(lane_id)
        selected_date = _report_date(
            request.args.get("date"), str(report_cfg.get("timezone", "Europe/Moscow"))
        )
        try:
            source = build_live_report(lane, selected_date)
            rows = filter_report_rows(
                source.rows,
                request.args.get("antenna", "all"),
                request.args.get("plate", "all"),
                request.args.get("observ", "all"),
            )
            report = AntennaReport(
                selected_date,
                rows,
                source.raw_text,
                source.source_stderr,
                source.truncated,
                source.mariadb_status,
            )
        except Exception as exc:
            flash(f"Не удалось выгрузить отчёт: {exc}", "danger")
            return redirect(url_for("antenna_report_view", lane_id=lane_id, date=selected_date.isoformat()))
        content = render_csv_report(report) if file_format == "csv" else render_text_report(lane, report)
        mimetype = "text/csv; charset=utf-8" if file_format == "csv" else "text/plain; charset=utf-8"
        return Response(
            content,
            mimetype=mimetype,
            headers={
                "Content-Disposition": f'attachment; filename="lane-{lane_id}-antenna-{selected_date}.{file_format}"'
            },
        )

    @app.get("/lane/<lane_id>/classifier-report")
    @login_required
    def classifier_report_view(lane_id: str):
        lane, report_cfg = resolve_report_lane(lane_id)
        selected_date = _report_date(
            request.args.get("date"), str(report_cfg.get("timezone", "Europe/Moscow"))
        )
        classifier_filter = request.args.get("classifier", "all")
        observ_filter = request.args.get("observ", "all")
        report = None
        filtered_rows = []
        filtered_summary = summarize_rows([])
        if request.args.get("run") == "1" or request.args.get("date"):
            try:
                report = build_live_report(lane, selected_date)
                filtered_rows = filter_classifier_rows(report.rows, classifier_filter, observ_filter)
                filtered_summary = summarize_rows(filtered_rows)
            except Exception as exc:
                LOG.exception("Classifier report failed")
                flash(f"Не удалось сформировать отчёт: {exc}", "danger")
        return render_template(
            "classifier_report.html",
            lane=lane,
            report_cfg=report_cfg,
            selected_date=selected_date.isoformat(),
            selected_date_display=selected_date.strftime("%d.%m.%Y"),
            report=report,
            filtered_rows=filtered_rows[:200],
            filtered_rows_total=len(filtered_rows),
            display_limit=200,
            filtered_summary=filtered_summary,
            classifier_filter=classifier_filter,
            observ_filter=observ_filter,
        )

    @app.get("/lane/<lane_id>/classifier-report/download/<file_format>")
    @login_required
    def classifier_report_download(lane_id: str, file_format: str):
        if file_format not in {"txt", "csv"}:
            abort(404)
        lane, report_cfg = resolve_report_lane(lane_id)
        selected_date = _report_date(
            request.args.get("date"), str(report_cfg.get("timezone", "Europe/Moscow"))
        )
        try:
            source = build_live_report(lane, selected_date)
            rows = filter_classifier_rows(
                source.rows, request.args.get("classifier", "all"), request.args.get("observ", "all")
            )
            report = AntennaReport(
                selected_date,
                rows,
                source.raw_text,
                source.source_stderr,
                source.truncated,
                source.mariadb_status,
            )
        except Exception as exc:
            flash(f"Не удалось выгрузить отчёт: {exc}", "danger")
            return redirect(
                url_for("classifier_report_view", lane_id=lane_id, date=selected_date.isoformat())
            )
        content = (
            render_classifier_csv_report(report)
            if file_format == "csv"
            else render_classifier_text_report(lane, report)
        )
        mimetype = "text/csv; charset=utf-8" if file_format == "csv" else "text/plain; charset=utf-8"
        return Response(
            content,
            mimetype=mimetype,
            headers={
                "Content-Disposition": f'attachment; filename="lane-{lane_id}-classifier-{selected_date}.{file_format}"'
            },
        )

    @app.errorhandler(400)
    @app.errorhandler(422)
    def invalid_request(error):
        return render_template("error.html", code=error.code, message=error.description), error.code

    @app.errorhandler(sqlite3.OperationalError)
    @app.errorhandler(FileNotFoundError)
    def storage_unavailable(error):
        LOG.warning("Временная недоступность данных: %s", error)
        return render_template(
            "error.html", code=503, message="Данные пока недоступны. Проверьте состояние сборщиков."
        ), 503

    @app.errorhandler(404)
    def not_found(_error):
        return render_template("error.html", code=404, message="Объект не найден."), 404

    @app.errorhandler(500)
    def server_error(error):
        LOG.exception("Unhandled application error: %s", error)
        return render_template("error.html", code=500, message="Внутренняя ошибка приложения."), 500

    return app
