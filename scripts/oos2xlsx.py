#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Build a single, styled .xlsx from Office Online (Excel-for-web) HTTP responses.

Input: the folder produced by burp_split.py -- paired NNNN.request / NNNN.response files.
You can also fill that folder yourself by replaying the .request files live and saving the
replies as .response: this tool knows nothing about Burp's format, it only reads real HTTP
requests and responses.

Each request gives the sheet name (the currentObject query parameter) and each response the
grid content; every sheet is written to one .xlsx with its values and appearance:
font, bold/italic/underline, text color, fill color, alignment, borders, merged cells,
column widths and row heights.

Notes:
  - Values are written as TEXT (no formulas) so IPs/MACs/codes stay intact and nothing is
    reinterpreted.
  - Merged cells are inferred from the rendering; a merge that would hide a filled neighbour
    is never applied (conservative: a few real merges may stay flat, but data is never lost).
  - Coverage is limited to the capture: only the rows that were scrolled past appear.

Requirements: pip install openpyxl brotli   (responses are usually Brotli-compressed)

Usage:
    python3 -I oos2xlsx.py <request_response_dir> <output.xlsx>
"""
import glob, gzip, os, re, json, sys, urllib.parse as up, zlib
from bisect import bisect_right
from html import unescape
from html.parser import HTMLParser

import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

try:
    import brotli
except ImportError:
    brotli = None


# --- HTTP helpers -------------------------------------------------------------
def http_body(raw: bytes) -> str:
    sep = b"\r\n\r\n" if b"\r\n\r\n" in raw else b"\n\n"
    head, _, body = raw.partition(sep)
    enc = ""
    for line in head.decode("latin1").splitlines():
        if line.lower().startswith("content-encoding:"):
            enc = line.split(":", 1)[1].strip().lower()
    try:
        if enc == "br" and brotli:
            body = brotli.decompress(body)
        elif enc == "gzip":
            body = gzip.decompress(body)
        elif enc == "deflate":
            body = zlib.decompress(body)
    except Exception:
        pass
    return body.decode("utf-8", "replace")


def request_query(raw: bytes) -> dict:
    line = raw.split(b"\r\n", 1)[0].decode("latin1", "replace")
    if "?" not in line:
        return {}
    return dict(up.parse_qsl(line.split("?", 1)[1].split(" ", 1)[0]))


# --- CSS / color helpers ------------------------------------------------------
def css(style: str, prop: str):
    m = re.search(r"(?:^|;)\s*" + re.escape(prop) + r"\s*:\s*([^;]+)", style or "")
    return m.group(1).strip() if m else None


def px(style: str, prop: str):
    v = css(style, prop)
    m = re.match(r"-?\d+", v) if v else None
    return int(m.group()) if m else None


def argb(v):
    m = re.search(r"#([0-9A-Fa-f]{6})", v) if v else None
    return "FF" + m.group(1).upper() if m else None


# --- Cell inner HTML: text + font style ---------------------------------------
class CellInner(HTMLParser):
    def __init__(self):
        super().__init__()
        self.text, self.cv_style, self.cv_class, self._d = [], "", "", 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if "cv-" in a.get("class", "") and self._d == 0:
            self.cv_style, self.cv_class, self._d = a.get("style", ""), a.get("class", ""), 1
        elif self._d:
            self._d += 1

    def handle_endtag(self, tag):
        if self._d:
            self._d -= 1

    def handle_data(self, data):
        if self._d:
            self.text.append(data)


def cell_text_style(inner_html: str):
    p = CellInner()
    try:
        p.feed(inner_html)
    except Exception:
        return None
    val = unescape("".join(p.text)).strip()
    if not val:
        return None
    cls, st = p.cv_class, p.cv_style
    font = css(st, "font") or ""
    size = re.search(r"(\d+(?:\.\d+)?)pt", font)
    fam = re.search(r"pt\s+([^,;]+)", font)
    return val, {
        "bold": "bold" in font or css(st, "font-weight") in ("bold", "700"),
        "italic": "italic" in font or css(st, "font-style") == "italic",
        "underline": "underline" in (css(st, "text-decoration") or ""),
        "color": argb(css(st, "color")),
        "size": float(size.group(1)) if size else 10.0,
        "name": fam.group(1).strip() if fam else "Arial",
        "align": ("center" if "cv-nwc" in cls or css(st, "text-align") == "center"
                  else "right" if "cv-nwr" in cls or css(st, "text-align") == "right"
                  else "left"),
    }


# --- Parse one grid-block response --------------------------------------------
TOKEN = re.compile(r'style="top:(-?\d+)px;height:\d+px;">|<div class="ewr-ca" style="([^"]*)"')


def parse_grid(body: str):
    m = re.search(r"<!\[CDATA\[(.*)\]\]>", body, re.S)
    if not m:
        return None
    try:
        c = json.loads(m.group(1))["Result"]["Content"]
        grid = c["GridHtml"]
    except (ValueError, KeyError, TypeError):
        return None
    grid = grid.split('<script type="html/template"')[0]
    coff, roff, cnum, rnum = c["ColumnOffsets"], c["RowOffsets"], c["ColumnNumbers"], c["RowNumbers"]
    defrh = c.get("DefaultRowHeight", 17) or 17
    rowh = {r: hh for r, hh in zip(rnum, c.get("RowHeights", [])) if hh and hh != defrh}
    cells, merges = {}, []
    row = rnum[0] if rnum else None
    toks = list(TOKEN.finditer(grid))
    for mm, nxt in zip(toks, toks[1:] + [None]):
        if mm.group(1) is not None:                     # row separator: advance current row
            row = rnum[max(bisect_right(roff, int(mm.group(1))) - 1, 0)]
            continue
        style = mm.group(2)
        l = px(style, "left")
        if row is None or l is None:
            continue
        ts = cell_text_style(grid[mm.end():nxt.start() if nxt else len(grid)])
        if ts is None:                                  # empty cell / no value div
            continue
        val, fstyle = ts
        col = cnum[max(bisect_right(coff, l + 1) - 1, 0)]
        w, h = px(style, "width"), px(style, "height")
        cells[(row, col)] = (val, {
            "bg": argb(css(style, "background-color")),
            "bL": bool(css(style, "border-left")), "bR": bool(css(style, "border-right")),
            "bT": bool(css(style, "border-top")), "bB": bool(css(style, "border-bottom")),
            **fstyle,
        })
        # a cell wider/taller than its own column/row is a merge anchor
        endcol = cnum[max(bisect_right(coff, l + (w or 0) - 2) - 1, 0)] if w else col
        endrow = row + (max(round(h / defrh), 1) if h else 1) - 1
        if endcol > col or endrow > row:
            merges.append((row, col, endrow, endcol))
    return {"cells": cells, "merges": merges,
            "colw": dict(zip(cnum, c["ColumnWidths"])), "rowh": rowh}


# --- Walk the folder, group blocks into sheets --------------------------------
def collect(indir):
    sheets, order = {}, []
    for req_path in sorted(glob.glob(os.path.join(indir, "*.request"))):
        resp_path = req_path[:-len(".request")] + ".response"
        if not os.path.exists(resp_path):
            continue
        with open(resp_path, "rb") as f:
            g = parse_grid(http_body(f.read()))
        if not g or not g["cells"]:
            continue
        with open(req_path, "rb") as f:
            name = up.unquote(request_query(f.read()).get("currentObject", "?")).strip('"')
        s = sheets.get(name)
        if s is None:
            s = sheets[name] = {"cells": {}, "merges": set(), "colw": {}, "rowh": {}}
            order.append(name)
        s["cells"].update(g["cells"])
        s["merges"].update(g["merges"])
        s["colw"].update(g["colw"])
        s["rowh"].update(g["rowh"])
    return sheets, order


# --- Safe merges (never hide a filled cell, never overlap) --------------------
def safe_merges(merges, cells):
    taken, out = {}, []
    for r1, c1, r2, c2 in sorted(merges, key=lambda m: -((m[2]-m[0]+1)*(m[3]-m[1]+1))):
        rng = [(r, c) for r in range(r1, r2+1) for c in range(c1, c2+1)]
        if any(p in taken for p in rng):
            continue
        if any(p != (r1, c1) and p in cells for p in rng):
            continue
        for p in rng:
            taken[p] = True
        out.append((r1, c1, r2, c2))
    return out


# --- Build the xlsx -----------------------------------------------------------
def build(indir, out_path):
    sheets, order = collect(indir)
    if not order:
        sys.exit(f"no grid responses found in '{indir}' (for brotli: pip install brotli)")
    thin = Side(style="thin", color="FF000000")
    wb = openpyxl.Workbook(); wb.remove(wb.active)
    used, inv, nmerge = set(), re.compile(r"[\[\]:*?/\\]"), 0
    for name in order:
        s = sheets[name]
        title = (inv.sub(" ", name).strip()[:31]) or "Sheet"
        base, i = title, 2
        while title.lower() in used:                    # Excel sheet names must be unique, <=31 chars
            suf = f" ({i})"; title = base[:31-len(suf)] + suf; i += 1
        used.add(title.lower())
        ws = wb.create_sheet(title=title)
        for (r, cc), (val, st) in s["cells"].items():
            cell = ws.cell(row=r, column=cc, value=val)
            cell.font = Font(name=st["name"], size=st["size"], bold=st["bold"], italic=st["italic"],
                             underline="single" if st["underline"] else None, color=st["color"] or "FF000000")
            if st["bg"] and st["bg"] != "FFFFFFFF":
                cell.fill = PatternFill("solid", fgColor=st["bg"])
            cell.alignment = Alignment(horizontal=st["align"], vertical="center")
            cell.border = Border(left=thin if st["bL"] else None, right=thin if st["bR"] else None,
                                 top=thin if st["bT"] else None, bottom=thin if st["bB"] else None)
        for (r1, c1, r2, c2) in safe_merges(s["merges"], s["cells"]):
            ws.merge_cells(start_row=r1, start_column=c1, end_row=r2, end_column=c2)
            nmerge += 1
        for cn, w in s["colw"].items():
            ws.column_dimensions[get_column_letter(cn)].width = round(w / 7.0, 2)
        for r, hh in s["rowh"].items():
            ws.row_dimensions[r].height = round(hh * 0.75, 1)
    wb.save(out_path)
    ncells = sum(len(s["cells"]) for s in sheets.values())
    print(f"{len(order)} sheets, {ncells} cells, {nmerge} merged ranges -> {out_path}")


if __name__ == "__main__":
    build(sys.argv[1], sys.argv[2])
