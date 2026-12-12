"""Allows `python -m newsdigest ...`; the process exit code is whatever `cli.main()` returns."""
import sys

from .cli import main

sys.exit(main())
