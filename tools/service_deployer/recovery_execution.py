"""Durable advance intent and original-operation queue CAS.

This private primitive never connects to PG. The trusted recovery coordinator
must validate fresh resources/DB and the PG transition receipt before commit;
browser-supplied epoch/digest values are not proof. All mutation needs the same
OS-leased agent's active coordinator permit. No RPC exposes these methods.
"""
import time

from .coordinator import OperationPermit
from .recovery_reviews import RecoveryReviews,_digest
from .state import InstallConflict


class RecoveryExecution:
    def __init__(self,store):
        self.store=store
        self.reviews=RecoveryReviews(store)
        with store._write() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS recovery_execution (
                review_id TEXT PRIMARY KEY,operation_id TEXT NOT NULL,receipt TEXT NOT NULL UNIQUE,
                root_epoch INTEGER NOT NULL,database_epoch INTEGER NOT NULL,target_epoch INTEGER NOT NULL,
                snapshot_hash TEXT NOT NULL,state TEXT NOT NULL CHECK(state IN ('prepared','queued')),
                created_at REAL NOT NULL,updated_at REAL NOT NULL)''')

    def _permit(self,permit):
        if not isinstance(permit,OperationPermit):raise InstallConflict('缺少有效的部署互斥许可。')
        permit.check(self.store)

    @staticmethod
    def _public(row,*,newly_queued=False):
        return {'operation_id':row['operation_id'],'receipt':row['receipt'],'root_epoch':row['root_epoch'],
                'database_epoch':row['database_epoch'],'target_epoch':row['target_epoch'],
                'snapshot_digest':row['snapshot_hash'],'state':row['state'],'newly_queued':newly_queued}

    def prepare(self,receipt,*,snapshot_digest,permit):
        self._permit(permit);_digest(snapshot_digest)
        with self.store._write() as db:
            existing=db.execute('SELECT * FROM recovery_execution WHERE receipt=?',[receipt]).fetchone()
            if existing and existing['state']=='queued':
                if existing['snapshot_hash']!=snapshot_digest:raise InstallConflict('原恢复回执的核对摘要不匹配。')
                return self._public(existing)
            review=self.reviews._confirmed_row(db,receipt)
            if snapshot_digest!=review['snapshot_hash']:
                raise InstallConflict('恢复前核对结果与确认不匹配，未准备数据库推进。')
            if existing:
                if (existing['review_id']!=review['id'] or existing['snapshot_hash']!=snapshot_digest
                        or existing['root_epoch']!=review['epoch']):
                    raise InstallConflict('原数据库推进记录不一致。')
                return self._public(existing)
            now=time.time()
            db.execute("INSERT INTO recovery_execution VALUES(?,?,?,?,?,?,?,'prepared',?,?)",[
                review['id'],review['operation_id'],receipt,review['epoch'],review['database_epoch'],review['target_epoch'],
                snapshot_digest,now,now])
            return self._public(db.execute('SELECT * FROM recovery_execution WHERE receipt=?',[receipt]).fetchone())

    def commit_queue(self,receipt,*,database_epoch,snapshot_digest,permit):
        self._permit(permit);_digest(snapshot_digest)
        if type(database_epoch) is not int or not 1<=database_epoch<2**63:
            raise ValueError('数据库已核对代次无效。')
        with self.store._write() as db:
            row=db.execute('SELECT * FROM recovery_execution WHERE receipt=?',[receipt]).fetchone()
            if row is None:raise InstallConflict('缺少数据库推进前的原准备记录。')
            if database_epoch!=row['target_epoch'] or snapshot_digest!=row['snapshot_hash']:
                raise InstallConflict('数据库推进结果或原核对摘要不匹配，未重排。')
            if row['state']=='queued':return self._public(row)
            review=self.reviews._confirmed_row(db,receipt)
            if (row['review_id']!=review['id'] or row['root_epoch']!=review['epoch']
                    or row['target_epoch']!=review['target_epoch'] or row['database_epoch']!=review['database_epoch']
                    or row['snapshot_hash']!=review['snapshot_hash']):
                raise InstallConflict('原恢复确认与数据库准备记录不一致。')
            now=time.time()
            changed=db.execute("""UPDATE operation SET status='queued',phase='queued',lease_hash=NULL,error_code='',updated_at=?
                WHERE id=? AND status='needs_recovery' AND epoch=? AND phase=? AND fingerprint=?""",
                [now,row['operation_id'],row['root_epoch'],review['phase'],review['plan_hash']]).rowcount
            if changed!=1:raise InstallConflict('原安装状态已变化，未新建或覆盖安装。')
            db.execute("UPDATE recovery_execution SET state='queued',updated_at=? WHERE review_id=?",[now,review['id']])
            db.execute('UPDATE recovery_review SET finished_at=? WHERE id=?',[now,review['id']])
            result=db.execute('SELECT * FROM recovery_execution WHERE receipt=?',[receipt]).fetchone()
            return self._public(result,newly_queued=True)
