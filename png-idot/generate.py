#!/usr/bin/env python3
"""Generate synthetic PNGs carrying Apple's `iDOT` parallel-decode chunk.

Python stdlib only. Writes `synthetic/*.png` and `synthetic/manifest.json`.

`iDOT` layout (big-endian u32s): N, then N x {first_row, row_count, offset},
where offset is the byte offset of the segment's first IDAT chunk header,
measured from the first byte of the iDOT chunk's length field.

Every file here is meant for one invariant: a decoder that uses iDOT must
produce exactly what a decoder that ignores it produces (same pixels, or the
same failure). The manifest records, per file:
  serial_ok       - the image data is a valid zlib stream for the full image
  parallel_usable - a correct parallel decoder can use the segment table
                    (an iDOT-aware decoder that falls back on everything else
                    must still match the serial result)
"""

import json
import os
import struct
import zlib

W, H = 1024, 600  # 1024*4+1 = 4097 bytes/row; 600 rows = 2.46 MB filtered
BPP = 4
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "synthetic")


def chunk(kind, data):
    return (
        struct.pack(">I", len(data))
        + kind
        + data
        + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    )


def ihdr(interlace=0, w=W, h=H):
    return chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, interlace))


def pixels(w=W, h=H):
    """Blocky gradients with some structure: every filter type has work to
    do, but the image compresses to tens of KB."""
    rows = []
    for y in range(h):
        r = bytearray(w * 4)
        for x in range(w):
            r[4 * x] = ((x >> 4) + (y >> 3)) & 0xFF
            r[4 * x + 1] = (y >> 2) & 0xFF
            r[4 * x + 2] = (((x >> 6) ^ (y >> 6)) * 16) & 0xFF
            r[4 * x + 3] = 255 if (x >> 5) % 7 else 192
        rows.append(bytes(r))
    return rows


def paeth(a, b, c):
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    return b if pb <= pc else c


def filter_row(ft, row, prev):
    out = bytearray(len(row) + 1)
    out[0] = ft
    for i, v in enumerate(row):
        a = row[i - BPP] if i >= BPP else 0
        b = prev[i]
        c = prev[i - BPP] if i >= BPP else 0
        if ft == 0:
            p = 0
        elif ft == 1:
            p = a
        elif ft == 2:
            p = b
        elif ft == 3:
            p = (a + b) >> 1
        else:
            p = paeth(a, b, c)
        out[i + 1] = (v - p) & 0xFF
    return bytes(out)


def filtered(rows, filters):
    prev = bytes(len(rows[0]))
    out = []
    for row, ft in zip(rows, filters):
        out.append(filter_row(ft, row, prev))
        prev = row
    return out


def default_filters(h=H, boundaries=()):
    """Mixed filters; rows in `boundaries` get Sub (independent of prev)."""
    fs = []
    for y in range(h):
        if y in boundaries or y == 0:
            fs.append(1)
        else:
            fs.append([1, 2, 3, 4, 2][y % 5])
    return fs


def compress_segments(frows, rows_per_seg, mode="full"):
    """Compress filtered rows into raw-deflate segment byte strings.

    mode "full": independent segments (full flush, fresh compressor).
    mode "sync": one compressor, Z_SYNC_FLUSH between segments, so later
                 segments may back-reference earlier ones.
    """
    parts = []
    start = 0
    co = zlib.compressobj(9, zlib.DEFLATED, -15) if mode == "sync" else None
    for k, n in enumerate(rows_per_seg):
        data = b"".join(frows[start : start + n])
        start += n
        last = k == len(rows_per_seg) - 1
        if mode == "full":
            c = zlib.compressobj(9, zlib.DEFLATED, -15)
            parts.append(c.compress(data) + c.flush(zlib.Z_FINISH if last else zlib.Z_FULL_FLUSH))
        else:
            parts.append(co.compress(data) + co.flush(zlib.Z_FINISH if last else zlib.Z_SYNC_FLUSH))
    return parts


def idot_table(entries):
    """entries: list of (first_row, row_count, offset)."""
    out = struct.pack(">I", len(entries))
    for f, n, o in entries:
        out += struct.pack(">III", f, n, o)
    return out


