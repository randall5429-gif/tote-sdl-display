"""Real-dashboard browser checks using offline simulator; no tote sockets."""
import logging
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading

from hkjc_simulator import Simulation, PROJECT_ROOT


def main():
    simulation = Simulation()
    sys.path.insert(0, str(PROJECT_ROOT / "tests"))
    import layout_browser_check as layout
    from werkzeug.serving import make_server
    from flask import request
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    mode = {"controls": False, "force_page": None}
    original_pool = simulation.server._hkjc_pool_snapshot

    def selected_pool(pool):
        payload = original_pool(pool)
        chosen = mode["force_page"]
        if chosen:
            selected = [page for page in payload["pages"] if page["type"] == chosen
                        and (chosen != "feature" or page.get("pool_code") == ("TRI" if pool == "local" else "QU"))]
            payload["pages"] = selected[:1]
        return payload

    simulation.server._hkjc_pool_snapshot = selected_pool

    @simulation.server.app.after_request
    def measure(response):
        if request.path == "/display/hkjc":
            script = """<script>setTimeout(()=>{
              const els=[...document.querySelectorAll('.runner-row,.horse-name,.connection,.race-details h3,.brand h1,.meeting-header h2')];
              const clipped=els.filter(e=>e.scrollWidth>e.clientWidth+2||e.scrollHeight>e.clientHeight+2);
              const frames=[...document.querySelectorAll('iframe')];
              document.body.dataset.viewport=`${innerWidth}x${innerHeight}`;
              document.body.dataset.clipped=String(clipped.length);
              document.body.dataset.clippedNames=clipped.map(e=>e.className).join(',');
              document.body.dataset.toteOk=String(frames.every(f=>f.contentDocument.querySelector('#display')?.dataset.overflow==='false'));
              document.body.dataset.toteTextOk=String(frames.every(f=>f.contentDocument.querySelector('#display')?.dataset.clipped==='0'));
              document.body.dataset.singleBanner=String(document.querySelectorAll('#simulation-banner').length===1&&frames.every(f=>!f.contentDocument.querySelector('#simulation-banner')));
              const stack=document.querySelector('.tote-stack'),panel=document.querySelector('.race-panel');
              document.body.dataset.threeColumns=String(Math.abs(panel.getBoundingClientRect().width-(stack.getBoundingClientRect().width*2+parseFloat(getComputedStyle(document.querySelector('.hk-dashboard')).columnGap)))<3);
              document.body.dataset.toteSizes=frames.map(f=>f.contentWindow.innerWidth+'x'+f.contentWindow.innerHeight).join(',');
              document.body.dataset.toteClips=frames.map(f=>f.contentDocument.querySelector('#display')?.dataset.clippedCells).join(',');
              document.body.dataset.toteClipDetails=JSON.stringify(frames.map(f=>[...f.contentDocument.querySelectorAll('footer span,.finish-head span,.combo,.amount,.finish-price,.result-title-notes div')].filter(e=>{const p=e.closest('.finish-card,.prices-card,.probable-row,.screen,footer');if(!p)return false;const a=e.getBoundingClientRect(),b=p.getBoundingClientRect();return e.scrollWidth>e.clientWidth+1||a.top<b.top-1||a.bottom>b.bottom+1||a.left<b.left-1||a.right>b.right+1;}).map(e=>({text:e.textContent,font:f.contentWindow.getComputedStyle(e).fontSize,box:[e.getBoundingClientRect().top,e.getBoundingClientRect().bottom],parent:e.closest('.finish-card,.prices-card,.probable-row,.screen,footer').className}))));
              document.body.dataset.toteRows=frames.map(f=>f.contentDocument.querySelectorAll('.probable-row').length).join(',');
              document.body.dataset.bettingClosed=String(frames.every(f=>!f.contentDocument.querySelector('#betting-closed')?.hidden&&f.contentDocument.querySelector('#countdown-minutes')?.hidden&&f.contentDocument.querySelector('.countdown-label')?.hidden));
              document.body.dataset.overflow=String(document.documentElement.scrollWidth>innerWidth+2||document.documentElement.scrollHeight>innerHeight+2);
              document.body.dataset.runners=String(document.querySelectorAll('.runner-row').length);
              document.body.dataset.race=document.querySelector('#hk-race').textContent;
            },1700);</script>"""
            response.set_data(response.get_data(as_text=True).replace("</body>", script + "</body>"))
        elif request.path == "/" and mode["controls"]:
            script = """<script>setTimeout(async()=>{
              document.querySelector('[data-action="next"][data-pool="esi"]').click();
              const wait=()=>new Promise(r=>setTimeout(r,100));
              for(let i=0;i<30;i++){await wait();if(!busy)break;}
              let d=await(await fetch('/api/simulator')).json();
              document.body.dataset.esiOnly=String(d.pools.esi.race===2&&d.racing_race===1);
              document.querySelector('[data-action="next"][data-pool="local"]').click();
              for(let i=0;i<30;i++){await wait();if(!busy)break;}
              d=await(await fetch('/api/simulator')).json();
              document.body.dataset.localTrigger=String(d.racing_race===2);
              document.body.dataset.controlError=document.querySelector('#error').textContent;
            },800);</script>"""
            response.set_data(response.get_data(as_text=True).replace("</body>", script + "</body>"))
        return response

    web = make_server("127.0.0.1", 0, simulation.server.app, threaded=True)
    worker = threading.Thread(target=web.serve_forever, daemon=True)
    worker.start()
    try:
        edge = layout.find_edge()
        url = f"http://127.0.0.1:{web.server_port}"
        with tempfile.TemporaryDirectory(prefix="rstc-hkjc-browser-") as temporary:
            for race in (1, 2):
                if race == 2:
                    simulation.action({"action": "next", "pool": "both"})
                for width, height in ((960, 540), (1280, 720), (1366, 768), (1920, 1080)):
                    dom = layout.render(edge, Path(temporary) / f"r{race}-{width}", url + "/display/hkjc",
                                        width, height, budget=2700)
                    for attribute, value in (("clipped", "0"), ("tote-ok", "true"), ("tote-text-ok", "true"),
                                             ("single-banner", "true"), ("three-columns", "true"), ("overflow", "false"),
                                             ("runners", str(len(simulation.cards[race]["runners"]))), ("race", str(race))):
                        if f'data-{attribute}="{value}"' not in dom:
                            body = re.search(r"<body[^>]*>", dom)
                            raise AssertionError(f"Race {race} {width}x{height} {attribute}: {body.group(0) if body else 'missing'}")
                    print(f"PASS real simulator Race {race} {width}x{height}", flush=True)
            for kind in ("place", "feature", "pools", "closed", "results", "abandoned"):
                simulation.reset()
                if kind == "closed":
                    simulation.action({"action":"close","pool":"both"})
                if kind == "results":
                    simulation.action({"action": "scratch", "pool": "local", "runner": 12})
                    simulation.action({"action": "results", "pool": "both"})
                elif kind == "abandoned":
                    simulation.action({"action": "abandon", "pool": "both"})
                mode["force_page"] = "results" if kind == "abandoned" else "win" if kind == "closed" else kind
                simulation.server._forget_shared_displays()
                for width, height in ((960,540), (1366,768), (1920,1080)):
                    dom = layout.render(edge, Path(temporary) / f"{kind}-{width}", url + "/display/hkjc", width, height, budget=2700)
                    for attribute in ("tote-ok", "tote-text-ok"):
                        if f'data-{attribute}="true"' not in dom:
                            body = re.search(r"<body[^>]*>", dom)
                            raise AssertionError(f"{kind} {width}x{height} {attribute}: {body.group(0) if body else 'missing'}")
                    if kind == "closed" and 'data-betting-closed="true"' not in dom:
                        raise AssertionError("Closed HK tote still shows the countdown or dash")
                    print(f"PASS embedded {kind} {width}x{height}: no clipped/overlapping values", flush=True)
                    if kind == "feature" and width == 1366 and "--screenshot" in sys.argv:
                        subprocess.run([str(edge), "--headless=new", "--disable-gpu", "--hide-scrollbars",
                                        f"--user-data-dir={Path(temporary) / 'preview'}", "--window-size=1366,768",
                                        "--virtual-time-budget=2700", f"--screenshot={PROJECT_ROOT / 'hkjc-tote-preview.png'}",
                                        url + "/display/hkjc"], capture_output=True, check=True, timeout=25)
            mode["force_page"] = None
            simulation.reset()
            simulation.action({"action": "pause", "pool": "local"})
            simulation.action({"action": "metadata-outage"})
            dom = layout.render(edge, Path(temporary) / "outage", url + "/display/hkjc", 1280, 720, budget=2700)
            if "HK Local data stale" not in dom or "Showing last good HKJC runner information" not in dom:
                raise AssertionError("Outage does not visibly retain the matching cached race")
            print("PASS visible cached-race outage warnings", flush=True)
            simulation.reset()
            mode["controls"] = True
            dom = layout.render(edge, Path(temporary) / "controls", url + "/", 1280, 720, budget=6000)
            if 'data-esi-only="true"' not in dom or 'data-local-trigger="true"' not in dom or 'data-control-error=""' not in dom:
                raise AssertionError("Browser control buttons did not advance independent pools correctly")
            print("PASS real browser controls: ESI cannot advance racing panel; Local does", flush=True)
            mode["controls"] = False
            simulation.reset()
            dom = layout.render(edge, Path(temporary) / "rotation", url + "/display/hkjc/local", 1280, 720, budget=11500)
            if "Place Probable" not in dom:
                raise AssertionError("Visible tote page did not rotate after 10 seconds")
            print("PASS 10-second visible tote rotation", flush=True)
            mode["force_page"] = "feature"
            simulation.server._forget_shared_displays()
            first = layout.render(edge, Path(temporary) / "feature-first", url + "/display/hkjc/esi?preview=1", 820, 350, budget=2200)
            second = layout.render(edge, Path(temporary) / "feature-second", url + "/display/hkjc/esi?preview=1", 820, 350, budget=11500)
            if first.count('class="probable-row"') != 16 or second.count('class="probable-row"') != 16:
                raise AssertionError("All 16 exotic combinations must remain on the same page as /display/all")
            if 'data-clipped="0"' not in first or 'data-clipped="0"' not in second:
                raise AssertionError("Complete exotic page has clipped text")
            print("PASS all 16 exotic combinations preserved on one complete page", flush=True)
    finally:
        web.shutdown()
        web.server_close()
        worker.join(5)
        simulation.close()


if __name__ == "__main__":
    main()
