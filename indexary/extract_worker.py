"""Parser worker; invoked only by Indexary's bounded library subprocess."""
import json
import sys
from pathlib import Path

def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "--preview":
        from .preview_worker import main as preview_main
        return preview_main(sys.argv[2:])
    if len(sys.argv) > 1 and sys.argv[1] == "--geometry":
        from .geometry_worker import main as geometry_main
        return geometry_main(sys.argv[2:])
    if len(sys.argv) != 2:
        return 2
    # Unix caps; Windows process is separately time-bounded by its parent.
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (768 * 1024 * 1024, 768 * 1024 * 1024))
        resource.setrlimit(resource.RLIMIT_CPU, (40, 40))
        resource.setrlimit(resource.RLIMIT_FSIZE, (32 * 1024 * 1024, 32 * 1024 * 1024))
    except (ImportError, OSError, ValueError):
        pass
    from .extractors import extract_document
    result = extract_document(Path(sys.argv[1]))
    text = json.dumps(result, ensure_ascii=False, allow_nan=False)
    sys.stdout.buffer.write(text.encode("utf-8"))
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
