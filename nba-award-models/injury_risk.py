"""Injury risk for awards with the 65-game rule (MVP, DPOY, MIP).

The point projection plays every player at his current participation rate for the rest of the season, so a
player on pace for 75 games is treated as certain to clear 65. This module replaces that single path with a
distribution of remaining games played and averages the award shares over it.

Availability model (fitted on every completed season since 1986):
  season availability f = G / team games ~ Beta(m*kappa, (1-m)*kappa)
  m = sigmoid(b0 + b1*h1 + b2*h2 + b3*h3 + b4*(age-27) + b5*missing_history), h = last three seasons' availability
Current season: conjugate update with games played / missed so far, each divided by ABSENCE_SPELL_GAMES (injuries
come in spells, so 24 straight games played is a few independent observations, not 24), then
  remaining games played ~ BetaBinomial(remaining - games already entered as out, alpha', beta').
Each simulated season rescales counting stats (WS, DWS, VORP...) and the availability feature by simulated games
and marks a player ineligible below 65 games. Shares are the softmax over eligible players, averaged.
"""
from pathlib import Path
import json
import numpy as np
import pandas as pd
from scipy.optimize import minimize
from scipy.special import betaln, expit, softmax

ROOT = Path(__file__).resolve().parent
# current_season.install() patches pd.read_csv to add the live season; history must use the unpatched reader.
READ_CSV = pd.read_csv
RULE_AWARDS = ('MVP', 'DPOY', 'MIP')
RULE_GAMES = 65
SIMULATIONS = 4000
HISTORY = 3
# Fitted, not assumed: 300 Basketball Reference game logs (fetch_gamelogs.py; 2,000+ min players, 2016-2026), scoring
# P(<65 games) after 15/25/40 team games. Star log loss (prior quality >= 0.85) is flat from 10 to 20 games; 10 is the
# value that calibrates stars healthy for 23+ of their first 25 games (predicted 12%, actual 12%, n=66). At 5 the
# model was overconfident: healthy starters were given 5% against 17% actual.
ABSENCE_SPELL_GAMES = 10
MIN_PRIOR_MINUTES = 2000  # fit on players with 2,000+ minutes the season before (award-calibre workloads)
CACHE = ROOT / 'data/injury_risk_model.json'
# Kept in raw units in the design matrix (revised_award_core.make_groups).
AVAILABILITY_TERMS = ('availability_exponential', 'ppg_rank_exponential', 'ws48_rank_exponential')


def season_fractions(original_read_csv=None):
    original_read_csv = original_read_csv or READ_CSV
    stats = original_read_csv(ROOT / 'data/basketball_stats.csv', usecols=['PlayerID', 'Season', 'Age', 'G', 'MP'])
    teams = original_read_csv(ROOT / 'conference_standings/team_standings.csv', usecols=['Season', 'team_games'])
    games = teams.groupby('Season').team_games.max()
    stats['year'] = stats.Season.str[:4].astype(int) + 1
    stats['schedule'] = stats.Season.map(games)
    stats = stats[stats.schedule.notna() & stats.G.notna()].copy()
    stats['f'] = (stats.G / stats.schedule).clip(0, 1)
    return stats.sort_values(['PlayerID', 'year'])


def history_features(stats, player_ids, year):
    """Availability in each of the HISTORY seasons before `year` (NaN when the player has no row that season)."""
    wide = stats[stats.year.between(year - HISTORY, year - 1)].pivot_table(index='PlayerID', columns='year', values='f', aggfunc='max')
    wide = wide.reindex(index=player_ids, columns=range(year - 1, year - HISTORY - 1, -1))
    return wide.to_numpy(float)


def design(history, age):
    have = np.isfinite(history)
    filled = np.where(have, history, 0.0)
    mean_seen = np.where(have.any(axis=1), np.nansum(np.where(have, history, 0), axis=1) / np.maximum(have.sum(axis=1), 1), 0.0)
    # Missing seasons take the player's own average of the seasons he has, plus a flag for any gap.
    filled = np.where(have, filled, mean_seen[:, None])
    no_history = ~have.any(axis=1)
    return np.column_stack([np.ones(len(age)), filled, np.nan_to_num(np.asarray(age, float) - 27), (~have).sum(axis=1), no_history])


def fit(original_read_csv=None):
    original_read_csv = original_read_csv or READ_CSV
    stats = season_fractions(original_read_csv)
    rows = []
    for year in range(1990, int(stats.year.max()) + 1):
        current = stats[stats.year == year]
        prior = stats[(stats.year == year - 1) & (stats.MP >= MIN_PRIOR_MINUTES)].PlayerID
        current = current[current.PlayerID.isin(prior)]
        if current.empty:
            continue
        rows.append((design(history_features(stats, current.PlayerID.to_numpy(), year), current.Age.to_numpy()), current.f.to_numpy()))
    x = np.vstack([r[0] for r in rows]); f = np.concatenate([r[1] for r in rows]).clip(0.005, 0.995)

    def loss(params):
        coef, log_kappa = params[:-1], params[-1]
        m = expit(x @ coef); kappa = np.exp(log_kappa)
        a, b = m * kappa, (1 - m) * kappa
        return -np.sum((a - 1) * np.log(f) + (b - 1) * np.log1p(-f) - betaln(a, b))

    result = minimize(loss, np.r_[np.zeros(x.shape[1]), np.log(5.0)], method='L-BFGS-B')
    assert result.success, result.message
    model = dict(coefficients=result.x[:-1].tolist(), kappa=float(np.exp(result.x[-1])), seasons=len(rows), observations=int(len(f)),
                 trained_through=int(stats.year.max()), min_prior_minutes=MIN_PRIOR_MINUTES,
                 mean_availability=float(f.mean()))
    CACHE.write_text(json.dumps(model, indent=1))
    return model


