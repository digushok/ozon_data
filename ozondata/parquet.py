"""Запись Parquet без сторонних библиотек.

pyarrow и fastparquet на прежнем сервере (Pentium E2180, нет SSE4) падали с «Illegal instruction»,
поэтому пишем формат сами: плоская схема, колонки INT64 / DOUBLE / строки UTF-8, все OPTIONAL,
кодировка PLAIN, сжатие GZIP. Файл читают pandas, pyarrow, DuckDB, Power BI, Spark.
"""
import gzip
import struct

INT64, DOUBLE, BYTE_ARRAY = 2, 5, 6
PLAIN, RLE = 0, 3
UNCOMPRESSED, GZIP = 0, 2

# --- Thrift compact protocol (только то, что нужно для метаданных Parquet) ---
T_I32, T_I64, T_BINARY, T_LIST, T_STRUCT = 5, 6, 8, 9, 12


def _varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _zz(n):
    return (n << 1) ^ (n >> 63)


class _S:
    """Строитель thrift-структуры: поля по возрастанию id."""

    def __init__(self):
        self.buf = bytearray()
        self.last = 0

    def _h(self, fid, t):
        d = fid - self.last
        if 0 < d <= 15:
            self.buf.append((d << 4) | t)
        else:
            self.buf.append(t)
            self.buf += _varint(_zz(fid))
        self.last = fid

    def i32(self, fid, v):
        self._h(fid, T_I32)
        self.buf += _varint(_zz(v))
        return self

    def i64(self, fid, v):
        self._h(fid, T_I64)
        self.buf += _varint(_zz(v))
        return self

    def string(self, fid, s):
        b = s.encode("utf-8")
        self._h(fid, T_BINARY)
        self.buf += _varint(len(b)) + b
        return self

    def struct(self, fid, s):
        self._h(fid, T_STRUCT)
        self.buf += s.end()
        return self

    def lst(self, fid, etype, items):
        self._h(fid, T_LIST)
        n = len(items)
        self.buf.append((n << 4) | etype if n < 15 else 0xF0 | etype)
        if n >= 15:
            self.buf += _varint(n)
        for it in items:
            if etype == T_I32:
                self.buf += _varint(_zz(it))
            elif etype == T_BINARY:
                b = it.encode("utf-8")
                self.buf += _varint(len(b)) + b
            elif etype == T_STRUCT:
                self.buf += it.end()
        return self

    def end(self):
        return bytes(self.buf) + b"\x00"


# --- значения ---
def _def_levels(values):
    """Уровни определения (1 — есть значение, 0 — NULL): RLE/bit-packed, ширина 1 бит."""
    n = len(values)
    groups = (n + 7) // 8
    out = bytearray(_varint((groups << 1) | 1))
    for g in range(groups):
        b = 0
        for i in range(8):
            k = g * 8 + i
            if k < n and values[k] is not None:
                b |= 1 << i
        out.append(b)
    return struct.pack("<i", len(out)) + bytes(out)


def _plain(ptype, values):
    vals = [v for v in values if v is not None]
    if ptype == INT64:
        return struct.pack("<%dq" % len(vals), *vals)
    if ptype == DOUBLE:
        return struct.pack("<%dd" % len(vals), *vals)
    out = bytearray()
    for v in vals:
        b = v.encode("utf-8")
        out += struct.pack("<i", len(b)) + b
    return bytes(out)


def _coerce(ptype, v):
    if v is None or v == "":
        return None
    try:
        if ptype == INT64:
            if isinstance(v, bool):
                return int(v)
            if isinstance(v, float):
                return int(v) if v.is_integer() else None
            return int(v)
        if ptype == DOUBLE:
            return float(v)
        return v if isinstance(v, str) else str(v)
    except (TypeError, ValueError):
        return None


def sqlite_type(decl):
    d = (decl or "").upper()
    if "INT" in d:
        return INT64
    if "REAL" in d or "FLOA" in d or "DOUB" in d or "NUM" in d:
        return DOUBLE
    return BYTE_ARRAY


def write(path, columns, rows, compression=GZIP, row_group_size=50000):
    """columns: [(имя, физический тип)], rows: итератор кортежей. Возвращает число строк."""
    total_rows = 0
    row_groups = []
    with open(path, "wb") as f:
        f.write(b"PAR1")
        batch = []

        def flush(batch):
            chunks, rg_bytes = [], 0
            for ci, (name, ptype) in enumerate(columns):
                vals = [_coerce(ptype, r[ci]) for r in batch]
                body = _def_levels(vals) + _plain(ptype, vals)
                comp = gzip.compress(body, compresslevel=6, mtime=0) if compression == GZIP else body
                ph = (_S().i32(1, 0).i32(2, len(body)).i32(3, len(comp))
                      .struct(5, _S().i32(1, len(vals)).i32(2, PLAIN).i32(3, RLE).i32(4, RLE)).end())
                offset = f.tell()
                f.write(ph)
                f.write(comp)
                size_c, size_u = len(ph) + len(comp), len(ph) + len(body)
                rg_bytes += size_u
                meta = (_S().i32(1, ptype).lst(2, T_I32, [PLAIN, RLE]).lst(3, T_BINARY, [name])
                        .i32(4, compression).i64(5, len(vals)).i64(6, size_u).i64(7, size_c).i64(9, offset))
                chunks.append(_S().i64(2, offset).struct(3, meta))
            row_groups.append(_S().lst(1, T_STRUCT, chunks).i64(2, rg_bytes).i64(3, len(batch)))

        for r in rows:
            batch.append(tuple(r))
            if len(batch) >= row_group_size:
                flush(batch)
                total_rows += len(batch)
                batch = []
        if batch or not row_groups:
            flush(batch)
            total_rows += len(batch)
        schema = [_S().string(4, "schema").i32(5, len(columns))]
        for name, ptype in columns:
            el = _S().i32(1, ptype).i32(3, 1).string(4, name)
            if ptype == BYTE_ARRAY:
                el.i32(6, 0)          # UTF8
            schema.append(el)
        fmd = (_S().i32(1, 1).lst(2, T_STRUCT, schema).i64(3, total_rows)
               .lst(4, T_STRUCT, row_groups).string(6, "ozon_data collector").end())
        f.write(fmd)
        f.write(struct.pack("<i", len(fmd)))
        f.write(b"PAR1")
    return total_rows
