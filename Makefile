.RECIPEPREFIX = >
PY ?= python

.PHONY: setup run test lint docker-run down help excel-data nlp

help:
> @echo Targets: setup run test lint docker-run down

# Install pinned packages and start the database (activate .venv first)
setup:
> $(PY) -m pip install -r requirements.txt
> docker compose up -d --wait db

# Load data, audit, views, queries, charts (needs data/raw/*.csv)
run:
> $(PY) -m src.pipeline

# Order-level Data sheet for the hand-built Excel workbook
excel-data:
> $(PY) -m src.excel.build_data_sheet

# Review text model and report (needs the pipeline to have run)
nlp:
> $(PY) -m src.nlp.review_nlp

test:
> $(PY) -m pytest -q

lint:
> $(PY) -m ruff check .

# Same pipeline, inside Docker
docker-run:
> docker compose --profile pipeline build app
> docker compose --profile pipeline run --rm app

down:
> docker compose --profile pipeline down