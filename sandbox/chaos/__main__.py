"""Run the chaos service: uvicorn on 0.0.0.0:8090, access log off."""
import uvicorn

from .app import create_app

app = create_app()

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8090, access_log=False)
