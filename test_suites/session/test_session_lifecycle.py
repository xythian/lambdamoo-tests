"""Session backend: sessions surviving server replacement (SES-001 through SES-022).

These run only against servers built with --enable-net=session. Clients
connect over TCP to the reference edge in lib/session.py, which carries each
one to the server as a session, and the tests replace the server underneath
them: a graceful shutdown, a SIGKILL after a checkpoint, and a panic.

A logged-in player resumes only when the new server loads exactly the
database the old one wrote as it detached them: the shutdown dump or the
PANIC dump. Any other database, a checkpoint included, may disagree with the
sessions about who is connected, so their clients are closed instead.
"""

import hashlib
import re
import signal
import socket
import threading
import time
from pathlib import Path

import pytest

from lib.moo_server import MooClient
from lib.moocode import define_verb, moo_string
from lib.session import MODE_CRASH, MODE_GRACEFUL, MODE_INITIAL, NO_PLAYER, SessionEdge

RECOVERED = "*** Session recovered from a server crash ***"


class SessionWorld:
    """A session server, the edge in front of it, and helpers to replace the server."""

    def __init__(self, candidate_server, database: Path, socket_path: Path, hold: float = 15.0):
        self.manager = candidate_server
        self.socket_path = socket_path
        self.instance = candidate_server.start(database=database, session_socket=socket_path)
        self.edge = SessionEdge(str(socket_path), hold=hold).start()
        self.clients = []

    def connect(self, login: bool = True) -> MooClient:
        client = MooClient(host='127.0.0.1', port=self.edge.port, timeout=5.0)
        client.connect()
        if login:
            client.authenticate('Wizard')
        self.clients.append(client)
        return client

    def session_for(self, client: MooClient):
        port = client._socket.getsockname()[1]
        for session in self.edge.sessions.values():
            if dict(session.connection).get('remote-port') == port:
                return session
        raise AssertionError(f"edge has no session for client port {port}")

    def wait_for_log(self, text: str, instance=None, timeout: float = 10.0) -> str:
        instance = instance or self.instance
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            log = instance.get_log_contents()
            if text in log:
                return log
            time.sleep(0.05)
        raise AssertionError(f"server log never showed {text!r}:\n{instance.get_log_contents()[-2000:]}")

    def checkpoint(self) -> None:
        self.instance.process.send_signal(signal.SIGUSR2)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if re.search(r"CHECKPOINTING on \S+ finished", self.instance.get_log_contents()):
                break
            time.sleep(0.05)
        assert self.instance.output_db.exists(), self.instance.get_log_contents()[-2000:]

    def restart_from(self, database: Path):
        self.instance = self.manager.start(database=database, session_socket=self.socket_path)
        return self.instance

    def graceful_restart(self):
        output = self.manager.stop(self.instance)
        return self.restart_from(output)

    def crash_restart(self):
        self.checkpoint()
        self.instance.process.kill()
        self.instance.process.wait()
        return self.restart_from(self.instance.output_db)

    def panic_restart(self):
        self.instance.process.send_signal(signal.SIGQUIT)
        self.instance.process.wait(timeout=10)
        panic_db = Path(f"{self.instance.output_db}.PANIC")
        assert panic_db.exists(), self.instance.get_log_contents()[-2000:]
        return self.restart_from(panic_db)

    def close(self) -> None:
        for client in self.clients:
            client.close()
        self.edge.close()
        if self.instance.is_running():
            self.manager.stop(self.instance)


def read_until(client: MooClient, text: str, timeout: float = 5.0) -> str:
    """Read client output until it contains text."""
    received = ''
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and text not in received:
        received += client.receive(timeout=0.1)
    assert text in received, f"never received {text!r}; got {received!r}"
    return received


def wait_for_eof(client: MooClient, timeout: float = 5.0) -> bool:
    """Report whether the edge closed the client's connection."""
    sock = client._socket
    sock.settimeout(timeout)
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            if sock.recv(4096) == b'':
                return True
    except socket.timeout:
        return False
    except ConnectionResetError:
        return True
    return False


@pytest.fixture
def world(requires_session, candidate_server, minimal_db, tmp_path):
    world = SessionWorld(candidate_server, minimal_db, tmp_path / "moo.sock")
    yield world
    world.close()


