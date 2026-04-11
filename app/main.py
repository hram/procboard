import os

import uvicorn
from fastapi import FastAPI

from app.api.routes import router, start_autostart_bots, stop_all_bots

PORT = int(os.getenv("PROCBOARD_PORT", "18777"))

app = FastAPI()
app.include_router(router)

@app.on_event("startup")
async def startup_event():
    start_autostart_bots()

@app.on_event("shutdown")
async def shutdown_event():
    stop_all_bots()

if __name__ == "__main__":
    uvicorn.run("app.main:app", host="0.0.0.0", port=PORT)
