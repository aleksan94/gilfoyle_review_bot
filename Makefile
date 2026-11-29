.DEFAULT_GOAL := help

COMPOSE = docker compose --project-directory . --env-file .env

.PHONY: help init up stop restart ps logs config test

help:
	@printf '%s\n' \
		'make init     Создать .env и каталог для токенов' \
		'make up       Собрать образ и запустить бота в фоне' \
		'make stop     Остановить бота' \
		'make restart  Перезапустить контейнер бота' \
		'make ps       Показать состояние контейнеров' \
		'make logs     Следить за логами бота' \
		'make config   Проверить конфигурацию Compose' \
		'make test     Запустить тесты'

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
