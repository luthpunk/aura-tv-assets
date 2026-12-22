#!/usr/bin/env python3
"""
Builds a compact 24-hour `epg_now_next.json` for active Aura TV channels
(INDONESIA, MALAYSIA, SPORTS, MOVIES, KIDS) from epgshare01 XMLTV feeds.
Hosted on `luthpunk/aura-tv-assets` (GitHub Raw / jsDelivr) for 0 Cloudflare Worker quota.
"""
import argparse
import datetime
import gzip
import io
import json
import os
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
from typing import Dict, List, Set, Tuple

XMLTV_SOURCES = [
    "https://epgshare01.online/epgshare01/epg_ripper_ID1.xml.gz",
    "https://epgshare01.online/epgshare01/epg_ripper_MY1.xml.gz",
    "https://epgshare01.online/epgshare01/epg_ripper_AU1.xml.gz",
    "https://epgshare01.online/epgshare01/epg_ripper_UK1.xml.gz",
]

TARGET_GROUPS = {"INDONESIA", "MALAYSIA", "SPORTS", "MOVIES", "KIDS"}

XMLTV_TIME_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})\s*([+-]\d{4})?")


def norm_key(name: str) -> str:
    s = re.sub(r"\b(hd|fhd|uhd|4k|sd|id|my|tv)\b", "", (name or "").lower())
    return re.sub(r"[^a-z0-9]+", "", s).strip()


DUMMY_EPG_KEYS = {
    "",
    "noinformation",
    "noprogram",
    "noprogramme",
    "noepg",
    "nodata",
    "noschedule",
    "tba",
    "tobeannounced",
    "unknown",
    "offair",
    "signoff",
    "program",
    "programme",
}


def is_dummy_epg_title(channel_name: str, title: str) -> bool:
    nt = norm_key(title)
    if nt in DUMMY_EPG_KEYS or len(nt) < 2:
        return True
    nch = norm_key(channel_name)
    if nch and nt == nch:
        return True
    return False


def parse_xmltv_ms(ts: str) -> int:
    m = XMLTV_TIME_RE.match((ts or "").strip())
    if not m:
        return 0
    y, mo, d, h, mi, se, tz = m.groups()
    offset = datetime.timezone.utc
    if tz:
        sign = 1 if tz[0] == "+" else -1
        oh, om = int(tz[1:3]), int(tz[3:5])
        offset = datetime.timezone(datetime.timedelta(minutes=sign * (oh * 60 + om)))
    dt = datetime.datetime(int(y), int(mo), int(d), int(h), int(mi), int(se), tzinfo=offset)
    return int(dt.timestamp() * 1000)


