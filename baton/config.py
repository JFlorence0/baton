"""Settings: baton's shipped example config, with the project's .baton.json laid on top."""
import difflib
import ipaddress
import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

BATON_DIR = Path(__file__).resolve().parent.parent
EXAMPLE = BATON_DIR / "baton.example.json"
PROJECT_FILE = ".baton.json"
EFFORTS = {"low", "medium", "high", "xhigh", "max"}  # the same for Claude and Codex
GROK_EFFORTS = EFFORTS - {"max"}
MODEL_CHARS = re.compile(r"[a-z0-9][a-z0-9.\-]*", re.I)
OLLAMA_PART = r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
OLLAMA_MODEL = re.compile(rf"(?!.*\.\.)(?:{OLLAMA_PART}/)?{OLLAMA_PART}(?::{OLLAMA_PART})?")
BALANCE = ("yes", "no", "ask")  # a route's 'balance' setting; a route without one is 'no'
DEFAULT_MAX_GAP = 20
BALANCE_NUMBERS = ("max_gap", "five_hour_high", "weekly_ahead_of_pace", "weekly_ignore_first_hours", "more_room",
                   "ignore_five_hour_reset_within_minutes", "claude_check_after_minutes")
SAVINGS = ("claude_core_tools", "read_parts", "unsure_hard_lower", "plan_big_chat_work")  # each true or false
CHAT_SIZES = ("tip_from", "warn_over", "firm_over")  # tokens, each no more than the next
REVIEW = ("on", "codex", "claude", "on_for", "off_for")
# Which qwen_trial setting holds the files each type of trial work may change. One left out approves none.
TRIAL_PATHS = {"bulk": "bulk_paths", "blog": "writing_paths", "docs": "writing_paths", "writing": "writing_paths",
               "frontend_small": "frontend_paths", "small_code": "code_paths"}