@pytest.fixture
def short_hold_world(requires_session, candidate_server, minimal_db, tmp_path):
    world = SessionWorld(candidate_server, minimal_db, tmp_path / "moo.sock", hold=1.0)
    yield world
    world.close()


class TestNewSessions:
    """New sessions behave like ordinary connections."""

    def test_ses_001_connection_described_by_edge(self, world):
        """SES-001: connection_name() reads as it would on the TCP backend, and
        connection_info() lists what the edge reported about the client."""
        client = world.connect()
        port = client._socket.getsockname()[1]
        assert client.eval_expect_success('connection_name(player)') == \
            f'"port {world.edge.port} from 127.0.0.1, port {port}"'
        assert client.eval_expect_success('connection_info(player)') == \
            (f'{{{{"direction", "inbound"}}, {{"transport", "tcp"}}, '
             f'{{"local-port", {world.edge.port}}}, {{"remote-address", "127.0.0.1"}}, '
             f'{{"remote-port", {port}}}}}')

    def test_ses_002_login_binds_session(self, world):
        """SES-002: logging in sends BIND naming the player and listener."""
        client = world.connect()
        player = client.eval_expect_success('player')
        session = world.session_for(client)
        assert f"#{session.player}" == player
        assert session.listener == 0
        assert session.attachments == [MODE_INITIAL]

    def test_ses_003_client_disconnect_reaches_server(self, world):
        """SES-003: a client going away disconnects its player in the server."""
        client = world.connect()
        client.close()
        world.wait_for_log("CLIENT DISCONNECTED: Wizard")

    def test_ses_004_boot_closes_client(self, world):
        """SES-004: boot_player() closes the client and the session is not resumed."""
        client = world.connect()
        session = world.session_for(client)
        client.send(';boot_player(player)')
        assert wait_for_eof(client)
        assert session.closed_by_server
        assert session.attachments == [MODE_INITIAL]


