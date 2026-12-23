"""A small, validated set of presentation choices. Roles and features are never configurable here."""
import json

from django.utils.crypto import salted_hmac

HOME_KEY = "student_home"
HOME_OPTIONS = {
    "accent": ("default", "blue", "green", "plum", "brick"),
    "font_family": ("default", "sans", "serif"),
    "text_size": ("default", "large", "extra_large"),
    "shortcuts": ("default", "grid", "list"),
}
HOME_DEFAULTS = {key: options[0] for key, options in HOME_OPTIONS.items()}


def valid_home(value):
    return (
        isinstance(value, dict) and value.keys() == HOME_OPTIONS.keys()
        and all(isinstance(value[key], str) and value[key] in options for key, options in HOME_OPTIONS.items())
    )


def student_home_settings(program):
    config = program.ui_config if isinstance(program.ui_config, dict) else {}
    raw = config.get(HOME_KEY)
    version = salted_hmac(
        "program.student_home", json.dumps([program.tenant_id, program.pk, raw], sort_keys=True), algorithm="sha256",
    ).hexdigest()
    return {"version": version, "settings": raw if valid_home(raw) else dict(HOME_DEFAULTS)}
