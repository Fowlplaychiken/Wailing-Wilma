"""Load and validate Wilma help question types and knowledge packs (card A-25).

Packs are versioned data: where, what and how, in our own words, with a source,
licence and retrieval date for every entry. They never hold a key, key name or
scan code; keys always come from the player's own bindings. "unknown" is an
accepted value for every text field, a missing build and an unknown boolean.

BORROW: the field contract mirrors schemas/wilma-help-pack.schema.json (the
JSON Schema style of schemas/v1); the build string shape is the canonical
`sc-alpha-4.10 (4.10.2)` form from adapters/bindings/discover.py. Validation is
plain Python because the Wilma package is standalone and ships no third-party
validator. tests/wilma/test_help_packs.py checks both stay in step.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

SCHEMA_VERSION = 1
UNKNOWN = "unknown"
SCREEN_KINDS = frozenset({
    "cockpit", "seat_surround", "helmet_hud", "mobiglas_app", "mfd_page", "on_foot", "vehicle",
})
SEVERITIES = frozenset({"info", "caution", "warning", "critical", UNKNOWN})
NEEDS_CAPTURE = frozenset({"required", "optional", "never"})
ANSWER_LENGTHS = frozenset({"one_sentence", "steps"})
BuildStatus = Literal["current", "older_build", "newer_build", "build_unknown"]

_MAX_TEXT = 500
_MAX_ITEMS = 200
_MAX_PACK_BYTES = 512 * 1024
_ID = re.compile(r"[a-z0-9][a-z0-9_.-]{0,79}\Z")
_ACTION_ID = re.compile(r"[a-z0-9_]{1,80}/[a-z0-9_]{1,120}\Z")
_VERSION = re.compile(r"[0-9]+(?:\.[0-9]+){1,3}\Z")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
_CANONICAL_BUILD = re.compile(r"\(([0-9]+(?:\.[0-9]+){1,3})\)\s*\Z")
_FORBIDDEN_FIELDS = frozenset({
    "key", "keys", "keybind", "keybinds", "keybinding", "keybindings", "binding", "bindings",
    "hotkey", "hotkeys", "scancode", "scan_code", "input",
})
# A pack names game actions (action_ids), never the input that triggers them.
_KEY_PATTERNS = (
    re.compile(r"\b(?:kb|js|gp|mo)[0-9]+_[a-z0-9_]+", re.IGNORECASE),
    re.compile(r"\bmouse ?[0-9]\b", re.IGNORECASE),
    re.compile(r"\bscan ?codes?\b|\b0x[0-9a-f]{2,}\b|\bnp_[0-9]\b|\bnumpad\b", re.IGNORECASE),
    re.compile(r"\b(?:[Pp]ress|[Hh]old|[Tt]ap|[Hh]it|[Pp]ush)(?: and hold)?\s+(?:the\s+)?[A-Z0-9]\b(?![\w'])"),
    re.compile(
        r"\b(?:press|hold|tap|hit|push)(?: and hold)?\s+(?:the\s+)?(?:left\s+|right\s+)?"
        r"(?:f[0-9]{1,2}|alt|ctrl|control|shift|space ?bar|space|tab|enter|return|esc|escape|"
        r"backspace|caps ?lock|page ?up|page ?down|insert|delete|home|end)\b",
        re.IGNORECASE),
    re.compile(r"\bthe\s+[A-Z0-9]\s+key\b"),
    re.compile(r"\b(?:f[0-9]{1,2}|alt|ctrl|shift|space ?bar|tab|enter|esc|backspace)\s+key\b",
               re.IGNORECASE),
)


class PackError(ValueError):
    """A help pack or question-type file failed validation."""


def _fail(where: str, why: str) -> PackError:
    return PackError(f"{where}: {why}")


def _object(value: Any, where: str, required: set[str], optional: set[str] = frozenset()) -> dict:
    if not isinstance(value, dict):
        raise _fail(where, "must be an object")
    for name in value:
        if str(name).casefold() in _FORBIDDEN_FIELDS:
            raise _fail(where, f"field {name!r} would hold a key; packs never hold keys")
    missing = required - value.keys()
    if missing:
        raise _fail(where, "missing " + ", ".join(sorted(missing)))
    extra = value.keys() - required - optional
    if extra:
        raise _fail(where, "unexpected " + ", ".join(sorted(map(str, extra))))
    return value


def _text(value: Any, where: str) -> str:
    if type(value) is not str or not value.strip() or len(value) > _MAX_TEXT:
        raise _fail(where, f"must be nonblank text of at most {_MAX_TEXT} characters or 'unknown'")
    return value


def _texts(value: Any, where: str) -> list[str]:
    if not isinstance(value, list) or len(value) > _MAX_ITEMS:
        raise _fail(where, "must be a list")
    return [_text(item, f"{where}[{index}]") for index, item in enumerate(value)]


def _identifier(value: Any, where: str) -> str:
    if type(value) is not str or _ID.fullmatch(value) is None:
        raise _fail(where, "must be a lower-case identifier")
    return value


def _action_ids(value: Any, where: str) -> list[str]:
    if not isinstance(value, list) or len(value) > _MAX_ITEMS:
        raise _fail(where, "must be a list of game action ids")
    for index, item in enumerate(value):
        if type(item) is not str or _ACTION_ID.fullmatch(item) is None:
            raise _fail(f"{where}[{index}]", "must be an actionmap/action id such as "
                        "spaceship_power/v_power_toggle")
    return value


def _flag(value: Any, where: str) -> bool | str:
    if type(value) is bool or value == UNKNOWN:
        return value
    raise _fail(where, "must be true, false or 'unknown'")


def _version_or_unknown(value: Any, where: str) -> str:
    if value == UNKNOWN or (type(value) is str and _VERSION.fullmatch(value)):
        return value
    raise _fail(where, "must be a dotted game version such as 4.10.3 or 'unknown'")


def _date_or_unknown(value: Any, where: str) -> str:
    if value == UNKNOWN or (type(value) is str and _DATE.fullmatch(value)):
        return value
    raise _fail(where, "must be an ISO date (YYYY-MM-DD) or 'unknown'")


def _no_keys(value: Any, where: str) -> None:
    if isinstance(value, dict):
        for name, item in value.items():
            if name != "url":
                _no_keys(item, f"{where}.{name}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _no_keys(item, f"{where}[{index}]")
    elif type(value) is str:
        for pattern in _KEY_PATTERNS:
            found = pattern.search(value)
            if found:
                raise _fail(where, f"names a key or input ({found.group(0)!r}); "
                                   "packs hold action ids, keys come from the player's bindings")


def _entry(value: Any, where: str, source_ids: set[str]) -> dict:
    if not isinstance(value, dict):
        raise _fail(where, "must be an object")
    kind = value.get("kind")
    common = {"kind", "source_ids"}
    if kind == "control":
        _object(value, where, common | {"name", "action_ids", "location_text", "visual_cues",
                                        "physical"})
        _text(value["name"], where + ".name")
        _action_ids(value["action_ids"], where + ".action_ids")
        _text(value["location_text"], where + ".location_text")
        _texts(value["visual_cues"], where + ".visual_cues")
        _flag(value["physical"], where + ".physical")
    elif kind == "symbol":
        _object(value, where, common | {"label", "meaning", "severity", "what_to_do",
                                        "related_warning_category"})
        for name in ("label", "meaning", "what_to_do", "related_warning_category"):
            _text(value[name], f"{where}.{name}")
        if value["severity"] not in SEVERITIES:
            raise _fail(where + ".severity", "must be one of " + ", ".join(sorted(SEVERITIES)))
    elif kind == "page":
        _object(value, where, common | {"page_id", "purpose", "fields", "controls"})
        _identifier(value["page_id"], where + ".page_id")
        _text(value["purpose"], where + ".purpose")
        _texts(value["fields"], where + ".fields")
        _texts(value["controls"], where + ".controls")
    elif kind == "task":
        _object(value, where, common | {"task_id", "steps", "prerequisites"})
        _identifier(value["task_id"], where + ".task_id")
        steps = value["steps"]
        if not isinstance(steps, list) or not steps or len(steps) > _MAX_ITEMS:
            raise _fail(where + ".steps", "must be a nonempty list")
        for index, step in enumerate(steps):
            at = f"{where}.steps[{index}]"
            _object(step, at, {"text", "action_ids"}, {"done_cue"})
            _text(step["text"], at + ".text")
            _action_ids(step["action_ids"], at + ".action_ids")
            if "done_cue" in step:
                _text(step["done_cue"], at + ".done_cue")
        _texts(value["prerequisites"], where + ".prerequisites")
    elif kind == "stuck":
        _object(value, where, common | {"symptom", "likely_causes", "checks"})
        _text(value["symptom"], where + ".symptom")
        _texts(value["likely_causes"], where + ".likely_causes")
        _texts(value["checks"], where + ".checks")
    else:
        raise _fail(where + ".kind", "must be control, symbol, page, task or stuck")
    cited = value["source_ids"]
    if not isinstance(cited, list) or not cited:
        raise _fail(where + ".source_ids", "every entry cites at least one source")
    for index, item in enumerate(cited):
        if item not in source_ids:
            raise _fail(f"{where}.source_ids[{index}]", f"cites unlisted source {item!r}")
    return value


def validate_pack(document: Any) -> dict:
    """Return the pack unchanged, or raise PackError naming the first problem."""
    pack = _object(document, "pack", {"schema_version", "pack_id", "scope", "game_build",
                                      "entries", "sources", "reviewed"})
    if pack["schema_version"] != SCHEMA_VERSION:
        raise _fail("pack.schema_version", f"must be {SCHEMA_VERSION}")
    _identifier(pack["pack_id"], "pack.pack_id")
    scope = _object(pack["scope"], "pack.scope", {"screen_kind"}, {"manufacturer", "ship", "seat"})
    if scope["screen_kind"] not in SCREEN_KINDS:
        raise _fail("pack.scope.screen_kind", "must be one of " + ", ".join(sorted(SCREEN_KINDS)))
    for name in ("manufacturer", "ship", "seat"):
        if name in scope:
            _text(scope[name], "pack.scope." + name)
    build = _object(pack["game_build"], "pack.game_build", {"min", "observed_on"}, {"max"})
    for name in ("min", "observed_on", "max"):
        if name in build:
            _version_or_unknown(build[name], "pack.game_build." + name)
    if (build["min"] != UNKNOWN and build.get("max", UNKNOWN) != UNKNOWN
            and _version(build["max"]) < _version(build["min"])):
        raise _fail("pack.game_build", "max is older than min")
    sources = pack["sources"]
    if not isinstance(sources, list) or not sources or len(sources) > _MAX_ITEMS:
        raise _fail("pack.sources", "must be a nonempty list")
    ids: set[str] = set()
    for index, source in enumerate(sources):
        at = f"pack.sources[{index}]"
        _object(source, at, {"id", "url", "licence", "retrieved"}, {"title"})
        if _identifier(source["id"], at + ".id") in ids:
            raise _fail(at + ".id", "duplicate source id")
        ids.add(source["id"])
        url = source["url"]
        if (type(url) is not str or len(url) > 1000 or not url.strip()
                or not (url.startswith("https://") or not re.match(r"[a-z][a-z0-9+.-]*:", url))):
            raise _fail(at + ".url", "must be an https URL or a repository-relative path")
        _text(source["licence"], at + ".licence")
        _date_or_unknown(source["retrieved"], at + ".retrieved")
        if "title" in source:
            _text(source["title"], at + ".title")
    entries = pack["entries"]
    if not isinstance(entries, list) or not entries or len(entries) > 2000:
        raise _fail("pack.entries", "must be a nonempty list")
    for index, entry in enumerate(entries):
        _entry(entry, f"pack.entries[{index}]", ids)
    reviewed = _object(pack["reviewed"], "pack.reviewed", {"by", "date"})
    _text(reviewed["by"], "pack.reviewed.by")
    _date_or_unknown(reviewed["date"], "pack.reviewed.date")
    _no_keys(pack, "pack")
    return pack


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split("."))


def parse_build(game_build: str | None) -> tuple[int, ...] | None:
    """Return the dotted version from `sc-alpha-4.10 (4.10.2)` or `4.10.2`, else None."""
    if type(game_build) is not str:
        return None
    text = game_build.strip()
    found = _CANONICAL_BUILD.search(text)
    if found:
        return _version(found.group(1))
    return _version(text) if _VERSION.fullmatch(text) else None


@dataclass(frozen=True, slots=True)
class Pack:
    pack_id: str
    scope: Mapping[str, str]
    game_build: Mapping[str, str]
    entries: tuple[Mapping[str, Any], ...]
    sources: Mapping[str, Mapping[str, str]]
    reviewed: Mapping[str, str]
    path: str


@dataclass(frozen=True, slots=True)
class SelectedPack:
    pack: Pack
    build_status: BuildStatus


@dataclass(frozen=True, slots=True)
class PackSet:
    packs: tuple[Pack, ...]
    game_build: tuple[int, ...] | None

    def status(self, pack: Pack) -> BuildStatus:
        low, high = pack.game_build["min"], pack.game_build.get("max", UNKNOWN)
        if self.game_build is None or low == UNKNOWN:
            return "build_unknown"
        if self.game_build < _version(low):
            return "newer_build"
        if high != UNKNOWN and self.game_build > _version(high):
            return "older_build"
        return "current"

    def select(self, scope: Mapping[str, str | None]) -> list[SelectedPack]:
        """Return matching packs, most specific first, each with its build status.

        A pack field that is set must equal the asked field; a ship pack is not
        offered when the ship is unknown. An unset pack field is generic.
        """
        wanted = {name: str(value).casefold() for name, value in scope.items()
                  if value is not None and str(value).strip()}
        ranked = []
        for pack in self.packs:
            asked_kind = wanted.get("screen_kind")
            if asked_kind is not None and pack.scope["screen_kind"] != asked_kind:
                continue
            specific = 0
            for name in ("manufacturer", "ship", "seat"):
                if name in pack.scope:
                    if wanted.get(name) != pack.scope[name].casefold():
                        break
                    specific += 1
            else:
                ranked.append((-specific, pack.pack_id, pack))
        ranked.sort(key=lambda row: row[:2])
        return [SelectedPack(pack, self.status(pack)) for _, _, pack in ranked]


def _dotted(build: tuple[int, ...]) -> str:
    return ".".join(str(part) for part in build)


def build_note(selected: SelectedPack, game_build: tuple[int, ...] | None) -> str | None:
    """Spoken note for an answer built from a pack that may not fit the running game.

    None when the pack's build range covers the running game (card A-33). Every
    answer built from any other pack carries the note, whatever the question.
    """
    status = selected.build_status
    if status == "current":
        return None
    pack_build = selected.pack.game_build
    if status == "older_build":
        return (f"This was right for {pack_build['max']}; your game is "
                f"{_dotted(game_build) if game_build else 'newer'}, so it may have changed.")
    if status == "newer_build":
        return (f"This was written for game {pack_build['min']} or newer; "
                "your game is older, so it may not apply.")
    if game_build is None:
        return "I don't know your game build, so this may be out of date."
    return "I can't tell which game build this was written for, so it may be out of date."


def with_build_note(spoken: str, selected: SelectedPack,
                    game_build: tuple[int, ...] | None) -> str:
    """Append the build note, if any, to a spoken answer."""
    note = build_note(selected, game_build)
    return spoken if note is None else f"{spoken} {note}"


MISMATCH_KINDS = frozenset({"label_not_found", "page_unknown"})
_ENTRY_NAME = {"control": "name", "symbol": "label", "page": "page_id", "task": "task_id",
               "stuck": "symptom"}


def entry_key(entry: Mapping[str, Any]) -> str:
    """The identity of a pack entry: its name, label, page id, task id or symptom."""
    field = _ENTRY_NAME.get(entry.get("kind"))
    if field is None or type(entry.get(field)) is not str:
        raise _fail("entry", "has no identity field")
    return f"{entry['kind']}:{entry[field]}"


class MismatchLog:
    """Local, count-only record of screen mismatches against a pack (card A-33).

    Rows are `{pack_id, entry_id, game_build, kind, count}`. No frame, crop or
    text read from the screen is kept. The caller supplies the file path.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS mismatch (pack_id TEXT NOT NULL, entry_id TEXT NOT NULL,"
            " game_build TEXT NOT NULL, kind TEXT NOT NULL, count INTEGER NOT NULL,"
            " PRIMARY KEY (pack_id, entry_id, game_build, kind))")
        return conn

    def record(self, pack_id: str, entry_id: str, game_build: str, kind: str) -> None:
        if kind not in MISMATCH_KINDS:
            raise _fail("mismatch", "kind must be label_not_found or page_unknown")
        if not all(type(v) is str and v.strip() for v in (pack_id, entry_id, game_build)):
            raise _fail("mismatch", "pack_id, entry_id and game_build are required text")
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO mismatch VALUES (?, ?, ?, ?, 1) ON CONFLICT(pack_id, entry_id,"
                " game_build, kind) DO UPDATE SET count = count + 1",
                (pack_id, entry_id, game_build, kind))

    def counts(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT pack_id, entry_id, game_build, kind, count FROM mismatch"
                " ORDER BY pack_id, entry_id, game_build, kind").fetchall()
        return [dict(zip(("pack_id", "entry_id", "game_build", "kind", "count"), row, strict=True))
                for row in rows]


