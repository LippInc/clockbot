"""Entrypoint for the public demo break gate."""
import uvicorn

from .app import create_app

if __name__ == "__main__":
    uvicorn.run(create_app(), host="0.0.0.0", port=8091, access_log=False)
