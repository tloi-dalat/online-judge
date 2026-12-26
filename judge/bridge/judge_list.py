from collections import namedtuple
from random import random
from threading import RLock

import structlog
from django.conf import settings

from judge.bridge.judge_handler import SubmissionUnavailable
from judge.judge_priority import REJUDGE_PRIORITY
from judge.tasks import on_long_queue

try:
    from llist import dllist
except ImportError:
    from pyllist import dllist

logger = structlog.get_logger('judge.bridge')

PriorityMarker = namedtuple('PriorityMarker', 'priority')


class SubmissionQueue(object):
    def __init__(self, priorities):
        self._queue = dllist()
        self.markers = [self._queue.append(PriorityMarker(i)) for i in range(priorities)]
        self.counts = [0] * priorities

    @property
    def first(self):
        return self._queue.first

    def insert(self, value, priority):
        node = self._queue.insert(value + (priority,), self.markers[priority])
        self.counts[priority] += 1
        return node

    def remove(self, node):
        if not isinstance(node.value, PriorityMarker):
            self.counts[node.value[-1]] -= 1
        self._queue.remove(node)

    def is_long_queue(self):
        return sum(self.counts[:REJUDGE_PRIORITY]) >= settings.VNOJ_LONG_QUEUE_ALERT_THRESHOLD


