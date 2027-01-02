"""Use extended Windows paths for imports from this test environment only."""

import os
import sys

if os.name == "nt":
    # The DLL loader can append .2.Config to an extension's filename.
    # Keep the package directory in its original search position.
    package_dir = os.path.dirname(__file__)
    prefix = "\\\\?\\"
    if os.path.isabs(package_dir) and not package_dir.startswith(prefix):
        if package_dir.startswith("\\\\"):
            extended = prefix + "UNC\\" + package_dir[2:]
        else:
            extended = prefix + package_dir
        sys.path[sys.path.index(package_dir)] = extended
