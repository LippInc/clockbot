import os
import sys

import uvicorn

from ..profile import ProfileError
from .app import create_app

if __name__ == "__main__":
    if os.environ.get("CLOCKBOT_PROFILE", "").strip() not in ("", "legacy"):
        # a setup file: the launcher builds its drivers and readings from the environment
        from .launch import main
        sys.exit(main(os.environ))
    try:
        app = create_app()
    except ProfileError as exc:
        for reason in exc.reasons:
            print(reason, file=sys.stderr)
        sys.exit(2)
    uvicorn.run(app, host="0.0.0.0", port=7000, access_log=False, proxy_headers=False)   # see launch.main
