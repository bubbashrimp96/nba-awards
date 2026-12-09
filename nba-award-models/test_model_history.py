"""model_history.csv gets each award's top rows on every projection run."""
import csv, tempfile, unittest
from pathlib import Path
from unittest import mock
import project_current


class ModelHistoryTest(unittest.TestCase):
    def test_appends_top_rows_per_run(self):
        awards = {
            'MVP': {'_ranking': [dict(rank=i, player=f'P{i}', team='SAS', share=1 / i) for i in range(1, 30)]},
            'COY': {'_ranking': [dict(rank=1, player='Coach A', team='HOU', share=0.4)]},
            'ROY': {'error': 'no candidates'},
        }
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'model_history.csv'
            with mock.patch.object(project_current, 'model_history_path', lambda year: path):
                project_current.record_model_history(2027, awards, '2026-12-09T00:00:00+00:00')
                project_current.record_model_history(2027, awards, '2026-12-10T00:00:00+00:00')
            rows = list(csv.DictReader(path.open()))
        self.assertEqual(len(rows), 2 * (project_current.HISTORY_TOP + 1))
        self.assertEqual(rows[0], dict(generated_at='2026-12-09T00:00:00+00:00', award='MVP', rank='1', name='P1',
                                       team='SAS', share='1.0', source='refresh'))
        self.assertEqual({r['award'] for r in rows}, {'MVP', 'COY'})


if __name__ == '__main__':
    unittest.main()
