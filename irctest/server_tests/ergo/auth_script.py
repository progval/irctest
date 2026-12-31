"""
`Ergo <https://ergo.chat/>`_-specific tests for external authentication
via ``accounts.auth-script``.
"""

import base64
import hashlib
import json
import os
import socketserver
import ssl
import subprocess
import sys
import threading
from typing import Any, Dict, List, Optional, Tuple, Union

from irctest import cases
from irctest.irc_utils.message_parser import Message
from irctest.irc_utils.sasl import sasl_plain_blob
from irctest.numerics import (
    ERR_SASLFAIL,
    RPL_LOGGEDIN,
    RPL_SASLSUCCESS,
    RPL_UMODEIS,
    RPL_WHOISACCOUNT,
    RPL_WHOISOPERATOR,
    RPL_YOUREOPER,
)
from irctest.patma import ANYSTR

# Logs its input to the file argv[1] (one JSON object per line), then responds
# according to the rules in argv[2], a single JSON-encoded list of
# [expected, response] pairs. The first rule such that
# all the items of `expected` are present in the input is applied.
# String responses are printed verbatim, to simulate a misbehaving script.
AUTH_SCRIPT = """
import json, sys

line = sys.stdin.readline()
with open(sys.argv[1], "a") as log:
    log.write(line)
request = json.loads(line)
response = {"success": False}
for expected, candidate in json.loads(sys.argv[2]):
    if expected.items() <= request.items():
        response = candidate
        break
print(response if isinstance(response, str) else json.dumps(response))
"""

REQUEST_LOG = "auth_script_requests.jsonl"

Rule = Tuple[Dict[str, Any], Union[str, Dict[str, Any]]]


def _passphrase_rule(account: str, response: Union[str, Dict[str, Any]]) -> Rule:
    return ({"accountName": account, "passphrase": "scriptpass"}, response)


class _AuthScriptTestCase(cases.BaseServerTestCase):
    run_services = True

    RULES: List[Rule] = []
    AUTOCREATE = True

    @classmethod
    def config(cls) -> cases.TestCaseControllerConfig:  # type: ignore[override]
        return cases.TestCaseControllerConfig(ergo_config=cls.ergo_config)

    @classmethod
    def scriptArgs(cls, directory: str) -> List[str]:
        return [
            "-c",
            AUTH_SCRIPT,
            os.path.join(directory, REQUEST_LOG),
            json.dumps(cls.RULES),
        ]

    @classmethod
    def ergo_config(cls, config: Dict) -> None:
        # the controller creates a fresh directory for each test
        directory = os.path.dirname(config["datastore"]["path"])
        config["accounts"]["auth-script"] = {
            "enabled": True,
            "command": sys.executable,
            "args": cls.scriptArgs(directory),
            "autocreate": cls.AUTOCREATE,
            "timeout": "60s",
            "kill-timeout": "10s",
            "max-concurrency": 64,
        }

    def scriptRequests(self) -> List[Dict[str, Any]]:
        """Returns all the inputs the script received so far."""
        path = self.controller.directory / REQUEST_LOG  # type: ignore[attr-defined]
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    def startSasl(self, mechanism: str) -> int:
        """Connects a new client and starts a SASL exchange."""
        client: int = self.addClient()
        self.requestCapabilities(client, ["sasl"])
        self.sendLine(client, f"AUTHENTICATE {mechanism}")
        self.assertMessageMatch(
            self.getRegistrationMessage(client), command="AUTHENTICATE", params=["+"]
        )
        return client

    def startPlain(self, account: str, password: str) -> int:
        client = self.startSasl("PLAIN")
        self.sendLine(client, sasl_plain_blob(account, password))
        return client

    def assertSaslSuccess(self, client: int, account: str) -> None:
        self.assertMessageMatch(
            self.getRegistrationMessage(client),
            command=RPL_LOGGEDIN,
            params=[ANYSTR, ANYSTR, account, ANYSTR],
        )
        self.assertMessageMatch(
            self.getRegistrationMessage(client), command=RPL_SASLSUCCESS
        )

    def assertSaslFail(self, client: int) -> None:
        self.assertMessageMatch(
            self.getRegistrationMessage(client), command=ERR_SASLFAIL
        )

    def finishRegistration(self, client: int, nick: str) -> List[Message]:
        """Returns all messages up to the end of the welcome burst."""
        self.sendLine(client, f"NICK {nick}")
        self.sendLine(client, "USER username 0 * :Realname")
        self.sendLine(client, "CAP END")
        return self.skipToWelcome(client) + self.getMessages(client)

    def whois(self, client: int, nick: str) -> Dict[str, Message]:
        self.sendLine(client, f"WHOIS {nick}")
        return {msg.command: msg for msg in self.getMessages(client)}

    def assertAccount(self, client: int, nick: str, account: Optional[str]) -> None:
        whois = self.whois(client, nick)
        if account is None:
            self.assertNotIn(RPL_WHOISACCOUNT, whois)
        else:
            self.assertIn(RPL_WHOISACCOUNT, whois)
            self.assertMessageMatch(
                whois[RPL_WHOISACCOUNT], params=[nick, nick, account, ANYSTR]
            )

    def _umodes(self, client: int, nick: str) -> str:
        self.sendLine(client, f"MODE {nick}")
        (msg,) = [m for m in self.getMessages(client) if m.command == RPL_UMODEIS]
        return msg.params[1]

    def assertOper(
        self, client: int, nick: str, messages: List[Message], whois_line: str
    ) -> None:
        """Checks the client was opered up during ``messages``, with the operator
        block that has the given whois-line."""
        self.assertEqual(
            len([m for m in messages if m.command == RPL_YOUREOPER]), 1, str(messages)
        )
        self.assertIn("o", self._umodes(client, nick))
        whois = self.whois(client, nick)
        self.assertIn(RPL_WHOISOPERATOR, whois)
        self.assertMessageMatch(
            whois[RPL_WHOISOPERATOR], params=[nick, nick, whois_line]
        )

    def assertNotOper(self, client: int, nick: str, messages: List[Message]) -> None:
        self.assertNotIn(RPL_YOUREOPER, [m.command for m in messages])
        self.assertNotIn("o", self._umodes(client, nick))
        self.assertNotIn(RPL_WHOISOPERATOR, self.whois(client, nick))


