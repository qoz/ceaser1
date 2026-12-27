"""Runs the crypto app on this computer and lets it add puzzles from the screen.

Start it with "Crypto Puzzles.cmd". It serves the app at http://127.0.0.1:8737/ and uses the
Screen Capture and Windows OCR apps. Only the Python standard library is needed.
"""
import base64
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parent
PORT = 8737
CAPTURE = [r"C:\SHARE\screen-capture\publish\puzzle-loader\ScreenCapture.exe", "--capture-region"]
OCR = [r"C:\SHARE\PYTHON\OCR-with-WinAPI\.venv\Scripts\python.exe",
       r"C:\SHARE\PYTHON\OCR-with-WinAPI\ocr_app.py"]

APP_NAME = "crypto-puzzles"
FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/puzzles.json": ("puzzles.json", "application/json; charset=utf-8"),
}
KINDS = ("quip", "quote")
CAPTURE_CANCELED = 2     # exit code of ScreenCapture.exe
CAPTURE_TIMEOUT = 300    # seconds the user has to select an area
OCR_TIMEOUT = 60
MAX_DELAY = 10
MAX_REQUEST = 100_000

CLUE = re.compile(
    r"#?\s*(?:\btoday\S*\s+)?(?:\bcrypto\w*\s+)?\bclue\s*[:;.]?\s*([A-Z])\s*(?:equals|=)\s*([A-Z])\b\.?",
    re.IGNORECASE)
PLAIN_PUNCTUATION = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-", "…": "..."})


class PuzzleError(Exception):
    """Something the user should be told about."""


class PuzzleExists(PuzzleError):
    """Saving would replace something."""


def split_clue(text: str) -> tuple[str, dict]:
    """Separate the puzzle from its "Y equals G" line."""
    match = CLUE.search(text)
    if not match:
        return text.strip(), {"cipher": "", "plain": ""}
    rest = text[:match.start()].rstrip() + "\n" + text[match.end():].lstrip()
    return rest.strip(), {"cipher": match[1].upper(), "plain": match[2].upper()}


def one_line(text: str) -> str:
    """Text as stored in puzzles.json: one line, capitals, plain quotes and dashes."""
    return " ".join(text.translate(PLAIN_PUNCTUATION).split()).upper()


def write_file(path: Path, data: bytes) -> None:
    """Write beside the real file first so a crash cannot leave it half-written."""
    temp = path.with_name(path.name + ".tmp")
    temp.write_bytes(data)
    os.replace(temp, path)


