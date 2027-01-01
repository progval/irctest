"""
`Ergo <https://ergo.chat/>`_-specific tests for IP-based abuse protection:
connection limiting and throttling (``server.ip-limits``), ``DLINE``, and
``UBAN`` of IPs and networks.

Ergo never enforces these against loopback, so clients use the PROXY protocol
to connect from other addresses.
"""

import time
from typing import Any, Dict, List, Optional

import pytest

from irctest import cases
from irctest.exceptions import ConnectionClosed
from irctest.irc_utils.message_parser import Message
from irctest.numerics import ERR_NOPRIVILEGES, ERR_UNKNOWNERROR, RPL_YOUREOPER
from irctest.patma import ANYSTR

LOOPBACK = "127.0.0.1"

# how long to wait for asynchronous events, like the expiration of a ban
TIMEOUT = 15


class _IPBanTestCase(cases.BaseServerTestCase):
    # replaces the entire ``server.ip-limits`` config section;
    # if None, the controller's default is used
    IP_LIMITS: Optional[Dict[str, Any]] = None

    @classmethod
    def config(cls) -> cases.TestCaseControllerConfig:  # type: ignore[override]
        return cases.TestCaseControllerConfig(ergo_config=cls.ergo_config)

    @classmethod
    def ergo_config(cls, config: Dict) -> None:
        if cls.IP_LIMITS is not None:
            config["server"]["ip-limits"] = cls.IP_LIMITS

    def _openFrom(self, ip: str, name: str) -> None:
        """Opens a connection from the given IP, without registering."""
        self.addClient(name)
        protocol = "TCP6" if ":" in ip else "TCP4"
        self.sendLine(name, f"PROXY {protocol} {ip} {LOOPBACK} 65533 6667")

    def connectFrom(
        self,
        ip: str,
        name: str,
        nick: Optional[str] = None,
        password: Optional[str] = None,
    ) -> None:
        """Connects and registers a client from the given IP. If there is a
        password, logs into the account with the same name as the nick."""
        nick = nick or name
        self._openFrom(ip, name)
        if password is not None:
            self.requestCapabilities(name, ["sasl"])
            self.authenticateClient(name, nick, password)
        self.sendLine(name, f"NICK {nick}")
        self.sendLine(name, "USER username 0 * :Realname")
        if password is not None:
            self.sendLine(name, "CAP END")
        self.skipToWelcome(name)
        self.getMessages(name)

    def connectEventually(self, ip: str, name: str) -> None:
        """Retries until the server accepts a connection from the given IP."""
        deadline = time.monotonic() + TIMEOUT
        while True:
            try:
                self.connectFrom(ip, name)
                return
            except (ConnectionClosed, OSError):
                self.removeClient(name)
                if time.monotonic() > deadline:
                    raise AssertionError(f"{ip} still cannot connect")
            time.sleep(0.1)

    def connectOper(self, ip: str = LOOPBACK) -> None:
        self.connectFrom(ip, "oper")
        self.sendLine("oper", "OPER operuser operpassword")
        self.assertIn(RPL_YOUREOPER, [m.command for m in self.getMessages("oper")])

    def operCommand(self, line: str) -> List[Message]:
        """Sends a command that should not fail, and waits for it to complete."""
        self.sendLine("oper", line)
        messages = self.getMessages("oper")
        for message in messages:
            self.assertNotIn(
                message.command, [ERR_NOPRIVILEGES, ERR_UNKNOWNERROR, "FAIL"]
            )
        return messages

    def assertCommandFails(self, client: str, line: str, numeric: str) -> None:
        self.sendLine(client, line)
        self.assertIn(numeric, [m.command for m in self.getMessages(client)])

    def _readUntilClosed(self, name: str) -> List[Message]:
        """Returns everything the server sends before it closes the connection."""
        messages: List[Message] = []
        while True:
            try:
                new_messages = self.getMessages(name, synchronize=False)
            except (ConnectionClosed, OSError):
                self.removeClient(name)
                return messages
            self.assertTrue(new_messages, "Connection was not closed")
            messages += new_messages

    def assertRejected(self, ip: str) -> Message:
        """Checks that the server refuses connections from the given IP, and
        returns the ERROR message."""
        # Don't send anything after the PROXY line: if the server closes the
        # connection with unread data, the ERROR may be lost.
        self._openFrom(ip, "rejected")
        messages = self._readUntilClosed("rejected")
        self.assertEqual([m.command for m in messages], ["ERROR"])
        return messages[0]

    def assertConnected(self, name: str) -> None:
        # like assertDisconnected, the first call may only return the final
        # messages of a closed connection
        self.getMessages(name)
        self.getMessages(name)

    def disconnect(self, name: str) -> None:
        self.sendLine(name, "QUIT")
        self.assertDisconnected(name)


