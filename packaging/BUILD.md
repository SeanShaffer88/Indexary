# Windows private preview build receipt

Built 2026-12-27 on Windows 11 x64 26300 using installed CPython 3.15.3,
Tk, SQLite FTS5 and PyInstaller 6.22.3. Runtime Python package dependency
pypdf 6.21.4 wheel SHA256
33e4fb41ca352810eb4e9838aa0d82d6888a5f8bf682f43e99cce5faa666255c
matched the PyPI publisher digest. Only project-local dependency staging.

The worker, GUI and CLI use PyInstaller onedir. For packaging, put each
distribution in a fresh staging directory. Use paths to source and the
project-local pypdf target directory. All builds exclude optional PIL,
brotli, _brotli, cryptography, Crypto and numpy to avoid pulling unrelated
installed libraries. Build commands (replace SRC, DEPS and OUT paths;
set PyInstaller work/cache paths under OUT):

python -m PyInstaller --onedir --console --name IndexaryWorker --paths SRC --paths DEPS --copy-metadata pypdf --exclude-module PIL --exclude-module brotli --exclude-module _brotli --exclude-module cryptography --exclude-module Crypto --exclude-module numpy SRC/packaging/worker_entry.py

python -m PyInstaller --onedir --windowed --name Indexary --paths SRC --paths DEPS --copy-metadata pypdf --exclude-module PIL --exclude-module brotli --exclude-module _brotli --exclude-module cryptography --exclude-module Crypto --exclude-module numpy SRC/packaging/gui_entry.py

python -m PyInstaller --onedir --console --name IndexaryCLI --paths SRC --paths DEPS --copy-metadata pypdf --exclude-module PIL --exclude-module brotli --exclude-module _brotli --exclude-module cryptography --exclude-module Crypto --exclude-module numpy SRC/packaging/cli_entry.py

Compose the three generated onedir outputs, preserving _internal directories:
Indexary.exe and GUI _internal at root; worker/IndexaryWorker.exe and its
_internal; cli/IndexaryCLI.exe and its _internal; copy the exact worker to
cli/worker/ too. Include matching dependency notices. No global installation.

The GUI development self-test uses two explicit arguments:
Indexary.exe --self-test SCRATCH_DIRECTORY NEW_REPORT_FILE
It operates on synthetic temporary documents and quits. The smoke gate passes
when report text ends EXACT PACKAGED GUI SMOKE EXIT 0 and process exit is zero.
The packaged CLI can be tested against synthetic PDF, TXT, CSV as documented.

Recheck every dependency notice before public distribution; this is an unsigned
private development preview, not a stable installer.
