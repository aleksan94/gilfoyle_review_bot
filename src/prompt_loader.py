from pathlib import Path


PROMPTS_DIR = Path(__file__).resolve().parents[1] / "prompts"


def load_prompt(kind, path=None, *, strip=True):
    prompt_path = Path(path) if path else PROMPTS_DIR / f"{kind}.txt"
    prompt = prompt_path.read_text(encoding="utf-8")
    trimmed = prompt.strip()
    if not trimmed:
        raise ValueError(f"Пустой промпт {kind}: {prompt_path}")
    return trimmed if strip else prompt
