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
args = parser.parse_args()
if args.self_test:
    scratch, report = args.self_test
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