class JudgeList(object):
    priorities = 4

    def __init__(self):
        self.queue = SubmissionQueue(self.priorities)
        self.judges = set()
        self.node_map = {}
        self.submission_map = {}
        self.lock = RLock()
        self.min_tier = None

    def _handle_free_judge(self, judge):
        with self.lock:
            if judge.tier > self.min_tier:
                return

            node = self.queue.first
            priority = 0
            while node:
                if isinstance(node.value, PriorityMarker):
                    priority = node.value.priority + 1
                elif priority >= REJUDGE_PRIORITY and self.should_reserve_judge():
                    return
                else:
                    id, problem, storage, language, source, judge_id, banned_judges, _ = node.value
                    if judge.name not in banned_judges and \
                            judge.can_judge(storage, language, judge_id):
                        try:
                            judge.submit(id, problem, language, source)
                        except SubmissionUnavailable:
                            logger.error('dropping queued submission, no longer available', submission_id=id,
                                         judge_name=judge.name)
                            self.queue.remove(node)
                            del self.node_map[id]
                            # The judge is fine, so let it pick up the next queued submission.
                            return self._handle_free_judge(judge)
                        except Exception:
                            logger.exception('failed to dispatch queued submission', submission_id=id,
                                             problem_code=problem, language=language, judge_name=judge.name)
                            self.judges.remove(judge)
                            return
                        self.submission_map[id] = judge
                        logger.info('dispatched queued submission', submission_id=id, problem_code=problem,
                                    language=language, judge_name=judge.name, priority=node.value[-1])
                        self.queue.remove(node)
                        del self.node_map[id]
                        break
                node = node.next

    def _update_min_tier(self):
        with self.lock:
            old = self.min_tier
            try:
                self.min_tier = min(judge.tier for judge in self.judges
                                    if judge.tier is not None and not judge.is_disabled)
            except ValueError:
                logger.debug('no eligible judges for minimum tier', judge_count=len(self.judges))
                self.min_tier = None

            if old != self.min_tier:
                logger.info('minimum judge tier changed', old_tier=old, new_tier=self.min_tier)

            # We must be adding a judge, let register handle the new judge.
            if old is None:
                return

            # If the new min tier is larger, then we should treat all judges of the new tier as free and start grading.
            # This is only possible when removing a judge.
            if self.min_tier is not None and self.min_tier > old:
                for judge in self.current_tier_judges():
                    logger.info('minimum tier increased, trying to dispatch to judge', judge_name=judge.name)
                    if not judge.working:
                        self._handle_free_judge(judge)

    def current_tier_judges(self):
        return [judge for judge in self.judges if judge.tier == self.min_tier and not judge.is_disabled]

    def should_reserve_judge(self):
        judges = self.current_tier_judges()
        if len(judges) <= 1:
            return False

        free_judges = sum(not judge.working for judge in judges)
        return free_judges <= 1

    def register(self, judge):
        logger.info('registering judge', judge_name=judge.name, tier=judge.tier)
        with self.lock:
            # Disconnect all judges with the same name, see <https://github.com/DMOJ/online-judge/issues/828>
            self.disconnect(judge, force=True)
            self.judges.add(judge)
            self._update_min_tier()
            self._handle_free_judge(judge)

    def disconnect(self, judge_id, force=False):
        with self.lock:
            for judge in self.judges:
                if judge.name == judge_id:
                    logger.info('disconnecting judge', judge_name=judge.name, force=force)
                    judge.disconnect(force=force)

    def update_disable_judge(self, judge_id, is_disabled):
        with self.lock:
            for judge in self.judges:
                if judge.name == judge_id:
                    logger.info('judge disable state changed', judge_name=judge.name, is_disabled=is_disabled)
                    judge.is_disabled = is_disabled
            self._update_min_tier()

    def remove(self, judge):
        with self.lock:
            sub = judge.get_current_submission()
            if sub is not None:
                try:
                    del self.submission_map[sub]
                except KeyError:
                    logger.debug('removed judge had no tracked submission', judge_name=judge.name, submission_id=sub)
            self.judges.discard(judge)
            logger.info('judge removed', judge_name=judge.name, submission_id=sub, judge_count=len(self.judges))
            self._update_min_tier()

            # Since we reserve a judge for high priority submissions when there are more than one,
            # we'll need to start judging if there is exactly one judge and it's free.
            current_tier = self.current_tier_judges()
            if len(current_tier) == 1:
                judge = next(iter(current_tier))
                if not judge.working:
                    self._handle_free_judge(judge)

    def __iter__(self):
        return iter(self.judges)

    def on_judge_free(self, judge, submission):
        logger.info('judge available after grading', submission_id=submission, judge_name=judge.name)
        with self.lock:
            del self.submission_map[submission]
            judge._working = False
            self._handle_free_judge(judge)

    def abort(self, submission):
        logger.info('abort request', submission_id=submission)
        with self.lock:
            try:
                self.submission_map[submission].abort()
                logger.info('abort sent to judge', submission_id=submission)
                return True
            except KeyError:
                try:
                    node = self.node_map[submission]
                except KeyError:
                    logger.info('abort request for unknown submission', submission_id=submission)
                else:
                    self.queue.remove(node)
                    del self.node_map[submission]
                    logger.info('aborted submission removed from queue', submission_id=submission)
                return False

    def check_priority(self, priority):
        return 0 <= priority < self.priorities

    def judge(self, id, problem, storage, language, source, judge_id, priority, banned_judges=[]):
        with self.lock:
            if id in self.submission_map or id in self.node_map:
                logger.info('submission already judging or queued, ignoring', submission_id=id)
                # Already judging, don't queue again. This can happen during batch rejudges, rejudges should be
                # idempotent.
                return

            if not storage:
                from judge.utils.problem_data_storage import StorageManager
                storage = StorageManager.get_instance().default_name
            candidates = [
                judge for judge in self.current_tier_judges()
                if judge.name not in banned_judges and
                judge.can_judge(storage, language, judge_id)
            ]
            available = [judge for judge in candidates if not judge.working and not judge.is_disabled]
            if judge_id:
                logger.info('specified judge availability', submission_id=id, judge_name=judge_id,
                            available=bool(available))
            else:
                logger.info('free judges', submission_id=id, free_judge_count=len(available),
                            candidate_count=len(candidates))

            if len(candidates) > 1 and len(available) == 1 and priority >= REJUDGE_PRIORITY:
                available = []

            if available:
                # Schedule the submission on the judge reporting least load.
                judge = min(available, key=lambda judge: (judge.load, random()))
                logger.info('dispatched submission', submission_id=id, problem_code=problem, language=language,
                            judge_name=judge.name, priority=priority)
                try:
                    judge.submit(id, problem, language, source)
                except SubmissionUnavailable:
                    logger.error('dropping submission, no longer available', submission_id=id, judge_name=judge.name)
                    return
                except Exception:
                    logger.exception('failed to dispatch submission', submission_id=id, problem_code=problem,
                                     language=language, judge_name=judge.name)
                    self.judges.discard(judge)
                    return self.judge(id, problem, storage, language, source, judge_id, priority, banned_judges)
                self.submission_map[id] = judge
            else:
                self.node_map[id] = self.queue.insert(
                    (id, problem, storage, language, source, judge_id, banned_judges),
                    priority,
                )
                logger.info('queued submission', submission_id=id, problem_code=problem, language=language,
                            priority=priority, queue_counts=list(self.queue.counts))
                if self.queue.is_long_queue():
                    logger.warning('long judge queue', queue_counts=list(self.queue.counts))
                    on_long_queue.delay(self.queue.counts)
