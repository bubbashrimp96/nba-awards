"""Point-in-time season stats rebuilt from ESPN game box scores, for the in-season backtest.

`overlay(year, cutoff)` returns the same frames as current_season.build(year), but built only from regular-season
games played before `cutoff`. Box-score totals (games, minutes, points, rebounds, ...) are exact. TS%, eFG% and USG%
use their published formulas. Basketball Reference's model-based advanced stats (PER, OBPM/DBPM/BPM, ORtg/DRtg,
OWS/48, DWS/48) are not in box scores: they are rebuilt with ridge regressions on per-possession box-score rates
and team ratings, fitted to Basketball Reference's full-season values (`fit_advanced`). Fit quality is reported
by `python3 inseason.py --check` (leave-one-season-out R²).

Players are matched to Basketball Reference IDs on the full season: accent-insensitive name, then (for names the
stats file stores garbled) full-season points and games plus a loose name similarity.
"""
from datetime import date
from pathlib import Path
import difflib, json, re, sys, unicodedata
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
BOX = ROOT / 'data/boxscores'
CACHE = ROOT / 'data/boxscores/advanced_fit.json'
NAMES = {'Atlanta Hawks': 'ATL', 'Boston Celtics': 'BOS', 'Brooklyn Nets': 'BRK', 'New Jersey Nets': 'NJN', 'Charlotte Bobcats': 'CHA',
         'Chicago Bulls': 'CHI', 'Cleveland Cavaliers': 'CLE', 'Dallas Mavericks': 'DAL', 'Denver Nuggets': 'DEN', 'Detroit Pistons': 'DET',
         'Golden State Warriors': 'GSW', 'Houston Rockets': 'HOU', 'Indiana Pacers': 'IND', 'LA Clippers': 'LAC', 'Los Angeles Clippers': 'LAC',
         'Los Angeles Lakers': 'LAL', 'Memphis Grizzlies': 'MEM', 'Miami Heat': 'MIA', 'Milwaukee Bucks': 'MIL', 'Minnesota Timberwolves': 'MIN',
         'New Orleans Pelicans': 'NOP', 'New Orleans/Oklahoma City Hornets': 'NOK', 'New York Knicks': 'NYK', 'Oklahoma City Thunder': 'OKC',
         'Seattle SuperSonics': 'SEA', 'Orlando Magic': 'ORL', 'Philadelphia 76ers': 'PHI', 'Phoenix Suns': 'PHO', 'Portland Trail Blazers': 'POR',
         'Sacramento Kings': 'SAC', 'San Antonio Spurs': 'SAS', 'Toronto Raptors': 'TOR', 'Utah Jazz': 'UTA', 'Vancouver Grizzlies': 'VAN',
         'Washington Wizards': 'WAS'}
COUNTS = dict(field_goals_made='FG', field_goals_attempted='FGA', three_point_field_goals_made='3P', three_point_field_goals_attempted='3PA',
              free_throws_made='FT', free_throws_attempted='FTA', offensive_rebounds='ORB', defensive_rebounds='DRB', rebounds='TRB',
              assists='AST', steals='STL', blocks='BLK', turnovers='TOV', fouls='PF', points='PTS')
RATES = ['FG', 'FGA', '3P', '3PA', 'FT', 'FTA', 'ORB', 'DRB', 'AST', 'STL', 'BLK', 'TOV', 'PF', 'PTS']
TARGETS = ['PER', 'OBPM', 'DBPM', 'ORtg', 'DRtg', 'OWS48', 'DWS48']
# Planned schedule length, known before the season (2011-12 lockout, 2020-21 pandemic); 2019-20 was planned at 82.
PLANNED_GAMES = {2012: 66, 2021: 72}
PRIOR_GAMES = 20  # team projection: remaining win rate = (wins + 20 x preseason win rate) / (games + 20)


def season_label(year):
    return f'{year-1}-{str(year)[-2:]}'


def name_key(name):
    name = unicodedata.normalize('NFKD', str(name))
    name = ''.join(c for c in name if not unicodedata.combining(c)).lower()
    key = re.sub(r'[^a-z]', '', re.sub(r'\b(jr|sr|ii|iii|iv)\b\.?', '', name))
    return {'nahshonhyland': 'boneshyland'}.get(key, key)


