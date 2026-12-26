"""Verify the checked-in icon font using the build dependencies (fonttools, brotli)."""

import hashlib
import unittest

from fontTools.ttLib import TTFont

from scripts.subset_admin_fonts import EXTRA_ICONS, OUT_DIR, UNFOLD_FONTS, icon_map, used_icons


class AdminIconTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = "material-symbols/Material-Symbols-Outlined.woff2"
        cls.font_path = OUT_DIR / path
        with TTFont(UNFOLD_FONTS / path) as source, TTFont(cls.font_path) as subset:
            cls.available = set(icon_map(source))
            cls.included = set(icon_map(subset))
        cls.used = used_icons(cls.available)

    def test_pseudo_element_icons_are_discovered(self):
        # Django creates the date and time links in JS. Their icons only
        # appear in CSS, including Tailwind utilities with escaped underscores.
        required = {"calendar_today", "schedule", "update", "warning", "close_small"}
        self.assertEqual(required - self.used, set())

    def test_all_referenced_ligatures_are_shipped(self):
        expected = self.used | (EXTRA_ICONS & self.available)
        self.assertEqual(expected - self.included, set())

    def test_stylesheet_version_matches_shipped_font(self):
        version = hashlib.sha256(self.font_path.read_bytes()).hexdigest()[:12]
        css = self.font_path.with_name("styles.css").read_text(encoding="utf-8")
        self.assertIn(f"{self.font_path.name}?v={version}", css)
