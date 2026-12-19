import unittest

from auto_dumping import DEFAULT_COMPETITOR_FILTERS, matches_competitor_rule


class ProductMatchTests(unittest.TestCase):
    def check_titles(self, alias, good, bad):
        defaults = DEFAULT_COMPETITOR_FILTERS[alias]
        rule = dict(alias=alias, match_keywords=defaults["match"], exclude_keywords=defaults["exclude"])
        for title in good + bad:
            with self.subTest(alias=alias, title=title):
                self.assertEqual(matches_competitor_rule(title, rule), title in good)

    def test_r6(self):
        self.check_titles("twitch_drops_rainbow_six_siege",
                          ["R6S — Freeze For All", "Imprecation Cipher", "Freeze-for-all 1/1"],
                          ["R6S Hot Token", "2 камп • 2 нагр Freeze For All",
                           "Island Guardian + Freeze For All", "Предзаказ Freeze for all", "Rainbow Six Drops"])

    def test_arc(self):
        self.check_titles("twitch_drops_arc_raiders", ["ARC Logo 1/1", "ARC Raiders Winter 2026"],
                          ["ARC Duck", "Winter 2026 / ARC Duck", "Space Blaster ARC Logo"])

    def test_cs2(self):
        self.check_titles("cs2_fps_pack", ["CS2 FPS Boost + прицелы", "КС 2 оптимизация ФПС", "CS 2 autoexec"],
                          ["Прицелы CS2", "Оптимизация интернета для CS2", "настройки Windows 11 FPS", "CS2 Prime FPS", "Пак прицелов"])

    def test_roblox(self):
        ready = ["Готовый пак Luau-скриптов", "Roblox Studio scripts pack"]
        custom = ["Напишу Lua скрипт", "Написание скриптов под заказ", "Custom Roblox scripting"]
        other = ["Создам модели Roblox", "Готовые проекты и игры под ключ", "пак плагинов Roblox", "Тутор Roblox Studio готовые Luau-скрипты", "Пак инжекторов для скриптов", "Гайд по созданию готовых скриптов", "Скрипт секундомера Luau автовыдача",
                 "Все скрипты, карта, модели • автовыдача"]
        self.check_titles("roblox_ready_pack", ready, custom + other)
        self.check_titles("roblox_studio_scripts", custom, ready + other)

    def test_override(self):
        rule = dict(alias="cs2_fps_pack", match_keywords=["custom"], exclude_keywords=["skip"])
        self.assertTrue(matches_competitor_rule("custom", rule))
        self.assertFalse(matches_competitor_rule("custom skip", rule))
