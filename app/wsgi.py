"""WSGI-точка входа для Gunicorn."""

from .web import create_app

app = create_app()
