"""Feature trials for the award models: end-of-season backtest 2000-01 to 2025-26, fitted on earlier seasons only,
with the live eligibility rules (MIP/6MOY PPG minimums, MIP established-player gate unless a trial drops it).

    python3 experiments/feature_trials.py MIP|DPOY|MVP|SMOY
"""
from pathlib import Path
import json, sys
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from revised_award_core import load_namespace, features_for, player_quality, FEATURE  # noqa: E402
import revised_award_core  # noqa: E402

RAW = {FEATURE, 'ppg_rank_exponential', 'ws48_rank_exponential'}
MIN_PPG = {'MIP': 13.0, 'SMOY': 11.5}
MIP_GATE = 0.95


def prior_rows():
    s = pd.read_csv(ROOT / 'data/basketball_stats.csv', low_memory=False).drop_duplicates(['PlayerID', 'Season'])
    s['year'] = s.Season.str[:4].astype(int) + 1
    keep = ['PlayerID', 'year', 'Tm', 'G', 'GS', 'MPG' if 'MPG' in s else 'MP', 'DBPM', 'DWS', 'MP', 'STL', 'BLK', 'On-Off', 'Pos']
    s = s[[c for c in dict.fromkeys(keep) if c in s.columns]].copy()
    s['year'] += 1  # becomes "previous season" for the next year
    return s.add_prefix('prev_').rename(columns={'prev_PlayerID': 'PlayerID', 'prev_year': 'year'})


def team_prev_wins():
    t = pd.read_csv(ROOT / 'conference_standings/team_standings.csv')
    t['prev_team_win_pct'] = t.team_wins / t.team_games
    t['year'] += 1
    return t[['year', 'Tm', 'prev_team_win_pct']]


def labels():
    data = json.loads((ROOT / 'award_labels.json').read_text())
    return pd.DataFrame(data)


def add_common(frame):
    frame = frame.merge(prior_rows(), on=['PlayerID', 'year'], how='left', validate='many_to_one')
    frame = frame.merge(team_prev_wins(), on=['year', 'Tm'], how='left', validate='many_to_one')
    frame['start_share'] = frame.GS / frame.G.replace(0, np.nan)
    frame['delta_start'] = frame.start_share - frame.prev_GS / frame.prev_G.replace(0, np.nan)
    frame['new_team'] = (frame.prev_Tm.notna() & (frame.prev_Tm != frame.Tm)).astype(float)
    frame['healthy_return'] = (frame.prev_G.notna() & (frame.prev_G < 0.6 * frame.schedule_games)).astype(float)
    frame['delta_DBPM'] = frame.DBPM - frame.prev_DBPM
    frame['delta_DWS48'] = frame.DWS * 48 / frame.MP.replace(0, np.nan) - frame.prev_DWS * 48 / frame.prev_MP.replace(0, np.nan)
    frame['delta_stocks'] = (frame.STL + frame.BLK) - (frame.prev_STL + frame.prev_BLK)
    frame['team_win_jump'] = frame.team_wins / frame.schedule_games - frame.prev_team_win_pct
    frame['on_off'] = frame['On-Off']
    guard = frame.Pos.astype(str).str.contains('G')
    big = frame.Pos.astype(str).str.contains('C')
    frame['is_guard'] = guard.astype(float); frame['is_center'] = big.astype(float)
    # Position-relative defence: z-score within the season pool's guards / forwards / centres.
    role = np.where(guard, 'G', np.where(big, 'C', 'F'))
    for stat in ('BLK', 'STL', 'DRtg', 'DBPM', 'DWS'):
        if stat in frame:
            grouped = frame.groupby(role)[stat]
            frame[stat + '_pos'] = (frame[stat] - grouped.transform('mean')) / grouped.transform('std').replace(0, np.nan)
    return frame


