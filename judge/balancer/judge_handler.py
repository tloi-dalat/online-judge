import json
import threading
import time

import structlog
from django.conf import settings

from judge.bridge.base_handler import ZlibPacketHandler, proxy_list

logger = structlog.get_logger('judge.balancer')


class JudgeHandler(ZlibPacketHandler):
    proxies = proxy_list(settings.BRIDGED_JUDGE_PROXIES or [])

    def __init__(self, request, client_address, server, balancer):
        super().__init__(request, client_address, server)

        self.balancer = balancer
        self.handlers = {
            'grading-begin': self.forward_packet,
            'grading-end': self.forward_packet_and_free_self,
            'compile-error': self.forward_packet_and_free_self,
            'compile-message': self.forward_packet,
            'batch-begin': self.forward_packet,
            'batch-end': self.forward_packet,
            'test-case-status': self.forward_packet,
            'internal-error': self.forward_packet_and_free_self,
            'submission-terminated': self.forward_packet_and_free_self,
            'submission-acknowledged': self.on_submission_acknowledged,
            'ping-response': self.ignore_packet,
            'supported-problems': self.ignore_packet,
            'handshake': self.on_handshake,
        }
        self.current_submission_id = None
        self._no_response_job = None
        self.name = None
        self._stop_ping = threading.Event()

    def on_connect(self):
        self.timeout = 15
        logger.info('judge connected', client_address=self.client_address)

    def on_disconnect(self):
        self._stop_ping.set()
        if self.current_submission_id:
            self.internal_error_packet('Judge disconnected while handling submission')
            bridge_id = self.balancer.get_paired_bridge(self.name)
            self.balancer.reset_bridge(bridge_id)
            logger.error('judge disconnected while handling submission', judge_name=self.name,
                         submission_id=self.current_submission_id)

        self.balancer.remove_judge(self)
        logger.info('judge disconnected', client_address=self.client_address, judge_name=self.name)

    def send(self, data):
        super().send(json.dumps(data, separators=(',', ':')))

    def on_handshake(self, packet):
        if 'id' not in packet or 'key' not in packet:
            logger.warning('malformed handshake', client_address=self.client_address)
            self.close()
            return

        if not self.balancer.authenticate_judge(packet['id'], packet['key'], self.client_address):
            self.close()
            return

        self.timeout = 60
        self.name = packet['id']

        self.send({'name': 'handshake-success'})
        logger.info('judge authenticated', client_address=self.client_address, judge_name=packet['id'])
        self.balancer.set_runtime_versions(packet['executors'])
        self.balancer.register_judge(self)
        threading.Thread(target=self._ping_thread).start()

    @property
    def working(self):
        return bool(self.current_submission_id)

    def disconnect(self, force=False):
        if force:
            # Yank the power out.
            self.close()
        else:
            self.send({'name': 'disconnect'})

    def submit(self, packet):
        logger.debug('sending submission to judge', judge_name=self.name, submission_id=packet['submission-id'])
        self.current_submission_id = packet['submission-id']
        self._no_response_job = threading.Timer(20, self._kill_if_no_response)
        self.send(packet)

    def _kill_if_no_response(self):
        logger.error('judge failed to acknowledge submission', judge_name=self.name,
                     submission_id=self.current_submission_id)
        self.close()

    def on_timeout(self):
        if self.name:
            logger.warning('judge seems dead', judge_name=self.name, submission_id=self.current_submission_id)

    def on_submission_acknowledged(self, packet):
        self.balancer.forward_packet_to_bridge(self.name, packet)
        if not packet.get('submission-id', None) == self.current_submission_id:
            logger.error('wrong acknowledgement', judge_name=self.name,
                         submission_id=packet.get('submission-id', None),
                         expected_submission_id=self.current_submission_id)
            self.close()
        logger.debug('submission acknowledged', judge_name=self.name, submission_id=self.current_submission_id)
        if self._no_response_job:
            self._no_response_job.cancel()
            self._no_response_job = None

    def abort(self):
        self.send({'name': 'terminate-submission'})

    def ping(self):
        self.send({'name': 'ping', 'when': time.time()})

    def on_packet(self, data):
        try:
            try:
                data = json.loads(data)
                if 'name' not in data:
                    raise ValueError
            except ValueError:
                self.on_malformed(data)
            else:
                handler = self.handlers.get(data['name'], self.on_malformed)
                handler(data)
        except Exception:
            logger.exception('error in packet handling (judge-side)', judge_name=self.name,
                             submission_id=self.current_submission_id)

    def on_malformed(self, packet):
        logger.error('malformed packet', judge_name=self.name, submission_id=self.current_submission_id,
                     packet_name=packet.get('name') if isinstance(packet, dict) else None,
                     packet_size=len(packet) if isinstance(packet, str) else None)

    def forward_packet(self, packet):
        logger.debug('forwarding packet to bridge', judge_name=self.name, packet_name=packet.get('name'),
                     submission_id=packet.get('submission-id'))
        self.balancer.forward_packet_to_bridge(self.name, packet)

    def forward_packet_and_free_self(self, packet):
        logger.info('judge finished submission', judge_name=self.name, packet_name=packet.get('name'),
                    submission_id=packet.get('submission-id'))
        self.balancer.forward_packet_to_bridge(self.name, packet)
        self.current_submission_id = None
        self.balancer.free_judge(self)

    def ignore_packet(self, packet):
        pass

    def internal_error_packet(self, message: str):
        self.forward_packet({'name': 'internal-error', 'submission-id': self.current_submission_id, 'message': message})

    def _ping_thread(self):
        try:
            while True:
                self.ping()
                if self._stop_ping.wait(10):
                    break
        except Exception:
            logger.exception('ping error', judge_name=self.name)
            self.close()
            raise
