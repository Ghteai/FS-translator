"""Turn a translated document right-to-left.

- paragraphs: w:bidi (table-cell paragraphs without Arabic, e.g. number columns, are left alone)
- runs containing Arabic: w:rtl, w:lang/@w:bidi, and the complex-script twins of
  font/bold/italic/size (Word formats Arabic with rFonts@cs, bCs, iCs, szCs, not
  with the Latin ones, so without this Arabic text ignores the source formatting)
- the complex-script font is FS_CS_FONT (default Times New Roman) everywhere; with
  FS_CS_FONT=source it is the source's own Latin font at the same level (run,
  style, defaults), theme fonts resolved to their names
- tables: w:bidiVisual (mirrors column order); floating table position mirrored
- frames (w:framePr) and section (w:sectPr/w:bidi) mirrored
- styles.xml: same complex-script mirroring on every style
- numbering.xml: letter lists -> arabicAbjad, Roman -> decimal
All insertions go through `ensure_child`, which keeps schema order.
"""
from __future__ import annotations

from lxml import etree

from .config import CS_FONT
from .ooxml import ensure_child, ensure_props, has_arabic, in_table, is_w, w

BIDI_LANG = "ar-SA"
_A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"

_MIRROR_PAIRS = (("b", "bCs"), ("i", "iCs"), ("sz", "szCs"))
_SWAP_LR = {"left": "right", "right": "left"}
_NUMFMT_MAP = {
    "lowerLetter": "arabicAbjad",
    "upperLetter": "arabicAbjad",
    "lowerRoman": "decimal",
    "upperRoman": "decimal",
}


def apply_rtl_part(root: etree._Element, theme: dict[str, str] | None = None) -> dict:
    stats = {"paragraphs": 0, "runs": 0, "tables": 0, "frames": 0, "sections": 0}

    for p in root.iter(w("p")):
        texts = _own_texts(p)
        cell = in_table(p)
        if not cell or has_arabic(texts):
            ppr = ensure_props(p, "pPr")
            ensure_child(ppr, "bidi")
            stats["paragraphs"] += 1
            if cell:
                _keep_right_alignment(ppr)
        ppr = p.find(w("pPr"))
        if ppr is not None:
            # The paragraph mark sets the height of empty lines and empty table
            # cells; in a right-to-left paragraph Word sizes it with szCs.
            mark = ppr.find(w("rPr"))
            if mark is not None:
                mirror_cs(mark, theme)
            frame = ppr.find(w("framePr"))
            if frame is not None and _mirror_attr(frame, "xAlign"):
                stats["frames"] += 1

    for r in root.iter(w("r")):
        if has_arabic("".join(t.text or "" for t in r.findall(w("t")))):
            apply_rtl_run(r, theme)
            stats["runs"] += 1

    for tbl in root.iter(w("tbl")):
        tblpr = ensure_props(tbl, "tblPr")
        ensure_child(tblpr, "bidiVisual")
        tblp = tblpr.find(w("tblpPr"))
        if tblp is not None:
            _mirror_attr(tblp, "tblpXSpec")
        stats["tables"] += 1

    for sect in root.iter(w("sectPr")):
        ensure_child(sect, "bidi")
        stats["sections"] += 1
    return stats


def apply_rtl_run(run, theme: dict[str, str] | None = None) -> None:
    rpr = ensure_props(run, "rPr")
    mirror_cs(rpr, theme)
    ensure_child(rpr, "rtl")
    lang = ensure_child(rpr, "lang")
    lang.set(w("bidi"), BIDI_LANG)


def mirror_cs(rpr, theme: dict[str, str] | None = None) -> None:
    """Make the complex-script font and bCs/iCs/szCs equal the Latin font and b/i/sz
    at this level (present with the same value, or absent so they inherit)."""
    mirror_cs_font(rpr, theme)
    for src_name, dst_name in _MIRROR_PAIRS:
        src = rpr.find(w(src_name))
        dst = rpr.find(w(dst_name))
        if src is None:
            if dst is not None:
                rpr.remove(dst)
            continue
        dst = ensure_child(rpr, dst_name, "rPr")
        dst.attrib.clear()
        dst.attrib.update(src.attrib)