def mvp_history(frame):
    lab = labels(); lab = lab[lab.award == 'MVP']
    lab['year'] = lab.season.str[:4].astype(int) + 1
    names = frame['Player Name']
    wins = [(lab.year < y) & (lab.player == n) for y, n in zip(frame.year, names)]
    frame['prior_mvps'] = [float(w.sum()) for w in wins]
    frame['won_last_mvp'] = [float(((lab.year == y - 1) & (lab.player == n)).any()) for y, n in zip(frame.year, names)]
    streak = []
    for y, n in zip(frame.year, names):
        k = 0
        while ((lab.year == y - 1 - k) & (lab.player == n)).any():
            k += 1
        streak.append(float(k))
    frame['mvp_streak'] = streak
    return frame


def design(frame, columns):
    raw = frame[columns].to_numpy(float)
    raw = np.where(np.isnan(raw), np.nanmedian(np.where(np.isnan(raw), np.nan, raw), axis=0), raw)
    raw = np.nan_to_num(raw)
    scale = raw.std(axis=0); scale[scale < 1e-8] = 1
    x = (raw - raw.mean(axis=0)) / scale
    for i, c in enumerate(columns):
        if c in RAW or c in BINARY:
            x[:, i] = raw[:, i]
    return x


BINARY = {'won_last_mvp', 'new_team', 'healthy_return', 'is_guard', 'is_center'}


def evaluate(award, columns, hard_ppg=True, gate=True, extra_bounds=None, start=2001):
    ns = load_namespace(award)
    model = json.loads((ROOT / 'revised_awards/models.json').read_text())[award]
    groups = ns['make_groups'](features_for(award))
    quality = player_quality().sort_values(['PlayerID', 'year'])
    quality['quality_2_back'] = quality.groupby('PlayerID').quality.shift(2)
    prepared = []
    for g in groups:
        frame = add_common(g['g'].copy())
        if award == 'MVP':
            frame = mvp_history(frame)
        back = quality[quality.year == g['year']].set_index('PlayerID').quality_2_back
        frame['established'] = np.fmax(frame.quality_prior.to_numpy(float), frame.PlayerID.map(back).to_numpy(float)) if 'quality_prior' in frame else np.nan
        prepared.append(dict(g, g=frame, x=design(frame, columns)))
    # Extra sign constraints by patching the module's fit bounds through a wrapper.
    original = revised_award_core.fit
    rows = []
    for g in prepared:
        if g['year'] < start:
            continue
        train = [h for h in prepared if h['year'] < g['year']]
        coef = fit_bounded(train, model['half_life'], model['regularization'], columns, extra_bounds or {})
        scores = g['x'] @ coef
        frame = g['g']
        keep = np.ones(len(frame), bool)
        if hard_ppg and award in MIN_PPG:
            keep &= frame.PTS.ge(MIN_PPG[award]).to_numpy()
        if gate and award == 'MIP':
            keep &= ~(frame.established.to_numpy(float) >= MIP_GATE)
        s = scores[keep]; y = g['y'][keep]
        shares = np.exp(s - s.max()); shares /= shares.sum()
        order = np.argsort(-s, kind='stable')
        ranks = [r for r, i in enumerate(order, 1) if y[i] > 0]
        rank = min(ranks) if ranks else None
        share = float(shares[y > 0].sum())
        rows.append(dict(year=g['year'], rank=rank, top1=int(rank == 1), top3=int(rank is not None and rank <= 3),
                         log_loss=-np.log(max(share, 1e-15)), predicted=frame['Player Name'].to_numpy()[keep][order[0]]))
    final = fit_bounded(prepared, model['half_life'], model['regularization'], columns, extra_bounds or {})
    return pd.DataFrame(rows), dict(zip(columns, np.round(final, 3)))


def fit_bounded(groups, half, regularization, columns, extra):
    from scipy.optimize import minimize
    from scipy.special import logsumexp, softmax
    latest = max(g['year'] for g in groups)
    weights = np.array([2 ** (-(latest - g['year']) / half) for g in groups]); weights /= weights.sum()
    def objective(coef):
        loss = regularization * coef @ coef / 2; grad = regularization * coef
        for g, w in zip(groups, weights):
            s = g['x'] @ coef
            loss += w * (logsumexp(s) - g['y'] @ s)
            grad = grad + w * g['x'].T @ (softmax(s) - g['y'])
        return loss, grad
    negative = {FEATURE, 'ppg_rank_exponential', 'ws48_rank_exponential', 'team_defensive_rank', 'conference_seed', 'second_year'}
    positive = {'wins_above_expectation', 'team_wins', 'allstar_jump_fit', 'origin_fit'}
    bounds = []
    for c in columns:
        sign = extra.get(c, '-' if c in negative else '+' if c in positive else None)
        bounds.append((None, -1e-8) if sign == '-' else (0, None) if sign == '+' else (None, None))
    result = minimize(objective, np.zeros(len(columns)), jac=True, method='L-BFGS-B', bounds=bounds, options={'maxiter': 2000, 'maxls': 50})
    return result.x