class TestServerReplacement:
    """A logged-in player stays connected while the server is replaced."""

    def test_ses_005_graceful_restart_resumes(self, world):
        """SES-005: after a graceful shutdown and restart, the same player resumes."""
        client = world.connect()
        player = client.eval_expect_success('player')
        session = world.session_for(client)

        new = world.graceful_restart()
        world.wait_for_log(f"SESSION REATTACHED: {player}", instance=new)

        assert client.eval_expect_success('player') == player
        assert session.attachments == [MODE_INITIAL, MODE_GRACEFUL]

    def test_ses_006_crash_does_not_resume_from_checkpoint(self, world):
        """SES-006: after SIGKILL no dump names the sessions, so a restart from
        the checkpoint doesn't resume the player and the edge closes the client."""
        client = world.connect()
        player = client.eval_expect_success('player')

        new = world.crash_restart()

        assert wait_for_eof(client, timeout=10.0)
        assert f"SESSION RECOVERED: {player}" not in new.get_log_contents()
        assert new.is_running()

    def test_ses_007_panic_resumes_with_state_up_to_panic(self, world):
        """SES-007: after a panic, a restart from the PANIC database resumes the
        player in crash mode, with changes made after the last checkpoint."""
        client = world.connect()
        player = client.eval_expect_success('player')
        client.eval_expect_success('add_property(#0, "ses_007", 42, {player, "rw"})')
        session = world.session_for(client)

        new = world.panic_restart()
        world.wait_for_log(f"SESSION RECOVERED: {player}", instance=new)
        read_until(client, RECOVERED)

        assert client.eval_expect_success('#0.ses_007') == '42'
        assert session.attachments == [MODE_INITIAL, MODE_CRASH]

    def test_ses_008_graceful_restart_from_other_database_is_refused(self, world,
                                                                     minimal_db):
        """SES-008: after a graceful shutdown, a restart from any database but
        the shutdown dump doesn't resume the player."""
        client = world.connect()
        player = client.eval_expect_success('player')

        world.manager.stop(world.instance)
        new = world.restart_from(minimal_db)

        assert wait_for_eof(client, timeout=10.0)
        assert f"SESSION REATTACHED: {player}" not in new.get_log_contents()

    def test_ses_009_unbound_session_reattaches_as_new_connection(self, world):
        """SES-009: a client that had not logged in gets a fresh login prompt."""
        client = world.connect(login=False)
        session = world.session_for(client)

        new = world.graceful_restart()
        deadline = time.monotonic() + 10
        while len(session.attachments) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert session.attachments == [MODE_INITIAL, MODE_GRACEFUL]

        client.authenticate('Wizard')
        assert client.eval_expect_success('player').startswith('#')
        assert session.player != NO_PLAYER
        assert new.is_running()

    def test_ses_010_hold_expires_without_a_server(self, short_hold_world):
        """SES-010: if no server returns within the edge's hold, the client is closed."""
        client = short_hold_world.connect()
        short_hold_world.manager.stop(short_hold_world.instance)
        assert wait_for_eof(client, timeout=5.0)

    def test_ses_011_panic_restart_from_checkpoint_is_refused(self, world):
        """SES-011: after a panic, a restart from the last checkpoint instead of
        the PANIC dump doesn't resume the player."""
        client = world.connect()
        player = client.eval_expect_success('player')
        world.checkpoint()
        # A checkpoint identical to the PANIC dump would be the same database.
        client.eval_expect_success('add_property(#0, "ses_011", 1, {player, "rw"})')

        world.instance.process.send_signal(signal.SIGQUIT)
        world.instance.process.wait(timeout=10)
        new = world.restart_from(world.instance.output_db)

        assert wait_for_eof(client, timeout=10.0)
        assert f"SESSION RECOVERED: {player}" not in new.get_log_contents()

    def test_ses_012_dump_is_used_once(self, world):
        """SES-012: once resumed, a session no longer matches the dump it
        resumed from, so a crash and restart from that same dump closes it."""
        client = world.connect()
        player = client.eval_expect_success('player')

        dump = world.manager.stop(world.instance)
        second = world.restart_from(dump)
        world.wait_for_log(f"SESSION REATTACHED: {player}", instance=second)
        assert client.eval_expect_success('player') == player

        second.process.kill()
        second.process.wait()
        third = world.restart_from(dump)

        assert wait_for_eof(client, timeout=10.0)
        assert f"SESSION REATTACHED: {player}" not in third.get_log_contents()
        assert f"SESSION RECOVERED: {player}" not in third.get_log_contents()

    RECORD_DISCONNECTS = (
        'o = create(#-1); add_property(#0, "server_options", o, {player, "r"}); '
        'add_property(o, "session_resume_timeout", 1, {player, "r"}); '
        'add_property(#0, "gone", {}, {player, "rw"}); '
        'add_verb(#0, {player, "rxd", "user_disconnected"}, {"this", "none", "this"}); '
        'set_verb_code(#0, "user_disconnected", {"#0.gone = {@#0.gone, args[1]};"}); '
        'return 1;')

    def record_disconnects(self, client: MooClient) -> None:
        """Make #0 record user_disconnected calls in #0.gone, and give
        recorded connections one second to be resumed."""
        program = self.RECORD_DISCONNECTS.replace('\\', '\\\\').replace('"', '\\"')
        assert client.eval_expect_success(f'eval("{program}")') == '{1, 1}'

    def test_ses_013_unresumed_connection_disconnects(self, world):
        """SES-013: a connection the loaded database recorded, which no edge
        resumes within session_resume_timeout, gets user_disconnected."""
        client = world.connect()
        player = client.eval_expect_success('player')
        self.record_disconnects(client)

        new = world.crash_restart()
        assert wait_for_eof(client, timeout=10.0)
        world.wait_for_log(f"SESSION NOT RESUMED: {player}", instance=new)

        fresh = world.connect()
        assert fresh.eval_expect_success('#0.gone') == f'{{{player}}}'

    def test_ses_014_resumed_connection_is_not_disconnected(self, world):
        """SES-014: a connection that is resumed never gets user_disconnected,
        even after session_resume_timeout passes."""
        client = world.connect()
        player = client.eval_expect_success('player')
        self.record_disconnects(client)

        new = world.graceful_restart()
        world.wait_for_log(f"SESSION REATTACHED: {player}", instance=new)
        time.sleep(2.0)
        assert client.eval_expect_success('#0.gone') == '{}'
        assert "SESSION NOT RESUMED" not in new.get_log_contents()