UPLOAD_KEYS = ("prefix", "public_address")  # every upload_destinations entry has these, and perhaps a cache_control
LOCAL_ALIAS = "ollama:local default"  # stands for local_model's name
LOCAL_ENV = "BATON_LOCAL_MODEL"
LOCAL_KEYS = ("name", "context", "thinking", "timeout")
CACHE_CONTROL = re.compile(r"[A-Za-z][A-Za-z0-9=, -]{0,199}")  # like "public, max-age=86400"
BUCKET_NAME = re.compile(r"(?!.*\.\.)(?![0-9]+(?:\.[0-9]+){3}\Z)"
                         r"(?!xn--|sthree-|amzn-s3-demo-)(?!.*(?:-s3alias|--ol-s3|\.mrap|--x-s3|--table-s3)\Z)"  # AWS keeps these
                         r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
# A name or IPv4 address, or an IPv6 address in brackets, then perhaps a port.
URL_HOST = re.compile(r"(?:\[(?P<ipv6>[0-9A-Fa-f:.]+)\]|[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*\.?)(?::[0-9]*)?")
FOLDER_PART = re.compile(r"(?![.-])[A-Za-z0-9._-]+")


class ConfigError(Exception):
    pass


def find_project(start=None):
    """The nearest folder with a .baton.json, else the nearest git root, else here."""
    here = Path(start or os.getcwd()).resolve()
    for marker in (PROJECT_FILE, ".git"):
        for folder in (here, *here.parents):
            if (folder / marker).exists():
                return folder
    return here


def load(project):
    cfg = _read(EXAMPLE)
    cfg["qwen_trial"] = None  # only the project's own file may opt in
    cfg["upload_destinations"] = []  # only the project's own file says where uploads may go
    own_file = Path(project) / PROJECT_FILE
    cfg["source"] = str(EXAMPLE)
    if own_file.exists():
        own = _read(own_file)
        refuse = own.pop("refuse", [])
        if not isinstance(refuse, list):
            raise ConfigError(f"{own_file}: 'refuse' should be a list of rules")
        balance = own.pop("balance", {})
        if not isinstance(balance, dict):
            raise ConfigError(f"{own_file}: 'balance' should be an object, like {{\"on\": false}}")
        chat_size = own.pop("chat_size", {})
        if not isinstance(chat_size, dict):
            raise ConfigError(f"{own_file}: 'chat_size' should be an object, like {{\"tip_from\": 50000}}")
        savings = own.pop("savings", {})
        if not isinstance(savings, dict):
            raise ConfigError(f"{own_file}: 'savings' should be an object, like {{\"read_parts\": false}}")
        review = own.pop("review", {})
        if not isinstance(review, dict):
            raise ConfigError(f"{own_file}: 'review' should be an object, like {{\"on\": false}}")
        local = own.pop("local_model", {})
        if not isinstance(local, dict):
            raise ConfigError(f"{own_file}: 'local_model' should be an object, like {{\"context\": 16384}}")
        cfg.update(own)
        if isinstance(cfg.get("local_model"), dict):  # validate reports any other shape
            cfg["local_model"] = dict(cfg["local_model"], **local)
        cfg["review"] = dict(cfg.get("review") or {}, **review)
        cfg["savings"] = dict(cfg.get("savings") or {}, **savings)
        cfg["balance"] = dict(cfg.get("balance") or {}, **balance)
        cfg["chat_size"] = dict(cfg.get("chat_size") or {}, **chat_size)
        cfg["refuse"] = refuse + cfg["refuse"]
        cfg["source"] = str(own_file)
    name = os.environ.get(LOCAL_ENV)
    if name:
        if not _local_name(name):
            raise ConfigError(f"{LOCAL_ENV} should be an installed Ollama model's name, not {name!r}")
        if isinstance(cfg.get("local_model"), dict):
            cfg["local_model"] = dict(cfg["local_model"], name=name)
    _name_local_plans(cfg)
    validate(cfg)
    cfg["project"] = str(project)  # so what is logged says where it was for
    return cfg


def local_model(cfg):
    """The resolved local_model block: name, context, thinking and timeout."""
    return dict(cfg["local_model"])


def local_plan(cfg):
    return f"ollama:{local_model(cfg)['name']} default"


def local_settings(cfg, model):
    """What to run an Ollama model with. Only the configured model is sent a thinking level."""
    local = local_model(cfg)
    return {"context": local["context"], "thinking": local["thinking"] if model == local["name"] else None,
            "timeout": local["timeout"]}


def uses_local(cfg):
    """Whether any work here may go to Ollama: a route slot, the chat pair, simple_chat or the trial."""
    slots = [r.get(key) for r in cfg["routes"].values() for key in ("first", "backup", "third", "escalate")]
    slots += [cfg["chat"].get("first"), cfg["chat"].get("backup"), cfg.get("simple_chat")]
    return cfg.get("qwen_trial") is not None or any((p := plan(text, cfg)) and p["tool"] == "ollama" for text in slots)


def _local_name(name):
    """A tag that can stand in for 'local', so never 'local' itself."""
    return (isinstance(name, str) and len(name) <= 128 and name != "local"
            and OLLAMA_MODEL.fullmatch(name) is not None)


def _name_local_plans(cfg):
    """Write the real name over 'ollama:local default', since other code compares plan texts.
    Anything of the wrong shape is left for validate to report."""
    local = cfg.get("local_model")
    if not isinstance(local, dict) or not _local_name(local.get("name")):
        return
    real = f"ollama:{local['name']} default"
    routes = cfg.get("routes")
    slots = [(r, ("first", "backup", "third", "escalate")) for r in (routes.values() if isinstance(routes, dict) else ())]
    slots += [(cfg.get("chat"), ("first", "backup")), (cfg, ("simple_chat",))]
    for holder, keys in slots:
        if isinstance(holder, dict):
            for key in keys:
                if _is_local_alias(holder.get(key)):
                    holder[key] = real


def _is_local_alias(text):
    """Extra spaces count, as they do to plan(). Tabs and the like are left for it to refuse."""
    return (isinstance(text, str) and text.isascii() and text.isprintable()
            and text.split() == LOCAL_ALIAS.split())


def plan(text, cfg):
    """'opus high' -> {'tool': 'claude', 'model': 'opus', 'effort': 'high'}.  'stop' -> None."""
    if text is None or text == "stop":
        return None
    parts = text.split() if isinstance(text, str) else []
    if len(parts) != 2:
        raise ConfigError(f"'{text}' should be a model and an effort, like 'sonnet medium', or 'stop'")
    model, effort = parts
    if model.startswith("ollama:"):
        model = model.removeprefix("ollama:")
        if not text.isascii() or not text.isprintable() or len(model) > 128 or not OLLAMA_MODEL.fullmatch(model):
            raise ConfigError("Use an installed Ollama model like 'ollama:local default'")
        if effort != "default":
            raise ConfigError("Ollama effort must be 'default'")
        if model == "local":
            model = local_model(cfg)["name"]
        return {"tool": "ollama", "model": model, "effort": effort}
    if model in cfg["claude_models"] or (MODEL_CHARS.fullmatch(model) and model.startswith("claude-")):
        tool = "claude"
    elif MODEL_CHARS.fullmatch(model) and model.startswith("gpt-"):
        tool = "codex"
    elif MODEL_CHARS.fullmatch(model) and model.startswith("grok-"):
        tool = "grok"
    else:
        guess = difflib.get_close_matches(model, known_models(cfg), n=1, cutoff=0.6)
        hint = f"; did you mean '{guess[0]}'?" if guess else ""
        raise ConfigError(f"'{model}' isn't a model name. Use {', '.join(cfg['claude_models'])}, "
                          f"or a full claude-, gpt-, grok- or ollama: name{hint}")
    efforts = GROK_EFFORTS if tool == "grok" else EFFORTS
    if effort not in efforts:
        raise ConfigError(f"'{text}': effort must be one of {', '.join(sorted(efforts))}")
    return {"tool": tool, "model": model, "effort": effort}


def known_models(cfg):
    """The aliases, plus every full model name the config uses: what a typo is compared against."""
    named = [cfg[who].get(k) for who in ("sorter", "chat") if isinstance(cfg.get(who), dict) for k in ("first", "backup")]
    named.append(cfg.get("simple_chat"))
    routes = cfg.get("routes") if isinstance(cfg.get("routes"), dict) else {}
    for r in routes.values():
        if isinstance(r, dict):
            named += [r.get(k) for k in ("first", "backup", "third", "escalate")]
    full = {t.split()[0] for t in named if isinstance(t, str) and t.split() and t.startswith(("gpt-", "claude-", "grok-", "ollama:"))}
    return list(cfg["claude_models"]) + sorted(full)


def describe(p):
    return "stop and ask you" if p is None else f"{p['model']} {p['effort']} ({p['tool']})"


def validate(cfg):
    """Check every setting baton reads, so bad input is one clear line and never a traceback later."""
    validate_local_model(cfg.get("local_model"))  # first: plans below may stand for its name
    if cfg.get("qwen_exact_style", "standard") not in ("standard", "concise", "focused"):
        raise ConfigError("'qwen_exact_style' should be standard, concise or focused")
    for key in ("claude_models", "claude_allowed_tools", "claude_denied_tools", "sensitive_words"):
        if not (isinstance(cfg.get(key), list) and all(isinstance(x, str) for x in cfg[key])):
            raise ConfigError(f"'{key}' should be a list of text")
    routes = cfg.get("routes")
    if not isinstance(routes, dict) or not routes:
        raise ConfigError("'routes' should be an object with at least one route")
    for name, r in routes.items():
        if not isinstance(r, dict):
            raise ConfigError(f"route '{name}' should be an object")
        for key in ("use_for", "first", "backup", "cost"):
            if key not in r:
                raise ConfigError(f"route '{name}' is missing '{key}'")
        if not isinstance(r["use_for"], str):
            raise ConfigError(f"route '{name}': 'use_for' should be text")
        if isinstance(r["cost"], bool) or not isinstance(r["cost"], (int, float)):
            raise ConfigError(f"route '{name}': 'cost' should be a number from 1 to 5")
        for key in ("first", "backup", "third", "escalate"):
            if key in r:
                if not isinstance(r[key], str):
                    raise ConfigError(f"route '{name}': '{key}' should be text like 'sonnet medium'")
                try:
                    p = plan(r[key], cfg)
                except ConfigError as e:
                    raise ConfigError(f"route '{name}' {key}: {e}")
                if p is None and key != "backup":
                    raise ConfigError(f"route '{name}': {key} can't be 'stop'")
        if "third" in r:
            if r["backup"] == "stop":
                raise ConfigError(f"route '{name}': a route whose backup is 'stop' never switches models, so it can't have a 'third'")
            if plan(r["third"], cfg)["tool"] in (plan(r["first"], cfg)["tool"], plan(r["backup"], cfg)["tool"]):
                raise ConfigError(f"route '{name}': 'third' should use a different tool from 'first' and 'backup'. "
                                  "It's only used when both of those are out, so it would be out too")
        if r.get("balance", "no") not in BALANCE:
            raise ConfigError(f"route '{name}': 'balance' should be \"yes\", \"no\" or \"ask\"")
    for key in ("default_route", "sensitive_route"):
        if cfg.get(key) not in routes:
            raise ConfigError(f"{key} '{cfg.get(key)}' is not a route")
    for who, like in (("sorter", '{"first": "gpt-6-luna low", "backup": "haiku low"}'), ("chat", '{"first": "sonnet medium", "backup": "gpt-6.2-sol medium"}')):
        pair = cfg.get(who)
        if not isinstance(pair, dict) or not all(isinstance(pair.get(k), str) for k in ("first", "backup")):
            raise ConfigError(f"'{who}' needs a 'first' and a 'backup' plan, like {like}")
        for key in ("first", "backup"):
            try:
                p = plan(pair[key], cfg)
                if p is None:
                    raise ConfigError("can't be 'stop'")
                if p["tool"] == "grok":
                    raise ConfigError(f"Grok can't be the {who}. Use a Claude or Codex model")
                if p["tool"] == "ollama" and who != "chat":
                    raise ConfigError(f"Ollama can't be the {who}. Use a Claude or Codex model")
            except ConfigError as e:
                raise ConfigError(f"{who} {key}: {e}")
    if cfg.get("simple_chat") is not None:
        try:
            simple = plan(cfg["simple_chat"], cfg)
        except ConfigError as e:
            raise ConfigError(f"simple_chat: {e}")
        if not simple or simple["tool"] != "ollama":
            raise ConfigError("'simple_chat' should be an Ollama plan like 'ollama:local default' or null")
    if not isinstance(cfg.get("refuse"), list):
        raise ConfigError("'refuse' should be a list of rules")
    for i, rule in enumerate(cfg["refuse"], 1):
        name = rule.get("name", f"number {i}") if isinstance(rule, dict) else f"number {i}"
        for key in ("name", "pattern", "command"):
            if not (isinstance(rule, dict) and isinstance(rule.get(key), str)):
                raise ConfigError(f"refuse rule '{name}' is missing '{key}'")
        _regex(rule["pattern"], f"refuse rule '{name}': its pattern")
    _regex(cfg.get("test_command_pattern"), "test_command_pattern")
    n = cfg.get("failed_checks_before_escalate")
    if isinstance(n, bool) or not isinstance(n, int) or n < 1:
        raise ConfigError("'failed_checks_before_escalate' should be a whole number, 1 or more")
    validate_areas(cfg.get("areas"))
    if not isinstance(cfg.get("expected_claude_models", {}), dict):
        raise ConfigError("'expected_claude_models' should be an object")
    validate_balance(cfg.get("balance"), cfg)
    validate_chat_size(cfg.get("chat_size"))
    validate_savings(cfg.get("savings"))
    validate_review(cfg.get("review"), cfg)
    validate_trial(cfg)
    validate_upload_destinations(cfg.get("upload_destinations", []))
    orange, red = cfg.get("dashboard_orange_from"), cfg.get("dashboard_red_from")
    for key, n in (("dashboard_orange_from", orange), ("dashboard_red_from", red)):
        if isinstance(n, bool) or not isinstance(n, (int, float)) or not 0 <= n <= 100:
            raise ConfigError(f"'{key}' should be a percent from 0 to 100")
    if orange > red:
        raise ConfigError("'dashboard_orange_from' should be no more than 'dashboard_red_from'")
    if not isinstance(cfg.get("claude_strict_mcp"), bool):
        raise ConfigError("'claude_strict_mcp' should be true or false")
    for key in ("translation_script", "codex_cant_run"):
        if cfg.get(key) is not None and not isinstance(cfg[key], str):
            raise ConfigError(f"'{key}' should be text or null")


def trial_window(settings):
    """The two UTC instants. Never infer a start from when a project was opened."""
    start = settings.get("starts_at")
    if isinstance(start, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)", start):
        try:
            at = datetime.fromisoformat(start.replace("Z", "+00:00"))
            return at, at + timedelta(days=30)
        except (ValueError, OverflowError):
            pass
    raise ConfigError("qwen_trial 'starts_at' needs a UTC timestamp like '2026-12-31T00:00:00Z'")


def trial_path(path):
    """Literal relative names only. The edit tool must still check the filesystem at use time."""
    if not isinstance(path, str) or not path.isprintable() or any(c in path for c in r"\:*?[]{}"):
        return False
    return all(part and part == part.strip() and not part.startswith((".", "~"))
               for part in path.removesuffix("/").split("/"))


def validate_trial(cfg):
    settings = cfg.get("qwen_trial")
    if settings is None:
        return
    needed = {"starts_at", "writing_paths", "frontend_paths"}
    switches = {"sampled_review", "quick_repair"}
    if not isinstance(settings, dict) or not needed <= set(settings) <= needed | set(TRIAL_PATHS.values()) | switches:
        raise ConfigError("'qwen_trial' should be null or an object with starts_at, writing_paths and frontend_paths, "
                          "and if you like bulk_paths, code_paths, sampled_review and quick_repair")
    trial_window(settings)
    for key in switches:
        if not isinstance(settings.get(key, False), bool):
            raise ConfigError(f"qwen_trial '{key}' should be true or false")
    for key in dict.fromkeys(TRIAL_PATHS.values()):
        paths = settings.get(key, [])
        if not isinstance(paths, list) or not all(trial_path(p) for p in paths):
            raise ConfigError(f"qwen_trial '{key}' needs a list of literal files or folders inside the project")
    # Any route can receive work that must stay hosted. Escalation isn't a starting choice.
    if not hosted_slots(cfg, cfg["chat"], ("first", "backup")):
        raise ConfigError("qwen_trial needs a hosted chat choice")
    for name, route in cfg["routes"].items():
        if not hosted_slots(cfg, route):
            raise ConfigError(f"qwen_trial needs a hosted worker choice for route '{name}'")


def hosted_slots(cfg, choices, slots=("first", "backup", "third")):
    """Configured order only. Provider switches and limits are checked at dispatch."""
    return [key for key in slots if (p := plan(choices.get(key), cfg)) and p["tool"] != "ollama"]


def validate_balance(b, cfg):
    if not isinstance(b, dict):
        raise ConfigError("'balance' should be an object")
    if not isinstance(b.get("on"), bool):
        raise ConfigError("balance 'on' should be true or false")
    b.setdefault("max_gap", DEFAULT_MAX_GAP)
    for key in BALANCE_NUMBERS:
        n = b.get(key)
        if isinstance(n, bool) or not isinstance(n, (int, float)) or not 0 <= n < float("inf"):
            raise ConfigError(f"balance '{key}' should be a number, 0 or more")
    try:
        check = plan(b.get("claude_check"), cfg) if isinstance(b.get("claude_check"), str) else None
    except ConfigError as e:
        raise ConfigError(f"balance claude_check: {e}")
    if not check or check["tool"] != "claude":
        raise ConfigError("balance 'claude_check' should be a Claude model and an effort, like 'haiku low'")


def validate_chat_size(c):
    if not isinstance(c, dict):
        raise ConfigError("'chat_size' should be an object")
    for key in (*CHAT_SIZES, "away_minutes"):
        n = c.get(key)
        if isinstance(n, bool) or not isinstance(n, (int, float)) or n <= 0:
            raise ConfigError(f"chat_size '{key}' should be a number above 0")
    for low, high in zip(CHAT_SIZES, CHAT_SIZES[1:]):
        if c[low] > c[high]:
            raise ConfigError(f"chat_size '{low}' should be no more than '{high}'")


def validate_savings(s):
    if not isinstance(s, dict):
        raise ConfigError("'savings' should be an object")
    for key in s:
        if key not in SAVINGS:
            raise ConfigError(f"savings '{key}' isn't a setting. Use {', '.join(SAVINGS)}")
    for key in SAVINGS:
        if not isinstance(s.get(key), bool):
            raise ConfigError(f"savings '{key}' should be true or false")


def validate_review(r, cfg):
    if not isinstance(r, dict):
        raise ConfigError("'review' should be an object")
    for key in r:
        if key not in REVIEW:
            raise ConfigError(f"review '{key}' isn't a setting. Use {', '.join(REVIEW)}")
    if not isinstance(r.get("on"), bool):
        raise ConfigError("review 'on' should be true or false")
    for company, like in (("codex", "gpt-6.2-sol medium"), ("claude", "sonnet medium")):
        try:
            p = plan(r.get(company), cfg) if isinstance(r.get(company), str) else None
        except ConfigError as e:
            raise ConfigError(f"review {company}: {e}")
        if not p or p["tool"] != company or p["effort"] not in ("low", "medium"):
            raise ConfigError(f"review '{company}' should be a {company.title()} model with effort low or medium, like '{like}'")
    for key in ("on_for", "off_for"):
        if not (isinstance(r.get(key), list) and all(isinstance(x, str) for x in r[key])):
            raise ConfigError(f"review '{key}' should be a list of route names")
    both = sorted(set(r["on_for"]) & set(r["off_for"]))
    if both:
        raise ConfigError(f"review: '{both[0]}' is in both 'on_for' and 'off_for'")


def validate_local_model(local):
    if not isinstance(local, dict):
        raise ConfigError("'local_model' should be an object")
    for key in local:
        if key not in LOCAL_KEYS:
            raise ConfigError(f"local_model '{key}' isn't a setting. Use {', '.join(LOCAL_KEYS)}")
    for key in LOCAL_KEYS:
        if key not in local:
            raise ConfigError(f"local_model is missing '{key}'")
    if not _local_name(local["name"]):
        raise ConfigError("local_model 'name' should be an installed Ollama model's name, of at most 128 characters")
    for key, low, high in (("context", 8192, 1048576), ("timeout", 1, 900)):
        n = local[key]
        if isinstance(n, bool) or not isinstance(n, int) or not low <= n <= high:
            raise ConfigError(f"local_model '{key}' should be a whole number from {low} to {high}")
    thinking = local["thinking"]
    if not (thinking is None or isinstance(thinking, bool)
            or isinstance(thinking, str) and re.fullmatch(r"[a-z]+", thinking)):
        raise ConfigError("local_model 'thinking' should be null, true, false or one lowercase word")


def validate_areas(areas):
    if not isinstance(areas, dict):
        raise ConfigError("'areas' should be an object, like {\"invites\": {\"files\": [\"src/invites/\"]}}")
    for name, a in areas.items():
        if not name.strip():
            raise ConfigError("an area needs a name")
        if not isinstance(a, dict):
            raise ConfigError(f"area '{name}' should be an object")
        unknown = sorted(set(a) - {"about", "words", "files", "tests", "note"})
        if unknown:
            raise ConfigError(f"area '{name}': '{unknown[0]}' isn't a setting. Use about, words, files, tests or note")
        for key in ("words", "files", "tests"):
            if not (isinstance(a.get(key, []), list) and all(isinstance(x, str) and x.strip() for x in a.get(key, []))):
                raise ConfigError(f"area '{name}': '{key}' should be a list of text")
        if not a.get("files"):
            raise ConfigError(f"area '{name}' needs 'files': the folders or files to start in")
        for f in a["files"]:
            if Path(f).is_absolute() or ".." in Path(f).parts:
                raise ConfigError(f"area '{name}': '{f}' should be a path inside the project")
        for key in ("about", "note"):
            if not isinstance(a.get(key, ""), str):
                raise ConfigError(f"area '{name}': '{key}' should be text")


def upload_destination(cfg, address):
    """The upload_destinations entry with the longest prefix that address starts with, or None."""
    matches = [d for d in cfg.get("upload_destinations", []) if address.startswith(d["prefix"])]
    return max(matches, key=lambda d: len(d["prefix"]), default=None)


def validate_upload_destinations(destinations):
    if not isinstance(destinations, list):
        raise ConfigError("'upload_destinations' should be a list of objects with 'prefix' and 'public_address'")
    seen = set()
    for i, entry in enumerate(destinations, 1):
        what = f"upload_destinations number {i}"
        if not isinstance(entry, dict):
            raise ConfigError(f"{what} should be an object with 'prefix' and 'public_address'")
        for key in UPLOAD_KEYS:
            if key not in entry:
                raise ConfigError(f"{what} is missing '{key}'")
        unknown = sorted(set(entry) - set(UPLOAD_KEYS) - {"cache_control"})
        if unknown:
            raise ConfigError(f"{what}: {unknown[0]!r} isn't a setting. Use {' and '.join(UPLOAD_KEYS)}, and if you like cache_control")
        cache = entry.get("cache_control", "public")
        if not isinstance(cache, str) or not CACHE_CONTROL.fullmatch(cache):
            raise ConfigError(f"{what}: 'cache_control' should be text like 'public, max-age=86400'")
        _s3_prefix(entry["prefix"], f"{what}: 'prefix'")
        _public_address(entry["public_address"], f"{what}: 'public_address'")
        if entry["prefix"] in seen:
            raise ConfigError(f"{what}: the prefix {entry['prefix']!r} is listed twice")
        seen.add(entry["prefix"])


def _s3_prefix(prefix, what):
    if not isinstance(prefix, str) or not prefix.startswith("s3://"):
        raise ConfigError(f"{what} should be text like 's3://bucket/' or 's3://bucket/folder/'")
    if not prefix.endswith("/"):
        raise ConfigError(f"{what} should end in '/'")
    bucket, *folders = prefix.removeprefix("s3://")[:-1].split("/")
    if not BUCKET_NAME.fullmatch(bucket):
        raise ConfigError(f"{what} has {bucket!r}, which isn't a bucket name: use 3 to 63 lowercase letters, "
                          "digits, dots and hyphens, starting and ending with a letter or digit, and no "
                          "prefix or ending that AWS reserves, like 'xn--'")
    for part in folders:
        if not FOLDER_PART.fullmatch(part):
            raise ConfigError(f"{what} has the folder {part!r}: folder names use only A-Z a-z 0-9 . _ - "
                              "and don't start with '.' or '-'")


def _public_address(address, what):
    if not isinstance(address, str):
        raise ConfigError(f"{what} should be text like 'https://example.com/folder/'")
    if any(c.isspace() or not c.isprintable() for c in address):
        raise ConfigError(f"{what} can't have spaces or control characters")
    if not address.startswith("https://"):
        raise ConfigError(f"{what} should start with 'https://'")
    if "?" in address or "#" in address:
        raise ConfigError(f"{what} can't have a query ('?') or a fragment ('#')")
    try:
        parts = urlsplit(address)
        host, _ = parts.hostname, parts.port  # reading the port checks it
    except ValueError:
        raise ConfigError(f"{what} isn't a valid address")
    if "@" in parts.netloc:
        raise ConfigError(f"{what} can't have a user name or password")
    if not host:
        raise ConfigError(f"{what} needs a host, like 'https://example.com/'")
    match = URL_HOST.fullmatch(parts.netloc)
    try:
        if match and match["ipv6"]:
            ipaddress.IPv6Address(match["ipv6"])
    except ValueError:
        match = None
    if not match:
        raise ConfigError(f"{what} has a host that isn't valid: use a name like 'example.com', or an IP address")
    if not address.endswith("/"):
        raise ConfigError(f"{what} should end in '/'")


def _regex(pattern, what):
    if not isinstance(pattern, str):
        raise ConfigError(f"{what} should be text")
    try:
        re.compile(pattern)
    except re.error as e:
        raise ConfigError(f"{what} isn't a valid regular expression ({e})")


def _read(path):
    try:
        data = json.loads(Path(path).read_text())
    except json.JSONDecodeError as e:
        raise ConfigError(f"{path} is not valid JSON: {e}")
    except OSError as e:
        raise ConfigError(f"can't read {path}: {e.strerror}")
    if not isinstance(data, dict):
        raise ConfigError(f"{path} should hold a JSON object, like the one in baton.example.json")
    return data
