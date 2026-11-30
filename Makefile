.DEFAULT_GOAL := help

COMPOSE = docker compose --project-directory . --env-file .env

.PHONY: help init up stop restart ps logs config test

help:
	@cat locales/ru-cli-help.txt

init:
	mkdir -p -m 700 .local/secrets
	@if [ ! -e .env ] && [ ! -L .env ]; then \
		umask 077 && set -C && cat .env.example > .env; \
	fi

up:
	$(COMPOSE) up -d --build

stop:
	$(COMPOSE) stop bot

restart:
	$(COMPOSE) restart bot

ps:
	$(COMPOSE) ps

logs:
	$(COMPOSE) logs -f bot

config:
	$(COMPOSE) config --quiet

test:
	PYTHONPATH=src python3 -m unittest discover -s tests
