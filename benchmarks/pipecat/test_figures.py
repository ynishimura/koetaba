import re
import unittest

import figures


class PublishedFigures(unittest.TestCase):
    def test_committed_figures_match_the_recordings(self):
        for name, expected in figures.figures().items():
            with self.subTest(name):
                committed = (figures.ASSETS / name).read_text(encoding="utf-8")
                self.assertEqual(
                    committed, expected, "Run benchmarks/pipecat/figures.py"
                )

    def test_readmes_describe_the_results_figure(self):
        shown = re.findall(
            r"\d[\d,.]* (?:cores|MiB|ms)", figures.results("en").split("</title>")[0]
        )
        self.assertEqual(len(shown), 6)
        for page in ("README.md", "README.ja.md", "bindings/python/README.md"):
            alt = re.search(
                r"!\[([^]]*)\]\([^)]*assets/results(?:-ja)?\.svg\)",
                (figures.ROOT / page).read_text(encoding="utf-8"),
            )
            for value in shown:
                with self.subTest(page, value=value):
                    self.assertIn(value.split()[0], alt[1])


class PublicApiPage(unittest.TestCase):
    def test_reference_covers_the_type_stub(self):
        root = figures.ROOT
        stub = (root / "bindings/python/python/koetaba/__init__.pyi").read_text()
        page = (root / "docs/api.md").read_text(encoding="utf-8")
        exported = re.findall(r'^    "(\w+)",$', stub, re.MULTILINE)
        fields = re.findall(r"^    (\w+): ", stub, re.MULTILINE)
        methods = re.findall(r"^    (?:async )?def ([a-z]\w+)", stub, re.MULTILINE)
        parameters = re.findall(r"^        (\w+): .* = (\S+),$", stub, re.MULTILINE)
        self.assertEqual((len(exported), len(parameters)), (8, 8))
        for name in exported + fields + methods:
            with self.subTest(name):
                self.assertRegex(page, rf"\b{name}\b")
        for name, default in parameters:
            with self.subTest(name):
                self.assertIn(f"{name}={default}", page)


if __name__ == "__main__":
    unittest.main()
