SVC_NAME := poweradjust3.service
SVC_SRC  := poweradjust3.service
SVC_DST  := /etc/systemd/system/$(SVC_NAME)
PYTHON   := python3
PYTEST   := uv run --with pytest pytest

.PHONY: install uninstall test run status logs clean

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
	$(PYTHON) poweradjust3.py --daemon --gpu-id 0 --min-temp 30 --max-temp 80 --min-pct 47 --max-pct 100 --interval 5

status: ## Show daemon service status
	systemctl status $(SVC_NAME)

logs: ## Tail daemon logs
	journalctl -u $(SVC_NAME) -f

clean: ## Remove Python cache
	rm -rf __pycache__ .pytest_cache
