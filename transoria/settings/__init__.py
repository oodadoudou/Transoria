"""Persisted application settings.

Public surface:

- :class:`AppSettings`, :class:`TranslationSettings`,
  :class:`GlossarySettings`, :class:`GlossaryReviewSettings`,
  :class:`ReplacementSettings`, :class:`AssistantSettings` — typed module
  schemas matching ``docs/bridge-contract.md``.
- :class:`AllSettings` — bundle of all modules.
- :class:`SettingsStore` — atomic JSON-backed loader/saver.
- :func:`default_settings` — frozen defaults used by both load-empty and
  reset paths.
"""

from transoria.settings.defaults import (
    AllSettings,
    AppSettings,
    AssistantSettings,
    GlossaryReviewSettings,
    GlossarySettings,
    ReplacementSettings,
    SettingsModule,
    TranslationSettings,
    default_module_settings,
    default_settings,
)
from transoria.settings.store import SettingsStore

__all__ = [
    "AllSettings",
    "AppSettings",
    "AssistantSettings",
    "GlossaryReviewSettings",
    "GlossarySettings",
    "ReplacementSettings",
    "SettingsModule",
    "SettingsStore",
    "TranslationSettings",
    "default_module_settings",
    "default_settings",
]
