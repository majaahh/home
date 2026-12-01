#!/usr/bin/env python3
# SPDX-FileCopyrightText: Maja Błaszczak
# SPDX-License-Identifier: Apache-2.0

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

import tomli_w

HEADER = (
    "# SPDX-FileCopyrightText: Maja Błaszczak\n"
    "# SPDX-License-Identifier: Apache-2.0\n\n"
)
PORTABLE_CONFIG = (
    Path(__file__).resolve().parents[1] / ".config/noctalia/config.toml"
)
PLACEHOLDER = re.compile(r"MONITOR_([1-9][0-9]*)")


def remap_monitors(config, replace):
    for name in ("dock", "lockscreen", "notifications", "osd"):
        section = config.get(name, {})
        if "monitors" in section:
            section["monitors"] = [
                monitor
                for selector in section["monitors"]
                if (monitor := replace(selector, (name, "monitors")))
                is not None
            ]

    def remap_table(section, scope, *, selectors=False):
        key = scope[-1]
        if key not in section:
            return

        monitors = {}
        for name, settings in section[key].items():
            selector = settings.get("match", name) if selectors else name
            profile = settings.copy()
            if selectors:
                profile.pop("match", None)
            monitor = replace(selector, scope, profile)
            if monitor is None:
                continue
            if selectors and "match" in settings:
                settings["match"] = monitor
            mapped_name = monitor if name == selector else name
            if mapped_name in monitors:
                raise ValueError(
                    f"Monitor table key collision for {mapped_name}"
                )
            monitors[mapped_name] = settings
        section[key] = monitors

    for name, bar_config in config.get("bar", {}).items():
        if isinstance(bar_config, dict):
            remap_table(bar_config, ("bar", name, "monitor"), selectors=True)
    wallpaper = config.get("wallpaper", {})
    remap_table(wallpaper, ("wallpaper", "monitors"))
    remap_table(wallpaper, ("wallpaper", "monitor"), selectors=True)
    remap_table(
        config.get("brightness", {}), ("brightness", "monitor"), selectors=True
    )

    for name in ("desktop_widgets", "lockscreen_widgets"):
        _remap_widget_monitors(config.get(name, {}), (name, "widget"), replace)


def _remap_widget_monitors(section, scope, replace):
    widgets = section.get("widget", {})
    widget_order = section.get("widget_order", [])
    widget_ids = {}
    mapped_widgets = {}

    # Use the configured widget order to assign portable slots.
    for widget_id in dict.fromkeys([*widget_order, *widgets]):
        if widget_id not in widgets:
            continue
        widget = widgets[widget_id]
        output = widget.get("output", "")
        profile = {
            key: value for key, value in widget.items() if key != "output"
        }
        monitor = replace(output, scope, profile) if output else output
        if monitor is None:
            continue
        if "output" in widget:
            widget["output"] = monitor
        mapped_id = widget_id
        if output and widget_id.endswith("@" + output):
            mapped_id = widget_id.removesuffix(output) + monitor
        if mapped_id in mapped_widgets:
            raise ValueError(f"Widget ID collision for {mapped_id}")
        widget_ids[widget_id] = mapped_id
        mapped_widgets[mapped_id] = widget

    if "widget" in section:
        section["widget"] = mapped_widgets
    if "widget_order" in section:
        section["widget_order"] = [
            widget_ids.get(widget_id, widget_id)
            for widget_id in widget_order
            if widget_id not in widgets or widget_id in widget_ids
        ]


def export_config(output):
    exported = subprocess.check_output(
        ["noctalia", "config", "export"], text=True
    )
    if not exported.strip():
        raise ValueError("Noctalia returned an empty export")

    config = tomllib.loads(exported)
    profiles = {}

    def collect(selector, scope, settings=None):
        if PLACEHOLDER.fullmatch(selector):
            raise ValueError(
                f"Monitor selector {selector} is reserved for portable configs"
            )
        profiles.setdefault(selector, {}).setdefault(scope, []).append(
            settings
        )
        return selector

    remap_monitors(config, collect)
    monitors = {}
    seen = []
    for selector, profile in profiles.items():
        if profile not in seen:
            seen.append(profile)
            monitors[selector] = f"MONITOR_{len(monitors) + 1}"

    remap_monitors(config, lambda selector, *_: monitors.get(selector))
    write_config(output, config)
    for selector, placeholder in monitors.items():
        print(f"{placeholder} = {selector}", file=sys.stderr)


def local_outputs():
    outputs_json = subprocess.check_output(["wlr-randr", "--json"], text=True)
    outputs = json.loads(outputs_json)
    enabled = [output for output in outputs if output["enabled"]]
    enabled.sort(
        key=lambda output: (
            output["position"]["x"],
            output["position"]["y"],
            output["name"],
        )
    )
    if not enabled:
        raise ValueError(
            "No enabled outputs found. Supply --monitor MONITOR_1=CONNECTOR."
        )
    return {
        f"MONITOR_{index}": output["name"]
        for index, output in enumerate(enabled, 1)
    }


def import_config(args):
    if args.file.resolve() == args.o.resolve():
        raise ValueError("Import input and output must be different files")
    with args.file.open("rb") as source:
        config = tomllib.load(source)

    mapping = None
    if args.monitor:
        mapping = {}
        for entry in args.monitor:
            placeholder, _, output = entry.partition("=")
            if not PLACEHOLDER.fullmatch(placeholder) or not output:
                raise ValueError(
                    f"Invalid mapping {entry!r}. Use MONITOR_1=CONNECTOR."
                )
            if placeholder in mapping or output in mapping.values():
                raise ValueError(f"Duplicate monitor mapping {entry!r}")
            mapping[placeholder] = output
    used = {}
    missing = set()

    def replace(selector, *_):
        nonlocal mapping
        if not PLACEHOLDER.fullmatch(selector):
            return selector
        if mapping is None:
            mapping = local_outputs()
        if selector in mapping:
            used[selector] = mapping[selector]
            return mapping[selector]
        missing.add(selector)
        return selector

    remap_monitors(config, replace)
    if args.monitor and (unused := mapping.keys() - used.keys()):
        raise ValueError(f"Unknown placeholders: {', '.join(sorted(unused))}")
    if missing:
        raise ValueError(
            f"No output mapping for {', '.join(sorted(missing))}. "
            "Supply --monitor mappings."
        )
    write_config(args.o, config)
    for placeholder, output in used.items():
        print(f"{placeholder} = {output}", file=sys.stderr)


def write_config(path, config):
    content = HEADER + tomli_w.dumps(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as temporary:
        temp_path = Path(temporary.name)
        try:
            temporary.write(content)
            temporary.close()
            temp_path.replace(path)
        finally:
            temp_path.unlink(missing_ok=True)


def main():
    config_home = (
        os.environ.get("NOCTALIA_CONFIG_HOME")
        or os.environ.get("XDG_CONFIG_HOME")
        or Path.home() / ".config"
    )
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    export = commands.add_parser("export")
    export.add_argument("file", type=Path, nargs="?", default=PORTABLE_CONFIG)
    importer = commands.add_parser("import")
    importer.add_argument("file", type=Path, nargs="?", default=PORTABLE_CONFIG)
    importer.add_argument("-o", type=Path, default=Path(config_home) / "noctalia/config.toml")
    importer.add_argument("--monitor", action="append", metavar="MONITOR_N=CONNECTOR")
    args = parser.parse_args()
    try:
        if args.command == "export":
            export_config(args.file)
        else:
            import_config(args)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")


if __name__ == "__main__":
    main()
