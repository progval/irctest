"""
`Ergo <https://ergo.chat/>`_-specific tests of account suspension
(``NS SUSPEND``), including its interaction with always-on.
"""

import time
from typing import List, Set

from irctest import cases
from irctest.controllers.ergo import BASE_CAPS
from irctest.irc_utils.junkdrawer import parse_rplnamreply
from irctest.irc_utils.message_parser import Message
from irctest.irc_utils.sasl import sasl_plain_blob
from irctest.numerics import (
    ERR_NICKNAMEINUSE,
    ERR_NOSUCHNICK,
    ERR_SASLFAIL,
    RPL_WHOISCHANNELS,
    RPL_YOUREOPER,
)

PASSWORD = "alice_password"


class _SuspendTestCase(cases.BaseServerTestCase):
    @staticmethod
    def config() -> cases.TestCaseControllerConfig:
        def ergo_config(config: dict) -> None:
            # NS SUSPEND requires the `ban` capability
            config["oper-classes"]["server-admin"]["capabilities"].append("ban")

        return cases.TestCaseControllerConfig(ergo_config=ergo_config)

    def _connectOper(self) -> None:
        self.connectClient("root", name="root")
        self.sendLine("root", "OPER operuser operpassword")
        self.assertIn(RPL_YOUREOPER, [m.command for m in self.getMessages("root")])

    def _connectAlice(self, name: str = "alice") -> List[Message]:
        return self.connectClient(
            "alice",
            name=name,
            account="alice",
            password=PASSWORD,
            capabilities=list(BASE_CAPS),
        )

    def _nickserv(self, client: str, command: str) -> List[str]:
        """Sends a command to NickServ and returns the text of its replies."""
        self.sendLine(client, f"PRIVMSG NickServ :{command}")
        return [m.params[1] for m in self.getMessages(client) if m.command == "NOTICE"]

    def _suspendAlice(self, args: str = "") -> None:
        self.assertEqual(
            self._nickserv("root", f"SUSPEND ADD alice {args}".strip()),
            ["Successfully suspended account alice"],
        )

    def _unsuspendAlice(self) -> None:
        self.assertEqual(
            self._nickserv("root", "SUSPEND DEL alice"),
            ["Successfully un-suspended account alice"],
        )

    def _names(self, client: str, channel: str) -> Set[str]:
        self.sendLine(client, f"NAMES {channel}")
        return parse_rplnamreply(self.getMessages(client))

    def assertLoginFails(self) -> None:
        """Checks that alice's correct password is rejected due to suspension."""
        client = "login_attempt"
        self.addClient(client)
        self.sendLine(client, "CAP LS 302")
        self.getCapLs(client)
        self.requestCapabilities(client, ["sasl"])
        self.sendLine(client, "AUTHENTICATE PLAIN")
        self.assertMessageMatch(
            self.getRegistrationMessage(client), command="AUTHENTICATE", params=["+"]
        )
        self.sendLine(client, sasl_plain_blob("alice", PASSWORD))
        msg = self.getRegistrationMessage(client)
        self.assertMessageMatch(msg, command=ERR_SASLFAIL)
        self.assertIn("Account has been suspended", msg.params[-1])
        self.removeClient(client)

    def assertKilledWithReason(self, client: str, reason: str) -> None:
        """Checks that the client was sent the reason, then disconnected.
        Its earlier messages must have been read already."""
        msgs = self.getMessages(client, synchronize=False)
        errors = [m for m in msgs if m.command == "ERROR"]
        self.assertEqual(len(errors), 1, f"Expected one ERROR, got: {msgs}")
        self.assertIn("Account alice suspended", errors[0].params[0])
        self.assertIn(reason, errors[0].params[0])
        self.assertDisconnected(client)

    def assertSeesAliceQuit(self, client: str) -> None:
        quits = [m for m in self.getMessages(client) if m.command == "QUIT"]
        self.assertEqual(len(quits), 1, f"Expected one QUIT, got: {quits}")
        self.assertTrue((quits[0].prefix or "").startswith("alice!"), str(quits[0]))

    def assertNickAbsent(self, client: str, nick: str) -> None:
        self.sendLine(client, f"WHOIS {nick}")
        self.assertIn(ERR_NOSUCHNICK, [m.command for m in self.getMessages(client)])


