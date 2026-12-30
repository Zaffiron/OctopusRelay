"""Choose what a model gets to see of a repository, within a size limit.

Files go out whole or not at all, best match first. Files that look like they hold secrets never
go out. Recognising secrets is a matter of patterns: it lowers the risk and proves nothing.
"""

import re

from .providers import CREDENTIAL_KEYS

MAX_FILE_BYTES = 65536
MAX_READ_BYTES = 8 * 1024 * 1024
MAX_FEEDBACK_CHARACTERS = 3000
MAX_PREVIOUS_CHARACTERS = 6000
MIN_FEEDBACK_BYTES = 300
REJECTED = "A previous answer to this task was rejected.\n"
CUT_OFF = "[start cut off]\n"

SECRET_NAME = re.compile(
    r"(?:^|/)(?:\.env(?!\.example$)[^/]*|\.netrc|\.npmrc|\.pypirc|\.pgpass|\.aws|\.ssh|id_(?:rsa|dsa|ecdsa|ed25519)[^/]*|"
    r"[^/]*\.(?:pem|key|p12|pfx|jks|keystore|kdbx|ovpn)|[^/]*credentials?[^/]*\.(?:json|ya?ml|toml|ini|txt)|"
    r"secrets?\.[^/]+)(?:/|$)", re.IGNORECASE)
# Unlike the pattern for objectives, this lets ordinary code through, such as `token: str`.
SECRET_VALUE = re.compile(
    CREDENTIAL_KEYS.pattern + r"|"
    r"(?i:(?:password|passwd|api[_-]?key|token|secret)[\"']?\s*[:=]\s*[\"'][^\"'\s]{8,}[\"'])|"
    r"(?im:^\s*(?:export\s+)?\w*(?:PASSWORD|API_?KEY|TOKEN|SECRET)=[^\s\"'(]{8,}\s*$)")
STOP_WORDS = frozenset(
    "the and for with that this from into when then than have has are was were not but can should would "
    "make add use new all one two its only also must each file files code function return test tests".split())


def _words(text):
    split = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text).lower()
    return {word for word in re.findall(r"[a-z0-9]{3,}", split) if word not in STOP_WORDS}


def without_secrets(text):
    return "\n".join("[line removed: it looks like a secret]" if SECRET_VALUE.search(line) else line
                     for line in text.split("\n"))


def looks_secret(path, body):
    return bool(SECRET_NAME.search(path) or CREDENTIAL_KEYS.search(path) or SECRET_VALUE.search(body))


def _tail(text, characters):
    return text if len(text) <= characters else CUT_OFF + text[-characters:]


class Context:
    """The material for one task. text(limit) renders as much of it as fits."""

    def __init__(self, repo, files, *, goal, task="", acceptance="", check, done=(), rules=()):
        self.withheld = []
        self._intro = [f"Overall goal: {goal}", f"Check command: {check}"]
        if acceptance:
            self._intro.append(f"The task is done when: {acceptance}")
        if done:
            self._intro.append("Tasks already completed:\n" + "\n".join(f"- {objective}" for objective in done))
        self._intro += rules
        self._feedback = []
        self._needed = frozenset()
        self._names = []
        self._ranked = self._rank(repo, files, f"{task}\n{acceptance}", _words(f"{task} {acceptance}"))

    def _rank(self, repo, files, text, words):
        readable, total = [], 0
        for path, file in files.items():
            if not path.isprintable():
                continue
            if SECRET_NAME.search(path):
                self.withheld.append(path)
                continue
            self._names.append(path)
            if file.mode in ("100644", "100755") and file.size <= MAX_FILE_BYTES and total + file.size <= MAX_READ_BYTES:
                readable.append(path)
                total += file.size
        ranked = []
        for path, content in repo.read(files, readable):
            try:
                body = content.decode()
            except UnicodeDecodeError:
                continue
            if "\0" in body:
                continue
            if looks_secret(path, body):
                self.withheld.append(path)
                continue
            name = path.rpartition("/")[2]
            score = 100 * (path in text) + 50 * (name in text) + 5 * len(words & _words(path))
            score += len(words & _words(body))
            ranked.append((-score, len(content), path, body))
        return [(path, body) for _, _, path, body in sorted(ranked)]

    def reject(self, problem, previous=None):
        """Tell the next worker why an answer was turned down. Call it for the newest answer first."""
        self._feedback.append(REJECTED + without_secrets(_tail(problem, MAX_FEEDBACK_CHARACTERS)))
        if previous is not None:
            self._feedback.append("That answer was:\n" + without_secrets(_tail(previous, MAX_PREVIOUS_CHARACTERS)))

    def need(self, paths):
        """Give these files room before the feedback. Whoever repairs an answer has to see all of it."""
        self._needed = frozenset(paths)

    def shows(self, paths, limit):
        """Whether text(limit) holds all these files whole."""
        return set(paths) <= self._render(limit)[1]

    def text(self, limit):
        return self._render(limit)[0]

    def _render(self, limit):
        # The last part of the feedback is the first thing to give up when space is short.
        parts = list(self._intro)
        files = {path: f"=== Content of {path} ===\n{body}\n=== End of {path} ===" for path, body in self._ranked}
        needed = _size([files[path] for path in self._needed if path in files])
        # A few hundred bytes are left for the names of the files and what stands between the parts.
        feedback = max(MIN_FEEDBACK_BYTES + _size(parts), min(limit // 2, limit - needed - 400))
        for part in self._feedback:
            room = feedback - _size(parts)
            if len(part.encode()) > room >= MIN_FEEDBACK_BYTES and part.startswith(REJECTED):
                # Whoever repairs has to know what is wrong. The end of a check's output says it best.
                end = part.encode()[len((REJECTED + CUT_OFF).encode()) - room:].decode(errors="ignore")
                part = REJECTED + CUT_OFF + end
            if len(part.encode()) <= room:
                parts.append(part)
        names = "Files in the repository:\n"
        room = max(0, limit - _size(parts)) // 4
        shown = 0
        for path in self._names:
            line = path + "\n"
            if len((names + line).encode()) > room:
                break
            names += line
            shown += 1
        if shown < len(self._names):
            names += f"and {len(self._names) - shown} more\n"
        parts.append(names)
        room, whole = limit - _size(parts), set()
        for path, part in sorted(files.items(), key=lambda item: item[0] not in self._needed):
            if len(part.encode()) + 2 <= room:
                parts.append(part)
                whole.add(path)
                room -= len(part.encode()) + 2
        return "\n\n".join(parts), whole


def _size(parts):
    return sum(len(part.encode()) + 2 for part in parts)