@cases.mark_specifications("Ergo")
@cases.mark_services
class AuthScriptPassphraseTestCase(_AuthScriptTestCase):
    RULES = [
        _passphrase_rule("alice", {"success": True}),
        _passphrase_rule("alias", {"success": True, "accountName": "canonical"}),
        _passphrase_rule("error", {"success": True, "error": "database is down"}),
        _passphrase_rule("malformed", "this is not JSON"),
    ]

    def testSuccess(self):
        """The script accepts the credentials, and the account is autocreated."""
        client = self.startPlain("alice", "scriptpass")
        self.assertSaslSuccess(client, "alice")
        self.finishRegistration(client, "alice")
        self.assertAccount(client, "alice", "alice")
        self.assertEqual(
            self.scriptRequests(),
            [{"accountName": "alice", "passphrase": "scriptpass", "ip": "127.0.0.1"}],
        )

    def testClientIP(self):
        """The script receives the client's real IP, not the proxy's."""
        client = self.addClient()
        self.sendLine(client, "PROXY TCP4 1.1.1.1 127.0.0.1 65533 6667")
        self.requestCapabilities(client, ["sasl"])
        self.authenticateClient(client, "alice", "scriptpass")
        self.assertEqual([r["ip"] for r in self.scriptRequests()], ["1.1.1.1"])

    def testAccountNameOverride(self):
        """An ``accountName`` in the output takes precedence over the client's."""
        client = self.startPlain("alias", "scriptpass")
        self.assertSaslSuccess(client, "canonical")
        self.finishRegistration(client, "canonical")
        self.assertAccount(client, "canonical", "canonical")

    def testRejected(self):
        client = self.startPlain("alice", "wrongpass")
        self.assertSaslFail(client)
        self.assertEqual(len(self.scriptRequests()), 1)
        self.finishRegistration(client, "somenick")
        self.assertAccount(client, "somenick", None)

    def testErrorOverridesSuccess(self):
        """If the script reports an error, ``success`` is disregarded."""
        self.assertSaslFail(self.startPlain("error", "scriptpass"))

    def testMalformedOutput(self):
        self.assertSaslFail(self.startPlain("malformed", "scriptpass"))

    def testFallbackToLocalDatabase(self):
        """ "after a failed script invocation, Ergo will proceed to check the
        credentials against its local database." """
        self.controller.registerUser(self, "bob", "localpass")
        client = self.startPlain("bob", "localpass")
        self.assertSaslSuccess(client, "bob")
        self.assertEqual(
            self.scriptRequests(),
            [{"accountName": "bob", "passphrase": "localpass", "ip": "127.0.0.1"}],
        )

        self.assertSaslFail(self.startPlain("bob", "wrongpass"))

    def testNickServIdentify(self):
        """The script is also used for logins after connection registration."""
        self.connectClient("somenick", name="client")
        self.sendLine("client", "PRIVMSG NickServ :IDENTIFY alice scriptpass")
        self.getMessages("client")
        self.assertEqual(
            self.scriptRequests(),
            [{"accountName": "alice", "passphrase": "scriptpass", "ip": "127.0.0.1"}],
        )
        self.assertAccount("client", "somenick", "alice")


