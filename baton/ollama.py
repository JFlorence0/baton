"""One stateless local turn. Read a prompt on stdin and emit JSON events on stdout.

Use the same item and usage events as CodexEvents, without a thread or login.
Only the caller supplies tools. A transport event records each completed HTTP
stream without logging prompts, reasoning, tool results or server error bodies.

The context budget is in tokens: what Ollama counted for the last response, plus
an estimate for text added since. An error event carries a stop code.
"""
import http.client
import json
import os
import re
import signal
import socket
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Union

if __package__:
    from . import qwen_memory, qwen_repair
else:  # python -I, load only from beside this file
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import qwen_memory
    import qwen_repair

HOST, PORT = "127.0.0.1", 11434
CHAT = "/api/chat"
OUTPUT = 4096
RESERVE = 1024  # tokens for the chat template
SHORT = 150  # tokens kept for each later call in a batch, so an earlier one can't take it all
BARE = 30  # tokens: about what the smallest result, such as "Edited.", takes
READ_LINES, READ_CHARS = 200, 8000  # one local file read; hosted readers keep reader.py's limits
MAX_RESPONSE = 4 * 1024 * 1024
MAX_ROUNDS, MAX_CALLS = 30, 16
TOO_LONG = "context too long. Shorten the task, history or tool results."
PROTOCOL = "invalid or incomplete stream. Check Ollama's native chat and tool support."
BAD_SETTINGS = "invalid runner settings. Check Baton's local_model configuration."
MISSING = "model or API missing. Check the installed tag with ollama list and verify native chat support."


class Error(Exception):
    def __init__(self, why, code=None):
        super().__init__(why)
        self.code = code or ("out_of_room" if why == TOO_LONG else "tool_error")


class NotInstalled(Error):
    """Ollama itself said it doesn't have the model. Any other 404 may be a missing API, which no download mends."""


class ContextRejected(Error):
    """Ollama rejected the prompt, distinct from running out of output tokens during generation."""


@dataclass(frozen=True)
class Settings:
    context: int
    thinking: Optional[Union[str, bool]]
    timeout: int

    @classmethod
    def parse(cls, raw):
        try:
            settings = cls(**json.loads(raw, object_pairs_hook=unique_keys))
        except (ValueError, TypeError, RecursionError, Error):
            raise Error(BAD_SETTINGS) from None
        if (type(settings.context) is not int or not 8192 <= settings.context <= 1048576
                or type(settings.timeout) is not int or not 1 <= settings.timeout <= 900):
            raise Error(BAD_SETTINGS)
        thinking = settings.thinking
        if not (thinking is None or isinstance(thinking, bool)
                or isinstance(thinking, str) and re.fullmatch(r"[a-z]+", thinking)):
            raise Error(BAD_SETTINGS)
        return settings


def failure(model, why):
    return f"Ollama {model} at http://{HOST}:{PORT}{CHAT}: {why}"


def emit(event):
    print(json.dumps(event), flush=True)


def unique_keys(pairs):
    # Conflicting tool names or argument values must never be resolved by order.
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise Error(PROTOCOL)
    return fields


def server_error(reason, status=None):
    # Don't echo arbitrary server text (including prompts and tool results).
    reason = str(reason).lower()
    if status == 404 or "not found" in reason:  # first: the missing model's name may hold any of these words
        raise (NotInstalled if re.search(r"\bmodel\b.*\bnot found\b", reason) else Error)(MISSING)
    if re.search(r"\bthink(?:ing)?\b", reason):
        raise Error("thinking level refused. Check local_model.thinking and run 'ollama show <model>' for supported settings.")
    if "context" in reason or "too long" in reason:
        raise ContextRejected(TOO_LONG)
    if "tool" in reason:
        raise Error("tools unsupported. Choose a local model with tool support.")
    raise Error(f"Ollama error{f' (HTTP {status})' if status else ''}. Check the local server and model.")


