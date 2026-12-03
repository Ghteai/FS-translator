import unittest

from fs_translator.clean import clean_part
from fs_translator.ooxml import ensure_child, w
from lxml import etree

from fs_translator.rtl import apply_rtl_part, apply_rtl_run, apply_rtl_styles
from fs_translator.segment import extract_passages
from fs_translator.textrules import is_translatable
from fs_translator.validate import order_problems
from fs_translator.writeback import TagError, apply_translation, parse_tagged

from helpers import W_NS, body, child_names, texts


class SchemaOrderTest(unittest.TestCase):
    def test_rpr_insertion_respects_order_and_extensions(self):
        root = body('<w:p><w:r><w:rPr><w:rFonts w:ascii="X"/><w:sz w:val="20"/>'
                    '<w14:ligatures w14:val="all"/></w:rPr><w:t>a</w:t></w:r></w:p>')
        rpr = root.find(".//" + w("rPr"))
        ensure_child(rpr, "rtl")
        ensure_child(rpr, "b")
        ensure_child(rpr, "lang")
        self.assertEqual(child_names(rpr), ["rFonts", "b", "sz", "rtl", "lang", "ligatures"])

    def test_ppr_bidi_goes_before_spacing_and_jc(self):
        root = body('<w:p><w:pPr><w:pStyle w:val="A"/><w:spacing w:after="0"/><w:jc w:val="left"/>'
                    '<w:rPr><w:b/></w:rPr></w:pPr></w:p>')
        ppr = root.find(".//" + w("pPr"))
        ensure_child(ppr, "bidi")
        self.assertEqual(child_names(ppr), ["pStyle", "bidi", "spacing", "jc", "rPr"])

    def test_existing_child_is_reused(self):
        root = body('<w:p><w:pPr><w:bidi/></w:pPr></w:p>')
        ppr = root.find(".//" + w("pPr"))
        ensure_child(ppr, "bidi")
        self.assertEqual(child_names(ppr), ["bidi"])

    def test_validator_reports_wrong_order(self):
        root = body('<w:p><w:pPr><w:jc w:val="left"/><w:bidi/></w:pPr></w:p>')
        self.assertEqual(len(order_problems(root)), 1)


class CleanTest(unittest.TestCase):
    def test_proof_errors_and_rsids_removed_and_runs_merged(self):
        root = body('<w:p w:rsidR="001"><w:r w:rsidRPr="1"><w:t xml:space="preserve">Statement of </w:t></w:r>'
                    '<w:proofErr w:type="spellStart"/><w:r w:rsidRPr="2"><w:t>financial</w:t></w:r>'
                    '<w:proofErr w:type="spellEnd"/><w:r><w:rPr><w:lang w:val="en-US"/></w:rPr>'
                    '<w:t xml:space="preserve"> position</w:t></w:r></w:p>')
        stats = clean_part(root)
        self.assertEqual(texts(root), ["Statement of financial position"])
        self.assertEqual(stats["removed_markers"], 2)
        self.assertNotIn(w("rsidR"), root.find(".//" + w("p")).attrib)

    def test_different_formatting_not_merged(self):
        root = body('<w:p><w:r><w:t>Profit for the </w:t></w:r><w:r><w:rPr><w:b/></w:rPr><w:t>year</w:t></w:r></w:p>')
        clean_part(root)
        self.assertEqual(len(texts(root)), 2)

    def test_runs_with_tabs_not_merged(self):
        root = body('<w:p><w:r><w:t>A</w:t><w:tab/></w:r><w:r><w:t>B</w:t></w:r></w:p>')
        clean_part(root)
        self.assertEqual(len(texts(root)), 2)