@cases.mark_specifications("Ergo")
@cases.mark_services
class AuthScriptNoAutocreateTestCase(_AuthScriptTestCase):
    RULES = [_passphrase_rule("alice", {"success": True})]
    AUTOCREATE = False

    def testNonexistentAccount(self):
        self.assertSaslFail(self.startPlain("alice", "scriptpass"))
        self.assertEqual(len(self.scriptRequests()), 1)

    def testExistingAccount(self):
        self.controller.registerUser(self, "alice", "localpass")
        client = self.startPlain("alice", "scriptpass")
        self.assertSaslSuccess(client, "alice")


def _add_oper_blocks(config: Dict) -> None:
    password = config["opers"]["operuser"]["password"]
    config["opers"].update(
        {
            # the password is required for /OPER, but not for external authentication
            "autooper": {
                "class": "server-admin",
                "whois-line": "is an automatic operator",
                "password": password,
                "auto": True,
            },
            "manualoper": {
                "class": "server-admin",
                "whois-line": "is a manual operator",
                "password": password,
            },
        }
    )


@cases.mark_specifications("Ergo")
@cases.mark_services
class AuthScriptOperTestCase(_AuthScriptTestCase):
    """Tests the ``oper`` key of the script's output, "the name of an operator
    block with ``auto: true`` to grant to the user when they finish connecting"
    """

    RULES = [
        _passphrase_rule("admin", {"success": True, "oper": "autooper"}),
        _passphrase_rule("casefold", {"success": True, "oper": "AutoOper"}),
        _passphrase_rule("manual", {"success": True, "oper": "manualoper"}),
        _passphrase_rule("unknown", {"success": True, "oper": "nonexistent"}),
        _passphrase_rule("regular", {"success": True}),
        _passphrase_rule("rejected", {"success": False, "oper": "autooper"}),
    ]

    @classmethod
    def ergo_config(cls, config: Dict) -> None:
        super().ergo_config(config)
        _add_oper_blocks(config)

    def _testNotGranted(self, account: str) -> None:
        """Login succeeds, but does not grant operator status"""
        client = self.startPlain(account, "scriptpass")
        self.assertSaslSuccess(client, account)
        messages = self.finishRegistration(client, account)
        self.assertAccount(client, account, account)
        self.assertNotOper(client, account, messages)

    def testGranted(self):
        client = self.startPlain("admin", "scriptpass")
        self.assertSaslSuccess(client, "admin")
        messages = self.finishRegistration(client, "admin")
        self.assertAccount(client, "admin", "admin")
        self.assertOper(client, "admin", messages, "is an automatic operator")

    def testOperNameCasefolded(self):
        client = self.startPlain("casefold", "scriptpass")
        self.assertSaslSuccess(client, "casefold")
        messages = self.finishRegistration(client, "casefold")
        self.assertOper(client, "casefold", messages, "is an automatic operator")

    def testNoOper(self):
        self._testNotGranted("regular")

    def testNonAutoBlock(self):
        """Operator blocks without ``auto: true`` cannot be granted."""
        self._testNotGranted("manual")

    def testUnknownBlock(self):
        self._testNotGranted("unknown")

    def testRejected(self):
        """``oper`` has no effect if the script rejects the credentials."""
        client = self.startPlain("rejected", "scriptpass")
        self.assertSaslFail(client)
        messages = self.finishRegistration(client, "somenick")
        self.assertNotOper(client, "somenick", messages)

    def testRejectedWithLocalFallback(self):
        """``oper`` has no effect if the script rejects the credentials, even if
        they are then accepted by the local database."""
        self.controller.registerUser(self, "rejected", "scriptpass")
        self._testNotGranted("rejected")

    def testLoginAfterRegistration(self):
        """``oper`` is only applied when the client finishes connecting, so later
        logins do not grant it."""
        messages = self.connectClient("somenick", name="client")
        self.sendLine("client", "PRIVMSG NickServ :IDENTIFY admin scriptpass")
        messages += self.getMessages("client")
        self.assertAccount("client", "somenick", "admin")
        self.assertNotOper("client", "somenick", messages)


