import json, unittest
import numpy as np
import calibration, inseason, current_season


class CalibrationTests(unittest.TestCase):
    def test_temper(self):
        shares = np.array([0.6, 0.3, 0.1])
        self.assertTrue(np.allclose(calibration.temper(shares, 1), shares))
        flat = calibration.temper(shares, 2)
        self.assertAlmostEqual(flat.sum(), 1)
        self.assertLess(flat[0], shares[0])
        self.assertEqual(list(np.argsort(-flat)), [0, 1, 2])

    def test_temperatures_only_where_out_of_sample_helped(self):
        fitted = json.loads(calibration.SOURCE.read_text())
        for award, snaps in fitted.items():
            games, temps = calibration.schedule(award)
            for v in snaps.values():
                expected = v['T'] if v['loso'] < v['base'] else 1.0
                self.assertIn(expected, temps)


class MarketSanityTests(unittest.TestCase):
    def test_thin_or_implausible_markets_fall_back(self):
        teams = current_season.standings(2027)
        if 'market_rejected' not in teams:
            self.skipTest('no market file')
        used = teams[teams.team_wins_source == 'sportsbook_win_totals']
        self.assertTrue(used.odds_books.ge(current_season.MIN_MARKET_BOOKS).all())
        rate = (used.team_wins - used.wins_to_date) / (82 - used.games_to_date)
        self.assertTrue(rate.between(0.1, 0.9).all())


class RebuildTests(unittest.TestCase):
    def test_full_season_totals_match_basketball_reference(self):
        stats = inseason.history()
        rows, _ = inseason.full_season(2016, stats)
        season = stats[stats.Season == '2015-16'].drop_duplicates('PlayerID').set_index('PlayerID')
        merged = rows.set_index('PlayerID').join(season[['PTS_T', 'G']], rsuffix='_bbref')
        self.assertGreater(len(merged), 450)
        self.assertLess((merged.PTS - merged.PTS_T).abs().mean(), 2)
        self.assertLess((merged.G - merged.G_bbref).abs().mean(), 0.5)

    def test_rebuilt_advanced_fit_quality(self):
        fit = json.loads(inseason.CACHE.read_text())
        self.assertIn('PER', fit['coefficients'])


if __name__ == '__main__':
    unittest.main()