def team_code(name, year):
    name = ' '.join(str(name).split()).replace('NO/Oklahoma City Hornets', 'New Orleans/Oklahoma City Hornets')
    if name == 'Charlotte Hornets':
        return 'CHH' if year <= 2002 else 'CHO'
    if name == 'New Orleans Hornets':
        return 'NOK' if year in (2006, 2007) else 'NOH'
    return NAMES.get(name)


def history(original_read_csv=pd.read_csv):
    return original_read_csv(ROOT / 'data/basketball_stats.csv')


def load_box(year, stats):
    """Regular-season player and team box rows with Basketball Reference team codes and PlayerIDs."""
    p = pd.read_parquet(BOX / f'player_box_{year}.parquet')
    t = pd.read_parquet(BOX / f'team_box_{year}.parquet')
    p = p[(p.season_type == 2) & ~p.did_not_play.fillna(False).astype(bool) & p.minutes.fillna(0).gt(0)].copy()
    t = t[t.season_type == 2].copy()
    p['Tm'] = [team_code(n, year) for n in p.team_display_name]
    t['Tm'] = [team_code(n, year) for n in t.team_display_name]
    t['Opp'] = [team_code(n, year) for n in t.opponent_team_display_name]
    p, t = p[p.Tm.notna()], t[t.Tm.notna() & t.Opp.notna()]
    p = p.rename(columns=COUNTS)
    p['game_date'] = pd.to_datetime(p.game_date).dt.date
    t['game_date'] = pd.to_datetime(t.game_date).dt.date
    # 2017-18 (and a few other games) have no team turnover total: use the players' turnovers plus team turnovers.
    player_tov = p.groupby(['game_id', 'Tm']).TOV.sum()
    fallback = pd.Series(list(zip(t.game_id, t.Tm)), index=t.index).map(player_tov) + pd.to_numeric(t.team_turnovers, errors='coerce').fillna(0)
    t['total_turnovers'] = pd.to_numeric(t.total_turnovers, errors='coerce').fillna(fallback)
    season = stats[stats.Season == season_label(year)].drop_duplicates('PlayerID')
    p['PlayerID'] = p.athlete_id.map(match_ids(p, season))
    return p[p.PlayerID.notna()], t


def match_ids(p, season):
    full = p.groupby('athlete_id').agg(name=('athlete_display_name', 'first'), G=('game_id', 'nunique'), PTS=('PTS', 'sum'))
    full['key'] = full.name.map(name_key)
    season = season.assign(key=season['Player Name'].map(name_key))
    by_key = season.drop_duplicates('key', keep=False).set_index('key').PlayerID
    ids = full.key.map(by_key)
    pool = season[~season.PlayerID.isin(set(ids.dropna()))]
    for athlete in ids[ids.isna()].index:
        row = full.loc[athlete]
        near = pool[pool.PTS_T.sub(row.PTS).abs().le(2) & pool.G.sub(row.G).abs().le(1)]
        near = near[[difflib.SequenceMatcher(None, row.key, k).ratio() >= 0.6 for k in near.key]]
        if len(near) == 1:
            ids[athlete] = near.PlayerID.iloc[0]
    return ids.dropna().to_dict()


