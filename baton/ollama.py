"""One stateless local turn. Read a prompt on stdin and emit JSON events on stdout.

Use the same item and usage events as CodexEvents, without a thread or login.
Only the caller supplies tools. A transport event records each completed HTTP
stream without logging prompts, reasoning, tool results or server error bodies.

The context budget is in tokens: what Ollama counted for the last response, plus
an estimate for text added since. An error event carries a stop code.
"""
import http.client
import json
import re
import signal
import socket
import sys
from contextlib import contextmanager
from pathlib import Path

HOST, PORT = "127.0.0.1", 11434
CHAT = "/api/chat"
CONTEXT, OUTPUT = 32768, 4096
RESERVE = 1024  # tokens for the chat template
SHORT = 150  # tokens kept for each later call in a batch, so an earlier one can't take it all
BARE = 30  # tokens: about what the smallest result, such as "Edited.", takes
READ_LINES, READ_CHARS = 200, 8000  # one local file read; hosted readers keep reader.py's limits
MAX_RESPONSE = 4 * 1024 * 1024
MAX_ROUNDS, MAX_CALLS = 12, 16
TIMEOUT = 180
TOO_LONG = "context too long. Shorten the task, history or tool results."
PROTOCOL = "invalid or incomplete stream. Check Ollama's native chat and tool support."


class Error(Exception):
    def __init__(self, why, code=None):
        super().__init__(why)
        self.code = code or ("out_of_room" if why == TOO_LONG else "tool_error")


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
        raise Error("model or API missing. Check the installed tag with ollama list and verify native chat support.")
    if "context" in reason or "too long" in reason:
        raise Error(TOO_LONG)
    if "tool" in reason:
        raise Error("tools unsupported. Choose a local model with tool support.")
    raise Error(f"Ollama error{f' (HTTP {status})' if status else ''}. Check the local server and model.")


@contextmanager
def request(path, body):
    # A numeric loopback address, no proxy discovery, redirects or authentication.
    conn = http.client.HTTPConnection(HOST, PORT, timeout=TIMEOUT)
    try:
        conn.request("POST", path, body, {"Content-Type": "application/json"})
        peer = conn.sock.getpeername()
        with conn.getresponse() as response:
            if response.status != 200:
                server_error(response.read(4096), response.status)
            yield response, peer
    finally:
        conn.close()


def check_model(model, tools):
    # Local Ollama can also serve remote models. Don't send those a prompt.
    if model.lower().endswith((":cloud", "-cloud")):
        raise Error("cloud model. Choose an installed local tag.")
    with request("/api/show", json.dumps({"model": model})) as (response, _):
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
        if not isinstance(name, str) or not isinstance(args, (str, dict)):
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
    schema = schemas.get(fn["name"])
    args = fn["arguments"]
    if isinstance(args, str):
        args = fn["arguments"] = json.loads(args, object_pairs_hook=unique_keys)
    # The project tools have flat schemas. Reject unknown types and extra keys.
    types = {"string": str, "integer": int, "boolean": bool}
    if (not schema or not isinstance(args, dict) or set(schema.get("required", [])) - args.keys()
            or any(type(v) is not types.get(schema["properties"].get(k, {}).get("type")) for k, v in args.items())):
        raise Error("unexpected tool or arguments. Check the supplied tools and model.")


def stream(response, model):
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


def room(used):
    """Tokens left after keeping space for the chat template and generation. Never discard instructions or old calls."""
    return CONTEXT - OUTPUT - RESERVE - used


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


