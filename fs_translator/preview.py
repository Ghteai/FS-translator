"""Render a .docx as HTML for an in-browser preview (no Word, no external scripts).

A preview, not a layout engine: pages are split only at explicit page and
section breaks. It shows what matters for checking a translation:
- fonts, sizes, bold/italic/underline, colours, highlighting; Arabic runs use the
  complex-script font/size (rFonts@cs, szCs, bCs, iCs) like Word does
- paragraph direction (w:bidi), alignment, indents, spacing, tab stops, lists
- tables: column widths, merged cells, borders, shading, w:bidiVisual
- headers/footers, footnotes, images (PNG/JPEG/GIF/BMP/SVG)
Properties follow Word's order: defaults -> table style -> paragraph style ->
numbering level -> character style -> direct formatting.
"""
from __future__ import annotations

import base64
import html
import posixpath
import re
import zipfile
from pathlib import Path

from lxml import etree

from .ooxml import W_NS, has_arabic, local

A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
WP_NS = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"
PR_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_PARSER = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True)

_HEX = re.compile(r"^[0-9A-Fa-f]{6}$")
_IMG_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
              ".bmp": "image/bmp", ".svg": "image/svg+xml"}
_HIGHLIGHT = {"darkYellow": "#808000", "darkGray": "#808080", "lightGray": "#D3D3D3"}
_ABJAD = "أبجدهوزحطيكلمنسعفصقرشتثخذضظغ"
_ALPHA = "أبتثجحخدذرزسشصضطظعغفقكلمنهوي"
_PAGE = object()                       # marker: page break inside the flow
_MERGED = {"ind", "spacing", "lang"}                # merged attribute by attribute
_FONT_PAIRS = (("ascii", "asciiTheme"), ("hAnsi", "hAnsiTheme"), ("cs", "cstheme"), ("eastAsia", "eastAsiaTheme"))
_BORDERED = {"pBdr", "tblBorders", "tcBorders", "tblCellMar", "tcMar"}


def W(tag: str) -> str:
    return f"{{{W_NS}}}{tag}"


def _wa(el, name: str, default=None):
    return el.get(W(name), default) if el is not None else default


def _on(props: dict, name: str) -> bool:
    attrs = props.get(name)
    return attrs is not None and attrs.get("val", "true") not in ("0", "false", "off", "none")


