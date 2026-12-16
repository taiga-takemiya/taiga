"""Is a test's stand-in still shaped like the class it stands in for? (TQ-01)

A stand-in keeps the names it was written with. When the real class renames or drops one, every
test that uses the stand-in goes on passing while the app calls something that is not there any
more. ``assert_stands_in_for`` fails instead: each public method, property and Qt signal that the
stand-in defines must be on the real class, and be called the same way.
"""

from __future__ import annotations

import inspect
from typing import Any, Iterable

from PySide6.QtCore import QMetaMethod


def own_members(cls: type, base: type = object) -> dict[str, Any]:
    """The public names ``cls`` defines itself, with its bases, but nothing ``base`` has (Qt's own)."""
    members: dict[str, Any] = {}
    for klass in reversed(cls.__mro__):
        if issubclass(base, klass) or klass.__module__ == "typing":  # object, QWidget, Protocol, ...
            continue
        for name, value in vars(klass).items():
            if not name.startswith("_") and name != "staticMetaObject":
                members[name] = value
    return members


def signal_signature(cls: type, name: str) -> str | None:
    """``name(QString)`` for a Qt signal of ``cls``; None when it has no signal of that name."""
    meta = getattr(cls, "staticMetaObject", None)
    if meta is None:
        return None
    for index in range(meta.methodCount()):
        method = meta.method(index)
        if method.methodType() == QMetaMethod.MethodType.Signal and bytes(method.name()).decode() == name:
            return bytes(method.methodSignature()).decode()
    return None


def call_shape(function: Any) -> list[tuple[str, Any, bool]]:
    """How a function is called: each parameter's name and kind, and whether it may be left out."""
    parameters = list(inspect.signature(function).parameters.values())
    if parameters and parameters[0].name == "self":
        parameters = parameters[1:]
    return [(p.name, p.kind, p.default is not p.empty) for p in parameters]


def differences(fake: type, real: type, *, base: type = object, helpers: Iterable[str] = ()) -> list[str]:
    """What ``fake`` has that ``real`` lacks or calls otherwise; ``helpers`` are the stand-in's own test controls."""
    problems: list[str] = []
    skip = set(helpers)
    for name, value in own_members(fake, base).items():
        if name in skip:
            continue
        signal = signal_signature(fake, name)
        if signal is not None:
            theirs = signal_signature(real, name)
            if theirs != signal:
                problems.append(f"signal {signal}: {real.__name__} has {theirs or 'no such signal'}")
            continue
        theirs = inspect.getattr_static(real, name, None)
        if theirs is None:
            problems.append(f"{name}: {real.__name__} has no such member")
        elif isinstance(value, property):
            if not isinstance(theirs, property):
                problems.append(f"{name}: a property here, a {type(theirs).__name__} in {real.__name__}")
        elif callable(value) or isinstance(value, (staticmethod, classmethod)):
            if isinstance(theirs, property) or not callable(getattr(real, name)):
                problems.append(f"{name}: a method here, not in {real.__name__}")
            elif call_shape(getattr(fake, name)) != call_shape(getattr(real, name)):
                problems.append(
                    f"{name}{inspect.signature(getattr(fake, name))}: {real.__name__} has "
                    f"{name}{inspect.signature(getattr(real, name))}"
                )
    return problems


def assert_stands_in_for(fake: type, real: type, *, base: type = object, helpers: Iterable[str] = ()) -> None:
    problems = differences(fake, real, base=base, helpers=helpers)
    assert not problems, f"{fake.__name__} no longer stands in for {real.__name__}: " + "; ".join(problems)


def protocol_members(protocol: type) -> list[str]:
    """The methods a ``typing.Protocol`` asks for."""
    return sorted(name for name in vars(protocol) if not name.startswith("_") and callable(vars(protocol)[name]))


def assert_satisfies(implementation: type, protocol: type) -> None:
    """``implementation`` has every method of ``protocol``, called the same way."""
    problems = []
    for name in protocol_members(protocol):
        if not callable(getattr(implementation, name, None)):
            problems.append(f"{name}: missing")
        elif call_shape(getattr(implementation, name)) != call_shape(getattr(protocol, name)):
            problems.append(
                f"{name}{inspect.signature(getattr(implementation, name))}: {protocol.__name__} asks for "
                f"{name}{inspect.signature(getattr(protocol, name))}"
            )
    assert not problems, f"{implementation.__name__} does not satisfy {protocol.__name__}: " + "; ".join(problems)