def load_model(original_read_csv=None):
    original_read_csv = original_read_csv or READ_CSV
    if CACHE.exists():
        model = json.loads(CACHE.read_text())
        latest = int(original_read_csv(ROOT / 'conference_standings/team_standings.csv', usecols=['year']).year.max())
        if model.get('trained_through') == latest and model.get('min_prior_minutes') == MIN_PRIOR_MINUTES and 'mean_availability' in model:
            return model
    return fit(original_read_csv)


class Availability:
    """Per-player Beta posterior for the rest of the season."""

    def __init__(self, year, stats, original_read_csv=None, spell=ABSENCE_SPELL_GAMES):
        original_read_csv = original_read_csv or READ_CSV
        self.model = load_model(original_read_csv)
        history = season_fractions(original_read_csv)
        history = history[history.year < year]
        frame = stats.set_index('PlayerID')
        ids = frame.index.to_numpy()
        x = design(history_features(history, ids, year), frame.Age.to_numpy())
        prior = expit(x @ np.array(self.model['coefficients']))
        # Rookies (no earlier season) start from the average availability of the fitted population.
        prior = np.where(x[:, -1] > 0, self.model['mean_availability'], prior)
        kappa = self.model['kappa']
        played = frame.games_to_date.fillna(0).to_numpy(float)
        team = frame.team_games_to_date.to_numpy(float)
        out = frame.games_out_entered.fillna(0).to_numpy(float)
        remaining = np.clip(82 - team, 0, None)
        self.frame = pd.DataFrame(dict(prior=prior, alpha=prior * kappa + played / spell, beta=(1 - prior) * kappa + np.clip(team - played, 0, None) / spell,
                                       played=played, open_games=np.clip(remaining - out, 0, None), projected=frame.G.to_numpy(float)), index=ids)

    def risk(self, player_ids, games=RULE_GAMES):
        """Chance of finishing the season below `games` games played, by player id."""
        return dict(zip(player_ids, (self.simulate(player_ids) < games).mean(axis=0)))

    def simulate(self, player_ids, n=SIMULATIONS, seed=0):
        """Simulated final games played, shape (n, players)."""
        rows = self.frame.reindex(player_ids)
        rng = np.random.default_rng(seed)
        rate = rng.beta(rows.alpha.to_numpy()[None, :], rows.beta.to_numpy()[None, :], size=(n, len(rows)))
        open_games = rows.open_games.to_numpy().astype(int)
        return rows.played.to_numpy()[None, :] + rng.binomial(open_games[None, :], rate)


def simulated_shares(award, group, frame, coefficients, columns, availability, scaled_columns, availability_curve):
    """Average softmax share over simulated seasons for the rows of `frame` (a subset of group['g'])."""
    raw_group = group['g'][columns].to_numpy(float)
    raw_group = np.where(np.isnan(raw_group), np.nanmedian(raw_group, axis=0), raw_group)
    centre = raw_group.mean(axis=0); scale = raw_group.std(axis=0); scale[scale < 1e-8] = 1
    keep = group['g'].index.get_indexer(frame.index)
    raw = raw_group[keep]
    ids = frame.PlayerID.to_numpy()
    games = availability.simulate(ids)                                     # (n, players)
    projected = frame.G.to_numpy(float)
    ratio = games / np.where(projected > 0, projected, 1)[None, :]
    schedule = frame.schedule_games.to_numpy(float)
    threshold = np.ceil(.85 * schedule)
    coef = np.asarray(coefficients, float)
    base = np.where(np.isin(columns, list(AVAILABILITY_TERMS)), raw, (raw - centre) / scale)  # (players, k)
    scores = np.repeat((base @ coef)[None, :], len(games), axis=0)
    for j, column in enumerate(columns):
        if column in scaled_columns:
            scores += coef[j] * (raw[:, j][None, :] * (ratio - 1)) / scale[j]
        elif column == 'availability_exponential':
            sim = availability_curve(np.maximum(0, threshold[None, :] - games), schedule[None, :])
            scores += coef[j] * (sim - raw[:, j][None, :])
    scores = np.where(games >= RULE_GAMES, scores, -np.inf)
    eligible = np.isfinite(scores).any(axis=1)
    shares = np.zeros_like(scores)
    shares[eligible] = softmax(scores[eligible], axis=1)
    return shares.mean(axis=0), (games >= RULE_GAMES).mean(axis=0)