@contextmanager
def request(settings, path, body):
    # A numeric loopback address, no proxy discovery, redirects or authentication.
    conn = http.client.HTTPConnection(HOST, PORT, timeout=settings.timeout)
    try:
        conn.request("POST", path, body, {"Content-Type": "application/json"})
        peer = conn.sock.getpeername()
        with conn.getresponse() as response:
            if response.status != 200:
                server_error(response.read(4096), response.status)
            yield response, peer
    finally:
        conn.close()


def check_model(settings, model, tools):
    # Local Ollama can also serve remote models. Don't send those a prompt.
    if model.lower().endswith((":cloud", "-cloud")):
        raise Error("cloud model. Choose an installed local tag.")
    with request(settings, "/api/show", json.dumps({"model": model})) as (response, _):
        data = response.read(MAX_RESPONSE + 1)
        if len(data) > MAX_RESPONSE:
            raise Error("model metadata too large. Check the local server.")
        info = json.loads(data, object_pairs_hook=unique_keys)
        if info.get("error"):
            server_error(info["error"])
        if info.get("remote_model") or info.get("remote_host"):
            raise Error("remote model. Choose an installed local tag.")
        if tools and "tools" not in info.get("capabilities", []):
            server_error("tools")


def problem(model, timeout=3):
    """Why local work can't run right now, in one message for the person, or None. Only advice: it never raises,
    sends no prompt and doesn't make Ollama load or download anything."""
    try:
        pretend = os.environ.get("BATON_LOCAL_CHECK")  # tests name a file that holds the answer, so they never ask the real Ollama
        if pretend:
            file = Path(pretend)
            return (file.read_text().strip() if file.exists() else "") or None
        check_model(Settings(context=8192, thinking=None, timeout=timeout), model, True)
        return None
    except OSError:
        return (f"Ollama can't be reached at http://{HOST}:{PORT}. Open the Ollama app or run 'ollama serve'. "
                f"If the model isn't installed yet, the command is 'ollama pull {model}'.")
    except NotInstalled:
        return f"The local model {model} isn't installed in Ollama. To install it, run 'ollama pull {model}'."
    except Error as e:
        if str(e) == MISSING:
            return (f"The local model {model} can't be checked: http://{HOST}:{PORT} answers, but not to /api/show. "
                    "Update Ollama, or check that no other program uses that port.")
        return f"The local model {model} can't be used: {e}"
    except Exception:
        return f"The local model {model} can't be checked: http://{HOST}:{PORT} gave an answer Baton doesn't understand."


def add_call(calls, part):
    """Native calls normally arrive whole, with index inside function."""
    fn = part["function"]
    name, args = fn.get("name"), fn.get("arguments")
    index = fn.get("index", part.get("index"))
    if index is None:
        index = len(calls) if name else len(calls) - 1
    if type(index) is not int or not 0 <= index <= len(calls) or index >= MAX_CALLS:
        raise Error(PROTOCOL)
    if index == len(calls):
        if not isinstance(name, str):
            raise Error(PROTOCOL)
        call = {"function": {"index": index, "name": name, "arguments": args}}
        if "id" in part:
            if not isinstance(part["id"], str) or not part["id"] or any(c.get("id") == part["id"] for c in calls):
                raise Error(PROTOCOL)
            call["id"] = part["id"]
        calls.append(call)
    else:
        call = calls[index]
        previous = call["function"]
        if (name and name != previous["name"] or part.get("id", call.get("id")) != call.get("id")
                or not isinstance(previous["arguments"], str) or not isinstance(args, str)):
            raise Error(PROTOCOL)
        previous["arguments"] += args


