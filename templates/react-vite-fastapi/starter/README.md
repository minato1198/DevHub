# React + Vite + FastAPI

DevHub starter workspace.

## Run

```bash
make api   # FastAPI on http://0.0.0.0:8000
make web   # Vite on http://0.0.0.0:5173
```

Run them in two terminals (or ask OpenCode to start them). Vite proxies
`/api` to the FastAPI process.

## Layout

- `frontend/` — React + Vite
- `backend/` — FastAPI
