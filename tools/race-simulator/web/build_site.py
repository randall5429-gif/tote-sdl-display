"""Build the browser version of the race simulator as a static site.

    python tools/race-simulator/web/build_site.py --out _site

The output runs on any static host (GitHub Pages: see
.github/workflows/pages.yml). It holds:

* index.html     the simulator control panel (panel.html) plus sim-client.js
* tv.html        one TV screen (templates/display.html), ?tv=tv1 ... tv9
* wall.html      several TVs in one window
* static/        the display's CSS, JS and images, unchanged
* python.zip     the production Python modules, the simulator and
                 sim_bridge.py, run in the browser by Pyodide (sim-worker.js)

To try a build locally:

    python tools/race-simulator/web/build_site.py --out _site
    python -m http.server 8000 --directory _site
    then open http://localhost:8000/
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import time
import zipfile
from pathlib import Path

from jinja2 import Environment, FileSystemLoader

WEB = Path(__file__).resolve().parent
TOOL = WEB.parent
ROOT = TOOL.parents[1]

# Modules the display server imports, plus the simulator and the bridge.
PYTHON_FILES = sorted(path.name for path in ROOT.glob("*.py"))


def build_id() -> str:
    try:
        sha = subprocess.run(
            ["git", "rev-parse", "--short=12", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=True,
        ).stdout.strip()
        if sha:
            return sha
    except (OSError, subprocess.CalledProcessError):
        pass
    return time.strftime("%Y%m%d%H%M%S")


def url_for(endpoint: str, **values: object) -> str:
    """Static-site stand-in for Flask's url_for in the display templates."""
    if endpoint == "static":
        version = f"?v={values['v']}" if values.get("v") else ""
        return f"static/{values['filename']}{version}"
    if endpoint == "display":
        preview = "&preview=1" if values.get("preview") else ""
        return f"tv.html?tv={values['channel_id']}{preview}"
    raise ValueError(f"no static page for {endpoint}")


def client_tag(target: str, build: str, host: bool = False) -> str:
    host_attr = ' data-host="1"' if host else ""
    return f'<script src="sim-client.js?v={build}" data-target="{target}" data-build="{build}"{host_attr}></script>'


def build_tv_page(build: str) -> str:
    env = Environment(loader=FileSystemLoader(str(ROOT / "templates")), autoescape=True)
    html = env.get_template("display.html").render(url_for=url_for, channel_id="tv1", asset_version=build)
    # The TV number comes from ?tv=, read before display.js (deferred) runs.
    choose = (
        '<script>(() => { const tv = new URLSearchParams(location.search).get("tv") || "tv1";'
        ' document.getElementById("display").dataset.channel = tv;'
        ' document.title = `${tv} | RSTC Tote Display`; })();</script>'
    )
    html, count = re.subn(r"(<main\b[^>]*>.*?</main>)", lambda m: m.group(1) + "\n  " + choose, html, count=1, flags=re.S)
    if count != 1:
        raise RuntimeError("templates/display.html: <main> not found")
    return inject_head(html, client_tag("display", build))


def build_panel_page(build: str) -> str:
    html = (TOOL / "panel.html").read_text(encoding="utf-8")
    return inject_head(html, client_tag("simulator", build, host=True))


def inject_head(html: str, tag: str) -> str:
    html, count = re.subn(r"(<head[^>]*>)", lambda m: m.group(1) + "\n" + tag, html, count=1)
    if count != 1:
        raise RuntimeError("page has no <head>")
    return html


def build_python_zip(path: Path) -> None:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in PYTHON_FILES:
            archive.write(ROOT / name, name)
        for template in sorted((ROOT / "templates").glob("*.html")):
            archive.write(template, f"templates/{template.name}")
        archive.write(TOOL / "race_simulator.py", "tools/race-simulator/race_simulator.py")
        archive.write(TOOL / "panel.html", "tools/race-simulator/panel.html")
        archive.write(WEB / "sim_bridge.py", "sim_bridge.py")


def build(out: Path) -> str:
    build = build_id()
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    shutil.copytree(ROOT / "static", out / "static")
    (out / "index.html").write_text(build_panel_page(build), encoding="utf-8")
    (out / "tv.html").write_text(build_tv_page(build), encoding="utf-8")
    for name in ("sim-client.js", "sim-worker.js", "wall.html"):
        shutil.copy2(WEB / name, out / name)
    build_python_zip(out / "python.zip")
    (out / ".nojekyll").write_text("", encoding="utf-8")  # serve files as they are
    return build


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", default=str(ROOT / "_site"), help="output folder (replaced)")
    args = parser.parse_args()
    out = Path(args.out).resolve()
    build_id_value = build(out)
    files = sum(1 for _ in out.rglob("*") if _.is_file())
    size = sum(path.stat().st_size for path in out.rglob("*") if path.is_file())
    print(f"Built {files} files ({size / 1_000_000:.1f} MB), build {build_id_value}, in {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