def validate(call, schemas):
    fn = call["function"]
    name, args = fn["name"], fn["arguments"]
    schema = schemas.get(name)
    # Diagnostics include only names from Baton's schema, never model-supplied text.
    if not schema:
        raise Error("Unknown tool. Use only the listed tools.")
    if isinstance(args, str):
        try:
            args = fn["arguments"] = json.loads(args, object_pairs_hook=unique_keys)
        except (ValueError, RecursionError, Error):
            raise Error(f"{name}: malformed JSON arguments. Supply one object with unique keys.") from None
    if not isinstance(args, dict):
        raise Error(f"{name}: expected an argument object.")
    properties = schema.get("properties", {})
    if name == "read_file" and "end" in args:
        raise Error("read_file: unsupported end argument. Use only path and optional integer start.")
    if args.keys() - properties.keys():
        raise Error(f"{name}: unexpected argument. Allowed arguments: {', '.join(properties) or 'none'}.")
    for key in schema.get("required", []):
        if key not in args:
            raise Error(f"{name}: missing required argument {key}.")
    types = {"string": str, "integer": int, "boolean": bool}
    for key, value in args.items():
        kind = properties[key]["type"]
        if type(value) is not types.get(kind):
            raise Error(f"{name}: {key} must be of type {kind}.")
    if name == "read_file" and args.get("start", 1) < 1:
        raise Error("read_file: start must be a positive line number.")


def rejected_batch(assistant, calls, reason):
    """Ollama requires an object even when replaying malformed arguments.
    Pair every skipped call with a result. No call in this batch had effects."""
    for call in calls:
        fn = call["function"]
        if not isinstance(fn["arguments"], dict):
            fn["arguments"] = {}
    yield assistant
    for call in calls:
        yield {"role": "tool", "tool_name": call["function"]["name"],
               "content": f"Tool batch failed. Nothing ran. {reason} Correct and resubmit the needed calls."}


def stream(response, model, repair=None):
    content, thinking, calls = [], [], []
    remaining, frames, end = MAX_RESPONSE, 0, None
    while True:
        line = response.readline(remaining + 1)
        if not line:
            break
        remaining -= len(line)
        if remaining < 0 or end or not line.endswith(b"\n"):
            raise Error(PROTOCOL)
        frame = json.loads(line, object_pairs_hook=unique_keys)
        if "error" in frame:
            server_error(frame["error"])
        if frame["model"] != model or type(frame["done"]) is not bool:
            raise Error(PROTOCOL)
        frames += 1
        message = frame["message"]
        if repair and (message.get("refusal") or frame.get("refusal")):
            repair.clean, repair.refused = False, True  # read on: the last frame has what it used
        if (message["role"] != "assistant" or not isinstance(message.get("tool_calls", []), list)
                or not all(isinstance(message.get(k, ""), str) for k in ("content", "thinking"))):
            raise Error(PROTOCOL)
        content.append(message.get("content", ""))
        thinking.append(message.get("thinking", ""))
        for part in message.get("tool_calls", []):
            add_call(calls, part)
        if frame["done"]:
            if frame.get("done_reason") != "stop":
                raise Error(TOO_LONG if frame.get("done_reason") == "length" else PROTOCOL)
            end = frame
    if not end or response.length:  # EOF before the advertised Content-Length
        raise Error(PROTOCOL)
    assistant = {"role": "assistant", "content": "".join(content)}
    if calls:
        assistant["tool_calls"] = calls
        if any(thinking):
            assistant["thinking"] = "".join(thinking)
    return assistant, end, frames


def estimate(value):
    """Tokens in text Ollama hasn't counted: one for each 2.5 UTF-8 bytes of its JSON, rounded up."""
    return (2 * len(json.dumps(value, ensure_ascii=False).encode()) + 4) // 5


def room(settings, used):
    """Tokens left after keeping space for the chat template and generation."""
    return settings.context - OUTPUT - RESERVE - used


