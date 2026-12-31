#!/usr/bin/env bash
# Prueba de verdad: arma la imagen, la levanta con compose y una canción, y revisa que responda y pida contraseña.
set -euo pipefail
cd "$(dirname "$0")/.."
tmp=$(mktemp -d) && chmod 777 "$tmp"
export COMPOSE_PROJECT_NAME=fonola-humo MUSIC="$tmp" FONOLA_PASSWORD='clave de prueba' PORT="${PORT:-18765}" PUID="${PUID:-$(id -u)}" PGID="${PGID:-$(id -g)}"
trap 'docker compose down -v >/dev/null 2>&1; rm -rf "$tmp"' EXIT

imagen=$(docker compose config --images)
docker build -q -t "$imagen" .
docker run --rm --user "$PUID:$PGID" -v "$tmp:/music" --entrypoint ffmpeg "$imagen" -v error -f lavfi -i sine=duration=2 \
  -metadata title=Sol -metadata artist=Ana "/music/Ana - Sol.mp3"
docker compose up -d --pull never
url="http://127.0.0.1:$PORT"
for _ in $(seq 30); do curl -fsS "$url/health" >/dev/null 2>&1 && break; sleep 1; done

[ "$(curl -s -o /dev/null -w '%{http_code}' "$url/api/fonola/info")" = 401 ] || { echo "no pidió contraseña"; exit 1; }
for _ in $(seq 30); do
  info=$(curl -fsS -u "fonola:$FONOLA_PASSWORD" "$url/api/fonola/info")
  case "$info" in *'"tracks":1'*) break ;; esac
  sleep 1
done
echo "$info"
case "$info" in *'"downloads":false'*'"tracks":1'*) ;; *) docker compose logs; exit 1 ;; esac
curl -fsS -u "fonola:$FONOLA_PASSWORD" --compressed "$url/api/fonola/library" | grep -q '"Sol"'
echo "bien: responde, pide contraseña y ve la canción"
