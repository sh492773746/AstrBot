"""Instance-isolated transactions, migrations, authority and immutable ledgers."""

import hashlib
import json
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

SCOPES = {"ads", "points", "game", "moderation", "manager"}
GRANT_SCOPES = SCOPES | {"superadmin"}
MAX_POINTS = 10**12


class Rejected(ValueError):
    """An expected user-visible business rejection."""


def encode(value):
    """Encode stable snapshots for comparison and audit.

    Args:
        value: JSON-compatible data.
    """
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class Store:
    """Own a single instance database; never share another bot's balances."""

    def __init__(self, path: Path, owner: str, clock=time.time):
        if not owner.isascii() or not owner.isdigit() or int(owner) <= 0:
            raise Rejected("请先核实首位超管数字 UID")
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path, self.owner, self.clock = path, owner, clock
        self.db = sqlite3.connect(path, isolation_level=None, timeout=5)
        self.db.row_factory = sqlite3.Row
        path.chmod(0o600)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript("""
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS group_discoveries(chat TEXT PRIMARY KEY,version INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS group_bot_membership(chat TEXT PRIMARY KEY,at REAL NOT NULL,update_id INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS user_labels(uid TEXT PRIMARY KEY,username TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS ad_channels(chat TEXT PRIMARY KEY,title TEXT NOT NULL,enabled INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT NOT NULL,version INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS roles(uid TEXT PRIMARY KEY,scopes TEXT NOT NULL,expires REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS grants(token TEXT PRIMARY KEY,target TEXT NOT NULL,scopes TEXT NOT NULL,expires REAL NOT NULL,role_expires REAL NOT NULL,used INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS ledger(op TEXT PRIMARY KEY,uid TEXT NOT NULL,delta INTEGER NOT NULL,reason TEXT NOT NULL,at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS wallets(uid TEXT PRIMARY KEY,balance INTEGER NOT NULL CHECK(balance>=0 AND balance<=1000000000000));
            CREATE TABLE IF NOT EXISTS points_due(
                id INTEGER PRIMARY KEY,chat TEXT NOT NULL,op TEXT NOT NULL,uid TEXT NOT NULL,
                amount INTEGER NOT NULL CHECK(amount>0 AND amount<=1000000000000),
                reason TEXT NOT NULL,created REAL NOT NULL,posted REAL,
                next REAL NOT NULL DEFAULT 0,error TEXT NOT NULL DEFAULT '',
                UNIQUE(chat,op));
            CREATE INDEX IF NOT EXISTS points_due_wallet ON points_due(chat,uid,id) WHERE posted IS NULL;
            CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY,at REAL NOT NULL,actor TEXT NOT NULL,action TEXT NOT NULL,data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS callbacks(token TEXT PRIMARY KEY,uid TEXT NOT NULL,chat TEXT NOT NULL,payload TEXT NOT NULL,expires REAL NOT NULL,used INTEGER NOT NULL DEFAULT 0);
            CREATE INDEX IF NOT EXISTS callbacks_expiry ON callbacks(expires);
            CREATE TABLE IF NOT EXISTS dialogs(uid TEXT PRIMARY KEY,payload TEXT NOT NULL,expires REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS dialogs_expiry ON dialogs(expires);
            CREATE TABLE IF NOT EXISTS rewards(uid TEXT NOT NULL,day TEXT NOT NULL,last REAL NOT NULL,earned INTEGER NOT NULL,PRIMARY KEY(uid,day));
            CREATE TABLE IF NOT EXISTS chat_seen(uid TEXT NOT NULL,day TEXT NOT NULL,digest TEXT NOT NULL,PRIMARY KEY(uid,day,digest));
            CREATE TABLE IF NOT EXISTS ads(id TEXT PRIMARY KEY,uid TEXT NOT NULL,kind TEXT NOT NULL,body TEXT NOT NULL,contact TEXT NOT NULL,package TEXT NOT NULL,approved INTEGER NOT NULL DEFAULT 0,paid INTEGER NOT NULL DEFAULT 0,approved_by TEXT NOT NULL DEFAULT '',paid_by TEXT NOT NULL DEFAULT '',proof TEXT NOT NULL DEFAULT '',status TEXT NOT NULL DEFAULT 'pending',message INTEGER,expires REAL,at REAL NOT NULL,error TEXT NOT NULL DEFAULT '',renewal_of TEXT NOT NULL DEFAULT '');
            CREATE TABLE IF NOT EXISTS draws(issue INTEGER PRIMARY KEY,at REAL NOT NULL,raw TEXT NOT NULL,balls TEXT NOT NULL,evidence TEXT NOT NULL,received REAL NOT NULL,conflict INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS bets(id TEXT PRIMARY KEY,uid TEXT NOT NULL,room TEXT NOT NULL,issue INTEGER NOT NULL,play TEXT NOT NULL,amount INTEGER NOT NULL,snapshot TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'pending',payout INTEGER NOT NULL DEFAULT 0,at REAL NOT NULL,settled REAL);
            CREATE INDEX IF NOT EXISTS bets_pending ON bets(status,issue);
            CREATE INDEX IF NOT EXISTS bets_user_period ON bets(uid,issue,room);
            CREATE TABLE IF NOT EXISTS chases(id TEXT PRIMARY KEY,uid TEXT NOT NULL,room TEXT NOT NULL,plays TEXT NOT NULL,amount INTEGER NOT NULL,periods INTEGER NOT NULL,mode TEXT NOT NULL,stop_win INTEGER NOT NULL,next_issue INTEGER NOT NULL,step INTEGER NOT NULL DEFAULT 0,status TEXT NOT NULL DEFAULT 'active',error TEXT NOT NULL DEFAULT '');
            CREATE TABLE IF NOT EXISTS notices(id TEXT PRIMARY KEY,chat TEXT NOT NULL,text TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'pending');
            DROP INDEX IF EXISTS notices_status;
            CREATE INDEX IF NOT EXISTS notices_pending ON notices(status) WHERE status='pending';
            INSERT OR IGNORE INTO meta(key,value) VALUES('schema','1');
            COMMIT;
        """)
        with self.tx() as db:
            if "issuer" not in {
                row["name"] for row in db.execute("PRAGMA table_info(grants)")
            }:
                db.execute(
                    "ALTER TABLE grants ADD COLUMN issuer TEXT NOT NULL DEFAULT ''"
                )
            for table in ("bets", "chases"):
                if "points_chat" not in {
                    row["name"] for row in db.execute(f"PRAGMA table_info({table})")
                }:
                    db.execute(
                        f"ALTER TABLE {table} ADD COLUMN points_chat TEXT NOT NULL DEFAULT ''"
                    )
            if "receipt_op" not in {
                row["name"] for row in db.execute("PRAGMA table_info(bets)")
            }:
                db.execute("ALTER TABLE bets ADD COLUMN receipt_op TEXT")
            db.execute(
                "CREATE INDEX IF NOT EXISTS bets_group_history ON bets(uid,points_chat,at)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS bets_group_period ON bets(uid,points_chat,issue)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS bets_receipt_status ON bets(receipt_op,status)"
            )
            existing = db.execute("SELECT value FROM meta WHERE key='owner'").fetchone()
            if existing and existing[0] != owner:
                raise Rejected("首位超管已绑定；禁止通过配置静默替换，请按恢复文档处理")
            db.execute(
                "INSERT OR IGNORE INTO meta(key,value) VALUES('owner',?)", (owner,)
            )
            # Sending may have reached Telegram before a process crash.
            db.execute(
                "UPDATE ads SET status='review',error='restart_unknown' WHERE status IN ('sending','pinning','unpinning')"
            )
            db.execute("UPDATE notices SET status='unknown' WHERE status='sending'")
        from .ad_state import migrate

        migrate(self)
        from .tenants import migrate as migrate_tenants

        migrate_tenants(self)
        from .merchant_ads import migrate as migrate_merchant_ads

        migrate_merchant_ads(self)
        self.ad_locks = {}

    @contextmanager
    def tx(self):
        """Commit bounded synchronous work atomically; never await inside.

        Yields:
            The transaction connection.
        """
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield self.db
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def get(self, key, default=None, db=None):
        row = (
            (db or self.db)
            .execute("SELECT value FROM settings WHERE key=?", (key,))
            .fetchone()
        )
        return json.loads(row[0]) if row else default

    def discover_group(self, chat, title):
        """Record an unseen group without silently enabling its business.

        Args:
            chat: Telegram group ID.
            title: Current title from the Telegram update.
        """
        with self.tx() as db:
            if db.execute(
                "INSERT OR IGNORE INTO mod_groups(chat,title,enabled) VALUES(?,?,0)",
                (str(chat), str(title or chat)),
            ).rowcount:
                db.execute(
                    "INSERT INTO group_discoveries SELECT chat,version FROM mod_groups WHERE chat=?",
                    (str(chat),),
                )

    def register_group(
        self,
        chat,
        title,
        actor=None,
        *,
        fresh=False,
        activate_discovery=False,
        expected=None,
    ):
        """Register a group from a Telegram membership event.

        A newly added administrator is the consent signal for the basic
        group service.  This deliberately does not grant platform scopes.
        """
        chat = str(chat)
        title = str(title or chat)
        actor = str(actor or self.owner)
        with self.tx() as db:
            existing = db.execute(
                "SELECT enabled,version FROM mod_groups WHERE chat=?", (chat,)
            ).fetchone()
            may_activate = False
            if existing and activate_discovery:
                exit_marker = db.execute(
                    "SELECT 1 FROM meta WHERE key=?", ("group_exit:" + chat,)
                ).fetchone()
                discovered = db.execute(
                    "SELECT version FROM group_discoveries WHERE chat=?", (chat,)
                ).fetchone()
                paused = db.execute(
                    "SELECT 1 FROM tenant_groups WHERE chat=? AND status<>'active'",
                    (chat,),
                ).fetchone()
                if expected is not None and (
                    expected != existing["version"] or exit_marker or paused
                ):
                    raise Rejected("当前登记状态已变化或处于安全暂停，请重新核验。")
                may_activate = (
                    not exit_marker
                    and not paused
                    and (
                        expected is not None
                        or (discovered and discovered["version"] == existing["version"])
                    )
                )
            db.execute(
                "INSERT INTO mod_groups(chat,title,enabled) VALUES(?,?,1) "
                "ON CONFLICT(chat) DO UPDATE SET title=excluded.title,"
                "enabled=CASE WHEN ? THEN 1 ELSE mod_groups.enabled END,"
                "version=version+1",
                (chat, title, int(bool(may_activate))),
            )
            # Group-local gameplay defaults.  Platform-wide gates still apply.
            defaults = (
                (
                    "duel_groups",
                    "INSERT OR IGNORE INTO duel_groups(chat,enabled) VALUES(?,1)",
                ),
                (
                    "k3_groups",
                    "INSERT OR IGNORE INTO k3_groups(chat,enabled) VALUES(?,1)",
                ),
                (
                    "slots_groups",
                    "INSERT OR IGNORE INTO slots_groups(chat,enabled) VALUES(?,1)",
                ),
                (
                    "mines_groups",
                    "INSERT OR IGNORE INTO mines_groups(chat,enabled) VALUES(?,1)",
                ),
            )
            tables = {
                row["name"]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            for table, statement in defaults:
                if table in tables:
                    db.execute(statement, (chat,))
            if "wheel_groups" in tables:
                db.execute(
                    "INSERT OR IGNORE INTO wheel_groups(chat,config) VALUES(?,?)",
                    (
                        chat,
                        encode(
                            {
                                "enabled": True,
                                "stakes": [50, 100, 500, 1000],
                                "limit": 20,
                                "cooldown": 3,
                            }
                        ),
                    ),
                )
            # Keep the existing platform tenant for legacy groups.  New groups
            # get a lightweight owner record so local management is isolated.
            if (
                "tenant_groups" in tables
                and not db.execute(
                    "SELECT 1 FROM tenant_groups WHERE chat=?", (chat,)
                ).fetchone()
            ):
                tenant = "platform" if actor == self.owner else "owner:" + actor
                db.execute(
                    "INSERT OR IGNORE INTO tenants(id,owner,status,created) VALUES(?,?,'active',?)",
                    (tenant, actor, self.clock()),
                )
                db.execute(
                    "INSERT OR IGNORE INTO tenant_groups(chat,tenant,verified,mode) VALUES(?,?,?,'auto')",
                    (chat, tenant, self.clock()),
                )
            if (
                actor != self.owner
                and "tenant_settings" in tables
                and db.execute(
                    "SELECT 1 FROM tenant_groups WHERE chat=?", (chat,)
                ).fetchone()
            ):
                # Basic group services are on by default. Platform-controlled
                # modules and paid budgets remain gated outside this row.
                defaults = {
                    "canada_enabled": True,
                    "ads_enabled": True,
                    "points": {
                        "enabled": True,
                        "checkin": 0,
                        "chat": 0,
                        "interval": 60,
                        "cap": 0,
                        "groups": [chat],
                    },
                }
                for key, value in defaults.items():
                    db.execute(
                        "INSERT OR IGNORE INTO tenant_settings(chat,key,value) VALUES(?,?,?)",
                        (chat, key, encode(value)),
                    )
            self.audit(
                db,
                actor,
                "group_registered" if not fresh else "group_recreated",
                {
                    "chat": chat,
                    "title": title,
                    "enabled": bool(
                        not existing or existing["enabled"] or may_activate
                    ),
                },
            )
            db.execute("DELETE FROM group_discoveries WHERE chat=?", (chat,))

    def suspend_group(self, chat, reason="bot_left"):
        """Stop new group business without destroying orders or financial evidence."""
        chat = str(chat)
        with self.tx() as db:
            db.execute("DELETE FROM group_discoveries WHERE chat=?", (chat,))
            db.execute(
                "INSERT INTO meta(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                ("group_exit:" + chat, str(self.owner)),
            )
            tables = {
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            if reason == "bot_left":
                for table in {"group_keyboard_settings", "group_keyboards"} & tables:
                    db.execute(f"DELETE FROM {table} WHERE chat=?", (chat,))
            db.execute(
                "UPDATE mod_groups SET enabled=0,version=version+1 WHERE chat=?",
                (chat,),
            )
            db.execute(
                "UPDATE tenant_groups SET status='suspended',error=?,version=version+1 "
                "WHERE chat=? AND status='active'",
                (reason, chat),
            )
            if "mod_schedules" in tables:
                db.execute(
                    "UPDATE mod_schedules SET enabled=0,version=version+1,error=? WHERE chat=?",
                    (reason, chat),
                )
            if "ak_policies" in tables:
                db.execute(
                    "UPDATE ak_policies SET enabled=0,error=? WHERE chat=? AND enabled=1",
                    (reason, chat),
                )
            if "sr_consent" in tables:
                db.execute(
                    "UPDATE sr_consent SET enabled=0,version=version+1,gap=? "
                    "WHERE chat=? AND enabled=1",
                    (reason, chat),
                )
            db.execute(
                "UPDATE ads SET status='review',error='群已停用，需人工核查后重新安排',"
                "version=version+1 WHERE status IN ('pending','sent','sending') AND approved=1 "
                "AND paid=1 AND json_valid(package) AND json_extract(package,'$.target')=?",
                (chat,),
            )
            if "ad_operations" in tables:
                db.execute(
                    "UPDATE ad_operations SET status='review',error=? "
                    "WHERE chat=? AND status IN ('executing','retry')",
                    (reason, chat),
                )
            if "ad_boards" in tables:
                db.execute(
                    "UPDATE ad_boards SET state='review',error=? WHERE chat=? AND state='busy'",
                    (reason, chat),
                )
            self.audit(
                db, "system", "group_suspended", {"chat": chat, "reason": reason}
            )

    def restore_platform_group(self, uid, chat, expected):
        chat = str(chat)
        if str(uid) != self.owner:
            raise Rejected("仅原经营群主可确认旧群重新接入")
        with self.tx() as db:
            group = db.execute(
                "SELECT enabled,version FROM mod_groups WHERE chat=?", (chat,)
            ).fetchone()
            marker = db.execute(
                "SELECT value FROM meta WHERE key=?", ("group_exit:" + chat,)
            ).fetchone()
            tenant = db.execute(
                "SELECT tenant FROM tenant_groups WHERE chat=?", (chat,)
            ).fetchone()
            if (
                not group
                or group["enabled"]
                or group["version"] != expected
                or not marker
                or marker["value"] != str(uid)
                or (tenant and tenant["tenant"] != "platform")
            ):
                raise Rejected("群归属或状态已变化，请重新核查")
            db.execute(
                "UPDATE mod_groups SET enabled=1,version=version+1 WHERE chat=?",
                (chat,),
            )
            db.execute("DELETE FROM meta WHERE key=?", ("group_exit:" + chat,))
            db.execute(
                "UPDATE tenant_groups SET status='active',error='',version=version+1 "
                "WHERE chat=? AND tenant='platform' AND status='suspended' AND error='bot_left'",
                (chat,),
            )
            self.audit(db, uid, "group_restored", {"chat": chat})

    def put(self, db, key, value):
        db.execute(
            "INSERT INTO settings(key,value,version) VALUES(?,?,1) ON CONFLICT(key) DO UPDATE SET value=excluded.value,version=settings.version+1",
            (key, encode(value)),
        )

    def audit(self, db, actor, action, data):
        db.execute(
            "INSERT INTO audit(at,actor,action,data) VALUES(?,?,?,?)",
            (self.clock(), str(actor), action, encode(data)),
        )

    def is_superadmin(self, uid, db=None):
        """Check explicit, unexpired platform authority; manager never implies it."""
        if str(uid) == self.owner:
            return True
        row = (
            (db or self.db)
            .execute("SELECT scopes,expires FROM roles WHERE uid=?", (str(uid),))
            .fetchone()
        )
        return bool(
            row and row[1] > self.clock() and "superadmin" in json.loads(row[0])
        )

    def allowed(self, uid, scope=None, db=None):
        if self.is_superadmin(uid, db):
            return True
        row = (
            (db or self.db)
            .execute("SELECT scopes,expires FROM roles WHERE uid=?", (str(uid),))
            .fetchone()
        )
        return bool(
            row
            and row[1] > self.clock()
            and (
                scope is None
                or scope in json.loads(row[0])
                or (scope in SCOPES and "manager" in json.loads(row[0]))
            )
        )

    def require(self, uid, scope=None, db=None, owner=False, *, chat=None):
        if chat is not None:
            from .group_authority import require

            require(self, uid, chat, scope, db)
            if not owner:
                return
        if (owner and not self.is_superadmin(uid, db)) or not self.allowed(
            uid, scope, db
        ):
            raise Rejected("无权限")

    def grant(self, uid, target, scopes, days):
        self.require(uid, owner=True)
        if (
            not str(target).isdigit()
            or int(target) <= 0
            or str(target) == self.owner
            or not set(scopes) <= GRANT_SCOPES
            or not scopes
            or not 1 <= days <= 365
        ):
            raise Rejected("请填写有效目标 UID、权限和 1—365 天授权期限")
        token = secrets.token_urlsafe(24)
        with self.tx() as db:
            self.require(uid, owner=True, db=db)
            db.execute(
                "INSERT INTO grants(token,target,scopes,expires,role_expires,issuer) VALUES(?,?,?,?,?,?)",
                (
                    hashlib.sha256(token.encode()).hexdigest(),
                    str(target),
                    encode(sorted(set(scopes))),
                    self.clock() + 600,
                    self.clock() + days * 86400,
                    str(uid),
                ),
            )
            self.audit(
                db,
                uid,
                "grant_created",
                {"target": str(target), "scopes": scopes, "days": days},
            )
        return token

    def accept_grant(self, uid, token):
        with self.tx() as db:
            key = hashlib.sha256(token.encode()).hexdigest()
            row = db.execute("SELECT * FROM grants WHERE token=?", (key,)).fetchone()
            if (
                not row
                or row["target"] != str(uid)
                or row["used"]
                or row["expires"] <= self.clock()
                or (row["issuer"] and not self.is_superadmin(row["issuer"], db))
            ):
                raise Rejected("授权链接无效、过期或不属于你")
            db.execute("UPDATE grants SET used=1 WHERE token=?", (key,))
            scopes = json.loads(row["scopes"])
            if "moderation" in scopes and "manager" not in scopes:
                groups = db.execute(
                    "SELECT groups_json FROM mod_grants WHERE token=?", (key,)
                ).fetchone()
                if not groups:
                    raise Rejected("群管授权缺少群范围，请重新签发")
                db.execute("DELETE FROM mod_acl WHERE uid=?", (str(uid),))
                db.executemany(
                    "INSERT INTO mod_acl(uid,chat) VALUES(?,?)",
                    [(str(uid), chat) for chat in json.loads(groups[0])],
                )
            db.execute(
                "INSERT INTO roles(uid,scopes,expires) VALUES(?,?,?) ON CONFLICT(uid) DO UPDATE SET scopes=excluded.scopes,expires=excluded.expires",
                (str(uid), row["scopes"], row["role_expires"]),
            )
            self.audit(db, uid, "grant_accepted", {"scopes": json.loads(row["scopes"])})

    def revoke(self, uid, target):
        with self.tx() as db:
            self.require(uid, owner=True, db=db)
            if str(target) == self.owner:
                raise Rejected("初始恢复账号不能在此撤销；其业务权限与其他超管相同")
            db.execute("DELETE FROM roles WHERE uid=?", (str(target),))
            db.execute(
                "UPDATE grants SET used=1 WHERE target=? OR issuer=?",
                (str(target), str(target)),
            )
            self.audit(db, uid, "access_revoked", {"target": str(target)})

    def remember_user(self, uid, username="", db=None):
        """Store only the minimum username-to-UID hint used by private selectors.

        Args:
            uid: Telegram numeric identity.
            username: Optional current public username.
            db: Optional transaction.
        """
        if not str(uid).isascii() or not str(uid).isdigit():
            return
        (db or self.db).execute(
            "INSERT INTO user_labels(uid,username) VALUES(?,?) "
            "ON CONFLICT(uid) DO UPDATE SET username=excluded.username "
            "WHERE excluded.username<>''",
            (str(uid), str(username or "").lower()),
        )

    def credit(self, db, op, uid, delta, reason, chat=None):
        """Apply an exactly-once integer movement in the caller's transaction.

        Args:
            db: Active transaction.
            op: Unique business operation.
            uid: Telegram numeric user identifier.
            delta: Signed whole points.
            reason: Fixed business reason or administrator explanation.
            chat: Explicit group wallet; mandatory after the one-time migration.

        Returns:
            Whether a new movement was committed.
        """
        uid = str(uid)
        if type(delta) is not int or abs(delta) > MAX_POINTS:
            raise Rejected("积分数值无效")
        if self.get("group_points_enabled", False, db):
            if not chat or not str(chat).startswith("-") or not str(chat)[1:].isdigit():
                raise Rejected("积分按群独立，请指定群后操作")
            chat = str(chat)
            prior = db.execute(
                "SELECT uid,delta,reason FROM group_ledger WHERE chat=? AND op=?",
                (chat, op),
            ).fetchone()
            if prior:
                if tuple(prior) != (uid, delta, reason):
                    raise Rejected("操作冲突，请核查流水")
                return False
            db.execute(
                "INSERT OR IGNORE INTO group_wallets(chat,uid,balance) VALUES(?,?,0)",
                (chat, uid),
            )
            balance = db.execute(
                "SELECT balance FROM group_wallets WHERE chat=? AND uid=?", (chat, uid)
            ).fetchone()[0]
            if not 0 <= balance + delta <= MAX_POINTS:
                raise Rejected("本群积分不足或超出余额上限")
            db.execute(
                "UPDATE group_wallets SET balance=balance+? WHERE chat=? AND uid=?",
                (delta, chat, uid),
            )
            db.execute(
                "INSERT INTO group_ledger(chat,op,uid,delta,reason,at) VALUES(?,?,?,?,?,?)",
                (chat, op, uid, delta, reason, self.clock()),
            )
            return True
        prior = db.execute(
            "SELECT uid,delta,reason FROM ledger WHERE op=?", (op,)
        ).fetchone()
        if prior:
            if tuple(prior) != (uid, delta, reason):
                raise Rejected("操作冲突，请核查流水")
            return False
        db.execute("INSERT OR IGNORE INTO wallets(uid,balance) VALUES(?,0)", (uid,))
        balance = db.execute(
            "SELECT balance FROM wallets WHERE uid=?", (uid,)
        ).fetchone()[0]
        if not 0 <= balance + delta <= MAX_POINTS:
            raise Rejected("积分不足或超出余额上限")
        db.execute("UPDATE wallets SET balance=balance+? WHERE uid=?", (delta, uid))
        db.execute(
            "INSERT INTO ledger(op,uid,delta,reason,at) VALUES(?,?,?,?,?)",
            (op, uid, delta, reason, self.clock()),
        )
        return True

    def balance(self, uid, chat=None):
        if self.get("group_points_enabled", False):
            if not chat:
                raise Rejected("积分按群独立，请选择群后查询")
            row = self.db.execute(
                "SELECT balance FROM group_wallets WHERE chat=? AND uid=?",
                (str(chat), str(uid)),
            ).fetchone()
            return row[0] if row else 0
        row = self.db.execute(
            "SELECT balance FROM wallets WHERE uid=?", (str(uid),)
        ).fetchone()
        return row[0] if row else 0

    def credit_award(self, db, op, uid, amount, reason, chat=None):
        """Post a committed award/refund, or preserve the full debt in the same transaction.

        Args:
            db: The caller's settlement transaction.
            op: Original ledger identity.
            uid: Beneficiary.
            amount: Nonnegative, whole points owed.
            reason: Immutable business reason.
            chat: Wallet of the original accepted wager.

        Returns:
            True if posted (including an already posted identical operation).
        """
        scoped = self.get("group_points_enabled", False, db)
        wallet = str(chat or "") if scoped else ""
        uid = str(uid)
        if type(amount) is not int or not 0 <= amount <= MAX_POINTS:
            raise Rejected("积分数值无效")
        if scoped and (not wallet.startswith("-") or not wallet[1:].isdigit()):
            raise Rejected("积分按群独立，请指定群后操作")
        prior = db.execute(
            "SELECT uid,amount,reason,posted FROM points_due WHERE chat=? AND op=?",
            (wallet, op),
        ).fetchone()
        if prior:
            if tuple(prior)[:3] != (uid, amount, reason):
                raise Rejected("操作冲突，请核查待入账积分")
            return prior["posted"] is not None
        applied = db.execute(
            "SELECT uid,delta,reason FROM group_ledger WHERE chat=? AND op=?"
            if scoped
            else "SELECT uid,delta,reason FROM ledger WHERE op=?",
            (wallet, op) if scoped else (op,),
        ).fetchone()
        if applied:
            if tuple(applied) != (uid, amount, reason):
                raise Rejected("操作冲突，请核查流水")
            return True
        if amount and (
            self.balance(uid, wallet) + amount > MAX_POINTS
            or db.execute(
                "SELECT 1 FROM points_due WHERE chat=? AND uid=? AND posted IS NULL LIMIT 1",
                (wallet, uid),
            ).fetchone()
        ):
            db.execute(
                "INSERT INTO points_due(chat,op,uid,amount,reason,created) VALUES(?,?,?,?,?,?)",
                (wallet, op, uid, amount, reason, self.clock()),
            )
            return False
        self.credit(db, op, uid, amount, reason, chat=chat)
        return True

    def pending_award(self, chat, op):
        """Read the unpaid part of one immutable ledger operation.

        Args:
            chat: Wallet of the original operation.
            op: Original ledger identity.

        Returns:
            Whole points still awaiting posting.
        """
        wallet = str(chat) if self.get("group_points_enabled", False) else ""
        row = self.db.execute(
            "SELECT amount FROM points_due WHERE chat=? AND op=? AND posted IS NULL",
            (wallet, op),
        ).fetchone()
        return row[0] if row else 0

    def award_text(self, chat, op, amount):
        """Format one return without describing queued points as wallet credit."""
        pending = self.pending_award(chat, op)
        if pending:
            return f"应返{amount} · 已到账{amount - pending} · 待入账{pending}"
        return f"返还{amount}"

    def post_due_awards(self):
        """Apply a bounded batch of payable wallet heads without crossing groups."""
        scoped = self.get("group_points_enabled", False)
        wallet_join = (
            "group_wallets w ON (w.chat,w.uid)=(d.chat,d.uid) WHERE d.chat<>''"
            if scoped
            else "wallets w ON w.uid=d.uid WHERE d.chat=''"
        )
        rows = self.db.execute(
            f"SELECT d.* FROM points_due d LEFT JOIN {wallet_join} "
            "AND d.posted IS NULL AND d.next<=? AND coalesce(w.balance,0)+d.amount<=? "
            "AND d.id=(SELECT min(p.id) FROM points_due p WHERE (p.chat,p.uid)=(d.chat,d.uid) "
            "AND p.posted IS NULL) ORDER BY d.id LIMIT 64",
            (self.clock(), MAX_POINTS),
        ).fetchall()
        for row in rows:
            try:
                with self.tx() as db:
                    self.credit(
                        db,
                        row["op"],
                        row["uid"],
                        row["amount"],
                        row["reason"],
                        chat=row["chat"] or None,
                    )
                    db.execute(
                        "UPDATE points_due SET posted=?,error='' WHERE id=? AND posted IS NULL",
                        (self.clock(), row["id"]),
                    )
            except (Rejected, sqlite3.IntegrityError) as exc:
                self.db.execute(
                    "UPDATE points_due SET next=?,error=? WHERE id=? AND posted IS NULL",
                    (self.clock() + 60, type(exc).__name__, row["id"]),
                )

    def callback(self, uid, chat, payload):
        from .group_authority import stamp

        token = secrets.token_urlsafe(16)
        self.db.execute(
            "INSERT INTO callbacks(token,uid,chat,payload,expires) VALUES(?,?,?,?,?)",
            (
                token,
                str(uid),
                str(chat),
                encode(stamp(self, uid, payload)),
                self.clock() + 600,
            ),
        )
        return "sb:" + token

    def resolve(self, token, uid, chat):
        row = self.db.execute(
            "SELECT * FROM callbacks WHERE token=?", (token,)
        ).fetchone()
        if (
            not row
            or row["uid"] != str(uid)
            or row["chat"] != str(chat)
            or row["expires"] <= self.clock()
        ):
            raise Rejected("按钮已过期或不属于当前会话，请重新打开菜单")
        from .group_authority import unstamped

        return unstamped(self, json.loads(row["payload"]))

    def consume(self, token):
        with self.tx() as db:
            changed = db.execute(
                "UPDATE callbacks SET used=1 WHERE token=? AND used=0 AND expires>?",
                (token, self.clock()),
            ).rowcount
            if not changed:
                raise Rejected("此确认已使用，请查询订单或流水；需要新操作请重新预览")

    def dialog(self, uid, payload=None):
        if payload is not None:
            from .group_authority import stamp

            self.db.execute(
                "INSERT INTO dialogs(uid,payload,expires) VALUES(?,?,?) ON CONFLICT(uid) DO UPDATE SET payload=excluded.payload,expires=excluded.expires",
                (str(uid), encode(stamp(self, uid, payload)), self.clock() + 600),
            )
            return None
        row = self.db.execute(
            "SELECT payload,expires FROM dialogs WHERE uid=?", (str(uid),)
        ).fetchone()
        if not row or row[1] <= self.clock():
            return None
        from .group_authority import unstamped

        try:
            return unstamped(self, json.loads(row[0]))
        except Rejected:
            self.clear_dialog(uid)
            return None

    def clear_dialog(self, uid):
        self.db.execute("DELETE FROM dialogs WHERE uid=?", (str(uid),))

    def close(self):
        self.db.close()
