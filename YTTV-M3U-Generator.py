"""Generate an M3U of YouTube TV channel deep links from your signed-in Live guide.

Reads rendered guide channel headers only; does not request streams, capture
credentials, extract playback URLs, or access private APIs.
"""
import argparse
import datetime as dt
import json
import os
from pathlib import Path
import re
import shutil
import threading
from urllib.parse import urlsplit

WATCH_PATH = re.compile(r"/watch/[A-Za-z0-9_-]{11}/?\Z")
READ_CHANNELS = r"""() => {
  const visible = el => {
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && r.bottom > 0 &&
      r.top < innerHeight && r.right > 0 && r.left < innerWidth;
  };
  const take = [];
  for (const row of document.querySelectorAll('ytu-epg-row')) {
    if (!visible(row)) continue;
    const logoLabels = new Set(Array.from(row.querySelectorAll('img[alt]'))
                          .map(img => (img.getAttribute('alt') || '').trim().toLowerCase()));
    for (const endpoint of row.querySelectorAll('ytu-endpoint[aria-label]')) {
      if (endpoint.closest('ytu-epg-airing') || endpoint.closest('ytu-epg-row') !== row) continue;
      const label = (endpoint.getAttribute('aria-label') || '').trim();
      if (!/^watch\s+/i.test(label)) continue;
      const name = label.replace(/^watch\s+/i, '').trim();
      // The probe showed the channel header carries both "watch NAME" and the matching channel logo alt text.
      if (!name || !logoLabels.has(name.toLowerCase())) continue;
      for (const anchor of endpoint.querySelectorAll('a[href]')) {
        if (anchor.closest('ytu-epg-airing') || !visible(anchor)) continue;
        let u;
        try { u = new URL(anchor.getAttribute('href'), location.origin); } catch (_) { continue; }
        if (u.protocol !== 'https:' || u.hostname !== 'tv.youtube.com' ||
            !/^\/watch\/[A-Za-z0-9_-]{11}\/?$/.test(u.pathname)) continue;
        take.push({name, path:u.pathname.replace(/\/$/,'')});
      }
    }
  }
  return take;
}"""
SCROLL_INFO = r"""() => {
  const candidates = Array.from(document.querySelectorAll('.bottom-main-content'));
  const el = candidates.find(x => x.clientHeight > 100 && x.scrollHeight > x.clientHeight + 10);
  if (!el) return null;
  return {top:el.scrollTop, height:el.clientHeight, max:Math.max(0,el.scrollHeight-el.clientHeight)};
}"""
SET_SCROLL = r"""top => {
  const el=Array.from(document.querySelectorAll('.bottom-main-content'))
      .find(x=>x.clientHeight>100 && x.scrollHeight>x.clientHeight+10);
  if (!el) return false;
  el.scrollTop=top;
  return true;
}"""

def clean_name(value):
    if not isinstance(value, str):
        return ""
    value = " ".join(value.split()).replace('"', "'").replace(",", " ")
    return " ".join(value.split())

def canonical_path(value):
    if not isinstance(value, str) or not WATCH_PATH.fullmatch(value):
        return None
    return value.rstrip("/")

class Catalog:
    def __init__(self):
        self.channels = {}
        self.names = {}
        self.conflicts = set()

    def add(self, name, path, announce=True):
        name, path = clean_name(name), canonical_path(path)
        if not name or not path or len(name)>120:
            return False
        # De-duplicate by ID and channel name. First observation keeps guide order.
        # If the same channel exposes a different link later, do not silently replace it.
        key = name.casefold()
        if path in self.channels:
            if self.channels[path] != name:
                self.conflicts.add((name, path, "same link as " + self.channels[path]))
            return False
        if key in self.names:
            self.conflicts.add((name, path, "same name, first link retained"))
            return False
        self.channels[path] = name
        self.names[key] = path
        if announce:
            print(f"Found {len(self.channels):3d}: {name}", flush=True)
        return True

    def load_probe(self, path):
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        for item in data.get("watch_links", []):
            ancestors = item.get("ancestors", [])
            if any(x.get("tag") == "YTU-EPG-AIRING" for x in ancestors):
                continue
            rows = [x for x in ancestors if x.get("tag") == "YTU-EPG-ROW"]
            endpoints = [x for x in ancestors if x.get("tag") == "YTU-ENDPOINT"]
            if not rows or not endpoints:
                continue
            label = endpoints[0].get("label", "")
            if not re.match(r"watch\s+", label, re.I):
                continue
            name = re.sub(r"^watch\s+", "", label, flags=re.I).strip()
            labels = {str(v).strip().casefold() for row in rows for v in row.get("imageLabels", [])}
            if name.casefold() in labels:
                self.add(name, item.get("path"))

