"""Block execution with the native session or its pre-session VM adapter."""

import xian_vm_core


class _LegacySession:
    """Compatibility for VM wheels published before BlockSession.

    Selected at import time only. Never retry a failed native operation
    through the compatibility implementation.
    """

    def __init__(self, driver):
        self.driver = driver
        self._pending = None

    @property
    def has_pending(self):
        return self._pending is not None

    def begin(self, host):
        if self._pending is not None:
            raise RuntimeError("previous block has staged writes that were not committed")
        host.evidence()
        host.checkpoints()
        host.anchors()
        return host.admit()

    def receipts(self, host, processed):
        for tx in host.transactions:
            host.app.nonce_storage.set_nonce_by_tx(tx)
        return host.assemble(processed)

    def finalize(self, host, response):
        host.penalties()
        host.rebalance()
        host.prepare(response)
        self._pending = self.driver.detach_pending_state()
        return response

    def commit(self, root, marker):
        if self._pending is not None:
            self.driver.attach_pending_state(self._pending)
        try:
            latest = marker()
            self.driver.commit()
        except BaseException:
            if self._pending is not None:
                self._pending = self.driver.detach_pending_state()
            raise
        self._pending = None
        root.commit()
        return latest

    def rollback(self, root):
        self._pending = None
        self.driver.rollback()
        root.rollback()


BlockSession = getattr(xian_vm_core, "BlockSession", _LegacySession)
