"""Share calibration from the in-season backtest (backtest_inseason.py → inseason_backtest/temperatures.json).

Shares are tempered: p_i ∝ share_i^(1/T). T > 1 flattens an overconfident model, T < 1 sharpens it. T was fitted per
award at 15 Dec, 1 Feb, 1 Mar and season end; a snapshot's T is used only where it lowered leave-one-season-out log
loss there (otherwise T = 1, no change). Between snapshots T is interpolated on mean team games played.
"""
from pathlib import Path
import json
import numpy as np

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT / 'inseason_backtest/temperatures.json'


def schedule(award):
    if not SOURCE.exists():
        return None
    fitted = json.loads(SOURCE.read_text()).get(award)
    if not fitted:
        return None
    points = sorted((v['mean_games'], v['T'] if v['loso'] < v['base'] else 1.0) for v in fitted.values())
    return [p[0] for p in points], [p[1] for p in points]


def temperature(award, mean_team_games):
    table = schedule(award)
    if table is None:
        return 1.0
    return float(np.interp(mean_team_games, *table))


def temper(shares, t):
    shares = np.clip(np.asarray(shares, float), 1e-300, None)
    p = shares ** (1 / t)
    return p / p.sum()


def apply(awards, mean_team_games):
    """Temper every award's top rows and full ranking in place; returns {award: T}."""
    used = {}
    for award, item in awards.items():
        ranking = item.get('_ranking')
        if not ranking or 'top' not in item:
            continue
        t = temperature(award, mean_team_games)
        used[award] = t
        if abs(t - 1) < 1e-9:
            item['calibration_note'] = 'Shares not tempered: calibration did not improve the in-season backtest at this point of the season.'
            continue
        new = temper([r['share'] for r in ranking], t)
        by_player = {}
        for r, p in zip(ranking, new):
            by_player[(r['player'], r['team'])] = float(p); r['share'] = float(p)
        for r in item['top']:
            r['share'] = by_player.get((r['player'], r['team']), r['share'])
        item['calibration_note'] = (f'Shares calibrated (temperature {t:.2f}, fitted on 2002–2026 in-season backtests at this stage of the season): '
                                    f'{"flattened because the raw model was overconfident" if t > 1 else "sharpened because the raw model was underconfident"}.')
        item['calibration_temperature'] = t
    return used


def fit(raw=ROOT / 'inseason_backtest/raw'):
    """Fit T per award and snapshot (winner-in-pool seasons; excluded winners cannot be helped by tempering)."""
    from scipy.optimize import minimize_scalar
    rows = [r for p in sorted(raw.glob('*.json')) for r in json.loads(p.read_text()) if not r.get('skipped')]

    def loss(shares, won, t):
        p = temper([v for _, v in shares], t)
        return -np.log(max(sum(p[i] for i, (n, _) in enumerate(shares) if n in won), 1e-15))

    def best(data):
        return minimize_scalar(lambda t: np.mean([loss(s, w, t) for s, w, _ in data]), bounds=(0.3, 8), method='bounded').x

    out = {}
    for award in sorted({r['award'] for r in rows}):
        for snapshot in sorted({r['snapshot'] for r in rows}):
            picked = [r for r in rows if r['award'] == award and r['snapshot'] == snapshot and r['winner_in_pool']]
            if len(picked) < 10:
                continue
            data = [(r['shares'], set(r['actual'].split(' / ')), r['year']) for r in picked]
            t = best(data)
            loso = np.mean([loss(s, w, best([d for d in data if d[2] != y])) for s, w, y in data])
            out.setdefault(award, {})[snapshot] = dict(T=round(float(t), 3), base=round(float(np.mean([loss(s, w, 1) for s, w, _ in data])), 3),
                                                       calibrated=round(float(np.mean([loss(s, w, t) for s, w, _ in data])), 3), loso=round(float(loso), 3),
                                                       n=len(data), mean_games=round(float(np.mean([r['mean_team_games'] for r in picked])), 1))
    SOURCE.write_text(json.dumps(out, indent=1) + '\n')
    return out


if __name__ == '__main__':
    for award, snaps in fit().items():
        print(award, {k: (v['T'] if v['loso'] < v['base'] else 1.0, v['base'], v['loso']) for k, v in snaps.items()})
