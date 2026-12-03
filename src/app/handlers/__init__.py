# -*- coding: utf-8 -*-
"""Register all QuickKV domain command handlers onto a CommandDispatcher."""
from app.dispatcher import CommandDispatcher
from app.handlers import (
    clipboard,
    composition,
    continuous,
    libraries,
    output,
    profiles,
    settings,
    system,
    words,
)


def build_default_dispatcher():
    dispatcher = CommandDispatcher()
    system.register(dispatcher)
    profiles.register(dispatcher)
    words.register(dispatcher)
    libraries.register(dispatcher)
    output.register(dispatcher)
    clipboard.register(dispatcher)
    continuous.register(dispatcher)
    composition.register(dispatcher)
    settings.register(dispatcher)
    return dispatcher
