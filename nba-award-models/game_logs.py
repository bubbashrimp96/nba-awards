"""Form tracker data: every game this season for players in the award conversation.

Candidates = top 10 by model and top 10 by market for each player award (MVP, ROY, DPOY, MIP, 6MOY, Clutch POY).
Game rows come from ESPN box scores (sportsdataverse player_box_<year>.parquet, fetched by fetch_current.py),
matched by accent-insensitive name. Each award entry carries the combined market series from the odds movement
so the page can compare a hot or cold run with how the price has moved.
"""
from datetime import date, timedelta
import numpy as np
import pandas as pd

import current_season
from inseason import name_key, team_code

AWARDS = ('MVP', 'ROY', 'DPOY', 'MIP', 'SMOY', 'CPOY')
TOP = 10


def number(value, digits=None):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    if not np.isfinite(value):
        return None
    return round(value, digits) if digits is not None else value


def candidates(awards, model_rankings):
    """{key: {name, awards: {award: {...}}}} from model top 10 and market top 10."""
    people = {}
    for award in AWARDS:
        item = awards.get(award) or {}
        ranking = model_rankings.get(award) or []
        model = {name_key(r['player']): r for r in ranking}
        market = [r for r in item.get('market_top') or [] if r.get('player') and r['player'] != 'Field']
        market_rank = {name_key(r['player']): r for r in market}
        # Players priced by the market but outside its top 10 still carry a price on the model's rows.
        priced = {name_key(n): v for n, v in (item.get('_market_prices') or {}).items()}
        chosen = [name_key(r['player']) for r in ranking[:TOP]] + [name_key(r['player']) for r in market[:TOP]]
        movement = item.get('movement') or {}
        days = movement.get('dates') or []
        # Awards start tracking on different days, so keep each series keyed by date until build() aligns them.
        series = {name_key(p['player']): dict(zip(days, p.get('combined') or [])) for p in movement.get('players') or []}
        for key in dict.fromkeys(chosen):
            m, k = model.get(key), market_rank.get(key)
            person = people.setdefault(key, dict(name=(m or k)['player'], team=(m or k).get('team'), awards={}))
            person['awards'][award] = dict(
                model_rank=m['rank'] if m else None, model_share=number(m['share'], 4) if m else None,
                market_rank=k['rank'] if k else None, market=number(k['market'] if k else priced.get(key), 4),
                series=series.get(key) or None)
    return people


def reason(text):
    """ESPN's DNP reason in sentence case: 'LEFT SHOULDER SORENESS' -> 'Left shoulder soreness'."""
    text = ' '.join(str(text or '').split())
    return text[:1].upper() + text[1:].lower() if text and text.lower() not in ('nan', 'none') else None


def missing(rows, team_games):
    """Games the player's team played that have no box-score row for him (ESPN often omits players ruled out)."""
    seen = set(rows.game_id)
    stints = list(zip(rows.date, rows.Tm))
    out = []
    for g in team_games[team_games.Tm.isin(set(rows.Tm))].itertuples():
        if g.game_id in seen:
            continue
        # The team he was on at that date: his last row on or before it, else his first row.
        before = [tm for d, tm in stints if d <= g.date]
        if (before[-1] if before else stints[0][1]) != g.Tm:
            continue
        out.append(dict(d=g.date.isoformat(), tm=g.Tm, opp=g.Opp, h=int(g.home_away == 'home'), w=int(bool(g.team_winner)),
                        dnp=1, s=0, min=None, pts=None, reb=None, ast=None, stl=None, blk=None,
                        sc=[number(g.team_score), number(g.opponent_team_score)], why='Not in box score', nb=1))
    return out


def season_lines(stats):
    """{key: Basketball Reference season line}: per-game PTS/TRB/AST/STL/BLK, PER and WS/48."""
    if stats is None:
        return {}
    frame = stats.assign(key=stats['Player Name'].map(name_key)).sort_values('MP', ascending=False).drop_duplicates('key')
    return {r.key: dict(pts=number(r.PTS, 1), reb=number(r.TRB, 1), ast=number(r.AST, 1), stl=number(r.STL, 1),
                        blk=number(r.BLK, 1), per=number(r.PER, 1), ws48=number(r['WS/48'], 3))
            for _, r in frame.iterrows()}


def build(year, awards, model_rankings, stats=None):
    path = current_season.raw(year, 'player_box.parquet')
    if not path.exists():
        return dict(error='No box scores fetched yet: refresh data.')
    box = pd.read_parquet(path)
    box = box[box.season_type == 2].copy()
    box['key'] = box.athlete_display_name.map(name_key)
    box['date'] = pd.to_datetime(box.game_date).dt.date
    box['Tm'] = [team_code(n, year) or a for n, a in zip(box.team_display_name, box.team_abbreviation)]
    box['Opp'] = [team_code(n, year) or a for n, a in zip(box.opponent_team_display_name, box.opponent_team_abbreviation)]
    people = candidates(awards, model_rankings)
    # Every team game, so a player with no row in a game his team played still shows as missed.
    team_games = box.drop_duplicates(['Tm', 'game_id'])[['Tm', 'game_id', 'date', 'Opp', 'home_away', 'team_winner',
                                                          'team_score', 'opponent_team_score']]
    lines = season_lines(stats)
    players, unmatched = [], []
    for key, person in people.items():
        rows = box[box.key == key].sort_values('date')
        if rows.empty:
            unmatched.append(person['name']); continue
        games = []
        for r in rows.itertuples():
            played = not bool(r.did_not_play) and (r.minutes or 0) > 0
            games.append(dict(d=r.date.isoformat(), tm=r.Tm, opp=r.Opp, h=int(r.home_away == 'home'), w=int(bool(r.team_winner)),
                              dnp=int(not played), s=int(bool(r.starter)),
                              **(dict(why=reason(r.reason)) if not played and reason(r.reason) else {}), min=number(r.minutes, 1) if played else None,
                              pts=number(r.points) if played else None, reb=number(r.rebounds) if played else None,
                              ast=number(r.assists) if played else None, stl=number(r.steals) if played else None,
                              blk=number(r.blocks) if played else None,
                              # the rest of Basketball Reference's game-log line
                              sc=[number(r.team_score), number(r.opponent_team_score)],
                              **(dict(fg=number(r.field_goals_made), fga=number(r.field_goals_attempted),
                                      tp=number(r.three_point_field_goals_made), tpa=number(r.three_point_field_goals_attempted),
                                      ft=number(r.free_throws_made), fta=number(r.free_throws_attempted),
                                      orb=number(r.offensive_rebounds), drb=number(r.defensive_rebounds),
                                      tov=number(r.turnovers), pf=number(r.fouls), pm=number(r.plus_minus)) if played else {})))
        games += missing(rows, team_games)
        games.sort(key=lambda g: g['d'])
        players.append(dict(key=key, name=person['name'], team=rows.Tm.iloc[-1], awards=person['awards'], games=games,
                            **(dict(season=lines[key]) if key in lines else {})))
    # One date axis for every award, from a week before opening night.
    start = (box.date.min() - timedelta(days=7)).isoformat()
    dates = sorted({d for item in awards.values() for d in (item.get('movement') or {}).get('dates') or [] if d >= start})
    for player in players:
        for entry in player['awards'].values():
            if entry['series']:
                entry['series'] = [number(entry['series'].get(d), 4) for d in dates]
    return dict(players=players, through=box.date.max().isoformat(), first=box.date.min().isoformat(), movement_dates=dates,
                unmatched=unmatched, source='ESPN box scores via sportsdataverse (player_box_%d.parquet), updated daily' % year)