class SegmentTest(unittest.TestCase):
    def _sources(self, xml):
        return [p.source for p in extract_passages(body(xml), "doc")]

    def test_split_at_tab_and_break(self):
        xml = ('<w:p><w:r><w:t>Chairman</w:t></w:r><w:r><w:tab/></w:r><w:r><w:t>Director</w:t>'
               '<w:br/><w:t>Second line</w:t></w:r></w:p>')
        self.assertEqual(self._sources(xml), ["Chairman", "Director", "Second line"])

    def test_inline_bold_tagged(self):
        xml = ('<w:p><w:r><w:t xml:space="preserve">Profit for the </w:t></w:r>'
               '<w:r><w:rPr><w:b/></w:rPr><w:t>year</w:t></w:r></w:p>')
        self.assertEqual(self._sources(xml), ["Profit for the <b1>year</b1>"])

    def test_deleted_text_instructions_and_simple_fields_skipped(self):
        xml = ('<w:p><w:r><w:t xml:space="preserve">Total </w:t></w:r>'
               '<w:del><w:r><w:delText>old </w:delText></w:r></w:del>'
               '<w:r><w:t>equity</w:t></w:r>'
               '<w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText>PAGE</w:instrText></w:r>'
               '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
               '<w:fldSimple w:instr="NUMPAGES"><w:r><w:t>9</w:t></w:r></w:fldSimple></w:p>')
        self.assertEqual(self._sources(xml), ["Total equity"])

    def test_hyperlink_text_kept_in_sentence(self):
        xml = ('<w:p><w:r><w:t xml:space="preserve">See </w:t></w:r><w:hyperlink><w:r><w:rPr>'
               '<w:rStyle w:val="Hyperlink"/></w:rPr><w:t>note 5</w:t></w:r></w:hyperlink></w:p>')
        self.assertEqual(self._sources(xml), ["See <a1>note 5</a1>"])

    def test_number_only_cells_not_translatable(self):
        for text in ["1,234,567", "(12,500)", "-", "AED'000", "2025 AED'000", "US$ 000", "—"]:
            self.assertFalse(is_translatable(text), text)
        for text in ["Notes", "Total assets", "AED 5 million", "IFRS 9"]:
            self.assertTrue(is_translatable(text), text)


class WritebackTest(unittest.TestCase):
    XML = ('<w:p><w:r><w:t xml:space="preserve">Profit for the </w:t></w:r>'
           '<w:r><w:rPr><w:b/></w:rPr><w:t>year</w:t></w:r>'
           '<w:r><w:t xml:space="preserve"> ended</w:t></w:r></w:p>')

    def _passage(self, xml=None):
        root = body(xml or self.XML)
        return root, extract_passages(root, "doc")[0]

    def test_parse_tagged(self):
        self.assertEqual(parse_tagged("a <b1>b</b1> c", ["b1"]), [(None, "a "), ("b1", "b"), (None, " c")])
        with self.assertRaises(TagError):
            parse_tagged("a <b1>b c", ["b1"])
        with self.assertRaises(TagError):
            parse_tagged("a b c", ["b1"])

    def test_same_order_fills_runs_in_place(self):
        root, p = self._passage()
        issues = apply_translation(p, "ربح <b1>السنة</b1> المنتهية")
        self.assertEqual(issues, [])
        self.assertEqual(texts(root), ["ربح ", "السنة", " المنتهية"])

    def test_text_without_source_slot_gets_new_base_run(self):
        root, p = self._passage('<w:p><w:r><w:rPr><w:b/></w:rPr><w:t>Year</w:t></w:r>'
                                '<w:r><w:t xml:space="preserve"> ended</w:t></w:r></w:p>')
        self.assertEqual(p.source, "<b1>Year</b1> ended")
        apply_translation(p, "عن <b1>السنة</b1> المنتهية")
        runs = root.findall(".//" + w("r"))
        self.assertEqual(texts(root), ["عن ", "السنة", " المنتهية"])
        self.assertIsNone(runs[0].find(w("rPr")))           # new run uses base (non-bold) formatting

    def test_reordered_tags_rebuild_and_flag(self):
        xml = ('<w:p><w:r><w:rPr><w:b/></w:rPr><w:t>A</w:t></w:r><w:r><w:t xml:space="preserve"> and </w:t></w:r>'
               '<w:r><w:rPr><w:i/></w:rPr><w:t>B</w:t></w:r></w:p>')
        root, p = self._passage(xml)
        self.assertEqual(p.source, "<b1>A</b1> and <i1>B</i1>")
        issues = apply_translation(p, "<i1>ب</i1> و <b1>أ</b1>")
        self.assertEqual(len(issues), 1)
        self.assertEqual("".join(texts(root)), "ب و أ")

    def test_broken_tags_fall_back_to_plain_text(self):
        root, p = self._passage()
        issues = apply_translation(p, "ربح <b1>السنة المنتهية")
        self.assertEqual(len(issues), 1)
        self.assertEqual("".join(texts(root)), "ربح السنة المنتهية")


