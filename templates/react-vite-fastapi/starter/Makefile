.PHONY: api web dev install

api:
	cd backend && uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload

web:
	cd frontend && npm run dev -- --host 0.0.0.0 --port 5173

install:
	cd frontend && npm install
	cd backend && pip install --break-system-packages -r requirements.txt

dev:
	@echo "Run 'make api' and 'make web' in two terminals, or ask OpenCode to do it."