def run(client: MooClient, code: str) -> str:
    """Run MOO statements with eval(), returning eval()'s result list."""
    result = client.eval_expect_success(f'eval({moo_string(code)})')
    assert result.startswith('{1'), f"{code!r} failed: {result}"
    return result


class TestResumedState:
    """A resumed connection goes on exactly where the old server left it."""

    def test_ses_015_held_and_unread_input_survives_graceful_restart(self, world):
        """SES-015: input the database held with hold-input, and input beyond
        MAX_QUEUED_INPUT that the server never read from the edge, all runs on
        the new server after a graceful restart, once input is released."""
        client = world.connect()
        player = client.eval_expect_success('player')
        client.eval_expect_success('add_property(#0, "ses_015", 0, {player, "rw"})')
        client.eval_expect_success('add_property(#0, "ses_015_held", -1, {player, "rw"})')
        define_verb(client, 'player', 'bump', ['#0.ses_015 = #0.ses_015 + 1;'],
                    args=('any', 'any', 'any'))
        # Released by a forked task, which outlives the restart.
        run(client, 'set_connection_option(player, "hold-input", 1); '
            'fork (6) #0.ses_015_held = connection_option(player, "hold-input"); '
            'set_connection_option(player, "hold-input", 0); endfork')

        count = 4000
        line = 'bump ' + 'x' * 120 + '\r\n'
        sender = threading.Thread(target=client._socket.sendall,
                                  args=((line * count).encode(),), daemon=True)
        sender.start()
        time.sleep(1.0)
        session = world.session_for(client)
        assert session.input_acked < session.input_position, \
            "the server read everything; the test needs input it hasn't read"

        new = world.graceful_restart()
        world.wait_for_log(f"SESSION REATTACHED: {player}", instance=new)
        sender.join(timeout=20)
        client.send(';{"ses_015", #0.ses_015_held, #0.ses_015}')
        read_until(client, f'{{"ses_015", 1, {count}}}', timeout=30)
        assert session.attachments == [MODE_INITIAL, MODE_GRACEFUL]

    def test_ses_016_pending_read_survives_graceful_restart(self, world):
        """SES-016: a task waiting in read() when the server is replaced gets
        the next line after the resume, rather than it being run as a command."""
        client = world.connect()
        player = client.eval_expect_success('player')
        client.eval_expect_success('add_property(#0, "ses_016", 0, {player, "rw"})')
        run(client, 'fork (0) #0.ses_016 = read(player); endfork')
        time.sleep(0.5)

        new = world.graceful_restart()
        world.wait_for_log(f"SESSION REATTACHED: {player}", instance=new)
        client.send('this line is for read()')
        time.sleep(0.5)
        assert client.eval_expect_success('#0.ses_016') == '"this line is for read()"'

    def test_ses_017_connection_options_survive_graceful_restart(self, world):
        """SES-017: connection options and the output delimiters set with
        PREFIX and SUFFIX are the same after a graceful restart."""
        client = world.connect()
        player = client.eval_expect_success('player')
        client.eval_expect_success('set_connection_option(player, "flush-command", "FLUSHME")')
        client.eval_expect_success('set_connection_option(player, "disable-oob", 1)')
        client.eval_expect_success('set_connection_option(player, "intrinsic-commands", {"PREFIX", "SUFFIX"})')
        options = client.eval_expect_success('connection_options(player)')
        client.send('PREFIX -start-')
        client.send('SUFFIX -end-')

        new = world.graceful_restart()
        world.wait_for_log(f"SESSION REATTACHED: {player}", instance=new)
        client.send(';connection_options(player)')
        received = read_until(client, '-end-')
        assert f'-start-\r\n=> {options}\r\n-end-' in received.replace('#-1:  ', '')

    def test_ses_018_partial_line_survives_graceful_restart(self, world):
        """SES-018: a line the client began before the restart and finished
        after it arrives whole."""
        client = world.connect()
        player = client.eval_expect_success('player')
        client.eval_expect_success('add_property(#0, "ses_018", 0, {player, "rw"})')
        client._socket.sendall(b';#0.ses_018 = "begun ')
        time.sleep(0.5)

        new = world.graceful_restart()
        world.wait_for_log(f"SESSION REATTACHED: {player}", instance=new)
        client.send('and finished"')
        time.sleep(0.5)
        assert client.eval_expect_success('#0.ses_018') == '"begun and finished"'

    def test_ses_019_login_during_resume_window(self, world):
        """SES-019: a player the database recorded as connected who logs in
        afresh before the resume timeout gets user_disconnected for the old
        session at once, and never again while connected."""
        client = world.connect()
        player = client.eval_expect_success('player')
        TestServerReplacement().record_disconnects(client)
        client.eval_expect_success('#0.server_options.session_resume_timeout = 3')

        new = world.crash_restart()
        assert wait_for_eof(client, timeout=10.0)
        fresh = world.connect()
        world.wait_for_log(f"SESSION NOT RESUMED: {player} logged in again", instance=new)
        assert fresh.eval_expect_success('#0.gone') == f'{{{player}}}'
        time.sleep(4.0)
        assert fresh.eval_expect_success('#0.gone') == f'{{{player}}}'
        assert player in fresh.eval_expect_success('connected_players()')

        second = world.graceful_restart()
        world.wait_for_log(f"SESSION REATTACHED: {player}", instance=second)
        assert fresh.eval_expect_success('#0.gone') == f'{{{player}}}'

    def test_ses_020_boot_with_output_backed_up_closes_client(self, world):
        """SES-020: booting a player whose client isn't reading its output
        still ends the session: the server writes out the CLOSE after the
        output, so the edge doesn't take the carrier's end for a crash."""
        client = world.connect()
        client._socket.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
        session = world.session_for(client)
        run(client, 'fork (0) s = "x"; for i in [1..13] s = s + s; endfor '
                    'for i in [1..100] notify(player, s); endfor boot_player(player); endfork')
        time.sleep(1.0)

        assert wait_for_eof(client, timeout=15.0)
        assert session.closed_by_server

    def test_ses_021_partial_character_survives_graceful_restart(self, world, requires_unicode):
        """SES-021: a multibyte character split across a graceful restart, its
        first bytes read by the old server and the rest by the new one, arrives
        as one character."""
        client = world.connect()
        player = client.eval_expect_success('player')
        client.eval_expect_success('add_property(#0, "ses_021", 0, {player, "rw"})')
        client._socket.sendall(';#0.ses_021 = "caf\xc3'.encode('latin-1'))
        time.sleep(0.5)

        new = world.graceful_restart()
        world.wait_for_log(f"SESSION REATTACHED: {player}", instance=new)
        client._socket.sendall(b'\xa9"\r\n')
        time.sleep(0.5)
        assert client.eval_expect_success('#0.ses_021') == '"caf\u00e9"'

    def test_ses_022_saved_bytes_that_start_no_character_are_dropped(self, world,
                                                                     requires_unicode):
        """SES-022: a dump whose saved partial character can't be the start of
        one (here two continuation bytes, as a build that reads characters
        differently might leave) resumes with those bytes dropped, and the
        input after them reads as usual."""
        client = world.connect()
        player = client.eval_expect_success('player')
        client.eval_expect_success('add_property(#0, "ses_022", 0, {player, "rw"})')
        client._socket.sendall(b';#0.ses_022 = "begun \xe2\x82')
        time.sleep(0.5)

        session = world.session_for(client)
        dump = world.manager.stop(world.instance)
        data = dump.read_bytes()
        at = data.index(b'partial-input')
        saved = b'0\n226\n0\n130\n'
        assert data.index(saved, at) < at + 200, "the dump doesn't record the bytes"
        data = data[:at] + data[at:].replace(saved, b'0\n128\n0\n128\n', 1)
        dump.write_bytes(data)
        # The edge resumes only from the dump the server named; this is that
        # dump, changed.
        session.database = hashlib.md5(data).digest()

        new = world.restart_from(dump)
        world.wait_for_log(f"SESSION REATTACHED: {player}", instance=new)
        client.send('and finished"')
        time.sleep(0.5)
        assert client.eval_expect_success('#0.ses_022') == '"begun and finished"'
