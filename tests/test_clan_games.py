import unittest
import numpy as np

from app.core.clan_games import (
    CG_SCOPE_BOTH,
    CG_SCOPE_BUILDER,
    CG_SCOPE_HOME,
    ClanGamesManager,
    evaluate_challenge,
    missing_cg_templates,
    parse_personal_score,
    parse_points,
)
from app.utils.profile_settings_store import CLAN_GAMES_SCOPE_HOME, ProfileSettings


class TestClanGames(unittest.TestCase):
    def test_default_scope_is_home_only(self):
        self.assertEqual(ProfileSettings().clan_games_scope, CLAN_GAMES_SCOPE_HOME)

    def test_required_templates_exist(self):
        self.assertEqual(missing_cg_templates(), [])

    def test_parse_personal_score(self):
        self.assertEqual(parse_personal_score('> 0/10000'), (0, 10000))
        self.assertEqual(parse_personal_score('1,250 / 4,000'), (1250, 4000))
        self.assertEqual(parse_personal_score('4000/4000'), (4000, 4000))
        self.assertEqual(parse_personal_score('no score'), (None, None))

    def test_parse_points(self):
        self.assertEqual(parse_points('150'), 150)
        self.assertEqual(parse_points('600 pts'), 600)
        self.assertEqual(parse_points('1000'), 1000)
        self.assertEqual(parse_points(''), 0)

    def test_home_only_scope_filters_builder_base(self):
        village, score = evaluate_challenge(
            'Destroy 2x Star Laboratory in Builder Battles.',
            200,
            village_hint=CG_SCOPE_BUILDER,
            scope=CG_SCOPE_HOME,
        )
        self.assertEqual(village, CG_SCOPE_BUILDER)
        self.assertEqual(score, 0.0)

        village2, score2 = evaluate_challenge(
            'Loot at least 200000 Gold from a single Multiplayer Battle.',
            150,
            village_hint=CG_SCOPE_HOME,
            scope=CG_SCOPE_HOME,
        )
        self.assertEqual(village2, CG_SCOPE_HOME)
        self.assertGreater(score2, 0.0)

    def test_both_scope_accepts_builder_base(self):
        village, score = evaluate_challenge(
            'Score a total of 200% destruction in Builder Battles.',
            200,
            village_hint=CG_SCOPE_BUILDER,
            scope=CG_SCOPE_BOTH,
        )
        self.assertEqual(village, CG_SCOPE_BUILDER)
        self.assertGreater(score, 0.0)

    def test_builder_only_scope_rejects_home(self):
        village, score = evaluate_challenge(
            'Score a perfect 3-Stars in 1x Multiplayer Battles.',
            300,
            village_hint=CG_SCOPE_HOME,
            scope=CG_SCOPE_BUILDER,
        )
        self.assertEqual(village, CG_SCOPE_HOME)
        self.assertEqual(score, 0.0)

    def test_blacklist_skips_troop_and_non_battle_challenges(self):
        for desc in (
            'Win 2 Multiplayer Battles using 3x Lightning Spells.',
            'Win a Multiplayer Battle with at least 5 Hog Riders.',
            'Donate 150 housing space worth of troops.',
            'Remove 5 obstacles in Home Village.',
            'Start 2 building upgrades.',
            'Win 2 Clan War Battles.',
        ):
            _, score = evaluate_challenge(desc, 300, village_hint=CG_SCOPE_HOME, scope=CG_SCOPE_BOTH)
            self.assertEqual(score, 0.0, f'Expected blacklist for: {desc}')

    def test_tier_and_point_ranking(self):
        _, s_gold_150 = evaluate_challenge(
            'Loot at least 200000 Gold from a single Multiplayer Battle.',
            150,
            scope=CG_SCOPE_HOME,
        )
        _, s_cannon_600 = evaluate_challenge(
            'Destroy 10x Cannons in Multiplayer Battles.',
            600,
            scope=CG_SCOPE_HOME,
        )
        _, s_3star_300 = evaluate_challenge(
            'Score a perfect 3-Stars in 1x Multiplayer Battles.',
            300,
            scope=CG_SCOPE_HOME,
        )
        self.assertGreater(s_cannon_600, s_3star_300)
        self.assertGreater(s_3star_300, s_gold_150)

    def test_has_active_challenge_synthetic_frame(self):
        # Empty dark frame -> False
        blank = np.zeros((900, 1600, 3), dtype=np.uint8)
        self.assertFalse(ClanGamesManager.has_active_challenge(blank))

        # Gold border on Slot (0,0) + greyscale Slot (0,1) -> True
        active = np.full((900, 1600, 3), 160, dtype=np.uint8)
        # BGR yellow-gold: B=30, G=210, R=245
        active[160:190, 620:750] = (30, 210, 245)
        self.assertTrue(ClanGamesManager.has_active_challenge(active))


if __name__ == '__main__':
    unittest.main()