@cases.mark_services
class SuspendTestCase(_SuspendTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.controller.registerUser(self, "alice", PASSWORD)
        self._connectOper()

    @cases.mark_specifications("Ergo")
    def test_suspend_and_unsuspend(self):
        """Suspension disconnects all sessions and prevents logins until reversed."""
        self._connectAlice()
        self.joinChannel("alice", "#test")
        self._connectAlice(name="alice_second_session")
        self.connectClient("bob", name="bob")
        self.joinChannel("bob", "#test")
        self.assertEqual(self._names("bob", "#test"), {"@alice", "bob"})
        self.getMessages("alice")
        self.getMessages("alice_second_session")

        self._suspendAlice("being very naughty")

        self.assertKilledWithReason("alice", "being very naughty")
        self.assertKilledWithReason("alice_second_session", "being very naughty")
        self.assertSeesAliceQuit("bob")
        self.assertEqual(self._names("bob", "#test"), {"bob"})
        self.assertLoginFails()

        # the nickname is still reserved
        self.addClient("guest")
        self.sendLine("guest", "NICK alice")
        self.sendLine("guest", "USER guest 0 * :guest")
        self.assertMessageMatch(
            self.getRegistrationMessage("guest"), command=ERR_NICKNAMEINUSE
        )
        self.removeClient("guest")

        self._unsuspendAlice()
        self._connectAlice()

    @cases.mark_specifications("Ergo")
    def test_list_and_info(self):
        """Active suspensions are shown by NS SUSPEND LIST and NS INFO."""
        none_active = ["There are 0 active account suspensions."]
        self.assertEqual(self._nickserv("root", "SUSPEND LIST"), none_active)
        self.assertNotIn("suspended", " ".join(self._nickserv("root", "INFO alice")))

        self._suspendAlice("DURATION 1h being very naughty")

        listing = self._nickserv("root", "SUSPEND LIST")
        self.assertEqual(len(listing), 2, str(listing))
        self.assertEqual(listing[0], "There are 1 active account suspensions.")
        self.assertIn("Account alice suspended at", listing[1])
        self.assertIn("Duration: 1h0m0s.", listing[1])
        self.assertIn("Reason: being very naughty", listing[1])
        # XXX: we don't check the account name in the output of INFO, because
        # Ergo omits it ("Account  suspended at [...]")
        info = " ".join(self._nickserv("root", "INFO alice"))
        self.assertIn("Account alice suspended at", info)
        self.assertIn(
            "Duration: 1h0m0s. Reason: being very naughty",
            info,
        )

        self._unsuspendAlice()
        self.assertEqual(self._nickserv("root", "SUSPEND LIST"), none_active)
        self.assertNotIn("suspended", " ".join(self._nickserv("root", "INFO alice")))

    @cases.mark_specifications("Ergo")
    def test_duration(self):
        """A suspension with a duration expires by itself."""
        self._suspendAlice("DURATION 2s being slightly naughty")
        self.assertLoginFails()
        time.sleep(2.5)
        self._connectAlice()

    @cases.mark_specifications("Ergo")
    def test_errors(self):
        for command, response in [
            ("SUSPEND ADD nonexistent", "No such account"),
            ("SUSPEND DEL nonexistent", "No such account"),
            ("SUSPEND DEL alice", "Account was not suspended"),
            (
                "SUSPEND ADD alice DURATION invalid reason",
                "Invalid time duration for NS SUSPEND",
            ),
            ("SUSPEND ADD", "Invalid parameters"),
            ("SUSPEND DEL", "Invalid parameters"),
            ("SUSPEND FROBNICATE alice", "Invalid parameters"),
        ]:
            self.assertEqual(self._nickserv("root", command), [response], command)

        # none of these suspended alice
        self._connectAlice()

    @cases.mark_specifications("Ergo")
    def test_requires_privileges(self):
        self._connectAlice()
        self.connectClient("bob", name="bob")
        for command in ("SUSPEND ADD alice", "SUSPEND DEL alice", "SUSPEND LIST"):
            self.assertEqual(
                self._nickserv("bob", command), ["Command restricted"], command
            )

        # alice is still connected, and can still log in
        self.getMessages("alice")
        self._connectAlice(name="alice_second_session")


@cases.mark_services
class SuspendAlwaysOnTestCase(_SuspendTestCase):
    def setUp(self) -> None:
        """Makes alice always-on, and an operator of #test, which bob is also in."""
        super().setUp()
        self.controller.registerUser(self, "alice", PASSWORD)
        self._connectOper()
        self._connectAlice()
        self._nickserv("alice", "SET always-on true")
        self.joinChannel("alice", "#test")
        self._connectBob()
        self.assertEqual(self._names("bob", "#test"), {"@alice", "bob"})
        self.getMessages("alice")

    def _connectBob(self) -> None:
        self.connectClient("bob", name="bob")
        self.joinChannel("bob", "#test")

    def _detachAlice(self) -> None:
        self.sendLine("alice", "QUIT")
        self.assertDisconnected("alice")

    def _restartWithAlicePersisted(self) -> None:
        """Restarts the server, then checks that alice's client was recreated.

        Ergo only recreates always-on clients that have a stored last-seen time,
        which is written periodically and on shutdown, but not on suspension.
        Without this initial restart, alice would be missing after later restarts
        whether or not she was suspended."""
        self.controller.restart()  # type: ignore[attr-defined]
        self._connectOper()
        self._connectBob()
        self.assertEqual(self._names("bob", "#test"), {"@alice", "bob"})

    def assertAliceStillAlwaysOn(self) -> None:
        """Given that alice is connected, checks that always-on is still enabled,
        i.e. that she stays in a new channel after disconnecting."""
        self.joinChannel("alice", "#new")
        self.joinChannel("bob", "#new")
        self._detachAlice()
        self.assertEqual(self._names("bob", "#new"), {"@alice", "bob"})

    @cases.mark_specifications("Ergo")
    def test_suspend_attached(self):
        """Suspension removes an always-on client that has an active session."""
        self._suspendAlice("being very naughty")

        self.assertKilledWithReason("alice", "being very naughty")
        self.assertSeesAliceQuit("bob")
        self.assertEqual(self._names("bob", "#test"), {"bob"})
        self.assertNickAbsent("bob", "alice")
        self.assertLoginFails()

    @cases.mark_specifications("Ergo")
    def test_suspend_detached(self):
        """Suspension removes an always-on client that has no active sessions."""
        self._detachAlice()
        self.assertEqual(self._names("bob", "#test"), {"@alice", "bob"})

        self._suspendAlice()

        self.assertSeesAliceQuit("bob")
        self.assertEqual(self._names("bob", "#test"), {"bob"})
        self.assertNickAbsent("bob", "alice")
        self.assertLoginFails()

    @cases.mark_specifications("Ergo")
    def test_suspension_persists_after_restart(self):
        """The always-on client of a suspended account isn't recreated on startup."""
        self._restartWithAlicePersisted()
        self._suspendAlice("being very naughty")

        self.controller.restart()

        self._connectBob()
        self.assertEqual(self._names("bob", "#test"), {"@bob"})
        self.assertNickAbsent("bob", "alice")
        self.assertLoginFails()

        self._connectOper()
        listing = self._nickserv("root", "SUSPEND LIST")
        self.assertEqual(len(listing), 2, str(listing))
        self.assertIn("Account alice suspended at", listing[1])
        self.assertIn("Reason: being very naughty", listing[1])

    @cases.mark_specifications("Ergo")
    def test_unsuspend_then_login(self):
        """After unsuspension, the user can log in and is still always-on,
        but has lost their channel memberships."""
        self._suspendAlice()
        self.assertDisconnected("alice")
        self._unsuspendAlice()
        # unsuspending does not bring the client back by itself
        self.assertNickAbsent("bob", "alice")

        welcome = self._connectAlice()

        self.assertNotIn("JOIN", [m.command for m in welcome])
        self.assertEqual(self._names("bob", "#test"), {"bob"})
        self.assertAliceStillAlwaysOn()

    @cases.mark_specifications("Ergo")
    def test_unsuspend_then_restart(self):
        """After unsuspension and a restart, the user can log in and is still
        always-on."""
        self._restartWithAlicePersisted()
        self._suspendAlice()
        self._unsuspendAlice()
        self.assertNickAbsent("bob", "alice")

        self.controller.restart()

        self._connectBob()
        self._connectAlice()
        # alice should not be in any channels here
        self.sendLine("alice", "WHOIS ALICE")
        self.assertNotIn(
            RPL_WHOISCHANNELS, {msg.command for msg in self.getMessages("alice")}
        )
        self.assertAliceStillAlwaysOn()
