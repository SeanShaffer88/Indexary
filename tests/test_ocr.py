"""Synthetic provider tests; native engine test is explicit opt-in."""
import hashlib
import os
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

from indexary import ocr


def chunk(kind, payload):
    return (struct.pack(">I", len(payload)) + kind + payload
            + struct.pack(">I", zlib.crc32(payload, zlib.crc32(kind))))


def png(width=16, height=16, metadata=b""):
    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    rows = (b"\0" + bytes([255]) * width) * height if width * height <= 10_000 else b""
    return (ocr.PNG_SIGNATURE + chunk(b"IHDR", header)
            + (chunk(b"tEXt", metadata) if metadata else b"")
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


class OcrTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).absolute()
        self.engine = self.root / "tesseract.exe"
        self.engine.write_bytes(b"trusted placeholder; never executed")
        self.models = self.root / "tessdata"
        self.models.mkdir()
        (self.models / "eng.traineddata").write_bytes(b"synthetic trained data placeholder")
        self.provider = ocr.TesseractOCR(self.engine, self.models)

    def test_explicit_paths_and_single_model(self):
        with self.assertRaises(ValueError):
            ocr.TesseractOCR(Path("tesseract"), self.models)
        with self.assertRaises(ValueError):
            ocr.TesseractOCR(self.engine, Path("tessdata"))
        for lang in ("../eng", "eng+osd", "osd", ""):
            with self.assertRaises(ValueError):
                ocr.TesseractOCR(self.engine, self.models, lang)

    def test_unavailable_does_not_spawn(self):
        missing = ocr.TesseractOCR(self.engine, self.models, "fra")
        with patch.object(ocr, "_run_bounded") as run:
            self.assertEqual(missing.recognize_png(png()).status, "unavailable")
            self.assertFalse(missing.capability().available)
            run.assert_not_called()

    def test_png_framing_and_limits(self):
        malformed = [
            b"not a png", png()[:-1], png() + b"trailing", png(4097, 1),
            png(4000, 4000), ocr.PNG_SIGNATURE + chunk(b"IEND", b""),
            png()[:-12] + chunk(b"acTL", b"12345678") + chunk(b"IEND", b""),
        ]
        broken = bytearray(png())
        broken[30] ^= 1
        malformed.append(bytes(broken))
        with patch.object(ocr, "_run_bounded") as run:
            for data in malformed:
                with self.subTest(size=len(data)):
                    self.assertEqual(self.provider.recognize_png(data).status, "invalid_image")
            run.assert_not_called()
        with patch.object(ocr, "MAX_PNG_BYTES", 8):
            self.assertEqual(self.provider.recognize_png(png()).status, "invalid_image")

    def test_ancillary_metadata_removed_before_child(self):
        original = png(metadata=b"private\x00metadata must not leave the caller")
        before = hashlib.sha256(original).hexdigest()
        with patch.object(ocr, "_run_bounded", return_value=("ok", b"  PAGE TEXT\n")) as run:
            result = self.provider.recognize_png(original, timeout=2)
        self.assertEqual(result, ocr.OCRResult("ok", "PAGE TEXT"))
        args = run.call_args.args[0]
        self.assertEqual(args[:3], [str(self.engine), "stdin", "stdout"])
        self.assertEqual(args[3:7], ["--tessdata-dir", str(self.models), "-l", "eng"])
        self.assertEqual(run.call_args.kwargs["timeout"], 2)
        self.assertEqual(run.call_args.kwargs["data"], png())
        self.assertEqual(hashlib.sha256(original).hexdigest(), before)

    def test_outcomes_and_provenance(self):
        cases = [("ok", b" \n", "no_text"), ("ok", b"\xff", "failed"),
                 ("timeout", b"ignored", "timeout"), ("failed", b"private", "failed"),
                 ("limit", b"private", "limit"), ("cancelled", b"", "cancelled")]
        for status, data, expected in cases:
            with self.subTest(status=status), patch.object(ocr, "_run_bounded", return_value=(status, data)):
                result = self.provider.recognize_png(png())
                self.assertEqual(result.status, expected)
                self.assertEqual(result.text, "")
                self.assertNotIn("private", result.warning)
        with patch.object(ocr, "_run_bounded", return_value=("ok", b"tesseract v5.4.0\n")):
            cap = self.provider.capability()
        self.assertTrue(cap.available)
        self.assertEqual(cap.executable_sha256, hashlib.sha256(self.engine.read_bytes()).hexdigest())
        self.assertEqual(cap.model_sha256, hashlib.sha256((self.models / "eng.traineddata").read_bytes()).hexdigest())
        with patch.object(ocr, "_run_bounded", return_value=("ok", b"unrelated engine")):
            self.assertFalse(self.provider.capability().available)

    def run_child(self, code, **kwargs):
        return ocr._run_bounded([sys.executable, "-c", code], data=b"page", **kwargs)

    def test_actual_child_timeout_cancel_output_caps(self):
        start = time.monotonic()
        self.assertEqual(self.run_child("import time; time.sleep(4)", timeout=.15), ("timeout", b""))
        self.assertLess(time.monotonic() - start, 3)
        start = time.monotonic()
        self.assertEqual(self.run_child("import time; time.sleep(4)", timeout=4,
                                        cancel=lambda: time.monotonic()-start > .12), ("cancelled", b""))
        self.assertEqual(self.run_child("import sys; sys.stdout.buffer.write(b'x'*100000)", timeout=3,
                                        output_limit=200), ("limit", b""))
        self.assertEqual(self.run_child("import sys; sys.stderr.buffer.write(b'x'*100000)", timeout=3,
                                        error_limit=200), ("limit", b""))
        self.assertEqual(self.run_child("import sys; sys.exit(4)", timeout=3), ("failed", b""))
        self.assertEqual(self.run_child("import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())",
                                        timeout=3), ("ok", b"page"))


