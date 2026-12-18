#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Split a Burp XML export into individual, replayable HTTP files.

Office Online / Excel-for-web never sends a spreadsheet as one file; it streams the grid
in blocks as you scroll (GetRangeContent responses). Capturing that traffic in Burp and
exporting it to XML leaves you with one huge file. This script splits it back apart,
decoding each <item>'s base64 into two raw files:

    NNNN.request    raw HTTP request   -> can be replayed in Burp Repeater / curl
    NNNN.response   raw HTTP response  -> headers + body, compression left untouched

The NNNN number preserves Burp's ordering; oos2xlsx.py relies on it for sheet order.
An index.tsv is also written (which file maps to which request).

Requirements: none (standard library only).

Usage:
    python3 -I burp_split.py <burp_export.xml> <output_dir> [--only-grid]
    --only-grid : write only the Excel grid requests (GetRangeContent)
"""
import base64, os, sys
from xml.etree import ElementTree as ET


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    only_grid = "--only-grid" in sys.argv
    src, outdir = args[0], args[1]
    os.makedirs(outdir, exist_ok=True)

    n = written = grid = 0
    index = []
    for _, el in ET.iterparse(src, events=("end",)):
        if el.tag != "item":
            continue
        n += 1
        rq, rs = el.find("request"), el.find("response")
        req = (base64.b64decode(rq.text) if rq is not None and rq.get("base64") == "true"
               else (rq.text or "").encode()) if rq is not None else b""
        resp = (base64.b64decode(rs.text) if rs is not None and rs.get("base64") == "true"
                else (rs.text or "").encode()) if rs is not None else b""
        el.clear()
        if not req:
            continue
        line = req.split(b"\r\n", 1)[0].decode("latin1", "replace")
        is_grid = "GetRangeContent" in line
        grid += is_grid
        if only_grid and not is_grid:
            continue
        stem = f"{n:04d}"
        with open(os.path.join(outdir, stem + ".request"), "wb") as f:
            f.write(req)
        if resp:
            with open(os.path.join(outdir, stem + ".response"), "wb") as f:
                f.write(resp)
        written += 1
        index.append(f"{stem}\t{'GRID' if is_grid else 'other'}\t{line.split(' HTTP')[0]}")

    with open(os.path.join(outdir, "index.tsv"), "w", encoding="utf-8") as f:
        f.write("stem\ttype\trequest-line\n" + "\n".join(index) + "\n")
    print(f"scanned {n} items, wrote {written} ({grid} grid requests) -> {outdir}/")


if __name__ == "__main__":
    main()
