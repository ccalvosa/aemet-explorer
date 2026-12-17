#!/usr/bin/env python3
"""
Ventana reciente de los datos horarios (BNDC) de cada estación, para la pestaña «Horario».

El histórico horario está en data/hourly/{id}.bin (build_hourly.py, hasta «hist_end»).
Este script descarga cada día el producto horario de AEMET de cada estación
(/valores/climatologicos/horarios/datos/historicos/estacion/{id}: un ZIP con todo
el registro; AEMET lo actualiza una vez al día con ~4 días de retraso) y guarda solo
las horas desde unos días antes de «hist_end» (o de los últimos --min-days días si
el histórico es más reciente):

    {output-dir}/{id}.bin      mismo formato que el histórico (hourly_format.py)
    {output-dir}/index.json    {"generated", "start", "stations": {id: última hora}}

La web lo fusiona con el histórico (la ventana reciente manda). Si una estación
falla, se conserva su fichero previo (--previous-dir); si AEMET está caída del
todo, el script termina sin error y no cambia nada.

Uso:
    export AEMET_API_KEY="..."
    python scripts/update_hourly.py --index data/hourly/index.json \
        --previous-dir prev --output-dir out
"""

import argparse
import array
import csv
import io
import json
import os
import shutil
import sys
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
from hourly_format import (CSV_COLS, NULL, VARS, decode, encode, hour_index,  # noqa: E402
                           hour_label)

API = ("https://opendata.aemet.es/opendata/api/valores/climatologicos/horarios/"
       "datos/historicos/estacion/{id}")


class NoData(Exception):
    pass


def get(url, params=None, tries=6, binary=False):
    last = None
    for attempt in range(tries):
        try:
            r = requests.get(url, params=params, timeout=120,
                             headers={"User-Agent": "aemet-explorer-bot"})
            if r.status_code == 404 and not binary:
                return r.json()
            if r.status_code in (429, 500, 502, 503, 504):
                raise RuntimeError(f"HTTP {r.status_code}")
            r.raise_for_status()
            return r.content if binary else r.json()
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(min(2 ** attempt * 5, 90))
    raise RuntimeError(f"{last}")


def fetch_csv(sid, api_key):
    meta = get(API.format(id=sid), params={"api_key": api_key})
    if not meta.get("datos"):
        if meta.get("estado") == 404:
            raise NoData(meta.get("descripcion", "sin datos"))
        raise RuntimeError(f"sin URL de datos: {meta}")
    body = get(meta["datos"], binary=True)
    if not body.startswith(b"PK"):
        raise RuntimeError(f"respuesta inesperada: {body[:200]!r}")
    with zipfile.ZipFile(io.BytesIO(body)) as z:
        names = [n for n in z.namelist() if n.lower().endswith(".csv")]
        if not names:
            raise RuntimeError("ZIP sin CSV")
        raw = z.read(names[0])
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("iso-8859-15")


def parse_window(text, start):
    """{var: {hidx: valor escalado}} de las filas con hora >= start."""
    from hourly_format import parse_value
    rows = csv.reader(io.StringIO(text), delimiter=";")
    head = next(rows)
    col = {h.strip(): i for i, h in enumerate(head)}
    iy, im, idd, ih = col["Ao"], col["Mes"], col["Dia"], col["Hora"]
    vcols = {v: col[c] for v, c in CSV_COLS.items() if c in col}
    out = {v: {} for v in vcols}
    for r in rows:
        try:
            hi = hour_index(int(r[iy]), int(r[im]), int(r[idd]), int(r[ih]))
        except (ValueError, IndexError):
            continue
        if hi < start:
            continue
        for v, i in vcols.items():
            x = parse_value(v, r[i] if i < len(r) else "")
            if x is not None:
                out[v][hi] = x
    return out


def read_previous(path, start):
    if not path.exists():
        return {}
    try:
        head, data = decode(path.read_bytes())
    except Exception:  # noqa: BLE001
        return {}
    h0 = hour_index(*map(int, head["start"][:10].split("-")), int(head["start"][11:13]))
    out = {}
    for v, vals in data.items():
        out[v] = {h0 + k: x for k, x in enumerate(vals) if x is not None and h0 + k >= start}
    return out


