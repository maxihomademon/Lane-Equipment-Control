"""Публичная фабрика Flask-приложения."""


def create_app():
    """Создать и вернуть настроенное Flask-приложение."""
    from .web import create_app as factory

    return factory()


__all__ = ["create_app"]
