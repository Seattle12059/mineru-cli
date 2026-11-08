import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from mineru_cli import cli  # noqa: E402


class KeyParsingTest(unittest.TestCase):
    def test_raw_key(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "key.env"
            p.write_text("sk-abc123\n", encoding="utf-8")
            self.assertEqual(cli.parse_key_file(p), "sk-abc123")

    def test_env_style(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "key.env"
            p.write_text("MINERU_API_TOKEN=sk-xyz789\n", encoding="utf-8")
            self.assertEqual(cli.parse_key_file(p), "sk-xyz789")

    def test_quoted_and_bearer(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "key.env"
            p.write_text('TOKEN="Bearer sk-q"\n', encoding="utf-8")
            self.assertEqual(cli.parse_key_file(p), "sk-q")

    def test_comments_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "key.env"
            p.write_text("# comment\n\nMINERU_API_TOKEN=sk-c\n", encoding="utf-8")
            self.assertEqual(cli.parse_key_file(p), "sk-c")

    def test_whitespace_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "key.env"
            p.write_text("sk abc\n", encoding="utf-8")
            with self.assertRaises(cli.MineruError):
                cli.parse_key_file(p)


class ZipSavingTest(unittest.TestCase):
    def test_full_md_and_images(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            zip_path = td / "r.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("full.md", "# Title\n\n![](images/a.jpg)\n")
                zf.writestr("images/a.jpg", b"\xff\xd8fakejpg")
                zf.writestr("layout.json", "{}")

            out = td / "out"
            (out / "images").mkdir(parents=True)
            cli.save_result(zip_path, out / "paper.md", out / "images")

            self.assertEqual((out / "paper.md").read_text(encoding="utf-8"),
                             "# Title\n\n![](images/a.jpg)\n")
            self.assertEqual((out / "images" / "a.jpg").read_bytes(), b"\xff\xd8fakejpg")
            self.assertFalse((out / "result.zip").exists())


class CollectPdfsTest(unittest.TestCase):
    def test_top_level_only(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "a.pdf").write_bytes(b"x")
            (root / "b.PDF").write_bytes(b"x")
            (root / "c.txt").write_text("x")
            (root / ".hidden.pdf").write_bytes(b"x")
            (root / "sub").mkdir()
            (root / "sub" / "d.pdf").write_bytes(b"x")

            files = [p.name for p in cli.collect_pdfs(root, root / "out")]
            self.assertEqual(files, ["a.pdf", "b.PDF"])


if __name__ == "__main__":
    unittest.main()
