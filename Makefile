PY := .venv/bin/python
EDITION ?= desktop

.PHONY: install run test test-home test-all deploy-home doctor backup migrate clean gui-qa

# A GUI run needs a COPY of a database (and its fernet key) handed in; never the live
# file. Screenshots go outside the tree when BANANA_GUI_SHOTS is set.
GUI_DB ?= $(BANANA_GUI_DB)
GUI_KEY ?= $(BANANA_GUI_KEY)

install:
	python3 -m venv --system-site-packages .venv
	.venv/bin/pip install -q -r requirements.txt
	mkdir -p data backups logs secret
	chmod 700 secret

run:
	BANANA_EDITION=$(EDITION) $(PY) -m uvicorn app.main:app --host 127.0.0.1 --port 8093 --proxy-headers

# One suite, two editions: every test runs in both unless it is marked for one.
test:
	BANANA_EDITION=$(EDITION) $(PY) -m pytest -q

test-home:
	BANANA_EDITION=home $(PY) -m pytest -q

test-all:
	BANANA_EDITION=desktop $(PY) -m pytest -q
	BANANA_EDITION=home $(PY) -m pytest -q

# Ship the unified tree to this machine's server: release dir -> migrations on a copy ->
# verified backup (db + key) -> live migrations -> restart -> smoke checks.
deploy-home:
	scripts/deploy_home.sh

# Every page, three widths, light and dark, both editions. Fails on a console error,
# a CSP refusal, a horizontal overflow or a money figure privacy mode left legible.
# Sharded and resumable: ~460 loads is more than one tool timeout, and a sweep that is
# killed proves nothing. `make gui-qa` runs both editions serially through the driver.
gui-qa:
	@test -n "$(GUI_DB)" || (echo "set BANANA_GUI_DB to a COPY of the database" && exit 1)
	BANANA_GUI_DB="$(GUI_DB)" BANANA_GUI_KEY="$(GUI_KEY)" scripts/gui_qa.sh

doctor:
	banana doctor

backup:
	banana backup

migrate:
	banana migrate

clean:
	rm -rf .pytest_cache app/__pycache__ app/*/__pycache__ tests/__pycache__
