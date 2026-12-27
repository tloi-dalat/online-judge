import threading
from socketserver import TCPServer, ThreadingMixIn

import structlog

logger = structlog.get_logger(__name__)


class ThreadingTCPListener(ThreadingMixIn, TCPServer):
    allow_reuse_address = True


class Server:
    def __init__(self, addresses, handler):
        self.servers = [ThreadingTCPListener(address, handler) for address in addresses]
        self._shutdown = threading.Event()
        logger.info('server listening', addresses=[list(address) for address in addresses])

    def serve_forever(self):
        threads = [threading.Thread(target=server.serve_forever) for server in self.servers]
        for thread in threads:
            thread.daemon = True
            thread.start()
        try:
            self._shutdown.wait()
        except KeyboardInterrupt:
            logger.info('server interrupted, shutting down')
            self.shutdown()
        finally:
            for thread in threads:
                thread.join()

    def shutdown(self):
        for server in self.servers:
            server.shutdown()
        self._shutdown.set()