@unittest.skipUnless(os.environ.get("INDEXARY_TEST_TESSERACT") and os.environ.get("INDEXARY_TEST_TESSDATA"),
                     "Explicit installed native engine and model directory required.")
class NativeOcrTests(unittest.TestCase):
    def test_windows_raster_text_and_blank(self):
        if os.name != "nt":
            self.skipTest("Windows System.Drawing fixture generator")
        provider = ocr.TesseractOCR(Path(os.environ["INDEXARY_TEST_TESSERACT"]),
                                   Path(os.environ["INDEXARY_TEST_TESSDATA"]))
        cap = provider.capability()
        self.assertTrue(cap.available, cap.warning)
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            # Offscreen, invented high contrast text raster, not desktop capture.
            script = """
Add-Type -AssemblyName System.Drawing
$bitmap = New-Object Drawing.Bitmap(1400, 820)
$graphics = [Drawing.Graphics]::FromImage($bitmap)
$font = New-Object Drawing.Font('Arial', 54, [Drawing.FontStyle]::Regular, [Drawing.GraphicsUnit]::Pixel)
try {
  $graphics.Clear([Drawing.Color]::White)
  $bitmap.Save($env:INDEXARY_TEST_BLANK, [Drawing.Imaging.ImageFormat]::Png)
  $graphics.TextRenderingHint = [Drawing.Text.TextRenderingHint]::AntiAliasGridFit
  $graphics.DrawString('INDEXARY SYNTHETIC PAGE', $font, [Drawing.Brushes]::Black, 80, 110)
  $graphics.DrawString('MINT NEEDLE 4827', $font, [Drawing.Brushes]::Black, 80, 245)
  $graphics.DrawString('OFFLINE TEXT RECOGNITION', $font, [Drawing.Brushes]::Black, 80, 380)
  $bitmap.Save($env:INDEXARY_TEST_PAGE, [Drawing.Imaging.ImageFormat]::Png)
} finally { $font.Dispose(); $graphics.Dispose(); $bitmap.Dispose() }
"""
            page, blank = folder / "scan.png", folder / "blank.png"
            env = dict(os.environ, INDEXARY_TEST_PAGE=str(page), INDEXARY_TEST_BLANK=str(blank))
            ps = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
            subprocess.run([str(ps), "-NoProfile", "-NonInteractive", "-Command", script],
                           env=env, check=True, timeout=20, capture_output=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            before = hashlib.sha256(page.read_bytes()).hexdigest()
            result = provider.recognize_png(page.read_bytes(), timeout=10)
            self.assertEqual(result.status, "ok", result.warning)
            self.assertEqual([line for line in result.text.splitlines() if line.strip()], ["INDEXARY SYNTHETIC PAGE",
                                                       "MINT NEEDLE 4827",
                                                       "OFFLINE TEXT RECOGNITION"])
            self.assertEqual(hashlib.sha256(page.read_bytes()).hexdigest(), before)
            self.assertEqual(provider.recognize_png(blank.read_bytes(), timeout=10).status, "no_text")
            self.assertEqual(provider.recognize_png(page.read_bytes(), cancel=lambda: True).status, "cancelled")


if __name__ == "__main__":
    unittest.main()
