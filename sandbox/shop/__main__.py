"""Start the shop service with uvicorn."""

import uvicorn

from sandbox.shop.app import create_app


def main() -> None:
    uvicorn.run(create_app(), host="0.0.0.0", port=8000, workers=1, access_log=False)


if __name__ == "__main__":
    main()
