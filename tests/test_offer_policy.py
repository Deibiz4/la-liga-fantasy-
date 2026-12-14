"""Accepting offers on our listings: take today's offer when it beats the one we'd
expect tomorrow, given how fast the player's value is moving."""

import unittest

from fantasybot.strategy import sell


class OfferPolicy(unittest.TestCase):
    def test_daily_change_averages_windows(self):
        t = {"valor": 98, "valor1": 100, "valor3": 98 / 0.98 ** 3, "valor7": 98 / 0.98 ** 7}
        self.assertAlmostEqual(sell.daily_change(t), -0.02, places=4)
        self.assertEqual(sell.daily_change(None), 0.0)
        self.assertEqual(sell.daily_change({"valor": 10, "valor1": 1}), sell.MAX_DAILY_CHANGE)

    def test_falling_player_accepts_slightly_below_value(self):
        # value falls 1.8 %/day -> tomorrow's expected offer ~96.2 %: 97.3 % is a sale
        th = sell.offer_threshold(1_000_000, -0.018, 0)
        self.assertLess(th, 973_000)
        self.assertGreater(th, 949_000)  # ...but 94.9 % still waits

    def test_stable_player_needs_about_value(self):
        self.assertAlmostEqual(sell.offer_threshold(1_000_000, 0.0, 0), 980_000)

    def test_stale_falling_listing_settles_for_floor(self):
        th = sell.offer_threshold(1_000_000, -0.005, sell.STALE_LISTING_DAYS)
        self.assertAlmostEqual(th, 930_000)
        # not falling -> no discount even if stale
        self.assertAlmostEqual(sell.offer_threshold(1_000_000, 0.0, 5), 980_000)

    def test_offer_gap_learned_once_enough_samples(self):
        few = [{"value": 100, "money": 90}] * 5
        self.assertEqual(sell.offer_gap(few), sell.DEFAULT_OFFER_GAP)
        many = [{"value": 100, "money": 101}] * sell.MIN_OFFER_SAMPLES
        self.assertAlmostEqual(sell.offer_gap(many), 0.01)
        awful = [{"value": 100, "money": 50}] * sell.MIN_OFFER_SAMPLES
        self.assertEqual(sell.offer_gap(awful), sell.OFFER_GAP_BOUNDS[0])


if __name__ == "__main__":
    unittest.main()
