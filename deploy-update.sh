#!/usr/bin/env bash
# До завершения проверок не трогаем работающие контейнеры и их тома.
set -Eeuo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
check=false
build=true
for arg in "$@"; do
    case "$arg" in
        --check) check=true ;;
        --no-build) build=false ;;
        -h|--help) echo "Использование: ./deploy-update.sh [--check] [--no-build]"; exit 0 ;;
        *) echo "Неизвестный параметр: $arg" >&2; exit 2 ;;
    esac
done
for file in BUILD_VERSION config/config.yml ssh/id_rsa; do
    [[ -s "$file" ]] || { echo "Не найден или пуст $file. См. README.md." >&2; exit 1; }
done
version=$(<BUILD_VERSION)
image="lane-equipment-control:$version"
docker compose config --quiet
images=$(docker compose config --images | sort -u)
[[ "$images" = "$image" ]] || { echo "Тег образа не совпадает с BUILD_VERSION." >&2; exit 1; }
if "$build"; then
    docker compose build lane-equipment-control
else
    docker image inspect "$image" >/dev/null
fi
docker run --rm --network none --read-only --entrypoint python \
    -v "$PWD/config:/config-source:ro" -v "$PWD/ssh:/ssh-source:ro" \
    "$image" scripts/validate_config.py /config-source/config.yml \
    --ssh-dir /ssh-source --expect-version "$version"
if "$check"; then
    echo "Проверка $version завершена. Рабочие контейнеры не изменены."
    exit 0
fi
docker compose up -d --wait --wait-timeout 120 --no-build --pull never --force-recreate
docker compose ps
