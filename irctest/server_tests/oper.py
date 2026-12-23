"""
Tests for the OPER command.

The OPER command is used to obtain IRC operator privileges.
See `RFC 1459 <https://datatracker.ietf.org/doc/html/rfc1459#section-4.1.5>`__
and `RFC 2812 <https://datatracker.ietf.org/doc/html/rfc2812#section-3.1.4>`__.
and <https://modern.ircdocs.horse/#oper-message>
"""

from irctest import cases
from irctest.numerics import (
    ERR_NEEDMOREPARAMS,
    ERR_NOOPERHOST,
    ERR_PASSWDMISMATCH,
    RPL_UMODEIS,
    RPL_YOUREOPER,
)
from irctest.patma import ANYSTR


class OperTestCase(cases.BaseServerTestCase):
    def _assertNumericsPresent(self, messages, numerics_any, expected_nick):
        """Helper to check that a numeric has correct two-parameter syntax.

        Args:
            messages: List of messages to search
            numerics_any: At least one of these numerics must be present
            expected_nick: Expected nickname in first parameter
        """
        numeric_messages = [msg for msg in messages if msg.command in numerics_any]
        self.assertTrue(
            len(numeric_messages) > 0,
            msg=f"Expected at least one {numerics_any} message",
        )
        for msg in numeric_messages:
            if msg.command == ERR_NEEDMOREPARAMS:
                # some ircds echo the command back as the second parameter
                self.assertEqual(msg.params[0], expected_nick)
            else:
                # normal numeric format: nick and freeform trailing
                self.assertMessageMatch(msg, params=[expected_nick, ANYSTR])

    def _assertNumericsNotPresent(self, messages, numerics):
        commands = {msg.command for msg in messages}
        bad_commands = commands.intersection(numerics)
        self.assertTrue(
            len(bad_commands) == 0, msg=f"Found unexpected numerics {bad_commands}"
        )

    @cases.mark_specifications("Modern")
    def testOperSuccess(self):
        """Test successful OPER authentication."""
        self.connectClient("baz", name="baz")
        self.sendLine("baz", "OPER operuser operpassword")
        messages = self.getMessages("baz")

        self._assertNumericsPresent(messages, [RPL_YOUREOPER], "baz")

        # Check that the user receives +o mode
        mode_messages = [msg for msg in messages if msg.command == "MODE"]
        self.assertEqual(
            len(mode_messages),
            1,
            msg="Expected MODE message after successful OPER command",
        )
        mode_message = mode_messages[0]
        # additional parameters are possible, e.g. if the user received a snomask
        self.assertGreaterEqual(len(mode_message.params), 2)
        self.assertEqual(mode_message.params[0], "baz")
        self.assertTrue(mode_message.params[1].startswith("+"))
        self.assertIn("o", mode_message.params[1])

        # error numerics must not be sent:
        self._assertNumericsNotPresent(messages, [ERR_NOOPERHOST, ERR_PASSWDMISMATCH])

    @cases.mark_specifications("Modern")
    def testOperFailure(self):
        """Test failed OPER authentication with incorrect password."""
        self.connectClient("baz", name="baz")
        self.sendLine("baz", "OPER operuser nottheoperpassword")
        messages = self.getMessages("baz")

        self._assertNumericsPresent(
            messages, [ERR_NOOPERHOST, ERR_PASSWDMISMATCH], "baz"
        )

        # Ensure RPL_YOUREOPER was NOT sent
        self._assertNumericsNotPresent(messages, [RPL_YOUREOPER])

    @cases.mark_specifications("Modern")
    def testOperNoPassword(self):
        """Test OPER command with no password argument."""
        self.connectClient("baz", name="baz")
        self.sendLine("baz", "OPER operuser")
        messages = self.getMessages("baz")

        self._assertNumericsPresent(
            messages, [ERR_NOOPERHOST, ERR_PASSWDMISMATCH, ERR_NEEDMOREPARAMS], "baz"
        )

        # Ensure RPL_YOUREOPER was NOT sent
        self._assertNumericsNotPresent(messages, [RPL_YOUREOPER])

    @cases.mark_specifications("Modern")
    def testOperNonexistentUser(self):
        """Test OPER command with nonexistent oper username."""
        self.connectClient("baz", name="baz")
        self.sendLine("baz", "OPER notanoperuser somepassword")
        messages = self.getMessages("baz")

        self._assertNumericsPresent(
            messages, [ERR_NOOPERHOST, ERR_PASSWDMISMATCH], "baz"
        )

        # Ensure RPL_YOUREOPER was NOT sent
        self._assertNumericsNotPresent(messages, [RPL_YOUREOPER])

    def _getUserModes(self, client):
        """Query the client's own user modes, returning the RPL_UMODEIS modestring."""
        self.sendLine(client, f"MODE {client}")
        replies = [m for m in self.getMessages(client) if m.command == RPL_UMODEIS]
        self.assertEqual(len(replies), 1, msg="Expected exactly one RPL_UMODEIS")
        self.assertGreaterEqual(len(replies[0].params), 2)
        self.assertEqual(replies[0].params[0], client)
        return replies[0].params[1]

    def _testDeoper(self, command):
        """Oper up, send ``command``, and check that operator status was removed."""
        self.connectClient("baz", name="baz")
        self.sendLine("baz", "OPER operuser operpassword")
        self._assertNumericsPresent(self.getMessages("baz"), [RPL_YOUREOPER], "baz")
        self.assertIn("o", self._getUserModes("baz"))

        self.sendLine("baz", command)
        messages = self.getMessages("baz")

        # Check that the user is notified of the removal of +o. Other modes may be
        # removed at the same time (e.g. oper-only modes, or the snomask), either
        # in the same MODE message or in separate ones.
        removed_modes = set()
        for msg in messages:
            if msg.command != "MODE":
                continue
            self.assertGreaterEqual(len(msg.params), 2)
            self.assertEqual(msg.params[0], "baz")
            sign = None
            for char in msg.params[1]:
                if char in "+-":
                    sign = char
                elif sign == "-":
                    removed_modes.add(char)
        self.assertIn(
            "o", removed_modes, msg=f"Expected a MODE message with -o after {command}"
        )

        # Check that the mode was actually removed
        self.assertNotIn("o", self._getUserModes("baz"))

    @cases.xfailIfSoftware(
        ["Sable"],
        "Sable does not advertise oper status in WHO: "
        "https://github.com/Libera-Chat/sable/issues/190",
    )
    @cases.mark_specifications("Modern")
    def testDeoperViaMode(self):
        """Test that operators can remove their own status with ``MODE <nick> -o``."""
        self._testDeoper("MODE baz -o")

    @cases.mark_specifications("Ergo")
    def testDeoperCommand(self):
        """Test Ergo's ``DEOPER``, which is equivalent to ``MODE <nick> -o``."""
        self._testDeoper("DEOPER")