class ForcedArabicFontTest(unittest.TestCase):
    """Default: every Arabic run and style uses one font (Times New Roman)."""

    def test_default_font_is_times_new_roman(self):
        import fs_translator.config as config
        self.assertEqual(config.CS_FONT, "Times New Roman")

    def test_arabic_gets_the_forced_font_but_keeps_its_size(self):
        root = body('<w:p><w:r><w:rPr><w:rFonts w:ascii="Calibri" w:cstheme="minorBidi"/><w:b/>'
                    '<w:sz w:val="22"/></w:rPr><w:t>ربح</w:t></w:r>'
                    '<w:r><w:rPr><w:sz w:val="18"/></w:rPr><w:t>نص</w:t></w:r></w:p>')
        apply_rtl_part(root, {"minor": "Calibri"})
        for r in root.findall(".//" + w("r")):
            fonts = r.find(f"{w('rPr')}/{w('rFonts')}")
            self.assertEqual(fonts.get(w("cs")), "Times New Roman")
            self.assertIsNone(fonts.get(w("cstheme")))
        sizes = [r.find(f"{w('rPr')}/{w('szCs')}").get(w("val")) for r in root.findall(".//" + w("r"))]
        self.assertEqual(sizes, ["22", "18"])
        self.assertEqual(order_problems(root), [])

    def test_styles_and_defaults_get_the_forced_font(self):
        styles = etree.fromstring(
            f'<w:styles xmlns:w="{W_NS}"><w:docDefaults><w:rPrDefault><w:rPr>'
            '<w:rFonts w:asciiTheme="minorHAnsi" w:cstheme="minorBidi"/></w:rPr></w:rPrDefault></w:docDefaults>'
            '<w:style w:type="paragraph" w:styleId="H"><w:rPr><w:rFonts w:ascii="Arial"/></w:rPr></w:style></w:styles>')
        apply_rtl_styles(styles, {"minor": "Calibri"})
        self.assertEqual({f.get(w("cs")) for f in styles.iter(w("rFonts"))}, {"Times New Roman"})


