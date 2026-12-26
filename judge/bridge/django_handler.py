import json
import struct

import structlog
from django import db

from judge.bridge.base_handler import Disconnect, ZlibPacketHandler

logger = structlog.get_logger('judge.bridge')
size_pack = struct.Struct('!I')


class DjangoHandler(ZlibPacketHandler):
    def __init__(self, request, client_address, server, judges):
        super().__init__(request, client_address, server)

        self.handlers = {
            'submission-request': self.on_submission,
            'terminate-submission': self.on_termination,
            'disconnect-judge': self.on_disconnect_request,
            'disable-judge': self.on_disable_judge,
        }
        self.judges = judges

    def send(self, data):
        super().send(json.dumps(data, separators=(',', ':')))

    def on_packet(self, packet):
        packet = json.loads(packet)
        try:
            result = self.handlers.get(packet.get('name', None), self.on_malformed)(packet)
        except Exception:
            logger.exception('error in packet handling (django-facing)', packet_name=packet.get('name', None))
            result = {'name': 'bad-request'}
        self.send(result)
        raise Disconnect()

    def on_submission(self, data):
        id = data['submission-id']
        problem = data['problem-id']
        storage = data['storage']
        language = data['language']
        source = data['source']
        judge_id = data['judge-id']
        priority = data['priority']
        banned_judges = data['banned-judges']
        if not self.judges.check_priority(priority):
            logger.warning('submission request rejected, invalid priority', submission_id=id, priority=priority)
            return {'name': 'bad-request'}
        logger.info('submission request received', submission_id=id, problem_code=problem, language=language,
                    judge_name=judge_id, priority=priority, banned_judges=banned_judges)
        self.judges.judge(id, problem, storage, language, source, judge_id, priority, banned_judges)
        return {'name': 'submission-received', 'submission-id': id}

    def on_termination(self, data):
        logger.info('submission termination requested', submission_id=data['submission-id'])
        return {'name': 'submission-received', 'judge-aborted': self.judges.abort(data['submission-id'])}

    def on_disconnect_request(self, data):
        judge_id = data['judge-id']
        force = data['force']
        logger.info('judge disconnect requested', judge_name=judge_id, force=force)
        self.judges.disconnect(judge_id, force=force)

    def on_disable_judge(self, data):
        judge_id = data['judge-id']
        is_disabled = data['is-disabled']
        logger.info('judge disable state change requested', judge_name=judge_id, is_disabled=is_disabled)
        self.judges.update_disable_judge(judge_id, is_disabled)

    def on_malformed(self, packet):
        logger.error('malformed packet', packet_name=packet.get('name', None))

    def on_cleanup(self):
        db.connection.close()