@cases.mark_specifications("Ergo")
class ConnectionLimitTestCase(_IPBanTestCase):
    """Tests the limit on concurrent connections, with throttling disabled."""

    IP_LIMITS = {
        "count": True,
        "max-concurrent-connections": 2,
        "throttle": False,
        "window": "10m",
        "max-connections-per-window": 32,
        "cidr-len-ipv4": 24,
        "cidr-len-ipv6": 64,
        "exempted": ["localhost", "10.9.0.0/16"],
        "custom-limits": {
            "partner": {
                "nets": ["10.1.0.0/16", "10.2.0.5"],
                "max-concurrent-connections": 3,
                "max-connections-per-window": 3,
            }
        },
    }

    def testLimit(self):
        self.connectFrom("1.1.1.1", "alice")
        self.connectFrom("1.1.1.1", "bob")
        self.assertRejected("1.1.1.1")
        self.assertConnected("alice")
        self.assertConnected("bob")
        self.connectFrom("2.2.2.2", "carol")

    def testUnregisteredConnectionsCount(self):
        for name in ("conn1", "conn2"):
            self._openFrom("1.1.1.1", name)
            # wait for the server to process the PROXY line
            self.sendLine(name, "CAP LS 302")
            self.getRegistrationMessage(name)
        self.assertRejected("1.1.1.1")

    def testDisconnectFreesSlot(self):
        self.connectFrom("1.1.1.1", "alice")
        self.connectFrom("1.1.1.1", "bob")
        self.assertRejected("1.1.1.1")
        self.disconnect("alice")
        # Ergo updates the limiter shortly after closing the connection
        self.connectEventually("1.1.1.1", "carol")
        # only one slot was freed
        self.assertRejected("1.1.1.1")

    @pytest.mark.parametrize(
        "ip,neighbor,outsider",
        [
            pytest.param("1.2.3.4", "1.2.3.200", "1.2.4.4", id="ipv4"),
            pytest.param(
                "2001:db8::1", "2001:db8::ffff:0:0:1", "2001:db8:0:1::1", id="ipv6"
            ),
        ],
    )
    def testNetworkSharesLimit(self, ip, neighbor, outsider):
        """The limit applies to networks of the size set by ``cidr-len-ipv4``
        and ``cidr-len-ipv6``."""
        self.connectFrom(ip, "alice")
        self.connectFrom(neighbor, "bob")
        self.assertRejected(ip)
        self.assertRejected(neighbor)
        self.connectFrom(outsider, "carol")

    @pytest.mark.parametrize("ip", [LOOPBACK, "10.9.1.1"])
    def testExempted(self, ip):
        for i in range(4):
            self.connectFrom(ip, f"client{i}")

    def testCustomLimit(self):
        """All the networks in a ``custom-limits`` block share a single limit."""
        self.connectFrom("10.1.1.1", "alice")
        self.connectFrom("10.1.2.2", "bob")
        self.connectFrom("10.2.0.5", "carol")
        self.assertRejected("10.1.3.3")
        self.assertRejected("10.2.0.5")
        # not in the block
        self.connectFrom("10.2.0.6", "dave")

    def testRehash(self):
        """Lowering the limit does not disconnect existing clients."""
        self.connectFrom("1.1.1.1", "alice")
        self.connectFrom("2.2.2.2", "bob")
        self.connectFrom("2.2.2.2", "carol")

        config = self.controller.getConfig()
        config["server"]["ip-limits"]["max-concurrent-connections"] = 1
        self.controller.rehash(self, config)

        for name in ("alice", "bob", "carol"):
            self.assertConnected(name)
        self.assertRejected("1.1.1.1")
        self.assertRejected("2.2.2.2")
        self.connectFrom("3.3.3.3", "dave")


