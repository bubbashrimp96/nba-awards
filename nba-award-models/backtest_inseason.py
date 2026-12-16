"""In-season backtest: how good are the live projections at 15 Dec, 1 Feb and 1 Mar?

For each season 2002-2026 and snapshot date, stats are rebuilt from games before that date (inseason.py), installed
through the same overlay the live app uses (current_season.install), projected to the planned schedule exactly like
the live projections, and scored with each award model refitted on earlier seasons only. Live eligibility rules are
applied (MIP/6MOY PPG minimums, the MIP established-player gate, the 65-game simulation from 2023-24 on).
'final' re-scores the complete season through the same rebuild, separating rebuild error from in-season noise.

Not covered: Clutch POY (no archived clutch splits by date). COY keeps the end-of-season coach of record.
Team projections blend the record to date with the preseason line (inseason.PRIOR_GAMES); the live app uses
sportsbook win totals instead, which are not archived.

    python3 backtest_inseason.py            # all seasons, 6 processes
    python3 backtest_inseason.py --one 2016 02-01
"""
from pathlib import Path
import json, subprocess, sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date

ROOT = Path(__file__).resolve().parent
OUT = ROOT / 'inseason_backtest'
SNAPSHOTS = ('12-15', '02-01', '03-01', 'final')
YEARS = range(2002, 2027)
MIN_TEAM_GAMES = 10
LOG_FLOOR = 1e-15


def one(year, snapshot):
    import numpy as np
    import pandas as pd
    import injury_risk  # keeps the unpatched reader for injury history
    import inseason
    labels = json.loads((ROOT / 'award_labels.json').read_text())
    season = inseason.season_label(year)
    winners = {}
    for row in labels:
        if row['season'] == season:
            winners.setdefault(row['award'], set()).add(row['player'])
    cutoff = date(year, 7, 1) if snapshot == 'final' else inseason.cutoff_date(year, snapshot)
    try:
        ov = inseason.overlay(year, cutoff)
    except LookupError as error:
        return [dict(season=season, year=year, snapshot=snapshot, cutoff=cutoff.isoformat(), skipped=str(error))]
    team_games = ov['teams'].games_to_date
    base = dict(season=season, year=year, snapshot=snapshot, cutoff=cutoff.isoformat(), min_team_games=int(team_games.min()),
                mean_team_games=float(team_games.mean()))
    if team_games.min() < MIN_TEAM_GAMES:
        return [dict(base, skipped=f'fewer than {MIN_TEAM_GAMES} team games played')]
    import current_season
    current_season.install(year, overlay=ov)
    from revised_award_core import load_namespace, features_for, player_quality, availability_curve
    from project_current import MIN_PPG, MIP_MAX_PRIOR_QUALITY
    models = json.loads((ROOT / 'revised_awards/models.json').read_text())
    results, availability = [], None

    def record(award, names, shares, extra=None):
        order = np.argsort(-shares, kind='stable')
        names = list(names)
        won = winners.get(award, set())
        ranks = [r for r, i in enumerate(order, 1) if names[i] in won]
        share = float(sum(shares[i] for i in range(len(names)) if names[i] in won))
        rank = min(ranks) if ranks else None
        results.append(dict(base, award=award, predicted=names[order[0]], predicted_share=float(shares[order[0]]),
                            actual=' / '.join(sorted(won)), winner_rank=rank, winner_share=share,
                            top1=int(rank == 1), top3=int(rank is not None and rank <= 3), winner_in_pool=int(rank is not None),
                            log_loss=float(-np.log(max(share, LOG_FLOOR))), pool=len(names), **(extra or {}),
                            shares=[[names[i], float(f'{shares[i]:.6g}')] for i in order]))

    for award in ('MVP', 'ROY', 'DPOY', 'MIP', 'SMOY'):
        model = models[award]
        ns = load_namespace(award)
        columns = features_for(award)
        groups = ns['make_groups'](columns)
        group = next((g for g in groups if g['year'] == year), None)
        if group is None:
            results.append(dict(base, award=award, skipped='no candidate pool')); continue
        train = [g for g in groups if g['year'] < year]
        coef = ns['fit'](train, model['half_life'], model['regularization'], columns)
        scores = group['x'] @ coef
        frame = group['g']
        keep = np.ones(len(frame), bool)
        if award in MIN_PPG:
            keep &= frame.PTS.ge(MIN_PPG[award]).to_numpy()
        if award == 'MIP':
            quality = player_quality().sort_values(['PlayerID', 'year'])
            quality['quality_2_back'] = quality.groupby('PlayerID').quality.shift(2)
            back = quality[quality.year == year].set_index('PlayerID').quality_2_back
            established = np.fmax(frame.quality_prior.to_numpy(float), frame.PlayerID.map(back).to_numpy(float))
            keep &= ~(established >= MIP_MAX_PRIOR_QUALITY)
        frame, scores = frame.loc[keep].copy(), scores[keep]
        if frame.empty:
            results.append(dict(base, award=award, skipped='no eligible candidates')); continue
        simulated = award in injury_risk.RULE_AWARDS and year >= 2024 and snapshot != 'final'
        if simulated:
            if availability is None:
                availability = injury_risk.Availability(year, ov['stats'])
            shares, _ = injury_risk.simulated_shares(award, group, frame, coef, columns, availability, set(current_season.SCALED), availability_curve)
            shares = np.asarray(shares, float)
        else:
            shares = np.exp(scores - scores.max()); shares /= shares.sum()
        record(award, frame['Player Name'], shares, dict(simulated_65=int(simulated)))

    import build_coy
    from scipy.special import softmax
    pool, _ = build_coy.build_pool()
    mask = pool.year == year
    pool.loc[mask, 'team_net_rating'] = pool.loc[mask, 'Tm'].map(ov['team_net_rating']).to_numpy()
    groups = []
    for y, frame in pool.groupby('year'):
        frame = frame.reset_index(drop=True)
        votes = build_coy.voting_table(int(y), 'coy') if y <= 2026 else None
        if not votes:
            continue
        target = frame.coach_id.eq(votes['voting'][0]['id']).to_numpy(float)
        groups.append(dict(year=int(y), g=frame, x=build_coy.design(frame), y=target, winner=votes['voting'][0]['player']))
    group = next((g for g in groups if g['year'] == year), None)
    if group is not None:
        coef = build_coy.fit([g for g in groups if g['year'] < year])
        shares = softmax(group['x'] @ coef)
        winners['COY'] = {group['winner']}
        record('COY', group['g'].coach, shares)
    return results


