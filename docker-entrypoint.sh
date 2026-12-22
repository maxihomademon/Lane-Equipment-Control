#!/bin/sh
set -eu
umask 077
echo "[startup] Lane Equipment Control $(cat /app/BUILD_VERSION)"
install -d -m 0750 -o app -g app /data
install -d -m 0750 -o root -g app /app/config
install -m 0600 -o app -g app /config-source/config.yml /app/config/config.yml
install -d -m 0700 -o app -g app /home/app/.ssh
for name in id_rsa known_hosts; do
    if [ -f "/ssh-source/$name" ]; then
        install -m 0600 -o app -g app "/ssh-source/$name" "/home/app/.ssh/$name"
    fi
done

# Постоянный секрет нужен только веб-процессу и должен совпадать у всех его workers.
if [ "$1" = gunicorn ] && [ -z "${SECRET_KEY:-}" ]; then
    state=/var/lib/lane-equipment-control
    install -d -m 0700 -o app -g app "$state"
    if [ ! -s "$state/secret_key" ]; then
        python -c 'import secrets; print(secrets.token_urlsafe(64))' > "$state/secret_key.tmp"
        mv -f "$state/secret_key.tmp" "$state/secret_key"
    fi
    SECRET_KEY=$(cat "$state/secret_key")
    [ -n "$SECRET_KEY" ] || { echo "Пустой ключ сессий" >&2; exit 1; }
    export SECRET_KEY
fi
exec gosu app "$@"
