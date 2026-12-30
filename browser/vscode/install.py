"""Package and install the local VS Code dashboard bridge without npm."""

import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from zipfile import ZipFile


def main():
    code = shutil.which("code")
    if not code:
        raise SystemExit("Add the VS Code 'code' command to PATH first")
    assets = Path(__file__).parent
    package = json.loads((assets / "package.json").read_text())
    manifest = f'''<?xml version="1.0" encoding="utf-8"?>
<PackageManifest Version="2.0.0" xmlns="http://schemas.microsoft.com/developer/vsx-schema/2011">
  <Metadata>
    <Identity Language="en-US" Id="{package['name']}" Version="{package['version']}" Publisher="{package['publisher']}" />
    <DisplayName>{package['displayName']}</DisplayName>
    <Description xml:space="preserve">{package['description']}</Description>
    <Properties>
      <Property Id="Microsoft.VisualStudio.Code.Engine" Value="{package['engines']['vscode']}" />
      <Property Id="Microsoft.VisualStudio.Code.ExtensionKind" Value="ui" />
    </Properties>
  </Metadata>
  <Installation><InstallationTarget Id="Microsoft.VisualStudio.Code" /></Installation>
  <Dependencies />
  <Assets><Asset Type="Microsoft.VisualStudio.Code.Manifest" Path="extension/package.json" Addressable="true" /></Assets>
</PackageManifest>'''
    content_types = '''<?xml version="1.0" encoding="utf-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="json" ContentType="application/json" />
  <Default Extension="js" ContentType="application/javascript" />
  <Default Extension="vsixmanifest" ContentType="text/xml" />
</Types>'''
    try:
        with TemporaryDirectory() as directory:
            archive = Path(directory) / "agent-harness-browser.vsix"
            with ZipFile(archive, "w") as bundle:
                bundle.writestr("extension.vsixmanifest", manifest)
                bundle.writestr("[Content_Types].xml", content_types)
                for name in ("package.json", "extension.js"):
                    bundle.write(assets / name, f"extension/{name}")
            subprocess.run([code, "--install-extension", str(archive), "--force"], check=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as error:
        raise SystemExit(f"VS Code bridge installation failed: {error}") from error
    print("Open a new VS Code terminal, then run harness. Reload the window if needed.")


if __name__ == "__main__":
    main()
