#!/usr/bin/env python3
import os
from pathlib import Path
import sys
if len(sys.argv) != 1:
    sys.exit("Use the approved Terminal configuration")
os.execv(Path(__file__).resolve().parents[1] / "arm_fx30_studio.sh", ["arm_fx30_studio.sh"])