def fit(name, text, limit):
    """The result, shortened at a line end until its message fits in limit tokens, or None if not even that does."""
    def fits(content):
        return estimate({"role": "tool", "tool_name": name, "content": content}) <= limit

    if fits(text):
        return text
    lines = text.split("\n")
    numbered = [line for line in lines if line.partition("\t")[0].isdecimal()] if name == "read_file" else []
    if numbered:
        said = re.match(r"\((\d+) lines in all;", lines[-1])
        total = said[1] if said else numbered[-1].partition("\t")[0]
        lines = numbered

    def cut(count):
        note = (f"({total} lines in all; ask again with start={int(lines[count - 1].partition(chr(9))[0]) + 1} for more)"
                if numbered else "(cut short to fit; narrow the request to see the rest)")
        return "\n".join(lines[:count] + [note])

    low, high = 0, len(lines)  # the most whole lines that fit
    while low < high:
        middle = (low + high + 1) // 2
        low, high = (middle, high) if fits(cut(middle)) else (low, middle - 1)
    return cut(low) if low else None


def initial_request(settings, model, prompt, instructions, schemas):
    messages = [{"role": "system", "content": instructions}] if instructions else []
    messages.append({"role": "user", "content": prompt})
    body = {"model": model, "messages": messages, "stream": True, "truncate": False,
            "options": {"num_ctx": settings.context, "num_predict": OUTPUT}}
    if settings.thinking is not None:
        body["think"] = settings.thinking
    if schemas:
        body["tools"] = [{"type": "function", "function": {"name": s["name"], "description": s["description"],
                                                          "parameters": s["inputSchema"]}} for s in schemas]
    return body


