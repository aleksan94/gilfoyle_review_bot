import tomllib
from pathlib import Path


with (Path(__file__).resolve().parents[1] / "locales" / "ru.toml").open("rb") as stream:
    _CATALOG = tomllib.load(stream)


def messages(section):
    return _CATALOG[section]


def translate(key, /, **values):
    section, name = key.split(".", 1)
    return messages(section)[name].format(**values)
