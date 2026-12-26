import signal
import threading

import structlog

from judge.balancer.balancer import JudgeBalancer

logger = structlog.get_logger('judge.balancer')


def balancer_daemon(config):
    balancer = JudgeBalancer(config)
    balancer.run()
    logger.info('balancer started', bridge_count=len(balancer.bridges))

    stop = threading.Event()

    def signal_handler(signum, _):
        logger.info('balancer exiting', signal_name=signal.Signals(signum).name)
        stop.set()

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGQUIT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    try:
        stop.wait()
    finally:
        balancer.shutdown()
