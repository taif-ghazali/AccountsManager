"""Server-owned credentials. Environment overrides the local secrets file."""
import os
import tomllib
from pathlib import Path


def _settings():
    path = Path(__file__).parent / '.streamlit' / 'secrets.toml'
    return tomllib.loads(path.read_text(encoding='utf-8-sig')) if path.exists() else {}


def groq_config():
    settings = _settings()
    key = os.environ.get('GROQ_API_KEY', settings.get('GROQ_API_KEY', ''))
    model = os.environ.get('GROQ_MODEL', settings.get('GROQ_MODEL', 'openai/gpt-oss-120b'))
    return str(key).strip(), str(model).strip()


def ai_config():
    settings = _settings()
    provider = str(os.environ.get('AI_PROVIDER', settings.get('AI_PROVIDER', 'groq'))).strip().lower()
    if provider == 'groq':
        key, model = groq_config()
    elif provider == 'openrouter':
        key = os.environ.get('OPENROUTER_API_KEY', settings.get('OPENROUTER_API_KEY', ''))
        model = os.environ.get('OPENROUTER_MODEL', settings.get('OPENROUTER_MODEL', 'nvidia/nemotron-3-ultra-550b-a55b'))
        key, model = str(key).strip(), str(model).strip()
    else:
        raise ValueError('AI_PROVIDER must be groq or openrouter.')
    return provider, key, model


def completion_url(provider):
    if provider == 'groq':
        return 'https://api.groq.com/openai/v1/chat/completions'
    if provider == 'openrouter':
        return 'https://openrouter.ai/api/v1/chat/completions'
    raise ValueError('Unsupported AI provider.')
