from fastapi import FastAPI

app = FastAPI(title="DevHub FastAPI")


@app.get("/api/health")
def health() -> dict:
    return {"status": "ok", "service": "fastapi"}


@app.get("/api/hello")
def hello(name: str = "world") -> dict:
    return {"message": f"Hello, {name}!"}
