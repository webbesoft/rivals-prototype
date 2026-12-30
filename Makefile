dev:
	ALLOWED_HOSTS=localhost uv run python manage.py runserver

pre-commit:
	uv run pre-commit run --all-files

black:
	uv run black .

lint:
	uv run ruff check .

mypy:
	uv run mypy accounts api core rivals rivalspy

ty:
	uv run ty check

.PHONY: coverage coverage-python coverage-js
coverage: coverage-python coverage-js

coverage-python:
	PYTHON_DOTENV_DISABLED=1 DEBUG=True PASSWORDLESS_AUTH_ENABLED=False FPL_PLAYER_MODEL=heuristic-v1 \
		SENTRY_DSN= EMAIL_BACKEND=django.core.mail.backends.locmem.EmailBackend BACKGROUND_TASK_RUN_ASYNC=False \
		uv run --locked python -m pytest -q --cov --cov-report=term-missing:skip-covered --cov-fail-under=93

coverage-js:
	node --test --experimental-test-coverage --test-coverage-include-all \
		--test-coverage-include='assets/js/*.js' --test-coverage-include='templates/pwa/service-worker.js' \
		--test-coverage-lines=100 --test-coverage-functions=100 --test-coverage-branches=99 \
		tests/js/*.test.cjs

# SDK 27 can produce a misaligned LINKEDIT string pool when Python loads the dylib.
ifneq ($(wildcard /Library/Developer/CommandLineTools/SDKs/MacOSX26.sdk),)
planner-native: export SDKROOT ?= /Library/Developer/CommandLineTools/SDKs/MacOSX26.sdk
endif
.PHONY: planner-native
planner-native:
	cargo build --release --locked --manifest-path native/Cargo.toml
	cp native/target/release/librivals_planner.$$(if [ "$$(uname)" = Darwin ]; then echo dylib; else echo so; fi) rivals/services/_planner.so.tmp
	mv rivals/services/_planner.so.tmp rivals/services/_planner.so