def mirror_cs_font(rpr, theme: dict[str, str] | None = None) -> None:
    """rFonts@cs := the Latin font set at this level. A level that sets no Latin
    font gets no cs font either, so it inherits the one mirrored further up the
    style chain; Arabic text then shows in the same font as the English did."""
    fonts = rpr.find(w("rFonts"))
    if CS_FONT:
        fonts = fonts if fonts is not None else ensure_child(rpr, "rFonts", "rPr")
        fonts.set(w("cs"), CS_FONT)
        fonts.attrib.pop(w("cstheme"), None)
        return
    if fonts is None:
        return
    latin = _latin_font(fonts, theme or {})
    fonts.attrib.pop(w("cstheme"), None)
    if latin:
        fonts.set(w("cs"), latin)
    else:
        fonts.attrib.pop(w("cs"), None)
        if not fonts.attrib and len(fonts) == 0:
            rpr.remove(fonts)


def _latin_font(fonts, theme: dict[str, str]) -> str | None:
    """The Latin font Word shows for this level. A theme font (asciiTheme) wins
    over a fixed name (ascii) on the same element: Word keeps a stale fixed name
    next to the theme reference, e.g. ascii="Arial" asciiTheme="minorHAnsi" shows
    the theme's font (Times New Roman), not Arial."""
    for attr in ("asciiTheme", "hAnsiTheme"):
        slot = fonts.get(w(attr))
        if slot:
            name = theme.get("major" if slot.startswith("major") else "minor")
            if name:
                return name
    for attr in ("ascii", "hAnsi"):
        if fonts.get(w(attr)):
            return fonts.get(w(attr))
    return None


def theme_fonts(theme_root: etree._Element | None) -> dict[str, str]:
    """{'major': 'Calibri Light', 'minor': 'Calibri'} from a theme part's Latin fonts."""
    out: dict[str, str] = {}
    if theme_root is None:
        return out
    for kind in ("major", "minor"):
        latin = theme_root.find(f".//{{{_A_NS}}}{kind}Font/{{{_A_NS}}}latin")
        if latin is not None and latin.get("typeface"):
            out[kind] = latin.get("typeface")
    return out


def apply_rtl_styles(root: etree._Element, theme: dict[str, str] | None = None) -> dict:
    stats = {"styles": 0}
    for rpr in root.iter(w("rPr")):
        mirror_cs(rpr, theme)

    defaults_rpr = _doc_defaults_rpr(root)
    lang = ensure_child(defaults_rpr, "lang")
    lang.set(w("bidi"), BIDI_LANG)

    stats["styles"] = len(root.findall(w("style")))
    return stats


def apply_rtl_numbering(root: etree._Element) -> dict:
    stats = {"list_formats_changed": 0}
    for fmt in root.iter(w("numFmt")):
        new = _NUMFMT_MAP.get(fmt.get(w("val")))
        if new:
            fmt.set(w("val"), new)
            stats["list_formats_changed"] += 1
    for rpr in root.iter(w("rPr")):
        mirror_cs(rpr)
    return stats


# --- helpers ------------------------------------------------------------------

def _own_texts(p) -> str:
    """Text of the paragraph itself, excluding paragraphs nested in text boxes."""
    out = []
    for t in p.iter(w("t")):
        anc = t.getparent()
        while anc is not None and not is_w(anc, "p"):
            anc = anc.getparent()
        if anc is p:
            out.append(t.text or "")
    return "".join(out)



def _keep_right_alignment(ppr) -> None:
    """In a bidi paragraph Word swaps jc left/right. A right-aligned cell heading
    (e.g. 'Notes', '2025') must stay right so it lines up with the number cells
    below it, which are not bidi and keep their right alignment."""
    jc = ppr.find(w("jc"))
    if jc is None:
        return
    val = jc.get(w("val"))
    if val == "right":
        jc.set(w("val"), "left")
    elif val == "end":
        jc.set(w("val"), "start")


def _mirror_attr(el, attr: str) -> bool:
    val = el.get(w(attr))
    if val in _SWAP_LR:
        el.set(w(attr), _SWAP_LR[val])
        return True
    return False


def _doc_defaults_rpr(styles_root):
    defaults = styles_root.find(w("docDefaults"))
    if defaults is None:
        defaults = etree.SubElement(styles_root, w("docDefaults"))
        styles_root.insert(0, defaults)
    rpr_default = defaults.find(w("rPrDefault"))
    if rpr_default is None:
        rpr_default = etree.SubElement(defaults, w("rPrDefault"))
        defaults.insert(0, rpr_default)
    rpr = rpr_default.find(w("rPr"))
    if rpr is None:
        rpr = etree.SubElement(rpr_default, w("rPr"))
    return rpr
