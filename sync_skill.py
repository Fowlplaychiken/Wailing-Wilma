"""Refresh only the portable modules of an explicitly selected source tree.

For maintainers. Building from the published tree does not require a source
checkout or PyYAML. The public loader, artwork, notices and README stay here.

    python sync_skill.py SOURCE
    python sync_skill.py SOURCE --check
    python -m unittest discover -s tests
    python build.py --out NEW_DIRECTORY_OUTSIDE_CHECKOUT

Review the resulting diff, public links and versioned download before releasing.
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

from build import DEPENDENCIES, DEPENDENCY_FILES, SKILL

PUBLIC_DEFAULTS = {
    "vision_reader": "wingman",
    "vision_reader_model": "",
    "vision_reader_endpoint": "",
    "vision_reader_secret": "",
    "screen_source": "game",
    "start_enabled": False,
}
SOURCE_HOSTS = {
    "github.com", "robertsspaceindustries.com", "support.robertsspaceindustries.com",
    "www.reddit.com", "www.youtube.com",
}


def public_help(name: str, raw: str) -> str:
    data = json.loads(raw)
    if name == "help_intents.json":
        data["source"] = "Wailing Wilma screen help and tutorial questions."
    else:
        data["reviewed"]["by"] = "Wailing Wilma contributors"
        sources = []
        for source in data["sources"]:
            if source["id"] in {"wiki-flight", "wiki-flight-operations", "wiki-engineering"}:
                # These entries have a direct public reference as well.
                continue
            if source["id"] == "qual-ares-fuel":
                source.update(
                    title="Ares Inferno Review | Star Citizen 4.10 4K Gameplay",
                    url="https://www.youtube.com/watch?v=gIcepkB9CFk",
                    licence="Creator recording. Visible labels only.",
                )
            url = urlsplit(source["url"])
            if (url.scheme != "https" or url.netloc not in SOURCE_HOSTS
                    or (url.netloc == "github.com" and not url.path.startswith("/ShipBit/wingman-ai/"))):
                raise ValueError(f"Review the help source in {name}: {source['id']}")
            sources.append(source)
        data["sources"] = sources
        ids = {source["id"] for source in sources}
        for entry in data["entries"]:
            entry["source_ids"] = [ref for ref in entry["source_ids"] if ref in ids]
            if not entry["source_ids"]:
                raise ValueError(f"Missing direct public evidence in {name}")
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def check_module(text: str, name: str) -> None:
    """Flag dependencies that would make the standalone ZIP unusable."""
    allowed = sys.stdlib_module_names | {"PIL", "httpx"}
    facades = {"skills.skill_base", "api.enums", "services.image_generation",
               "services.thread_priority"}
    packaged = {Path(path).stem for path in DEPENDENCY_FILES if path.endswith(".py")}
    for node in ast.walk(ast.parse(text, filename=name)):
        # A public passive skill must never acquire a companion action route.
        if isinstance(node, ast.Constant) and node.value in {
            "wilma_review_adjustment", "sc_review_engineering_change", "engineering_owner_page",
        }:
            raise ValueError(f"Active integration requires removal from {name}")
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "getattr" and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant) and node.args[1].value == "invoke"):
            raise ValueError(f"Action invocation is forbidden in {name}")
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level:
            targets = {node.module} if node.module else {alias.name for alias in node.names}
            if node.level != 1 or not targets.issubset(packaged):
                raise ValueError(f"Review relative import in {name}: {node.lineno}")
            continue
        elif isinstance(node, ast.ImportFrom):
            modules = [node.module]
        else:
            continue
        for module in modules:
            if module.split(".")[0] not in allowed and module not in facades:
                raise ValueError(f"Review new import in {name}: {module}")


def project(source: Path) -> dict[Path, str]:
    import yaml

    source = source.resolve(strict=True)

    def read(relative: str) -> str:
        path = source / relative
        if path.resolve(strict=True) != path or not path.is_file() or path.stat().st_size > 2**21:
            raise ValueError(f"Invalid source file: {relative}")
        return path.read_text(encoding="utf-8")

    config = read("default_config.yaml")
    manifest = yaml.safe_load(config)
    if (manifest["name"] != "WailingWilma" or manifest["api_version"] != 3
            or not re.fullmatch(r"\d+\.\d+\.\d+", manifest["version"])
            or manifest["module"] != "integrations.wingman_wilma.main"):
        raise ValueError("Expected a v3 Wilma source folder, not a profile or installation")
    properties = {row["id"]: row.get("value") for row in manifest["custom_properties"]}
    if (len(properties) != len(manifest["custom_properties"])
            or any(properties.get(key) != value for key, value in PUBLIC_DEFAULTS.items())
            or any(type(v) not in (bool, int, float) and k not in PUBLIC_DEFAULTS
                   for k, v in properties.items())):
        raise ValueError("Review new settings or non-default reader configuration")
    config, count = re.subn(
        r"(?m)^module: integrations\.wingman_wilma\.main$", "module: skills.wailing_wilma.main", config
    )
    if count != 1:
        raise ValueError("Expected one module declaration")
    files = {SKILL / "default_config.yaml": config}
    for name in DEPENDENCY_FILES:
        if name == "__init__.py":
            continue
        text = read("main.py" if name == "skill.py" else name)
        if name.endswith(".json"):
            text = public_help(name, text)
        else:
            check_module(text, name)
        files[SKILL / DEPENDENCIES / name] = text
    return files


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Reviewed Wilma source folder")
    parser.add_argument("--check", action="store_true", help="Report drift without writing")
    args = parser.parse_args()
    files = project(args.source)
    changed = [path for path, text in files.items()
               if not path.is_file() or path.read_text(encoding="utf-8") != text]
    for path in changed:
        print(path.relative_to(SKILL))
        if not args.check:
            if path.resolve() != path or SKILL.resolve() not in path.parents:
                raise ValueError("Output must stay inside the public skill")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(files[path], encoding="utf-8", newline="\n")
    print(f"{len(files)} selected files, {len(changed)} differences")
    return int(args.check and bool(changed))


if __name__ == "__main__":
    raise SystemExit(main())
