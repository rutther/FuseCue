"""Bundled fixed runtime lifecycle, automatically loaded from the signed source cwd."""
import os
import signal
from service.runtime_supervisor import WorkerSupervisor


def on_starting(server):
    def failed():
        server.log.error('Conversation channel worker stopped; restarting service runtime.')
        os.kill(os.getpid(), signal.SIGTERM)
    server.conversation_worker = WorkerSupervisor(failed)
    server.conversation_worker.start()


def on_exit(server):
    worker = getattr(server, 'conversation_worker', None)
    if worker is not None:
        worker.stop()


# Never log webhook verification tokens or customer identifiers in query strings.
accesslog = None
