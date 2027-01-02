"""Tasks that a person takes to an AI chat of their own: the prompt to copy, and the answer that comes back.

An answer from a chat is checked like any other. The person decides where the prompt goes.
"""

import json

from .changes import CODE_MESSAGE

# Attempts of a person's own chats and the person's own approvals are stored under these names.
CHAT = "manual/chat/"
PERSON = "manual/you/person"
MAX_PROMPT_BYTES = 40000
MAX_MODEL_CHARACTERS = 80


def chat_route(model):
    model = model.strip() if isinstance(model, str) else ""
    if not model or not model.isprintable() or len(model) > MAX_MODEL_CHARACTERS:
        raise ValueError("Enter the name of the AI model that answered")
    return CHAT + model


def prompt(objective, context, notes=""):
    text = f"{CODE_MESSAGE}\n\nPut the JSON object in one code block.\n\n=== The task ===\n{objective}\n\n"
    if notes:
        text += notes.rstrip() + "\n\n"
    return text + context.text(max(0, MAX_PROMPT_BYTES - len(text.encode())))


def answer_in(text):
    """Find the JSON object in what a chat wrote around it. The object itself is not repaired."""
    decoder, start = json.JSONDecoder(), text.find("{")
    for _ in range(200):
        if start < 0:
            break
        try:
            found, _ = decoder.raw_decode(text, start)
            if isinstance(found, dict) and "changes" in found:
                return json.dumps(found).encode()
        except (ValueError, RecursionError):
            pass
        start = text.find("{", start + 1)
    return text.encode(errors="replace")
