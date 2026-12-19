"""Vercel Python entry point: re-export the WSGI app from web.py.

web.py, audit.py and fixture.csv live in the project root, one level
above this file, so put that directory on the path first.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from web import application  # noqa: E402

app = application
