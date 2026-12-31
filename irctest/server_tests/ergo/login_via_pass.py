"""
`Ergo <https://ergo.chat/>`_-specific tests for logging into accounts via
the PASS (server password) command.
"""

from typing import Any, List, Optional

from irctest import cases
from irctest.irc_utils.message_parser import Message
from irctest.numerics import RPL_LOGGEDIN, RPL_WHOISACCOUNT

ACCOUNT = "passlogin"
PASSWORD = "sesame-open-up"


def _config(value: Any) -> cases.TestCaseControllerConfig:
    """The supported values of `accounts.login-via-pass-command` are:

    * ``true``: the client sends ``PASS accountname:accountpassword``
    * ``user``: the client sends ``PASS accountpassword`` and the account name
      as the username on the USER line
    * ``nick``: the client sends ``PASS accountpassword`` and the account name
      as the nickname on the NICK line
    """

    def ergo_config(config: dict) -> None:
        config["accounts"]["login-via-pass-command"] = value

    return cases.TestCaseControllerConfig(ergo_config=ergo_config)


class _LoginViaPassTestCase(cases.BaseServerTestCase):
    run_services = True

    def setUp(self) -> None:
        super().setUp()
        self.controller.registerUser(self, ACCOUNT, PASSWORD)

    def _register(
        self, pass_param: Optional[str], nick: str, username: str
    ) -> List[Message]:
        """Registers a fresh connection with PASS (if `pass_param` is not None),
        NICK, and USER, and returns every message received up to the end
        of the welcome burst."""
        client = self.addClient()
        if pass_param is not None:
            self.sendLine(client, f"PASS {pass_param}")
        self.sendLine(client, f"NICK {nick}")
        self.sendLine(client, f"USER {username} 0 * :login-via-pass test")
        messages = self.skipToWelcome(client)
        messages.extend(self.getMessages(client))
        self.client = client
        return messages

    def _whois_account(self, nick: str) -> Optional[str]:
        self.sendLine(self.client, f"WHOIS {nick}")
        for msg in self.getMessages(self.client):
            if msg.command == RPL_WHOISACCOUNT:
                return msg.params[2]
        return None

    def assertLoggedIn(self, messages: List[Message], nick: str) -> None:
        loggedin = [m for m in messages if m.command == RPL_LOGGEDIN]
        self.assertEqual(
            len(loggedin), 1, f"Expected exactly one RPL_LOGGEDIN, got {messages}"
        )
        self.assertMessageMatch(loggedin[0], command=RPL_LOGGEDIN)
        self.assertEqual(loggedin[0].params[2], ACCOUNT, loggedin[0])
        self.assertEqual(self._whois_account(nick), ACCOUNT)

    def assertNotLoggedIn(self, messages: List[Message], nick: str) -> None:
        self.assertNotIn(
            RPL_LOGGEDIN,
            [m.command for m in messages],
            "Unexpected RPL_LOGGEDIN",
        )
        self.assertEqual(self._whois_account(nick), None)


@cases.mark_specifications("Ergo")
class LoginViaPassTrueTestCase(_LoginViaPassTestCase):
    """login-via-pass-command: true -- PASS accountname:accountpassword"""

    @staticmethod
    def config() -> cases.TestCaseControllerConfig:
        return _config(True)

    def testSuccess(self):
        messages = self._register(f"{ACCOUNT}:{PASSWORD}", "somenick", "someuser")
        self.assertLoggedIn(messages, "somenick")

    def testSuccessTrailing(self):
        """The credentials may also be sent as a trailing parameter."""
        messages = self._register(f":{ACCOUNT}:{PASSWORD}", "somenick", "someuser")
        self.assertLoggedIn(messages, "somenick")

    def testWrongPassword(self):
        messages = self._register(f"{ACCOUNT}:wrongpassword", "somenick", "someuser")
        self.assertNotLoggedIn(messages, "somenick")

    def testUserLineIgnored(self):
        """With `true`, the account name on the USER line has no effect."""
        messages = self._register(PASSWORD, "somenick", ACCOUNT)
        self.assertNotLoggedIn(messages, "somenick")


@cases.mark_specifications("Ergo")
class LoginViaPassUserTestCase(_LoginViaPassTestCase):
    """login-via-pass-command: user -- account name on USER, password on PASS"""

    @staticmethod
    def config() -> cases.TestCaseControllerConfig:
        return _config("user")

    def testSuccess(self):
        messages = self._register(PASSWORD, "somenick", ACCOUNT)
        self.assertLoggedIn(messages, "somenick")

    def testWrongPassword(self):
        messages = self._register("wrongpassword", "somenick", ACCOUNT)
        self.assertNotLoggedIn(messages, "somenick")

    def testWrongAccount(self):
        messages = self._register(PASSWORD, "somenick", "notanaccount")
        self.assertNotLoggedIn(messages, "somenick")

    def testCombinedFormatIgnored(self):
        """With `user`, the `account:password` PASS format is not accepted."""
        messages = self._register(f"{ACCOUNT}:{PASSWORD}", "somenick", "someuser")
        self.assertNotLoggedIn(messages, "somenick")


@cases.mark_specifications("Ergo")
class LoginViaPassNickTestCase(_LoginViaPassTestCase):
    """login-via-pass-command: nick -- account name on NICK, password on PASS"""

    @staticmethod
    def config() -> cases.TestCaseControllerConfig:
        return _config("nick")

    def testSuccess(self):
        messages = self._register(PASSWORD, ACCOUNT, "someuser")
        self.assertLoggedIn(messages, ACCOUNT)

    def testWrongPassword(self):
        # the nick is reserved by the account (strict nick reservation), so a
        # failed login must not leave the client holding that nick
        client = self.addClient()
        self.sendLine(client, "PASS wrongpassword")
        self.sendLine(client, f"NICK {ACCOUNT}")
        self.sendLine(client, "USER someuser 0 * :login-via-pass test")
        messages = self.getMessages(client)
        self.assertNotIn(RPL_LOGGEDIN, [m.command for m in messages])
        self.assertNotIn("001", [m.command for m in messages])

    def testUserLineIgnored(self):
        """With `nick`, the account name on the USER line has no effect."""
        messages = self._register(PASSWORD, "somenick", ACCOUNT)
        self.assertNotLoggedIn(messages, "somenick")

    def testCombinedFormatIgnored(self):
        """With `nick`, the `account:password` PASS format is not accepted."""
        messages = self._register(f"{ACCOUNT}:{PASSWORD}", "somenick", "someuser")
        self.assertNotLoggedIn(messages, "somenick")