def _num(val, default=0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _pt(twips) -> str:
    return f"{_num(twips) / 20:.2f}pt"


# --- properties ------------------------------------------------------------------

def _props(container) -> dict:
    """{'b': {}, 'sz': {'val': '20'}, 'tabs': [...], 'numPr': {...}, 'pBdr': {'top': {...}}}"""
    out: dict = {}
    if container is None:
        return out
    for c in container:
        if not isinstance(c.tag, str) or etree.QName(c).namespace != W_NS:
            continue
        name = local(c)
        if name == "tabs":
            out["tabs"] = [_attrs(t) for t in c.findall(W("tab"))]
        elif name == "numPr":
            out["numPr"] = {local(k): _wa(k, "val") for k in c if isinstance(k.tag, str)}
        elif name in _BORDERED:
            out[name] = {local(k): _attrs(k) for k in c if isinstance(k.tag, str)}
        elif name not in ("rPr", "sectPr", "pPrChange", "rPrChange"):
            out[name] = _attrs(c)
    return out


def _attrs(el) -> dict:
    return {etree.QName(k).localname: v for k, v in el.attrib.items()}


def _merge(layers) -> dict:
    out: dict = {}
    for layer in layers:
        for name, val in layer.items():
            if name == "rFonts":
                # A level that names a font replaces the inherited choice for that
                # script entirely: a direct ascii="Arial" beats a style's asciiTheme.
                merged = dict(out.get(name, {}))
                for pair in _FONT_PAIRS:
                    if any(k in val for k in pair):
                        for k in pair:
                            merged.pop(k, None)
                merged.update(val)
                out[name] = merged
            elif name in _MERGED or name in _BORDERED or name == "numPr":
                merged = dict(out.get(name, {}))
                merged.update(val)
                out[name] = merged
            elif name == "tabs":
                stops = {t.get("pos"): t for t in out.get("tabs", [])}
                for t in val:
                    if t.get("val") == "clear":
                        stops.pop(t.get("pos"), None)
                    else:
                        stops[t.get("pos")] = t
                out["tabs"] = list(stops.values())
            else:
                out[name] = val
    return out


class _Styles:
    def __init__(self, root, theme: dict):
        self.theme = theme
        self.by_id: dict[str, etree._Element] = {}
        self.default: dict[str, str] = {}
        self.doc_rpr: dict = {}
        self.doc_ppr: dict = {}
        if root is None:
            return
        for s in root.findall(W("style")):
            sid = _wa(s, "styleId")
            if sid:
                self.by_id[sid] = s
                if _wa(s, "default") in ("1", "true"):
                    self.default[_wa(s, "type")] = sid
        dd = root.find(W("docDefaults"))
        if dd is not None:
            self.doc_rpr = _props(dd.find(f"{W('rPrDefault')}/{W('rPr')}"))
            self.doc_ppr = _props(dd.find(f"{W('pPrDefault')}/{W('pPr')}"))

    def chain(self, sid: str | None) -> list:
        out, seen = [], set()
        while sid and sid in self.by_id and sid not in seen:
            seen.add(sid)
            out.append(self.by_id[sid])
            based = self.by_id[sid].find(W("basedOn"))
            sid = _wa(based, "val")
        return out[::-1]

    def layers(self, sid: str | None, kind: str) -> list[dict]:
        return [_props(s.find(W(kind))) for s in self.chain(sid)]


# --- document --------------------------------------------------------------------

class _Doc:
    def __init__(self, path):
        self.zip = zipfile.ZipFile(path)
        self.names = set(self.zip.namelist())
        theme_part = next((n for n in sorted(self.names) if n.startswith("word/theme/") and n.endswith(".xml")), None)
        self.theme = self._theme(self.xml(theme_part) if theme_part else None)
        self.styles = _Styles(self.xml("word/styles.xml"), self.theme)
        self.numbering = self._numbering(self.xml("word/numbering.xml"))
        settings = self.xml("word/settings.xml")
        tab = settings.find(W("defaultTabStop")) if settings is not None else None
        self.default_tab = _num(_wa(tab, "val"), 720) or 720
        self.counters: dict = {}
        self.footnote_no = 0

    def xml(self, name):
        if not name or name not in self.names:
            return None
        return etree.fromstring(self.zip.read(name), _PARSER)

    def rels(self, part: str) -> dict[str, str]:
        folder, base = posixpath.split(part)
        root = self.xml(posixpath.join(folder, "_rels", base + ".rels"))
        out = {}
        if root is None:
            return out
        for r in root.findall(f"{{{PR_NS}}}Relationship"):
            if r.get("TargetMode") == "External":
                continue
            out[r.get("Id")] = posixpath.normpath(posixpath.join(folder, r.get("Target", "")))
        return out

    @staticmethod
    def _theme(root) -> dict:
        out = {}
        if root is None:
            return out
        for kind in ("major", "minor"):
            font = root.find(f".//{{{A_NS}}}{kind}Font")
            if font is None:
                continue
            for script, key in (("latin", ""), ("cs", "Bidi")):
                el = font.find(f"{{{A_NS}}}{script}")
                face = el.get("typeface") if el is not None else ""
                if not face and script == "cs":
                    arab = font.find(f"{{{A_NS}}}font[@script='Arab']")
                    face = arab.get("typeface") if arab is not None else ""
                if face:
                    out[kind + (key or "HAnsi")] = face
            if kind + "HAnsi" in out:
                out[kind + "Ascii"] = out[kind + "HAnsi"]
        return out

    def _numbering(self, root) -> dict:
        nums: dict = {}
        if root is None:
            return nums
        abstract = {_wa(a, "abstractNumId"): a for a in root.findall(W("abstractNum"))}
        for n in root.findall(W("num")):
            a = abstract.get(_wa(n.find(W("abstractNumId")), "val"))
            if a is None:
                continue
            levels = {}
            for lvl in a.findall(W("lvl")):
                levels[_wa(lvl, "ilvl")] = lvl
            for ov in n.findall(W("lvlOverride")):
                lvl = ov.find(W("lvl"))
                if lvl is not None:
                    levels[_wa(ov, "ilvl")] = lvl
                start = ov.find(W("startOverride"))
                if start is not None and _wa(ov, "ilvl") in levels:
                    levels[_wa(ov, "ilvl") + "#start"] = _wa(start, "val")
            nums[_wa(n, "numId")] = {"levels": levels, "abstract": _wa(a, "abstractNumId")}
        return nums


def render_docx_html(path: str | Path, title: str = "") -> str:
    doc = _Doc(path)
    root = doc.xml("word/document.xml")
    body = root.find(W("body")) if root is not None else None
    rels = doc.rels("word/document.xml")
    footnotes = doc.xml("word/footnotes.xml")
    r = _Renderer(doc, "word/document.xml", rels, footnotes)

    # Sections: each paragraph-level sectPr ends one; the body's last sectPr ends the last.
    sections: list[tuple[list, etree._Element | None]] = []
    current: list = []
    for child in (body if body is not None else []):
        if not isinstance(child.tag, str):
            continue
        if local(child) == "sectPr":
            continue
        current.append(child)
        sect = child.find(f"{W('pPr')}/{W('sectPr')}") if local(child) == "p" else None
        if sect is not None:
            sections.append((current, sect))
            current = []
    final = body.find(W("sectPr")) if body is not None else None
    if current or not sections:
        sections.append((current, final))

    pages_html = []
    refs: dict[str, dict[str, str]] = {"header": {}, "footer": {}}
    for blocks, sect in sections:
        for kind in ("header", "footer"):
            own = {_wa(ref, "type", "default"): ref.get(f"{{{R_NS}}}id")
                   for ref in (sect.findall(W(kind + "Reference")) if sect is not None else [])}
            if own:
                refs[kind] = {**refs[kind], **own}
        title_pg = sect is not None and sect.find(W("titlePg")) is not None and _wa(sect.find(W("titlePg")), "val", "1") not in ("0", "false")
        page_style = _page_style(sect)
        bidi_sect = sect is not None and sect.find(W("bidi")) is not None

        pages: list[list[str]] = [[]]
        for block in blocks:
            for piece in r.block(block):
                if piece is _PAGE:
                    pages.append([])
                else:
                    pages[-1].append(piece)
        for i, page in enumerate(pages):
            kind = "first" if (i == 0 and title_pg) else "default"
            head = _part_html(doc, refs["header"].get(kind), rels, footnotes)
            foot = _part_html(doc, refs["footer"].get(kind), rels, footnotes)
            notes = "".join(r.take_notes())
            pages_html.append(
                f'<section class="page" style="{page_style}"{" dir=rtl" if bidi_sect else ""}>'
                f'<header>{head}</header><div class="body">{"".join(page)}</div>'
                f'{f"<aside class=notes>{notes}</aside>" if notes else ""}<footer>{foot}</footer></section>')
    defaults = _Run.css(doc, doc.styles.doc_rpr, arabic=False)
    return _PAGE_TEMPLATE.format(title=html.escape(title), defaults=defaults, pages="".join(pages_html))


def _part_html(doc: _Doc, rid: str | None, rels: dict, footnotes) -> str:
    if not rid or rid not in rels:
        return ""
    part = rels[rid]
    root = doc.xml(part)
    if root is None:
        return ""
    r = _Renderer(doc, part, doc.rels(part), footnotes, count_notes=False)
    return "".join(p for b in root if isinstance(b.tag, str) for p in r.block(b) if p is not _PAGE)


def _page_style(sect) -> str:
    sz = sect.find(W("pgSz")) if sect is not None else None
    mar = sect.find(W("pgMar")) if sect is not None else None
    width = _num(_wa(sz, "w"), 11906)
    height = _num(_wa(sz, "h"), 16838)
    m = {k: _num(_wa(mar, k), d) for k, d in (("top", 1440), ("bottom", 1440), ("left", 1440), ("right", 1440),
                                                 ("header", 708), ("footer", 708))}
    return (f"width:{_pt(width)};min-height:{_pt(height)};padding:{_pt(m['header'])} {_pt(m['right'])} "
            f"{_pt(m['footer'])} {_pt(m['left'])};--top:{_pt(max(m['top'] - m['header'], 0))};"
            f"--bottom:{_pt(max(m['bottom'] - m['footer'], 0))}")


# --- runs ------------------------------------------------------------------------

class _Run:
    @staticmethod
    def css(doc: _Doc, p: dict, arabic: bool) -> str:
        out = []
        fonts = p.get("rFonts", {})
        if arabic:
            face = doc.theme.get(fonts.get("cstheme", ""), "") or fonts.get("cs")
            size = p.get("szCs") or p.get("sz")
            bold, italic = _on(p, "bCs"), _on(p, "iCs")
        else:
            face = doc.theme.get(fonts.get("asciiTheme") or fonts.get("hAnsiTheme") or "", "")                 or fonts.get("ascii") or fonts.get("hAnsi")
            size = p.get("sz")
            bold, italic = _on(p, "b"), _on(p, "i")
        if face:
            out.append(f"font-family:{_font(face)}")
        if size and _num(size.get("val")):
            out.append(f"font-size:{_num(size.get('val')) / 2:g}pt")
        out.append("font-weight:" + ("bold" if bold else "normal"))
        out.append("font-style:" + ("italic" if italic else "normal"))
        color = p.get("color", {}).get("val", "")
        if _HEX.match(color):
            out.append(f"color:#{color}")
        deco = []
        u = p.get("u")
        if u and u.get("val", "single") != "none":
            deco.append("underline")
            if u.get("val") == "double":
                out.append("text-decoration-style:double")
        if _on(p, "strike") or _on(p, "dstrike"):
            deco.append("line-through")
        if deco:
            out.append("text-decoration-line:" + " ".join(deco))
        if _on(p, "caps"):
            out.append("text-transform:uppercase")
        if _on(p, "smallCaps"):
            out.append("font-variant:small-caps")
        va = p.get("vertAlign", {}).get("val")
        if va in ("superscript", "subscript"):
            out.append(f"vertical-align:{'super' if va == 'superscript' else 'sub'};font-size:smaller")
        hl = p.get("highlight", {}).get("val")
        if hl and hl != "none":
            out.append(f"background:{_HIGHLIGHT.get(hl, hl.lower())}")
        fill = p.get("shd", {}).get("fill", "")
        if _HEX.match(fill) and not hl:
            out.append(f"background:#{fill}")
        spacing = p.get("spacing", {}).get("val")
        if spacing:
            out.append(f"letter-spacing:{_pt(spacing)}")
        return ";".join(out)


def _font(face: str) -> str:
    face = re.sub(r"[\"'\\;<>{}]", "", face)
    return f"'{face}'"


# --- blocks ------------------------------------------------------------------------

class _Renderer:
    def __init__(self, doc: _Doc, part: str, rels: dict, footnotes, count_notes: bool = True):
        self.doc, self.part, self.rels, self.footnotes = doc, part, rels, footnotes
        self.count_notes = count_notes
        self.notes: list[str] = []

    def take_notes(self) -> list[str]:
        notes, self.notes = self.notes, []
        return notes

    def block(self, el, table_style: str | None = None):
        name = local(el)
        if name == "p":
            yield from self.paragraph(el, table_style)
        elif name == "tbl":
            yield from self.table(el)
        elif name == "sdt":
            content = el.find(W("sdtContent"))
            for c in (content if content is not None else []):
                if isinstance(c.tag, str):
                    yield from self.block(c, table_style)
        elif name in ("customXml", "ins"):
            for c in el:
                if isinstance(c.tag, str):
                    yield from self.block(c, table_style)

    # -- paragraphs --
    def paragraph(self, p, table_style: str | None = None):
        st = self.doc.styles
        ppr_el = p.find(W("pPr"))
        direct = _props(ppr_el)
        sid = direct.get("pStyle", {}).get("val") or st.default.get("paragraph")
        tbl_layers_p = st.layers(table_style, "pPr") if table_style else []
        tbl_layers_r = st.layers(table_style, "rPr") if table_style else []
        style_ppr = _merge([st.doc_ppr, *tbl_layers_p, *st.layers(sid, "pPr")])
        num = _merge([style_ppr, direct]).get("numPr", {})
        lvl = self._level(num)
        lvl_ppr = _props(lvl.find(W("pPr"))) if lvl is not None else {}
        pp = _merge([style_ppr, lvl_ppr, direct])
        para_rpr = _merge([st.doc_rpr, *tbl_layers_r, *st.layers(sid, "rPr")])
        mark_rpr = _merge([para_rpr, _props(ppr_el.find(W("rPr")) if ppr_el is not None else None)])

        rtl = _on(pp, "bidi")
        if _on(pp, "pageBreakBefore"):
            yield _PAGE

        # Content: list of segments split at tabs; each segment a list of html pieces.
        segments: list[list[str]] = [[]]
        breaks_after: list = []
        self._inline(p, para_rpr, segments, breaks_after)

        label = self._label(num, lvl, mark_rpr, rtl) if lvl is not None else ""
        style = self._para_css(pp, rtl)
        text_html = self._layout_tabs(segments, pp, rtl, mark_rpr)
        cls = "p rtl" if rtl else "p"
        if not text_html.strip() and not label:
            text_html = f'<span style="{_Run.css(self.doc, mark_rpr, rtl)}">​</span>'
        dir_attr = ' dir="rtl"' if rtl else ' dir="ltr"'
        # Page breaks inside the paragraph: emitted after it (preview approximation).
        yield f'<p class="{cls}"{dir_attr} style="{style}">{label}{text_html}</p>'
        for _ in breaks_after:
            yield _PAGE

    def _inline(self, container, para_rpr, segments, breaks_after):
        for c in container:
            if not isinstance(c.tag, str):
                continue
            ns = etree.QName(c).namespace
            name = local(c)
            if ns == MC_NS and name == "AlternateContent":
                choice = c.find(f"{{{MC_NS}}}Choice")
                if choice is not None:
                    self._inline(choice, para_rpr, segments, breaks_after)
                continue
            if ns != W_NS:
                continue
            if name == "r":
                self._run(c, para_rpr, segments, breaks_after)
            elif name in ("hyperlink", "ins", "smartTag", "customXml", "fldSimple", "dir", "bdo", "moveTo"):
                self._inline(c, para_rpr, segments, breaks_after)
            elif name == "sdt":
                content = c.find(W("sdtContent"))
                if content is not None:
                    self._inline(content, para_rpr, segments, breaks_after)

    def _run(self, run, para_rpr, segments, breaks_after):
        st = self.doc.styles
        direct = _props(run.find(W("rPr")))
        rstyle = direct.get("rStyle", {}).get("val")
        props = _merge([para_rpr, *st.layers(rstyle, "rPr"), direct])
        if _on(props, "vanish"):
            return
        for c in run:
            if not isinstance(c.tag, str):
                continue
            name = local(c)
            ns = etree.QName(c).namespace
            if ns == MC_NS and name == "AlternateContent":
                choice = c.find(f"{{{MC_NS}}}Choice")
                for d in (choice if choice is not None else []):
                    if local(d) == "drawing":
                        segments[-1].append(self._drawing(d))
                continue
            if name == "t":
                text = c.text or ""
                if not text:
                    continue
                arabic = _on(props, "rtl") or _on(props, "cs") or has_arabic(text)
                segments[-1].append(f'<span style="{_Run.css(self.doc, props, arabic)}">{html.escape(text)}</span>')
            elif name == "tab":
                segments.append([])
            elif name in ("br", "cr"):
                if _wa(c, "type") == "page":
                    breaks_after.append(True)
                elif _wa(c, "type") != "column":
                    segments[-1].append("<br>")
            elif name == "noBreakHyphen":
                segments[-1].append("‑")
            elif name == "sym":
                code = int(_num(int(_wa(c, "char", "2022"), 16) if re.fullmatch(r"[0-9A-Fa-f]{1,5}", _wa(c, "char", "")) else 0x2022))
                segments[-1].append(html.escape(chr(0x2022 if code >= 0xF000 or code < 0x20 else code)))
            elif name == "footnoteReference":
                segments[-1].append(self._footnote(c, props))
            elif name == "footnoteRef":
                segments[-1].append(f'<sup>{self.doc.footnote_no}</sup> ')
            elif name in ("drawing", "pict", "object"):
                segments[-1].append(self._drawing(c))

    def _footnote(self, ref, props) -> str:
        if not self.count_notes:
            return ""
        self.doc.footnote_no += 1
        n = self.doc.footnote_no
        if self.footnotes is not None:
            fid = _wa(ref, "id")
            for fn in self.footnotes.findall(W("footnote")):
                if _wa(fn, "id") == fid:
                    r = _Renderer(self.doc, "word/footnotes.xml", self.doc.rels("word/footnotes.xml"), None, False)
                    self.notes.append("".join(x for b in fn if isinstance(b.tag, str) for x in r.block(b) if x is not _PAGE))
        return f'<sup style="{_Run.css(self.doc, props, False)};vertical-align:super;font-size:smaller">{n}</sup>'

    def _drawing(self, d) -> str:
        ext = d.find(f".//{{{WP_NS}}}extent")
        w_pt = _num(ext.get("cx") if ext is not None else 0) / 12700
        h_pt = _num(ext.get("cy") if ext is not None else 0) / 12700
        size = f"width:{w_pt:.1f}pt;height:{h_pt:.1f}pt;" if w_pt and h_pt else ""
        blip = d.find(f".//{{{A_NS}}}blip")
        rid = blip.get(f"{{{R_NS}}}embed") if blip is not None else None
        if rid is None:
            imagedata = d.find(".//{urn:schemas-microsoft-com:vml}imagedata")
            rid = imagedata.get(f"{{{R_NS}}}id") if imagedata is not None else None
        if rid and rid in self.rels:
            target = self.rels[rid]
            mime = _IMG_TYPES.get(Path(target).suffix.lower())
            if mime and target in self.doc.names:
                data = base64.b64encode(self.doc.zip.read(target)).decode()
                return f'<img alt="" style="{size}" src="data:{mime};base64,{data}">'
        box = d.find(f".//{W('txbxContent')}")
        if box is not None:
            inner = "".join(x for b in box if isinstance(b.tag, str) for x in self.block(b) if x is not _PAGE)
            return f'<span class="txbx" style="{size.replace("height", "min-height")}">{inner}</span>'
        if size:
            return f'<span class="img-missing" style="{size}">image</span>'
        return ""

    def _para_css(self, pp: dict, rtl: bool) -> str:
        out = []
        jc = pp.get("jc", {}).get("val", "left")
        out.append("text-align:" + {"left": "start", "start": "start", "right": "end", "end": "end",
                                    "center": "center", "both": "justify", "distribute": "justify"}.get(jc, "start"))
        ind = pp.get("ind", {})
        start = _num(ind.get("start", ind.get("left", 0)))
        end = _num(ind.get("end", ind.get("right", 0)))
        first = _num(ind.get("firstLine", 0)) - _num(ind.get("hanging", 0))
        out.append(f"padding-inline-start:{_pt(start)};padding-inline-end:{_pt(end)};text-indent:{_pt(first)}")
        sp = pp.get("spacing", {})
        out.append(f"margin-top:{_pt(sp.get('before', 0))};margin-bottom:{_pt(sp.get('after', 0))}")
        line, rule = sp.get("line"), sp.get("lineRule", "auto")
        if line and rule == "auto":
            out.append(f"line-height:{_num(line) / 240 * 1.15:.3f}")
        elif line:
            out.append(f"line-height:{_pt(line)}")
        fill = pp.get("shd", {}).get("fill", "")
        if _HEX.match(fill):
            out.append(f"background:#{fill}")
        for side, attrs in pp.get("pBdr", {}).items():
            css = _border(attrs)
            if css and side in ("top", "bottom", "left", "right", "start", "end"):
                logical = {"left": "inline-start", "right": "inline-end", "start": "inline-start", "end": "inline-end"}.get(side, side)
                out.append(f"border-{logical}:{css}")
        return ";".join(out)

    def _layout_tabs(self, segments, pp, rtl, mark_rpr) -> str:
        parts = ["".join(s) for s in segments]
        if len(parts) == 1:
            return parts[0]
        stops = sorted((t for t in pp.get("tabs", []) if t.get("val") not in ("clear", "bar")),
                       key=lambda t: _num(t.get("pos")))
        out = [parts[0] or "​"]
        for k, text in enumerate(parts[1:]):
            stop = stops[k] if k < len(stops) else None
            if stop is None:
                out.append(f'<span class="tab"></span>{text}')
                continue
            pos = _pt(stop.get("pos"))
            kind = stop.get("val", "left")
            leader = " leader" if stop.get("leader") in ("dot", "hyphen", "underscore") else ""
            if kind in ("right", "end", "decimal", "num"):
                out.append(f'<span class="ts{leader}" style="inset-inline-end:calc(100% - {pos})">{text}</span>')
            elif kind == "center":
                out.append(f'<span class="ts c" style="inset-inline-start:{pos}">{text}</span>')
            else:
                out.append(f'<span class="ts" style="inset-inline-start:{pos}">{text}</span>')
        return "".join(out)

    # -- lists --
    def _level(self, num: dict):
        nid, ilvl = num.get("numId"), num.get("ilvl", "0") or "0"
        if not nid or nid == "0" or nid not in self.doc.numbering:
            return None
        return self.doc.numbering[nid]["levels"].get(ilvl)

    def _label(self, num: dict, lvl, mark_rpr: dict, rtl: bool) -> str:
        nid, ilvl = num.get("numId"), int(num.get("ilvl", "0") or 0)
        info = self.doc.numbering[nid]
        key = info["abstract"]
        counts = self.doc.counters.setdefault(key, {})
        start = int(_num(info["levels"].get(f"{ilvl}#start") or _wa(lvl.find(W("start")), "val", "1"), 1))
        counts[ilvl] = counts.get(ilvl, start - 1) + 1
        for deeper in [k for k in counts if k > ilvl]:
            del counts[deeper]
        fmt = _wa(lvl.find(W("numFmt")), "val", "decimal")
        text = _wa(lvl.find(W("lvlText")), "val", "")
        if fmt == "bullet":
            label = "•" if not text or ord(text[0]) >= 0xF000 else text
        else:
            def repl(m):
                k = int(m.group(1)) - 1
                lv = info["levels"].get(str(k))
                f = _wa(lv.find(W("numFmt")), "val", "decimal") if lv is not None else "decimal"
                return _format_number(counts.get(k, int(_num(_wa(lv.find(W("start")), "val", "1") if lv is not None else 1, 1))), f)
            label = re.sub(r"%(\d)", repl, text)
        rpr = _merge([mark_rpr, _props(lvl.find(W("rPr")))])
        rpr.pop("u", None)
        ind = _props(lvl.find(W("pPr"))).get("ind", {})
        hanging = _num(ind.get("hanging", 0))
        suff = _wa(lvl.find(W("suff")), "val", "tab")
        width = f"min-width:{_pt(hanging)};" if hanging and suff == "tab" else ""
        gap = "&nbsp;" if suff == "space" or not width else ""
        return f'<span class="num" style="{width}{_Run.css(self.doc, rpr, rtl)}">{html.escape(label)}{gap}</span>'

    # -- tables --
    def table(self, tbl):
        st = self.doc.styles
        tprops_direct = _props(tbl.find(W("tblPr")))
        tsid = tprops_direct.get("tblStyle", {}).get("val") or st.default.get("table")
        tp = _merge([*st.layers(tsid, "tblPr"), tprops_direct])
        rtl = "bidiVisual" in tp and _on(tp, "bidiVisual")
        grid = [_num(_wa(g, "w")) for g in tbl.findall(f"{W('tblGrid')}/{W('gridCol')}")]
        borders = tp.get("tblBorders", {})
        mar = tp.get("tblCellMar", {})
        style = ["border-collapse:collapse", "table-layout:fixed"]
        tw = tp.get("tblW", {})
        if tw.get("type") == "pct":
            style.append(f"width:{_num(tw.get('w')) / 50:g}%")
        elif grid:
            style.append(f"width:{_pt(sum(grid))}")
        if tp.get("jc", {}).get("val") == "center":
            style.append("margin-inline:auto")
        elif tp.get("tblInd"):
            style.append(f"margin-inline-start:{_pt(tp['tblInd'].get('w', 0))}")

        rows = [r for r in tbl.findall(W("tr"))]
        # Map cells to grid positions and work out vertical merges.
        layout = []
        for row in rows:
            col, cells = 0, []
            trpr = _props(row.find(W("trPr")))
            col += int(_num(trpr.get("gridBefore", {}).get("val"), 0))
            for tc in row.findall(W("tc")):
                tcp = _props(tc.find(W("tcPr")))
                span = int(_num(tcp.get("gridSpan", {}).get("val"), 1)) or 1
                vm = tcp.get("vMerge")
                cells.append({"tc": tc, "p": tcp, "col": col, "span": span,
                              "vm": None if vm is None else vm.get("val", "continue")})
                col += span
            layout.append((row, trpr, cells))
        for r_i, (_, _, cells) in enumerate(layout):
            for cell in cells:
                if cell["vm"] == "restart":
                    n = 1
                    for _, _, below in layout[r_i + 1:]:
                        if any(b["col"] == cell["col"] and b["vm"] == "continue" for b in below):
                            n += 1
                        else:
                            break
                    cell["rowspan"] = n

        out = [f'<table dir="{"rtl" if rtl else "ltr"}" style="{";".join(style)}">']
        if grid:
            out.append("<colgroup>" + "".join(f'<col style="width:{_pt(g)}">' for g in grid) + "</colgroup>")
        last = len(layout) - 1
        for r_i, (row, trpr, cells) in enumerate(layout):
            h = trpr.get("trHeight")
            rstyle = f' style="height:{_pt(h.get("val"))}"' if h and h.get("val") else ""
            out.append(f"<tr{rstyle}>")
            for cell in cells:
                if cell["vm"] == "continue":
                    continue
                tcp = cell["p"]
                css = []
                cb = tcp.get("tcBorders", {})
                first_col, last_col = cell["col"] == 0, cell["col"] + cell["span"] >= max(len(grid), 1)
                rowspan = cell.get("rowspan", 1)
                for side, outer, inner, is_edge in (
                        ("top", "top", "insideH", r_i == 0),
                        ("bottom", "bottom", "insideH", r_i + rowspan - 1 >= last),
                        ("inline-start", "start", "insideV", first_col),
                        ("inline-end", "end", "insideV", last_col)):
                    names = {"start": ("start", "left"), "end": ("end", "right")}.get(outer, (outer,))
                    spec = next((cb[n] for n in names if n in cb), None)
                    if spec is None:
                        spec = next((borders[n] for n in names if n in borders), None) if is_edge else borders.get(inner)
                    b = _border(spec) if spec else ""
                    if b:
                        css.append(f"border-{side}:{b}")
                cm = {**mar, **tcp.get("tcMar", {})}
                pad = []
                for side, names, default in (("top", ("top",), 0), ("bottom", ("bottom",), 0),
                                             ("inline-start", ("start", "left"), 108), ("inline-end", ("end", "right"), 108)):
                    spec = next((cm[n] for n in names if n in cm), None)
                    pad.append(f"padding-{side}:{_pt(spec.get('w', default) if spec else default)}")
                css.extend(pad)
                fill = tcp.get("shd", {}).get("fill", "")
                if _HEX.match(fill):
                    css.append(f"background:#{fill}")
                va = tcp.get("vAlign", {}).get("val")
                css.append("vertical-align:" + {"center": "middle", "bottom": "bottom"}.get(va, "top"))
                attrs = (f' colspan="{cell["span"]}"' if cell["span"] > 1 else "") + (f' rowspan="{rowspan}"' if rowspan > 1 else "")
                inner = "".join(x for b in cell["tc"] if isinstance(b.tag, str) and local(b) != "tcPr"
                                for x in self.block(b, tsid) if x is not _PAGE)
                out.append(f'<td{attrs} style="{";".join(css)}">{inner}</td>')
            out.append("</tr>")
        out.append("</table>")
        yield "".join(out)


def _border(attrs: dict | None) -> str:
    if not attrs:
        return ""
    val = attrs.get("val", "single")
    if val in ("nil", "none"):
        return "none"
    width = max(_num(attrs.get("sz"), 4) / 8, 0.5)
    style = {"double": "double", "dotted": "dotted", "dashed": "dashed", "dashSmallGap": "dashed",
             "dotDash": "dashed", "thick": "solid"}.get(val, "solid")
    if style == "double":
        width = max(width * 3, 2.25)
    color = attrs.get("color", "")
    color = f"#{color}" if _HEX.match(color) else "#000"
    return f"{width:g}pt {style} {color}"


def _format_number(n: int, fmt: str) -> str:
    if fmt in ("lowerLetter", "upperLetter"):
        letter = chr(ord("a") + (n - 1) % 26) * ((n - 1) // 26 + 1)
        return letter.upper() if fmt == "upperLetter" else letter
    if fmt in ("lowerRoman", "upperRoman"):
        out, x = "", n
        for v, s in ((1000, "m"), (900, "cm"), (500, "d"), (400, "cd"), (100, "c"), (90, "xc"),
                     (50, "l"), (40, "xl"), (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i")):
            while x >= v:
                out, x = out + s, x - v
        return out.upper() if fmt == "upperRoman" else out
    if fmt == "arabicAbjad":
        return _ABJAD[(n - 1) % len(_ABJAD)]
    if fmt == "arabicAlpha":
        return _ALPHA[(n - 1) % len(_ALPHA)]
    if fmt == "decimalZero":
        return f"{n:02d}"
    if fmt == "none":
        return ""
    return str(n)


_PAGE_TEMPLATE = """<!doctype html>
<html><head><meta charset="utf-8"><title>{title}</title>
<style>
html{{background:#E9EDF4}}
body{{margin:0;padding:24px 12px;display:flex;flex-direction:column;align-items:center;gap:20px}}
.page{{box-sizing:border-box;background:#fff;box-shadow:0 1px 3px rgba(12,35,60,.12),0 8px 24px -10px rgba(12,35,60,.25);
  display:flex;flex-direction:column;font-size:10pt;line-height:1.15;color:#000;{defaults};overflow-wrap:break-word}}
.page>header{{margin-bottom:var(--top)}}
.page>.body{{flex:1}}
.page>footer{{margin-top:var(--bottom)}}
.notes{{border-top:.75pt solid #000;margin-top:12pt;padding-top:4pt;width:40%;font-size:9pt}}
.notes .p{{width:250%}}
.p{{margin:0;white-space:pre-wrap;position:relative}}
.ts{{position:absolute;top:0;white-space:pre}}
.ts.c{{transform:translateX(-50%)}}
.rtl .ts.c{{transform:translateX(50%)}}
.tab{{display:inline-block;width:36pt}}
.num{{display:inline-block;text-indent:0}}
td>.p:first-child{{margin-top:0}}
td{{overflow-wrap:break-word}}
img{{max-width:100%;vertical-align:bottom}}
.txbx{{display:inline-block;vertical-align:top}}
.img-missing{{display:inline-grid;place-items:center;background:#F1F3F7;color:#8A95A8;font:9pt sans-serif;max-width:100%}}
</style></head><body>{pages}</body></html>"""
