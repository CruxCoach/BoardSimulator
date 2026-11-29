"""Shiny Wall vector code schemes: official 1/2/3/4 and legacy 2/4/6/8.

The official scheme is pinned to a capture: the official Shiny Wall app
1.1.7 sent the route "Lliga Gat 7" to this simulator (28/29 Nov 2026) and
every lit index matched the route's catalogue data hold by hold. The legacy
scheme is the older static reading of app 1.1.4 that CruxCoach 0.2.5 sends.
"""

import logging
import os
import subprocess
import sys

import pytest

from boards import board_for
from protocols.session import create_session
from protocols.shinywall import (CODES_ACCEPT, ROLE_FOOT, ROLE_HAND,
                                 ROLE_START, ROLE_TOP, SCHEME_LEGACY,
                                 SCHEME_OFFICIAL, UNKNOWN_BASE,
                                 ShinyWallOptions, ShinyWallProtocol, chunks,
                                 encode_vector, route_writes, state_vector)
from render.shinywall_headless import render_holds_text
from shinywall_geometry import ShinyWallGeometry

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Raw '+…' message of the official app 1.1.7 (after its '-'), st1, 311 digits.
CAPTURED_ST1 = (
    b"+0000000000000300000000000000000000000030000000000000011000000003000"
    b"00000020020000030003000000200020000200000000000200000000000000000000"
    b"02000000000000000000004040000000000000000000000000000000000000000000"
    b"01000130030000000000000000000000000000000000000000000000000000000000"
    b"0000000000000000000000000000000000000000.")
# "Lliga Gat 7" in the official catalogue.
CATALOGUE = {
    "start": [53, 54, 204, 208],
    "hand": [73, 76, 93, 97, 102, 114, 136],
    "foot": [13, 38, 63, 82, 86, 209, 212],
    "top": [157, 159],
}
ROLES = {"start": ROLE_START, "hand": ROLE_HAND, "foot": ROLE_FOOT,
         "top": ROLE_TOP}


def decode(stream: bytes, size: int = 507, **kwargs):
    states: list[dict[int, int]] = []
    decoder = ShinyWallProtocol(311, states.append, **kwargs)
    events = []
    for chunk in chunks(stream, size + 5):
        events.extend(decoder.feed(chunk))
    return states, events


def by_role(state: dict[int, int]) -> dict[str, list[int]]:
    return {name: sorted(i for i, r in state.items() if r == role)
            for name, role in ROLES.items()}


class TestCapturedOfficialRoute:
    def test_capture_is_one_digit_per_st1_hold(self) -> None:
        assert len(CAPTURED_ST1) == 313
        assert CAPTURED_ST1[:1] == b"+" and CAPTURED_ST1[-1:] == b"."
        assert set(CAPTURED_ST1[1:-1]) == set(b"01234")

    @pytest.mark.parametrize("size", (18, 507))   # MTU 23 and MTU 512 chunks
    def test_official_scheme_gives_the_catalogue_roles(self, size) -> None:
        states, events = decode(b"-" + CAPTURED_ST1, size)
        assert [e.kind for e in events] == ["clear", "state"]
        assert by_role(states[-1]) == CATALOGUE
        assert len(states[-1]) == 20
        assert "start 4 [53, 54, 204, 208]" in events[-1].detail
        assert "top 2 [157, 159]" in events[-1].detail

    def test_official_is_the_default(self) -> None:
        default, _ = decode(CAPTURED_ST1)
        official, _ = decode(CAPTURED_ST1, scheme=SCHEME_OFFICIAL)
        assert default == official

    def test_legacy_wall_misreads_the_official_app(self) -> None:
        # What a 2/4/6/8 wall would make of it: hands become starts, tops
        # hands, starts and feet are unknown codes (left off).
        states, events = decode(CAPTURED_ST1, scheme=SCHEME_LEGACY)
        assert [e.kind for e in events] == ["unknown-code", "state"]
        assert events[0].indices == tuple(sorted(CATALOGUE["start"]
                                                 + CATALOGUE["foot"]))
        assert by_role(states[-1]) == {"start": CATALOGUE["hand"],
                                       "hand": CATALOGUE["top"],
                                       "foot": [], "top": []}

    def test_session_logs_the_catalogue_roles(self, caplog) -> None:
        board = board_for("shinywall")
        session = create_session(board, board.variant_for("st1"), None, None,
                                 None)
        caplog.set_level(logging.INFO)
        for write in chunks(b"-", 512) + chunks(CAPTURED_ST1, 512):
            session.feed(write)
        assert by_role(session.state.get_holds()) == CATALOGUE
        assert ("start 4 [53, 54, 204, 208], hand 7 [73, 76, 93, 97, 102, "
                "114, 136], foot 7 [13, 38, 63, 82, 86, 209, 212], top 2 "
                "[157, 159]") in caplog.text
        assert "UNKNOWN-CODE" not in caplog.text


