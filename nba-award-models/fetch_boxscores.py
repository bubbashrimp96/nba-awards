"""Download ESPN game-level player and team box scores (sportsdataverse archive) for the in-season backtest.

Writes data/boxscores/{player,team}_box_<year>.parquet. Regular season is season_type == 2.
"""
from pathlib import Path
import sys, time
import requests

ROOT = Path(__file__).resolve().parent
URL = 'https://github.com/sportsdataverse/sportsdataverse-data/releases/download/espn_nba_{kind}_boxscores/{kind}_box_{year}.parquet'


def fetch(years, log=print):
    out = ROOT / 'data/boxscores'; out.mkdir(parents=True, exist_ok=True)
    for year in years:
        for kind in ('player', 'team'):
            path = out / f'{kind}_box_{year}.parquet'
            if path.exists():
                continue
            response = requests.get(URL.format(kind=kind, year=year), timeout=120)
            if response.status_code != 200:
                log(f'{kind} {year}: HTTP {response.status_code}'); continue
            path.write_bytes(response.content); log(f'{kind} {year}: {len(response.content):,} bytes')
            time.sleep(0.5)


if __name__ == '__main__':
    fetch(range(int(sys.argv[1]) if len(sys.argv) > 1 else 2002, 2027))