def team_totals(t):
    """Team totals, possessions and ratings over the given games."""
    opp = t[['game_id', 'Tm', 'field_goals_made', 'field_goals_attempted', 'free_throws_attempted', 'offensive_rebounds', 'defensive_rebounds',
             'total_turnovers', 'team_score']].rename(columns=lambda c: c if c in ('game_id',) else 'opp_' + c)
    g = t.merge(opp, left_on=['game_id', 'Opp'], right_on=['game_id', 'opp_Tm'], how='inner')
    def poss(fga, fta, orb, opp_drb, fg, tov):
        return fga + 0.4 * fta - 1.07 * orb / (orb + opp_drb).replace(0, np.nan) * (fga - fg) + tov
    g['poss'] = 0.5 * (poss(g.field_goals_attempted, g.free_throws_attempted, g.offensive_rebounds, g.opp_defensive_rebounds, g.field_goals_made, g.total_turnovers)
                       + poss(g.opp_field_goals_attempted, g.opp_free_throws_attempted, g.opp_offensive_rebounds, g.defensive_rebounds, g.opp_field_goals_made, g.opp_total_turnovers))
    g['win'] = g.team_score > g.opp_team_score
    agg = g.groupby('Tm').agg(games=('game_id', 'nunique'), wins=('win', 'sum'), poss=('poss', 'sum'), pts=('team_score', 'sum'), opp_pts=('opp_team_score', 'sum'),
                              FGA=('field_goals_attempted', 'sum'), FTA=('free_throws_attempted', 'sum'), TOV=('total_turnovers', 'sum'))
    agg['losses'] = agg.games - agg.wins
    agg['ORtg_team'] = 100 * agg.pts / agg.poss
    agg['DRtg_team'] = 100 * agg.opp_pts / agg.poss
    agg['pace'] = agg.poss / agg.games
    return agg


def player_rows(p, teams):
    """Per player-season totals and per-possession rates; traded players combined into one 2TM/3TM row."""
    stint = p.groupby(['PlayerID', 'Tm']).agg(G=('game_id', 'nunique'), GS=('starter', 'sum'), MP=('minutes', 'sum'),
                                              **{c: (c, 'sum') for c in COUNTS.values()}).reset_index()
    team_mp = p.groupby('Tm').minutes.sum()
    stint = stint.join(teams[['poss', 'FGA', 'FTA', 'TOV', 'ORtg_team', 'DRtg_team', 'pace']].add_prefix('tm_'), on='Tm')
    stint['tm_MP'] = stint.Tm.map(team_mp)
    stint['on_poss'] = stint.tm_poss * stint.MP / (stint.tm_MP / 5)
    stint['usg_num'] = (stint.FGA + 0.44 * stint.FTA + stint.TOV) * (stint.tm_MP / 5)
    stint['usg_den'] = stint.MP * (stint.tm_FGA + 0.44 * stint.tm_FTA + stint.tm_TOV)
    sums = ['G', 'GS', 'MP', *COUNTS.values(), 'on_poss', 'usg_num', 'usg_den']
    weighted = ['tm_ORtg_team', 'tm_DRtg_team', 'tm_pace']
    for c in weighted:
        stint[c + '_w'] = stint[c] * stint.MP
    stint['team_games'] = stint.Tm.map(teams.games)
    stint['team_min_share'] = stint.MP / (stint.tm_MP / 5)
    combined = stint.groupby('PlayerID').agg(**{c: (c, 'sum') for c in sums}, **{c + '_w': (c + '_w', 'sum') for c in weighted},
                                             teams=('Tm', 'nunique'), last_team=('Tm', 'last'), team_games=('team_games', 'mean'),
                                             min_share=('team_min_share', 'mean'))
    for c in weighted:
        combined[c.replace('tm_', '').replace('_team', '_tm')] = combined[c + '_w'] / combined.MP.replace(0, np.nan)
    combined['Tm'] = np.where(combined.teams > 1, combined.teams.astype(str) + 'TM', combined.last_team)
    combined['USG%'] = 100 * combined.usg_num / combined.usg_den.replace(0, np.nan)
    for c in RATES:
        combined['r_' + c] = 100 * combined[c] / combined.on_poss.replace(0, np.nan)
    return combined.reset_index()


