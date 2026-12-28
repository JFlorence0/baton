"""Settings: baton's shipped example config, with the project's .baton.json laid on top."""
import difflib
import json
import os
import re
from pathlib import Path

BATON_DIR = Path(__file__).resolve().parent.parent
EXAMPLE = BATON_DIR / "baton.example.json"
PROJECT_FILE = ".baton.json"
EFFORTS = {"low", "medium", "high", "xhigh", "max"}  # the same for Claude and Codex
GROK_EFFORTS = EFFORTS - {"max"}
MODEL_CHARS = re.compile(r"[a-z0-9][a-z0-9.\-]*", re.I)
BALANCE = ("yes", "no", "ask")  # a route's 'balance' setting; a route without one is 'no'
BALANCE_NUMBERS = ("five_hour_high", "weekly_ahead_of_pace", "weekly_ignore_first_hours", "more_room",
                   "ignore_five_hour_reset_within_minutes", "claude_check_after_minutes")
SAVINGS = ("claude_core_tools", "read_parts", "unsure_hard_lower", "plan_big_chat_work")  # each true or false
CHAT_SIZES = ("tip_from", "warn_over", "firm_over")  # tokens, each no more than the next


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
        cfg.update(own)
        cfg["savings"] = dict(cfg.get("savings") or {}, **savings)
        cfg["balance"] = dict(cfg.get("balance") or {}, **balance)
        cfg["chat_size"] = dict(cfg.get("chat_size") or {}, **chat_size)
        cfg["refuse"] = refuse + cfg["refuse"]
        cfg["source"] = str(own_file)
    validate(cfg)
    cfg["project"] = str(project)  # so what is logged says where it was for
    return cfg


def plan(text, cfg):
    """'opus high' -> {'tool': 'claude', 'model': 'opus', 'effort': 'high'}.  'stop' -> None."""
    if text is None or text == "stop":
        return None
    parts = text.split() if isinstance(text, str) else []
    if len(parts) != 2:
        raise ConfigError(f"'{text}' should be a model and an effort, like 'sonnet medium', or 'stop'")
    model, effort = parts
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
                          f"or a full claude-, gpt- or grok- name{hint}")
    efforts = GROK_EFFORTS if tool == "grok" else EFFORTS
    if effort not in efforts:
        raise ConfigError(f"'{text}': effort must be one of {', '.join(sorted(efforts))}")
    return {"tool": tool, "model": model, "effort": effort}


def known_models(cfg):
    """The aliases, plus every full model name the config uses: what a typo is compared against."""
    named = [cfg[who].get(k) for who in ("sorter", "chat") if isinstance(cfg.get(who), dict) for k in ("first", "backup")]
    routes = cfg.get("routes") if isinstance(cfg.get("routes"), dict) else {}
    for r in routes.values():
        if isinstance(r, dict):
            named += [r.get(k) for k in ("first", "backup", "third", "escalate")]
    full = {t.split()[0] for t in named if isinstance(t, str) and t.split() and t.startswith(("gpt-", "claude-", "grok-"))}
    return list(cfg["claude_models"]) + sorted(full)


def describe(p):
    return "stop and ask you" if p is None else f"{p['model']} {p['effort']} ({p['tool']})"


def validate(cfg):
    """Check every setting baton reads, so bad input is one clear line and never a traceback later."""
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
            except ConfigError as e:
                raise ConfigError(f"{who} {key}: {e}")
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


def validate_balance(b, cfg):
    if not isinstance(b, dict):
        raise ConfigError("'balance' should be an object")
    if not isinstance(b.get("on"), bool):
        raise ConfigError("balance 'on' should be true or false")
    for key in BALANCE_NUMBERS:
        n = b.get(key)
        if isinstance(n, bool) or not isinstance(n, (int, float)) or n < 0:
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
