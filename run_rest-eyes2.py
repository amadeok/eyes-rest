import sys

try:
    from pyutmisc.core import memsave
except ImportError:  # standalone checkout without pyutmisc: run unchanged
    memsave = None
else:
    memsave.start_auto_trim()

from rest_eyes2 import main

if __name__ == "__main__":
    sys.exit(main())