def write_playlist(catalog, output, start, sort_names, replace):
    entries = list(catalog.channels.items())
    if not entries:
        print("No channels found. No playlist written.")
        return None
    if sort_names:
        entries.sort(key=lambda pair: pair[1].casefold())
    if output.exists() and not replace:
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        output = output.with_name(output.stem+"-"+stamp+output.suffix)
        print(f"Existing playlist preserved; using {output.name}")
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        backup = output.with_name(output.name+".backup-"+stamp)
        shutil.copy2(output, backup)
        print(f"Backed up: {backup}")
    lines = ["#EXTM3U"]
    for number, (path, name) in enumerate(entries, start):
        lines.extend([
            f'#EXTINF:-1 tvg-name="{name}" tvg-chno="{number}" group-title="YouTube TV" wmc-source="yttv",{name}',
            "https://tv.youtube.com"+path,
        ])
    temp = output.with_name(output.name+".tmp-"+dt.datetime.now().strftime("%Y%m%d%H%M%S%f"))
    try:
        temp.write_text("\n".join(lines)+"\n", encoding="utf-8")
        temp.replace(output)
    finally:
        if temp.exists():
            temp.unlink()
    print(f"Saved {len(entries)} channels: {output}")
    print(f"Channel numbers: {start} through {start+len(entries)-1}")
    if catalog.conflicts:
        print("Review duplicate-name/link candidates; first observed channel retained:")
        for name, path, reason in sorted(catalog.conflicts):
            print(f"  {name}: https://tv.youtube.com{path} ({reason})")
    return output

def collect_browser(args, catalog):
    from playwright.sync_api import sync_playwright
    ready = threading.Event()
    def wait_enter():
        try:
            input()
            ready.set()
        except EOFError:
            print("No input available. Run interactively and press Enter.",flush=True)
    print(f"Chrome profile: {args.profile}")
    print("Close CC4C and Chrome windows that use this profile; do not interrupt recordings.")
    print("Sign in manually if needed, choose Live and your desired channel lineup (Default or Custom).")
    print("Return here and press Enter. Automatic scan starts at the top. Ctrl+C saves a partial preview.")
    complete = False
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(str(args.profile), channel="chrome", headless=False, args=["--start-maximized"])
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto("https://tv.youtube.com/live", wait_until="domcontentloaded")
            threading.Thread(target=wait_enter, daemon=True).start()
            while not ready.is_set() and not page.is_closed():
                page.wait_for_timeout(300)
            if page.is_closed():
                return False
            if urlsplit(page.url).hostname != "tv.youtube.com":
                print("YouTube TV is not the current page. No playlist created.")
                return False
            page.bring_to_front()
            info = page.evaluate(SCROLL_INFO)
            if info is None:
                # A very short guide may fit in one viewport; collect it, but flag partial.
                for item in page.evaluate(READ_CHANNELS):
                    catalog.add(item["name"],item["path"])
                print("Expected scroll container not found. Check the Live guide and retry.")
                return False
            if not page.evaluate(SET_SCROLL, 0):
                return False
            page.wait_for_timeout(args.delay+300)
            for direction in (1,-1):
                end_seen = False
                edge_checks = 0
                print("Scanning "+("down" if direction==1 else "up")+"...",flush=True)
                for i in range(args.steps):
                    if page.is_closed():
                        return False
                    for item in page.evaluate(READ_CHANNELS):
                        catalog.add(item["name"], item["path"])
                    info = page.evaluate(SCROLL_INFO)
                    if info is None:
                        return False
                    top, height, maximum = info["top"],info["height"],info["max"]
                    print(f"Guide {i+1}: {len(catalog.channels)} channels | scroll {int(top)}/{int(maximum)}",flush=True)
                    at_edge = top >= maximum-3 if direction==1 else top<=3
                    if at_edge:
                        edge_checks += 1
                        if edge_checks >= 3:
                            end_seen = True
                            break
                        page.wait_for_timeout(args.delay+250)
                        continue
                    edge_checks = 0
                    step = max(60, int(height*0.70))
                    target = max(0,min(maximum,top+direction*step))
                    if not page.evaluate(SET_SCROLL,target):
                        return False
                    page.wait_for_timeout(args.delay)
                if not end_seen:
                    print("Scan step limit reached; output will be marked partial.")
                    return False
            complete=True
        except KeyboardInterrupt:
            print("Scan interrupted; captured stations will be saved as a partial preview.")
        finally:
            try: ctx.close()
            except Exception: pass
    return complete

def main():
    local = Path(os.environ.get("LOCALAPPDATA",str(Path.home())))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile",type=Path,default=local/"ChromeCapture"/"chromedata")
    parser.add_argument("--output",type=Path,default=Path(__file__).resolve().with_name("yttv.m3u"))
    parser.add_argument("--steps",type=int,default=150,help="Maximum scroll steps in each direction")
    parser.add_argument("--delay",type=int,default=1000,help="Wait in ms between scroll steps")
    parser.add_argument("--start",type=int,default=100,help="First M3U channel number")
    parser.add_argument("--alphabetical",action="store_true",help="Sort by name instead of guide order")
    parser.add_argument("--replace",action="store_true",help="Back up and replace a previous output")
    parser.add_argument("--from-probe",type=Path,help="Offline test: convert an earlier probe to a PARTIAL preview")
    args=parser.parse_args()
    if args.steps<1 or args.steps>1000 or args.delay<250 or args.start<1:
        parser.error("Invalid steps, delay or start value")
    catalog=Catalog()
    complete=False
    if args.from_probe:
        catalog.load_probe(args.from_probe)
    else:
        complete=collect_browser(args,catalog)
    output=args.output if complete else args.output.with_name(args.output.stem+".partial"+args.output.suffix)
    if not complete:
        print("Partial guide capture: review before using.")
    write_playlist(catalog,output,args.start,args.alphabetical,args.replace if complete else False)

if __name__=="__main__":
    main()
