"""
Export gathered inventory data to Excel, CSV (zip), or PDF.
PDF uses an Apple-inspired minimal design — white space, hairlines, no color fills.
"""

import io
import json
import re
import zipfile
from datetime import datetime
from typing import Any, Dict, List

import pandas as pd
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import cm, mm
from reportlab.platypus import (
    SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle,
    PageBreak, HRFlowable, KeepTogether,
)
from reportlab.lib.enums import TA_LEFT, TA_RIGHT, TA_CENTER


# ── Helpers ───────────────────────────────────────────────────────────────────

def _sanitize(value: Any) -> str:
    if value is None:
        return ""
    s = str(value)
    s = re.sub(r"\x1b\[[0-9;]*m|D\[[0-9;]*m", "", s)
    s = "".join(c for c in s if ord(c) >= 32 or c in "\n\r\t")
    s = re.sub(r"\x1b", "", s)
    return s.strip()


def _flatten(item: Any, prefix: str = "") -> dict:
    out = {}
    if isinstance(item, list):
        if item and isinstance(item[0], dict):
            out[prefix] = _sanitize(json.dumps(item))
        else:
            out[prefix] = ", ".join(_sanitize(v) for v in item)
        return out
    if not isinstance(item, dict):
        out[prefix] = _sanitize(item)
        return out
    for k, v in item.items():
        key = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict):
            out.update(_flatten(v, key))
        elif isinstance(v, list):
            if v and isinstance(v[0], dict):
                out[key] = _sanitize(json.dumps(v))
            else:
                out[key] = ", ".join(_sanitize(x) for x in v)
        else:
            out[key] = _sanitize(v)
    return out


def _to_df(records: List[dict]) -> pd.DataFrame:
    if not records:
        return pd.DataFrame()
    return pd.DataFrame([_flatten(r) for r in records])


SHEET_MAP = [
    ("Clouds",          "clouds"),
    ("Cloud Types",     "cloudtypes"),
    ("Groups",          "groups"),
    ("Networks",        "networks"),
    ("Network Groups",  "networkgroups"),
    ("Network Domains", "networkdomains"),
    ("Virtual Images",  "virtualimages"),
    ("Service Plans",   "serviceplans"),
    ("Layouts",         "layouts"),
    ("Instance Types",  "instancetypes"),
    ("Clusters",        "clusters"),
    ("Hosts",           "hosts"),
    ("Instances",       "instances"),
    ("Apps",            "apps"),
    ("Datastores",      "datastores"),
    ("Storage Volumes", "storagevolumes"),
]

# Section groupings for the summary page
SECTION_GROUPS = [
    ("Infrastructure", ["clouds", "cloudtypes", "groups", "networks", "networkgroups", "networkdomains"]),
    ("Library",        ["virtualimages", "serviceplans", "layouts", "instancetypes"]),
    ("Compute",        ["clusters", "hosts", "instances", "apps"]),
    ("Storage",        ["datastores", "storagevolumes"]),
]


# ── Excel ─────────────────────────────────────────────────────────────────────

def export_excel(data: dict) -> io.BytesIO:
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        for sheet_name, key in SHEET_MAP:
            records = data.get(key, [])
            df = _to_df(records)
            if not df.empty:
                df.to_excel(writer, sheet_name=sheet_name[:31], index=False)
    buf.seek(0)
    return buf


# ── CSV zip ───────────────────────────────────────────────────────────────────

def export_csv_zip(data: dict) -> io.BytesIO:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for sheet_name, key in SHEET_MAP:
            records = data.get(key, [])
            df = _to_df(records)
            if not df.empty:
                csv_buf = io.StringIO()
                df.to_csv(csv_buf, index=False)
                fname = sheet_name.replace(" ", "_").lower() + ".csv"
                zf.writestr(fname, csv_buf.getvalue())
    buf.seek(0)
    return buf


# ── PDF — Apple-inspired minimal design ──────────────────────────────────────