class RtlTest(unittest.TestCase):
    """FS_CS_FONT=source: the Arabic font follows the source's own font at each level."""

    def setUp(self):
        from unittest import mock
        patcher = mock.patch("fs_translator.rtl.CS_FONT", "")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_run_gets_complex_script_formatting(self):
        root = body('<w:p><w:r><w:rPr><w:rFonts w:ascii="Calibri" w:cstheme="minorBidi"/><w:b/><w:sz w:val="22"/>'
                    '</w:rPr><w:t>ربح</w:t></w:r></w:p>')
        apply_rtl_run(root.find(".//" + w("r")))
        rpr = root.find(".//" + w("rPr"))
        self.assertEqual(child_names(rpr), ["rFonts", "b", "bCs", "sz", "szCs", "rtl", "lang"])
        fonts = rpr.find(w("rFonts"))
        self.assertEqual(fonts.get(w("cs")), "Calibri")        # Arabic keeps the source font
        self.assertIsNone(fonts.get(w("cstheme")))
        self.assertEqual(rpr.find(w("szCs")).get(w("val")), "22")

    def test_theme_font_resolved_and_inherited_font_kept(self):
        root = body('<w:p><w:r><w:rPr><w:rFonts w:asciiTheme="majorHAnsi" w:hAnsiTheme="majorHAnsi" '
                    'w:cstheme="majorBidi"/></w:rPr><w:t>ربح</w:t></w:r>'
                    '<w:r><w:rPr><w:rFonts w:cs="Times New Roman"/><w:sz w:val="18"/><w:szCs w:val="24"/>'
                    '</w:rPr><w:t>نص</w:t></w:r></w:p>')
        r1, r2 = root.findall(".//" + w("r"))
        theme = {"major": "Cambria", "minor": "Calibri"}
        apply_rtl_run(r1, theme)
        apply_rtl_run(r2, theme)
        f1 = r1.find(f"{w('rPr')}/{w('rFonts')}")
        self.assertEqual(f1.get(w("cs")), "Cambria")
        self.assertIsNone(f1.get(w("cstheme")))
        # no Latin font on the run: drop its own cs font so it inherits the style's (mirrored) one
        rpr2 = r2.find(w("rPr"))
        self.assertIsNone(rpr2.find(w("rFonts")))
        self.assertEqual(rpr2.find(w("szCs")).get(w("val")), "18")

    def test_theme_font_wins_over_stale_fixed_name(self):
        # Word shows the theme font (Times New Roman), not the leftover ascii="Arial".
        root = body('<w:p><w:r><w:rPr><w:rFonts w:ascii="Arial" w:hAnsi="Arial" w:asciiTheme="minorHAnsi" '
                    'w:hAnsiTheme="minorHAnsi" w:cs="Arial"/></w:rPr><w:t>ربح</w:t></w:r></w:p>')
        apply_rtl_run(root.find(".//" + w("r")), {"minor": "Times New Roman"})
        self.assertEqual(root.find(".//" + w("rFonts")).get(w("cs")), "Times New Roman")

    def test_unknown_theme_falls_back_to_fixed_name(self):
        root = body('<w:p><w:r><w:rPr><w:rFonts w:ascii="Georgia" w:asciiTheme="minorHAnsi"/></w:rPr>'
                    '<w:t>ربح</w:t></w:r></w:p>')
        apply_rtl_run(root.find(".//" + w("r")), {})                  # theme part missing
        self.assertEqual(root.find(".//" + w("rFonts")).get(w("cs")), "Georgia")

    def test_paragraph_mark_gets_complex_script_size(self):
        # An empty line or empty cell in a right-to-left paragraph is sized by szCs.
        root = body('<w:p><w:pPr><w:rPr><w:sz w:val="22"/></w:rPr></w:pPr></w:p>')
        apply_rtl_part(root)
        mark = root.find(f".//{w('pPr')}/{w('rPr')}")
        self.assertEqual(mark.find(w("szCs")).get(w("val")), "22")

    def test_preview_direct_font_beats_style_theme_font(self):
        from fs_translator.preview import _merge
        style = {"rFonts": {"asciiTheme": "minorHAnsi", "hAnsiTheme": "minorHAnsi"}}
        direct = {"rFonts": {"ascii": "Arial", "hAnsi": "Arial"}}
        self.assertEqual(_merge([style, direct])["rFonts"], {"ascii": "Arial", "hAnsi": "Arial"})

    def test_styles_mirror_their_own_fonts(self):
        styles = etree.fromstring(
            f'<w:styles xmlns:w="{W_NS}"><w:docDefaults><w:rPrDefault><w:rPr>'
            '<w:rFonts w:asciiTheme="minorHAnsi" w:hAnsiTheme="minorHAnsi" w:cstheme="minorBidi"/>'
            '<w:sz w:val="22"/></w:rPr></w:rPrDefault></w:docDefaults>'
            '<w:style w:type="paragraph" w:styleId="H"><w:rPr><w:rFonts w:ascii="Georgia" w:hAnsi="Georgia"/>'
            '<w:b/><w:sz w:val="28"/></w:rPr></w:style></w:styles>')
        apply_rtl_styles(styles, {"major": "Cambria", "minor": "Calibri"})
        fonts = styles.findall(".//" + w("rFonts"))
        self.assertEqual([f.get(w("cs")) for f in fonts], ["Calibri", "Georgia"])
        h = styles.find(f"{w('style')}/{w('rPr')}")
        self.assertEqual(child_names(h), ["rFonts", "b", "bCs", "sz", "szCs"])
        self.assertEqual(order_problems(styles), [])

    def test_number_cells_stay_ltr_and_table_mirrors(self):
        root = body('<w:tbl><w:tblPr><w:tblW w:w="0" w:type="auto"/></w:tblPr><w:tr>'
                    '<w:tc><w:p><w:r><w:t>النقد</w:t></w:r></w:p></w:tc>'
                    '<w:tc><w:p><w:pPr><w:jc w:val="right"/></w:pPr><w:r><w:t>1,234</w:t></w:r></w:p></w:tc>'
                    '<w:tc><w:p><w:pPr><w:jc w:val="right"/></w:pPr><w:r><w:t>إيضاح</w:t></w:r></w:p></w:tc>'
                    '</w:tr></w:tbl><w:p><w:r><w:t>نص</w:t></w:r></w:p>')
        apply_rtl_part(root)
        tblpr = root.find(".//" + w("tblPr"))
        self.assertEqual(child_names(tblpr), ["bidiVisual", "tblW"])
        paras = root.findall(".//" + w("p"))
        has_bidi = [p.find(f"{w('pPr')}/{w('bidi')}") is not None for p in paras]
        self.assertEqual(has_bidi, [True, False, True, True])
        # right-aligned Arabic cell heading stays physically right (jc flips in bidi)
        self.assertEqual(paras[2].find(f"{w('pPr')}/{w('jc')}").get(w("val")), "left")
        self.assertEqual(order_problems(root), [])