def design(rows):
    """Regression inputs: per-100 rates relative to the season's minute-weighted league average, plus team context."""
    x = pd.DataFrame(index=rows.index)
    w = rows.MP.clip(lower=1)
    for c in RATES:
        rate = rows['r_' + c].fillna(0)
        x[c] = rate - np.average(rate, weights=w)
    x['TS'] = (rows.PTS / (2 * (rows.FGA + 0.44 * rows.FTA)).replace(0, np.nan)).fillna(0)
    x['TS'] -= np.average(x.TS, weights=w)
    x['USG'] = rows['USG%'].fillna(0) - np.average(rows['USG%'].fillna(0), weights=w)
    x['ORtg_tm'] = rows.ORtg_tm - np.average(rows.ORtg_tm.fillna(100), weights=w)
    x['DRtg_tm'] = rows.DRtg_tm - np.average(rows.DRtg_tm.fillna(100), weights=w)
    x['min_share'] = rows.MP / (rows.team_games.clip(lower=1) * 48)
    x['usg_ts'] = x.USG * x.TS
    x['usg2'] = x.USG ** 2 / 10
    x['pts_ast'] = x.PTS * x.AST / 10
    # League scoring level (uncentred) carries era shifts in ORtg/DRtg and win-share baselines.
    x['lg_rtg'] = np.average(rows.ORtg_tm.fillna(100), weights=w) - 105
    x['lg_pace'] = np.average(rows.pace.fillna(95), weights=w) - 95
    x['trb_ast'] = x.DRB * x.AST / 10
    x['blk_trb'] = x.BLK * x.DRB / 10
    x['stl_ast'] = x.STL * x.AST / 10
    x['drtg_share'] = x.DRtg_tm * x.min_share
    x['ortg_share'] = x.ORtg_tm * x.min_share
    return x.fillna(0)


def targets(rows, season):
    b = season.set_index('PlayerID').reindex(rows.PlayerID)
    y = pd.DataFrame(index=rows.index)
    for c in ('PER', 'OBPM', 'DBPM', 'ORtg', 'DRtg'):
        y[c] = b[c].to_numpy()
    mp = b.MP.replace(0, np.nan).to_numpy()
    y['OWS48'] = b.OWS.to_numpy() * 48 / mp
    y['DWS48'] = b.DWS.to_numpy() * 48 / mp
    return y


def full_season(year, stats):
    p, t = load_box(year, stats)
    teams = team_totals(t)
    rows = player_rows(p, teams)
    return rows, teams


def training_frame(years, stats):
    frames = []
    for year in years:
        rows, _ = full_season(year, stats)
        season = stats[stats.Season == season_label(year)].drop_duplicates('PlayerID')
        frames.append((year, rows, design(rows), targets(rows, season)))
    return frames


def ridge(x, y, w, alpha=1.0):
    xm = np.c_[np.ones(len(x)), x]
    reg = alpha * np.eye(xm.shape[1]); reg[0, 0] = 0
    xw = xm * w[:, None]
    return np.linalg.solve(xm.T @ xw + reg, xw.T @ y)


def fit_advanced(years=range(2002, 2027), stats=None, check=False):
    stats = history() if stats is None else stats
    frames = training_frame(list(years), stats)
    fits, report = {}, {}
    for target in TARGETS:
        parts = [(year, x.to_numpy(float), y[target].to_numpy(float), rows.MP.to_numpy(float)) for year, rows, x, y in frames]
        def stack(items):
            keep = [np.isfinite(yv) & (mp >= 100) for _, _, yv, mp in items]
            return (np.vstack([xv[k] for (_, xv, _, _), k in zip(items, keep)]), np.concatenate([yv[k] for (_, _, yv, _), k in zip(items, keep)]),
                    np.concatenate([mp[k] for (_, _, _, mp), k in zip(items, keep)]))
        x, y, w = stack(parts)
        fits[target] = ridge(x, y, w).tolist()
        if check:
            errors, totals = [], []
            for i, (year, xv, yv, mp) in enumerate(parts):
                tx, ty, tw = stack(parts[:i] + parts[i + 1:])
                coef = ridge(tx, ty, tw)
                keep = np.isfinite(yv) & (mp >= 500)
                pred = np.c_[np.ones(keep.sum()), xv[keep]] @ coef
                errors.append(((pred - yv[keep]) ** 2 * mp[keep]).sum()); totals.append(((yv[keep] - np.average(yv[keep], weights=mp[keep])) ** 2 * mp[keep]).sum())
            report[target] = 1 - sum(errors) / sum(totals)
    columns = list(frames[0][2].columns)
    CACHE.write_text(json.dumps(dict(columns=columns, coefficients=fits, years=[min(years), max(years)], loso_r2=report or None), indent=1))
    return fits, report


