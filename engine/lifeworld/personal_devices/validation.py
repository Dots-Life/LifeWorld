"""Strict current-state validation shared by private device owners."""

import re


def fields(value, expected):
    if type(value) is not dict or set(value) != expected:
        raise ValueError("invalid personal-device state fields")


def text(value):
    if type(value) is not str or not value or value.strip() != value:
        raise ValueError("invalid personal-device identifier")
    value.encode("utf-8")


def integer(value):
    if type(value) is not int or value < 0:
        raise ValueError("invalid personal-device timestamp or count")


def digest(value):
    if type(value) is not str or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise ValueError("invalid personal-device digest")


def strings(value, *, nonempty=False):
    if type(value) is not list or (nonempty and not value):
        raise ValueError("invalid personal-device list")
    for item in value:
        text(item)
    if len(value) != len(set(value)):
        raise ValueError("duplicate personal-device list item")
