"""Turn a failed check or a turned-down review into a short explanation and a retry hint."""

import re
from pathlib import Path

from .context import without_secrets

ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
FRAME = re.compile(r'^\s*File "([^"]+)", line (\d+)(?:, in (.+?))?\s*$')
EXCEPTION = re.compile(r"^([A-Za-z_][\w.]*(?:Error|Exception|Exit|Interrupt))(?::\s*(.*))?$")
MISMATCH = re.compile(r"^\s*(.+?)\s+!=\s+(.+?)\s*$")
FAILURE_COUNTS = re.compile(r"Ran (\d+) tests? in|FAILED \(([^)]*)\)")
PYTEST_FAILED = re.compile(r"^FAILED\s+(.+?)(?:\s+-\s+(.*))?$", re.M)
PYTEST_E = re.compile(r"^E\s+(.+)$", re.M)
PYTEST_LOCATION = re.compile(r"^(?!FAILED\s)([^\s:]+\.(?:py|js|jsx|ts|tsx)):(\d+):\s*(.*)$", re.M)
NODE_TEST = re.compile(r"^(?:[✖✗×]|not ok\s+\d+\s*-\s*|not ok\s+\d+\s+)\s*(.+)$", re.M)
JEST_TEST = re.compile(r"^\s*●\s+(.+)$", re.M)
NODE_ERROR = re.compile(
    r"^\s*((?:AssertionError|TypeError|ReferenceError|RangeError|SyntaxError|Error)(?:\s*\[[^\]]+\])?):\s*(.+)$", re.M)
NODE_LOCATION = re.compile(r"^\s*at\s+.*?(?:\((\S+?):(\d+):\d+\)|(\S+?):(\d+):\d+)\s*$", re.M)
LOCATED = re.compile(
    r"^\s*([^\s:]+\.(?:py|js|jsx|ts|tsx|go|rs|java|c|cc|cpp|h|rb|php|cs|swift|kt)):(\d+)(?::(\d+))?:\s*(.+)$", re.M)
LOCATED_PAREN = re.compile(r"^\s*([^\s:(]+\.(?:ts|tsx|js|jsx))\((\d+),(\d+)\):\s*(?:error|warning)?\s*(.+)$", re.M)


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
        frames.append((Path(frame.group(1)).name, int(frame.group(2)), frame.group(3) or "<module>", code))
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


def _kind_message(text):
    text = " ".join(str(text or "").split())
    found = re.match(r"^([A-Za-z_][\w.]*(?:Error|Exception))(?::\s*(.*))?$", text)
    if found:
        return found.group(1), (found.group(2) or "").strip()
    if text.startswith("assert "):
        return "AssertionError", text
    return "Error", text


def _framework_error(test, kind, message, where, mismatch=None):
    label = f"Test {test}" if test else "The check"
    extra = f" at {where}" if where else ""
    if kind == "EOFError":
        return (f"{label} failed: the program tried to read another input line after the test's input had ended "
                f"(EOFError{extra}).",
                f"Fix {test or 'the failing code'}: {where or 'the failing code'} reads another input line after the "
                "test's input has ended. Treat end of input (EOF) as quit and exit cleanly instead of letting input() "
                "raise EOFError; then run the check again.")
    if kind == "AssertionError":
        if mismatch:
            expected, got = mismatch
            return (f"{label} failed: expected {expected} but got {got}{extra}.",
                    f"Fix {test or 'the check'}: it expected {expected} but got {got}{extra}. Change the code so the "
                    "result satisfies the test without weakening the test.")
        short = message or "an assertion failed"
        return (f"{label} failed an assertion: {short}{extra}.",
                f"Fix {test or 'the check'}: {short}{extra}. Change the code so the test's expectation is met without "
                "weakening the test.")
    if kind == "ModuleNotFoundError":
        return (f"{label} failed with {kind}: {message}{extra}.",
                f"Fix the missing module or import in {where or 'the code'}: {message}. Install the dependency or "
                "correct the import, then run the check again.")
    if kind in ("ImportError",):
        return (f"{label} failed with ImportError: {message}{extra}.",
                f"Fix the import in {where or 'the code'}: {message}. Correct the imported name or module, then run "
                "the check again.")
    if kind in ("SyntaxError", "IndentationError"):
        return (f"{label} failed with {kind}: {message}{extra}.",
                f"Fix the syntax error in {where or 'the code'}: {message}. Correct the code and run the check again.")
    return (f"{label} failed with {kind}: {message}{extra}.",
            f"Fix {test or 'the failing check'}: {kind}: {message}{extra}. Correct the cause and run the check again.")