@cases.mark_specifications("Ergo")
class ConnectionThrottleTestCase(_IPBanTestCase):
    """Tests the limit on the rate of new connections, with no limit on
    concurrent connections."""

    IP_LIMITS = {
        "count": False,
        "max-concurrent-connections": 16,
        "throttle": True,
        "window": "10m",
        "max-connections-per-window": 2,
        "cidr-len-ipv4": 32,
        "cidr-len-ipv6": 64,
        "exempted": ["localhost", "10.9.0.0/16"],
        "custom-limits": {
            "partner": {
                "nets": ["10.1.0.0/16", "10.2.0.5"],
                "max-concurrent-connections": 3,
                "max-connections-per-window": 3,
            }
        },
    }

    def testThrottle(self):
        for name in ("alice", "bob"):
            self.connectFrom("1.1.1.1", name)
            self.disconnect(name)
        # connections count even after they are closed
        self.assertRejected("1.1.1.1")
        self.connectFrom("2.2.2.2", "carol")

    @pytest.mark.parametrize("ip", [LOOPBACK, "10.9.1.1"])
    def testExempted(self, ip):
        for i in range(4):
            self.connectFrom(ip, f"client{i}")

    def testCustomLimit(self):
        self.connectFrom("10.1.1.1", "alice")
        self.connectFrom("10.1.2.2", "bob")
        self.connectFrom("10.2.0.5", "carol")
        self.assertRejected("10.1.3.3")


@cases.mark_specifications("Ergo")
class ConnectionThrottleWindowTestCase(_IPBanTestCase):
    IP_LIMITS = {
        "count": False,
        "max-concurrent-connections": 16,
        "throttle": True,
        "window": "3s",
        "max-connections-per-window": 2,
        "cidr-len-ipv4": 32,
        "cidr-len-ipv6": 64,
        "exempted": ["localhost"],
    }

    def testWindowExpires(self):
        self.connectFrom("1.1.1.1", "alice")
        self.connectFrom("1.1.1.1", "bob")
        self.assertRejected("1.1.1.1")
        self.connectEventually("1.1.1.1", "carol")


@cases.mark_specifications("Ergo")
class DlineTestCase(_IPBanTestCase):
    def testDline(self):
        """``DLINE`` rejects new connections, but keeps existing ones."""
        self.connectOper()
        self.connectFrom("1.1.1.1", "alice")
        self.operCommand("DLINE 1.1.1.1 visible explanation | secret explanation")

        error = self.assertRejected("1.1.1.1")
        self.assertIn("visible explanation", error.params[0])
        self.assertNotIn("secret", error.params[0])
        self.assertConnected("alice")
        self.connectFrom("1.1.1.2", "bob")

    @pytest.mark.parametrize(
        "network,insiders,outsider",
        [
            pytest.param("1.2.3.0/24", ["1.2.3.4", "1.2.3.200"], "1.2.4.4", id="ipv4"),
            pytest.param(
                "2001:db8::/64",
                ["2001:db8::1", "2001:db8::ffff:0:0:1"],
                "2001:db8:0:1::1",
                id="ipv6",
            ),
        ],
    )
    def testNetwork(self, network, insiders, outsider):
        self.connectOper()
        self.operCommand(f"DLINE {network} reason")
        for ip in insiders:
            self.assertRejected(ip)
        self.connectFrom(outsider, "alice")

        self.operCommand(f"UNDLINE {network}")
        for i, ip in enumerate(insiders):
            self.connectFrom(ip, f"insider{i}")

    def testAndkill(self):
        """``DLINE ANDKILL`` also disconnects existing clients."""
        self.connectOper()
        self.connectFrom("1.2.3.4", "alice")
        self.connectFrom("1.2.3.5", "bob")
        self.connectFrom("1.2.4.4", "carol")
        self.operCommand("DLINE ANDKILL 1.2.3.0/24 reason")
        self.assertDisconnected("alice")
        self.assertDisconnected("bob")
        self.assertConnected("carol")
        self.assertRejected("1.2.3.4")

    def testTemporary(self):
        self.connectOper()
        self.operCommand("DLINE 3s 1.1.1.1 reason")
        self.assertRejected("1.1.1.1")
        self.connectEventually("1.1.1.1", "alice")

    def testUndline(self):
        self.connectOper()
        self.operCommand("DLINE 1.1.1.1 reason")
        self.operCommand("DLINE 2.2.2.2 reason")
        self.operCommand("UNDLINE 1.1.1.1")
        self.connectFrom("1.1.1.1", "alice")
        self.assertRejected("2.2.2.2")

    def testUndlineNonexistent(self):
        self.connectOper()
        self.assertCommandFails("oper", "UNDLINE 1.1.1.1", ERR_UNKNOWNERROR)

    @pytest.mark.parametrize("command", ["DLINE", "UNDLINE"])
    def testInvalidAddress(self, command):
        self.connectOper()
        self.assertCommandFails("oper", f"{command} 1.1.1.256", ERR_UNKNOWNERROR)

    def testMyself(self):
        """Operators need ``MYSELF`` to ban their own IP, and are not
        disconnected by it."""
        self.connectOper("1.1.1.1")
        self.assertCommandFails(
            "oper", "DLINE ANDKILL 1.1.1.0/24 reason", ERR_UNKNOWNERROR
        )
        self.connectFrom("1.1.1.1", "alice")

        self.operCommand("DLINE ANDKILL MYSELF 1.1.1.0/24 reason")
        self.assertConnected("oper")
        self.assertDisconnected("alice")
        self.assertRejected("1.1.1.1")

    def testLoopback(self):
        """Bans are not enforced against loopback, as a failsafe."""
        self.connectOper()
        self.operCommand("DLINE MYSELF 127.0.0.0/8 reason")
        self.connectFrom(LOOPBACK, "alice")

    def testPersistence(self):
        """Adding and removing bans persists across restarts."""
        self.connectOper()
        self.operCommand("DLINE 1.1.1.1 reason")
        self.operCommand("DLINE 1h 2.2.2.2 reason")
        self.operCommand("DLINE 3.3.3.3 reason")
        self.operCommand("UNDLINE 3.3.3.3")

        self.controller.restart()

        self.assertRejected("1.1.1.1")
        self.assertRejected("2.2.2.2")
        self.connectFrom("3.3.3.3", "alice")