@cases.mark_specifications("Ergo")
@cases.mark_services
class AuthScriptCertfpTestCase(_AuthScriptTestCase):
    ssl = True

    # matches any input; tests check the certificate in the logged request
    RULES = [({}, {"success": True, "accountName": "certuser"})]

    def addClient(self, *args, **kwargs):
        name = super().addClient(*args, **kwargs)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        # any certificate will do, so reuse the server's
        context.load_cert_chain(self.controller.pem_path, self.controller.key_path)
        client = self.clients[name]
        client.conn = context.wrap_socket(client.conn)
        client.ssl = True
        return name

    def testCertfp(self):
        client = self.startSasl("EXTERNAL")
        self.sendLine(client, "AUTHENTICATE +")
        self.assertSaslSuccess(client, "certuser")
        self.finishRegistration(client, "certuser")
        self.assertAccount(client, "certuser", "certuser")

        (request,) = self.scriptRequests()
        self.assertEqual(set(request), {"certfp", "peerCerts", "ip"})
        cert = ssl.PEM_cert_to_DER_cert(self.controller.pem_path.read_text())
        self.assertEqual(request["certfp"], hashlib.sha256(cert).hexdigest())
        self.assertEqual(
            [ssl.PEM_cert_to_DER_cert(pem) for pem in request["peerCerts"]], [cert]
        )
        self.assertEqual(request["ip"], "127.0.0.1")


@cases.mark_specifications("Ergo")
@cases.mark_services
class AuthScriptOAuth2TestCase(_AuthScriptTestCase):
    """Tests ``accounts.oauth2.auth-script``, which delegates the validation of
    bearer tokens to the script."""

    RULES = [
        (
            {"oauth2": {"token": "admintoken"}},
            {"success": True, "accountName": "admin", "oper": "autooper"},
        ),
        (
            {"oauth2": {"token": "manualtoken"}},
            {"success": True, "accountName": "manual", "oper": "manualoper"},
        ),
        (
            {
                "oauth2": {
                    "username": "alice",
                    "token": "alicetoken",
                    "host": "irc.example.com",
                    "port": 6697,
                }
            },
            {"success": True, "accountName": "alice"},
        ),
    ]

    @classmethod
    def ergo_config(cls, config: Dict) -> None:
        super().ergo_config(config)
        _add_oper_blocks(config)
        config["accounts"]["oauth2"] = {
            "enabled": True,
            "autocreate": True,
            "auth-script": True,
            "introspection-timeout": "10s",
        }

    def startOAuthBearer(self, token: str, gs2: str = "n,,", fields: str = "") -> int:
        client = self.startSasl("OAUTHBEARER")
        payload = f"{gs2}\x01{fields}auth=Bearer {token}\x01\x01"
        blob = base64.b64encode(payload.encode()).decode()
        self.sendLine(client, f"AUTHENTICATE {blob}")
        return client

    def testSuccess(self):
        client = self.startOAuthBearer(
            "alicetoken",
            gs2="n,a=alice,",
            fields="host=irc.example.com\x01port=6697\x01",
        )
        self.assertSaslSuccess(client, "alice")
        messages = self.finishRegistration(client, "alice")
        self.assertAccount(client, "alice", "alice")
        self.assertNotOper(client, "alice", messages)
        self.assertEqual(
            self.scriptRequests(),
            [
                {
                    "oauth2": {
                        "username": "alice",
                        "token": "alicetoken",
                        "host": "irc.example.com",
                        "port": 6697,
                    },
                    "ip": "127.0.0.1",
                }
            ],
        )

    def assertInvalidTokenChallenge(self, client: int) -> None:
        """RFC 7628: the server sends the error as a challenge, which the client
        acknowledges with a dummy response before the exchange fails."""
        msg = self.getRegistrationMessage(client)
        self.assertMessageMatch(msg, command="AUTHENTICATE", params=[ANYSTR])
        self.assertEqual(
            json.loads(base64.b64decode(msg.params[0]))["status"], "invalid_token"
        )

    def testInvalidToken(self):
        client = self.startOAuthBearer("wrongtoken")
        self.assertInvalidTokenChallenge(client)
        self.sendLine(client, "AUTHENTICATE AQ==")
        self.assertSaslFail(client)
        self.assertEqual(len(self.scriptRequests()), 1)

    def testInvalidTokenCapEnd(self):
        """The client ends capability negotiation instead of acknowledging the
        error challenge: it registers, but is not logged in."""
        client = self.startOAuthBearer("wrongtoken")
        self.assertInvalidTokenChallenge(client)
        messages = self.finishRegistration(client, "somenick")
        self.assertNotIn(RPL_LOGGEDIN, [m.command for m in messages])
        self.assertAccount(client, "somenick", None)
        self.assertEqual(len(self.scriptRequests()), 1)

    def testOperGranted(self):
        client = self.startOAuthBearer("admintoken")
        self.assertSaslSuccess(client, "admin")
        messages = self.finishRegistration(client, "admin")
        self.assertOper(client, "admin", messages, "is an automatic operator")

    def testOperNonAutoBlock(self):
        client = self.startOAuthBearer("manualtoken")
        self.assertSaslSuccess(client, "manual")
        messages = self.finishRegistration(client, "manual")
        self.assertNotOper(client, "manual", messages)


