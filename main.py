"""Dev convenience: `python main.py` from the repo (same as `python -m factoriotui`)."""

import sys

from factoriotui.__main__ import main

if __name__ == "__main__":
    sys.exit(main())