def run(settings, model, prompt, *, instructions="", schemas=(), dispatch=None, send=emit, evidence=False, repair=None):
    """dispatch(name, args) returns (result text, failed). No tools by default."""
    body = initial_request(settings, model, prompt, instructions, schemas)
    messages = body["messages"]
    allowed = {s["name"]: s["inputSchema"] for s in schemas}
    if allowed and dispatch is None:
        raise Error("tools need a dispatcher.")
    usage = {}
    correction = {"role": "user", "content": qwen_repair.INSTRUCTION}
    correcting = False
    rejected, asked_again, uncounted = 0, False, False
    used, base = estimate(body), 0  # tokens in the next request, and in the exchange at the last response
    usable = room(settings, 0)
    memory = qwen_memory.Memory(body, estimate, dispatch, notes="save_progress" in allowed)

    def report():
        if allowed:  # a turn without tools has nothing to shorten
            send({"type": "ollama.context", "rounds": memory.ran, "peak": memory.peak, "shortened": memory.shortened})

    def shorten(most=None):
        nonlocal used, base
        left = memory.shorten(used, usable, most)
        if left is not None:
            used, base = left, 0  # the next count is smaller, and right
            report()
        return left is not None

    for turn in range(MAX_ROUNDS + 1):
        if repair:
            repair.guard()
        noting = (0 < turn < MAX_ROUNDS and not correcting and memory.wants_note()
                  and used > qwen_memory.SHORTEN_AT * usable and room(settings, used) >= estimate(qwen_memory.NOTE))
        if noting:  # once, even if all the reading is still protected
            memory.asked = True
            messages.append(qwen_memory.NOTE)
            used += estimate(qwen_memory.NOTE)
        elif room(settings, used) < 0:
            shorten(usable)
        else:
            shorten()
        if room(settings, used) < 0:
            raise Error(TOO_LONG)
        if not turn:
            check_model(settings, model, allowed)
        for retry in range(2):
            data = json.dumps(body, ensure_ascii=False).encode()
            try:
                with request(settings, CHAT, data) as (response, (host, port)):
                    if response.getheader("Content-Type", "").split(";")[0] != "application/x-ndjson":
                        raise Error(PROTOCOL)
                    assistant, end, frames = stream(response, model, repair)
                break
            except ContextRejected:
                # The estimate missed. Try the minimum conversation once, without rerunning a tool.
                if retry or not shorten(0):
                    raise
                if repair:
                    repair.guard()
        # A generated count that isn't a whole number never costs the answer. The output total is then unknown.
        if "eval_count" in end and (type(end["eval_count"]) is not int or end["eval_count"] < 0):
            del end["eval_count"]
            uncounted = True
        for key, field in (("input_tokens", "prompt_eval_count"), ("cached_input_tokens", "prompt_eval_cached_count"),
                           ("output_tokens", "eval_count")):
            if field in end:
                count = end[field]
                if type(count) is not int or count < 0:
                    raise Error(PROTOCOL)
                usage[key] = usage.get(key, 0) + count
        if uncounted:
            usage.pop("output_tokens", None)  # never a total that leaves a response out
        if end.get("prompt_eval_count", 0) + end.get("eval_count", 0) > settings.context:
            raise Error(TOO_LONG)
        speed = {key: end.get(key) for key in ("eval_count", "eval_duration")}
        if not all(type(n) is int and n >= 0 for n in speed.values()):
            speed = {}
        send({"type": "ollama.response", "host": host, "port": port, "path": CHAT, "model": end["model"],
              "frames": frames, "done": end["done"], "done_reason": end["done_reason"], **speed})
        calls = assistant.get("tool_calls")
        counted = end.get("prompt_eval_count", -1) + end.get("eval_count", -1)
        if "prompt_eval_count" in end and "eval_count" in end and counted >= base:
            used = counted
        else:
            used += estimate(assistant)
        base = used
        memory.answered(used)
        report()
        if usage and (calls or not assistant["content"].strip() or correcting or repair and repair.clean and repair.policy.enabled):
            send({"type": "ollama.usage", "usage": dict(usage)})  # cumulative, even if stopped during a tool
        if repair:
            repair.guard()
            if correcting and repair.refused:
                raise Error("the correction was refused.")
        memory.begin()
        if not calls:
            if not assistant["content"].strip():
                if asked_again or turn == MAX_ROUNDS or correcting:
                    raise Error("no final answer. Check the model or shorten the request.")
                asked_again = True
                if repair:
                    repair.clean = False
                reminder = {"role": "user", "content": "Please give the final answer now in the requested format."}
                messages.extend((assistant, reminder))
                used += estimate(reminder)
                continue
            if noting and not qwen_memory.CLOSING.search(assistant["content"]):  # it answered the request for a note, not the task
                messages.extend((assistant, qwen_memory.CARRY_ON))
                used += estimate(qwen_memory.CARRY_ON)
                continue
            if correcting:
                if not repair.edited or qwen_repair.closing(assistant["content"]) is None:
                    raise Error("the correction did not confirm one exact edit.")
            elif repair:
                fits = turn + 2 <= MAX_ROUNDS and room(settings, used + estimate(correction)) >= BARE
                if repair.consider(assistant["content"], fits, send):
                    correcting = True
                    messages.extend((assistant, correction))
                    used += estimate(correction)
                    body["tools"] = [t for t in body["tools"] if t["function"]["name"] == "edit_file"]
                    continue
            send({"type": "item.completed", "item": {"type": "agent_message", "text": assistant["content"]}})
            send({"type": "turn.completed", "usage": usage})
            return
        if turn == MAX_ROUNDS:
            raise Error("too many tool rounds. Split the task into smaller steps.", "too_many_steps")
        if correcting and (repair.edited or len(calls) != 1 or calls[0]["function"]["name"] != "edit_file"
                           or assistant["content"].strip()):
            raise Error("expected only one corrective edit_file call.")
        if repair and assistant["content"].strip():
            repair.clean = False  # don't reinterpret a prior refusal as an omission
        try:
            for call in calls:  # validate the entire batch before running any of it
                validate(call, allowed)
        except Error as error:
            if rejected >= 2 or correcting:
                raise
            rejected += 1
            send({"type": "ollama.rejected", "diagnostic": str(error)})
            if repair:
                repair.clean = False
            feedback = list(rejected_batch(assistant, calls, error))
            messages.extend(feedback)
            used += estimate(feedback[1:])
            continue
        messages.append(assistant)
        for i, call in enumerate(calls):
            later = len(calls) - i - 1
            if room(settings, used) < BARE:
                shorten(usable - SHORT)
            elif used > qwen_memory.FULL * usable and not memory.wants_note():
                shorten()
            left = room(settings, used)
            if left < BARE:  # don't start a tool if its continuation already won't fit
                raise Error(TOO_LONG)
            name, args = call["function"]["name"], call["function"]["arguments"]
            item = {"type": "mcp_tool_call", "server": "project", "tool": name, "id": f"{turn}.{i}"}
            # Never copy edit bodies or the note into the event log.
            visible = {k: v for k, v in args.items() if k not in ("old", "new", "content")}
            send({"type": "item.started", "item": dict(item, arguments=visible)})
            if repair:
                repair.guard()
            text, failed = dispatch(name, args)
            if repair and (failed or name == "edit_file" or name == "save_progress" and args["file"] == "tasks.md"
                           and re.search(r"\[[!✕✗]\]", args["content"])):
                repair.clean = False
            if name in ("edit_file", "read_file") and "path" in args:
                item["path"] = args["path"]
            # Only the trial chat's private pipe carries the actual reader results. Never
            # put file contents in a worker event log or trust the model to quote them.
            # Shortened first, so citations are checked against what the model saw. The calls still
            # to come each keep room for a short result, unless that would leave nothing of this one.
            again = memory.again(args, text) if name == "read_file" and not failed else None
            added = "\n" + memory.repeat_line() if again == "tell" else ""
            extra = estimate(added) if added else 0
            asking = estimate(qwen_memory.NOTE) if memory.wants_note() else 0  # so the request for a note fits after this
            whole = text
            for attempt in range(2):
                left = room(settings, used) - extra
                reserve = asking if left - asking >= BARE * (later + 1) else 0
                left -= reserve
                most = left - BARE * later
                if evidence and name in ("search", "list_files"):
                    # Leave space for actual cited reads after broad searches.
                    most = min(most, 1200)
                text = fit(name, whole, min(most, max(SHORT, left - SHORT * later))) or fit(name, whole, most)
                if text is None and reserve and not (evidence and name in ("search", "list_files")):
                    text = fit(name, whole, most + reserve)
                if text is not None or attempt:
                    break
                shorten(max(0, usable - estimate({"role": "tool", "tool_name": name, "content": whole}) - extra - BARE * later))
            # An outline only names lines, so it's no evidence for what they say.
            if (evidence and text is not None and not failed and name in ("read_file", "search")
                    and not (name == "read_file" and qwen_memory.is_outline(text))):
                item["evidence"] = text
            send({"type": "item.completed", "item": dict(item, status="failed" if failed else "completed")})
            if again == "end":
                raise Error("read the same unchanged lines again and again. Name the lines to change, or split the task.",
                            "going_in_circles")
            if correcting:
                repair.guard()
                if failed:
                    raise Error("the corrective edit was refused.")
                repair.edited = True
                body.pop("tools", None)  # only the final answer remains
            if text is None:
                raise Error(TOO_LONG)
            messages.append({"role": "tool", "tool_name": name, "content": text + added})
            used += estimate(messages[-1])
            memory.add(name, args, text, failed)


