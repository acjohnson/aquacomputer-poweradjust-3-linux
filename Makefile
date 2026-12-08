SVC_NAME := poweradjust3.service
SVC_SRC  := poweradjust3.service
SVC_DST  := /etc/systemd/system/$(SVC_NAME)
PYTHON   := python3
PYTEST   := uv run --with pytest pytest
VENV     := .venv
VENV_PY  := $(VENV)/bin/python

.PHONY: help install uninstall test run status logs clean ui ui-tray ui-deps install-ui init-config

help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'

install: ## Install and start the systemd daemon
	sudo cp $(SVC_SRC) $(SVC_DST)
	sudo systemctl daemon-reload
	sudo systemctl enable --now $(SVC_NAME)
	@echo "  $(SVC_NAME) installed and started."

uninstall: ## Stop and remove the systemd daemon
	sudo systemctl disable --now $(SVC_NAME) || true
	sudo rm -f $(SVC_DST)
	sudo systemctl daemon-reload
	@echo "  $(SVC_NAME) removed."

test: ## Run the test suite
	$(PYTEST) test_poweradjust3.py -v

run: ## Run the daemon in the foreground (Ctrl+C to stop)
	$(PYTHON) poweradjust3.py --daemon --config config.json --poll-interval 5

status: ## Show daemon service status
	systemctl status $(SVC_NAME)

logs: ## Tail daemon logs
	journalctl -u $(SVC_NAME) -f

init-config: ## Auto-detect hardware and generate a starter config.json
	$(VENV_PY) poweradjust3.py --init-config

ui-deps: ## Create .venv and install all dependencies (idempotent)
	@test -x $(VENV_PY) || uv venv $(VENV)
	uv pip install --python $(VENV_PY) PySide6 pyqtgraph nvidia-ml-py

ui: ui-deps ## Launch the desktop UI (PySide6 + PyQtGraph)
	$(VENV_PY) poweradjust3-ui.py

ui-tray: ui-deps ## Launch the desktop UI minimized to system tray
	$(VENV_PY) poweradjust3-ui.py --tray

install-ui: ## Install desktop launcher entry (user-local)
	install -Dm644 poweradjust3.desktop $(HOME)/.local/share/applications/poweradjust3.desktop
	install -Dm644 icon.svg $(HOME)/.local/share/icons/hicolor/scalable/apps/poweradjust3.svg
	@echo "  Launcher entry installed. Look for 'Poweradjust 3' in your app menu."

clean: ## Remove Python cache
	rm -rf __pycache__ .pytest_cache