# Palette — monochrome only
C_BLACK    = colors.HexColor("#1d1d1f")
C_MEDIUM   = colors.HexColor("#6e6e73")
C_LIGHT    = colors.HexColor("#86868b")
C_HINT     = colors.HexColor("#aeaeb2")
C_HAIRLINE = colors.HexColor("#d2d2d7")
C_ROW_ALT  = colors.HexColor("#f5f5f7")
C_WHITE    = colors.white

# Status dot colours (tiny — only used inline in status cells)
C_GREEN    = colors.HexColor("#34c759")
C_AMBER    = colors.HexColor("#ff9f0a")
C_RED      = colors.HexColor("#ff3b30")

MAX_PDF_ROWS = 500

PDF_COLUMNS: Dict[str, List[str]] = {
    "clouds":         ["id", "name", "zoneType.name", "status", "location", "serverCount"],
    "cloudtypes":     ["id", "name", "code", "category"],
    "groups":         ["id", "name", "location"],
    "networks":       ["id", "name", "displayName", "status"],
    "networkgroups":  ["id", "name", "description"],
    "networkdomains": ["id", "name", "fqdn", "visibility"],
    "virtualimages":  ["id", "name", "imageType", "status", "visibility"],
    "serviceplans":   ["id", "name", "maxMemory", "maxStorage", "maxCores"],
    "layouts":        ["id", "name", "instanceVersion", "creatable"],
    "instancetypes":  ["id", "name", "code"],
    "clusters":       ["id", "name", "status"],
    "hosts":          ["id", "name", "platform", "powerState", "maxCores", "zone.name"],
    "instances":      ["id", "name", "instanceType.name", "status", "cloud.name"],
    "apps":           ["id", "name", "status", "instanceCount"],
    "datastores":     ["id", "name", "type", "freeSpace", "capacity"],
    "storagevolumes": ["id", "name", "maxStorage", "active"],
}

# Key name → display name map (used for the sheet label on detail pages)
KEY_TO_LABEL = {k: n for n, k in SHEET_MAP}

# Section label for each key
KEY_TO_SECTION = {}
for _sec, _keys in SECTION_GROUPS:
    for _k in _keys:
        KEY_TO_SECTION[_k] = _sec


def _pick_columns(df: pd.DataFrame, key: str) -> pd.DataFrame:
    preferred = PDF_COLUMNS.get(key, [])
    available = [c for c in preferred if c in df.columns]
    if not available:
        available = list(df.columns[:6])
    return df[available]


def _friendly_col(col: str) -> str:
    """Turn dot-notation column names into readable headers."""
    name = col.split(".")[-1]
    # camelCase → words
    name = re.sub(r"([A-Z])", r" \1", name).strip()
    return name.capitalize()


def _fmt_bytes(val: str) -> str:
    """Format byte values to human readable if numeric."""
    try:
        n = int(float(val))
        if n == 0:
            return "—"
        for unit in ["B", "KB", "MB", "GB", "TB"]:
            if n < 1024:
                return f"{n:.0f} {unit}"
            n /= 1024
        return val
    except Exception:
        return val if val else "—"


def _fmt_cell(col: str, val: str) -> str:
    """Format cell value based on column type."""
    if not val or val in ("None", "nan", ""):
        return "—"
    lower = col.lower()
    if "memory" in lower or "storage" in lower or "space" in lower or "capacity" in lower:
        return _fmt_bytes(val)
    if len(val) > 55:
        return val[:54] + "…"
    return val


def _status_color(val: str):
    """Return a colour for status values."""
    v = val.lower()
    if v in ("ok", "running", "on", "true", "active", "online"):
        return C_GREEN
    if v in ("warning", "syncing", "pending", "provisioning"):
        return C_AMBER
    if v in ("error", "failed", "offline", "off", "false"):
        return C_RED
    return C_MEDIUM


