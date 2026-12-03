# /// script
# requires-python = ">=3.11"
# dependencies = ["websockets>=12", "pyyaml>=6"]
# ///
"""Export the Home Assistant setup into ./export as readable YAML.

Read-only: it only queries Home Assistant. Run it from the project root:

    uv run <path-to>/export_ha.py [output-dir]

The output directory defaults to ./export in the current directory and is
rebuilt from scratch on every run.

Environment:
    HASS_TOKEN  long-lived access token (required; HOMEASSISTANT_TOKEN also works)
    HASS_URL    base URL (HOMEASSISTANT_URL also works). When unset, the URL of
                the home-assistant server in ./.mcp.json is used.
"""

import asyncio
import json
import os
import shutil
import sys
import urllib.error
import urllib.request
from pathlib import Path

import websockets
import yaml

def _base_url():
    url = os.environ.get("HASS_URL") or os.environ.get("HOMEASSISTANT_URL")
    if not url:
        try:
            servers = json.loads(Path(".mcp.json").read_text(encoding="utf-8"))["mcpServers"]
            url = servers["home-assistant"]["env"]["HOMEASSISTANT_URL"]
        except (OSError, ValueError, KeyError):
            sys.exit("Set HASS_URL, or run from a project whose .mcp.json has a home-assistant server")
    return url.rstrip("/")


URL = _base_url()
TOKEN = os.environ.get("HASS_TOKEN") or os.environ.get("HOMEASSISTANT_TOKEN")
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else "export").resolve()

HELPER_DOMAINS = [
    "input_boolean", "input_number", "input_text", "input_select",
    "input_datetime", "input_button", "counter", "timer", "schedule", "zone",
]
ENTITY_FIELDS = [
    "entity_id", "name", "original_name", "platform", "area_id",
    "labels", "disabled_by", "hidden_by", "entity_category",
]


class _Dumper(yaml.SafeDumper):
    pass


def _str(dumper, value):
    style = "|" if "\n" in value else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


_Dumper.add_representer(str, _str)


def write(rel, data):
    path = OUT / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    text = yaml.dump(data, Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=120)
    path.write_text(text, encoding="utf-8")


def rest(path):
    req = urllib.request.Request(f"{URL}{path}", headers={"Authorization": f"Bearer {TOKEN}"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


class Client:
    def __init__(self, ws):
        self.ws = ws
        self.id = 0

    async def call(self, type_, **kwargs):
        """Return the result, or None when Home Assistant rejects the command."""
        self.id += 1
        await self.ws.send(json.dumps({"id": self.id, "type": type_, **kwargs}))
        while True:
            msg = json.loads(await self.ws.recv())
            if msg.get("id") == self.id:
                return msg.get("result") if msg.get("success") else None


async def export_ws(counts):
    ws_url = URL.replace("http", "ws", 1) + "/api/websocket"
    async with websockets.connect(ws_url, max_size=None) as ws:
        await ws.recv()
        await ws.send(json.dumps({"type": "auth", "access_token": TOKEN}))
        if json.loads(await ws.recv()).get("type") != "auth_ok":
            sys.exit("Home Assistant rejected the token")
        ha = Client(ws)

        dashboards = await ha.call("lovelace/dashboards/list") or []
        write("dashboards/_index.yaml", [
            {k: d.get(k) for k in ("url_path", "title", "icon", "mode", "show_in_sidebar", "require_admin")}
            for d in dashboards
        ])
        # The default dashboard is addressed with url_path None; skip it if it is also listed.
        paths = [None] + [d["url_path"] for d in dashboards if d["url_path"] != "lovelace"]
        for url_path in paths:
            config = await ha.call("lovelace/config", url_path=url_path, force=True)
            if config is not None:
                write(f"dashboards/{url_path or 'lovelace'}.yaml", config)
                counts["dashboards"] += 1
        write("dashboards/_resources.yaml", await ha.call("lovelace/resources") or [])

        for domain in HELPER_DOMAINS:
            items = await ha.call(f"{domain}/list")
            if items:
                write(f"helpers/{domain}.yaml", sorted(items, key=lambda i: str(i.get("id"))))
                counts["helpers"] += len(items)

        for name in ("area", "floor", "label"):
            items = await ha.call(f"config/{name}_registry/list") or []
            for item in items:
                item.pop("created_at", None)
                item.pop("modified_at", None)
            write(f"registry/{name}s.yaml", items)

        entities = await ha.call("config/entity_registry/list") or []
        write("registry/entities.yaml", [
            {k: e.get(k) for k in ENTITY_FIELDS if e.get(k) not in (None, [], "")}
            for e in sorted(entities, key=lambda e: e["entity_id"])
        ])
        counts["entities"] = len(entities)

        entries = await ha.call("config_entries/get") or []
        write("integrations.yaml", sorted(
            ({"domain": e["domain"], "title": e["title"], "disabled_by": e.get("disabled_by")} for e in entries),
            key=lambda e: (e["domain"], e["title"] or ""),
        ))
        counts["integrations"] = len(entries)


def export_rest(counts):
    states = rest("/api/states")
    for state in sorted(states, key=lambda s: s["entity_id"]):
        domain, object_id = state["entity_id"].split(".", 1)
        if domain not in ("automation", "script", "scene"):
            continue
        # Scripts are keyed by object id; automations and scenes by their stored id.
        key = object_id if domain == "script" else state["attributes"].get("id")
        if not key:
            continue  # defined in YAML without an id, not readable through the API
        try:
            config = rest(f"/api/config/{domain}/config/{key}")
        except urllib.error.HTTPError as err:
            print(f"  skipped {state['entity_id']}: HTTP {err.code}")
            continue
        write(f"{domain}s/{object_id}.yaml", config)
        counts[f"{domain}s"] += 1


def main():
    if not TOKEN:
        sys.exit("HASS_TOKEN is not set")
    counts = dict.fromkeys(
        ["dashboards", "automations", "scripts", "scenes", "helpers", "entities", "integrations"], 0
    )
    # Rebuild from scratch so things deleted in Home Assistant disappear here too.
    # Only ever delete a directory this script created.
    if OUT.exists():
        if not (OUT / "_meta.yaml").is_file():
            sys.exit(f"{OUT} exists but is not a previous export; refusing to replace it")
        shutil.rmtree(OUT)
    asyncio.run(export_ws(counts))
    export_rest(counts)
    write("_meta.yaml", {"home_assistant_version": rest("/api/config")["version"]})
    print(f"Exported to {OUT}")
    for name, count in counts.items():
        print(f"  {name}: {count}")


if __name__ == "__main__":
    main()
