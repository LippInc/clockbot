import os
import sys

from .launch import main

if __name__ == "__main__":
    # The ops API runs only from a setup file: CLOCKBOT_PROFILE unset or `legacy` is refused with one line, exit 2
    # (`app.NO_PROFILE`), and so is a broken file, one reason per line.
    sys.exit(main(os.environ))