class PreviewTest(unittest.TestCase):
    def _docx(self, body_xml: str, styles: str = "") -> str:
        import os, tempfile, zipfile
        fd, path = tempfile.mkstemp(suffix=".docx")
        os.close(fd)
        self.addCleanup(os.remove, path)
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("word/document.xml", f'<w:document xmlns:w="{W_NS}"><w:body>{body_xml}</w:body></w:document>')
            if styles:
                z.writestr("word/styles.xml", f'<w:styles xmlns:w="{W_NS}">{styles}</w:styles>')
        return path

    def test_arabic_runs_use_complex_script_font_and_size(self):
        from fs_translator.preview import render_docx_html
        path = self._docx(
            '<w:p><w:pPr><w:bidi/><w:jc w:val="left"/></w:pPr><w:r><w:rPr><w:rFonts w:ascii="Georgia" w:cs="Tahoma"/>'
            '<w:sz w:val="20"/><w:szCs w:val="28"/><w:bCs/><w:rtl/></w:rPr><w:t>ربح &lt;b&gt;</w:t></w:r></w:p>',
            '<w:docDefaults><w:rPrDefault><w:rPr><w:sz w:val="18"/></w:rPr></w:rPrDefault></w:docDefaults>')
        out = render_docx_html(path)
        self.assertIn('dir="rtl"', out)
        self.assertIn("font-family:'Tahoma';font-size:14pt;font-weight:bold", out)
        self.assertIn("ربح &lt;b&gt;", out)                    # text is escaped

    def test_table_merges_and_lists(self):
        from fs_translator.preview import render_docx_html
        tc = lambda extra, text: f'<w:tc><w:tcPr>{extra}</w:tcPr><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:tc>'
        path = self._docx(
            '<w:tbl><w:tblPr><w:bidiVisual/></w:tblPr><w:tblGrid><w:gridCol w:w="2000"/><w:gridCol w:w="2000"/></w:tblGrid>'
            f'<w:tr>{tc("<w:vMerge w:val=\"restart\"/>", "A")}{tc("", "B")}</w:tr>'
            f'<w:tr>{tc("<w:vMerge/>", "")}{tc("", "C")}</w:tr>'
            f'<w:tr>{tc("<w:gridSpan w:val=\"2\"/>", "D")}</w:tr></w:tbl>')
        out = render_docx_html(path)
        self.assertIn('<table dir="rtl"', out)
        self.assertIn('rowspan="2"', out)
        self.assertIn('colspan="2"', out)
        self.assertEqual(out.count("<td"), 4)


if __name__ == "__main__":
    unittest.main()
