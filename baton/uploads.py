"""A refusal card can approve named files for one S3 destination and one job."""
import json
import re

from . import config, runs, shortcuts


# Only offer literal names from the refused task. Never take them from the refusal
# explanation, touches, a plan or the command a project recommends running.
TOKEN = re.compile(r"""([`'"])([^`'"\n]*)\1(?=[,.]?(?:\s|$))|(\S+)""")
DESTINATION = re.compile(r"s3://[a-z0-9][a-z0-9.-]*[a-z0-9](?:/[\w.+/-]*)?")
FILE = re.compile(r"[\w-][\w ./+-]*\.\w+")


def offer(message):
    flags, task = message["flags"], message["task"]
    if (message["kind"] != "refused" or "--plan-only" in flags or "--repair" in flags
            or shortcuts.is_exact(message) or task.lower().count("s3://") != 1
            or not re.search(r"\b(upload|publish|push|aws\s+s3\s+cp)\b", task, re.I)):
        return None
    files, destination = [], None
    for quote, literal, word in TOKEN.findall(task):
        name = literal if quote else word.removesuffix(".").removesuffix(",")
        if DESTINATION.fullmatch(name) and not {".", ".."}.intersection(name.split("/")):
            destination = name
        elif FILE.fullmatch(name) and config.trial_path(name) and not name.startswith("-"):
            files.append(name)
    if files and destination:
        return {"files": list(dict.fromkeys(files)), "destination": destination}


def valid(message, scope):
    options = offer(message)
    if not options or not isinstance(scope, dict) or set(scope) != {"files", "destination"}:
        return False
    files, dest = scope["files"], scope["destination"]
    return (dest == options["destination"] and isinstance(files, list) and bool(files)
            and all(isinstance(p, str) for p in files) and set(files) <= set(options["files"])
            and len(files) == len(set(files)) and (len(files) == 1 or dest.endswith("/")))


def for_job(chat_id, project, job, task):
    """The internal argument locates the saved click. It cannot supply a grant itself."""
    error = config.ConfigError("No matching S3 approval for this job and task.")
    if not job or not re.fullmatch(r"[a-zA-Z0-9_-]+", chat_id):
        raise error
    try:
        chat = json.loads((runs.home() / "chats" / f"{chat_id}.json").read_text())
    except (OSError, ValueError) as e:
        raise error from e
    if chat.get("project") != str(project) or chat.get("deleted") or chat.get("id") != chat_id:
        raise error
    sent = next((m for m in chat["messages"] if m["kind"] == "job" and m["job"] == job), None)
    if not sent or sent["task"] != task or not sent.get("s3_refusal"):
        raise error
    for m in chat["messages"]:
        if (m["id"] == sent["s3_refusal"] and m.get("done") and m.get("task") == task
                and valid(m, m.get("approved_s3"))):
            return m["approved_s3"]
    raise error
