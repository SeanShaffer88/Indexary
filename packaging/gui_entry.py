from pathlib import Path
import argparse
import contextlib
import traceback
from indexary.gui import main
from indexary.library import default_workspace

parser = argparse.ArgumentParser(prog="Indexary")
parser.add_argument("--library", type=Path, default=default_workspace())
parser.add_argument("--self-test", nargs=2, metavar=("SCRATCH_DIRECTORY", "REPORT_FILE"), type=Path,
                    help="Run the development preview's synthetic GUI smoke test.")
test_mode = parser.add_mutually_exclusive_group()
test_mode.add_argument("--self-test-preview", action="store_true", help="With --self-test, run the original-PDF-page smoke test instead.")
test_mode.add_argument("--self-test-ocr", action="store_true", help="With --self-test, run the optional real OCR synthetic test instead.")
args = parser.parse_args()
if (args.self_test_preview or args.self_test_ocr) and not args.self_test:
    parser.error("--self-test-preview and --self-test-ocr require --self-test")
if args.self_test:
    scratch, report = args.self_test
    if args.self_test_preview:
        from indexary.gui_preview_smoke import run
    elif args.self_test_ocr:
        from indexary.gui_ocr_smoke import run
    else:
        from indexary.gui_smoke import run
    with report.open("x", encoding="utf-8") as output:
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            try:
                code = run(scratch)
            except BaseException:
                traceback.print_exc()
                code = 1
            output.write(f"EXACT PACKAGED GUI SMOKE EXIT {code}\n")
    raise SystemExit(code)
main(args.library)