def _assert_mismatch(message):
    found = re.search(r"\bassert\s+(.+?)\s*==\s*(.+)$", message)
    if found and len(found.group(1)) <= 80 and len(found.group(2)) <= 80:
        return found.group(2).strip(), found.group(1).strip()
    return None


def _pytest_failure(output):
    summary = PYTEST_FAILED.search(output)
    if not summary:
        return None
    target, reason = summary.group(1).strip(), (summary.group(2) or "").strip()
    path, _, test = target.partition("::")
    test = test.replace("::", ".") if test else Path(path).stem
    e_lines = [line.strip() for line in PYTEST_E.findall(output)]
    locations = list(PYTEST_LOCATION.finditer(output))
    location = locations[-1] if locations else None
    where = f"{Path(location.group(1)).name}:{location.group(2)}" if location else ""
    if not reason and e_lines:
        reason = e_lines[0]
    if not reason and location and not location.group(3).startswith("AssertionError"):
        reason = location.group(3).strip()
    kind, message = _kind_message(reason or "the test failed")
    mismatch = _assert_mismatch(message) if kind == "AssertionError" else None
    return _framework_error(test, kind, message, where, mismatch)


def _node_failure(output):
    test_match = NODE_TEST.search(output) or JEST_TEST.search(output)
    error_match = NODE_ERROR.search(output)
    expected = re.search(r"^\s*(?:Expected|expected)\s*:?\s*(.+)$", output, re.M)
    received = re.search(r"^\s*(?:Received|received)\s*:?\s*(.+)$", output, re.M)
    if not test_match and not error_match and not (expected and received):
        return None
    test = test_match.group(1).strip() if test_match else ""
    test = re.sub(r"\s*\([\d.]+(?:ms|s)\)\s*$", "", test)
    if test.lower().startswith("failing tests") or test.endswith(":"):
        test = ""
    if expected and received:
        mismatch = (expected.group(1).strip(), received.group(1).strip())
    else:
        mismatch = None
        if error_match:
            after = output[error_match.start():]
            unequal = re.search(r"^\s*(.+?)\s+!==?\s+(.+?)\s*$", after, re.M)
            if unequal:
                mismatch = (unequal.group(2).strip(), unequal.group(1).strip())
    if error_match:
        kind = re.sub(r"\s*\[[^\]]+\]$", "", error_match.group(1))
        message = error_match.group(2).strip()
    else:
        kind, message = "AssertionError", "expected and received values differ"
    locations = list(NODE_LOCATION.finditer(output))
    where = ""
    if locations:
        found = locations[-1]
        where = f"{Path(found.group(1) or found.group(3)).name}:{found.group(2) or found.group(4)}"
    return _framework_error(test, kind, message, where, mismatch)


