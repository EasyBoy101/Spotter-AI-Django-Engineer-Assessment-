import argparse
import csv
import json
import re
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from routing.location_names import normalize_city


US_STATES = set(
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN "
    "MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA "
    "WA WV WI WY DC".split()
)
ENTITY_SUFFIXES = re.compile(
    r"\s+(?:city|town|CDP|borough|village|municipality|plantation|"
    r"zona urbana|CCD|MCD|TSD|UT)$",
    re.IGNORECASE,
)


def city_aliases(name):
    name = re.sub(r"\s*\(balance\)$", "", name, flags=re.IGNORECASE)
    base_name = ENTITY_SUFFIXES.sub("", name).strip()
    aliases = {base_name: True}

    if base_name.casefold().endswith(" city"):
        aliases[base_name[:-5].strip()] = False
    if base_name.casefold().endswith(" metropolitan government"):
        aliases[base_name.split("-", 1)[0].strip()] = False

    return {
        normalize_city(alias): is_canonical
        for alias, is_canonical in aliases.items()
        if normalize_city(alias)
    }


def read_gazetteer(path, priority, index):
    with path.open(encoding="utf-8-sig", newline="") as file:
        for row in csv.DictReader(file, delimiter="|"):
            state = row["USPS"].strip().upper()
            if state not in US_STATES:
                continue

            location = {
                "city": row["NAME"].strip(),
                "state": state,
                "latitude": float(row["INTPTLAT"]),
                "longitude": float(row["INTPTLONG"]),
            }
            area = int(row["ALAND"])
            for alias, is_canonical in city_aliases(row["NAME"]).items():
                key = f"{state}|{alias}"
                existing = index.get(key)
                match_priority = (int(is_canonical), priority, area)
                if existing is None or match_priority > existing["_priority"]:
                    index[key] = {
                        **location,
                        "_priority": match_priority,
                    }


def build_index(places_path, subdivisions_path):
    index = {}
    read_gazetteer(places_path, priority=2, index=index)
    read_gazetteer(subdivisions_path, priority=1, index=index)
    return {
        key: {name: value for name, value in location.items() if not name.startswith("_")}
        for key, location in sorted(index.items())
    }


def main():
    parser = argparse.ArgumentParser(
        description="Build the local US city-coordinate lookup from Census Gazetteers."
    )
    parser.add_argument("--places", type=Path, required=True)
    parser.add_argument("--subdivisions", type=Path, required=True)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("data/us_city_coordinates.json"),
    )
    args = parser.parse_args()

    index = build_index(args.places, args.subdivisions)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", encoding="utf-8", newline="\n") as file:
        json.dump(index, file, ensure_ascii=False, separators=(",", ":"))
        file.write("\n")
    print(f"Wrote {len(index)} city/state keys to {args.output}")


if __name__ == "__main__":
    main()
