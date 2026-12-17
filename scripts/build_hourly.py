#!/usr/bin/env python3
"""
Convierte los CSV horarios de AEMET (BNDC, uno por estación, tal como los guarda
aemet-opendata-easy: separador «;», coma decimal) al formato binario de la web:

    data/hourly/{id}.bin     serie horaria completa (ver hourly_format.py)
    data/hourly/index.json   catálogo: inicio, fin y variables de cada estación,
                             y «hist_end», la última hora del histórico

Solo procesa las estaciones del catálogo diario (data/index.json), salvo --all.
El histórico se regenera a mano de vez en cuando; los días posteriores los
añade cada día update_hourly.py en la rama «hourly».

Uso:
    python scripts/build_hourly.py --input-dir /ruta/hourly/csv --data-dir data --workers 8
"""

import argparse
import json
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from hourly_format import CSV_COLS, NULL, RANGE, SCALE, VARS, encode, hour_label  # noqa: E402


def to_scaled(var, s: pd.Series) -> np.ndarray:
    """Columna de texto → float escalado (NaN = sin dato), con las mismas reglas que parse_value."""
    s = s.fillna("").astype(str).str.strip()
    if var == "p":
        s = s.replace({"Ip": "0", "Acum": ""})
    if var == "n":
        s = s.replace({"N": "9", "n": "9"})
    x = pd.to_numeric(s.str.replace(",", ".", regex=False), errors="coerce").to_numpy(float)
    if var == "dv":
        x[(x == 88) | ((x > 36) & (x < 99))] = np.nan
    lo, hi = RANGE[var]
    x[(x < lo) | (x > hi)] = np.nan
    return np.round(x * SCALE[var])


def build_station(args):
    path, outdir = args
    sid = path.stem
    df = pd.read_csv(path, sep=";", dtype=str, encoding="utf-8",
                     usecols=lambda c: c in {"Ao", "Mes", "Dia", "Hora", *CSV_COLS.values()})
    if df.empty:
        return sid, None
    ts = pd.to_datetime(dict(year=pd.to_numeric(df["Ao"], errors="coerce"),
                             month=pd.to_numeric(df["Mes"], errors="coerce"),
                             day=pd.to_numeric(df["Dia"], errors="coerce"),
                             hour=pd.to_numeric(df["Hora"], errors="coerce")), errors="coerce", utc=True)
    ok = ts.notna().to_numpy()
    df, ts = df[ok], ts[ok]
    hidx = ((ts - pd.Timestamp("1970-01-01", tz="UTC")) // pd.Timedelta("1h")).to_numpy(np.int64)

    blocks, counts, first, last = {}, {}, None, None
    for v in VARS:
        col = CSV_COLS[v]
        if col not in df.columns:
            continue
        x = to_scaled(v, df[col])
        good = ~np.isnan(x)
        if good.sum() == 0:
            continue
        counts[v] = int(good.sum())
        blocks[v] = (hidx[good], x[good].astype(np.int16))
        a, b = hidx[good].min(), hidx[good].max()
        first = a if first is None else min(first, a)
        last = b if last is None else max(last, b)
    if not blocks:
        return sid, None

    start = int(first - first % 24)   # desde las 00 UTC del primer día
    n = int(last - start + 1)
    enc = {}
    for v, (hi, vals) in blocks.items():
        arr = np.full(n, NULL, dtype="<i2")
        arr[hi - start] = vals        # duplicados: queda el último
        enc[v] = arr.tobytes()
    raw = encode(sid, start, n, enc)
    (outdir / f"{sid}.bin").write_bytes(raw)
    return sid, {"start": hour_label(start), "end": hour_label(int(last)), "n": n,
                 "vars": [v for v in VARS if v in enc], "count": counts,
                 "size_kb": round(len(raw) / 1024, 1)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input-dir", type=Path, required=True, help="carpeta con {id}.csv horarios")
    ap.add_argument("--data-dir", type=Path, default=Path("data"))
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--all", action="store_true", help="incluir estaciones que no están en data/index.json")
    ap.add_argument("--station", action="append", help="solo esta(s) estación(es)")
    args = ap.parse_args()

    outdir = args.data_dir / "hourly"
    outdir.mkdir(parents=True, exist_ok=True)
    files = sorted(args.input_dir.glob("*.csv"))
    if not args.all:
        known = {s["id"] for s in json.load(open(args.data_dir / "index.json"))["stations"]}
        files = [f for f in files if f.stem in known]
    if args.station:
        files = [f for f in files if f.stem in set(args.station)]
    if not files:
        sys.exit("No hay CSV horarios que procesar.")

    index_path = outdir / "index.json"
    stations = {}
    if args.station and index_path.exists():
        stations = json.load(open(index_path))["stations"]

    print(f"Procesando {len(files)} estaciones con {args.workers} procesos…")
    with ProcessPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(build_station, (f, outdir)): f for f in files}
        for k, fut in enumerate(as_completed(futs), 1):
            f = futs[fut]
            try:
                sid, meta = fut.result()
            except Exception as e:  # noqa: BLE001
                print(f"  AVISO: {f.name} descartado ({e})", file=sys.stderr)
                continue
            if meta is None:
                stations.pop(sid, None)
                print(f"[{k}/{len(files)}] {sid}: sin datos válidos")
                continue
            stations[sid] = meta
            print(f"[{k}/{len(files)}] {sid}: {meta['start']} → {meta['end']}, "
                  f"{','.join(meta['vars'])}, {meta['size_kb']} kB", flush=True)

    hist_end = max(m["end"] for m in stations.values())
    out = {"generated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ"),
           "hist_end": hist_end, "n_stations": len(stations),
           "stations": dict(sorted(stations.items()))}
    index_path.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")))
    total = sum(m["size_kb"] for m in stations.values()) / 1024
    print(f"Hecho: {len(stations)} estaciones, {total:.1f} MB, histórico hasta {hist_end}.")


if __name__ == "__main__":
    main()
