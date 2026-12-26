"""Named-chat dependency resolution (#202): the lazy Hermes imports must work on a stock install.

What actually broke: `named_chats` and `hsessions.store` import Hermes modules lazily, and two of
those imports ran *before* anything had put the Hermes checkout on ``sys.path``. On this install
``persistence_assembly`` and ``persistence`` live in the checkout and not in site-packages, so the
import raised ``ModuleNotFoundError`` and the tool reported ``named_chat_unavailable`` — even though
the module, the interpreter and the profile were all fine. Nothing was missing to install; the
import order was wrong.

These tests drive the real adapters (`find` / `listing`, and `store` beneath them) with the
checkout deliberately absent from ``sys.path``, which is the stock state of a fresh hermcp process
before its first in-process Hermes call.

What is pinned here:
  * discovery and resolution both work when the checkout is not yet importable;
  * neither call depends on another call having already put it there;
  * a genuinely missing module still fails loudly, naming the module;
  * a profile with no chat named like the requested label keeps failing closed.
"""
import sys

import pytest

from hermcp.adapters import hsessions as S
from hermcp.adapters import named_chats
from hermcp.adapters.common import agent_dir
from hermcp.registry import AdapterError, ToolError


@pytest.fixture()
def unbooted(monkeypatch):
    """The stock state: the Hermes checkout is *not* on ``sys.path``.

    Emulates a fresh hermcp process — nothing has called ``ensure_hermes_importable`` yet — so an
    import that assumes it ran fails here exactly as it did in production.
    """
    checkout = str(agent_dir())
    monkeypatch.setattr(sys, "path", [p for p in sys.path if p != checkout])
    assert checkout not in sys.path
    return checkout


@pytest.fixture()
def state_db(home, monkeypatch):
    """A real (empty) Hermes state.db for the ``default`` profile, created through the interface.

    Created first, then the checkout is taken off ``sys.path`` again — building the store is the
    one legitimate thing that needs the import path, and every test below runs *after* it, so the
    stock "nothing imported Hermes yet" state is what the adapter sees.
    """
    from hermcp.adapters.common import ensure_hermes_importable
    ensure_hermes_importable()
    from persistence_assembly import open_persistence, profile_scope
    with open_persistence(profile_scope(home=home)) as store:
        store.sessions.create_exclusive("local-cccccccccccccccc", source="local")
        store.sessions.set_title("local-cccccccccccccccc", "Weekly Review")
    checkout = str(agent_dir())
    monkeypatch.setattr(sys, "path", [p for p in sys.path if p != checkout])
    # A module already imported stays importable through sys.modules, so drop the ones the fix
    # is about: the test must prove the *import* works after boot, not that it once worked.
    for name in ("persistence", "persistence_assembly"):
        for mod in [m for m in sys.modules if m == name or m.startswith(name + ".")]:
            monkeypatch.delitem(sys.modules, mod, raising=False)
    assert checkout not in sys.path
    return home / "state.db"


def test_store_opens_before_anything_put_the_checkout_on_the_path(unbooted, state_db):
    """`store` is the door every named-chat read goes through: it must import inside its scope."""
    assert unbooted not in sys.path
    with S.store("default") as handle:
        assert handle.sessions.get_by_title("Weekly Review") is not None


def test_listing_works_without_a_prior_in_process_hermes_call(unbooted, state_db):
    """`chat_named_chats` on a fresh process: no ModuleNotFoundError, the titled chat is listed."""
    assert unbooted not in sys.path
    rows = named_chats.listing("default")
    labels = [r["label"] for r in rows]
    assert "Weekly Review" in labels
    assert all(r["session_id"] for r in rows)


def test_find_resolves_without_a_prior_in_process_hermes_call(unbooted, state_db):
    """`chat_send(named_chat=...)` resolution on a fresh process resolves the exact title."""
    assert unbooted not in sys.path
    found = named_chats.find("default", "Weekly Review")
    assert found is not None and found["session_id"] == "local-cccccccccccccccc"


def test_an_unknown_label_still_fails_closed(unbooted, state_db):
    """The dependency fix must not turn a real "no such chat" into an empty success."""
    assert unbooted not in sys.path
    assert named_chats.find("default", "No Such Chat") is None


def test_listing_of_a_profile_without_a_store_is_empty_not_an_error(unbooted, home):
    """No state.db is a legitimately empty answer, unchanged by the import fix."""
    (home / "profiles" / "quiet").mkdir(parents=True, exist_ok=True)
    assert unbooted not in sys.path
    assert named_chats.listing("quiet") == []


def test_a_genuinely_missing_listing_module_is_reported_not_swallowed(unbooted, monkeypatch):
    """If the install really cannot provide the module, the error names it instead of guessing."""
    real = named_chats._named_chats
    monkeypatch.setattr(named_chats, "_named_chats", real)
    # Make `persistence` unimportable for the duration of the call.
    monkeypatch.setitem(sys.modules, "persistence.conversation.sessions", None)
    with pytest.raises(AdapterError) as err:
        named_chats._named_chats()
    assert "hermes storage listing unavailable" in str(err.value)


def test_store_reports_a_missing_storage_interface_with_its_adapter_error(unbooted, home,
                                                                         monkeypatch):
    """A missing `persistence_assembly` stays an `adapter_error` naming the module — never a traceback."""
    (home / "state.db").write_bytes(b"")
    monkeypatch.setitem(sys.modules, "persistence_assembly", None)
    with pytest.raises(AdapterError) as err:
        with S.store("default"):
            pass
    assert err.value.code == "adapter_error"
    assert "no storage interface" in err.value.message


def test_tool_level_resolution_reports_the_adapter_error_not_a_bare_module_not_found(unbooted,
                                                                                    state_db,
                                                                                    monkeypatch):
    """`_resolve_named_chat` wraps an unreadable store as `named_chat_unavailable`, and the cause
    survives in the message (#202 reported the bare code with no module named)."""
    from hermcp.tools.chat import _resolve_named_chat

    class Ctx:
        profile = "default"

    monkeypatch.setitem(sys.modules, "persistence_assembly", None)
    with pytest.raises(ToolError) as err:
        _resolve_named_chat(Ctx(), "Weekly Review")
    assert err.value.code == "named_chat_unavailable"
    assert "nothing was sent" in err.value.message


def test_an_unknown_label_is_not_found_not_adapter_error(unbooted, state_db):
    """The selector keeps its own vocabulary when the store is readable.

    Before the fix this answered `adapter_error`: the storage import failed first, and
    `AdapterError` (a `ToolError`) fell through the bare re-raise. A caller asking for a chat that
    does not exist must be told `named_chat_not_found`, not handed an adapter failure.
    """
    from hermcp.tools.chat import _resolve_named_chat

    class Ctx:
        profile = "default"

    assert unbooted not in sys.path
    with pytest.raises(ToolError) as err:
        _resolve_named_chat(Ctx(), "Does Not Exist")
    assert err.value.code == "named_chat_not_found"


def test_a_readable_store_resolves_the_named_chat_for_a_send(unbooted, state_db):
    """The happy path a send needs: the exact title resolves to its own session id."""
    from hermcp.tools.chat import _resolve_named_chat

    class Ctx:
        profile = "default"

    assert unbooted not in sys.path
    assert _resolve_named_chat(Ctx(), "Weekly Review") == "local-cccccccccccccccc"
