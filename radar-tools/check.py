#!/usr/bin/env python3
"""Yayımlanacak kümeyi denetler; bozuksa çıkış kodu 1 (eski yayın yerinde kalır).

    python3 -I tools/radar_publish/check.py build/radar/v1
"""

import json
import math
import os
import sys

# Bunların altı eksik üretim demektir (Aralık 2026'da 60 binin üstünde kamera, 65'in üstünde ülke).
MIN_TOTAL, MIN_COUNTRIES = 40_000, 50


def main():
    folder = sys.argv[1]
    problems = []
    with open(os.path.join(folder, "index.json"), encoding="utf-8") as handle:
        index = json.load(handle)
    files = {name[:-5] for name in os.listdir(folder) if name.endswith(".json") and name != "index.json"}
    if files != set(index["tiles"]):
        problems.append(f"dizin ile dosyalar farklı: {len(files ^ set(index['tiles']))}")
    if len(index["countries"]) < MIN_COUNTRIES:
        problems.append(f"yalnız {len(index['countries'])} ülke")
    if not index.get("sources"):
        problems.append("atıf listesi yok")
    seen, total, sections = set(), 0, 0
    for name in sorted(files):
        with open(os.path.join(folder, f"{name}.json"), encoding="utf-8") as handle:
            tile = json.load(handle)
        lat, lon = (int(part) for part in name.split("_"))
        if tile["id"] != name or len(tile["cameras"]) != index["tiles"].get(name):
            problems.append(f"{name}: kimlik ya da sayı uyuşmuyor")
        for camera in tile["cameras"]:
            total += 1
            if camera["i"] in seen:
                problems.append(f"{name}: yinelenen kimlik {camera['i']}")
            seen.add(camera["i"])
            if math.floor(camera["a"]) != lat or math.floor(camera["o"]) != lon:
                problems.append(f"{name}: {camera['i']} karonun dışında")
            if not 0 < camera["i"] < 2 ** 53 or not 5 <= camera.get("s", 50) <= 200 or any(not 0 <= h < 360 for h in camera.get("h", [])):
                problems.append(f"{name}: {camera['i']} geçersiz değer")
        sections += len(tile.get("sections", []))
    if total < MIN_TOTAL:
        problems.append(f"yalnız {total} kamera")
    print(f"{total} kamera, {sections} koridor, {len(files)} karo, {len(index['countries'])} ülke, {len(index.get('sources', []))} kaynak")
    for problem in problems[:20]:
        print("SORUN:", problem)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