@cases.mark_specifications("Ergo")
@cases.mark_services
class DlineMulticlientTestCase(_IPBanTestCase):
    run_services = True

    def testAndkillOnlyMatchingSession(self):
        """If a client has several sessions, ``DLINE ANDKILL`` only disconnects
        the ones that are connected from the banned IP."""
        self.controller.registerUser(self, "alice", "alicepass")
        self.connectOper()
        self.connectFrom("1.1.1.1", "alice1", nick="alice", password="alicepass")
        self.connectFrom("2.2.2.2", "alice2", nick="alice", password="alicepass")
        self.operCommand("DLINE ANDKILL 1.1.1.1 reason")
        self.assertDisconnected("alice1")
        self.assertConnected("alice2")


@cases.mark_specifications("Ergo")
class IPBanPrivilegesTestCase(_IPBanTestCase):
    @classmethod
    def ergo_config(cls, config: Dict) -> None:
        super().ergo_config(config)
        config["oper-classes"]["server-admin"]["capabilities"].remove("ban")

    @pytest.mark.parametrize("command", ["DLINE 1.1.1.1", "UBAN ADD 1.1.1.1"])
    def testUnprivileged(self, command):
        """The ``ban`` capability is required; being an operator is not enough."""
        self.connectOper()
        self.connectFrom("2.2.2.2", "alice")
        for name in ("oper", "alice"):
            self.assertCommandFails(name, command, ERR_NOPRIVILEGES)
        self.connectFrom("1.1.1.1", "bob")


@cases.mark_specifications("Ergo")
class IPBanThrottleTestCase(_IPBanTestCase):
    """Tests interactions between bans and throttling."""

    IP_LIMITS = {
        "count": False,
        "max-concurrent-connections": 16,
        "throttle": True,
        "window": "10m",
        "max-connections-per-window": 1,
        "cidr-len-ipv4": 32,
        "cidr-len-ipv6": 64,
        "exempted": ["localhost"],
    }

    def testDlinedAttemptsNotThrottled(self):
        """Attempts rejected by a ban do not count towards the throttle."""
        self.connectOper()
        self.operCommand("DLINE 1.1.1.1 reason")
        for _ in range(3):
            self.assertRejected("1.1.1.1")
        self.operCommand("UNDLINE 1.1.1.1")
        self.connectFrom("1.1.1.1", "alice")
        self.assertRejected("1.1.1.1")

    def testUbanDelResetsThrottle(self):
        """``UBAN DEL`` resets the throttle, even if there is no ban."""
        self.connectOper()
        for ip, name in [("1.1.1.1", "alice"), ("2.2.2.2", "bob")]:
            self.connectFrom(ip, name)
            self.assertRejected(ip)
        self.operCommand("UBAN DEL 1.1.1.1")
        self.connectFrom("1.1.1.1", "carol")
        self.assertRejected("2.2.2.2")