def load_packs(root: str | Path | None = None, game_build: str | None = None) -> PackSet:
    """Load and validate every `*.json` pack under root; any invalid pack is refused."""
    folder = Path(root) if root is not None else Path(__file__).with_name("help_packs")
    packs = []
    seen: set[str] = set()
    for path in sorted(folder.glob("*.json")):
        raw = path.read_bytes()
        if len(raw) > _MAX_PACK_BYTES:
            raise _fail(path.name, "pack exceeds size limit")
        try:
            document = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as error:
            raise _fail(path.name, "is not UTF-8 JSON") from error
        try:
            validate_pack(document)
        except PackError as error:
            raise _fail(path.name, str(error)) from error
        if document["pack_id"] in seen:
            raise _fail(path.name, "duplicate pack_id " + document["pack_id"])
        seen.add(document["pack_id"])
        packs.append(Pack(
            document["pack_id"], dict(document["scope"]), dict(document["game_build"]),
            tuple(document["entries"]), {row["id"]: dict(row) for row in document["sources"]},
            dict(document["reviewed"]), path.name,
        ))
    return PackSet(tuple(packs), parse_build(game_build))


def load_intents(path: str | Path | None = None) -> dict[str, dict]:
    """Load the question types, keyed by intent id, refusing a malformed file."""
    source = Path(path) if path is not None else Path(__file__).with_name("help_intents.json")
    document = _object(json.loads(source.read_text(encoding="utf-8")), "intents",
                       {"schema_version", "source", "intents"})
    if document["schema_version"] != SCHEMA_VERSION:
        raise _fail("intents.schema_version", f"must be {SCHEMA_VERSION}")
    found: dict[str, dict] = {}
    for index, row in enumerate(document["intents"]):
        at = f"intents[{index}]"
        _object(row, at, {"id", "description", "phrasings", "slots", "needs_capture",
                          "default_length"})
        if _identifier(row["id"], at + ".id") in found:
            raise _fail(at + ".id", "duplicate intent")
        _text(row["description"], at + ".description")
        if len(_texts(row["phrasings"], at + ".phrasings")) < 5:
            raise _fail(at + ".phrasings", "needs at least 5 example phrasings")
        for slot_index, slot in enumerate(row["slots"]):
            _identifier(slot, f"{at}.slots[{slot_index}]")
        if row["needs_capture"] not in NEEDS_CAPTURE:
            raise _fail(at + ".needs_capture", "must be required, optional or never")
        if row["default_length"] not in ANSWER_LENGTHS:
            raise _fail(at + ".default_length", "must be one_sentence or steps")
        found[row["id"]] = row
    return found
