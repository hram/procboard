import uvicorn
from fastapi import FastAPI

from app.api.routes import router

PORT = 8080

app = FastAPI()
app.include_router(router)

if __name__ == "__main__":
    uvicorn.run("app.main:app", host="0.0.0.0", port=PORT)