def assemble(parts, rows_per_seg, idat_chunk=None, adler=None, idot_override=None,
             idot_after_idat=False, extra_pre=b"", header=b"\x78\xda", ihdr_bytes=None):
    """Build a PNG: IHDR, iDOT, then each segment's IDAT chunk(s), IEND.

    parts[0] gets the zlib header; the last part gets the Adler-32 trailer.
    `idat_chunk` splits every segment into IDAT chunks of at most that size,
    each segment starting a new chunk (Apple uses 16384).
    `idot_override(entries, seg_chunk_offsets) -> bytes` replaces the table.
    """
    parts = list(parts)
    parts[0] = header + parts[0]
    parts[-1] = parts[-1] + struct.pack(">I", adler)
    seg_chunks = []
    for p in parts:
        if idat_chunk:
            seg_chunks.append([p[i : i + idat_chunk] for i in range(0, len(p), idat_chunk)] or [b""])
        else:
            seg_chunks.append([p])
    n = len(parts)
    idot_len = 12 + 4 + 12 * n
    offsets = []
    pos = idot_len
    for chunks in seg_chunks:
        offsets.append(pos)
        pos += sum(12 + len(c) for c in chunks)
    entries = []
    first = 0
    for k in range(n):
        entries.append((first, rows_per_seg[k], offsets[k]))
        first += rows_per_seg[k]
    table = idot_override(entries, offsets) if idot_override else idot_table(entries)
    idat = b"".join(chunk(b"IDAT", c) for chunks in seg_chunks for c in chunks)
    png = b"\x89PNG\r\n\x1a\n" + (ihdr_bytes or ihdr()) + extra_pre
    if idot_after_idat:
        png += idat + chunk(b"iDOT", table)
    else:
        png += chunk(b"iDOT", table) + idat
    return png + chunk(b"IEND", b"")


