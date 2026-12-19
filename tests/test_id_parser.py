import unittest

from id_parser import (
    format_ask_message,
    format_completed_buyer_message,
    format_invalid_player_message,
    format_missing_player_id_message,
    format_missing_zone_message,
    format_online_greeting,
    format_received_id_message,
    format_requirements,
    has_partial_player_id_only,
    is_online_check_message,
    parse_partial_field,
    parse_requirements,
    should_auto_reply_pre_order,
)


class TestIdParser(unittest.TestCase):
    def test_two_fields_formats(self) -> None:
        fields = ["player_id", "zone_id"]
        expected = {"player_id": "123456789", "zone_id": "1234"}

        cases = [
            "123456789 (1234)",
            "123456789(1234)",
            "123456789 1234",
            "123456789 / 1234",
            "id: 123456789, server: 1234",
            "player_id=123456789 zone_id=1234",
            "ID: 123456789\nСервер: 1234",
        ]
        for text in cases:
            with self.subTest(text=text):
                self.assertEqual(parse_requirements(text, fields), expected)

    def test_wuthering_waves_zone_alias(self) -> None:
        fields = ["player_id", "zone_id"]
        self.assertEqual(
            parse_requirements("901234567 Европа", fields),
            {"player_id": "901234567", "zone_id": "Europe"},
        )
        self.assertEqual(
            parse_requirements("UID: 901234567 Server: asia", fields),
            {"player_id": "901234567", "zone_id": "Asia"},
        )

    def test_single_field_extraction(self) -> None:
        self.assertEqual(
            parse_requirements("привет мой id 88776655", ["player_id"]),
            {"player_id": "88776655"},
        )

    def test_noise_and_incomplete_rejected(self) -> None:
        self.assertIsNone(parse_requirements("привет сколько ждать? 2 мин", ["player_id", "zone_id"]))
        self.assertIsNone(parse_requirements("привет сколько ждать? 2 мин", ["player_id"]))
        self.assertIsNone(parse_requirements("123456789", ["player_id", "zone_id"]))
        self.assertEqual(parse_requirements("что угодно", []), {})

    def test_formatting_helpers(self) -> None:
        self.assertEqual(
            format_requirements({"player_id": "123456789", "zone_id": "1234"}),
            "123456789 (1234)",
        )
        msg = format_ask_message({"game": "Mobile Legends (RU)", "required_fields": ["player_id", "zone_id"]})
        self.assertIn("Player ID", msg)

    def test_checkout_labels_partial_online_and_safe_templates(self) -> None:
        self.assertEqual(
            parse_requirements("ID игрока: 123456789\nZone ID: 1234", ["player_id", "zone_id"]),
            {"player_id": "123456789", "zone_id": "1234"},
        )
        self.assertTrue(has_partial_player_id_only("123456789", ["player_id", "zone_id"]))
        self.assertFalse(has_partial_player_id_only("123456789 1234", ["player_id", "zone_id"]))
        self.assertTrue(is_online_check_message("тут?"))
        self.assertTrue(is_online_check_message("Привет, ты онлайн сейчас?"))
        self.assertTrue(is_online_check_message("ты тута? работаеш? выдаш щас?"))
        self.assertTrue(is_online_check_message("в сети?"))
        self.assertFalse(is_online_check_message("мой id 123456789"))
        self.assertFalse(is_online_check_message("если акк не работает выдашь замену?"))
        self.assertFalse(is_online_check_message("пороль неверный, возврат?"))

        templates = [
            format_ask_message({"game": "Mobile Legends (RU)", "required_fields": ["player_id", "zone_id"]}),
            format_received_id_message({"player_id": "123456789", "zone_id": "1234"}, "Pro"),
            format_missing_zone_message({"game": "Mobile Legends (RU)"}),
            format_missing_player_id_message("1234", {"game": "Mobile Legends (RU)"}),
            format_invalid_player_message({"player_id": "123456789", "zone_id": "1234"}),
            format_completed_buyer_message(),
            format_completed_buyer_message(["VOUCH-1"]),
            format_online_greeting(),
        ]
        for tpl in templates:
            low = tpl.lower()
            self.assertNotIn("shop2topup", low)
            self.assertNotIn("s2t", low)
        self.assertIn("Подтвердить выполнение заказа", format_completed_buyer_message())

    def test_reversed_order_and_partial_split_fields(self) -> None:
        fields = ["player_id", "zone_id"]
        self.assertEqual(
            parse_requirements("1234 123456789", fields),
            {"player_id": "123456789", "zone_id": "1234"},
        )
        self.assertEqual(
            parse_requirements("(1234) 123456789", fields),
            {"player_id": "123456789", "zone_id": "1234"},
        )
        self.assertEqual(
            parse_requirements("Европа 901234567", fields),
            {"player_id": "901234567", "zone_id": "Europe"},
        )
        self.assertEqual(
            parse_requirements("сервер 1234 айди 123456789", fields),
            {"player_id": "123456789", "zone_id": "1234"},
        )
        self.assertEqual(parse_partial_field("1234", fields), {"zone_id": "1234"})
        self.assertEqual(parse_partial_field("Европа", fields), {"zone_id": "Europe"})
        self.assertEqual(parse_partial_field("123456789", fields), {"player_id": "123456789"})
        self.assertEqual(parse_partial_field("сколько стоит 1000 алмазов?", fields), {})

    def test_pre_order_auto_reply_rules(self) -> None:
        self.assertTrue(should_auto_reply_pre_order("Дарова", has_order_history=False))
        self.assertTrue(should_auto_reply_pre_order("Кинешь сецчпс?", has_order_history=False))
        self.assertTrue(should_auto_reply_pre_order("можно сейчас приобрести", has_order_history=False))
        self.assertTrue(should_auto_reply_pre_order("долго ждать пополнение?", has_order_history=False))
        self.assertFalse(should_auto_reply_pre_order("Покупайте на 70 рублей и накручу", has_order_history=False))
        self.assertFalse(should_auto_reply_pre_order("https://t.me/spam", has_order_history=False))
        self.assertFalse(should_auto_reply_pre_order("мой id 123456789", has_order_history=False))
        self.assertFalse(should_auto_reply_pre_order("скидку сделаешь?", has_order_history=False))
        self.assertFalse(should_auto_reply_pre_order("Спасибо большое!", has_order_history=True))
        self.assertTrue(should_auto_reply_pre_order("Привет, ты тут?", has_order_history=True))


if __name__ == "__main__":
    unittest.main()
