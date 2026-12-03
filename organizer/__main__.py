import argparse
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

from .catalog import Catalog
from .library import report_bytes, scan_library, scan_summary
from .scanner import install_models
from .server import serve


def main():
    parser = argparse.ArgumentParser(description="Group and review a local photo collection.")
    parser.add_argument("--db", type=Path, default=Path("private/catalog.sqlite3"),
                        help="catalog file (default: private/catalog.sqlite3)")
    parser.add_argument("--models", type=Path, default=Path("private/models"),
                        help="local directory for the two OpenCV models")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("setup", help="download and verify the face models")
    scanner = commands.add_parser("scan", help="scan a photo folder recursively")
    scanner.add_argument("folder", type=Path)
    web = commands.add_parser("serve", help="open the local review screen (default)")
    web.add_argument("--port", default=8765, type=int)
    web.add_argument("--no-browser", action="store_true")
    export = commands.add_parser("export", help="write people.csv and appearances.csv")
    export.add_argument("--out", default=Path("private/exports"), type=Path)
    args = parser.parse_args()
    try:
        if args.command == "setup":
            install_models(args.models)
            print(f"Models ready in {args.models.resolve()}")
        elif args.command == "scan":
            result = scan_library(args.db, args.models, args.folder, print)
            print(scan_summary(result))
            if result.errors:
                return 1
        elif args.command == "export":
            args.out.mkdir(parents=True, exist_ok=True)
            with closing(Catalog(args.db)) as catalog, catalog.snapshot():
                for kind in ("people", "appearances"):
                    path = args.out / f"{kind}.csv"
                    with tempfile.NamedTemporaryFile(dir=args.out, delete=False) as tmp:
                        temp_path = Path(tmp.name)
                    try:
                        temp_path.write_bytes(report_bytes(catalog, kind))
                        temp_path.replace(path)
                    finally:
                        temp_path.unlink(missing_ok=True)
                    print(path.resolve())
        else:
            serve(args.db, args.models, getattr(args, "port", 8765),
                  not getattr(args, "no_browser", False))
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
        print(f"Organizer: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