class TestLegacyScheme:
    LEGACY_ROUTE = b"+2468" + b"0" * 307 + b"."   # as CruxCoach 0.2.5 sends

    def test_legacy_reads_2468_as_start_hand_foot_top(self) -> None:
        states, events = decode(self.LEGACY_ROUTE, scheme=SCHEME_LEGACY)
        assert [e.kind for e in events] == ["state"]
        assert states == [{0: ROLE_START, 1: ROLE_HAND, 2: ROLE_FOOT,
                           3: ROLE_TOP}]

    def test_official_wall_misreads_cruxcoach_0_2_5(self) -> None:
        states, events = decode(self.LEGACY_ROUTE)
        assert [e.kind for e in events] == ["unknown-code", "state"]
        assert events[0].indices == (2, 3)
        assert "official scheme" in events[0].detail
        assert events[0].detail.endswith("2=6, 3=8")
        assert states == [{0: ROLE_HAND, 1: ROLE_TOP}]

    def test_legacy_unknown_odd_digits_reject_or_accept(self) -> None:
        stream = b"+1357" + b"0" * 307 + b"."
        rejected, events = decode(stream, scheme=SCHEME_LEGACY)
        assert rejected == [{}] and events[0].indices == (0, 1, 2, 3)
        assert "legacy scheme (0 off, 2 start, 4 hand, 6 foot, 8 top)" in (
            events[0].detail)
        accepted, _ = decode(stream, scheme=SCHEME_LEGACY,
                             codes_mode=CODES_ACCEPT)
        # Kept as unknown, never as the official roles 1 and 3.
        assert accepted == [{i: UNKNOWN_BASE + d
                             for i, d in enumerate((1, 3, 5, 7))}]

    def test_single_hold_roles_are_the_same_in_both_schemes(self) -> None:
        stream = b"-*153.*2073.*3013.*4157.*25/38/053."
        for scheme in (SCHEME_OFFICIAL, SCHEME_LEGACY):
            states, _ = decode(stream, scheme=scheme)
            assert states[-1] == {73: ROLE_HAND, 13: ROLE_FOOT, 157: ROLE_TOP,
                                  5: ROLE_HAND, 8: ROLE_FOOT}, scheme

    def test_encoder_round_trip_per_scheme(self) -> None:
        route = {0: ROLE_START, 7: ROLE_HAND, 9: ROLE_FOOT, 310: ROLE_TOP}
        for scheme in (SCHEME_OFFICIAL, SCHEME_LEGACY):
            stream = b"".join(route_writes(route, 311, mtu=23, scheme=scheme))
            states, _ = decode(stream, scheme=scheme)
            assert states[-1] == route, scheme
        assert encode_vector(state_vector(route, 311, SCHEME_LEGACY))[1:2] == b"2"

    def test_letters_and_colours_follow_the_role_not_the_digit(self) -> None:
        official, _ = decode(b"+1234" + b"0" * 307 + b".")
        legacy, _ = decode(b"+2468" + b"0" * 307 + b".", scheme=SCHEME_LEGACY)
        assert official == legacy
        geometry = ShinyWallGeometry(board_for("shinywall").variant_for("st1"))
        text = render_holds_text(geometry, legacy[-1])
        assert sorted(c for c in text if c.isalpha()) == ["F", "H", "S", "T"]
        assert text == render_holds_text(geometry, official[-1])


class TestSchemeOption:
    def make(self, **options):
        board = board_for("shinywall")
        return create_session(board, board.variant_for("st1"), None, None,
                              None, shiny=ShinyWallOptions(**options))

    def test_startup_logs_the_scheme(self, caplog) -> None:
        caplog.set_level(logging.INFO)
        self.make()
        assert ("code scheme official (0 off, 1 start, 2 hand, 3 foot, 4 top)"
                in caplog.text)
        assert "Code scheme legacy" not in caplog.text
        caplog.clear()
        session = self.make(scheme=SCHEME_LEGACY)
        assert ("code scheme legacy (0 off, 2 start, 4 hand, 6 foot, 8 top)"
                in caplog.text)
        assert "Code scheme legacy" in caplog.text
        session.feed(b"+2468.")
        assert session.state.get_holds() == {0: ROLE_START, 1: ROLE_HAND,
                                             2: ROLE_FOOT, 3: ROLE_TOP}

    def test_cli_option(self, monkeypatch) -> None:
        import main

        monkeypatch.setattr(sys, "argv", ["main.py", "--board", "shinywall",
                                          "--shiny-scheme", "legacy"])
        options, flags = main._shiny_options(main._parse_args())
        assert options.scheme == SCHEME_LEGACY and flags == ["--shiny-scheme"]

    def test_cli_rejects_unknown_scheme(self) -> None:
        result = subprocess.run(
            [sys.executable, os.path.join(REPO_ROOT, "main.py"), "--board",
             "shinywall", "--shiny-scheme", "2468", "--headless"],
            capture_output=True, text=True, timeout=60, cwd=REPO_ROOT)
        assert result.returncode == 2
        assert "--shiny-scheme" in result.stderr
