"""Turn a failed check or a turned-down review into a short explanation and a retry hint."""

import re
from pathlib import Path

from .context import without_secrets

ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
FRAME = re.compile(r'^\s*File "([^"]+)", line (\d+), in (.+?)\s*$')
EXCEPTION = re.compile(r"^([A-Za-z_][\w.]*(?:Error|Exception|Exit|Interrupt))(?::\s*(.*))?$")
MISMATCH = re.compile(r"^\s*(.+?)\s+!=\s+(.+?)\s*$")
FAILURE_COUNTS = re.compile(r"Ran (\d+) tests? in|FAILED \(([^)]*)\)")


def _clean(text):
    text = ANSI.sub("", text or "")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _bound(text, characters=800, byte_limit=1800):
    text = without_secrets(str(text or "")).strip()
    if len(text) > characters:
        text = text[:characters].rstrip()
    while len(text.encode("utf-8")) > byte_limit:
        text = text[:-1].rstrip()
    return text


def _analyse_block(header, body):
    match = re.match(r"^(FAIL|ERROR): (\S+)(?: \(([^)]+)\))?", header)
    if not match:
        return None
    qualified = match.group(3) or match.group(2)
    parts = qualified.split(".")
    test = ".".join(parts[-2:]) if len(parts) > 1 else qualified
    frames = []
    for index, line in enumerate(body):
        frame = FRAME.match(line)
        if not frame:
            continue
        code = ""
        if index + 1 < len(body):
            following = body[index + 1].strip()
            if following and not FRAME.match(body[index + 1]) and not following.startswith("Traceback"):
                code = following
        frames.append((Path(frame.group(1)).name, int(frame.group(2)), frame.group(3), code))
    errors = []
    for line in body:
        found = EXCEPTION.match(line.strip())
        if found:
            errors.append((found.group(1), (found.group(2) or "").strip()))
    return {"test": test, "frames": frames, "errors": errors}


def _parse(output):
    lines = _clean(output).splitlines()
    blocks, index = [], 0
    while index < len(lines):
        if (lines[index].startswith("======") and index + 1 < len(lines)
                and lines[index + 1].startswith(("FAIL:", "ERROR:"))):
            start = index + 2
            end = start
            while end < len(lines) and not lines[end].startswith("======") and not lines[end].startswith("Ran "):
                end += 1
            block = _analyse_block(lines[index + 1], lines[start:end])
            if block:
                blocks.append(block)
            index = end
        else:
            index += 1
    return blocks


def _where(frame):
    if not frame:
        return ""
    name, line, function, code = frame
    return f"{name}:{line}" + (f" in {function}" if function != "<module>" else "") + (f" ({code})" if code else "")


def _expected_got(message):
    prefix = message.split(" : Traceback", 1)[0].strip()
    found = MISMATCH.match(prefix)
    if not found or len(found.group(1)) > 60 or len(found.group(2)) > 60:
        return None
    return found.group(2).strip(), found.group(1).strip()


def _check_failure(item, output):
    if item.get("result") == "timeout":
        return ("The check timed out before it finished. A loop or blocking call probably never ends.",
                "The check timed out. Find the loop or blocking call that never ends, add a clear limit or exit, "
                "and run the check again.")
    if item.get("result") == "memory":
        return ("The check used too much memory and was stopped.",
                "The check used too much memory. Reduce memory use or the amount of data created, then run the check again.")
    blocks = _parse(output)
    if blocks:
        block = blocks[0]
        test = block["test"]
        frames = block["frames"]
        errors = block["errors"]
        frame = frames[-1] if frames else None
        where = _where(frame)
        outer = next(((kind, message) for kind, message in errors if kind == "AssertionError"), None)
        mismatch = _expected_got(outer[1]) if outer else None
        deepest = errors[-1] if errors else (outer or ("AssertionError", "the test failed"))
        kind, message = deepest
        extra = f" at {where}" if where else ""
        if kind == "EOFError":
            expected = f"it expected {mismatch[0]} but got {mismatch[1]}, because " if mismatch else ""
            summary = (f"Test {test} failed: {expected}the program tried to read another input line after the "
                       f"test's input had ended (EOFError{extra}).")
            hint = (f"Fix {test}: {where or 'the failing code'} reads another input line after the test's input has ended. "
                    "Treat end of input (EOF) as quit and exit cleanly instead of letting input() raise EOFError; "
                    "then run the check again.")
            return summary, hint
        if kind == "AssertionError":
            if mismatch:
                summary = f"Test {test} failed: expected {mismatch[0]} but got {mismatch[1]}{extra}."
                hint = (f"Fix {test}: it expected {mismatch[0]} but got {mismatch[1]}{extra}. Change the code so the "
                        "result satisfies the test without weakening the test.")
            else:
                short = message.split(" : Traceback", 1)[0] or "an assertion failed"
                summary = f"Test {test} failed an assertion: {short}{extra}."
                hint = f"Fix {test}: {short}{extra}. Change the code so the test's expectation is met without weakening the test."
            return summary, hint
        summary = f"Test {test} failed with {kind}: {message}{extra}."
        hint = f"Fix {test}: {kind}: {message}{extra}. Correct the cause and run the check again."
    if "NO TESTS RAN" in output or "Ran 0 tests" in output or re.search(r"Ran 0 tests", output):
        return ("The check ran no tests.",
                "The check ran no tests. Add a test file that the check command discovers, then run the check again.")
    errors = []
    for line in output.splitlines():
        found = EXCEPTION.match(line.strip())
        if found:
            errors.append((found.group(1), (found.group(2) or "").strip()))
    frames = []
    for line in output.splitlines():
        found = FRAME.match(line)
        if found:
            frames.append((Path(found.group(1)).name, int(found.group(2)), found.group(3), ""))
    if errors:
        kind, message = errors[-1]
        where = _where(frames[-1]) if frames else ""
        extra = f" at {where}" if where else ""
        return f"The check failed with {kind}: {message}{extra}.", \
            f"Fix {kind}: {message}{extra}. Correct the cause and run the check again."
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    tail = lines[-1] if lines else "the check exited with an error"
    return f"The check failed. Last output: {tail[:300]}", \
        f"The check failed. Read the end of the check output ({tail[:300]}) and correct the cause."


def describe(item):
    """Return a short explanation and a hint for a rejected attempt."""
    status = item.get("status") or "CHECK_FAILED"
    review = item.get("review") or {}
    if status == "REVIEW_REJECTED" or review.get("verdict") == "reject":
        summary = str(review.get("summary") or "no summary").strip()
        problems = "; ".join(f"{problem.get('path')}: {problem.get('problem')}"
                             for problem in review.get("problems") or [] if isinstance(problem, dict))
        explanation = f"The reviewer rejected the change: {summary}" + (f" ({problems})" if problems else "")
        hint = (f"Fix what the reviewer found: {problems or summary}. Make the change again and keep the "
                "existing passing tests working.")
        return {"explanation": _bound(explanation), "hint": _bound(hint)}
    if status == "INVALID_CHANGE":
        result = str(item.get("result") or "invalid answer").replace("_", " ")
        return {"explanation": _bound(f"The answer could not be applied: {result}."),
                "hint": _bound("Return one complete JSON object in the required format, with only allowed paths and "
                               "exact text for each replacement.")}
    output = item.get("output") or ""
    explanation, hint = _check_failure(item, output)
    return {"explanation": _bound(explanation), "hint": _bound(hint)}
