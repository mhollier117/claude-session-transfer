"""Entry point of the engine: ``python -I <plugin>\\scripts\\st.py <command> ...``.

``-I`` (isolated mode) keeps the current folder and the script's own folder off ``sys.path``, so
the package folder is added here, first, before anything is imported from it.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from session_transfer import cli  # noqa: E402

if __name__ == "__main__":
    sys.exit(cli.main())