class PuzzleStore:
    """puzzles.json and the puzzles folder."""

    def __init__(self, root: Path):
        self.json_path = root / "puzzles.json"
        self.folder = root / "puzzles"

    def _load(self) -> dict:
        try:
            data = json.loads(self.json_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise PuzzleError(f"puzzles.json cannot be read, so nothing was saved: {exc}") from exc
        if not isinstance(data, dict) or not isinstance(data.get("puzzles"), list):
            raise PuzzleError('puzzles.json has no "puzzles" list, so nothing was saved.')
        return data

    def save(self, image: bytes, form: dict) -> dict:
        """Add a puzzle: its image, its text and its puzzles.json entry. Returns the entry."""
        day, kind = str(form.get("date", "")), form.get("kind")
        try:
            valid = date.fromisoformat(day).isoformat() == day
        except ValueError:
            valid = False
        if not valid:
            raise PuzzleError("Choose a date.")
        if kind not in KINDS:
            raise PuzzleError("Choose quip or quote.")

        text = "\n".join(line.strip() for line in str(form.get("text", "")).strip().splitlines())
        cipher = one_line(text)
        if not re.search("[A-Z]", cipher):
            raise PuzzleError("Enter the puzzle text.")
        hint = {key: str(form.get(name, "")).strip().upper()
                for key, name in (("cipher", "hintCipher"), ("plain", "hintPlain"))}
        if any(hint.values()) and not all(re.fullmatch("[A-Z]", letter) for letter in hint.values()):
            raise PuzzleError("The hint needs one letter in each box, or leave both empty.")
        solution = one_line(str(form.get("solution", "")))

        title = f"{day} {kind}"
        image_path, text_path = self.folder / f"{title}.png", self.folder / f"{title}.txt"
        data = self._load()
        puzzles = data["puzzles"]
        old = next((p for p in puzzles if p.get("title") == title), None)
        if not form.get("replace"):
            existing = [path.name for path in (image_path, text_path) if path.exists()]
            if old:
                existing.append("the puzzle in puzzles.json")
            if existing:
                raise PuzzleExists(f'"{title}" already has: {", ".join(existing)}.')

        if old and not solution and old.get("cipher") == cipher:
            solution = old.get("solution", "")
        numbers = [int(m[1]) for p in puzzles if (m := re.fullmatch(r"p(\d+)", str(p.get("id", ""))))]
        entry = {
            "id": old["id"] if old and old.get("id") else f"p{max(numbers, default=0) + 1}",
            "title": title,
            "cipher": cipher,
            "solution": solution,
            "hint": hint,
            "publishDate": day,
        }
        if old:
            puzzles[puzzles.index(old)] = entry
        else:
            puzzles.append(entry)

        clue = f"\nToday's Cryptoquip Clue: {hint['cipher']} equals {hint['plain']}" if hint["cipher"] else ""
        try:
            self.folder.mkdir(exist_ok=True)
            write_file(image_path, image)
            write_file(text_path, (text + clue + "\n").encode("utf-8"))
            # Last, so the app never lists a puzzle whose files are missing.
            json_text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
            write_file(self.json_path, json_text.replace("\n", "\r\n").encode("utf-8"))
        except OSError as exc:
            raise PuzzleError(f"Could not save: {exc}") from exc
        return entry


def run_tool(command: list[str], name: str, timeout: float) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=timeout,
                              stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
    except subprocess.TimeoutExpired as exc:
        raise PuzzleError(f"{name} took too long and was stopped.") from exc
    except OSError as exc:
        raise PuzzleError(f"{name} could not be started ({command[0]}): {exc}") from exc


def capture_and_read(capture: list[str], ocr: list[str]) -> tuple[bytes, str, str] | None:
    """Let the user select an area. Returns (image, text, OCR problem), or None if canceled."""
    with tempfile.TemporaryDirectory(prefix="crypto-puzzle-") as folder:
        image_path, text_path = Path(folder, "capture.png"), Path(folder, "capture.txt")
        result = run_tool([*capture, str(image_path)], "Screen Capture", CAPTURE_TIMEOUT)
        if result.returncode == CAPTURE_CANCELED:
            return None
        if result.returncode or not image_path.exists():
            raise PuzzleError(f"Screen Capture failed. {result.stderr.strip()}".strip())
        image = image_path.read_bytes()
        # The image is good even if OCR is not: the user can type the text.
        try:
            result = run_tool([*ocr, str(image_path), "--no-save-adjusted", "-o", str(text_path)],
                              "Windows OCR", OCR_TIMEOUT)
            if result.returncode or not text_path.exists():
                raise PuzzleError(f"Windows OCR failed. {result.stderr.strip()[-300:]}".strip())
            return image, text_path.read_text(encoding="utf-8"), ""
        except PuzzleError as exc:
            return image, "", str(exc)


class PuzzleServer(ThreadingHTTPServer):
    # On Windows, address reuse would let two copies share the port.
    allow_reuse_address = False
    daemon_threads = True

    def __init__(self, root: Path = ROOT, port: int = PORT, capture=None, ocr=None):
        super().__init__(("127.0.0.1", port), Handler)
        self.root = root
        self.store = PuzzleStore(root)
        self.capture, self.ocr = capture or CAPTURE, ocr or OCR
        self.capturing = threading.Lock()
        self.saving = threading.Lock()
        self.draft: tuple[str, bytes] | None = None  # the last capture, until it is saved

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"


class Handler(BaseHTTPRequestHandler):
    server: PuzzleServer

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, data: dict) -> None:
        self._send(status, json.dumps(data).encode(), "application/json; charset=utf-8")

    def _is_local(self) -> bool:
        """Refuse other websites, which could otherwise reach this server through the browser."""
        port = self.server.server_address[1]
        hosts = (f"127.0.0.1:{port}", f"localhost:{port}")
        origin = self.headers.get("Origin")
        return self.headers.get("Host") in hosts and (origin is None or origin in [f"http://{h}" for h in hosts])

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if not self._is_local():
            self._send_json(403, {"error": "Not allowed."})
        elif path == "/api/status":
            self._send_json(200, {"app": APP_NAME})
        elif path in FILES:
            name, content_type = FILES[path]
            try:
                self._send(200, (self.server.root / name).read_bytes(), content_type)
            except OSError:
                self._send_json(404, {"error": f"{name} is missing."})
        else:
            self._send_json(404, {"error": "Not found."})

    def do_POST(self) -> None:
        action = {"/api/capture": self._capture, "/api/save": self._save}.get(self.path)
        # A JSON content type cannot be sent by another site's form.
        if not self._is_local() or self.headers.get_content_type() != "application/json":
            self._send_json(403, {"error": "Not allowed."})
            return
        if action is None:
            self._send_json(404, {"error": "Not found."})
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 <= length <= MAX_REQUEST:
                raise ValueError
            form = json.loads(self.rfile.read(length))
            if not isinstance(form, dict):
                raise ValueError
        except ValueError:
            self._send_json(400, {"error": "Bad request."})
            return
        try:
            self._send_json(200, action(form))
        except PuzzleExists as exc:
            self._send_json(409, {"error": str(exc), "exists": True})
        except PuzzleError as exc:
            self._send_json(400, {"error": str(exc)})

    def _capture(self, form: dict) -> dict:
        delay = form.get("delay", 0)
        if type(delay) is not int or not 0 <= delay <= MAX_DELAY:
            raise PuzzleError("Choose a delay.")
        if not self.server.capturing.acquire(blocking=False):
            raise PuzzleError("A capture is already in progress.")
        try:
            time.sleep(delay)
            captured = capture_and_read(self.server.capture, self.server.ocr)
            if captured is None:
                return {"canceled": True}
            image, raw_text, problem = captured
            token = secrets.token_hex(8)
            self.server.draft = token, image
        finally:
            self.server.capturing.release()
        text, hint = split_clue(raw_text)
        return {
            "draft": token,
            "image": "data:image/png;base64," + base64.b64encode(image).decode(),
            "text": text,
            "hint": hint,
            "problem": problem,
        }

    def _save(self, form: dict) -> dict:
        with self.server.saving:
            draft = self.server.draft
            if draft is None or form.get("draft") != draft[0]:
                raise PuzzleError("This capture is no longer available. Capture the puzzle again.")
            entry = self.server.store.save(draft[1], form)
            self.server.draft = None
            return {"puzzle": entry}

    def log_message(self, format: str, *args) -> None:
        pass


def is_running() -> bool:
    try:
        with urlopen(f"http://127.0.0.1:{PORT}/api/status", timeout=3) as response:
            return json.load(response).get("app") == APP_NAME
    except (URLError, OSError, ValueError):
        return False


def main() -> int:
    try:
        server = PuzzleServer()
    except OSError as exc:
        if is_running():
            webbrowser.open(f"http://127.0.0.1:{PORT}/")
            return 0
        print(f"Cannot start on port {PORT}: {exc}")
        return 1
    print(f"Crypto Puzzles is running at {server.url}/\nClose this window to stop it.")
    if "--no-browser" not in sys.argv:
        webbrowser.open(server.url + "/")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
