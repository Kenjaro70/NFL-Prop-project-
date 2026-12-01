PY ?= python3
SEASONS ?= 2021 2022 2023 2024
# Odds file the pipeline reads. Defaults to the FAKE fixture; for real odds:
#   make odds SNAPSHOTS=path/to/snapshots.csv && make pipeline ODDS=data/odds/odds.csv
ODDS ?= tests/fixtures/FAKE_odds.csv
SNAPSHOTS ?=

.PHONY: data odds pipeline test

data:
	$(PY) scripts/get_data.py --seasons $(SEASONS)

odds:
	@test -n "$(SNAPSHOTS)" || (echo "usage: make odds SNAPSHOTS=path/to/snapshots.csv" && exit 2)
	$(PY) scripts/load_odds.py "$(SNAPSHOTS)" --out data/odds/odds.csv

pipeline:
	$(PY) -m src.pipeline --db data/nfl.duckdb --odds "$(ODDS)"

test:
	$(PY) -m pytest -q
