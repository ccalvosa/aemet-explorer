#!/usr/bin/env bash
# Publica el histórico horario (data/hourly/*.bin, generado con build_hourly.py) en la
# rama «hourly-hist» del repo, como un único commit (push forzado: la rama no guarda
# historial). La web lo lee de raw.githubusercontent.com/<repo>/hourly-hist/{id}.bin.
#
# Después hay que subir a main data/hourly/index.json (el catálogo, con «hist_end»),
# que usan la web y el workflow diario.
#
# Uso:  scripts/publish_hourly_hist.sh [remote]      (por defecto, la URL de «origin»)
set -euo pipefail

cd "$(dirname "$0")/.."
REMOTE="${1:-$(git remote get-url origin)}"
SRC="$PWD/data/hourly"
n=$(find "$SRC" -maxdepth 1 -name '*.bin' | wc -l)
[ "$n" -gt 0 ] || { echo "No hay ficheros .bin en $SRC" >&2; exit 1; }

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
cp "$SRC"/*.bin "$SRC"/index.json "$TMP"/
cd "$TMP"
git init -q
git checkout -q -b hourly-hist
git add .
git -c user.name="$(git -C "$OLDPWD" config user.name || echo aemet-bot)" \
    -c user.email="$(git -C "$OLDPWD" config user.email || echo actions@users.noreply.github.com)" \
    commit -q -m "hourly-hist: histórico horario de $n estaciones"
echo "Subiendo $n estaciones ($(du -sh . | cut -f1)) a la rama hourly-hist…"
git push -f "$REMOTE" hourly-hist
echo "Hecho."
