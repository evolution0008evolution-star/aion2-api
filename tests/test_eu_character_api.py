import unittest
from unittest.mock import patch

import eu_character_api as api


class EUCharacterApiTests(unittest.TestCase):
    def setUp(self):
        api.clear_caches()

    def test_live_roster_is_eu_only_and_cached(self):
        calls = []
        def fake_get_json(url, params, purpose):
            calls.append((url, dict(params), purpose))
            return {"serverList": [
                {"serverId": 1301, "serverName": "Siel"},
                {"serverId": 2309, "serverName": "Nemon"},
                {"serverId": 1309, "serverName": "Hithanya"},
            ]}
        with patch.object(api, "_get_json", side_effect=fake_get_json):
            first = api.eu_server_roster()
            second = api.eu_server_roster()
        self.assertEqual(first["siel"], "1301")
        self.assertEqual(first["nemon"], "2309")
        self.assertEqual(first["hithanya"], "1309")
        self.assertEqual(second, first)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1]["region"], "eu")

    def test_search_is_eu_only_and_filters_by_dynamic_server_id(self):
        seen = {}
        def fake_get_json(url, params, purpose):
            seen.update(params)
            return {"list": [{
                "characterId": "abc%3D", "name": "<strong>Teiza</strong>",
                "serverId": 1309, "serverName": "Hithanya", "level": 45,
            }]}
        with patch.object(api, "_get_json", side_effect=fake_get_json):
            hits = api.search_characters("Teiza", "1309")
        self.assertEqual(seen["region"], "eu")
        self.assertEqual(seen["keyword"], "Teiza")
        self.assertNotIn("serverId", seen)
        self.assertEqual(hits[0]["character_id"], "abc=")
        self.assertEqual(hits[0]["server_name"], "Hithanya")

    def test_resolve_uses_current_server_roster_and_exact_name(self):
        hits = [
            {"character_id": "a=", "name": "Teiza", "server_id": "1309", "server_name": "Hithanya", "region": "eu"},
            {"character_id": "b=", "name": "Teiza2", "server_id": "1309", "server_name": "Hithanya", "region": "eu"},
        ]
        with patch.object(api, "eu_server_roster", return_value={"hithanya": "1309"}), \
             patch.object(api, "search_characters", return_value=hits) as search:
            resolved = api.resolve_character("Teiza", "Hithanya")
        self.assertEqual(resolved["character_id"], "a=")
        self.assertEqual(resolved["region"], "eu")
        search.assert_called_once_with("Teiza", "1309")

    def test_wrong_or_ambiguous_server_lookup_is_clear(self):
        with patch.object(api, "eu_server_roster", return_value={"nemon": "2309"}):
            with self.assertRaises(api.EUCharacterApiError) as unknown:
                api.resolve_character("Teiza", "Hithanya")
            self.assertEqual(unknown.exception.status, 400)

        hits = [
            {"character_id": "a=", "name": "Teiza", "server_id": "2309", "server_name": "Nemon", "region": "eu"},
            {"character_id": "b=", "name": "Teiza", "server_id": "2308", "server_name": "Other EU Server", "region": "eu"},
        ]
        with patch.object(api, "search_characters", return_value=hits):
            with self.assertRaises(api.EUCharacterApiError) as ambiguous:
                api.resolve_character("Teiza")
            self.assertEqual(ambiguous.exception.status, 409)

    def test_build_player_maps_official_profile_equipment_and_boards(self):
        payload = {
            "identity": {"character_id": "c=", "server_id": "2309", "server_name": "Nemon", "region": "eu", "name": "Teiza"},
            "info": {
                "profile": {"characterName": "Teiza", "characterLevel": 45, "className": "Ranger", "combatPower": 173264, "titleName": "Daeva"},
                "stat": {"statList": [{"name": "Strength", "type": "STR", "value": 100}, {"name": "Item Level", "type": "ItemLevel", "value": 2738}]},
                "daevanion": {"boardList": [{"id": 31, "name": "Nezekan", "openNodeCount": 24, "totalNodeCount": 88}]},
            },
            "equipment": {
                "equipment": {"equipmentList": [{"id": 101, "slotPos": 42, "slotPosName": "Arcana2", "name": "Parchment of Magic", "grade": "Unique", "enchantLevel": 5, "level": 50, "icon": "https://cdn.test/a.png", "exceedLevel": 0}]},
                "skill": {"skillList": []},
            },
        }
        result = api.build_player(payload)["player"]
        self.assertEqual(result["name"], "Teiza")
        self.assertEqual(result["server"], "Nemon")
        self.assertEqual(result["combatPower"], 173264)
        self.assertEqual(result["itemLevel"], 2738)
        self.assertEqual(result["stats"]["Strength"], 100)
        self.assertEqual(result["daevanion"][0], {"id": "31", "name": "Nezekan", "unlocked": 24, "total": 88})
        self.assertEqual(result["equipment"][0]["id"], "42")
        self.assertEqual(result["equipment"][0]["itemType"], "arcana")

    def test_arcana_subskills_are_classified_with_skill_metadata(self):
        item = {"id": "41", "name": "Chalice of Fate", "itemType": "arcana"}
        detail = {"mainStats": [{"name": "HP", "value": "100"}], "subSkills": [{"id": 1, "name": "Quick Shot", "level": 3}, {"id": 2, "name": "Eagle Eye", "level": 2}]}
        index = {"1": {"category": "ActiveSkill"}, "2": {"category": "Passive"}}
        result = api.map_item_detail(item, detail, index)
        self.assertEqual(result["actives"], ["Quick Shot: 3"])
        self.assertEqual(result["passives"], ["Eagle Eye: 2"])
        self.assertEqual(result["stats"][0]["name"], "HP")
        self.assertTrue(result["_euDetailFetched"])

    def test_map_board_outputs_extension_grid_shape_and_skips_empty_cells(self):
        raw = {
            "nodeList": [
                {"row": 1, "col": 1, "type": "Start", "open": True, "name": "Start"},
                {"row": 1, "col": 2, "type": "None", "open": False},
                {"row": 2, "col": 3, "type": "SkillLevel", "open": False, "name": "Ranger Skill", "effectList": [{"name": "Quick Shot", "value": "+1"}]},
            ],
            "openStatEffectList": [{"name": "HP", "value": "+50"}],
            "openSkillEffectList": [{"name": "Quick Shot", "value": "+1"}],
        }
        board = api.map_board(raw, {"id": "31", "name": "Nezekan"})
        self.assertEqual(board["id"], "31")
        self.assertEqual(len(board["nodes"]), 2)
        self.assertEqual(board["nodes"][0]["s"], "start")
        self.assertEqual(board["nodes"][1]["k"], "skill")
        self.assertEqual(board["nodes"][1]["s"], "closed")
        self.assertEqual(board["stats"][0]["name"], "HP")
        self.assertEqual(board["skills"][0]["name"], "Quick Shot")

    def test_item_fetch_stops_after_rate_limit_and_skips_already_fetched(self):
        identity = {"character_id": "c=", "server_id": "2309", "server_name": "Nemon", "region": "eu", "name": "Tester"}
        base = [
            {"id": "1", "_euDetailFetched": True},
            {"id": "2", "_ncsoftItem": {"id": "2", "slotPos": "42", "enchantLevel": "0", "exceedLevel": "0"}},
            {"id": "3", "_ncsoftItem": {"id": "3", "slotPos": "43", "enchantLevel": "0", "exceedLevel": "0"}},
        ]
        with patch.object(api, "fetch_item_detail", side_effect=api.EUCharacterApiError(429, "slow down")) as fetch:
            items, complete, count, error = api.fetch_equipment_details(identity, base, {"skill": {"skillList": []}})
        self.assertFalse(complete)
        self.assertEqual(count, 0)
        self.assertIn("slow down", error)
        fetch.assert_called_once()
        self.assertEqual(len(items), 3)

    def test_non_eu_character_identity_is_rejected(self):
        with self.assertRaises(api.EUCharacterApiError):
            api.character_endpoint("info", {"character_id": "x", "server_id": "1101", "region": "nae"})


if __name__ == "__main__":
    unittest.main()