def load_active_channels(path: str) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Returns (tvg_id_lower -> channel_name, norm_name -> channel_name)."""
    by_tvg_id: Dict[str, str] = {}
    by_norm: Dict[str, str] = {}
    if path.endswith(".json"):
        data = json.load(open(path, "r", encoding="utf-8"))
        for item in data.get("channels", []):
            name = (item.get("name") or "").strip()
            tvg_id = (item.get("tvg_id") or "").strip().lower()
            if not name:
                continue
            if tvg_id:
                by_tvg_id[tvg_id] = name
                by_tvg_id[tvg_id.split("@")[0]] = name
            nk = norm_key(name)
            if nk:
                by_norm[nk] = name
        return by_tvg_id, by_norm
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            if not line.startswith("#EXTINF:"):
                continue
            if 'aura-status="disabled"' in line or 'aura-backup-of="' in line:
                continue
            mg = re.search(r'group-title="([^"]+)"', line)
            grp = mg.group(1).strip().upper() if mg else ""
            if grp not in TARGET_GROUPS:
                continue
            name = line.split(",")[-1].strip()
            if not name:
                continue
            mt = re.search(r'tvg-id="([^"]+)"', line)
            tvg_id = mt.group(1).strip().lower() if mt else ""
            if tvg_id:
                by_tvg_id.setdefault(tvg_id, name)
            nk = norm_key(name)
            if nk:
                by_norm.setdefault(nk, name)
    return by_tvg_id, by_norm


def fetch_and_extract(
    url: str,
    by_tvg_id: Dict[str, str],
    by_norm: Dict[str, str],
    window_start_ms: int,
    window_end_ms: int,
    out_slots: Dict[str, List[dict]],
) -> int:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (AuraTV-EPG/1.0)"})
    with urllib.request.urlopen(req, timeout=25) as resp:
        raw = resp.read()
    xml_bytes = gzip.decompress(raw) if url.endswith(".gz") else raw

    xml_id_to_channel: Dict[str, str] = {}
    added = 0

    for event, elem in ET.iterparse(io.BytesIO(xml_bytes), events=("end",)):
        tag = elem.tag
        if tag == "channel":
            cid = (elem.attrib.get("id") or "").strip()
            if cid:
                matched = by_tvg_id.get(cid.lower())
                if not matched:
                    for dn in elem.findall("display-name"):
                        nk = norm_key(dn.text or "")
                        if nk in by_norm:
                            matched = by_norm[nk]
                            break
                if not matched:
                    # Also try stripping country suffix from xml channel id
                    cid_base = cid.split(".")[0]
                    nk = norm_key(cid_base)
                    if nk in by_norm:
                        matched = by_norm[nk]
                if matched:
                    xml_id_to_channel[cid] = matched
            elem.clear()
        elif tag == "programme":
            cid = (elem.attrib.get("channel") or "").strip()
            ch_name = xml_id_to_channel.get(cid)
            if ch_name:
                s_ms = parse_xmltv_ms(elem.attrib.get("start", ""))
                e_ms = parse_xmltv_ms(elem.attrib.get("stop", ""))
                if s_ms > 0 and e_ms > s_ms and e_ms >= window_start_ms and s_ms <= window_end_ms:
                    t_elem = elem.find("title")
                    title = (t_elem.text or "").strip() if t_elem is not None else ""
                    if title and not is_dummy_epg_title(ch_name, title):
                        slots = out_slots.setdefault(ch_name, [])
                        slots.append({"s": s_ms, "e": e_ms, "t": title[:72]})
                        added += 1
            elem.clear()
    return added


def main() -> int:
    parser = argparse.ArgumentParser(description="Build compact epg_now_next.json for Aura TV")
    parser.add_argument("--m3u", default="playlist.m3u")
    parser.add_argument("--out", default="epg_now_next.json")
    args = parser.parse_args()

    by_tvg_id, by_norm = load_active_channels(args.m3u)
    now_ms = int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000)
    win_start = now_ms - 60 * 60 * 1000
    win_end = now_ms + 24 * 60 * 60 * 1000

    out_slots: Dict[str, List[dict]] = {}
    for url in XMLTV_SOURCES:
        try:
            cnt = fetch_and_extract(url, by_tvg_id, by_norm, win_start, win_end, out_slots)
            print(f"[EPG] {os.path.basename(url)}: +{cnt} slots")
        except Exception as e:
            print(f"[EPG] WARN {url}: {e}", file=sys.stderr)

    # Sort & deduplicate slots per channel
    cleaned: Dict[str, List[dict]] = {}
    for ch, slots in sorted(out_slots.items()):
        slots.sort(key=lambda x: x["s"])
        dedup: List[dict] = []
        seen: Set[Tuple[int, int]] = set()
        for sl in slots:
            k = (sl["s"], sl["e"])
            if k not in seen:
                seen.add(k)
                dedup.append(sl)
        if dedup:
            cleaned[ch] = dedup

    payload = {
        "updatedAt": now_ms,
        "count": len(cleaned),
        "channels": cleaned,
    }
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    size_kb = os.path.getsize(args.out) / 1024.0
    print(f"[EPG] Wrote {args.out}: {len(cleaned)} channels ({size_kb:.1f} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