def reader_tools(project, keep_out, files_only, worker=None, targets=None):
    if __package__:
        from . import reader
    else:
        import reader
    outlined = set()  # the files whose outline Qwen has in view
    versions = {}  # transient identities of the bytes already opened by the reader

    class Project(reader.Project):
        find_first = False  # this read didn't say where to start

        def file_lines(self, path, start, raw):
            text = super().file_lines(path, start, raw)  # also refuses what isn't text
            versions[path] = hash(raw)
            if self.find_first and path not in outlined:
                rows = raw.decode(errors="replace").splitlines()
                if len(rows) > qwen_memory.OUTLINE_LINES and (shown := qwen_memory.outline(path, rows)):
                    outlined.add(path)
                    return shown
            return text

    root = Project(project, keep_out, lines=READ_LINES, chars=READ_CHARS)
    rules = json.loads(worker[1], object_pairs_hook=unique_keys) if worker else None
    if worker and not isinstance(rules, dict):
        raise Error(PROTOCOL)
    if rules and rules.get("exact"):
        targets = list(rules["exact"]["files"])
    described = (f"Read a text file, up to {READ_LINES} lines or {READ_CHARS:,} characters at a time, with line numbers. "
                 "Use only path and optional integer start. There is no end argument. The first read of a file over "
                 f"{qwen_memory.OUTLINE_LINES} lines without start gives an outline with line numbers instead.")
    schemas = [dict(s, description=described) if s["name"] == "read_file" else s
               for s in (reader.NAMED_TOOLS if targets is not None else reader.FILE_TOOLS if files_only else reader.TOOLS)]

    def dispatch(name, args):
        call = {"id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
        root.find_first = name == "read_file" and "start" not in args
        result = reader.answer(root, call, schemas, targets)["result"]
        return result["content"][0]["text"], result["isError"]

    dispatch.outlined = outlined
    dispatch.versions = versions

    if worker:
        if __package__:
            from . import ollama_worker
        else:
            import ollama_worker
        folder = worker[0]
        return ollama_worker.tools(root, Path(folder), rules, schemas, dispatch, emit)
    return schemas, dispatch


def main():
    if len(sys.argv) < 4:
        emit({"type": "error", "message": BAD_SETTINGS, "code": "tool_error", "diagnostic": BAD_SETTINGS})
        return 1
    encoded, model, instructions, *project = sys.argv[1:]

    def expired(*_):
        raise Error("timed out. Check the local server or shorten the task.", "timed_out")

    signal.signal(signal.SIGALRM, expired)
    hard_end = time.monotonic() + 900
    signal.alarm(900)

    def arm(deadline):
        left = min(hard_end, deadline) - time.monotonic()
        if left <= 0:
            expired()
        signal.setitimer(signal.ITIMER_REAL, left)

    code = "tool_error"
    try:
        settings = Settings.parse(encoded)
        raw = sys.stdin.buffer.read(4 * settings.context + 1)  # run's token estimate decides what fits
        if len(raw) > 4 * settings.context:
            raise Error(TOO_LONG)
        prompt = raw.decode()
        options = project[2:]
        targets = json.loads(options[1]) if len(options) >= 2 and options[0] == "--targets" else None
        if targets is not None and (not isinstance(targets, list) or not all(isinstance(p, str) for p in targets)):
            raise Error(PROTOCOL)
        evidence = options == ["--files-only", "--evidence"] or (targets is not None and options[2:] == ["--evidence"])
        files_only = options in (["--files-only"], ["--files-only", "--evidence"])
        worker = project[3:] if len(project) == 5 and project[2] == "--worker" else None
        named = targets is not None and options[2:] in ([], ["--evidence"])
        if project and len(project) != 2 and not files_only and not worker and not named:
            raise Error("invalid reader options. Check the runner command.")
        schemas, dispatch = reader_tools(*project[:2], files_only, worker, targets) if project else ((), None)
        repair = getattr(dispatch, "repair", None)
        if repair:
            repair.arm = arm
            repair.hard_end = min(hard_end, repair.policy.deadline)
            arm(repair.hard_end)
        run(settings, model, prompt, instructions=instructions, schemas=schemas, dispatch=dispatch,
            evidence=evidence, repair=repair)
        return 0
    except Error as e:
        why, code = str(e), e.code
    except (TimeoutError, socket.timeout):
        why, code = "timed out. Check the local server or shorten the task.", "timed_out"
    except (OSError, http.client.HTTPException):
        why = "connection failed or interrupted. Check that Ollama is running locally."
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        why = PROTOCOL
    emit({"type": "error", "message": failure(model, why), "code": code, "diagnostic": why})
    return 1


if __name__ == "__main__":
    sys.exit(main())