def run(workers=6):
    OUT.mkdir(exist_ok=True); (OUT / 'raw').mkdir(exist_ok=True)
    jobs = [(y, s) for y in YEARS for s in SNAPSHOTS if not (OUT / 'raw' / f'{y}_{s}.json').exists()]

    def launch(job):
        y, s = job
        done = subprocess.run([sys.executable, '-W', 'ignore', __file__, '--one', str(y), s], cwd=ROOT, capture_output=True, text=True)
        status = 'ok' if done.returncode == 0 else 'FAILED ' + done.stderr.strip().splitlines()[-1] if done.stderr.strip() else 'FAILED'
        print(y, s, status, flush=True)
    with ThreadPoolExecutor(workers) as pool:
        list(pool.map(launch, jobs))
    summarize()


def summarize():
    import pandas as pd
    rows = [r for path in sorted((OUT / 'raw').glob('*.json')) for r in json.loads(path.read_text())]
    frame = pd.DataFrame(rows)
    frame.drop(columns=['shares'], errors='ignore').to_csv(OUT / 'results.csv', index=False)
    scored = frame[frame.get('skipped').isna()] if 'skipped' in frame else frame
    summary = {}
    for (award, snapshot), g in scored.groupby(['award', 'snapshot']):
        summary.setdefault(award, {})[snapshot] = dict(seasons=len(g), top1=int(g.top1.sum()), top3=int(g.top3.sum()),
                                                      winner_in_pool=int(g.winner_in_pool.sum()), mean_log_loss=float(g.log_loss.mean()),
                                                      median_log_loss=float(g.log_loss.median()), mean_top_share=float(g.predicted_share.mean()))
    (OUT / 'summary.json').write_text(json.dumps(summary, indent=1))
    return frame, summary


if __name__ == '__main__':
    if sys.argv[1:2] == ['--one']:
        year, snapshot = int(sys.argv[2]), sys.argv[3]
        result = one(year, snapshot)
        (OUT / 'raw').mkdir(parents=True, exist_ok=True)
        (OUT / 'raw' / f'{year}_{snapshot}.json').write_text(json.dumps(result, default=float, indent=1))
        for r in result:
            print({k: r.get(k) for k in ('award', 'predicted', 'actual', 'winner_rank', 'winner_share', 'skipped')})
    elif sys.argv[1:2] == ['--summary']:
        print(json.dumps(summarize()[1], indent=1))
    else:
        run()
