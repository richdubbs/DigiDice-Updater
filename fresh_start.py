"""PyInstaller runtime hook: runs in the packaged .exe before anything else.

App 1.6.0 and older start their replacement in a way that makes it run out of
the old copy's unpacked files. Start again, unpacking our own. Those files are
Python 3.12's, so while such copies are about, the .exe must be built with
Python 3.12 and PyInstaller 6.21 (see build_instructions.md).
"""
import os
import subprocess
import sys

# The spec bundles this file as data too: a folder without it isn't ours.
if not os.path.exists(os.path.join(sys._MEIPASS, "fresh_start.py")):
    subprocess.Popen([sys.executable], close_fds=True,
                     env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"})
    os._exit(0)
