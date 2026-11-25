.PHONY: api install

api:
	uvicorn app.main:app --host 0.0.0.0 --port $$(devhub-port API) --reload

install:
	pip install --break-system-packages -r requirements.txt