def write_station(sid, data, start, path):
    vars_ = [v for v in VARS if data.get(v)]
    if not vars_:
        return None
    last = max(max(data[v]) for v in vars_)
    n = last - start + 1
    blocks = {}
    for v in vars_:
        a = array.array("h", [NULL]) * n
        for hi, x in data[v].items():
            a[hi - start] = x
        if sys.byteorder != "little":
            a.byteswap()
        blocks[v] = a.tobytes()
    path.write_bytes(encode(sid, start, n, blocks))
    return last


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--index", type=Path, required=True, help="data/hourly/index.json")
    ap.add_argument("--previous-dir", type=Path, help="ficheros de la ejecución anterior")
    ap.add_argument("--output-dir", type=Path, required=True)
    ap.add_argument("--overlap-days", type=int, default=7,
                    help="días antes de hist_end que se vuelven a pedir")
    ap.add_argument("--min-days", type=int, default=30, help="ventana mínima en días")
    ap.add_argument("--sleep", type=float, default=0.5)
    ap.add_argument("--max-minutes", type=float, default=300,
                    help="tiempo máximo; las estaciones pendientes conservan su fichero previo")
    ap.add_argument("--station", action="append", help="solo esta(s) estación(es)")
    args = ap.parse_args()

    api_key = os.environ.get("AEMET_API_KEY")
    if not api_key:
        sys.exit("Define AEMET_API_KEY.")

    idx = json.load(open(args.index))
    ids = list(idx["stations"])
    if args.station:
        ids = [s for s in ids if s in set(args.station)]
    hist_end = datetime.strptime(idx["hist_end"][:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    start_day = min(hist_end - timedelta(days=args.overlap_days), today - timedelta(days=args.min_days))
    start = hour_index(start_day.year, start_day.month, start_day.day, 0)
    print(f"Ventana desde {hour_label(start)} · {len(ids)} estaciones", flush=True)

    args.output_dir.mkdir(parents=True, exist_ok=True)
    prev_dir = args.previous_dir
    prev_index = {}
    if prev_dir and (prev_dir / "index.json").exists():
        try:
            prev_index = json.load(open(prev_dir / "index.json")).get("stations", {})
        except Exception:  # noqa: BLE001
            prev_index = {}

    t0 = time.time()
    last_of, ok, kept, nodata, failed = {}, 0, 0, 0, 0
    for k, sid in enumerate(ids, 1):
        out_path = args.output_dir / f"{sid}.bin"
        prev_path = prev_dir / f"{sid}.bin" if prev_dir else None

        def keep_previous():
            if prev_path and prev_path.exists() and sid in prev_index:
                if prev_path.resolve() != out_path.resolve():
                    shutil.copyfile(prev_path, out_path)
                last_of[sid] = prev_index[sid]
                return True
            return False

        if (time.time() - t0) / 60 > args.max_minutes:
            kept += keep_previous()
            continue
        try:
            text = fetch_csv(sid, api_key)
            new = parse_window(text, start)
            data = read_previous(prev_path, start) if prev_path else {}
            for v, vals in new.items():
                data.setdefault(v, {}).update(vals)
            last = write_station(sid, data, start, out_path)
            if last is None:
                nodata += 1
                print(f"[{k}/{len(ids)}] {sid}: sin datos en la ventana", flush=True)
            else:
                last_of[sid] = hour_label(last)
                ok += 1
                print(f"[{k}/{len(ids)}] {sid}: hasta {last_of[sid]}", flush=True)
        except NoData as e:
            nodata += 1
            print(f"[{k}/{len(ids)}] {sid}: {e}", flush=True)
        except Exception as e:  # noqa: BLE001
            failed += 1
            kept += keep_previous()
            print(f"[{k}/{len(ids)}] {sid}: ERROR {e}", file=sys.stderr, flush=True)
        time.sleep(args.sleep)

    if ok == 0 and not args.station:
        print("AEMET no ha devuelto nada: se conservan los ficheros previos.", file=sys.stderr)
        if prev_dir and prev_dir.resolve() != args.output_dir.resolve() and prev_dir.exists():
            for f in prev_dir.glob("*"):
                if f.is_file():
                    shutil.copyfile(f, args.output_dir / f.name)
        return

    if args.station:   # prueba parcial: no tocar el índice ni el resto de ficheros
        print(f"Hecho: {ok} actualizadas, {nodata} sin datos, {failed} con error.")
        return
    # quitar ficheros de estaciones que ya no tienen datos en la ventana
    for f in args.output_dir.glob("*.bin"):
        if f.stem not in last_of:
            f.unlink()
    (args.output_dir / "index.json").write_text(json.dumps({
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ"),
        "start": hour_label(start),
        "stations": dict(sorted(last_of.items())),
    }, separators=(",", ":")))
    print(f"Hecho en {(time.time() - t0) / 60:.0f} min: {ok} actualizadas, {kept} conservadas, "
          f"{nodata} sin datos, {failed} con error.")


if __name__ == "__main__":
    main()
