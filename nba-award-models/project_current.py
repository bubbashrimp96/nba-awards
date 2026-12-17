"""Project the in-progress season's top five for every award and embed them in the dashboard.

Run after fetch_current.py:  python3 project_current.py [--year 2027]
Uses each award's final fitted coefficients (trained on every completed season); nothing is refitted.
Must run in its own process: current_season.install() patches file reads before models load.
"""
from pathlib import Path
from datetime import datetime, timezone
import argparse, json, re, sys
import numpy as np
import injury_risk  # before current_season.install(): keeps the unpatched CSV reader for injury history

ROOT = Path(__file__).resolve().parent
PAGE = ROOT / 'output/artifacts/nba-award-models-browser.html'
OUTPUT = ROOT / 'output/artifacts/projections.json'
TOP = 5
MARKET_TOP = 10
MIN_PPG = {'MIP': 13.0, 'SMOY': 11.5}
# MIP is a breakout award: no winner since 1986 had been an All-Star, and none had a quality (mean PPG/BPM
# percentile) above 0.894 in either of the two seasons before. Players already at 0.95+ are out of the pool.
MIP_MAX_PRIOR_QUALITY = 0.95


DISPLAY_SWAP = {'availability_exponential': 'games_below_threshold', 'ppg_rank_exponential': 'ppg_rank', 'ws48_rank_exponential': 'ws48_rank',
                'league_standing': 'league_rank', 'conference_standing': 'conference_rank'}
CLUTCH_COLUMNS = ['clutch_record', 'gp', 'clutch_pts', 'clutch_fg_pct', 'clutch_plus_minus', 'clutch_win_pct', 'team_wins']
COACH_COLUMNS = ['record_to_date', 'team_wins', 'team_net_rating', 'expected_team_wins', 'wins_above_expectation', 'conference_seed', 'top4_seed', 'prior_coy_same_team', 'flow_top4_record', 'flow_exceeded_expectations', 'flow_tier']


def display_columns(features):
    """Every model input, shown in readable units (as on the Model vs Actual player tables)."""
    columns = ['games_to_date']
    for feature in features:
        shown = DISPLAY_SWAP.get(feature, feature)
        for item in {'allstar_jump_fit': ['quality', shown], 'origin_fit': ['quality_prior', shown]}.get(feature, [shown]):
            if item not in columns:
                columns.append(item)
        if feature == 'surprise_PTS' and 'expected_PTS' not in columns:
            columns.insert(len(columns) - 1, 'expected_PTS')
        if feature == 'team_wins' and 'wins_above_expectation' in features and 'expected_team_wins' not in features:
            columns.append('expected_team_wins')
    front = ['games_to_date', 'G', 'team_wins', 'expected_team_wins', 'wins_above_expectation', 'team_defensive_rank', 'conference_seed', 'league_rank', 'conference_rank']
    back = ['games_below_threshold', 'ppg_rank', 'ws48_rank']
    return [c for c in front if c in columns] + [c for c in columns if c not in front + back] + [c for c in back if c in columns]


