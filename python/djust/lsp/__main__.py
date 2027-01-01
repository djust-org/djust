"""Entry point for ``python -m djust.lsp`` (#4532)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import List, Optional

from .server import run_stdio, run_tcp


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="djust lsp",
        description="Start the djust Language Server (LSP 3.17)",
    )
    parser.add_argument(
        "--stdio",
        action="store_true",
        default=True,
        help="Communicate over stdio (default)",
    )
    parser.add_argument(
        "--tcp",
        metavar="HOST:PORT",
        help="Listen on TCP HOST:PORT instead of stdio (e.g. 127.0.0.1:2087)",
    )
    parser.add_argument(
        "--workspace",
        metavar="DIR",
        help="Initial workspace root directory to index",
    )
    args = parser.parse_args(argv)
    workspace = Path(args.workspace).resolve() if args.workspace else None
    if args.tcp:
        host, _, port_str = args.tcp.rpartition(":")
        host = host or "127.0.0.1"
        port = int(port_str)
        return run_tcp(host=host, port=port, workspace_root=workspace)
    return run_stdio(workspace_root=workspace)


if __name__ == "__main__":
    sys.exit(main())
