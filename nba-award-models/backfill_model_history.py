"""Backfill data/current/<year>/model_history.csv from past copies of output/artifacts/projections.json.

project_current.py appends every refresh's model shares to model_history.csv. Before that existed, the
only record of past model shares is projections.json as committed in git (and the working copy). Each
copy gives the top five per award, plus the model share of any market top-ten player outside it.
Those rows are tagged source=git:<commit> (or source=projections.json) and were scored by the model
code of their day, which has changed since; the chart should treat them as approximate.

Run once (safe to rerun: rows already present are skipped):  python3 backfill_model_history.py [--year 2027]
"""
from pathlib import Path
import argparse, csv, json, subprocess

ROOT = Path(__file__).resolve().parent
REL = 'output/artifacts/projections.json'


def rows_from(projections, source):
    stamp = projections.get('generated_at')
    if not stamp:
        return []
    out = []
    for award, item in (projections.get('awards') or {}).items():
        seen = set()
        for row in item.get('top') or []:
            name = row.get('player') or row.get('coach')
            if name and row.get('share') is not None:
                seen.add(name)
                out.append(dict(generated_at=stamp, award=award, rank=row.get('rank'), name=name, team=row.get('team', ''),
                                share=round(float(row['share']), 6), source=source))
        for row in item.get('market_top') or []:
            name = row.get('player')
            if name and name not in seen and row.get('model_share') is not None:
                out.append(dict(generated_at=stamp, award=award, rank=row.get('model_rank'), name=name, team=row.get('team', ''),
                                share=round(float(row['model_share']), 6), source=source))
    return out


def snapshots():
    repo = subprocess.run(['git', 'rev-parse', '--show-toplevel'], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()
    prefix = str(ROOT.relative_to(repo))
    commits = subprocess.run(['git', 'log', '--format=%h', '--', REL], cwd=ROOT, capture_output=True, text=True, check=True).stdout.split()
    for commit in commits:
        text = subprocess.run(['git', 'show', f'{commit}:{prefix}/{REL}'], cwd=ROOT, capture_output=True, text=True)
        if text.returncode == 0:
            yield json.loads(text.stdout), f'git:{commit}'
    current = ROOT / REL
    if current.exists():
        yield json.loads(current.read_text()), 'projections.json'


def main(year):
    import project_current
    path = project_current.model_history_path(year)
    fields = project_current.HISTORY_FIELDS
    existing = list(csv.DictReader(path.open())) if path.exists() else []
    have = {(r['generated_at'], r['award'], r['name']) for r in existing}
    season = f'{year - 1}-{str(year)[-2:]}'
    added = []
    for projections, source in snapshots():
        if projections.get('season') not in (season, f'{year - 1}–{str(year)[-2:]}'):
            continue
        for row in rows_from(projections, source):
            key = (row['generated_at'], row['award'], row['name'])
            if key not in have:
                have.add(key)
                added.append(row)
    rows = sorted(existing + added, key=lambda r: (r['generated_at'], r['award'], int(r['rank'] or 999)))
    with path.open('w', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    print(f'{path.relative_to(ROOT)}: {len(added)} rows added from {len({r["generated_at"] for r in added})} snapshots, {len(rows)} rows in all')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--year', type=int, default=2027)
    main(parser.parse_args().year)