def run(model, prompt, *, instructions="", schemas=(), dispatch=None, send=emit, evidence=False):
    """dispatch(name, args) returns (result text, failed). No tools by default."""
    messages = [{"role": "system", "content": instructions}] if instructions else []
    messages.append({"role": "user", "content": prompt})
    body = {"model": model, "messages": messages, "stream": True, "truncate": False,
            "options": {"num_ctx": CONTEXT, "num_predict": OUTPUT}}  # one size, or Ollama reloads the model
    allowed = {s["name"]: s["inputSchema"] for s in schemas}
    if allowed:
        if dispatch is None:
            raise Error("tools need a dispatcher.")
        body["tools"] = [{"type": "function", "function": {"name": s["name"], "description": s["description"],
                                                          "parameters": s["inputSchema"]}} for s in schemas]
    usage = {}
    used, base = estimate(body), 0  # tokens in the next request, and in the exchange at the last response
    for turn in range(MAX_ROUNDS + 1):
        if room(used) < 0:
            raise Error(TOO_LONG)
        data = json.dumps(body, ensure_ascii=False).encode()
        if not turn:
            check_model(model, allowed)
        with request(CHAT, data) as (response, (host, port)):
            if response.getheader("Content-Type", "").split(";")[0] != "application/x-ndjson":
                raise Error(PROTOCOL)
            assistant, end, frames = stream(response, model)
        for key, field in (("input_tokens", "prompt_eval_count"), ("cached_input_tokens", "prompt_eval_cached_count"),
                           ("output_tokens", "eval_count")):
            if field in end:
                count = end[field]
                if type(count) is not int or count < 0:
                    raise Error(PROTOCOL)
                usage[key] = usage.get(key, 0) + count
        if end.get("prompt_eval_count", 0) + end.get("eval_count", 0) > CONTEXT:
            raise Error(TOO_LONG)
        send({"type": "ollama.response", "host": host, "port": port, "path": CHAT, "model": end["model"],
              "frames": frames, "done": end["done"], "done_reason": end["done_reason"]})
        calls = assistant.get("tool_calls")
        counted = end.get("prompt_eval_count", -1) + end.get("eval_count", -1)
        if "prompt_eval_count" in end and "eval_count" in end and counted >= base:
            used = counted
        else:
            used += estimate(assistant)
        base = used
        if calls and usage:
            send({"type": "ollama.usage", "usage": dict(usage)})  # cumulative, even if stopped during a tool
        if not calls:
            if not assistant["content"].strip():
                raise Error("no final answer. Check the model or shorten the request.")
            send({"type": "item.completed", "item": {"type": "agent_message", "text": assistant["content"]}})
            send({"type": "turn.completed", "usage": usage})
            return
        if turn == MAX_ROUNDS:
            raise Error("too many tool rounds. Split the task into smaller steps.", "too_many_steps")
        for call in calls:  # validate the entire batch before running any of it
            validate(call, allowed)
        messages.append(assistant)
        for i, call in enumerate(calls):
            left = room(used)
            if left < BARE:  # don't start a tool if its continuation already won't fit
                raise Error(TOO_LONG)
            name, args = call["function"]["name"], call["function"]["arguments"]
            item = {"type": "mcp_tool_call", "server": "project", "tool": name, "id": f"{turn}.{i}"}
            # Never copy edit bodies or the note into the event log.
            visible = {k: v for k, v in args.items() if k not in ("old", "new", "content")}
            send({"type": "item.started", "item": dict(item, arguments=visible)})
            text, failed = dispatch(name, args)
            if name in ("edit_file", "read_file") and "path" in args:
                item["path"] = args["path"]
            # Only the trial chat's private pipe carries the actual reader results. Never
            # put file contents in a worker event log or trust the model to quote them.
            # Shortened first, so citations are checked against what the model saw. The calls still
            # to come each keep room for a short result, unless that would leave nothing of this one.
            later = len(calls) - i - 1
            most = left - BARE * later
            text = fit(name, text, min(most, max(SHORT, left - SHORT * later))) or fit(name, text, most)
            if evidence and text is not None and not failed and name in ("read_file", "search"):
                item["evidence"] = text
            send({"type": "item.completed", "item": dict(item, status="failed" if failed else "completed")})
            if text is None:
                raise Error(TOO_LONG)
            messages.append({"role": "tool", "tool_name": name, "content": text})
            used += estimate(messages[-1])


def reader_tools(project, keep_out, files_only, worker=None, targets=None):
    if __package__:
        from . import reader
    else:  # python -I, load only from beside this file
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import reader
    root = reader.Project(project, keep_out, lines=READ_LINES, chars=READ_CHARS)
    rules = json.loads(worker[1], object_pairs_hook=unique_keys) if worker else None
    if worker and not isinstance(rules, dict):
        raise Error(PROTOCOL)
    if rules and rules.get("exact"):
        targets = list(rules["exact"]["files"])
    described = f"Read a text file, up to {READ_LINES} lines or {READ_CHARS:,} characters at a time, with line numbers."
    schemas = [dict(s, description=described) if s["name"] == "read_file" else s
               for s in (reader.NAMED_TOOLS if targets is not None else reader.FILE_TOOLS if files_only else reader.TOOLS)]

    def dispatch(name, args):
        call = {"id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
        result = reader.answer(root, call, schemas, targets)["result"]
        return result["content"][0]["text"], result["isError"]

    if worker:
        if __package__:
            from . import ollama_worker
        else:
            import ollama_worker
        folder = worker[0]
        return ollama_worker.tools(root, Path(folder), rules, schemas, dispatch, emit)
    return schemas, dispatch


def main():
    model, instructions, *project = sys.argv[1:]

    def expired(*_):
        raise Error("timed out. Check the local server or shorten the task.", "timed_out")

    signal.signal(signal.SIGALRM, expired)
    signal.alarm(900)
    code = "tool_error"
    try:
        raw = sys.stdin.buffer.read(4 * CONTEXT + 1)  # run's token estimate decides what fits
        if len(raw) > 4 * CONTEXT:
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
        run(model, prompt, instructions=instructions, schemas=schemas, dispatch=dispatch, evidence=evidence)
        return 0
    except Error as e:
        why, code = str(e), e.code
    except (TimeoutError, socket.timeout):
        why, code = "timed out. Check the local server or shorten the task.", "timed_out"
    except (OSError, http.client.HTTPException):
        why = "connection failed or interrupted. Check that Ollama is running locally."
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        why = PROTOCOL
    emit({"type": "error", "message": failure(model, why), "code": code})
    return 1


if __name__ == "__main__":
    sys.exit(main())
