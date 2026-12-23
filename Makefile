.PHONY: install install-dev run worker test evals clean docker-up docker-down

install:
	pip install -r requirements.txt

install-dev:
	pip install -r requirements-dev.txt

run:
	uvicorn app.main:app --reload --host 0.0.0.0 --port 8000

worker:
	python -m app.worker

test:
	python -m pytest -q

evals:
	python -m evals.run_evals

clean:
	rm -rf data/* .pytest_cache htmlcov .coverage

docker-up:
	docker compose up --build -d

docker-down:
	docker compose down