@cases.mark_specifications("Ergo")
class UbanIPTestCase(_IPBanTestCase):
    @pytest.mark.parametrize("target", ["1.2.3.4", "1.2.3.0/24"])
    def testAddDel(self, target):
        """Unlike ``DLINE``, ``UBAN ADD`` always disconnects existing clients."""
        self.connectOper()
        self.connectFrom("1.2.3.4", "alice")
        self.connectFrom("1.2.4.4", "bob")
        self.operCommand(f"UBAN ADD {target} reason")
        self.assertDisconnected("alice")
        self.assertConnected("bob")
        self.assertRejected("1.2.3.4")

        self.operCommand(f"UBAN DEL {target}")
        self.connectFrom("1.2.3.4", "carol")

    def testDuration(self):
        self.connectOper()
        self.operCommand("UBAN ADD 1.1.1.1 DURATION 3s reason")
        self.assertRejected("1.1.1.1")
        self.connectEventually("1.1.1.1", "alice")


@cases.mark_specifications("Ergo")
@cases.mark_services
class UbanRequireSaslTestCase(_IPBanTestCase):
    run_services = True

    def testRequireSasl(self):
        """``REQUIRE-SASL`` bans only affect clients that are not logged in."""
        self.controller.registerUser(self, "alice", "alicepass")
        self.controller.registerUser(self, "bob", "bobpass")
        self.connectOper()
        self.connectFrom("1.1.1.1", "alice", password="alicepass")
        self.connectFrom("1.1.1.1", "anon")

        self.operCommand("UBAN ADD 1.1.1.1 REQUIRE-SASL reason")
        self.assertConnected("alice")
        self.assertDisconnected("anon")

        self.connectFrom("1.1.1.1", "bob", password="bobpass")

        self._openFrom("1.1.1.1", "anon")
        self.sendLine("anon", "NICK anon")
        self.sendLine("anon", "USER username 0 * :Realname")
        fails = [m for m in self._readUntilClosed("anon") if m.command == "FAIL"]
        self.assertEqual(len(fails), 1)
        self.assertMessageMatch(fails[0], params=["*", "ACCOUNT_REQUIRED", ANYSTR])


class _ProxyListenerTestCase(_IPBanTestCase):
    """With ``proxy: true``, the listener reads the PROXY header, so Ergo checks
    the IP as soon as it accepts the connection instead of when it handles the
    PROXY command."""

    @classmethod
    def ergo_config(cls, config: Dict) -> None:
        super().ergo_config(config)
        listeners = config["server"]["listeners"]
        for address, listener in listeners.items():
            listeners[address] = {**(listener or {}), "proxy": True}


@cases.mark_specifications("Ergo")
class ProxyListenerLimitTestCase(_ProxyListenerTestCase):
    IP_LIMITS = {
        "count": True,
        "max-concurrent-connections": 1,
        "throttle": False,
        "window": "10m",
        "max-connections-per-window": 32,
        "cidr-len-ipv4": 32,
        "cidr-len-ipv6": 64,
        "exempted": ["localhost"],
    }

    def testLimit(self):
        self.connectFrom("1.1.1.1", "alice")
        self.assertRejected("1.1.1.1")
        self.connectFrom("2.2.2.2", "bob")
        self.disconnect("alice")
        self.connectEventually("1.1.1.1", "carol")


@cases.mark_specifications("Ergo")
class ProxyListenerThrottleTestCase(_ProxyListenerTestCase):
    IP_LIMITS = {
        "count": False,
        "max-concurrent-connections": 16,
        "throttle": True,
        "window": "10m",
        "max-connections-per-window": 1,
        "cidr-len-ipv4": 32,
        "cidr-len-ipv6": 64,
        "exempted": ["localhost"],
    }

    def testThrottle(self):
        self.connectFrom("1.1.1.1", "alice")
        self.disconnect("alice")
        self.assertRejected("1.1.1.1")
        self.connectFrom("2.2.2.2", "bob")


@cases.mark_specifications("Ergo")
class ProxyListenerDlineTestCase(_ProxyListenerTestCase):
    def testDline(self):
        self.connectOper()
        self.operCommand("DLINE 1.1.1.1 reason")
        self.assertRejected("1.1.1.1")
        self.connectFrom("2.2.2.2", "alice")
        self.operCommand("UNDLINE 1.1.1.1")
        self.connectFrom("1.1.1.1", "bob")