def number(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if np.isfinite(value) else None


def top_rows(frame, scores, columns, name_column='Player Name', extra=None, shares=None):
    from scipy.special import softmax
    if shares is None:
        shares = softmax(scores)
    else:
        scores = shares  # rank by the simulated share
    order = np.argsort(-scores, kind='stable')[:TOP]
    rows = []
    for rank, index in enumerate(order, 1):
        row = frame.iloc[index]
        item = dict(rank=rank, player=str(row[name_column]), team=str(row.get('Tm', '')), share=float(shares[index]),
                    inputs={})
        if extra:
            item.update(extra(row))
        for c in columns:
            if c in item:
                item['inputs'][c] = item[c]
            elif c in row.index:
                item['inputs'][c] = row[c] if isinstance(row[c], str) else number(row[c])
            else:
                item['inputs'][c] = None
        rows.append(item)
    # Every candidate's model rank and share, so market favourites outside the top five can be placed.
    full = np.argsort(-scores, kind='stable')
    ranking = [dict(rank=rank, player=str(frame.iloc[i][name_column]), team=str(frame.iloc[i].get('Tm', '')), share=float(shares[i]))
               for rank, i in enumerate(full, 1)]
    return rows, len(frame), ranking


def player_awards(year, stats):
    played = stats.set_index('PlayerID').games_to_date
    started = stats.set_index('PlayerID').games_started_to_date
    from revised_award_core import load_namespace, features_for
    models = json.loads((ROOT / 'revised_awards/models.json').read_text())
    result = {}
    availability = None
    for award in ('MVP', 'ROY', 'DPOY', 'MIP', 'SMOY'):
        model = models[award]
        ns = load_namespace(award)
        columns = features_for(award)
        assert columns == model['features'], (award, columns, model['features'])
        groups = ns['make_groups'](columns)
        group = next((g for g in groups if g['year'] == year), None)
        if group is None:
            result[award] = dict(error='No eligible candidates yet (needs a 20-game projected pace)')
            continue
        scores = np.einsum('ij,j->i', group['x'], np.array(model['coefficients']))
        frame = group['g']
        if award in MIN_PPG:
            eligible = frame.PTS.ge(MIN_PPG[award]).to_numpy()
            frame, scores = frame.loc[eligible].copy(), scores[eligible]
            if frame.empty:
                result[award] = dict(error=f'No {award} candidates averaging at least {MIN_PPG[award]:g} PPG yet')
                continue
        if award == 'MIP':
            from revised_award_core import player_quality
            quality = player_quality().sort_values(['PlayerID', 'year'])
            quality['quality_2_back'] = quality.groupby('PlayerID').quality.shift(2)
            back = quality[quality.year == year].set_index('PlayerID').quality_2_back
            established = np.fmax(frame.quality_prior.to_numpy(float), frame.PlayerID.map(back).to_numpy(float))
            keep = ~(established >= MIP_MAX_PRIOR_QUALITY)
            excluded = frame.loc[~keep, 'Player Name'].tolist()
            frame, scores = frame.loc[keep].copy(), scores[keep]
        if availability is None:
            availability = injury_risk.Availability(year, stats)
        shares = None
        if award in injury_risk.RULE_AWARDS:
            import current_season
            from revised_award_core import availability_curve
            shares, p65 = injury_risk.simulated_shares(award, group, frame, model['coefficients'], columns, availability,
                                                       set(current_season.SCALED), availability_curve)
            risk = dict(zip(frame.PlayerID, 1 - p65))
        else:
            risk = availability.risk(frame.PlayerID.to_numpy())
        def games(row):
            values=dict(games_to_date=number(played.get(row['PlayerID'])))
            values['injury_risk']=float(risk[row['PlayerID']])
            if award=='SMOY':values['games_started_to_date']=number(started.get(row['PlayerID']))
            return values
        shown = display_columns(columns)
        if award=='SMOY':shown.insert(shown.index('games_to_date')+1,'games_started_to_date')
        shown.insert(shown.index('games_to_date')+1,'injury_risk')
        rows, pool, ranking = top_rows(frame, scores, shown, extra=games, shares=shares)
        result[award] = dict(top=rows, pool_size=pool, features=columns, columns=shown, _ranking=ranking)
        if award in MIN_PPG:
            result[award]['eligibility_note'] = f'{"6MOY" if award == "SMOY" else award} eligibility: at least {MIN_PPG[award]:g} PPG this season. Historical comparisons apply the same cutoff using the original prior-season fitted weights.'
        if award == 'MIP':
            result[award]['eligibility_note'] += (f' Already-established players are excluded: quality (mean PPG/BPM percentile) of {MIP_MAX_PRIOR_QUALITY:g}+ in either of the two previous seasons'
                                                  f' (no winner since 1986 was above 0.894). Excluded now: {", ".join(excluded) or "none"}.')
        if award in injury_risk.RULE_AWARDS:
            result[award]['injury_note'] = (f'Injury risk = chance of finishing below {injury_risk.RULE_GAMES} games. Shares average {injury_risk.SIMULATIONS:,} simulated rest-of-season availabilities '
                                            f'(each player\'s last {injury_risk.HISTORY} seasons plus games played so far); a player is ineligible in any simulation below {injury_risk.RULE_GAMES} games.')
        else:
            result[award]['injury_note'] = (f'Injury risk = chance of finishing below {injury_risk.RULE_GAMES} games, from each player\'s last {injury_risk.HISTORY} seasons plus games played so far. '
                                            f'Shown for reference only: {"6MOY" if award == "SMOY" else award} has no games minimum, so it does not change the shares.')
    return result


def clutch(year, stats=None):
    import build_clutch
    model = json.loads((ROOT / 'clutch_model/model.json').read_text())
    data = build_clutch.candidates()
    frame = data[data.year == year].sort_values('clutch_pts', ascending=False).reset_index(drop=True)
    if frame.empty:
        return dict(error='No clutch stats for this season yet — paste them from NBA.com')
    scores = np.einsum('ij,j->i', build_clutch.design(frame), np.array(model['coefficients']))
    columns = list(CLUTCH_COLUMNS)
    risk = {}
    if stats is not None:
        from fetch_odds import name_key
        ids = stats.assign(k=stats['Player Name'].map(name_key)).drop_duplicates('k').set_index('k').PlayerID
        matched = frame.player.map(name_key).map(ids)
        found = matched.dropna()
        values = injury_risk.Availability(year, stats).risk(found.to_numpy())
        risk = {frame.player[i]: float(values[pid]) for i, pid in found.items()}
        columns.insert(columns.index('gp') + 1, 'injury_risk')
    rows, pool, ranking = top_rows(frame, scores, columns, name_column='player',
                          extra=lambda row: dict(clutch_record=f'{int(row.w)}-{int(row.l)}', games_to_date=int(row.gp),
                                                 **({'injury_risk': risk.get(row.player)} if stats is not None else {})))
    meta = json.loads((ROOT / 'data/clutch/current_meta.json').read_text()) if (ROOT / 'data/clutch/current_meta.json').exists() else {}
    return dict(top=rows, pool_size=pool, features=model['features'], columns=columns, _ranking=ranking, data_as_of=meta.get('pasted_at', 'captured 2026-11-12 from nba.com'),
                injury_note=(f'Injury risk = chance of finishing below {injury_risk.RULE_GAMES} games (season games, not clutch games), from each player\'s last {injury_risk.HISTORY} seasons plus games played so far. '
                             'Shown for reference: the clutch model does not apply the 65-game rule to its shares yet.') if stats is not None else None)


def coach(year):
    import build_coy
    model = json.loads((ROOT / 'coy_model/model.json').read_text())
    pool, _ = build_coy.build_pool()
    frame = pool[pool.year == year].reset_index(drop=True)
    scores = np.einsum('ij,j->i', build_coy.design(frame), np.array(model['coefficients']))
    rows, size, ranking = top_rows(frame, scores, COACH_COLUMNS, name_column='coach',
                          extra=lambda row: dict(record_to_date=f'{int(row.wins)}-{int(row.losses)}'))
    return dict(top=rows, pool_size=size, features=model['features'], columns=COACH_COLUMNS, _ranking=ranking)


def attach_voter_leans(year, awards, stats, teams):
    """Last season's voters' ballot leans (voter_leans.py) applied to this season's model candidates."""
    path = ROOT / 'output/artifacts/voter-leans.json'
    if not path.exists():
        return
    import pandas as pd
    import voter_leans
    from build_award_ballots import ballot_key
    from build_voting_tendencies import FIELDS, DELTAS, POSITION, number as num
    leans = json.loads(path.read_text())
    wins = teams.set_index('Tm').team_wins.to_dict()
    label = stats.Season.iloc[0]
    history = pd.read_csv(ROOT / 'data/basketball_stats.csv')
    seasons = sorted(s for s in history.Season.unique() if s < label)
    prior = history[history.Season.eq(seasons[-1])].drop_duplicates('PlayerID').set_index('PlayerID') if seasons else None
    rows = {}
    for _, row in stats.iterrows():
        entry = dict(pos=POSITION.get(str(row['Pos']).split('-')[0]), team=row['Tm'])
        entry.update({field: num(row[column]) for field, column in FIELDS.items()})
        entry['wins'] = num(wins.get(row['Tm']))
        before = prior.loc[row['PlayerID']] if prior is not None and row['PlayerID'] in prior.index else None
        for field in DELTAS:
            old = None if before is None else num(before[FIELDS[field]])
            entry['d_' + field] = None if old is None or entry[field] is None else round(entry[field] - old, 3)
        rows[ballot_key(row['Player Name'])] = entry
    for award, item in awards.items():
        if award not in leans or not item.get('_ranking'):
            continue
        try:
            item['voter_lean'] = voter_leans.project(award, leans, item['_ranking'], rows)
        except Exception as error:
            item['voter_lean'] = dict(error=f'{type(error).__name__}: {error}')


HISTORY_TOP = 15
HISTORY_FIELDS = ['generated_at', 'award', 'rank', 'name', 'team', 'share', 'source']


def model_history_path(year):
    return ROOT / f'data/current/{year}/model_history.csv'


def record_model_history(year, awards, generated_at):
    """Append this run's model shares (each award's top HISTORY_TOP) to model_history.csv, so the
    model's share can be charted over time next to the market. Must run before attach_odds drops _ranking."""
    import csv
    path = model_history_path(year)
    new = not path.exists()
    with path.open('a', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=HISTORY_FIELDS)
        if new:
            writer.writeheader()
        for award, item in awards.items():
            for row in (item.get('_ranking') or [])[:HISTORY_TOP]:
                writer.writerow(dict(generated_at=generated_at, award=award, rank=row['rank'], name=row['player'],
                                     team=row.get('team', ''), share=round(row['share'], 6), source='refresh'))


def attach_odds(year, awards):
    """Merge the latest fetch_odds.py snapshot: a market price on each model row, and the market's own top five."""
    path = ROOT / f'data/current/{year}/odds.json'
    if not path.exists():
        return None
    from fetch_odds import name_key
    odds = json.loads(path.read_text())
    from reference_odds import chart_reference
    chart_path = ROOT / f'data/current/{year}/odds_movement.json'
    chart_history = json.loads(chart_path.read_text()) if chart_path.exists() else {}
    for award, item in awards.items():
        ranking = item.pop('_ranking', [])
        market = odds['awards'].get(award)
        if not market or item.get('error'):
            continue
        market.setdefault('references', {})['oddschecker'] = chart_reference(chart_history, award)
        from reference_odds import reference_rows
        quotes = reference_rows(market, name_key)
        # Market (Model top five row, Market top ten) = equal-weight mean of every sportsbook price:
        # Sportsbet, Neds and each Oddschecker US book. Exchanges are excluded here but stay in the chart's Combined.
        books = {}
        for q in quotes:
            au = {k: 1 / q[k] for k in ('sportsbet', 'neds') if q.get(k, 0) > 1}
            us = [1 / v for k, v in q.items() if k.startswith('oc_') and k != 'oc_movement' and isinstance(v, (int, float)) and v > 1]
            probs = list(au.values()) + us
            if probs:
                src = {k: round(v, 4) for k, v in au.items()}
                if us:
                    src.update(us_books=round(sum(us) / len(us), 4), us_n=len(us))
                books[name_key(q['name'])] = dict(name=q['name'], market=sum(probs) / len(probs), sources=src)
        for row in item['top']:
            p = books.get(name_key(row['player']))
            row['market'] = p['market'] if p else None
            row['market_sources'] = p['sources'] if p else {}
        item['_market_prices'] = {p['name']: p['market'] for p in books.values()}  # every priced player, for the Form tracker
        model = {name_key(r['player']): r for r in ranking}
        ranked = sorted(books.items(), key=lambda kv: (-kv[1]['market'], kv[1]['name']))[:MARKET_TOP]
        item['market_top'] = [dict(rank=i, player=model[k]['player'] if k in model else p['name'], market=p['market'], market_sources=p['sources'], wide=False,
                                   model_rank=model[k]['rank'] if k in model else None,
                                   model_share=model[k]['share'] if k in model else None,
                                   team=model[k]['team'] if k in model else None)
                              for i, (k, p) in enumerate(ranked, 1)]
        item['market_links'] = {k: v for k, v in market['sources'].items() if k in ('sportsbet', 'neds')}
        item['bookmaker_quotes'] = quotes
        item['reference_links'] = market.get('references', {})
    return dict(fetched_at=odds['fetched_at'], method=odds['method'], errors=odds.get('errors', []))


MOVEMENT_PLAYERS = 10


def attach_teams(year, awards):
    """Resolve chart and market names against the full roster, including ineligible players."""
    import gzip
    from bs4 import BeautifulSoup
    from fetch_odds import name_key
    teams = {}
    for page, name_field, team_field in [('per_game', 'name_display', 'team_name_abbr'), ('coaches', 'coach', 'team')]:
        path = ROOT / f'data/current/{year}/raw/{page}.html.gz'
        if not path.exists():
            continue
        soup = BeautifulSoup(gzip.decompress(path.read_bytes()).decode().replace('<!--', '').replace('-->', ''), 'html.parser')
        for row in soup.select('table tbody tr'):
            name = row.find(attrs={'data-stat': name_field})
            team = row.find(attrs={'data-stat': team_field})
            if name and team:
                code = team.get_text(strip=True)
                if code and code not in ('TOT', '2TM', '3TM', '4TM', '5TM'):
                    # The last team stint is the current team for traded players.
                    teams[name_key(name.get_text(strip=True).replace('*', ''))] = code
    overrides = ROOT / f'data/current/{year}/team_overrides.json'
    if overrides.exists():
        for row in json.loads(overrides.read_text()):
            teams.setdefault(name_key(row['player']), row['team'])
    for item in awards.values():
        for rows in [item.get('top', []), item.get('market_top', []), item.get('bookmaker_quotes', []), item.get('movement', {}).get('players', [])]:
            for row in rows:
                team = teams.get(name_key(row.get('player', row.get('name', ''))))
                if team:
                    row['team'] = team


def model_history_by_day(year, award, axis):
    """model_history.csv on the movement axis: per player (by name_key) the last saved model share of each day,
    and the axis indices whose value came from a backfilled copy (scored by older model code)."""
    import csv
    from fetch_odds import name_key
    path = model_history_path(year)
    if not path.exists():
        return {}
    index = {day: i for i, day in enumerate(axis)}
    latest = {}
    for row in csv.DictReader(path.open()):
        i = index.get(row['generated_at'][:10])
        if row['award'] != award or i is None:
            continue
        key = (name_key(row['name']), i)
        if key not in latest or row['generated_at'] >= latest[key][0]:
            latest[key] = (row['generated_at'], float(row['share']), row['source'] != 'refresh')
    out = {}
    for (name, i), (_, share, approx) in latest.items():
        values, rough = out.setdefault(name, ([None] * len(axis), []))
        values[i] = round(share, 4)
        if approx:
            rough.append(i)
    return {k: (v, sorted(r)) for k, (v, r) in out.items()}


def attach_movement(year, awards):
    """Daily odds movement from fetch_odds_history.py, as aligned arrays per player and source.

    combined = mean of the sources pricing the player that day (each source carried forward within its own range),
    with no additional field scaling or margin adjustment. Keeps the current top players plus anyone who led.
    """
    path = ROOT / f'data/current/{year}/odds_movement.json'
    from fetch_odds import name_key
    from datetime import date, timedelta
    from bookmaker_movement import merge_bookmaker_history, merge_latest_market_snapshot, CONSENSUS_SOURCES
    data = json.loads(path.read_text()) if path.exists() else dict(awards={}, fetched_at=None, method='Saved odds snapshots', errors=[])
    data = merge_bookmaker_history(data, ROOT / f'data/current/{year}/bookmaker_odds_history.csv', ROOT / f'data/current/{year}/odds.json')
    odds_path = ROOT / f'data/current/{year}/odds.json'
    if odds_path.exists():
        data = merge_latest_market_snapshot(data, json.loads(odds_path.read_text()))
    for award, item in awards.items():
        source = data['awards'].get(award)
        if not source or item.get('error') or not source['players']:
            continue
        # One row per player even when books spell the name differently (fetch_odds.NAME_ALIASES).
        merged = {}
        for p in source['players']:
            row = merged.setdefault(name_key(p['name']), dict(p, sources={}))
            for s, points in p['sources'].items():
                row['sources'].setdefault(s, {}).update(points or {})
        source = dict(source, players=list(merged.values()))
        days = sorted({d for p in source['players'] for s in p['sources'].values() for d in s})
        if not days:
            continue
        axis, d = [], date.fromisoformat(days[0])
        while d <= date.fromisoformat(days[-1]):
            axis.append(d.isoformat()); d += timedelta(days=1)
        names = sorted({s for p in source['players'] for s in p['sources']}, key=lambda s: ['sportsbet', 'neds', 'sportsbooks', 'polymarket', 'kalshi'].index(s) if s in ['sportsbet', 'neds', 'sportsbooks', 'polymarket', 'kalshi'] else 99)
        filled = []
        for p in source['players']:
            series, seen = {}, {}
            for s, points in p['sources'].items():
                if points:
                    seen[s] = [i for i, day in enumerate(axis) if day in points]
                if not points:
                    continue
                start, end, last, out = min(points), max(points), None, []
                for day in axis:
                    last = points.get(day) if s in ('sportsbet', 'neds') or day == source.get('snapshot_date') else points.get(day, last) if start <= day <= end else None
                    out.append(last)
                series[s] = out
            # the model's spelling (Dončić, not the exchanges' Doncic) when the player is in its pool
            model_names = {name_key(r['player']): r['player'] for r in item.get('_ranking', [])}
            seen['combined'] = sorted({i for k, v in seen.items() if k in CONSENSUS_SOURCES for i in v})
            filled.append((model_names.get(name_key(p['name']), p['name']), series, seen))
        combined = []
        for i in range(len(axis)):
            raw = []
            for _, series, _ in filled:
                vals = [v[i] for s, v in series.items() if s in CONSENSUS_SOURCES and v[i] is not None]
                raw.append(sum(vals) / len(vals) if vals else None)
            combined.append(raw)
        rows = []
        history = model_history_by_day(year, award, axis)
        for j, (name, series, seen) in enumerate(filled):
            comb = [combined[i][j] for i in range(len(axis))]
            if source.get('snapshot_date') in axis:
                snap = axis.index(source['snapshot_date'])
                comb[snap] = source.get('snapshot_market', {}).get(name_key(name))
                if comb[snap] is not None and snap not in seen['combined']:
                    seen['combined'] = sorted(seen['combined'] + [snap])
            row = dict(player=name, combined=comb, **{k: series.get(k) for k in names}, seen=seen)
            if name_key(name) in history:
                row['model'], row['model_approx'] = history[name_key(name)]
            rows.append(row)
        last = lambda r: next((v for v in reversed(r['combined']) if v is not None), 0)
        leaders = set()
        for i in range(len(axis)):
            j = max(range(len(rows)), key=lambda j: rows[j]['combined'][i] or 0)
            if (rows[j]['combined'][i] or 0) >= 0.05:  # a 'leader' among an all-1% opening field is noise
                leaders.add(j)
        keep = sorted(rows, key=lambda r: -last(r))[:MOVEMENT_PLAYERS]
        keep += [rows[j] for j in leaders if rows[j] not in keep]
        model_top = {name_key(r['player']) for r in item.get('top', [])}
        required = model_top | set(source.get('snapshot_top', []))
        keep += [r for r in rows if name_key(r['player']) in required and r not in keep]
        round4 = lambda xs: [round(x, 4) if x is not None else None for x in xs] if xs else None
        item['movement'] = dict(dates=axis, sources=names, links=source['links'], books=source['books'],
                                snapshot_date=source.get('snapshot_date'), players=keep)
    return dict(fetched_at=data['fetched_at'], method=data['method'], errors=data.get('errors', []))


def injury_rows(year, stats):
    """Entered absences with their effect on projected games (the model inputs scale with them)."""
    import current_season
    by_id = stats.set_index('PlayerID')
    entries = current_season.injuries(year)
    latest = current_season.current_teams(year) if entries else {}
    played = current_season.standings(year).set_index('Tm').games_to_date if entries else {}
    rows = []
    for player_id, entry in entries.items():
        row = dict(PlayerID=player_id, player=entry.get('player', player_id), start=entry.get('start'), end=entry.get('end'),
                   games_out=entry.get('games_out'), rest_of_season=bool(entry.get('rest_of_season')), note=entry.get('note', ''),
                   entered_at=entry.get('entered_at'))
        if player_id in by_id.index:
            r = by_id.loc[player_id]
            team = latest.get(player_id, str(r.Tm))
            detail = current_season.absence_games(year, team, entry, played.get(team, r.team_games_to_date))
            row.update(team=team, games_to_date=number(r.games_to_date), games_out_applied=number(r.games_out_entered),
                       first_missed=detail.get('first'), last_missed=detail.get('last'), unscheduled_included=detail.get('unscheduled_included', 0),
                       pace_games=number(r.pace_games), projected_games=number(r.G))
        else:
            row['missing'] = True
        rows.append(row)
    return sorted(rows, key=lambda r: r['player'])


def team_calendar(year, teams):
    """Each team's not-yet-played scheduled dates, so the page can preview games missed for a date range."""
    import current_season
    calendar = current_season.schedule(year)
    if calendar is None:
        return None
    played = teams.set_index('Tm').games_to_date
    out = {}
    for tm in sorted(teams.Tm):
        dates = sorted(g['date'] for g in calendar['games'] if tm in (g['away'], g['home']))
        out[tm] = dict(played=int(played[tm]), remaining=max(82 - int(played[tm]), 0), upcoming=dates[int(played[tm]):])
    return dict(fetched_at=calendar['fetched_at'], source=calendar['source'], teams=out)


def player_list(stats, year):
    import current_season
    latest = current_season.current_teams(year)
    frame = stats[stats.games_to_date.fillna(0) > 0].sort_values('PTS', ascending=False)
    return [dict(id=pid, name=str(name), team=latest.get(pid, str(tm)), g=int(g)) for pid, name, tm, g in
            zip(frame.PlayerID, frame['Player Name'], frame.Tm, frame.games_to_date)]


def embed(projections):
    html = PAGE.read_text()
    blob = 'const awardProjections=' + json.dumps(projections, ensure_ascii=False, separators=(',', ':')) + ';\n'
    html = re.sub(r'const awardProjections=.*?;\n', '', html)
    html = html.replace('const guideRoot=', blob + 'const guideRoot=', 1)
    PAGE.write_text(html)


def main(year):
    import current_season
    overlay = current_season.install(year)
    teams, stats = overlay['teams'], overlay['stats']
    from league_projections import standings as build_standings, allstars as build_allstars
    espn = json.loads(current_season.raw(year, 'espn_standings.json').read_text())
    team_names = {current_season.ESPN_ALIASES.get(entry['team']['abbreviation'],entry['team']['abbreviation']):entry['team'].get('displayName',entry['team'].get('name','')) for conference in espn['children'] for entry in conference['standings']['entries']}
    # Combined traded-player stats remain combined; assign their last listed team stint.
    from bs4 import BeautifulSoup
    import gzip
    page=BeautifulSoup(gzip.decompress(current_season.raw(year,'per_game.html.gz').read_bytes()).decode(),'html.parser')
    current_teams={}
    for row in page.select('tbody tr'):
        player=row.select_one('[data-stat="name_display"] a');team=row.select_one('[data-stat="team_name_abbr"]')
        if player and team and team.get_text(strip=True) in set(teams.Tm):current_teams[player['href'].split('/')[-1].split('.')[0]]=team.get_text(strip=True)
    league_standings=build_standings(teams,team_names)
    team_totals=ROOT/f'data/current/{year}/team_win_totals.json'
    if team_totals.exists():league_standings['market_fetched_at']=json.loads(team_totals.read_text()).get('fetched_at')
    all_stars=build_allstars(stats,teams,team_names,current_teams)
    awards = player_awards(year, stats)
    awards['CPOY'] = clutch(year, stats)
    awards['COY'] = coach(year)
    import calibration
    calibration.apply(awards, float(teams.games_to_date.mean()))
    attach_voter_leans(year, awards, stats, teams)
    generated_at = datetime.now(timezone.utc).isoformat(timespec='seconds')
    try:
        record_model_history(year, awards, generated_at)
    except Exception as error:  # history is a side record; it must never block a projection
        print(f'model history not saved: {type(error).__name__}: {error}')
    movement = attach_movement(year, awards)  # before attach_odds, which drops the internal rankings
    model_rankings = {award: list(item.get('_ranking') or []) for award, item in awards.items()}
    odds = attach_odds(year, awards)
    import game_logs
    try:
        form = game_logs.build(year, awards, model_rankings, stats)
    except Exception as error:  # the form tracker is a side page; it must never block a projection
        form = dict(error=f'{type(error).__name__}: {error}')
    for item in awards.values():
        item.pop('_ranking', None)
        item.pop('_market_prices', None)
    manifest_path = ROOT / f'data/current/{year}/raw/manifest.json'
    manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}
    projections = dict(
        season=current_season.season_label(year), generated_at=generated_at,
        team_games=dict(min=int(teams.games_to_date.min()), max=int(teams.games_to_date.max())),
        team_wins_sources={k: sorted(teams.Tm[teams.team_wins_source == k]) for k in teams.team_wins_source.unique()},
        sources={name: dict(url=item['url'], fetched_at=item['fetched_at']) for name, item in manifest.items()},
        expectations_proxy=bool(overlay['expectations'].proxy.all()),
        expectations_source=str(overlay['expectations'].source.iloc[0]),
        method='Player stats projected to an 82-game pace (games, minutes and counting totals scaled by 82 / team games), '
               'less any absence entered on this page (team games inside the entered dates on the 2026–27 schedule; the rest at the player’s current participation rate). '
               'Projected team wins = the betting market’s expected final wins from sportsbook over/under win totals (lean priced in); '
               'league and conference positions and seeds rank teams by those wins. '
               'Scored with each award’s final model fitted on all completed seasons. Shares are tempered to the in-season backtest (calibration.py) where that improved accuracy at this stage of the season; Clutch POY is uncalibrated.',
        odds=odds, movement=movement, awards=awards, conference_standings=league_standings, all_stars=all_stars,
        injuries=injury_rows(year, stats), players=player_list(stats, year), calendar=team_calendar(year, teams),
        game_logs=form)
    attach_teams(year, awards)
    OUTPUT.write_text(json.dumps(projections, ensure_ascii=False, indent=1) + '\n')
    embed(projections)
    for award, item in awards.items():
        print(award, item.get('error') or [(r['player'], round(r['share'], 3)) for r in item['top']])
    return projections


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--year', type=int, default=2027)
    args = parser.parse_args()
    try:
        main(args.year)
    except Exception as error:
        import traceback; traceback.print_exc(); sys.exit(1)
