#!/usr/bin/env python3
from getpass import getpass

from werkzeug.security import generate_password_hash

password = getpass("Новый пароль: ")
repeat = getpass("Повторите пароль: ")
if not password:
    raise SystemExit("Пароль не может быть пустым.")
if password != repeat:
    raise SystemExit("Пароли не совпадают.")
print(generate_password_hash(password))
