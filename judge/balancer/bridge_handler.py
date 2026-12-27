import errno
import json
import socket
import ssl
import struct
import threading
import time
import zlib
from typing import Optional

import structlog

from judge.balancer import sysinfo


log = structlog.get_logger(__name__)


class JudgeAuthenticationFailed(Exception):
    pass


class BridgeHandler:
    SIZE_PACK = struct.Struct('!I')

    ssl_context: Optional[ssl.SSLContext]

    def __init__(
        self,
        host: str,
        port: int,
        id: str,
        key: str,
        balancer,
        bridge_id: int,
        secure: bool = False,
        no_cert_check: bool = False,
        cert_store: Optional[str] = None,
        glob_ids: Optional[str] = None,
        judge_version: int = 1,
        **kwargs,
    ):
        self.host = host
        self.port = port
        self.balancer = balancer
        self.name = id
        self.key = key
        self.bridge_id = bridge_id
        self._closed = False

        log.info('preparing to connect to bridge', bridge_id=bridge_id, host=host, port=port, judge_name=id)
        if secure:
            self.ssl_context = ssl.SSLContext(ssl.PROTOCOL_SSLv23)
            self.ssl_context.options |= ssl.OP_NO_SSLv2
            self.ssl_context.options |= ssl.OP_NO_SSLv3

            if not no_cert_check:
                self.ssl_context.verify_mode = ssl.CERT_REQUIRED
                self.ssl_context.check_hostname = True

            if cert_store is None:
                self.ssl_context.load_default_certs()
            else:
                self.ssl_context.load_verify_locations(cafile=cert_store)
            log.info('bridge tls enabled', bridge_id=bridge_id)
        else:
            self.ssl_context = None
            log.info('bridge tls not enabled', bridge_id=bridge_id)

        self.secure = secure
        self.no_cert_check = no_cert_check
        self.cert_store = cert_store

        self.glob_ids = glob_ids
        self.judge_version = judge_version

        self._lock = threading.RLock()
        self.shutdown_requested = False

        # Exponential backoff: starting at 4 seconds, max 60 seconds.
        # If it fails to connect for something like 7 hours, it could RecursionError.
        self.fallback = 4

        self.conn = None
        self._do_reconnect()

    def _connect(self):
        problems = []  # should be handled by bridged's monitor
        storages = [{'id': glob_id} for glob_id in self.glob_ids] if self.glob_ids else []
        versions = self.balancer.get_runtime_versions()

        log.info('opening bridge connection', bridge_id=self.bridge_id, host=self.host, port=self.port)

        while True:
            try:
                self.conn = socket.create_connection((self.host, self.port), timeout=5)
            except OSError as e:
                if e.errno != errno.EINTR:
                    raise
                log.debug('bridge connect interrupted, retrying', bridge_id=self.bridge_id)
            else:
                break

        self.conn.settimeout(300)
        self.conn.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)

        if self.ssl_context:
            log.info('starting tls', bridge_id=self.bridge_id, host=self.host, port=self.port)
            self.conn = self.ssl_context.wrap_socket(self.conn, server_hostname=self.host)

        log.info('starting handshake', bridge_id=self.bridge_id, host=self.host, port=self.port)
        self.input = self.conn.makefile('rb')
        self.handshake(problems, storages, versions, self.name, self.key)
        log.info('judge online on bridge', bridge_id=self.bridge_id, judge_name=self.name, host=self.host,
                 port=self.port)

    def _reconnect(self):
        if self.shutdown_requested:
            log.info('shutdown requested, not reconnecting', bridge_id=self.bridge_id)
            return

        log.warning('attempting bridge reconnection', bridge_id=self.bridge_id, delay_s=round(self.fallback),
                    host=self.host, port=self.port)

        if self.conn is not None:
            log.info('dropping old bridge connection', bridge_id=self.bridge_id)
            self.conn.close()
        time.sleep(self.fallback)
        self.fallback = min(self.fallback * 1.5, 60)  # Limit fallback to one minute.
        self._do_reconnect()

    def _do_reconnect(self):
        try:
            self._connect()
        except JudgeAuthenticationFailed:
            log.error('bridge authentication failed', bridge_id=self.bridge_id, judge_name=self.name, host=self.host,
                      port=self.port)
            self._reconnect()
        except socket.error:
            log.exception('bridge connection failed due to socket error', bridge_id=self.bridge_id, host=self.host,
                          port=self.port)
            self._reconnect()

    def _read_forever(self):
        try:
            while True:
                packet = self._read_single()
                if packet is None:
                    break
                self._receive_packet(packet)
        except Exception:
            log.exception('error reading from bridge', bridge_id=self.bridge_id)
            self.balancer.abort_submission(self.bridge_id)
            self.balancer.reset_bridge(self.bridge_id)
            self._reconnect()

    def _read_single(self) -> Optional[dict]:
        if self.shutdown_requested:
            return None

        try:
            data = self.input.read(BridgeHandler.SIZE_PACK.size)
        except socket.error:
            log.warning('socket error reading from bridge', bridge_id=self.bridge_id, exc_info=True)
            self._reconnect()
            return self._read_single()
        if not data:
            log.warning('bridge connection closed', bridge_id=self.bridge_id)
            self._reconnect()
            return self._read_single()
        size = BridgeHandler.SIZE_PACK.unpack(data)[0]
        try:
            packet = zlib.decompress(self.input.read(size))
        except zlib.error:
            log.warning('zlib error reading from bridge', bridge_id=self.bridge_id, exc_info=True)
            self._reconnect()
            return self._read_single()
        else:
            return json.loads(packet.decode('utf-8', 'strict'))

    def listen(self):
        threading.Thread(target=self._read_forever).start()

    def shutdown(self):
        self.shutdown_requested = True
        self._close()

    def _close(self):
        if self.conn and not self._closed:
            try:
                # May already be closed despite self._closed == False if a network error occurred and `close` is being
                # called as part of cleanup.
                self.conn.shutdown(socket.SHUT_RDWR)
            except socket.error:
                log.debug('bridge socket already closed', bridge_id=self.bridge_id, exc_info=True)
        self._closed = True

    def __del__(self):
        self.shutdown()

    def send_packet(self, packet: dict):
        for k, v in packet.items():
            if isinstance(v, bytes):
                # Make sure we don't have any garbage utf-8 from e.g. weird compilers
                # *cough* fpc *cough* that could cause this routine to crash
                # We cannot use utf8text because it may not be text.
                packet[k] = v.decode('utf-8', 'replace')

        raw = zlib.compress(json.dumps(packet).encode('utf-8'))
        with self._lock:
            try:
                assert self.conn is not None
                self.conn.sendall(BridgeHandler.SIZE_PACK.pack(len(raw)) + raw)
            except Exception:  # connection reset by peer
                log.warning('failed to send packet to bridge', bridge_id=self.bridge_id, packet_name=packet.get('name'),
                            exc_info=True)
                self.balancer.abort_submission(self.bridge_id)
                self.balancer.reset_bridge(self.bridge_id)
                self._reconnect()

    def _receive_packet(self, packet: dict):
        name = packet['name']
        if name == 'ping':
            self.ping_packet(packet['when'])
        elif name == 'submission-request':
            log.info('submission request from bridge', bridge_id=self.bridge_id,
                     submission_id=packet['submission-id'], problem_code=packet.get('problem-id'),
                     language=packet.get('language'))
            self.submission_acknowledged_packet(packet['submission-id'])
            self.balancer.queue_submission(self.bridge_id, packet)
        elif name == 'terminate-submission':
            log.info('terminate request from bridge', bridge_id=self.bridge_id)
            self.balancer.abort_submission(self.bridge_id)
        elif name == 'disconnect':
            log.info('disconnect request from bridge', bridge_id=self.bridge_id)
            self.balancer.abort_submission(self.bridge_id)
            self._close()
        else:
            log.error('unknown packet from bridge', bridge_id=self.bridge_id, packet_name=name)

    def handshake(self, problems: list, storages: list, runtimes, id: str, key: str):
        self.send_packet({
            'name': 'handshake',
            'storages': storages,
            'problems': problems,
            'executors': runtimes,
            'id': id,
            'key': key,
            'version': self.judge_version,
        })
        log.info('awaiting handshake response', bridge_id=self.bridge_id, host=self.host, port=self.port)
        try:
            data = self.input.read(BridgeHandler.SIZE_PACK.size)
            size = BridgeHandler.SIZE_PACK.unpack(data)[0]
            packet = zlib.decompress(self.input.read(size)).decode('utf-8', 'strict')
            resp = json.loads(packet)
        except Exception:
            log.exception('cannot understand handshake response', bridge_id=self.bridge_id, host=self.host,
                          port=self.port)
            raise JudgeAuthenticationFailed()
        else:
            if resp['name'] != 'handshake-success':
                log.error('handshake failed', bridge_id=self.bridge_id, response_name=resp['name'])
                raise JudgeAuthenticationFailed()

    def ping_packet(self, when: float):
        data = {'name': 'ping-response', 'when': when, 'time': time.time()}
        for fn in sysinfo.report_callbacks:
            key, value = fn()
            data[key] = value
        self.send_packet(data)

    def submission_acknowledged_packet(self, sub_id: int):
        self.send_packet({'name': 'submission-acknowledged', 'submission-id': sub_id})

    def executors_packet(self, executors):
        self.send_packet({'name': 'executors', 'executors': executors})
