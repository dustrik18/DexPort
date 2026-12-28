import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX_HTML = os.path.join(ROOT, "templates", "index.html")
DESKTOP_APP = os.path.join(ROOT, "desktop_app.py")


class TestRC10R2CloseHitbox(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as f:
            cls.html = f.read()
        with open(DESKTOP_APP, "r", encoding="utf-8") as f:
            cls.py = f.read()

    def test_header_right_no_top_gap(self):
        m = re.search(
            r"body\.su-frameless-desktop\s+\.header-right\s*\{([^}]*)\}",
            self.html,
            re.S,
        )
        self.assertIsNotNone(m, "Missing body.su-frameless-desktop .header-right rule")
        block = m.group(1)
        self.assertIn("height: 44px", block)
        self.assertIn("align-items: flex-start", block)
        self.assertIn("padding-top: 0", block)
        self.assertIn("padding-right: 0", block)
        self.assertNotIn("height: 46px", block)

    def test_win_controls_flush_top_right(self):
        m = re.search(r"\.win-controls\s*\{([^}]*)\}", self.html, re.S)
        self.assertIsNotNone(m, "Missing .win-controls rule")
        block = m.group(1)
        self.assertIn("height: 44px", block)
        self.assertIn("align-items: stretch", block)
        self.assertIn("margin: 0", block)
        self.assertIn("padding: 0", block)

        mb = re.search(r"\.win-ctrl-btn\s*\{([^}]*)\}", self.html, re.S)
        self.assertIsNotNone(mb, "Missing .win-ctrl-btn rule")
        self.assertIn("height: 44px", mb.group(1))
        self.assertIn("width: 36px", mb.group(1))
        self.assertIn("margin: 0", mb.group(1))

        mc = re.search(r"\.win-ctrl-btn\.win-ctrl-close\s*\{([^}]*)\}", self.html, re.S)
        self.assertIsNotNone(mc, "Missing .win-ctrl-btn.win-ctrl-close rule")
        self.assertIn("width: 40px", mc.group(1))

    def test_resize_overlays_clear_top_right_strip(self):
        self.assertIn(".su-resize-n { top: 0; left: 6px; right: 112px;", self.html)
        self.assertIn(".su-resize-e { right: 0; top: 44px;", self.html)
        self.assertIn(".su-resize-ne { display: none !important; }", self.html)

    def test_onboarding_controls_delegated_and_pinned(self):
        self.assertIn(
            ".dxp-ob-win-controls { display:none; position:fixed; top:0; right:0;",
            self.html,
        )
        self.assertIn(
            "#ob-btn-win-minimize, #ob-btn-win-maximize, #ob-btn-win-close",
            self.html,
        )

    def test_desktop_nchittest_excludes_top_right_strip(self):
        self.assertIn("ctrl_w = int(round(112 * dpi / 96.0))", self.py)
        self.assertIn("ctrl_h = int(round(44 * dpi / 96.0))", self.py)
        self.assertIn(
            "if rect.right - ctrl_w <= x < rect.right and rect.top <= y < rect.top + ctrl_h:",
            self.py,
        )
        self.assertIn("if user32.IsZoomed(hwnd):\n                return None", self.py)


if __name__ == "__main__":
    unittest.main()
