"""Root test config.

Without pytest-asyncio, pytest skips every async test and still exits 0, so a run on the wrong
interpreter reads green while most driver tests never ran (seen 2026-11-28: 26 passed, 76 skipped,
exit 0). Importing the plugin here makes such a run stop at collection with an error instead.
"""

import pytest_asyncio  # noqa: F401  (the import is the check)