def advanced(rows):
    model = json.loads(CACHE.read_text())
    x = design(rows)[model['columns']].to_numpy(float)
    xm = np.c_[np.ones(len(x)), x]
    return pd.DataFrame({t: xm @ np.array(c) for t, c in model['coefficients'].items()}, index=rows.index)


def cutoff_date(year, month_day):
    month, day = map(int, month_day.split('-'))
    return date(year - 1 if month >= 9 else year, month, day)


def overlay(year, cutoff, stats=None, original_read_csv=pd.read_csv):
    """Frames shaped like current_season.build(year) from games before `cutoff` (datetime.date)."""
    stats = history(original_read_csv) if stats is None else stats
    p, t = load_box(year, stats)
    p, t = p[p.game_date < cutoff], t[t.game_date < cutoff]
    if t.empty:
        raise LookupError(f'no regular-season games before {cutoff}')
    teams_box = team_totals(t)
    rows = player_rows(p, teams_box)
    est = advanced(rows)
    season_games = PLANNED_GAMES.get(year, 82)
    season = stats[stats.Season == season_label(year)].drop_duplicates('PlayerID').set_index('PlayerID')

    # Teams: record to date, projected final record blended toward the preseason line.
    standings = original_read_csv(ROOT / 'conference_standings/team_standings.csv')
    conf = standings[standings.year == year].set_index('Tm').conference
    expect = original_read_csv(ROOT / 'data/preseason_wins/team_expectations.csv')
    expect = expect[expect.year == year].set_index('Tm')
    teams = teams_box[['games', 'wins', 'losses']].rename(columns=dict(games='games_to_date', wins='wins_to_date', losses='losses_to_date')).reset_index()
    teams['conference'] = teams.Tm.map(conf)
    pre = (teams.Tm.map(expect.preseason_win_total) / teams.Tm.map(expect.preseason_schedule_games)).fillna(0.5)
    remaining = (season_games - teams.games_to_date).clip(lower=0)
    rate = (teams.wins_to_date + PRIOR_GAMES * pre) / (teams.games_to_date + PRIOR_GAMES)
    teams['Season'] = season_label(year); teams['year'] = year
    teams['team_wins'] = teams.wins_to_date + remaining * rate
    teams['team_losses'] = season_games - teams.team_wins
    teams['team_wins_source'] = f'record to date blended with preseason line ({PRIOR_GAMES}-game prior)'
    teams['team_games'] = float(season_games)
    teams['win_percentage'] = teams.wins_to_date / teams.games_to_date
    teams['projected_win_pct'] = teams.team_wins + teams.win_percentage * 1e-3
    teams['source_playoff_seed_not_used'] = teams.groupby('conference').projected_win_pct.rank(ascending=False, method='first')
    teams['conference_rank'] = teams.groupby('conference').team_wins.rank(ascending=False, method='average')
    teams['conference_size'] = teams.groupby('conference').Tm.transform('size')
    teams['conference_standing'] = 1 - (teams.conference_rank - 1) / (teams.conference_size - 1)
    teams['league_rank'] = teams.team_wins.rank(ascending=False, method='average')
    teams['league_size'] = len(teams)
    teams['league_standing'] = 1 - (teams.league_rank - 1) / (teams.league_size - 1)

    # Players: Basketball Reference identity columns, box-score totals, rebuilt rates, projected like the live overlay.
    f = pd.DataFrame(dict(PlayerID=rows.PlayerID))
    f['Player Name'] = f.PlayerID.map(season['Player Name'])
    f['Season'] = season_label(year); f['Age'] = f.PlayerID.map(season.Age); f['Pos'] = f.PlayerID.map(season.Pos)
    f['Tm'] = rows.Tm.to_numpy()
    f['G'] = rows.G.to_numpy(float); f['GS'] = rows.GS.to_numpy(float); f['MP'] = rows.MP.to_numpy(float)
    g = f.G.replace(0, np.nan)
    for c in COUNTS.values():
        f[c + '_T'] = rows[c].to_numpy(float)
        f[c] = rows[c].to_numpy(float) / g
    f['Trp-Dbl'] = np.nan
    for c in RATES + ['TRB']:
        f[c + '_36'] = rows[c].to_numpy(float) * 36 / f.MP.replace(0, np.nan)
    f['FG%'] = rows.FG / rows.FGA.replace(0, np.nan)
    f['2P%'] = (rows.FG - rows['3P']) / (rows.FGA - rows['3PA']).replace(0, np.nan)
    f['3P%_S'] = rows['3P'] / rows['3PA'].replace(0, np.nan)
    f['eFG%'] = (rows.FG + 0.5 * rows['3P']) / rows.FGA.replace(0, np.nan)
    f['FT%'] = rows.FT / rows.FTA.replace(0, np.nan)
    f['TS%'] = rows.PTS / (2 * (rows.FGA + 0.44 * rows.FTA)).replace(0, np.nan)
    f['USG%'] = rows['USG%'].to_numpy(float)
    f['PER'] = est.PER.to_numpy(); f['OBPM'] = est.OBPM.to_numpy(); f['DBPM'] = est.DBPM.to_numpy()
    f['BPM'] = f.OBPM + f.DBPM
    f['ORtg'] = est.ORtg.to_numpy(); f['DRtg'] = est.DRtg.to_numpy()
    f['OWS'] = est.OWS48.to_numpy() * f.MP / 48; f['DWS'] = est.DWS48.to_numpy() * f.MP / 48
    f['WS'] = f.OWS + f.DWS; f['WS/48'] = f.WS * 48 / f.MP.replace(0, np.nan)
    team_games_to_date = rows.team_games.to_numpy(float)
    f['VORP'] = (f.BPM + 2) * (f.MP / (team_games_to_date * 240)) * team_games_to_date / 82
    for c in ('ORB%', 'DRB%', 'TRB%', 'AST%', 'STL%', 'BLK%', 'TOV%', '3PAr', 'FTr'):
        f[c] = np.nan
    f['AS_G'] = 0.0; f['AS_GS'] = 0.0
    f['games_to_date'] = f.G; f['games_started_to_date'] = f.GS; f['team_games_to_date'] = team_games_to_date
    remaining = (season_games - f.team_games_to_date).clip(lower=0)
    rate = (f.G / f.team_games_to_date).clip(upper=1)
    projected = f.G + rate * remaining
    f['games_out_entered'] = 0.0
    f['pace_games'] = (f.G * season_games / f.team_games_to_date).clip(upper=season_games)
    import current_season
    scale = (projected / f.G.replace(0, np.nan)).fillna(season_games / f.team_games_to_date)
    for column in current_season.SCALED:
        if column in f:
            f[column] = f[column] * scale
    f['G'] = f.G.clip(upper=season_games); f['GS'] = f.GS.clip(upper=season_games)
    f = f[f['Player Name'].notna()].reset_index(drop=True)

    defense = pd.DataFrame(dict(Season=season_label(year), year=year, Tm=teams_box.index, team_defensive_rating=teams_box.DRtg_team.to_numpy(),
                                source_wins=teams_box.wins.to_numpy(), source_losses=teams_box.losses.to_numpy()))
    defense['team_defensive_rank'] = defense.team_defensive_rating.rank(method='min')
    defense['source'] = 'ESPN box scores (sportsdataverse) before ' + cutoff.isoformat()
    defense['provider'] = 'Rebuilt from box scores'
    expectations = expect.reset_index()
    if expectations.empty:
        expectations = pd.DataFrame(columns=['Season', 'year', 'Tm', 'preseason_win_total', 'preseason_schedule_games'])
    net = teams_box.ORtg_team - teams_box.DRtg_team
    return dict(teams=teams, stats=f, defense=defense, expectations=expectations, team_net_rating=net, cutoff=cutoff, season_games=season_games)


if __name__ == '__main__':
    if '--check' in sys.argv:
        _, report = fit_advanced(check=True)
        print({k: round(v, 3) for k, v in report.items()})
    else:
        fit_advanced(); print('wrote', CACHE)
