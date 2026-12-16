"""Sample of player game logs (Basketball Reference) to calibrate in-season injury risk (injury_risk.ABSENCE_SPELL_GAMES).

python3 fetch_gamelogs.py [--n 300]   -> data/gamelogs/<PlayerID>_<year>.json  {played: [team game numbers]}
Players with 2,000+ minutes the season before, one team all season, 2016-2026 excluding the shortened 2020/2021.
Pages are spaced 4 s apart (~20 requests/minute) and cached, so reruns only fetch what is missing.
"""
from pathlib import Path
import argparse, json, re, time
import pandas as pd, requests
ROOT = Path(__file__).resolve().parent
OUT = ROOT / 'data/gamelogs'

def sample(n, seed=7):
    s = pd.read_csv(ROOT / 'data/basketball_stats.csv', usecols=['PlayerID', 'Season', 'Tm', 'G', 'MP'], low_memory=False)
    s['year'] = s.Season.str[:4].astype(int) + 1
    prior = s[s.MP >= 2000][['PlayerID', 'year']].assign(year=lambda f: f.year + 1)
    cur = s[s.year.between(2016, 2026) & ~s.year.isin([2020, 2021]) & ~s.Tm.str.contains('TM', na=False)]
    return cur.merge(prior, on=['PlayerID', 'year']).sample(n, random_state=seed)[['PlayerID', 'year']]

def cell(row, stat):
    m = re.search(rf'data-stat="{stat}"[^>]*>(.*?)</t[dh]>', row, re.S)
    return re.sub(r'<[^>]+>', '', m.group(1)).strip() if m else ''


def parse(html):
    """Team game numbers played and listed. DNP / inactive rows keep a row number but have no career game number."""
    t = html[html.find('id="player_game_log_reg"'):]
    t = t[:t.find('</table>')]
    played, listed = [], []
    for row in re.findall(r'<tr[^>]*>(.*?)</tr>', t, re.S):
        game = cell(row, 'team_game_num_season')
        if not game.isdigit():
            continue
        listed.append(int(game))
        if cell(row, 'player_game_num_career').isdigit():
            played.append(int(game))
    return played, listed


def main(n):
    OUT.mkdir(parents=True, exist_ok=True)
    session = requests.Session(); session.headers['User-Agent'] = 'nba-award-models research script'
    todo = [r for r in sample(n).itertuples() if not (OUT / f'{r.PlayerID}_{r.year}.json').exists()]
    for i, r in enumerate(todo):
        url = f'https://www.basketball-reference.com/players/{r.PlayerID[0]}/{r.PlayerID}/gamelog/{r.year}'
        res = session.get(url, timeout=30)
        if res.status_code == 429:
            print('rate limited, stopping'); break
        if res.ok:
            t = res.text[res.text.find('id="player_game_log_reg"'):]
            t = t[:t.find('</table>')]
            played, listed = parse(res.text)
            (OUT / f'{r.PlayerID}_{r.year}.json').write_text(json.dumps(dict(url=url, played=played, listed=listed)))
        print(i + 1, len(todo), r.PlayerID, r.year, res.status_code, flush=True)
        time.sleep(4)

if __name__ == '__main__':
    a = argparse.ArgumentParser(); a.add_argument('--n', type=int, default=300); main(a.parse_args().n)
