# SPDX-License-Identifier: AGPL-3.0
"""Build local Super Memory plugins from checked-in sources."""

import json
import shutil
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "examples"
OUTPUT = ROOT / "dist" / "super-memory"
BREEZELL = EXAMPLES / "breezell-super-memory-plugin"
CODEX = EXAMPLES / "codex-super-memory-plugin"
ANTIGRAVITY = EXAMPLES / "antigravity-super-memory-plugin"


def pack_breezell():
    manifest = json.loads((BREEZELL / "package.json").read_text(encoding="utf-8"))
    publisher = manifest["publisher"]
    name = manifest["name"]
    version = manifest["version"]
    package = OUTPUT / f"{publisher}.{name}-{version}.vsix"
    metadata = f"""<?xml version="1.0" encoding="utf-8"?>
<PackageManifest Version="2.0.0" xmlns="http://schemas.microsoft.com/developer/vsx-schema/2011">
  <Metadata>
    <Identity Language="en-US" Id={quoteattr(name)} Version={quoteattr(version)} Publisher={quoteattr(publisher)} />
    <DisplayName>{escape(manifest["displayName"])}</DisplayName>
    <Description xml:space="preserve">{escape(manifest["description"])}</Description>
    <Categories>Other</Categories>
    <Properties><Property Id="Microsoft.VisualStudio.Code.Engine" Value={quoteattr(manifest["engines"]["vscode"])} /></Properties>
    <License>extension/LICENSE</License>
  </Metadata>
  <Installation><InstallationTarget Id="Microsoft.VisualStudio.Code" /></Installation>
  <Dependencies />
  <Assets>
    <Asset Type="Microsoft.VisualStudio.Code.Manifest" Path="extension/package.json" Addressable="true" />
    <Asset Type="Microsoft.VisualStudio.Services.Content.Details" Path="extension/README.md" Addressable="true" />
  </Assets>
</PackageManifest>"""
    types = """<?xml version="1.0" encoding="utf-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="vsixmanifest" ContentType="text/xml" />
  <Default Extension="json" ContentType="application/json" />
  <Default Extension="cjs" ContentType="application/javascript" />
  <Default Extension="md" ContentType="text/markdown" />
  <Override PartName="/extension/LICENSE" ContentType="text/plain" />
</Types>"""
    with ZipFile(package, "w", ZIP_DEFLATED) as archive:
        archive.writestr("extension.vsixmanifest", metadata)
        archive.writestr("[Content_Types].xml", types)
        for name in ("package.json", "extension.cjs", "README.md"):
            archive.write(BREEZELL / name, f"extension/{name}")
        archive.write(CODEX / "scripts" / "client.cjs", "extension/client.cjs")
        archive.write(ROOT / "LICENSE", "extension/LICENSE")
    return package


def pack_codex():
    market = OUTPUT / "codex-marketplace"
    relative = Path("plugins/openviking-super-memory")
    catalog = market / ".agents" / "plugins" / "marketplace.json"
    catalog.parent.mkdir(parents=True, exist_ok=True)
    manifest = {
        "name": "openviking-super-memory-local",
        "interface": {"displayName": "OpenViking Super Memory Local"},
        "plugins": [
            {
                "name": "openviking-super-memory",
                "source": {"source": "local", "path": "./" + relative.as_posix()},
                "policy": {"installation": "AVAILABLE", "authentication": "ON_USE"},
                "category": "Productivity",
            }
        ],
    }
    catalog.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    package = OUTPUT / "codex-super-memory-marketplace.zip"
    with ZipFile(package, "w", ZIP_DEFLATED) as archive:
        archive.write(catalog, catalog.relative_to(market).as_posix())
        for source in sorted(CODEX.rglob("*")):
            if source.is_file():
                name = relative / source.relative_to(CODEX)
                destination = market / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)
                archive.write(source, name.as_posix())
        shutil.copy2(ROOT / "LICENSE", market / relative / "LICENSE")
        archive.write(ROOT / "LICENSE", (relative / "LICENSE").as_posix())
    return market, package


def pack_antigravity():
    plugin = OUTPUT / "antigravity" / "openviking-super-memory"
    plugin.mkdir(parents=True, exist_ok=True)
    files = {
        name: ANTIGRAVITY / name
        for name in ("plugin.json", "mcp_config.json", "hooks.json", "scripts/turn-hook.cjs")
    }
    for name in ("scripts/client.cjs", "scripts/memory-mcp.cjs", "skills/super-memory/SKILL.md"):
        files[name] = CODEX / name
    files["LICENSE"] = ROOT / "LICENSE"
    package = OUTPUT / "antigravity-super-memory.zip"
    with ZipFile(package, "w", ZIP_DEFLATED) as archive:
        for name, source in files.items():
            destination = plugin / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
            archive.write(source, f"{plugin.name}/{name}")
    return plugin, package


if __name__ == "__main__":
    OUTPUT.mkdir(parents=True, exist_ok=True)
    print(pack_breezell())
    print(*pack_codex(), sep="\n")
    print(*pack_antigravity(), sep="\n")
