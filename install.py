#!/usr/bin/env python3
"""
Install this extension: the md-toc skill.

The configuration below states what gets installed; the engine lives in the
vendored extension-installer submodule. See ARCHITECTURE.md there.
"""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent / "vendor" / "extension-installer"))
import installer

CONFIG = {
    "name": "md-toc",
    "entries": [
        {"kind": "skill", "source": "."},
    ],
}

raise SystemExit(installer.main(extension_root=Path(__file__).resolve().parent, config=CONFIG))