def export_pdf(data: dict) -> io.BytesIO:
    buf = io.BytesIO()
    ts  = datetime.now()
    date_str = ts.strftime("%-d %B %Y")   # e.g. "7 June 2026"
    time_str = ts.strftime("%H:%M")

    PAGE_W, PAGE_H = landscape(A4)
    MARGIN = 1.6 * cm
    INNER_W = PAGE_W - 2 * MARGIN

    doc = SimpleDocTemplate(
        buf,
        pagesize=landscape(A4),
        leftMargin=MARGIN, rightMargin=MARGIN,
        topMargin=MARGIN, bottomMargin=MARGIN,
    )

    # ── Styles ────────────────────────────────────────────────────────────────
    def ps(name, **kw):
        defaults = dict(fontName="Helvetica", fontSize=10, textColor=C_BLACK, leading=14)
        defaults.update(kw)
        base = ParagraphStyle(name, **defaults)
        return base

    style_eyebrow = ps("eyebrow", fontSize=8, textColor=C_LIGHT,
                        spaceBefore=0, spaceAfter=6, leading=10)
    style_cover_title = ps("cover_title", fontSize=28, textColor=C_BLACK,
                            fontName="Helvetica", leading=32, spaceAfter=6,
                            letterSpacing=-0.5)
    style_cover_url = ps("cover_url", fontSize=11, textColor=C_LIGHT, spaceAfter=0)
    style_big_num = ps("big_num", fontSize=30, textColor=C_BLACK,
                        fontName="Helvetica", leading=34, spaceAfter=2)
    style_stat_label = ps("stat_label", fontSize=9, textColor=C_LIGHT, leading=11)
    style_section_title = ps("section_title", fontSize=18, textColor=C_BLACK,
                              fontName="Helvetica", leading=22, spaceAfter=4)
    style_record_count = ps("record_count", fontSize=11, textColor=C_LIGHT,
                             spaceAfter=16)
    style_note = ps("note", fontSize=8, textColor=C_HINT, spaceAfter=8)
    style_sum_label = ps("sum_label", fontSize=10, textColor=C_LIGHT, leading=12)

    # ── Page number footer callback ───────────────────────────────────────────
    page_nums = [0]

    def on_page(canvas, doc):
        page_nums[0] += 1
        canvas.saveState()
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(C_HINT)
        # Left: brand
        canvas.drawString(MARGIN, 14 * mm, "InfraLens")
        # Right: page number
        canvas.drawRightString(PAGE_W - MARGIN, 14 * mm, str(page_nums[0]))
        # Top hairline
        canvas.setStrokeColor(C_HAIRLINE)
        canvas.setLineWidth(0.3)
        canvas.line(MARGIN, PAGE_H - MARGIN + 4, PAGE_W - MARGIN, PAGE_H - MARGIN + 4)
        canvas.restoreState()

    story = []

    # ── COVER PAGE ────────────────────────────────────────────────────────────
    story.append(Spacer(1, 1.8 * cm))
    story.append(Paragraph("InfraLens", style_eyebrow))
    story.append(Paragraph("Infrastructure<br/>Inventory Report", style_cover_title))
    story.append(Spacer(1, 6))

    # Source URL
    appliance_url = ""
    clouds = data.get("clouds", [])
    story.append(Paragraph(appliance_url or "InfraLens Report", style_cover_url))
    story.append(Spacer(1, 1.2 * cm))

    # Hairline divider
    story.append(HRFlowable(width=INNER_W, thickness=0.4, color=C_HAIRLINE, spaceAfter=20))

    # Top-level stats — 4 numbers in a row
    total = sum(len(data.get(k, [])) for _, k in SHEET_MAP)
    stat_items = [
        (str(total),                             "Total records"),
        (str(len(data.get("clouds", []))),        "Clouds"),
        (str(len(data.get("virtualimages", []))), "Virtual images"),
        (str(len(data.get("networks", []))),      "Networks"),
    ]

    # Two rows: big numbers on top, labels below — all in one flat Table
    stat_col_w = INNER_W / 4
    stat_rows = [
        [Paragraph(n, style_big_num)    for n, _ in stat_items],
        [Paragraph(l, style_stat_label) for _, l in stat_items],
    ]
    stat_tbl = Table(stat_rows, colWidths=[stat_col_w] * 4)
    stat_style = TableStyle([
        ("ALIGN",        (0, 0), (-1, -1), "LEFT"),
        ("VALIGN",       (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING",  (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING",   (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING",(0, 0), (-1, -1), 6),
    ])
    # Hairline dividers between columns (cols 1, 2, 3)
    for col in range(1, 4):
        stat_style.add("LINEBEFORE",   (col, 0), (col, -1), 0.4, C_HAIRLINE)
        stat_style.add("LEFTPADDING",  (col, 0), (col, -1), 20)
    stat_tbl.setStyle(stat_style)
    story.append(stat_tbl)

    # Date and confidential at the bottom of cover
    story.append(Spacer(1, 1.5 * cm))
    story.append(HRFlowable(width=INNER_W, thickness=0.4, color=C_HAIRLINE, spaceAfter=10))
    footer_data = [[
        Paragraph(f"Generated {date_str} at {time_str}", style_stat_label),
        Paragraph("Confidential", ps("conf", fontSize=8, textColor=C_HINT,
                                      alignment=TA_RIGHT)),
    ]]
    footer_tbl = Table(footer_data, colWidths=[INNER_W * 0.6, INNER_W * 0.4])
    footer_tbl.setStyle(TableStyle([
        ("ALIGN",       (1, 0), (1, 0), "RIGHT"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING",(0, 0), (-1, -1), 0),
        ("TOPPADDING",  (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING",(0,0), (-1, -1), 0),
    ]))
    story.append(footer_tbl)
    story.append(PageBreak())

    # ── SUMMARY PAGE ─────────────────────────────────────────────────────────
    story.append(Spacer(1, 0.6 * cm))
    story.append(Paragraph("Inventory summary", style_eyebrow))
    story.append(Spacer(1, 0.4 * cm))
    story.append(HRFlowable(width=INNER_W, thickness=0.4, color=C_HAIRLINE, spaceAfter=0))

    # Build two-column summary table
    label_map = {k: n for n, k in SHEET_MAP}
    all_rows_left  = []
    all_rows_right = []

    flat_items = [(label_map[k], len(data.get(k, []))) for _, k in SHEET_MAP]
    mid = len(flat_items) // 2
    left_items  = flat_items[:mid]
    right_items = flat_items[mid:]

    def sum_row(name, count):
        count_str = str(count) if count > 0 else "—"
        count_col = C_BLACK if count > 0 else C_HINT
        return [
            Paragraph(name, ps("srl", fontSize=10, textColor=C_BLACK, leading=12)),
            Paragraph(count_str, ps("src", fontSize=10, textColor=count_col,
                                     alignment=TA_RIGHT, leading=12)),
        ]

    left_data  = [sum_row(n, c) for n, c in left_items]
    right_data = [sum_row(n, c) for n, c in right_items]

    col_w = (INNER_W - 3 * cm) / 2   # leave gap between columns

    def make_sum_tbl(rows):
        t = Table(rows, colWidths=[col_w * 0.78, col_w * 0.22])
        ts = TableStyle([
            ("ALIGN",        (1, 0), (1, -1), "RIGHT"),
            ("VALIGN",       (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING",  (0, 0), (-1, -1), 0),
            ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ("TOPPADDING",   (0, 0), (-1, -1), 8),
            ("BOTTOMPADDING",(0, 0), (-1, -1), 8),
            ("LINEBELOW",    (0, 0), (-1, -2), 0.3, C_HAIRLINE),
        ])
        t.setStyle(ts)
        return t

    combined = Table(
        [[make_sum_tbl(left_data), Spacer(3 * cm, 1), make_sum_tbl(right_data)]],
        colWidths=[col_w, 3 * cm, col_w],
    )
    combined.setStyle(TableStyle([
        ("VALIGN",       (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING",  (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING",   (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING",(0, 0), (-1, -1), 0),
    ]))
    story.append(combined)
    story.append(PageBreak())

    # ── DETAIL PAGES — one per resource ──────────────────────────────────────
    for sheet_name, key in SHEET_MAP:
        records = data.get(key, [])
        if not records:
            continue
        df = _to_df(records)
        if df.empty:
            continue

        section = KEY_TO_SECTION.get(key, "")
        capped  = len(records) > MAX_PDF_ROWS

        page_elements = []
        page_elements.append(Spacer(1, 0.6 * cm))
        if section:
            page_elements.append(Paragraph(section.upper(), style_eyebrow))
        page_elements.append(Paragraph(sheet_name, style_section_title))
        count_label = f"{len(records):,} record{'s' if len(records) != 1 else ''}"
        if capped:
            count_label += f"  ·  Showing first {MAX_PDF_ROWS:,}. Download Excel for full data."
        page_elements.append(Paragraph(count_label, style_record_count))
        page_elements.append(HRFlowable(width=INNER_W, thickness=0.4,
                                         color=C_HAIRLINE, spaceAfter=0))

        # Build table
        subset = _pick_columns(df.head(MAX_PDF_ROWS), key).fillna("").astype(str)
        headers = [_friendly_col(c) for c in subset.columns]
        col_keys = list(subset.columns)

        rows = []
        # Header row
        header_cells = [
            Paragraph(h, ps(f"th{i}", fontSize=8, textColor=C_LIGHT,
                             leading=10, letterSpacing=0.3))
            for i, h in enumerate(headers)
        ]
        rows.append(header_cells)

        # Data rows
        for _, row in subset.iterrows():
            cells = []
            for col in col_keys:
                raw = str(row[col])
                val = _fmt_cell(col, raw)

                # Status column — add colour
                if "status" in col.lower() or "powerstate" in col.lower() or "active" in col.lower():
                    c = _status_color(raw)
                    cells.append(Paragraph(
                        val,
                        ps(f"st{col}", fontSize=8, textColor=c, leading=11)
                    ))
                else:
                    cells.append(Paragraph(
                        val,
                        ps(f"td{col}", fontSize=8, textColor=C_BLACK
                           if col_keys.index(col) <= 1 else C_MEDIUM, leading=11)
                    ))
            rows.append(cells)

        n_cols = len(col_keys)
        # ID column gets a narrow fixed width; rest distributed
        id_w   = 1.0 * cm
        rest_w = (INNER_W - id_w) / max(n_cols - 1, 1)
        col_ws = [id_w] + [rest_w] * (n_cols - 1)

        tbl = Table(rows, colWidths=col_ws, repeatRows=1)
        tbl_style = TableStyle([
            # Header
            ("TOPPADDING",   (0, 0), (-1, 0),  8),
            ("BOTTOMPADDING",(0, 0), (-1, 0),  8),
            ("LINEBELOW",    (0, 0), (-1, 0),  0.4, C_HAIRLINE),
            # Body
            ("TOPPADDING",   (0, 1), (-1, -1), 6),
            ("BOTTOMPADDING",(0, 1), (-1, -1), 6),
            ("LINEBELOW",    (0, 1), (-1, -2), 0.3, C_HAIRLINE),
            ("ROWBACKGROUNDS",(0, 1),(-1, -1), [C_WHITE, C_ROW_ALT]),
            # All
            ("LEFTPADDING",  (0, 0), (-1, -1), 0),
            ("RIGHTPADDING", (0, 0), (-1, -1), 8),
            ("VALIGN",       (0, 0), (-1, -1), "MIDDLE"),
        ])
        tbl.setStyle(tbl_style)
        page_elements.append(tbl)
        page_elements.append(PageBreak())

        story.extend(page_elements)

    doc.build(story, onFirstPage=on_page, onLaterPages=on_page)
    buf.seek(0)
    return buf