def main():
    os.makedirs(OUT, exist_ok=True)
    rows = pixels()
    manifest = {}

    def emit(name, png, serial_ok, parallel_usable, note):
        with open(os.path.join(OUT, name), "wb") as f:
            f.write(png)
        manifest[name] = {
            "serial_ok": serial_ok,
            "parallel_usable": parallel_usable,
            "note": note,
        }

    def build(rows_per_seg, filters=None, mode="full", **kw):
        bounds = set()
        acc = 0
        for n in rows_per_seg[:-1]:
            acc += n
            bounds.add(acc)
        fs = filters or default_filters(H, bounds)
        frows = filtered(rows, fs)
        parts = compress_segments(frows, rows_per_seg, mode)
        adler = zlib.adler32(b"".join(frows)) & 0xFFFFFFFF
        return parts, adler, frows

    # --- Valid layouts -----------------------------------------------------
    p, a, _ = build([300, 300])
    emit("valid_n2_apple_layout.png", assemble(p, [300, 300], idat_chunk=16384, adler=a),
         True, True, "Apple's layout: two halves, 16 KiB IDAT chunks, iDOT right before IDAT")

    p, a, _ = build([100, 300, 200])
    emit("valid_n3_uneven.png", assemble(p, [100, 300, 200], adler=a),
         True, True, "three uneven segments, one IDAT chunk each")

    segs8 = [75] * 8
    p, a, _ = build(segs8)
    emit("valid_n8.png", assemble(p, segs8, idat_chunk=8192, adler=a),
         True, True, "eight segments split across 8 KiB IDAT chunks")

    p, a, _ = build([1, 599])
    emit("valid_n2_one_row_first.png", assemble(p, [1, 599], adler=a),
         True, True, "1 / H-1 split (the shape Apple accepted in Buchanan's files)")

    # Boundary rows that reference the previous segment (legal PNG; a decoder
    # must either wait for the previous segment or decode serially).
    for ft, nm in [(2, "up"), (3, "average"), (4, "paeth")]:
        fs = default_filters(H, {300})
        fs[300] = ft
        p, a, _ = build([300, 300], filters=fs)
        emit(f"boundary_row_{nm}.png", assemble(p, [300, 300], adler=a),
             True, False, f"segment 1 starts with filter {nm}, which reads segment 0's last row")

    # --- Streams that are not segmentable ----------------------------------
    p, a, _ = build([300, 300], mode="sync")
    emit("sync_flush_backrefs.png", assemble(p, [300, 300], adler=a),
         True, False, "sync flush keeps the window: segment 1 back-references segment 0")

    # One continuous stream, iDOT pointing at an arbitrary IDAT chunk boundary.
    frows = filtered(rows, default_filters(H, {300}))
    whole = zlib.compress(b"".join(frows), 9)
    body = whole[2:-4]
    a = zlib.adler32(b"".join(frows)) & 0xFFFFFFFF
    cut = len(body) // 2
    emit("no_flush_at_offset.png", assemble([body[:cut], body[cut:]], [300, 300], adler=a),
         True, False, "no flush: segment 1 starts mid-block in a single deflate stream")

    # Segment 0's stream says it holds 299 rows but really holds 300.
    p, a, _ = build([300, 300])
    def fake_299(entries, offs):
        return idot_table([(0, 299, offs[0]), (299, 301, offs[1])])
    emit("row_counts_disagree_with_stream.png", assemble(p, [300, 300], adler=a, idot_override=fake_299),
         True, False, "table rows 299/301 but the flush is after row 300")

    # BFINAL in segment 0: the serial stream ends after 300 rows.
    frows = filtered(rows, default_filters(H, {300}))
    c0 = zlib.compressobj(9, zlib.DEFLATED, -15)
    s0 = c0.compress(b"".join(frows[:300])) + c0.flush(zlib.Z_FINISH)
    c1 = zlib.compressobj(9, zlib.DEFLATED, -15)
    s1 = c1.compress(b"".join(frows[300:])) + c1.flush(zlib.Z_FINISH)
    a = zlib.adler32(b"".join(frows)) & 0xFFFFFFFF
    emit("bfinal_in_segment0.png", assemble([s0, s1], [300, 300], adler=a),
         False, False, "segment 0 ends with BFINAL; a serial decoder runs out of rows")

    # Segment 0 is a complete zlib stream (BFINAL + its own Adler-32), so a
    # serial decoder stops after 300 rows. Only the "segment 0 must end at a
    # segment boundary, not at BFINAL" rule rejects this table.
    full0 = zlib.compress(b"".join(frows[:300]), 9)
    emit("complete_stream_in_segment0.png",
         assemble([full0, s1], [300, 300], adler=a, header=b""),
         False, False, "segment 0 is a whole zlib stream; serial decode ends after 300 rows")

    p, a, _ = build([300, 300])
    emit("bad_adler.png", assemble(p, [300, 300], adler=a ^ 1),
         True, False, "valid segments, wrong Adler-32 trailer (serial: warning or strict error)")

    # --- Malformed tables (serially valid images) ---------------------------
    p, a, _ = build([300, 300])

    def variant(name, override, note, **kw):
        emit(name, assemble(p, [300, 300], adler=a, idot_override=override, **kw), True, False, note)

    variant("table_offset_mid_chunk.png",
            lambda e, o: idot_table([e[0], (e[1][0], e[1][1], e[1][2] + 7)]),
            "segment 1 offset points inside an IDAT chunk")
    variant("table_offset_to_iend.png",
            lambda e, o: idot_table([e[0], (e[1][0], e[1][1], 10_000_000)]),
            "segment 1 offset points past the end of the file")
    variant("table_first_offset_wrong.png",
            lambda e, o: idot_table([(0, 300, e[1][2]), (300, 300, e[1][2])]),
            "segment 0 does not start at the first IDAT; offsets not increasing")
    variant("table_overlapping_rows.png",
            lambda e, o: idot_table([(0, 600, e[0][2]), (0, 600, e[1][2])]),
            "both segments claim all rows (Buchanan's race_condition shape)")
    variant("table_gap_rows.png",
            lambda e, o: idot_table([(0, 290, e[0][2]), (300, 300, e[1][2])]),
            "rows 290..300 belong to no segment")
    variant("table_rows_exceed_height.png",
            lambda e, o: idot_table([(0, 300, e[0][2]), (300, 400, e[1][2])]),
            "row counts sum past the image height")
    variant("table_n1.png", lambda e, o: idot_table([(0, 600, e[0][2])]), "N = 1")
    variant("table_n0.png", lambda e, o: struct.pack(">I", 0), "N = 0")
    variant("table_truncated.png", lambda e, o: idot_table(e)[:-4], "chunk length not 4 + 12N")
    variant("table_huge_n.png", lambda e, o: struct.pack(">I", 0xFFFFFFFF) + idot_table(e)[4:],
            "N = 2^32 - 1 with a 28-byte body")
    variant("idot_after_idat.png", None, "iDOT after the image data (must be ignored)",
            idot_after_idat=True)
    two = chunk(b"iDOT", idot_table([(0, 600, 0)]))
    variant("two_idot_chunks.png", None, "a second iDOT before the real one", extra_pre=two)

    # Interlaced image with an iDOT chunk: the table must be ignored.
    small_w, small_h = 64, 48
    small = [r[: small_w * 4] for r in rows[:small_h]]

    def adam7_small(rows_):
        passes = [(0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4), (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2)]
        out = []
        for x0, y0, dx, dy in passes:
            for y in range(y0, small_h, dy):
                px = b"".join(rows_[y][4 * x : 4 * x + 4] for x in range(x0, small_w, dx))
                if px:
                    out.append(b"\x00" + px)
        return b"".join(out)

    raw = adam7_small(small)
    c = zlib.compressobj(9, zlib.DEFLATED, -15)
    half = len(raw) // 2
    s0 = c.compress(raw[:half]) + c.flush(zlib.Z_FULL_FLUSH)
    s1 = c.compress(raw[half:]) + c.flush(zlib.Z_FINISH)
    emit("interlaced_with_idot.png",
         assemble([s0, s1], [24, 24], adler=zlib.adler32(raw) & 0xFFFFFFFF,
                  ihdr_bytes=ihdr(1, small_w, small_h)),
         True, False, "Adam7 image with an iDOT chunk (segments are meaningless here)")

    with open(os.path.join(OUT, "manifest.json"), "w") as f:
        json.dump(manifest, f, indent=2, sort_keys=True)
        f.write("\n")
    print(f"wrote {len(manifest)} files to {OUT}")


if __name__ == "__main__":
    main()
