"""The advertising rule behind the single/multi/takeover connection toggle.

A peripheral is connectable only WHILE it advertises, so this one predicate
decides which controller the simulator impersonates: an exclusive one like
real Aurora hardware (the mode CruxRelay exists for), or one that keeps a
slot open for the next app — or a Shiny Wall, which keeps advertising and
lets the newest phone take over.
"""

import pytest

from ble import connection_mode as modes
from ble.peripheral import readvertise_delay, should_advertise
from boards import BOARDS


def test_idle_board_always_advertises():
    assert should_advertise(link_count=0, keep_advertising=False)
    assert should_advertise(link_count=0, keep_advertising=True)


def test_exclusive_board_goes_quiet_once_a_client_is_on():
    # This is what makes the app classify it as "one device at a time", and
    # what a real Kilter controller looks like from the outside.
    assert not should_advertise(link_count=1, keep_advertising=False)
    assert not should_advertise(link_count=3, keep_advertising=False)


def test_multi_connect_board_keeps_advertising_for_the_next_client():
    assert should_advertise(link_count=1, keep_advertising=True)
    assert should_advertise(link_count=3, keep_advertising=True)


# ---------------------------------------------------------------------------
# Modes, the auto default and the takeover rule (ble.connection_mode)
# ---------------------------------------------------------------------------


class TestResolve:
    def test_auto_is_takeover_for_the_shiny_wall(self):
        mode, reason = modes.resolve_connection_mode("auto", "shinywall")
        assert mode == "takeover"
        assert reason == "auto: shinywall default, per official app 1.1.7"

    @pytest.mark.parametrize("board", [key for key in BOARDS
                                       if key != "shinywall"])
    def test_auto_is_single_for_every_other_board(self, board):
        mode, reason = modes.resolve_connection_mode("auto", board)
        assert mode == "single"
        assert reason.startswith("auto:")

    @pytest.mark.parametrize("requested", ["single", "multi", "takeover"])
    @pytest.mark.parametrize("board", ["shinywall", "kilter", "moonboard",
                                       "quantum"])
    def test_an_explicit_mode_is_kept_on_every_board(self, requested, board):
        mode, reason = modes.resolve_connection_mode(requested, board)
        assert mode == requested
        assert reason == f"--connections {requested}"

    @pytest.mark.parametrize("bad", ["", "exclusive", "Takeover", "auto "])
    def test_unknown_modes_are_rejected(self, bad):
        with pytest.raises(ValueError):
            modes.resolve_connection_mode(bad, "kilter")

    def test_auto_is_a_cli_choice_not_an_effective_mode(self):
        assert modes.CLI_CHOICES == ("auto", "single", "multi", "takeover")
        assert "auto" not in modes.MODES
        with pytest.raises(ValueError):
            modes.validate_mode("auto")


class TestAdvertisingPerMode:
    def test_takeover_and_multi_keep_advertising_single_does_not(self):
        assert not modes.keeps_advertising("single")
        assert modes.keeps_advertising("multi")
        assert modes.keeps_advertising("takeover")

    def test_takeover_board_stays_connectable_while_a_phone_is_on(self):
        # Without this the second phone could never reach the wall.
        keep = modes.keeps_advertising("takeover")
        assert should_advertise(link_count=1, keep_advertising=keep)

    def test_takeover_never_waits_to_re_advertise(self):
        assert readvertise_delay(0, modes.keeps_advertising("takeover"), 5.0) == 0.0
        assert readvertise_delay(0, modes.keeps_advertising("single"), 5.0) == 5.0

    def test_every_mode_has_a_log_description(self):
        for mode in modes.MODES:
            assert modes.describe(mode).startswith(mode)


class TestTakeoverVictims:
    @pytest.mark.parametrize("mode", ["single", "multi"])
    def test_only_takeover_ever_drops_a_central(self, mode):
        assert modes.takeover_victims(("a", "b", "c"), mode) == ()

    @pytest.mark.parametrize("order", [(), ("a",)])
    def test_one_central_or_none_is_left_alone(self, order):
        assert modes.takeover_victims(order, "takeover") == ()

    def test_the_newest_central_wins(self):
        assert modes.takeover_victims(("old", "new"), "takeover") == ("old",)

    def test_everyone_before_the_newest_goes(self):
        # E.g. after switching multi → takeover with three phones on.
        assert modes.takeover_victims(("a", "b", "c"), "takeover") == ("a", "b")


class TestCentralOrder:
    def test_newcomers_are_appended_and_leavers_forgotten(self):
        order = modes.CentralOrder()
        assert order.update({"a"}) == ("a",)
        assert order.update({"a", "b"}) == ("a", "b")
        assert order.newest == "b"
        assert order.update({"b"}) == ("b",)
        assert order.update({"b", "a"}) == ("b", "a"), "a came back: newest"

    def test_a_set_is_not_an_order(self):
        # update() is fed sets; the arrival order must not depend on set
        # iteration, only on which count first saw a central.
        order = modes.CentralOrder()
        order.update({"z"})
        assert order.update({"y", "z", "x"}) == ("z", "x", "y")

    def test_add_and_discard(self):
        order = modes.CentralOrder()
        order.add("a")
        order.add("b")
        order.add("a")
        assert order.order == ("a", "b") and len(order) == 2
        order.discard("a")
        order.discard("missing")
        assert order.order == ("b",)
        order.discard("b")
        assert order.newest is None