@cases.mark_specifications("Ergo")
@cases.mark_services
class AuthScriptSocketTestCase(_AuthScriptTestCase):
    """Tests ``accounts.auth-script.socket``, which sends the input to a persistent
    process over a Unix domain socket, instead of spawning a command."""

    RULES = [_passphrase_rule("admin", {"success": True, "oper": "autooper"})]
    SOCKET = "auth.sock"

    @classmethod
    def ergo_config(cls, config: Dict) -> None:
        super().ergo_config(config)
        _add_oper_blocks(config)
        script_config = config["accounts"]["auth-script"]
        del script_config["command"]
        del script_config["args"]
        directory = os.path.dirname(config["datastore"]["path"])
        script_config["socket"] = os.path.join(directory, cls.SOCKET)

    def setUp(self) -> None:
        super().setUp()
        directory = self.controller.directory  # type: ignore[attr-defined]
        command = [sys.executable, *self.scriptArgs(str(directory))]

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                # delegate to the same script as the other tests
                line = self.rfile.readline()
                self.wfile.write(subprocess.check_output(command, input=line))

        # Ergo only connects to the socket when a client authenticates, so it is
        # fine to start listening after Ergo
        self.server = socketserver.ThreadingUnixStreamServer(
            str(directory / self.SOCKET), Handler
        )
        self.server_thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )
        self.server_thread.start()

    def stopServer(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.server_thread.join()

    def tearDown(self) -> None:
        self.stopServer()
        super().tearDown()

    def testSuccess(self):
        client = self.startPlain("admin", "scriptpass")
        self.assertSaslSuccess(client, "admin")
        messages = self.finishRegistration(client, "admin")
        self.assertAccount(client, "admin", "admin")
        self.assertOper(client, "admin", messages, "is an automatic operator")
        self.assertEqual(
            self.scriptRequests(),
            [{"accountName": "admin", "passphrase": "scriptpass", "ip": "127.0.0.1"}],
        )

    def testRejected(self):
        self.assertSaslFail(self.startPlain("admin", "wrongpass"))
        self.assertEqual(len(self.scriptRequests()), 1)

    def testServerDown(self):
        """If the socket is unavailable, only the local database is used."""
        self.controller.registerUser(self, "bob", "localpass")
        self.stopServer()
        self.assertSaslFail(self.startPlain("admin", "scriptpass"))
        client = self.startPlain("bob", "localpass")
        self.assertSaslSuccess(client, "bob")
        self.assertEqual(self.scriptRequests(), [])
