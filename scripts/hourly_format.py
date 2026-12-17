"""
Formato binario de las series horarias (compartido por build_hourly.py y update_hourly.py).

Fichero = gzip( b"AEH1" + uint32 LE (longitud de la cabecera) + cabecera JSON UTF-8
                + relleno hasta posición par + un bloque int16 LE por variable )

Cabecera: {"id", "start": "AAAA-MM-DDTHH" (UTC), "n": horas, "vars": [...], "scale": {...}}
Cada bloque tiene n valores consecutivos hora a hora desde start; -32768 = sin dato.
Valor real = entero / scale[var].

Variables (claves del CSV horario de AEMET en minúscula):
  t  temperatura (°C, ×10)          p  precipitación horaria (mm, ×10; Ip → 0)
  dv dirección del viento (decenas de grado; 0 calma, 99 variable)
  vv velocidad del viento (m/s, ×10) q  presión en la estación (hPa, ×10)
  h  humedad relativa (%)            n  nubosidad (octavos; 9 cielo invisible)
  v  visibilidad (decámetros)
Stdlib solamente: el script diario corre en GitHub Actions sin numpy.
"""

import gzip
import json
import struct
from datetime import datetime, timedelta, timezone

MAGIC = b"AEH1"
NULL = -32768
VARS = ["t", "p", "dv", "vv", "q", "h", "n", "v"]
CSV_COLS = {"t": "T", "p": "P", "dv": "Dv", "vv": "Vv", "q": "Q", "h": "H", "n": "N", "v": "V"}
SCALE = {"t": 10, "p": 10, "dv": 1, "vv": 10, "q": 10, "h": 1, "n": 1, "v": 1}
# Rangos físicos admitidos (en unidades reales); fuera de ellos → sin dato
RANGE = {"t": (-50, 60), "p": (0, 250), "dv": (0, 99), "vv": (0, 90), "q": (500, 1100),
         "h": (0, 100), "n": (0, 9), "v": (0, 30000)}
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def parse_value(var, s):
    """Texto del CSV de AEMET → valor entero escalado, o None."""
    s = (s or "").strip()
    if not s:
        return None
    if var == "p":
        if s == "Ip":
            return 0
        if s == "Acum":
            return None
    if var == "n" and s.upper() == "N":
        return 9
    try:
        x = float(s.replace(",", "."))
    except ValueError:
        return None
    if var == "dv" and x == 88:
        return None
    lo, hi = RANGE[var]
    if not lo <= x <= hi:
        return None
    if var == "dv" and 36 < x < 99:
        return None
    return int(round(x * SCALE[var]))


def hour_index(y, m, d, h):
    """Horas desde 1970-01-01T00 UTC."""
    return int((datetime(y, m, d, tzinfo=timezone.utc) - EPOCH).total_seconds() // 3600) + h


def hour_label(hidx):
    return (EPOCH + timedelta(hours=hidx)).strftime("%Y-%m-%dT%H")


def encode(station_id, start_hidx, n, blocks):
    """blocks: {var: bytes int16 LE de longitud 2n}. Solo se incluyen las variables dadas."""
    vars_ = [v for v in VARS if v in blocks]
    header = json.dumps({"id": station_id, "start": hour_label(start_hidx), "n": n,
                         "vars": vars_, "scale": {v: SCALE[v] for v in vars_}},
                        separators=(",", ":")).encode("utf-8")
    pad = b" " * ((8 + len(header)) % 2)
    body = MAGIC + struct.pack("<I", len(header) + len(pad)) + header + pad
    body += b"".join(blocks[v] for v in vars_)
    return gzip.compress(body, compresslevel=9, mtime=0)


def decode(raw):
    """Inverso de encode (para pruebas): → (cabecera, {var: list[int|None]})."""
    import array
    body = gzip.decompress(raw)
    assert body[:4] == MAGIC
    hl = struct.unpack("<I", body[4:8])[0]
    head = json.loads(body[8:8 + hl])
    out, off = {}, 8 + hl
    for v in head["vars"]:
        a = array.array("h")
        a.frombytes(body[off:off + 2 * head["n"]])
        out[v] = [None if x == NULL else x for x in a]
        off += 2 * head["n"]
    return head, out
