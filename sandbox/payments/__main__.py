"""Run the payments service on 0.0.0.0:9000."""

import uvicorn

from sandbox.payments.app import create_app


def main() -> None:
    uvicorn.run(create_app(), host="0.0.0.0", port=9000, access_log=False)


if __name__ == "__main__":
    main()