def summary(name, results):
    r = results
    recent = r[r.year >= 2011]
    return dict(trial=name, top1=f'{r.top1.sum()}/{len(r)}', top3=f'{r.top3.sum()}/{len(r)}', log_loss=round(r.log_loss.mean(), 3),
                median_ll=round(r.log_loss.median(), 3), top1_2011=f'{recent.top1.sum()}/{len(recent)}', ll_2011=round(recent.log_loss.mean(), 3))


TRIALS = {
    'MIP': lambda base: [
        ('live (cutoff + gate)', base, {}, {}),
        ('+ role change', base + ['delta_start', 'new_team', 'healthy_return'], {}, {}),
        ('+ defence change', base + ['delta_DBPM', 'delta_DWS48', 'delta_stocks'], {}, {}),
        ('+ role + defence', base + ['delta_start', 'new_team', 'healthy_return', 'delta_DBPM', 'delta_DWS48', 'delta_stocks'], {}, {}),
        ('no PPG cutoff', base, dict(hard_ppg=False), {}),
        ('gate as fitted penalty', base + ['established'], dict(gate=False), {'established': '-'}),
        ('no cutoff, fitted gate', base + ['established'], dict(hard_ppg=False, gate=False), {'established': '-'}),
        ('no cutoff, fitted gate, role + defence', base + ['established', 'delta_start', 'new_team', 'healthy_return', 'delta_DBPM', 'delta_DWS48', 'delta_stocks'],
         dict(hard_ppg=False, gate=False), {'established': '-'}),
    ],
    'DPOY': lambda base: [
        ('live', base, {}, {}),
        ('+ on/off', base + ['on_off'], {}, {}),
        ('+ position-relative BLK/STL', base + ['BLK_pos', 'STL_pos'], {}, {}),
        ('+ position-relative all', base + ['BLK_pos', 'STL_pos', 'DRtg_pos', 'DBPM_pos', 'DWS_pos'], {}, {}),
        ('+ guard/centre flags', base + ['is_guard', 'is_center'], {}, {}),
        ('+ on/off + position-relative BLK/STL', base + ['on_off', 'BLK_pos', 'STL_pos'], {}, {}),
    ],
    'MVP': lambda base: [
        ('live', base, {}, {}),
        ('+ prior MVPs', base + ['prior_mvps'], {}, {}),
        ('+ won last season', base + ['won_last_mvp'], {}, {}),
        ('+ streak', base + ['mvp_streak'], {}, {}),
        ('+ won last (penalty)', base + ['won_last_mvp'], {}, {'won_last_mvp': '-'}),
        ('+ team win jump', base + ['team_win_jump'], {}, {}),
        ('+ won last + team win jump', base + ['won_last_mvp', 'team_win_jump'], {}, {}),
        ('+ on/off', base + ['on_off'], {}, {}),
    ],
    'SMOY': lambda base: [
        ('live (seed)', base, {}, {}),
        ('team wins instead of seed', [c for c in base if c != 'conference_seed'] + ['team_wins'], {}, {}),
    ],
}

if __name__ == '__main__':
    award = sys.argv[1]
    base = features_for(award)
    out = []
    for name, columns, options, bounds in TRIALS[award](base):
        results, coef = evaluate(award, columns, extra_bounds=bounds, **options)
        row = summary(name, results); out.append(row)
        new = {k: v for k, v in coef.items() if k not in base}
        print(row, new, flush=True)
    pd.DataFrame(out).to_csv(ROOT / f'experiments/feature_trials_{award}.csv', index=False)
