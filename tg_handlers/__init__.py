"""Modular Telegram bot handler groups."""
from tg_handlers.afk import register_afk_handlers
from tg_handlers.autoreply import register_autoreply_handlers
from tg_handlers.dumping import register_dumping_handlers
from tg_handlers.orders import register_orders_handlers
from tg_handlers.settings import register_settings_handlers
from tg_handlers.twitch import register_twitch_handlers

__all__ = [
    "register_afk_handlers",
    "register_autoreply_handlers",
    "register_dumping_handlers",
    "register_orders_handlers",
    "register_settings_handlers",
    "register_twitch_handlers",
]
