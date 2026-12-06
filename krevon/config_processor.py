"""Expands the two shorthands a station config may use before anything
reads its week:

- a day given as the name of an entry in ``day_templates`` is replaced by
  that template (the same object, shared by every day that names it);
- a slot with ``"overrides": "<name>"`` gets the settings of that entry in
  ``slot_overrides`` copied into it, and the reference removed.

The config is changed in place and also returned.
"""
from krevon import timings


class ConfigurationError(Exception):
    pass


# The only slot settings a slot override may set.
_OVERRIDABLE = [
    "start_bump", "end_bump", "bump_dir", "commercial_dir", "break_strategy",
    "sequence", "sequence_start", "sequence_end", "schedule_increment",
    "random_tags", "video_scramble_fx", "marathon",
]


def _inline_day_templates(conf):
    if "day_templates" not in conf:
        return conf
    templates = conf["day_templates"]
    for day in timings.DAYS:
        if day not in conf:
            raise ConfigurationError(
                f"{day} not found in config for {conf['network_name']} - requires an "
                f"entry for each day of the week.")
        template_name = conf[day]
        if not isinstance(template_name, str):
            continue
        if template_name not in templates:
            raise ConfigurationError(
                f"Schedule for {conf['network_name']} references a templates for "
                f"{template_name} on {day}, but that template doesn't exist.")
        conf[day] = templates[template_name]
    return conf


def _apply_slot_overrides(conf):
    if "slot_overrides" not in conf:
        return conf
    named = conf["slot_overrides"]
    for day in timings.DAYS:
        grid = conf[day]
        # A copy of the keys: the grid's slots change as we go.
        for hour in list(grid):
            slot = grid[hour]
            if "overrides" not in slot:
                continue
            override_name = slot["overrides"]
            if override_name not in named:
                raise ConfigurationError(
                    f"Schedule for {conf['network_name']} on {day} at {hour} references "
                    f"a slot override {override_name} that doesn't exist.")
            settings = named[override_name]
            for setting in settings:
                if setting not in _OVERRIDABLE:
                    raise ConfigurationError(
                        f"Schedule for {conf['network_name']} is trying to override "
                        f"{setting} in {override_name}, but only the following can be "
                        f"overriden: {_OVERRIDABLE}")
                slot[setting] = settings[setting]
            del slot["overrides"]
    return conf


class ConfigProcessor:
    @staticmethod
    def preprocess(conf):
        """Templates first, so the overrides inside a template are found."""
        return _apply_slot_overrides(_inline_day_templates(conf))
