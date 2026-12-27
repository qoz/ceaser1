"""Run: python -m unittest discover tests    Uses stand-ins for the capture and OCR apps."""
import json
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from puzzle_server import PuzzleServer, one_line, split_clue  # noqa: E402

PNG = b"\x89PNG stand-in"
OCR_TEXT = "UKL SQLN,\nR’J VKI.\nToday's Cryptoquip Clue: Y equals G\n"


class TextTests(unittest.TestCase):
    def test_clue_is_separated(self):
        for clue in ("Today's Cryptoquip Clue: Y equals G", "Today’s Cryptoquip clue: Y equals G",
                     "#CLUE: Y=G", "Today's Cryptoquip Clue:\nY equals G"):
            self.assertEqual(split_clue("AB CD.\n" + clue + "\n"), ("AB CD.", {"cipher": "Y", "plain": "G"}))

    def test_text_without_clue_is_kept(self):
        self.assertEqual(split_clue("AB\n— CD EF\n"), ("AB\n— CD EF", {"cipher": "", "plain": ""}))

    def test_one_line(self):
        self.assertEqual(one_line("“ab’c”\n — D"), "\"AB'C\" - D")


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        shutil.copy(ROOT / "puzzles.json", self.root)
        self.before = json.loads((self.root / "puzzles.json").read_text())["puzzles"]
        self.next_id = "p" + str(max(int(p["id"][1:]) for p in self.before) + 1)
        capture = self.script("capture", f"open(sys.argv[1], 'wb').write({PNG!r})")
        ocr = self.script("ocr", f"open(sys.argv[-1], 'w', encoding='utf-8').write({OCR_TEXT!r})")
        self.server = PuzzleServer(self.root, 0, capture, ocr)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def script(self, name, code):
        path = self.root / f"{name}.py"
        path.write_text("import sys\n" + code, encoding="utf-8")
        return [sys.executable, "-I", str(path)]

    def post(self, action, data, **headers):
        request = Request(f"{self.server.url}/api/{action}", json.dumps(data).encode(),
                          {"Content-Type": "application/json", **headers})
        try:
            with urlopen(request, timeout=20) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            with error:
                return error.code, json.load(error)

    def form(self, **changes):
        captured = self.post("capture", {"delay": 0})[1]
        return {"draft": captured["draft"], "date": "2030-01-02", "kind": "quip", "text": captured["text"],
                "hintCipher": captured["hint"]["cipher"], "hintPlain": captured["hint"]["plain"],
                "solution": "", **changes}

    def puzzles(self):
        return json.loads((self.root / "puzzles.json").read_text())["puzzles"]

    def test_capture_and_save(self):
        status, result = self.post("save", self.form())
        self.assertEqual(status, 200)
        self.assertEqual(result["puzzle"], {
            "id": self.next_id, "title": "2030-01-02 quip", "cipher": "UKL SQLN, R'J VKI.", "solution": "",
            "hint": {"cipher": "Y", "plain": "G"}, "publishDate": "2030-01-02"})
        self.assertEqual(self.puzzles(), self.before + [result["puzzle"]])
        self.assertEqual((self.root / "puzzles/2030-01-02 quip.png").read_bytes(), PNG)
        self.assertEqual((self.root / "puzzles/2030-01-02 quip.txt").read_text(encoding="utf-8"), OCR_TEXT)

    def test_replacing_needs_confirmation(self):
        self.post("save", self.form(solution="old"))
        form = self.form()
        status, result = self.post("save", form)
        self.assertEqual((status, result["exists"]), (409, True))
        status, result = self.post("save", {**form, "replace": True})
        self.assertEqual((status, result["puzzle"]["id"]), (200, self.next_id))
        self.assertEqual(result["puzzle"]["solution"], "OLD")
        self.assertEqual(len(self.puzzles()), len(self.before) + 1)

    def test_bad_forms_change_nothing(self):
        for changes in ({"date": "2030-02-30"}, {"date": "../x"}, {"kind": "../x"}, {"text": " .\n"},
                        {"hintPlain": ""}, {"draft": "old"}):
            self.assertEqual(self.post("save", self.form(**changes))[0], 400, changes)
        self.assertEqual(self.puzzles(), self.before)
        self.assertFalse((self.root / "puzzles").exists())

    def test_broken_json_is_left_alone(self):
        (self.root / "puzzles.json").write_text("{broken")
        status, result = self.post("save", self.form())
        self.assertEqual(status, 400)
        self.assertIn("nothing was saved", result["error"])
        self.assertEqual((self.root / "puzzles.json").read_text(), "{broken")
        self.assertFalse((self.root / "puzzles").exists())

    def test_cancel_and_failures(self):
        self.server.capture = self.script("cancel", "sys.exit(2)")
        self.assertEqual(self.post("capture", {}), (200, {"canceled": True}))
        self.server.capture = self.script("fail", "sys.exit('no screen')")
        status, result = self.post("capture", {})
        self.assertEqual(status, 400)
        self.assertIn("no screen", result["error"])

    def test_ocr_failure_keeps_the_image(self):
        self.server.ocr = [str(self.root / "missing.exe")]
        status, result = self.post("capture", {})
        self.assertEqual((status, result["text"]), (200, ""))
        self.assertIn("Windows OCR", result["problem"])
        self.assertTrue(result["draft"])

    def test_other_websites_are_refused(self):
        self.assertEqual(self.post("capture", {}, Origin="https://example.com")[0], 403)
        self.assertEqual(self.post("capture", {}, Host="example.com")[0], 403)
        self.assertEqual(self.post("capture", {}, **{"Content-Type": "text/plain"})[0], 403)

    def test_only_app_files_are_served(self):
        with urlopen(self.server.url + "/puzzles.json") as response:
            self.assertEqual(json.load(response)["puzzles"], self.before)
        for path in ("/puzzle_server.py", "/.git/config", "/../puzzles.json"):
            with self.assertRaises(HTTPError) as caught:
                urlopen(self.server.url + path)
            self.assertEqual(caught.exception.code, 404)
            caught.exception.close()


if __name__ == "__main__":
    unittest.main()
