"""Where the repository's runtime resources live, independent of the working directory.

Layout (installed or checked out): `<root>/serve.py`, `<root>/task-tools.ts`,
`<root>/node_modules/` and `<root>/src/ple/` (this package). In the competition
build `<root>` is `/opt/harness/src`. Every path here derives from this file's
location, never from the current directory.
"""

import pathlib

PACKAGE_DIR = pathlib.Path(__file__).resolve().parent  # <root>/src/ple
SRC_DIR = PACKAGE_DIR.parent  # <root>/src
REPO_ROOT = SRC_DIR.parent  # <root>
TASK_TOOLS = REPO_ROOT / "task-tools.ts"  # the Pi extension, loaded by path
PI_FALLBACK = REPO_ROOT / "node_modules" / ".bin" / "pi"  # `npm ci --prefix <root>`