def _invalid_answer(status, reason):
    reason = str(reason or "").strip()
    labels = {"INVALID_PROPOSAL": "plan answer", "INVALID_DECISION": "final plan decision",
              "INVALID_REVIEW": "review answer", "INVALID_CHECK": "goal comparison answer"}
    explanations = {
        "proposal_not_json": (
            "The plan answer was not one complete JSON object; it may have been cut off.",
            "Return one complete JSON object with plan_version, tasks, rationale and risks, and keep it brief enough to finish."),
        "proposal_wrong_fields": (
            "The plan answer did not have the required fields and task shape.",
            "Return one JSON object with plan_version, tasks (each with objective, depends_on, independent_of and acceptance), rationale and risks; dependencies may only name earlier task numbers."),
        "proposal_stale_version": (
            "The plan answer named the wrong plan version.",
            "Return one JSON object with plan_version 1 and the full task list."),
        "proposal_invalid_notes": (
            "The plan answer's rationale or risks list was missing or too long.",
            "Return a short rationale and a risks list of short strings, or []."),
        "proposal_invalid_task_count": (
            "The plan answer had no tasks or too many tasks.",
            "Give between 1 and 20 tasks."),
        "proposal_invalid_objective": (
            "A task objective was empty, unprintable, or longer than the allowed size.",
            "Give every task a short one-line objective and acceptance."),
        "proposal_invalid_dependency": (
            "A task listed a dependency that was not an earlier task or listed one twice.",
            "Only refer to earlier task numbers in depends_on and independent_of."),
        "proposal_too_large": (
            "The plan answer was too large.",
            "Keep the plan short enough to fit the answer limit."),
        "proposal_contains_secret": (
            "The plan answer looked like it contained a secret.",
            "Never include passwords, keys or other secrets."),
        "review_not_json": (
            "The reviewer's answer was not one complete JSON object.",
            "Reply with one JSON object with verdict, problems and summary."),
        "review_wrong_fields": (
            "The review answer did not have the required fields or a valid verdict.",
            "Reply with exactly verdict (approve or reject), problems (path and problem objects), and summary. Approve only with no problems; reject only with problems."),
        "review_contradicts_itself": (
            "The review verdict contradicted its own problems list.",
            "Approve only with an empty problems list; reject only with the specific problems listed."),
        "answer_not_json": (
            "The answer was not one complete JSON object; it may have been cut off.",
            "Return only one complete JSON object in the schema from the prompt, and keep it short enough to finish."),
        "goal_check_wrong_fields": (
            "The answer about the goal did not have the required fields or one result per requirement.",
            "Return one JSON object with summary, seen and one result for each requirement, with number, evidence and met (true or false)."),
    }
    if reason in explanations:
        return explanations[reason]
    text = reason.replace("_", " ") if reason else "it could not be read"
    label = labels.get(status, "answer")
    return (f"The {label} was rejected: {text}.",
            f"Fix the {label} format: return one complete JSON object with exactly the fields and shape from the prompt "
            f"({text}).")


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
        return summary, hint
    pytest_failure = _pytest_failure(output)
    if pytest_failure:
        return pytest_failure
    node_failure = _node_failure(output)
    if node_failure:
        return node_failure
    if "NO TESTS RAN" in output or "Ran 0 tests" in output:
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
            frames.append((Path(found.group(1)).name, int(found.group(2)), found.group(3) or "<module>", ""))
    if errors:
        kind, message = errors[-1]
        where = _where(frames[-1]) if frames else ""
        return _framework_error("", kind, message, where)
    located = LOCATED.search(output) or LOCATED_PAREN.search(output)
    if located:
        groups = located.groups()
        if LOCATED_PAREN.search(output) is located:
            file, line, column, message = groups
            where = f"{Path(file).name}:{line}:{column}"
        else:
            file, line, column, message = groups
            where = f"{Path(file).name}:{line}" + (f":{column}" if column else "")
        message = " ".join(message.split())
        return (f"The check reported: {message} at {where}.",
                f"Fix the problem reported at {where}: {message}.")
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
    if status in ("INVALID_PROPOSAL", "INVALID_DECISION", "INVALID_REVIEW", "INVALID_CHECK"):
        explanation, hint = _invalid_answer(status, item.get("reason") or item.get("result"))
        return {"explanation": _bound(explanation), "hint": _bound(hint)}
    if status == "CONFLICT":
        return {"explanation": _bound("The change passed its check by itself, but clashed with another task accepted "
                                      "meanwhile."),
                "hint": _bound("Do this task again on top of the newest accepted work, keeping the accepted changes.")}
    output = item.get("output") or ""
    explanation, hint = _check_failure(item, output)
    return {"explanation": _bound(explanation), "hint": _bound(hint)}
