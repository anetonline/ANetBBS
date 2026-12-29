# anetbbs/models.py
"""
Database models for ANetBBS
Supports both SQLite (development) and PostgreSQL (production)
"""
from datetime import datetime
import secrets
from flask_sqlalchemy import SQLAlchemy
from flask_login import UserMixin
from sqlalchemy import event, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import object_session
from werkzeug.security import generate_password_hash, check_password_hash
from flask_sqlalchemy.query import Query as _FlaskQuery
from sqlalchemy.orm import Query as _OrmQuery

# Query.get() is legacy in SQLAlchemy 2, which warns on every call. The
# warning's stack walk alone was about 5% of the terminal server's CPU
# under load (this codebase has 200+ Model.query.get() calls). The
# decorator keeps the original method as __wrapped__; calling it does
# exactly what Query.get() does, minus the warning.
_QUERY_GET = getattr(_OrmQuery.get, '__wrapped__', None)


class _Query(_FlaskQuery):
    if _QUERY_GET is not None:
        def get(self, ident):
            return _QUERY_GET(self, ident)


db = SQLAlchemy(query_class=_Query)


@event.listens_for(Engine, "connect")
def _sqlite_pragmas(dbapi_connection, connection_record):
    """Every ANetBBS process (web, terminal, MRC bridge, finger, binkp --
    5 separate OS processes today, 5 separate containers under Docker)
    opens its own engine against the SAME SQLite file. This has always
    "worked" on bare metal purely because they share one OS user and one
    local filesystem -- there was never any WAL mode or busy-timeout
    tuning, just SQLAlchemy/pysqlite's untuned defaults. WAL mode +
    a real busy timeout meaningfully reduces "database is locked" risk
    from concurrent writers (web + terminal + binkp all write), and
    costs nothing on a single-process/single-user dev setup either.
    This is an Engine-class-level hook, so it fires for every engine any
    process creates -- no per-service wiring needed.
    """
    if type(dbapi_connection).__module__.startswith("sqlite3"):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=15000")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()


@event.listens_for(Engine, "checkin")
def _restore_echomail_sqlite_synchronous(dbapi_connection, connection_record):
    previous = connection_record.info.pop("echomail_previous_synchronous", None)
    if dbapi_connection is not None and previous is not None:
        dbapi_connection.execute(f"PRAGMA main.synchronous={previous}").close()


def _default_hub_identity_id():
    """Column default for hub_identity_id FKs (see HubIdentity below) --
    resolves to the install's default hub identity at flush time. This
    means every existing call site that constructs an EchomailNetwork,
    BinkPNode, QWKNode, NetworkJoinConfig, or NetworkJoinRequest directly
    (admin routes, terminal QWK approval, seed data, tests) needs no
    changes -- new rows land on the default identity automatically.
    Rows that predate the hub_identity_id column are backfilled
    separately, once, in web_app.py's _lightweight_migrate() (a bare
    ALTER TABLE ADD COLUMN always gives existing rows a literal NULL
    regardless of this default -- it only governs new INSERTs).
    """
    row = HubIdentity.query.filter_by(is_default=True).first()
    return row.id if row else None


class Theme(db.Model):
    """User interface theme model"""
    __tablename__ = 'themes'
    
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(50), unique=True, nullable=False)
    display_name = db.Column(db.String(100), nullable=False)
    description = db.Column(db.Text)
    css_variables = db.Column(db.Text, nullable=False)
    is_default = db.Column(db.Boolean, default=False)
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class User(UserMixin, db.Model):
    """User model for authentication and profiles"""
    __tablename__ = 'users'
    
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False, index=True)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    # NULL preserves pre-upgrade cookies until the first password change.
    # A random generation also revokes remember cookies and terminal logins.
    auth_version = db.Column(db.String(64), nullable=True)
    # Server-side security-question lockout (audit M-1). The per-session
    # counter alone could be reset by replaying the cookie or starting a
    # new /forgot, so wrong answers are also counted on the account.
    sq_failed_count = db.Column(db.Integer, nullable=True)
    sq_locked_until = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    last_login = db.Column(db.DateTime)
    login_count = db.Column(db.Integer, default=0)
    is_active = db.Column(db.Boolean, default=True)
    is_admin = db.Column(db.Boolean, default=False)
    display_name = db.Column(db.String(100))
    bio = db.Column(db.Text)
    location = db.Column(db.String(100))
    website = db.Column(db.String(255))
    avatar_url = db.Column(db.String(500))
    avatar_upload = db.Column(db.String(255))
    signature = db.Column(db.Text)
    tagline = db.Column(db.String(160))           # message footer rotator
    date_of_birth = db.Column(db.Date)
    show_email = db.Column(db.Boolean, default=False)
    theme_id = db.Column(db.Integer, db.ForeignKey('themes.id'), nullable=True)
    # Which screen edge a movable-rail theme's nav docks to --
    # 'left'/'top'/'right'/'bottom'. Only Command Deck reads this today
    # (anetbbs/static/css/command_deck_theme.css); inert for every
    # other theme. Per-user, not per-theme-row, same reasoning as
    # theme_id itself being per-user rather than needing 4 separate
    # "Command Deck (top)"-style duplicate Theme rows.
    nav_position = db.Column(db.String(10), nullable=False, default='left')
    # JSON-encoded {kind: bool} map. Missing key = default-on.
    notify_prefs = db.Column(db.Text)
    # Mystic/Synchronet-style numeric access level (0-255). admin gets 100+.
    # Lets sysop create tiers: e.g. 10=newuser, 20=verified, 50=power, 100=sysop.
    access_level = db.Column(db.Integer, default=10, index=True)
    # ANSI codepage preference: 'cp437' (DOS classic) or 'utf8'.
    codepage = db.Column(db.String(8), default='cp437')
    # Preferred language code (ISO-639-1) for menu translations: en/es/fr/...
    language = db.Column(db.String(8), default='en')
    # Sixel graphics capability override: 'auto' (DA1-detect, default),
    # 'forced_on' (assume support -- e.g. Windows Terminal over SSH,
    # which supports sixel but doesn't self-report via DA1), or
    # 'forced_off' (never use it, even if detected).
    sixel_mode = db.Column(db.String(10), default='auto')
    # Terminal cursor style: 'default' (unchanged client behavior),
    # 'steady' (DECSCUSR non-blinking cursor -- accessibility request,
    # real operator report: a blinking cursor makes iOS/macOS zoom's "follow
    # keyboard focus" repeatedly recenter the screen, fighting anyone
    # trying to look elsewhere), or 'spinning' (Synchronet-style
    # rotating |/-\ glyph while genuinely idle waiting for input --
    # confirmed via Synchronet's own BAJA docs that K_SPIN is a mode
    # flag on the input-read call itself, not a separate background
    # task, so it's implemented the same way here).
    cursor_style = db.Column(db.String(10), default='default')
    # Real name for echomail/netmail posting -- some FTN networks/areas
    # have a policy requiring the poster's real name rather than their
    # handle. Nullable/blank by default; a user with no real name set
    # can still post anywhere that doesn't specifically require one.
    real_name = db.Column(db.String(100), nullable=True)
    # Default name to use when posting somewhere that does NOT require
    # a real name: 'handle' (display_name/username, the existing
    # default behavior) or 'real_name' (use real_name if set, falls
    # back to handle if not). Areas/networks that DO require a real
    # name always use it regardless of this preference.
    echomail_name_pref = db.Column(db.String(10), default='handle')
    # Login-time "scan for new messages" preference, classic-BBS-style
    # tri-state: 'ask' (prompt "Scan for new messages? [Y/n]" each login,
    # the stock default), 'auto' (always show it, no prompt), or 'off'
    # (never show it). Only affects the terminal (telnet/SSH/rlogin)
    # login flow -- the web UI already surfaces new mail/PMs/notifications
    # as live always-on badges, so it has no equivalent prompt to gate.
    # NULL (pre-migration rows, added via web_app.py's generic
    # nullable-no-default auto-sweep rather than an explicit _ensure_column
    # call) is treated as 'ask' at every read site, matching this
    # column's own Python-level default rather than a SQL one.
    msg_scan_pref = db.Column(db.String(10), default='ask')
    # New User Verification — sysop approves before user can log in
    # (only enforced when NUV_ENABLED config flag is set).
    is_verified = db.Column(db.Boolean, default=True, index=True)
    # Sysop account lock (admin.py's lock_user()/edit_user() toggle this).
    # Real bug found in a full access-control audit: this column never
    # existed -- every read went through getattr(user, 'is_locked', False)
    # (a defensive pattern that silently masked the missing column), and
    # every write (admin.py:2028/2258) was setting a plain, never-persisted
    # Python attribute. The "Lock User" admin feature has never actually
    # locked anyone out, on the web OR the terminal.
    is_locked = db.Column(db.Boolean, default=False, nullable=False, index=True)
    # Excludes this user from the public /watch live activity page (no
    # login required to view it) -- distinct from is_hidden-style content
    # moderation flags elsewhere in this file. /who already shows the same
    # presence data, but only to other logged-in BBS users; /watch is the
    # first place that data is shown to the anonymous public internet, so
    # it gets its own opt-out rather than reusing/overloading another flag.
    public_watch_optout = db.Column(db.Boolean, default=False, nullable=False)
    # Sysop-set: keep this account out of every Last Callers display and
    # relay (local terminal/web lists, the admin dashboard and Pulse
    # widgets, the ANET_LASTCALLERS InterBBS relay, and fsxNet IBLC).
    # Meant for bots and service accounts that log in and out all day.
    # The login is still written to CallerLog and shows in the sysop's
    # caller-log/audit views; only the "last callers" lists skip it.
    hide_from_last_callers = db.Column(db.Boolean, default=False, nullable=False)
    # The user clicked their emailed verification link. Kept apart from
    # is_verified (which also means "sysop approved" under NUV) so that,
    # with both gates on, verifying the email no longer skips approval.
    email_verified = db.Column(db.Boolean, default=False, nullable=False)
    # Internet Mail opt-in: `<email_local_part>@<MailConfig.domain>` lands
    # in this user's InternetMail inbox. Gated separately by
    # MailConfig.enabled (whole feature on/off) and MailConfig.min_access_level
    # (this user's access_level must meet it to self-enable, same numeric
    # min-access convention BbsMenuItem.min_access already uses) -- this
    # column alone doesn't imply the feature is reachable.
    email_enabled = db.Column(db.Boolean, default=False, index=True)
    # Explicit mailbox local-part override; falls back to a slugified
    # username when blank (see anetbbs/mail/_slug_local_part()). Must be
    # unique among email_enabled=True rows -- enforced at save time, not
    # by a DB-level unique constraint, since it's only meaningful while
    # email_enabled is True (two disabled users having the same blank/old
    # value is harmless).
    email_local_part = db.Column(db.String(64), index=True)

    # Relationships
    posts = db.relationship('Post', backref='author', lazy='dynamic', cascade='all, delete-orphan')
    messages = db.relationship('Message', backref='author', lazy='dynamic', cascade='all, delete-orphan')
    theme = db.relationship('Theme', backref='theme_users', lazy=True, foreign_keys=[theme_id])
    
    def set_password(self, password):
        """Hash and set user password (changing it rotates auth_version)."""
        if self.password_hash:
            self.auth_version = secrets.token_urlsafe(32)
        self.password_hash = generate_password_hash(password)

    def cancel_emailed_links(self):
        """Void unused password-reset and verification links. Called when
        the email address changes, so a link sent to the old address
        stops working (audit after v1.1.95)."""
        now = datetime.utcnow()
        for model in (PasswordResetToken, EmailVerifyToken):
            model.query.filter(model.user_id == self.id,
                               model.used_at.is_(None)).update(
                {'used_at': now}, synchronize_session=False)

    def ensure_auth_version(self):
        """Give a new account its revocable session generation (audit M-6).
        Account-creation paths call this. Existing accounts keep NULL until
        their first password change, lock or deactivation, so upgrading
        doesn't log everyone out."""
        if not self.auth_version:
            self.auth_version = secrets.token_urlsafe(32)

    def revoke_sessions(self):
        """Invalidate every web session and remember cookie for this
        account (and FTP/Socket.IO sessions, which recheck it)."""
        self.auth_version = secrets.token_urlsafe(32)

    def get_id(self):
        """Bind Flask-Login cookies to the current authentication generation."""
        if self.auth_version:
            return f'{self.id}:{self.auth_version}'
        return str(self.id)
    
    def check_password(self, password):
        """Verify user password"""
        return check_password_hash(self.password_hash, password)
    
    def update_login(self):
        """Update login timestamp and count.
        Null-safe — if login_count is NULL (legacy rows), treats it as 0."""
        self.last_login = datetime.utcnow()
        self.login_count = (self.login_count or 0) + 1
        db.session.commit()
    
    def __repr__(self):
        return f'<User {self.username}>'




# Audit M-6: deactivating or locking an account revokes its sessions. The
# old value is often "not loaded" (attributes expire after a commit), so
# revoke unless it is known to be unchanged.
@event.listens_for(User.is_active, 'set')
def _revoke_sessions_on_deactivate(target, value, oldvalue, _initiator):
    if value is False and oldvalue is not False:
        target.auth_version = secrets.token_urlsafe(32)


@event.listens_for(User.is_locked, 'set')
def _revoke_sessions_on_lock(target, value, oldvalue, _initiator):
    if value is True and oldvalue is not True:
        target.auth_version = secrets.token_urlsafe(32)

class Board(db.Model):
    """Message board/forum model"""
    __tablename__ = 'boards'
    
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), unique=True, nullable=False)
    description = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    is_active = db.Column(db.Boolean, default=True)
    order = db.Column(db.Integer, default=0)
    # Optional ANSI banner rendered at top of the board's index page.
    # Stored as the rendered escape-coded string (same format as ansi_text
    # on AnsiArt). Sysop can paste output of `Download .ans`.
    ansi_banner = db.Column(db.Text)
    # Sub-conference / category — group related boards. e.g. "General",
    # "Tech", "FidoNet". Boards in the same category are listed together.
    category = db.Column(db.String(80), default='', index=True)
    # Minimum user access_level required to read this board (0=public, 10=registered).
    min_access_level = db.Column(db.Integer, default=10)
    # Minimum user access_level required to post to this board (0=all, 10=registered).
    # NULL means "same as min_access_level".
    min_write_level = db.Column(db.Integer, nullable=True, default=None)

    # Relationships
    posts = db.relationship('Post', backref='board', lazy='dynamic', cascade='all, delete-orphan')
    
    def __repr__(self):
        return f'<Board {self.name}>'


class Post(db.Model):
    """Message board post/thread model"""
    __tablename__ = 'posts'
    
    id = db.Column(db.Integer, primary_key=True)
    board_id = db.Column(db.Integer, db.ForeignKey('boards.id'), nullable=False, index=True)
    author_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    parent_id = db.Column(db.Integer, db.ForeignKey('posts.id'), index=True)
    
    subject = db.Column(db.String(200), nullable=False)
    content = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    is_pinned = db.Column(db.Boolean, default=False, index=True)
    is_locked = db.Column(db.Boolean, default=False)

    # Relationships
    replies = db.relationship('Post', backref=db.backref('parent', remote_side=[id]),
                            lazy='dynamic', cascade='all, delete-orphan')
    
    def __repr__(self):
        return f'<Post {self.subject}>'


class Message(db.Model):
    """Bulletin/announcement model"""
    __tablename__ = 'messages'
    
    id = db.Column(db.Integer, primary_key=True)
    author_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    title = db.Column(db.String(200), nullable=False)
    content = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    expires_at = db.Column(db.DateTime)
    is_pinned = db.Column(db.Boolean, default=False)
    
    def __repr__(self):
        return f'<Message {self.title}>'


class ChatMessage(db.Model):
    """Chat message history model"""
    __tablename__ = 'chat_messages'
    
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    username = db.Column(db.String(80), nullable=False)
    message = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    
    # Relationship
    user = db.relationship('User', backref='chat_messages', lazy=True)
    
    def __repr__(self):
        return f'<ChatMessage from {self.username}>'


class GameCategory(db.Model):
    """Sysop-managed door/game categories (e.g. Space, RPG, Strategy)."""
    __tablename__ = 'game_categories'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), nullable=False)
    slug = db.Column(db.String(80), unique=True, nullable=False)
    sort_order = db.Column(db.Integer, default=0)
    # Off by default (existing single-screen flat-list-with-headers
    # behavior, unchanged). When on, the door menu shows this category
    # as a single selectable line instead of expanding its games inline
    # -- picking it opens a second-level menu listing just this
    # category's games. Lets a sysop with a lot of doors split them into
    # picked sections (e.g. "Synchronet Doors") without forcing every
    # install into a deeper menu tree.
    as_submenu = db.Column(db.Boolean, nullable=False, default=False)

    def __repr__(self):
        return f'<GameCategory {self.name}>'


class Game(db.Model):
    """Game model for the Game Center"""
    __tablename__ = 'games'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    slug = db.Column(db.String(100), unique=True, nullable=False)
    description = db.Column(db.Text)
    category = db.Column(db.String(50), default='other')
    min_access_level = db.Column(db.Integer, default=0)

    # Game type determines how it's launched
    # Types: 'door_dos', 'door_dosemu', 'door_dos_browser', 'door_native',
    #        'door_mystic', 'door_mystic_mps', 'door_synchronet',
    #        'door_rlogin', 'door_telnet', 'builtin_web'
    game_type = db.Column(db.String(20), nullable=False)

    # Door game settings
    executable_path = db.Column(db.String(500))
    working_directory = db.Column(db.String(500))
    command_line_args = db.Column(db.String(500))
    drop_file_type = db.Column(db.String(20))
    drop_file_path = db.Column(db.String(500))
    use_dosbox = db.Column(db.Boolean, default=False)
    needs_fossil_driver = db.Column(db.Boolean, default=False)
    # On by default -- most doors legitimately should be auto-aborted
    # after a stretch of zero activity (an abandoned/hung session
    # tying up a node forever otherwise). A sysop opts specific games
    # OUT of it -- chat-type doors (MRC clients, IRC bridges, etc.)
    # where sitting idle reading/waiting for other people is the
    # entire point, not a hang. See games/door_runner.py's
    # play_door_game_telnet() for the actual enforcement this gates.
    idle_timeout_enabled = db.Column(db.Boolean, default=True, nullable=False)

    # door_rlogin only: Synchronet-style BBS tag (e.g. "ANET") the remote
    # game server uses to namespace inbound users by source BBS. Kept as
    # its own field rather than folded into command_line_args because the
    # real wire value needs a literal space ("username -s-TAG") and
    # command_line_args is whitespace-split into USER_TEMPLATE/PASSWORD/
    # [TERMINAL] *before* template expansion, so a space inside the
    # template field would silently break the split.
    rlogin_bbs_tag = db.Column(db.String(20))

    # Mystic BBS Python game settings
    mystic_script_path = db.Column(db.String(500))

    # Synchronet JS game settings
    synchronet_script_path = db.Column(db.String(500))
    synchronet_exec_dir = db.Column(db.String(500))
    # Real echomail area this door's InterBBS MsgBase score-sharing (e.g.
    # Minesweeper's "syncdata" area, networked via DOVE-Net/FidoNet) reads
    # from and posts to -- optional, only meaningful for door_synchronet
    # games that actually call new MsgBase(...). NULL means the feature
    # is off (door_runner.py only writes the door's own modopts.ini
    # sub= override when this is set). See anetbbs/games/msgbase_bridge.py.
    msgbase_area_id = db.Column(db.Integer, db.ForeignKey('echo_areas.id'), nullable=True)

    # Web game settings
    web_game_module = db.Column(db.String(100))
    web_game_url = db.Column(db.String(500))

    # General settings
    max_nodes = db.Column(db.Integer, default=1)
    is_active = db.Column(db.Boolean, default=True)
    is_multiplayer = db.Column(db.Boolean, default=False)
    play_count = db.Column(db.Integer, default=0)
    icon = db.Column(db.String(50))

    # Per-front-end availability -- most game types only exist on one
    # front end anyway (is_active is the only switch that matters for
    # them), but a few (currently: the ebook reader) have a real,
    # independent implementation on both web and terminal, so a sysop
    # may want e.g. terminal-only with the web version turned off.
    # Both default True so every existing game keeps working exactly as
    # before with no config changes required.
    web_enabled = db.Column(db.Boolean, default=True)
    terminal_enabled = db.Column(db.Boolean, default=True)
    # Lets an anonymous, no-login visitor open /<slug>/play directly --
    # off by default, and only meaningful for a game that genuinely needs
    # no server-side account state to run (a stateless client-side
    # arcade game). Deliberately NOT auto-enabled for anything using
    # WebGameWallet (real per-user virtual currency) or persistent
    # per-user save state (Meadowlark Valley, DarkForces, the ebook
    # reader) -- an anonymous "account" has nowhere to keep that. Score
    # submission (submit_score()) still requires a real login regardless
    # of this flag, so guest play never pollutes the leaderboard.
    guest_playable = db.Column(db.Boolean, default=False, nullable=False)
    sort_order = db.Column(db.Integer, default=0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    # InterBBS score sharing (anetbbs/echomail/interbbs_sync.py): opt-in
    # per game, defaults on so the feature works day one once the
    # install-wide GAMES_INTERBBS_ENABLED switch is flipped. A sysop can
    # turn off relaying for one specific game without disabling the
    # whole feature.
    share_scores_interbbs = db.Column(db.Boolean, default=True)

    # Relationships
    sessions = db.relationship('GameSession', backref='game', lazy='dynamic')
    scores = db.relationship('GameScore', backref='game', lazy='dynamic')

    def __repr__(self):
        return f'<Game {self.name}>'


class GameSession(db.Model):
    """Active game session tracking"""
    __tablename__ = 'game_sessions'

    id = db.Column(db.Integer, primary_key=True)
    game_id = db.Column(db.Integer, db.ForeignKey('games.id'), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    node_number = db.Column(db.Integer, nullable=False)
    started_at = db.Column(db.DateTime, default=datetime.utcnow)
    ended_at = db.Column(db.DateTime)
    status = db.Column(db.String(20), default='active')  # active, completed, crashed, timeout
    pid = db.Column(db.Integer)

    user = db.relationship('User', backref='game_sessions')

    # Real gap found in a security/performance audit: (game_id, status)
    # is queried together on the hottest path in this table --
    # games/node_manager.py's get_occupied_nodes() runs
    # `filter_by(game_id=..., status='active')` on EVERY door-game
    # launch attempt (node allocation), and web/games.py's per-game
    # detail page filters the same pair for its "active sessions" list
    # -- with neither column indexed, both did a full-table scan of
    # every game session this install has EVER recorded (this table has
    # no pruning/archival; sessions accumulate forever). game_id first
    # so a plain `filter_by(game_id=...)` (used elsewhere) still uses
    # the index via its leftmost column.
    __table_args__ = (
        db.Index('ix_game_sessions_game_id_status', 'game_id', 'status'),
    )

    def __repr__(self):
        return f'<GameSession {self.id} game={self.game_id} user={self.user_id}>'


class GameScore(db.Model):
    """Game high score / leaderboard entry"""
    __tablename__ = 'game_scores'

    id = db.Column(db.Integer, primary_key=True)
    # Real gap found in a security/performance audit: web/games.py's
    # /games/scoreboard route (a cross-game leaderboard) loops over
    # EVERY active game and runs `filter_by(game_id=g.id)
    # .order_by(score.desc()).limit(10)` for each one, every request --
    # an unindexed full-table scan of game_scores per game, on every
    # page view. Same pattern also hit directly on the single-game
    # detail page (web/games.py) and the InterBBS-score social-post
    # picker (features/social_queue.py).
    game_id = db.Column(db.Integer, db.ForeignKey('games.id'), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    score = db.Column(db.Integer, default=0)
    details = db.Column(db.Text)  # JSON with extra score data
    achieved_at = db.Column(db.DateTime, default=datetime.utcnow)

    # InterBBS score sharing (anetbbs/echomail/interbbs_sync.py): NULL =
    # earned locally on this install. Non-NULL = imported from another
    # ANetBBS system over echomail -- origin_bbs is the sending system's
    # name, remote_msg_id is the source EchomailMessage.msg_id (dedup
    # key, and the load-bearing check that prevents this score from
    # ever being relayed back out again, which would bounce forever).
    #
    # user_id is a hard NOT NULL FK (unlike WallPost.username, a plain
    # string) -- imported rows point at a lazily-created ghost User
    # (username='__interbbs_import__', is_active=False) rather than
    # loosening the column, since SQLite can't relax an existing NOT
    # NULL via ALTER TABLE and this codebase's migration helper only
    # ever adds columns. The real remote player name lives in
    # remote_username instead; display_username below picks the right
    # one so callers never need their own fallback logic.
    origin_bbs = db.Column(db.String(100), nullable=True)
    remote_msg_id = db.Column(db.String(100), nullable=True, index=True, unique=True)
    remote_username = db.Column(db.String(100), nullable=True)

    user = db.relationship('User', backref='game_scores')

    @property
    def display_username(self):
        """Real username, or remote_username if this is an imported row."""
        if self.origin_bbs is not None and self.remote_username:
            return self.remote_username
        return self.user.username if self.user else self.remote_username

    def __repr__(self):
        return f'<GameScore {self.score} game={self.game_id} user={self.user_id}>'


class WebGameWallet(db.Model):
    """Persistent casino wallet — balance persists across sessions, resets each ISO week (Monday)."""
    __tablename__ = 'web_game_wallets'
    __table_args__ = (db.UniqueConstraint('user_id', 'game_slug', name='uq_wgw_user_slug'),)

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    game_slug = db.Column(db.String(50), nullable=False)
    balance = db.Column(db.Integer, nullable=False, default=0)
    peak_balance = db.Column(db.Integer, nullable=False, default=0)
    starting_balance = db.Column(db.Integer, nullable=False, default=500)
    week_start = db.Column(db.String(10), nullable=False)  # 'YYYY-MM-DD' of ISO week Monday
    last_active = db.Column(db.DateTime, default=datetime.utcnow)

    user = db.relationship('User', backref='game_wallets')

    def __repr__(self):
        return f'<WebGameWallet {self.game_slug} user={self.user_id} balance={self.balance}>'


class UserSession(db.Model):
    """Active user session tracking for online presence.

    One row per CONNECTION, not per user -- a user logged in via the
    web AND SSH at once (or two browsers/tabs) gets one row each,
    identified by session_key. user_id used to be unique=True (one row
    per user, self-overwriting on every new connection); a real bug
    found live (Jerry logged in via web + SSH simultaneously, "who's
    online" only ever showed the web connection) traced to that
    constraint -- the second connection's presence write found and
    overwrote the first's row instead of getting its own. See
    core/presence.py::SessionPresence and web_app.py::track_user_session()
    for the two writers, and events/handlers.py::cleanup_stale_sessions
    for the backstop that now bounds this table's growth (removing the
    unique constraint means rows are no longer implicitly capped at one
    per user)."""
    __tablename__ = 'user_sessions'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    # Per-connection identity (a random token, not tied to user_id) --
    # lets each writer find/update ITS OWN row across repeated calls
    # instead of "the" row for this user. Terminal: a fresh uuid4 per
    # SessionPresence instance. Web: stashed in the signed Flask session
    # cookie so it survives across requests within one browser session.
    session_key = db.Column(db.String(64), nullable=True, index=True)
    # Indexed: web_app.py's inject_online_count() context processor runs
    # a `last_seen >= five_min_ago` range query on EVERY page view, from
    # every visitor, site-wide -- an unindexed full-table scan on that
    # hot a path is worth avoiding even though this table is small.
    last_seen = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    ip_address = db.Column(db.String(45))
    user_agent = db.Column(db.String(255))
    page = db.Column(db.String(255))
    # Sysop kick flag for a web session -- mirrors NodeActivity's own
    # kick_requested/kick_reason (see that model's comment). Web has no
    # cookie the server can clear remotely, so HTTP logout is enforced on the
    # NEXT request instead of via a background poll: web_app.py's
    # load_user()/track_user_session() check it on every request and
    # force a logout when set. That means a genuinely idle tab (no more
    # requests at all) stays logged in until it does something -- an
    # inherent limit of cookie-based sessions. Socket.IO separately binds
    # live web channels to session_key and disconnects them even while idle.
    kick_requested = db.Column(db.Boolean, default=False, nullable=False,
                                index=True)
    kick_reason = db.Column(db.String(200))

    # Correlates this presence row back to the CallerLog row the same
    # login created (web/auth.py stashes CallerLog.id in the Flask
    # session as 'caller_log_id', same idiom as presence_session_key
    # above). Added so events/handlers.py::cleanup_stale_sessions can
    # backfill CallerLog.duration_seconds for a web user who never hit
    # /logout (closed the tab, walked away) -- the overwhelmingly
    # common case, and the real reason most web CallerLog rows showed
    # 0 seconds: duration_seconds was previously only ever written by
    # the explicit /logout route, with no fallback for a connection
    # that just goes quiet. Nullable: terminal sessions' own
    # SessionPresence (core/presence.py) doesn't set this -- they
    # already get duration_seconds written unconditionally in
    # core/session.py's finally: block regardless of how the
    # connection ends, so they don't need this backstop.
    caller_log_id = db.Column(db.Integer, db.ForeignKey('caller_log.id'),
                              nullable=True, index=True)

    # Cascade-delete this user's session row(s) when the user is
    # deleted. Without this, SQLAlchemy defaults to "set FK to NULL" on
    # user delete -- but user_id is NOT NULL, so the parent delete
    # blows up with `IntegrityError: NOT NULL constraint failed:
    # user_sessions.user_id`. Plural/list relationship (not
    # uselist=False) since a user can now have more than one row; never
    # read anywhere in the codebase (grepped clean) so renaming from
    # the old singular `session` backref is a safe, zero-call-site change.
    user = db.relationship(
        'User',
        backref=db.backref('sessions', cascade='all, delete-orphan',
                           lazy='dynamic'),
        lazy=True)

    def __repr__(self):
        return f'<UserSession user_id={self.user_id} session_key={self.session_key}>'


class PrivateMessage(db.Model):
    """Private message between users"""
    __tablename__ = 'private_messages'

    id = db.Column(db.Integer, primary_key=True)
    sender_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    recipient_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    subject = db.Column(db.String(200), nullable=False)
    body = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    read_at = db.Column(db.DateTime)
    is_deleted_sender = db.Column(db.Boolean, default=False)
    is_deleted_recipient = db.Column(db.Boolean, default=False)

    sender = db.relationship('User', foreign_keys=[sender_id], backref='sent_messages')
    recipient = db.relationship('User', foreign_keys=[recipient_id], backref='received_messages')

    def __repr__(self):
        return f'<PrivateMessage {self.subject}>'


class InternetMail(db.Model):
    """Real internet email (RFC 5322) sent/received as
    `<local_part>@<MailConfig.domain>`. One row per recipient user --
    a message with 3 local recipients fans out to 3 rows, same shape as
    inbound delivery to any BBS user's own mailbox. ANetBBS binds its own
    SMTP listener directly (anetbbs/mail/smtp_server.py, port 25) rather
    than sitting behind an external MTA -- see docs/19-email.md.

    The `raw` column keeps the full RFC 822 source so a future reader
    can render bit-for-bit what hit the wire; the other columns are
    extracted at receive/send time so the inbox can render without
    re-parsing on every page load.
    """
    __tablename__ = 'internet_mail'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    direction = db.Column(db.String(10), default='inbound', index=True)
    # 'inbound' / 'outbound' / 'quarantine' (reserved for a future
    # self-hosted SPF/DKIM-verification phase -- not populated in v1)
    status = db.Column(db.String(20), default='received', index=True)
    # inbound: received / read -- outbound: sent / failed -- any: quarantine
    from_addr = db.Column(db.String(255), index=True)
    from_name = db.Column(db.String(255))
    to_addr = db.Column(db.String(255), index=True)
    to_name = db.Column(db.String(255))
    cc = db.Column(db.Text)        # comma-joined; not the canonical addr list
    subject = db.Column(db.String(998))   # RFC 5322 line-length limit
    body = db.Column(db.Text)      # extracted plain-text part
    has_html = db.Column(db.Boolean, default=False)
    has_attachments = db.Column(db.Boolean, default=False)
    raw = db.Column(db.LargeBinary)        # full RFC 5322 source
    raw_size = db.Column(db.Integer, default=0)
    # Bytes this row charges against the owner's mailbox quota:
    # len(raw) + UTF-8 len(body), written once at delivery. NULL on rows
    # from before the quota existed -- the usage query computes the same
    # value from the columns for those (anetbbs/mail/limits.py).
    stored_bytes = db.Column(db.BigInteger, nullable=True)
    message_id = db.Column(db.String(255), index=True)
    in_reply_to = db.Column(db.String(255), index=True)
    refs = db.Column(db.Text)              # space-joined Message-IDs
    # Anti-spam / provenance -- left NULL in v1 (no fronting MTA to
    # source these from; self-verification is a flagged future phase).
    spf_result = db.Column(db.String(20))
    dkim_result = db.Column(db.String(20))
    received_via = db.Column(db.String(40), default='smtp')
    # smtp (inbound) / web / ansi / petscii (outbound compose surface)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True, nullable=False)
    read_at = db.Column(db.DateTime)
    sent_at = db.Column(db.DateTime)        # outbound only

    user = db.relationship('User',
                           backref=db.backref('internet_mail', lazy='dynamic',
                                              cascade='all, delete-orphan'))

    def __repr__(self):
        return f'<InternetMail {self.id} {self.direction} {self.from_addr!r} -> {self.to_addr!r}>'


class FileUpload(db.Model):
    """User file upload record"""
    __tablename__ = 'file_uploads'

    id = db.Column(db.Integer, primary_key=True)
    uploader_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    filename = db.Column(db.String(255), nullable=False)
    original_filename = db.Column(db.String(255), nullable=False)
    file_path = db.Column(db.String(500), nullable=False)
    file_size = db.Column(db.Integer, default=0)
    mime_type = db.Column(db.String(100))
    description = db.Column(db.Text)
    download_count = db.Column(db.Integer, default=0)
    is_public = db.Column(db.Boolean, default=True)
    # Optional file area scoping — null means a generic top-level upload.
    file_area_id = db.Column(db.Integer, db.ForeignKey('file_areas.id'),
                             index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    # sha256 hex digest of the file's contents — dupe-check within the
    # same file_area_id scope (anetbbs/features/file_dedup.py). Nullable:
    # rows created before this column existed simply never match.
    content_hash = db.Column(db.String(64), index=True)

    uploader = db.relationship('User', backref='uploads', lazy=True)
    file_area = db.relationship('FileArea')

    def __repr__(self):
        return f'<FileUpload {self.filename}>'


class EchomailNetwork(db.Model):
    """FidoNet-style network configuration"""
    __tablename__ = 'echomail_networks'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    network_type = db.Column(db.String(10), nullable=False)  # 'binkp' or 'qwk'
    description = db.Column(db.Text)

    # BinkP settings
    binkp_host = db.Column(db.String(255))
    binkp_port = db.Column(db.Integer, default=24554)
    binkp_password = db.Column(db.String(255))
    # Optional separate AreaFix password — many hubs configure a distinct
    # password for AreaFix requests vs the BinkP session secret. If blank,
    # falls back to binkp_password for backward compatibility.
    areafix_password = db.Column(db.String(255))
    our_address = db.Column(db.String(50))  # FTN address like 1:234/567
    hub_address = db.Column(db.String(50))
    # Per FSP-1028 the qualified-address domain suffix (addr@domain) must be
    # <=8 chars, [a-z0-9_~-]+. Without this, the poller derives it from
    # `name` (truncated/lowercased), which can produce an awkward result for
    # a long display name -- e.g. "ANotherNetwork" truncates to "anothern".
    # Set this to override with something shorter/cleaner while keeping the
    # display name intact. Blank/NULL falls back to the old name-derived
    # behavior for backward compatibility with existing networks.
    ftn_domain = db.Column(db.String(8))

    # QWK settings
    qwk_host = db.Column(db.String(255))
    qwk_port = db.Column(db.Integer)
    qwk_username = db.Column(db.String(100))
    qwk_password = db.Column(db.String(255))
    qwk_packet_id = db.Column(db.String(8))
    # The HUB's QWK system ID (e.g. "VERT" for DOVE-Net). qnet-ftp's
    # convention: download <hub_id>.qwk, upload <packet_id>.rep.
    qwk_hub_id = db.Column(db.String(16))
    # Override the default URL path. Set this when the upstream uses a
    # non-standard layout (e.g. Dove-Net's qnet.dl URL). If blank, the
    # client falls back to {host}:{port}/qwk/{packet_id}.qwk.
    qwk_download_url = db.Column(db.String(500))
    qwk_upload_url = db.Column(db.String(500))

    poll_interval_minutes = db.Column(db.Integer, default=60)
    last_poll_at = db.Column(db.DateTime)
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    # SBBSecho parity:
    # - default_recipient: where netmail addressed to an unknown name lands
    # - cram_md5: legacy, never read (CRAM-MD5 is always used when the
    #   hub offers it); superseded by require_cram
    # - require_cram: refuse to send the password in plain text when
    #   the hub doesn't offer CRAM-MD5 (off keeps the old fallback)
    # - binkp_tls: implicit TLS for outbound BinkP
    default_recipient = db.Column(db.String(100))
    cram_md5 = db.Column(db.Boolean, default=True)
    require_cram = db.Column(db.Boolean, default=False, nullable=False)
    binkp_tls = db.Column(db.Boolean, default=False)

    # Per-network outbound netmail flavor defaults (FTS-0001 §5.2
    # attribute bits), applied to every outbound netmail message routed
    # through this network unless the individual message already set its
    # own flag (see NetmailMessage.is_crash/is_hold). Independently
    # selectable -- a sysop can turn on more than one at once.
    # "Direct" has no dedicated FTS-0001 bit of its own; FTN convention
    # treats direct (bypass routing, dial straight to the destination) as
    # functionally the same immediate-delivery intent as Crash, so it
    # also sets the Crash attribute bit on the wire -- kept as its own
    # column rather than folded into default_crash so the sysop's actual
    # selection stays visible/distinguishable in this config.
    default_crash = db.Column(db.Boolean, default=False)
    default_hold = db.Column(db.Boolean, default=False)
    default_direct = db.Column(db.Boolean, default=False)

    # FTS-0001 packet-level password -- distinct from binkp_password
    # (which authenticates the BinkP SESSION itself). This is embedded in
    # every .pkt file's own 58-byte header, an older FTN convention some
    # hubs/tossers still check independently of transport-level session
    # auth. NUL-padded to 8 ASCII bytes on the wire; longer values here
    # are truncated at send time.
    packet_password = db.Column(db.String(20))

    # Compress outbound .pkt bundles sent to this hub, per the real
    # ArcMail 0.60 / FTS-0006 bundle-naming convention (day-of-week 2-
    # letter code + sequence digit extension, e.g. ".Mo0" -- NOT ".zip",
    # which the convention explicitly says a bundle should never use;
    # see echomail/binkp.py's _build_outbound_bundle()). Off by default:
    # every peer already accepts uncompressed .pkt, so this only matters
    # once the sysop has confirmed the specific hub wants it.
    compress_outbound = db.Column(db.Boolean, default=False)

    # Which real-world hub identity this transport row belongs to, if
    # any (see HubIdentity). Only meaningful for networks that represent
    # THIS install acting as a hub -- a plain leaf/spoke network (polling
    # someone else's hub) has no hub identity of its own and this stays
    # on whatever the default identity happens to be, unused.
    hub_identity_id = db.Column(db.Integer, db.ForeignKey('hub_identities.id'),
                                default=_default_hub_identity_id, nullable=True, index=True)

    # Some networks have a real-world policy requiring real names on
    # netmail (not just specific echo areas -- netmail has no area
    # concept of its own, so this is a network-wide policy instead).
    # Same enforcement shape as EchoArea.require_real_name.
    require_real_name_netmail = db.Column(db.Boolean, default=False)

    areas = db.relationship('EchoArea', backref='network', lazy='dynamic', cascade='all, delete-orphan')
    poll_logs = db.relationship('EchomailPollLog', backref='network', lazy='dynamic', cascade='all, delete-orphan')
    hub_identity = db.relationship('HubIdentity', backref=db.backref('networks', lazy='dynamic'))

    def __repr__(self):
        return f'<EchomailNetwork {self.name}>'


class EchoArea(db.Model):
    """Echomail message area/conference"""
    __tablename__ = 'echo_areas'

    id = db.Column(db.Integer, primary_key=True)
    network_id = db.Column(db.Integer, db.ForeignKey('echomail_networks.id'), nullable=False, index=True)
    tag = db.Column(db.String(100), nullable=False)
    name = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text)
    is_active = db.Column(db.Boolean, default=True)
    is_subscribed = db.Column(db.Boolean, default=True)
    is_sysop_only = db.Column(db.Boolean, default=False, index=True)
    min_access_level = db.Column(db.Integer, default=10)
    category = db.Column(db.String(80))
    order = db.Column(db.Integer, default=0)
    total_messages = db.Column(db.Integer, default=0)
    last_message_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    # Some FTN networks/areas have a real-world policy requiring the
    # poster's actual name rather than a handle/alias (e.g. network
    # coordination areas). When set, local posts to this area must use
    # User.real_name -- a user with none set is blocked with a message
    # directing them to set one in Profile, not silently allowed to
    # post under a handle anyway.
    require_real_name = db.Column(db.Boolean, default=False)
    # Off by default -- a sysop opts an area in specifically. See
    # anetbbs/echomail/jam_export.py: when on, this area's messages get
    # regenerated into a real JAM message base file triple on a schedule
    # (events/handlers.py's export_jam_message_bases), readable by any
    # classic JAM-API door game. Read-only/one-way -- SQL stays the
    # source of truth, nothing a door writes into the JAM files feeds
    # back in.
    jam_export_enabled = db.Column(db.Boolean, default=False, nullable=False)

    messages = db.relationship('EchomailMessage', backref='area', lazy='dynamic', cascade='all, delete-orphan')

    def __repr__(self):
        return f'<EchoArea {self.tag}>'


class EchomailMessage(db.Model):
    """Individual echomail message"""
    __tablename__ = 'echomail_messages'

    id = db.Column(db.Integer, primary_key=True)
    area_id = db.Column(db.Integer, db.ForeignKey('echo_areas.id'), nullable=False, index=True)
    network_id = db.Column(db.Integer, db.ForeignKey('echomail_networks.id'), nullable=False, index=True)
    msg_id = db.Column(db.String(100), index=True)
    reply_id = db.Column(db.String(100))
    from_name = db.Column(db.String(100), nullable=False)
    from_address = db.Column(db.String(50))
    to_name = db.Column(db.String(100), nullable=False)
    to_address = db.Column(db.String(50))
    subject = db.Column(db.String(200), nullable=False)
    body = db.Column(db.Text, nullable=False)
    tear_line = db.Column(db.String(200))
    origin_line = db.Column(db.String(200))
    # FTN kludges preserved verbatim — JSON-encoded array of "@KLUDGE val" lines.
    # Without this we'd lose MSGID/REPLY threading, CHRS encoding declaration,
    # PATH/SEENBY routing info, and the message would not be reforwarded
    # correctly to downstream peers.
    kludges = db.Column(db.Text)
    chrs = db.Column(db.String(40), default='CP437 2')   # CHRS kludge value
    seenby = db.Column(db.Text)                           # SEEN-BY list (JSON)
    path = db.Column(db.Text)                             # PATH list (JSON)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    imported_at = db.Column(db.DateTime, default=datetime.utcnow)
    direction = db.Column(db.String(10), default='inbound')  # 'inbound' or 'outbound'
    # For outbound messages: timestamp of successful send to the network.
    # NULL means "queued, not yet sent". Inbound messages leave this NULL.
    sent_at = db.Column(db.DateTime, index=True)
    # Local account parties for private (NETMAIL-area) rows. from_user_id
    # is the local author of a message composed here; to_user_id is the
    # local recipient of an imported one, assigned once by
    # anetbbs/messaging/recipients.py. NULL means "no local party".
    # owner_resolved marks rows whose parties have been assigned, so the
    # assignment runs exactly once per row. See anetbbs/messaging/access.py.
    from_user_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                             nullable=True, index=True)
    to_user_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                           nullable=True, index=True)
    owner_resolved = db.Column(db.Boolean, nullable=True)

    def __repr__(self):
        return f'<EchomailMessage {self.subject}>'


class PrivateOwnershipReview(db.Model):
    """A private message whose local owner needs a sysop decision.

    Written by the one-time upgrade pass (a link it would not make on its
    own) and by account deletion (a link it removed). The message stays
    visible to admins only until a sysop assigns it from Admin ->
    Echomail -> Private message ownership. Holds names and ids only,
    never message text. user columns are plain integers (no FK) so the
    generic account purge never deletes these rows; account deletion
    clears suggested_user_id itself.
    """
    __tablename__ = 'private_ownership_reviews'

    id = db.Column(db.Integer, primary_key=True)
    message_kind = db.Column(db.String(10), nullable=False)    # 'qwk' | 'netmail'
    message_id = db.Column(db.Integer, nullable=False, index=True)
    party = db.Column(db.String(4), nullable=False)             # 'to' | 'from'
    reason = db.Column(db.String(30), nullable=False)
    suggested_user_id = db.Column(db.Integer, nullable=True, index=True)
    previous_user_id = db.Column(db.Integer, nullable=True)
    status = db.Column(db.String(10), nullable=False, default='pending', index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    resolved_at = db.Column(db.DateTime)
    resolved_by = db.Column(db.String(80))


def _assign_private_echomail_parties(session, flush_context, instances):
    """Give every new NETMAIL-area row its local parties before it is
    written, whichever import or compose path created it."""
    pending = [o for o in session.new
               if isinstance(o, (EchomailMessage, NetmailMessage))
               and o.owner_resolved is None]
    if not pending:
        return
    from .messaging.recipients import assign_private_parties
    with session.no_autoflush:
        for msg in pending:
            try:
                assign_private_parties(session, msg)
            except Exception:
                # Never block an import or compose. The row stays
                # unassigned (visible to admins only) and the startup
                # pass in web_app._lightweight_migrate() assigns it.
                import logging
                logging.getLogger(__name__).exception(
                    'Could not assign private message parties')


from sqlalchemy.orm import Session as _OrmSession  # noqa: E402
event.listen(_OrmSession, 'before_flush', _assign_private_echomail_parties)


@event.listens_for(User, 'before_delete')
def _detach_private_messages_on_user_delete(mapper, connection, target):
    """Safety net for ORM deletes of an account: unlink its private
    messages first (they stay, admin-only, queued for review) so a later
    account that reuses the id can never inherit them. Every explicit
    deletion path also calls detach_user_from_messages() itself."""
    from .messaging.recipients import detach_user_from_messages
    detach_user_from_messages(connection, target.id)


class EchomailReadStatus(db.Model):
    """Per-user read tracking for echomail messages"""
    __tablename__ = 'echomail_read_status'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    message_id = db.Column(db.Integer, db.ForeignKey('echomail_messages.id'), nullable=False, index=True)
    read_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (db.UniqueConstraint('user_id', 'message_id', name='uq_echomail_read'),)

    def __repr__(self):
        return f'<EchomailReadStatus user={self.user_id} msg={self.message_id}>'


class EchomailPollLog(db.Model):
    """Echomail polling history"""
    __tablename__ = 'echomail_poll_logs'

    id = db.Column(db.Integer, primary_key=True)
    network_id = db.Column(db.Integer, db.ForeignKey('echomail_networks.id'), nullable=False, index=True)
    # Which downstream BinkPNode this session was with -- NULL for a
    # session against the network's own upstream hub (poller.py's
    # poll_network_now), set for a session with a specific peer polling
    # US as hub (binkp_server.py inbound) or us dialing OUT to a
    # specific downstream node (poller.py's poll_node_now). Lets the
    # admin poll-log page filter by node, not just by network -- a hub
    # with several downstream nodes previously had no way to tell whose
    # session a given log row was.
    node_id = db.Column(db.Integer, db.ForeignKey('binkp_nodes.id'),
                        nullable=True, index=True)
    poll_type = db.Column(db.String(10), default='both')  # 'send', 'receive', 'both'
    started_at = db.Column(db.DateTime, default=datetime.utcnow)
    completed_at = db.Column(db.DateTime)
    status = db.Column(db.String(20), default='running')  # 'success', 'error', 'partial', 'running'
    messages_sent = db.Column(db.Integer, default=0)
    messages_received = db.Column(db.Integer, default=0)
    # Outbound BinkP outcomes are independent: an EOB exchange is not a
    # message receipt. NULL preserves unknown history and other transports.
    session_completed = db.Column(db.Boolean, nullable=True)
    # Offered in this poll and still unsent; excludes newly queued messages.
    messages_pending = db.Column(db.Integer, nullable=True)
    error_message = db.Column(db.Text)
    # Frame-by-frame BinkP session transcript (send/receive commands,
    # data-frame sizes, connect/disconnect, timestamped) -- lets a
    # sysop see exactly what happened on the wire for a failed poll
    # without needing server log access. QWK polls leave this blank.
    transcript = db.Column(db.Text)

    node = db.relationship('BinkPNode')

    def __repr__(self):
        return f'<EchomailPollLog network={self.network_id} status={self.status}>'


# ---------------------------------------------------------------------------
# Phase 5: BBS menu system (data-driven menus for telnet/SSH/rlogin)
# ---------------------------------------------------------------------------

class BbsMenu(db.Model):
    """A BBS menu shown on telnet/SSH/rlogin. Each menu has an `ansi_screen`
    (raw ANSI art shown above the prompt), a `prompt`, and a list of MenuItems.
    Use `name` as the unique key referenced from menu actions (e.g. action_args
    for action_type='goto' should be the target menu's name)."""

    __tablename__ = 'bbs_menus'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(50), unique=True, nullable=False)  # 'main', 'sysop', 'games', etc
    title = db.Column(db.String(100), nullable=False)              # Shown at top
    ansi_screen = db.Column(db.Text)                               # Raw ANSI art (CP437)
    prompt = db.Column(db.String(100), default='Choice: ')
    is_default = db.Column(db.Boolean, default=False)              # Shown after login if true
    min_access = db.Column(db.Integer, default=0)                  # 0=any, 100=admin
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    items = db.relationship('BbsMenuItem', backref='menu',
                            order_by='BbsMenuItem.sort_order',
                            lazy='dynamic', cascade='all, delete-orphan')

    def __repr__(self):
        return f'<BbsMenu {self.name}>'


class BbsMenuItem(db.Model):
    """A single item on a BbsMenu. The user types `hotkey` to invoke `action_type`
    with `action_args`. Action types:
      - 'goto':       jump to another menu (action_args = menu name)
      - 'door':       launch a door game (action_args = Game.id)
      - 'boards':     enter message-boards UI
      - 'pm':         enter PM inbox
      - 'pm_send':    compose new PM
      - 'bulletins':  read bulletins
      - 'echo':       echomail areas
      - 'echo_post':  compose echomail
      - 'files':      file library
      - 'who':        who's online
      - 'profile':    view profile
      - 'edit_prof':  edit profile
      - 'passwd':     change password
      - 'sysop':      sysop tools (admin only)
      - 'chat':       chat menu
      - 'rss':        RSS news reader
      - 'ebooks':     ebook reader (search/read free Gutenberg classics)
      - 'logoff':     end the session
    """

    __tablename__ = 'bbs_menu_items'

    id = db.Column(db.Integer, primary_key=True)
    menu_id = db.Column(db.Integer, db.ForeignKey('bbs_menus.id'), nullable=False, index=True)
    hotkey = db.Column(db.String(4), nullable=False)              # 'M', '1', 'F2', etc
    label = db.Column(db.String(80), nullable=False)              # 'Message Boards'
    action_type = db.Column(db.String(20), nullable=False)
    action_args = db.Column(db.String(255))                       # see action_type docstring
    min_access = db.Column(db.Integer, default=0)                 # hide if user.access < this
    sort_order = db.Column(db.Integer, default=0)
    is_visible = db.Column(db.Boolean, default=True)

    def __repr__(self):
        return f'<BbsMenuItem menu={self.menu_id} {self.hotkey}={self.label!r}>'


class PetsciiMenu(db.Model):
    """A sysop-defined custom menu for PETSCII (C64/128) sessions --
    completely separate from BbsMenu/BbsMenuItem (the ANSI custom-menu
    system) rather than a shared tree, since most ANSI action types
    (ansi art, sixel, chat, most doors) have no PETSCII equivalent at
    all and a sysop building a PETSCII menu wants full layout control,
    not an ANSI tree with items silently missing.

    If no PetsciiMenu has is_default=True, PETSCII sessions fall back to
    petscii_ui.py's hardcoded Phase 1 menu unchanged -- this is opt-in,
    not a replacement.
    """
    __tablename__ = 'petscii_menus'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(50), unique=True, nullable=False)
    title = db.Column(db.String(100), nullable=False)
    prompt = db.Column(db.String(100), default='Choice: ')
    is_default = db.Column(db.Boolean, default=False)
    min_access = db.Column(db.Integer, default=0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    # A petscii_theme.COLOR_NAMES key (e.g. 'LIGHT_BLUE'), or NULL for
    # petscii_theme.DEFAULT_HEADER_COLOR -- per-menu, not per-item, by
    # design: one color per menu is a much smaller admin surface (one
    # dropdown, not one per item row) than fine-grained per-line theming.
    theme_color = db.Column(db.String(20), nullable=True)

    items = db.relationship('PetsciiMenuItem', backref='menu',
                            order_by='PetsciiMenuItem.sort_order',
                            lazy='dynamic', cascade='all, delete-orphan')

    def __repr__(self):
        return f'<PetsciiMenu {self.name}>'


class PetsciiMenuItem(db.Model):
    """A single item on a PetsciiMenu. action_type is deliberately a much
    smaller set than BbsMenuItem's -- only actions petscii_ui.py actually
    implements a plain-text/no-ANSI handler for:
      - 'goto':    jump to another PetsciiMenu (action_args = menu name)
      - 'boards':  message boards
      - 'echo':    echomail areas
      - 'pm':      private messages
      - 'files':   file-area browsing
      - 'who':     who's online
      - 'profile': view own profile
      - 'games':   Number Guessing (the only PETSCII-safe built-in game)
      - 'logoff':  end the session
    """
    __tablename__ = 'petscii_menu_items'

    id = db.Column(db.Integer, primary_key=True)
    menu_id = db.Column(db.Integer, db.ForeignKey('petscii_menus.id'),
                        nullable=False, index=True)
    hotkey = db.Column(db.String(4), nullable=False)
    label = db.Column(db.String(80), nullable=False)
    action_type = db.Column(db.String(20), nullable=False)
    action_args = db.Column(db.String(255))
    min_access = db.Column(db.Integer, default=0)
    sort_order = db.Column(db.Integer, default=0)
    is_visible = db.Column(db.Boolean, default=True)

    def __repr__(self):
        return f'<PetsciiMenuItem menu={self.menu_id} {self.hotkey}={self.label!r}>'


# ---------------------------------------------------------------------------
# Phase 6: FidoNet support — nodelist, netmail, AKAs, TIC, areafix
# ---------------------------------------------------------------------------

class Nodelist(db.Model):
    """Imported nodelist metadata (one row per imported file).

    A nodelist is the FidoNet network's address book — a flat-file directory
    of every system on the network, regenerated weekly. We store metadata
    about each imported file plus all entries (NodelistEntry rows below).
    """
    __tablename__ = 'nodelists'

    id = db.Column(db.Integer, primary_key=True)
    domain = db.Column(db.String(40), default='fidonet', index=True)  # network name
    filename = db.Column(db.String(120))                              # NODELIST.001 etc
    day_of_year = db.Column(db.Integer)
    release_date = db.Column(db.Date)
    crc_checksum = db.Column(db.String(16))
    imported_at = db.Column(db.DateTime, default=datetime.utcnow)
    entry_count = db.Column(db.Integer, default=0)

    entries = db.relationship('NodelistEntry', backref='nodelist',
                              lazy='dynamic', cascade='all, delete-orphan')

    def __repr__(self):
        return f'<Nodelist {self.domain} day={self.day_of_year}>'


class NodelistEntry(db.Model):
    """One row from a parsed nodelist file."""
    __tablename__ = 'nodelist_entries'

    id = db.Column(db.Integer, primary_key=True)
    nodelist_id = db.Column(db.Integer, db.ForeignKey('nodelists.id'),
                            nullable=False, index=True)
    zone = db.Column(db.Integer, nullable=False, index=True)
    net = db.Column(db.Integer, nullable=False, index=True)
    node = db.Column(db.Integer, nullable=False, index=True)
    point = db.Column(db.Integer, default=0)
    keyword_type = db.Column(db.String(16))    # Zone/Net/Region/Hub/Pvt/Hold/Down/None
    system_name = db.Column(db.String(120))
    location = db.Column(db.String(120))
    sysop_name = db.Column(db.String(120), index=True)
    phone = db.Column(db.String(60))
    baud_rate = db.Column(db.Integer)
    flags = db.Column(db.Text)                 # JSON-encoded {flag: value|true}

    @property
    def address(self):
        if self.point:
            return f'{self.zone}:{self.net}/{self.node}.{self.point}'
        return f'{self.zone}:{self.net}/{self.node}'

    def __repr__(self):
        return f'<NodelistEntry {self.address} {self.system_name!r}>'


class UserAka(db.Model):
    """Multiple FTN addresses (AKAs) the sysop can send mail FROM.

    A sysop running multiple nodes (e.g. 1:234/5 in Fidonet AND 21:1/100 in
    fsxnet) needs to pick which AKA to use when composing netmail. This table
    tracks alternate addresses available to a user (only one can be primary)."""
    __tablename__ = 'user_akas'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                        nullable=False, index=True)
    address = db.Column(db.String(60), nullable=False)   # 'zone:net/node[.point]'
    domain = db.Column(db.String(40), default='fidonet')
    is_primary = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    user = db.relationship('User', backref=db.backref('akas', lazy='dynamic',
                                                      cascade='all, delete-orphan'))

    def __repr__(self):
        return f'<UserAka user={self.user_id} {self.address}>'


class RegistryEntry(db.Model):
    """A registered ANetBBS instance in the central federation registry.

    The BBS designated as the registry hub (REGISTRY_MODE_ENABLED=true)
    accepts `POST /registry/api/v1/register` from peer ANetBBS instances
    and exposes the approved-list at `/anetbbs.lst`. Peers pull that list
    daily into their local `BbsDirectoryEntry` table for browsing/IM.

    Two acceptance gates before an entry appears in the public list:
      1. Email verification — sysop clicks a token link sent to
         `contact_email` (proves they own that mailbox).
      2. Sysop approval — the hub's sysop manually approves the entry
         via the admin UI (prevents drive-by spam even with email).
    `is_listed` is the public flag — only entries where both gates are
    true AND `is_active=true` show up in the JSON output.
    """
    __tablename__ = 'registry_entries'

    id = db.Column(db.Integer, primary_key=True)
    host = db.Column(db.String(255), unique=True, nullable=False, index=True)
    msp_port = db.Column(db.Integer, default=18)
    systat_port = db.Column(db.Integer, default=11)
    # Friendly metadata shown to other BBS users browsing the directory.
    name = db.Column(db.String(160), nullable=False)
    sysop = db.Column(db.String(120))
    location = db.Column(db.String(120))
    software = db.Column(db.String(40), default='ANetBBS')
    software_version = db.Column(db.String(40))
    notes = db.Column(db.Text)
    # Provenance + verification
    contact_email = db.Column(db.String(255), nullable=False)
    registration_token = db.Column(db.String(64), index=True)  # email-verify
    # Per-entry secret the registrant must echo back on every heartbeat.
    # Security fix: heartbeat() used to accept ANY caller who merely
    # knew a registered `host` (published verbatim in the public
    # /anetbbs.lst) and let them silently overwrite that peer's public
    # name/sysop/location/notes with no ownership proof at all. Issued
    # fresh on every successful /register (new row or re-register) and
    # returned ONLY in that response -- never emailed, never shown in
    # any admin UI -- since proving "same client that just registered"
    # is a different, weaker guarantee than proving email ownership
    # (that's what registration_token/is_verified is for).
    heartbeat_key = db.Column(db.String(64))
    # Ownership-confirmed re-key flow (audit H-4). A /register for an
    # existing host WITHOUT its current heartbeat_key never touches the
    # live row: the requested metadata is held here and the EXISTING
    # contact_email gets a confirmation link. Once confirmed, the next
    # keyless /register from the same source IP (within 24h) applies it
    # and receives a fresh key.
    rekey_token = db.Column(db.String(64), index=True)
    rekey_payload = db.Column(db.Text)
    rekey_ip = db.Column(db.String(45))
    rekey_requested_at = db.Column(db.DateTime)
    rekey_confirmed_at = db.Column(db.DateTime)
    is_verified = db.Column(db.Boolean, default=False, index=True)
    is_approved = db.Column(db.Boolean, default=False, index=True)
    is_listed = db.Column(db.Boolean, default=False, index=True)
    is_active = db.Column(db.Boolean, default=True)
    source_ip = db.Column(db.String(45))   # IP that POSTed /register
    # Liveness tracking — the hub probes SYSTAT periodically and stale
    # entries get dropped from the public list after N missed probes.
    registered_at = db.Column(db.DateTime, default=datetime.utcnow,
                              nullable=False)
    last_heartbeat_at = db.Column(db.DateTime)
    last_probe_at = db.Column(db.DateTime)
    last_probe_ok = db.Column(db.Boolean, default=False)
    consecutive_probe_failures = db.Column(db.Integer, default=0)

    def __repr__(self):
        return f'<RegistryEntry {self.host}>'


class NetmailMessage(db.Model):
    """Point-to-point FidoNet netmail (NOT an echo — addressed to one node).

    Netmail is FTN's email: single recipient, with kludge lines (MSGID/REPLY/
    INTL/CHARSET/PATH/FMPT/TOPT/...) preserved verbatim. We store kludges as
    a JSON-encoded array so they round-trip correctly when forwarded.
    """
    __tablename__ = 'netmail_messages'

    id = db.Column(db.Integer, primary_key=True)
    network_id = db.Column(db.Integer, db.ForeignKey('echomail_networks.id'),
                           index=True)
    from_user_id = db.Column(db.Integer, db.ForeignKey('users.id'), index=True)
    to_user_id = db.Column(db.Integer, db.ForeignKey('users.id'), index=True)
    # Set once the local parties have been assigned (at insert, or by the
    # one-time upgrade pass for older rows); see messaging/recipients.py.
    owner_resolved = db.Column(db.Boolean, nullable=True)

    from_address = db.Column(db.String(60), index=True)   # FTN addr of sender
    to_address = db.Column(db.String(60), index=True)     # FTN addr of recipient
    from_name = db.Column(db.String(120), nullable=False)
    to_name = db.Column(db.String(120), nullable=False)
    subject = db.Column(db.String(200), default='')
    body = db.Column(db.Text, nullable=False)

    # FTN kludges — JSON-encoded array of "@KLUDGE value" lines so we can
    # round-trip them when forwarding. Examples: "MSGID 1:234/5 12abcd",
    # "REPLY 1:234/5 11abcd", "INTL 2:5020/1042 1:234/5", "CHRS UTF-8 4".
    kludges = db.Column(db.Text)
    msgid = db.Column(db.String(200), index=True)        # parsed from MSGID kludge
    reply_msgid = db.Column(db.String(200))              # parsed from REPLY kludge
    chrs = db.Column(db.String(40), default='CP437 2')   # CHRS kludge

    # FTN attribute flags (from the message header). True/False columns make
    # SQL queries readable. See FTS-0001 §5.2 for canonical bitfield order.
    is_private = db.Column(db.Boolean, default=False)
    is_crash = db.Column(db.Boolean, default=False)      # crashmail (direct delivery)
    is_recd = db.Column(db.Boolean, default=False)       # received by recipient
    is_sent = db.Column(db.Boolean, default=False)
    is_filereq = db.Column(db.Boolean, default=False)    # file request
    is_killsent = db.Column(db.Boolean, default=False)   # kill/sent flag
    is_local = db.Column(db.Boolean, default=False)      # locally generated
    is_hold = db.Column(db.Boolean, default=False)
    is_immediate = db.Column(db.Boolean, default=False)

    # Real IP of the peer that crash-delivered this netmail directly to
    # us over BinkP with no configured EchomailNetwork/BinkPNode match
    # (network_id is None in that case -- see binkp_server.py's
    # anonymous-crashmail-accept fix). For an OUTBOUND reply built via
    # the "direct crash reply" compose path, this instead holds the IP
    # to dial to deliver it -- copied verbatim from the parent inbound
    # message's own origin_ip at compose time, never taken from request
    # form input (that would let a user direct-dial an arbitrary host).
    # Only meaningful when network_id is None; NULL otherwise. There is
    # no local nodelist INA/port lookup, so a reply always dials the
    # standard BinkP port (24554), never a custom one.
    origin_ip = db.Column(db.String(64))
    # 'insecure' for netmail that arrived over a non-secure BinkP session
    # (anonymous caller, or a link with no session password): the sender
    # fields are only what the caller claimed (audit M-4). NULL/'secure'
    # otherwise.
    trust = db.Column(db.String(16), nullable=True)

    # Lifecycle
    direction = db.Column(db.String(10), default='outbound')   # 'inbound'/'outbound'
    status = db.Column(db.String(20), default='draft')
    # status values:
    #   'draft' - user is composing; not queued
    #   'queued' - ready to send on next poll
    #   'sending' - claimed by a direct-delivery worker (lease below)
    #   'sent' - successfully transmitted to uplink/peer
    #   'received' - inbound, sitting in user's inbox
    #   'read' - inbound, user has read it
    #   'failed' - send error (see error_message)
    error_message = db.Column(db.Text)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    sent_at = db.Column(db.DateTime, index=True)
    # Lease for recipient-specific delivery. Other queue readers only
    # select 'queued'; interrupted 'sending' claims expire after 30 min.
    delivery_started_at = db.Column(db.DateTime)
    # Direct (crash) delivery backoff: failed attempts so far and when
    # the scheduled retry may try again. After MAX_DIRECT_ATTEMPTS the
    # message is marked 'failed' instead of being dialled forever.
    delivery_attempts = db.Column(db.Integer, default=0, nullable=False)
    next_attempt_at = db.Column(db.DateTime)
    # Indexed as of v1.0b2.145 -- poller.py's content-based netmail dedup
    # fallback (v1.0b2.143) filters on this column to bound its lookback
    # window, but without an index that filter does nothing at the SQL
    # level: SQLite narrows via whichever OTHER indexed column it picks
    # (from_address is the obvious one, and not very selective for a
    # single flooding hub address) and then walks EVERY matching row --
    # unbounded by time -- doing a TEXT comparison against `body` for
    # each one. Under eventlet (this app's web process monkey-patches
    # threading, but NOT sqlite3), a slow SQLite query blocks the entire
    # process for every user on every page until it completes, which is
    # exactly the shape of a real live report: the whole web UI hanging
    # for minutes after this dedup fallback shipped, on an install that
    # had accumulated many rows from the very flood the fallback exists
    # to catch.
    received_at = db.Column(db.DateTime, index=True)
    read_at = db.Column(db.DateTime)

    # Soft-delete: independent for sender and recipient
    deleted_by_sender = db.Column(db.Boolean, default=False)
    deleted_by_recipient = db.Column(db.Boolean, default=False)

    def __repr__(self):
        return f'<NetmailMessage {self.from_address} -> {self.to_address} {self.subject!r}>'


class TicFile(db.Model):
    """Incoming TIC file — FidoNet file echo distribution.

    A TIC file is a small text manifest sent through FTN file echos describing
    a binary file (size, CRC, area, replaces, etc.). We parse received TICs,
    fetch the referenced file from the inbound dir, and auto-file it into the
    matching FileArea.
    """
    __tablename__ = 'tic_files'

    id = db.Column(db.Integer, primary_key=True)
    area_tag = db.Column(db.String(80), index=True)      # FILEAREA tag
    filename = db.Column(db.String(120))                 # FILE
    size_bytes = db.Column(db.BigInteger)                # SIZE
    crc32 = db.Column(db.String(16))                     # CRC
    description = db.Column(db.Text)                     # DESC + LDESC lines
    origin = db.Column(db.String(60))                    # ORIGIN address
    from_address = db.Column(db.String(60))              # FROM address
    seenby = db.Column(db.Text)                          # SEENBY list (JSON)
    path = db.Column(db.Text)                            # PATH list (JSON)
    raw_content = db.Column(db.Text)                     # full TIC text

    received_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    processed_at = db.Column(db.DateTime)
    status = db.Column(db.String(20), default='pending')  # pending/filed/error/skipped
    error_message = db.Column(db.Text)
    file_upload_id = db.Column(db.Integer, db.ForeignKey('file_uploads.id'),
                               index=True)              # filed-as
    file_area_id = db.Column(db.Integer, db.ForeignKey('file_areas.id'),
                             index=True)
    stored_path = db.Column(db.String(500))             # absolute path of binary

    def __repr__(self):
        return f'<TicFile {self.area_tag}/{self.filename}>'


class AreafixLog(db.Model):
    """Log of areafix robot interactions — area subscription requests via netmail.

    When a downstream node netmails our areafix bot with `+ECHO.AREA`, we
    add it to their subscription list and reply with the action taken. This
    table is the audit trail."""
    __tablename__ = 'areafix_logs'

    id = db.Column(db.Integer, primary_key=True)
    network_id = db.Column(db.Integer, db.ForeignKey('echomail_networks.id'),
                           index=True)
    from_address = db.Column(db.String(60), index=True)
    request_type = db.Column(db.String(20))          # subscribe/unsubscribe/list/help
    area_tags = db.Column(db.Text)                   # comma-list of areas affected
    response = db.Column(db.Text)                    # what we replied with
    success = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    # Which robot handled this request. Reused (not a separate FileFixLog
    # table) for the filefix bot too -- these columns are already generic
    # to "a robot processed a subscription request via netmail", nothing
    # here is message-echo-specific except this table's name/docstring.
    # Default 'areafix' so pre-existing rows (all message-echo requests,
    # from before this column existed) read correctly without a backfill.
    bot = db.Column(db.String(20), default='areafix')

    def __repr__(self):
        return f'<AreafixLog {self.from_address} {self.request_type}>'


# ---------------------------------------------------------------------------
# Phase 7: Sysop / security tools — audit log, rate limit, password reset
# ---------------------------------------------------------------------------

class PasswordResetToken(db.Model):
    """Self-service password reset tokens. Single-use, time-limited."""
    __tablename__ = 'password_reset_tokens'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                        nullable=False, index=True)
    token = db.Column(db.String(80), unique=True, nullable=False, index=True)
    auth_version = db.Column(db.String(64), nullable=True)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)
    used_at = db.Column(db.DateTime)
    requested_ip = db.Column(db.String(45))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    user = db.relationship('User', backref=db.backref('reset_tokens',
                                                      lazy='dynamic',
                                                      cascade='all, delete-orphan'))

    @property
    def is_valid(self):
        return (self.used_at is None and datetime.utcnow() < self.expires_at
                and self.user is not None and self.user.auth_version == self.auth_version)

    def apply_password(self, password):
        """Replace the password only if this token's generation is still current."""
        password_hash = generate_password_hash(password)
        now = datetime.utcnow()
        token_is_current = select(PasswordResetToken.id).where(
            PasswordResetToken.id == self.id,
            PasswordResetToken.used_at.is_(None),
            PasswordResetToken.expires_at > now,
        ).exists()
        session = object_session(self)
        # Update the account, not just the token, so two links for the same
        # account cannot win together. The caller commits both writes at once.
        updated = session.query(User).filter_by(
            id=self.user_id, auth_version=self.auth_version,
        ).filter(token_is_current).update({
            User.password_hash: password_hash,
            User.auth_version: secrets.token_urlsafe(32),
        }, synchronize_session='fetch')
        if updated:
            self.used_at = now
        return updated == 1

    def __repr__(self):
        return f'<PasswordResetToken user={self.user_id} valid={self.is_valid}>'


class EmailVerifyToken(db.Model):
    """Single-use email address verification tokens, issued on registration."""
    __tablename__ = 'email_verify_tokens'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                        nullable=False, index=True)
    token = db.Column(db.String(80), unique=True, nullable=False, index=True)
    expires_at = db.Column(db.DateTime, nullable=False)
    used_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    user = db.relationship('User', backref=db.backref('email_verify_tokens',
                                                      lazy='dynamic',
                                                      cascade='all, delete-orphan'))

    @property
    def is_valid(self):
        return self.used_at is None and datetime.utcnow() < self.expires_at


class SmtpConfig(db.Model):
    """Single-row sysop SMTP relay config for outbound email (verification, resets)."""
    __tablename__ = 'smtp_config'

    id = db.Column(db.Integer, primary_key=True)
    enabled = db.Column(db.Boolean, default=False, nullable=False)
    email_verify_enabled = db.Column(db.Boolean, default=False, nullable=False)
    host = db.Column(db.String(255), default='')
    port = db.Column(db.Integer, default=587)
    username = db.Column(db.String(255), default='')
    password = db.Column(db.String(255), default='')
    from_address = db.Column(db.String(255), default='')
    from_name = db.Column(db.String(255), default='')
    use_tls = db.Column(db.Boolean, default=True, nullable=False)
    use_ssl = db.Column(db.Boolean, default=False, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow,
                           onupdate=datetime.utcnow)

    @classmethod
    def get(cls):
        """Return the singleton config row, creating it (disabled) if absent."""
        row = cls.query.first()
        if row is None:
            row = cls()
            db.session.add(row)
            db.session.commit()
        return row


# Internet Mail storage/attachment defaults (sysop-adjustable at
# Admin -> Internet Mail). Rationale for each is in docs/19-email.md:
#   quota 100 MiB  -- holds at least one maximum-size (25 MiB default)
#       message even counting its decoded text copy, thousands of normal
#       messages, and bounds worst-case SQLite growth to 100 MiB per
#       opted-in user.
#   20 attachments / 10 MiB decoded each -- covers ordinary documents and
#       photos; a 25 MiB message can carry at most ~18.7 MiB decoded
#       base64 anyway, so 10 MiB per part mainly stops a single oversized
#       part from dominating a mailbox.
MAILBOX_QUOTA_DEFAULT_BYTES = 100 * 1024 * 1024
MAILBOX_QUOTA_MAX_BYTES = 1024 ** 4          # admin-input sanity ceiling (1 TiB)
MAX_ATTACHMENTS_DEFAULT = 20
MAX_ATTACHMENTS_CEILING = 1000
MAX_ATTACHMENT_BYTES_DEFAULT = 10 * 1024 * 1024


class MailConfig(db.Model):
    """Single-row sysop policy config for Internet Mail (username@domain
    send/receive). Separate from SmtpConfig: SmtpConfig is the outbound
    relay connection itself (reused as-is for sending internet mail);
    this row is the feature's own on/off switch and access policy.

    Bind-topology settings (listen host/port, max connections, DNSBL
    zones) are NOT here -- those are read once at process start, same
    category as FINGER_LISTEN_HOST/PORT, and stay as env vars in
    config.py since a restart is already expected for that class of
    setting.
    """
    __tablename__ = 'mail_config'

    id = db.Column(db.Integer, primary_key=True)
    enabled = db.Column(db.Boolean, default=False, nullable=False)
    domain = db.Column(db.String(255), default='')
    # Minimum User.access_level required to self-enable email_enabled --
    # same numeric min-access convention BbsMenuItem.min_access already
    # uses, rather than a separate sysop-only/all-users enum. Default
    # 100 matches access_level's own "admin gets 100+" tier, i.e.
    # sysop-only until a sysop deliberately lowers it.
    min_access_level = db.Column(db.Integer, default=100, nullable=False)
    max_message_size = db.Column(db.Integer, default=25 * 1024 * 1024, nullable=False)
    # Abuse limits (audit F-05 release acceptance). Inbound unique
    # recipients per SMTP transaction (also capped by the hard ceiling
    # smtp_server.MAX_RECIPIENTS_PER_TRANSACTION); per-user outbound sends
    # through the shared sysop relay per rolling hour / day (0 = none).
    max_recipients = db.Column(db.Integer, default=5, nullable=False)
    outbound_per_hour = db.Column(db.Integer, default=10, nullable=False)
    outbound_per_day = db.Column(db.Integer, default=50, nullable=False)
    # Per-user inbound mailbox storage quota, in bytes (see
    # anetbbs/mail/limits.py for exactly what is counted). Always finite.
    # Plain-int defaults on purpose: update.sh's schema step copies
    # col.default.arg into the ALTER TABLE ... DEFAULT clause.
    mailbox_quota_bytes = db.Column(db.BigInteger, default=MAILBOX_QUOTA_DEFAULT_BYTES,
                                    nullable=False)
    # Per-message attachment limits for inbound mail: how many attachment
    # parts, and the largest decoded size of any one of them.
    max_attachments = db.Column(db.Integer, default=MAX_ATTACHMENTS_DEFAULT, nullable=False)
    max_attachment_bytes = db.Column(db.BigInteger, default=MAX_ATTACHMENT_BYTES_DEFAULT,
                                     nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow,
                           onupdate=datetime.utcnow)

    @classmethod
    def get(cls):
        """Return the singleton config row, creating it (disabled) if absent."""
        row = cls.query.first()
        if row is None:
            row = cls()
            db.session.add(row)
            db.session.commit()
        return row


# Bundled starting set, seeded into SecurityQuestion on first run (see
# _create_default_data() in web_app.py) -- kept here only as the seed
# source, not consumed directly anywhere else anymore. A sysop can
# edit/retire/add to these from Admin -> Users -> Security Questions
# (web) or the matching cfg TUI section.
DEFAULT_SECURITY_QUESTIONS = [
    "What was the name of your first pet?",
    "What city were you born in?",
    "What is your mother's maiden name?",
    "What was the name of your elementary school?",
    "What was the make of your first car?",
    "What is the name of the street you grew up on?",
    "What was your childhood nickname?",
    "What is the name of your favorite childhood friend?",
    "What was the name of your first employer?",
    "What is the middle name of your oldest sibling?",
]


class SecurityQuestion(db.Model):
    """Sysop-editable password-recovery security question.

    Real gap reported live (2026-09-25): these used to be a hardcoded
    Python list (DEFAULT_SECURITY_QUESTIONS above, now only a seed
    source) with no admin control at all -- a sysop couldn't retire a
    question users found too personal, or add their own. Text-based
    (UserSecurityAnswer.question stores the chosen QUESTION TEXT
    directly, not a foreign key -- unchanged from the old hardcoded-list
    era), so deactivating a question only stops it being offered to
    NEW registrations; anyone who already answered it keeps a working
    answer on file.
    """
    __tablename__ = 'security_questions'

    id = db.Column(db.Integer, primary_key=True)
    text = db.Column(db.String(300), nullable=False)
    sort_order = db.Column(db.Integer, default=0, index=True)
    is_active = db.Column(db.Boolean, default=True, index=True)


class PasswordRecoverySettings(db.Model):
    """Sysop control over the account-recovery flow.

    Email recovery itself piggybacks on the existing SmtpConfig/
    mailer.py machinery (forgot_password() already emails a reset-token
    link on every /forgot submission whenever SmtpConfig.enabled is
    on) -- there's nothing new to toggle there. What IS new is
    security_questions_enabled: whether new registrations are asked to
    set up security questions at all, and whether /forgot's decoy/real
    verify-question step is offered during recovery. Real report (Jerry,
    2026-09-25): sysop had repeated complaints that the mandatory
    3-question registration step felt too personal, and wanted a way to
    turn it off entirely now that SMTP-based recovery is a real
    alternative -- this is that switch.
    """
    __tablename__ = 'password_recovery_settings'

    id = db.Column(db.Integer, primary_key=True)
    security_questions_enabled = db.Column(db.Boolean, default=True, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow,
                           onupdate=datetime.utcnow)

    @classmethod
    def get(cls):
        """Return the singleton settings row, creating it (questions
        enabled, matching pre-existing behavior) if absent."""
        row = cls.query.first()
        if row is None:
            row = cls()
            db.session.add(row)
            db.session.commit()
        return row


class UserSecurityAnswer(db.Model):
    """Hashed answers to user-chosen security questions for password recovery."""
    __tablename__ = 'user_security_answers'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'),
                        nullable=False, index=True)
    question = db.Column(db.String(300), nullable=False)
    answer_hash = db.Column(db.String(256), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    user = db.relationship('User', backref=db.backref('security_answers',
                                                      cascade='all, delete-orphan'))

    def check_answer(self, raw):
        return check_password_hash(self.answer_hash, raw.strip().lower())

    @staticmethod
    def hash_answer(raw):
        return generate_password_hash(raw.strip().lower())

    def __repr__(self):
        return f'<UserSecurityAnswer user={self.user_id}>'


class UserActivity(db.Model):
    """Audit log of user actions — sysop-visible.

    activity_type is a short slug. Common values:
      login, logout, register, post, post_reply, msg_sent, msg_read,
      file_upload, file_download, door_played, door_exited, chat_msg,
      chat_entered, chat_exited, profile_edit, password_changed,
      theme_changed, menu:<action_type> (one per top-level terminal
      menu action -- games, chat, boards, files, echo, pm, etc.)
    """
    __tablename__ = 'user_activities'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                        nullable=True, index=True)   # nullable for anon events
    activity_type = db.Column(db.String(40), nullable=False, index=True)
    details = db.Column(db.Text)                     # free-form context (URL, target id, etc)
    ip_address = db.Column(db.String(45))
    user_agent = db.Column(db.String(255))
    service = db.Column(db.String(20))               # web/telnet/ssh/rlogin
    # Correlates every event in one login session back to its CallerLog
    # row, so the admin "caller log" list can drill into "everything this
    # user did this session" instead of just showing a flat global feed.
    # Nullable -- rows written before this column existed, and any event
    # logged with no active login session (rare), have no correlation.
    caller_log_id = db.Column(db.Integer, db.ForeignKey('caller_log.id'),
                              nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow,
                           nullable=False, index=True)

    user = db.relationship('User', backref=db.backref('activities',
                                                      lazy='dynamic'))

    def __repr__(self):
        return f'<UserActivity user={self.user_id} {self.activity_type}>'


class RegistrationAttempt(db.Model):
    """Tracks signup attempts by IP for rate-limiting purposes.

    Web submissions and terminal signups share the same sliding window.
    The row is reserved before validation and marked successful with account creation."""
    __tablename__ = 'registration_attempts'

    id = db.Column(db.Integer, primary_key=True)
    ip_address = db.Column(db.String(45), nullable=False, index=True)
    username_attempted = db.Column(db.String(80))
    success = db.Column(db.Boolean, default=False)
    error_reason = db.Column(db.String(200))
    user_agent = db.Column(db.String(255))
    created_at = db.Column(db.DateTime, default=datetime.utcnow,
                           nullable=False, index=True)

    def __repr__(self):
        return f'<RegistrationAttempt {self.ip_address} success={self.success}>'


class IrcServerConfig(db.Model):
    """Per-user saved IRC server preference (server, port, nick, channels)."""
    __tablename__ = 'irc_server_configs'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                        unique=True, nullable=False, index=True)
    server = db.Column(db.String(120), default='irc.libera.chat')
    port = db.Column(db.Integer, default=6667)
    use_ssl = db.Column(db.Boolean, default=False)
    nick = db.Column(db.String(40))
    channels = db.Column(db.Text)             # comma-separated list
    updated_at = db.Column(db.DateTime, default=datetime.utcnow,
                           onupdate=datetime.utcnow)

    user = db.relationship('User', backref=db.backref('irc_config',
                                                      uselist=False,
                                                      cascade='all, delete-orphan'))

    def __repr__(self):
        return f'<IrcServerConfig user={self.user_id} {self.server}:{self.port}>'


class IrcPreset(db.Model):
    """Sysop-configured IRC server presets shown in the terminal IRC chat menu."""
    __tablename__ = 'irc_presets'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), nullable=False)        # e.g. "Libera.Chat"
    server = db.Column(db.String(120), nullable=False)
    port = db.Column(db.Integer, default=6667)
    use_ssl = db.Column(db.Boolean, default=False)
    default_nick = db.Column(db.String(40))
    channels = db.Column(db.Text)                           # auto-join, comma-separated
    is_active = db.Column(db.Boolean, default=True)
    order = db.Column(db.Integer, default=0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def __repr__(self):
        return f'<IrcPreset {self.name} {self.server}:{self.port}>'


class AddressBookEntry(db.Model):
    """Per-user contacts — FTN addresses + email + free-form notes."""
    __tablename__ = 'address_book'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                        nullable=False, index=True)
    name = db.Column(db.String(120), nullable=False)
    ftn_address = db.Column(db.String(60))     # 'zone:net/node[.point]'
    email = db.Column(db.String(120))
    notes = db.Column(db.Text)
    favorite = db.Column(db.Boolean, default=False, index=True)
    crashmail_default = db.Column(db.Boolean, default=False)
    last_used_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    user = db.relationship('User', backref=db.backref('contacts',
                                                      lazy='dynamic',
                                                      cascade='all, delete-orphan'))

    def __repr__(self):
        return f'<AddressBookEntry {self.name} ({self.ftn_address or self.email})>'


class Poll(db.Model):
    """A sysop-or-user-created poll. Answers stored in PollOption."""
    __tablename__ = 'polls'

    id = db.Column(db.Integer, primary_key=True)
    creator_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                           nullable=False, index=True)
    question = db.Column(db.String(400), nullable=False)
    description = db.Column(db.Text)
    is_active = db.Column(db.Boolean, default=True, index=True)
    closes_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=datetime.utcnow,
                           nullable=False, index=True)

    creator = db.relationship('User', backref='polls_created')
    options = db.relationship('PollOption', backref='poll',
                              lazy='dynamic',
                              cascade='all, delete-orphan',
                              order_by='PollOption.sort_order')

    def __repr__(self):
        return f'<Poll {self.id} {self.question[:30]!r}>'


class PollOption(db.Model):
    __tablename__ = 'poll_options'

    id = db.Column(db.Integer, primary_key=True)
    poll_id = db.Column(db.Integer, db.ForeignKey('polls.id'),
                        nullable=False, index=True)
    text = db.Column(db.String(200), nullable=False)
    sort_order = db.Column(db.Integer, default=0)

    votes = db.relationship('PollVote', backref='option',
                            lazy='dynamic',
                            cascade='all, delete-orphan')

    @property
    def vote_count(self):
        return self.votes.count()


class PollVote(db.Model):
    """One row per (user, poll) — uniqueness enforced to prevent duplicate votes."""
    __tablename__ = 'poll_votes'

    id = db.Column(db.Integer, primary_key=True)
    poll_id = db.Column(db.Integer, db.ForeignKey('polls.id'),
                        nullable=False, index=True)
    option_id = db.Column(db.Integer, db.ForeignKey('poll_options.id'),
                          nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                        nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (db.UniqueConstraint('poll_id', 'user_id',
                                           name='uq_poll_vote_user'),)

    user = db.relationship('User', backref='poll_votes')


class ChatBan(db.Model):
    """Bans on users in MRC chat rooms — global or per-room.

    A NULL `room` value means a global ban (kicked from all rooms). expires_at
    NULL means permanent. The MRC bridge consults this table on each message
    and refuses traffic from banned users."""
    __tablename__ = 'chat_bans'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                        nullable=False, index=True)
    room = db.Column(db.String(80), index=True)
    reason = db.Column(db.Text)
    issued_by_id = db.Column(db.Integer, db.ForeignKey('users.id'))
    expires_at = db.Column(db.DateTime, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow,
                           nullable=False, index=True)

    user = db.relationship('User', foreign_keys=[user_id], backref='chat_bans')
    issued_by = db.relationship('User', foreign_keys=[issued_by_id])

    @property
    def is_active(self):
        if self.expires_at is None:
            return True
        return datetime.utcnow() < self.expires_at

    def __repr__(self):
        return f'<ChatBan user={self.user_id} room={self.room}>'


# ---------------------------------------------------------------------------
# Phase 8: File areas (FidoNet file echos), shoutbox, saved messages, etc.
# ---------------------------------------------------------------------------

class FileArea(db.Model):
    """A FidoNet file echo (or local file area).

    File areas group hatched/uploaded files by topic — e.g. FILES.GAMES,
    FILES.UTILS, MAGAZINES. The TIC processor looks up an area by `tag` and
    files matching binaries here. Local-only areas have network_id NULL."""
    __tablename__ = 'file_areas'

    id = db.Column(db.Integer, primary_key=True)
    network_id = db.Column(db.Integer, db.ForeignKey('echomail_networks.id'),
                           index=True)
    tag = db.Column(db.String(80), nullable=False, unique=True, index=True)
    name = db.Column(db.String(120))
    description = db.Column(db.Text)
    storage_path = db.Column(db.String(500))      # absolute dir for binaries
    is_active = db.Column(db.Boolean, default=True)
    is_subscribed = db.Column(db.Boolean, default=True)   # receive from upstream
    is_sysop_only = db.Column(db.Boolean, default=False)
    min_access_level = db.Column(db.Integer, default=10)
    # Minimum level to upload to this area. NULL means "same as min_access_level".
    min_write_level = db.Column(db.Integer, nullable=True, default=None)
    upload_permission = db.Column(db.String(20), default='users')
    # upload_permission values: 'users' / 'sysop' / 'none'
    password = db.Column(db.String(80))           # optional area password
    # When this file area is the network's nodelist distribution echo (e.g.
    # Z1DAILY for FidoNet, tqwinfo for TQWnet), inbound TICs are unpacked
    # and the nodelist text is auto-imported into the Nodelist table —
    # tagged with `nodelist_domain` so `/nodelist/?domain=tqwnet` filters work.
    is_nodelist_source = db.Column(db.Boolean, default=False)
    nodelist_domain = db.Column(db.String(40))    # e.g. 'tqwnet', 'fidonet'
    # WaZOO FREQ (FTS-0006) opt-in -- see echomail/freq.py. Off by default:
    # a peer's inbound .REQ file only ever gets matched against areas that
    # explicitly turned this on, same posture as every other file-area
    # access gate in this model. freq_password, if set, must be supplied
    # via the .REQ line's "!password" syntax to match anything here.
    freq_enabled = db.Column(db.Boolean, default=False)
    freq_password = db.Column(db.String(80))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    # Grouping + stable numbering, same shape as Game.category/sort_order
    # (features/games.py's own GameManager.show_door_menu() -- a plain
    # string bucket matching FileAreaCategory.slug below, not an FK, same
    # established convention Game.category already uses). Added because
    # file areas had NO grouping concept at all until a sysop pointed out
    # this exact gap ("file areas - i just realized we dont have
    # sub-menus").
    category = db.Column(db.String(50), default='other')
    sort_order = db.Column(db.Integer, default=0)

    network = db.relationship('EchomailNetwork',
                              backref=db.backref('file_areas', lazy='dynamic',
                                                 cascade='all, delete-orphan'))

    def __repr__(self):
        return f'<FileArea {self.tag}>'


class FileAreaCategory(db.Model):
    """Sysop-managed file-area categories (e.g. Games, Utils, Mags) --
    directly mirrors GameCategory above (same name/slug/sort_order/
    as_submenu shape, same drag-and-drop admin + stable-numbering
    terminal treatment), adapted for file areas instead of doors."""
    __tablename__ = 'file_area_categories'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), nullable=False)
    slug = db.Column(db.String(80), unique=True, nullable=False)
    sort_order = db.Column(db.Integer, default=0)
    # Off by default -- same meaning as GameCategory.as_submenu: when on,
    # the file-area list shows this category as a single selectable line
    # (picking it opens a second-level menu of just that category's
    # areas) instead of expanding its areas inline under a header.
    as_submenu = db.Column(db.Boolean, nullable=False, default=False)

    def __repr__(self):
        return f'<FileAreaCategory {self.name}>'


class ShoutboxPost(db.Model):
    """One-line shouts posted to the site-wide shoutbox visible on the home page."""
    __tablename__ = 'shoutbox_posts'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                        nullable=False, index=True)
    text = db.Column(db.String(280), nullable=False)
    is_hidden = db.Column(db.Boolean, default=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow,
                           nullable=False, index=True)

    user = db.relationship('User', backref=db.backref('shouts', lazy='dynamic',
                                                      cascade='all, delete-orphan'))

    def __repr__(self):
        return f'<ShoutboxPost #{self.id} by {self.user_id}>'


class SavedMessage(db.Model):
    """User-saved bookmarks of messages (echomail / netmail / board posts).

    `kind` discriminates which table the `target_id` references:
        'echomail' -> EchomailMessage.id
        'netmail'  -> NetmailMessage.id
        'post'     -> Post.id (board)
        'pm'       -> Message.id (private message)
    """
    __tablename__ = 'saved_messages'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                        nullable=False, index=True)
    kind = db.Column(db.String(16), nullable=False, index=True)
    target_id = db.Column(db.Integer, nullable=False, index=True)
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow,
                           nullable=False, index=True)

    user = db.relationship('User', backref=db.backref('saved_msgs', lazy='dynamic',
                                                      cascade='all, delete-orphan'))

    __table_args__ = (
        db.UniqueConstraint('user_id', 'kind', 'target_id',
                            name='uq_saved_msg_user_kind_target'),
    )

    def __repr__(self):
        return f'<SavedMessage user={self.user_id} {self.kind}#{self.target_id}>'


class MessageSlug(db.Model):
    """Short permalink slug for any kind of message — sharable URL.

    Generates a short opaque token (6-8 chars, base62) on first request for
    a message, stored here. Subsequent shares of the same message reuse the
    token. URL: /m/<slug>"""
    __tablename__ = 'message_slugs'

    id = db.Column(db.Integer, primary_key=True)
    slug = db.Column(db.String(16), unique=True, nullable=False, index=True)
    kind = db.Column(db.String(16), nullable=False)        # echomail/netmail/post/pm
    target_id = db.Column(db.Integer, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey('users.id'))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (db.UniqueConstraint('kind', 'target_id',
                                           name='uq_message_slug_target'),)

    def __repr__(self):
        return f'<MessageSlug {self.slug} -> {self.kind}#{self.target_id}>'


class FileEchoSubscription(db.Model):
    """Downstream peer subscriptions for FidoNet file echo distribution.

    A row says: send all hatched files in `file_area_id` onward to FTN address
    `peer_address`. Used by the TIC hatch-out queue to compute the SEEN-BY /
    PATH lines and the recipients list when re-broadcasting an inbound TIC.
    """
    __tablename__ = 'file_echo_subscriptions'

    id = db.Column(db.Integer, primary_key=True)
    file_area_id = db.Column(db.Integer, db.ForeignKey('file_areas.id'),
                             nullable=False, index=True)
    peer_address = db.Column(db.String(60), nullable=False, index=True)
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    file_area = db.relationship('FileArea', backref=db.backref('subscriptions',
                                                               lazy='dynamic',
                                                               cascade='all, delete-orphan'))

    __table_args__ = (db.UniqueConstraint('file_area_id', 'peer_address',
                                           name='uq_file_echo_sub'),)


class HatchQueue(db.Model):
    """Outbound TIC + binary queued for delivery to a downstream peer.

    The poller / binkp client picks `pending` rows for a peer, builds a TIC
    file referencing the binary, sends both, and flips status to `sent`.
    Failures bump retry_count; we cap at retry_max and mark `failed`."""
    __tablename__ = 'hatch_queue'

    id = db.Column(db.Integer, primary_key=True)
    file_area_id = db.Column(db.Integer, db.ForeignKey('file_areas.id'),
                             nullable=False, index=True)
    peer_address = db.Column(db.String(60), nullable=False, index=True)
    binary_path = db.Column(db.String(500), nullable=False)
    filename = db.Column(db.String(120), nullable=False)
    description = db.Column(db.Text)
    crc32 = db.Column(db.String(16))
    size_bytes = db.Column(db.BigInteger)
    seenby = db.Column(db.Text)              # JSON of inherited SEEN-BY entries
    path = db.Column(db.Text)                # JSON of inherited PATH entries
    status = db.Column(db.String(16), default='pending', index=True)
    # status: pending / sent / failed
    retry_count = db.Column(db.Integer, default=0)
    error_message = db.Column(db.Text)
    queued_at = db.Column(db.DateTime, default=datetime.utcnow,
                          nullable=False, index=True)
    sent_at = db.Column(db.DateTime)

    # Delivery flavor, mirroring NetmailMessage.is_crash/is_hold -- file-
    # echo/TIC distribution had no such concept at all before this (only
    # point-to-point netmail did). is_crash triggers an immediate out-of-
    # schedule delivery attempt to this row's peer right when it's queued
    # (see tic.hatch_local_file()); is_hold excludes the row from OUR OWN
    # outbound dial-out (poller.py's _run_client/_run_node_client) so it
    # only ships when the peer polls IN to us -- real FTN hold-for-pickup
    # semantics, not just an informational flag. Unlike NetmailMessage
    # there's no is_direct: neither flag set already means "send on the
    # next normal scheduled poll," which is exactly what "direct" means.
    is_crash = db.Column(db.Boolean, default=False, nullable=False)
    is_hold = db.Column(db.Boolean, default=False, nullable=False)

    file_area = db.relationship('FileArea')

    def __repr__(self):
        return f'<HatchQueue {self.filename} -> {self.peer_address}>'


class FreqRequest(db.Model):
    """Outbound WaZOO FREQ (FTS-0006) -- ANetBBS itself requesting a
    file FROM a peer, the reverse direction of echomail/freq.py's
    process_inbound_req(). Queued here by a sysop; sent as a .REQ file
    the next time we dial (or are dialed by) `target_address` -- see
    binkp.py/binkp_server.py's send-side wiring. Any files the peer
    sends back arrive as ordinary inbound files on a later
    poll/session, same as any other inbound transfer -- there is no
    same-session reply for a FREQ we send either, matching the
    asymmetric-timing note in freq.py's module docstring.
    """
    __tablename__ = 'freq_requests'

    id = db.Column(db.Integer, primary_key=True)
    target_address = db.Column(db.String(60), nullable=False, index=True)
    filename_pattern = db.Column(db.String(120), nullable=False)
    password = db.Column(db.String(80))
    status = db.Column(db.String(16), default='pending', index=True)
    # status: pending / sent / failed
    error_message = db.Column(db.Text)
    requested_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    sent_at = db.Column(db.DateTime)

    requested_by = db.relationship('User')

    def __repr__(self):
        return f'<FreqRequest {self.filename_pattern} from {self.target_address}>'


class SysopBroadcast(db.Model):
    """Sysop one-line announcements pushed to all online users in real time.

    The web stores them so users joining later can still see recent
    broadcasts; the telnet/SSH/rlogin sessions render them on their next
    menu loop. Marking expires_at lets old broadcasts auto-hide."""
    __tablename__ = 'sysop_broadcasts'

    id = db.Column(db.Integer, primary_key=True)
    sender_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                          nullable=False, index=True)
    text = db.Column(db.Text, nullable=False)
    expires_at = db.Column(db.DateTime, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow,
                           nullable=False, index=True)

    sender = db.relationship('User')

    def __repr__(self):
        return f'<SysopBroadcast #{self.id} by {self.sender_id}>'


class SysopPage(db.Model):
    """A user-initiated 'page sysop' — surfaces as a real-time toast on
    sysop browser tabs and stays in this table for follow-up."""
    __tablename__ = 'sysop_pages'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                        nullable=False, index=True)
    service = db.Column(db.String(20))           # web/telnet/ssh/rlogin
    message = db.Column(db.Text)
    answered = db.Column(db.Boolean, default=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow,
                           nullable=False, index=True)
    answered_at = db.Column(db.DateTime)

    user = db.relationship('User')

    def __repr__(self):
        return f'<SysopPage #{self.id} by {self.user_id} answered={self.answered}>'


class SitePage(db.Model):
    """Sysop-editable static-ish page content. Used for the BBS history page,
    welcome screen, etc. Looked up by `slug`; content is Markdown."""
    __tablename__ = 'site_pages'

    id = db.Column(db.Integer, primary_key=True)
    slug = db.Column(db.String(40), unique=True, nullable=False, index=True)
    title = db.Column(db.String(200), nullable=False)
    content_md = db.Column(db.Text, default='')
    updated_by_id = db.Column(db.Integer, db.ForeignKey('users.id'))
    updated_at = db.Column(db.DateTime, default=datetime.utcnow,
                           onupdate=datetime.utcnow)

    updated_by = db.relationship('User')

    def __repr__(self):
        return f'<SitePage {self.slug}>'


class PeerBbs(db.Model):
    """A known peer BBS we can finger / send telegrams to.

    The cross-BBS presence aggregator queries each peer's finger service
    periodically and caches who's online so users can see activity across
    the BBS network — Synchronet-style "active sysops" feel."""
    __tablename__ = 'peer_bbses'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    hostname = db.Column(db.String(160), nullable=False, unique=True, index=True)
    finger_port = db.Column(db.Integer, default=79)
    telnet_port = db.Column(db.Integer, default=23)
    web_url = db.Column(db.String(400))
    location = db.Column(db.String(120))
    software = db.Column(db.String(80))
    ftn_address = db.Column(db.String(60))
    description = db.Column(db.Text)
    is_active = db.Column(db.Boolean, default=True)
    is_approved = db.Column(db.Boolean, default=True)
    # Real gap found in a security/performance audit: every other
    # *_user_id column in this file references db.ForeignKey('users.id')
    # -- this one was a bare Integer column, missing that reference.
    # Nullable (like from_user_id/to_user_id elsewhere) since a peer
    # can be seeded/added directly by an admin with no submitting user.
    submitted_by_user_id = db.Column(db.Integer, db.ForeignKey('users.id'))
    last_polled_at = db.Column(db.DateTime)
    last_response = db.Column(db.Text)
    last_error = db.Column(db.Text)
    online_count = db.Column(db.Integer, default=0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def __repr__(self):
        return f'<PeerBbs {self.name} {self.hostname}>'


class ExternalBbsCache(db.Model):
    """Cached entries from external BBS directories (TelnetBBSGuide, IPTIA).

    Refreshed in the background every 6 hours or on admin demand.
    source values: 'telnetbbsguide', 'iptia'
    """
    __tablename__ = 'external_bbs_cache'

    id           = db.Column(db.Integer, primary_key=True)
    source       = db.Column(db.String(30), nullable=False, index=True)
    name         = db.Column(db.String(200), nullable=False)
    telnet_host  = db.Column(db.String(200))
    telnet_port  = db.Column(db.Integer, default=23)
    web_url      = db.Column(db.String(400))
    location     = db.Column(db.String(200))
    software     = db.Column(db.String(80))
    sysop        = db.Column(db.String(120))
    description  = db.Column(db.Text)
    cached_at    = db.Column(db.DateTime, default=datetime.utcnow, index=True)

    def __repr__(self):
        return f'<ExternalBbsCache {self.source} {self.name}>'


class UserAccessFlags(db.Model):
    """Per-user feature suspension flags — sysop sets these to restrict access.

    All flags default False (no restriction). Rows are created on first save,
    so existing users without a row are treated as fully unrestricted.
    New table — safe for db.create_all() on upgrade, no ALTER TABLE needed."""
    __tablename__ = 'user_access_flags'

    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), primary_key=True)
    no_echomail = db.Column(db.Boolean, default=False, nullable=False)
    no_mrc      = db.Column(db.Boolean, default=False, nullable=False)
    no_irc      = db.Column(db.Boolean, default=False, nullable=False)
    no_games    = db.Column(db.Boolean, default=False, nullable=False)
    no_qwk      = db.Column(db.Boolean, default=False, nullable=False)
    no_files    = db.Column(db.Boolean, default=False, nullable=False)
    updated_at  = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    updated_by  = db.Column(db.String(80))

    user = db.relationship('User', backref=db.backref('access_flags', uselist=False))


class UserNote(db.Model):
    """Private sysop note attached to a user account.

    Visible only to admins via /admin/users/<id>/notes. Useful for tracking
    moderation history, contact attempts, "this user is a regular Echomail
    contributor", etc."""
    __tablename__ = 'user_notes'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                        nullable=False, index=True)
    author_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                          nullable=False, index=True)
    note = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow,
                           nullable=False, index=True)

    user = db.relationship('User', foreign_keys=[user_id], backref='notes_about')
    author = db.relationship('User', foreign_keys=[author_id])

    def __repr__(self):
        return f'<UserNote about={self.user_id} by={self.author_id}>'


class EchomailLastRead(db.Model):
    """Per-(user, area) lastread pointer. Faster than scanning EchomailReadStatus.

    Stores the highest message_id the user has seen in each area. Used by
    the "next unread" jump to skip straight to where they left off."""
    __tablename__ = 'echomail_lastread'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                        nullable=False, index=True)
    area_id = db.Column(db.Integer, db.ForeignKey('echo_areas.id'),
                        nullable=False, index=True)
    # Real gap found in a security/performance audit: QWKNodeLastSent
    # (below) has the exact same "highest EchomailMessage.id seen" shape
    # in its own last_message_id column and correctly declares a real
    # ForeignKey('echomail_messages.id') -- this sibling column never
    # got the same FK, just a bare Integer. Nullable (unchanged): NULL
    # still means "subscribed/tracked but nothing read yet".
    last_message_id = db.Column(db.Integer, db.ForeignKey('echomail_messages.id'),
                                nullable=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow,
                           onupdate=datetime.utcnow)

    __table_args__ = (db.UniqueConstraint('user_id', 'area_id',
                                           name='uq_lastread_user_area'),)


class CalendarEvent(db.Model):
    """Sysop-managed calendar event. All times UTC."""
    __tablename__ = 'calendar_events'

    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text)
    starts_at = db.Column(db.DateTime, nullable=False, index=True)
    ends_at = db.Column(db.DateTime)
    location = db.Column(db.String(200))
    is_published = db.Column(db.Boolean, default=True, index=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                              nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    created_by = db.relationship('User')


class FileQueueEntry(db.Model):
    """Private contributions and their publication/review history."""
    __tablename__ = 'file_queue'

    id = db.Column(db.Integer, primary_key=True)
    file_area_id = db.Column(db.Integer, db.ForeignKey('file_areas.id'),
                             nullable=True, index=True)
    # A top-level gallery contribution has no area. One successful
    # approval links to one existing FileUpload rather than duplicating
    # its record/storage or losing the original contributor.
    published_upload_id = db.Column(db.Integer, db.ForeignKey('file_uploads.id'),
                                    nullable=True, unique=True, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                        nullable=False, index=True)
    filename = db.Column(db.String(255), nullable=False)
    quarantine_path = db.Column(db.String(500), nullable=False)
    description = db.Column(db.Text)
    size_bytes = db.Column(db.BigInteger)
    status = db.Column(db.String(16), default='pending', index=True)
    reviewed_by_id = db.Column(db.Integer, db.ForeignKey('users.id'))
    reviewed_at = db.Column(db.DateTime)
    rejection_reason = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow,
                           nullable=False, index=True)

    file_area = db.relationship('FileArea')
    published_upload = db.relationship('FileUpload', foreign_keys=[published_upload_id])
    user = db.relationship('User', foreign_keys=[user_id])
    reviewed_by = db.relationship('User', foreign_keys=[reviewed_by_id])


class GeminiCapsule(db.Model):
    """Per-user Gemini (gemtext) capsule — small static page exposed at
    /gemini/<username>. Sysop can also publish a site-wide capsule."""
    __tablename__ = 'gemini_capsules'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                        unique=True, nullable=False, index=True)
    title = db.Column(db.String(120))
    content = db.Column(db.Text)             # raw gemtext
    is_published = db.Column(db.Boolean, default=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow,
                           onupdate=datetime.utcnow)

    user = db.relationship('User', backref=db.backref('gemini_capsule',
                                                      uselist=False,
                                                      cascade='all, delete-orphan'))


class WordFilter(db.Model):
    """Naughty-word filter — replace matched terms with ****."""
    __tablename__ = 'word_filters'

    id = db.Column(db.Integer, primary_key=True)
    pattern = db.Column(db.String(80), unique=True, nullable=False)
    replacement = db.Column(db.String(80), default='****')
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class Notification(db.Model):
    """In-app notification for a user — @mentions, replies, sysop pings."""
    __tablename__ = 'notifications'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                        nullable=False, index=True)
    kind = db.Column(db.String(32), nullable=False, index=True)
    title = db.Column(db.String(200))
    body = db.Column(db.Text)
    target_url = db.Column(db.String(500))
    is_read = db.Column(db.Boolean, default=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow,
                           nullable=False, index=True)

    user = db.relationship('User', backref=db.backref('notifications',
                                                      lazy='dynamic'))


class PostReaction(db.Model):
    """User reaction to a board post — one row per (user, post, kind).

    `kind` is a slug: 'like', 'heart', 'lol', 'wow', 'sad'."""
    __tablename__ = 'post_reactions'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                        nullable=False, index=True)
    post_id = db.Column(db.Integer, db.ForeignKey('posts.id'),
                        nullable=False, index=True)
    kind = db.Column(db.String(20), nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    user = db.relationship('User')
    post = db.relationship('Post', backref='reactions')

    __table_args__ = (db.UniqueConstraint('user_id', 'post_id', 'kind',
                                           name='uq_post_reaction'),)


class Webhook(db.Model):
    """Outbound webhook — POST JSON to a URL when an event fires.

    `event` is one of: shout, post, bulletin, login, achievement, broadcast,
    sysop_page, echomail -- see docs/23-webhooks.md for what payload keys
    each one actually sends (they differ per event; there is no universal
    placeholder set). `template` is an optional JSON body using {key}
    placeholders substituted from that event's payload; blank uses the
    default json.dumps(payload) shape."""
    __tablename__ = 'webhooks'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    url = db.Column(db.String(500), nullable=False)
    event = db.Column(db.String(40), nullable=False, index=True)
    method = db.Column(db.String(10), default='POST')
    template = db.Column(db.Text)
    secret = db.Column(db.String(120))
    is_active = db.Column(db.Boolean, default=True)
    last_called_at = db.Column(db.DateTime)
    last_status = db.Column(db.Integer)
    last_error = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    # Real gap found in a full message-boards security audit: 'post'
    # webhooks fired for EVERY board with no way to scope one to a
    # single board -- an admin wiring up a public "new post" Discord/
    # Slack mirror also silently mirrored sysop-only/VIP-restricted
    # board content to that external channel. NULL (the default) means
    # "all boards", matching the pre-existing behavior for anyone who
    # already has one configured. Only meaningful for event='post';
    # fire() ignores it for every other event type.
    board_id = db.Column(db.Integer, db.ForeignKey('boards.id'), nullable=True)
    board = db.relationship('Board')


class SocialPost(db.Model):
    """A queued Bluesky/Mastodon post, generated from a notable in-app
    event (a new #1 leaderboard score, a round-number BBS milestone).
    Deliberately queue-then-approve, not auto-post: a sysop reviews,
    optionally edits the caption, and either approves (posts to every
    configured+enabled platform right then) or skips. See
    features/social_queue.py for what creates these rows and
    web/social_admin.py for the review UI.

    dedupe_key prevents the same event queuing twice -- e.g.
    'high_score:<game_id>:<game_score_id>' or 'milestone:users:500' --
    enforced with a unique index rather than trusting every call site to
    check first.
    """
    __tablename__ = 'social_posts'

    id = db.Column(db.Integer, primary_key=True)
    trigger_kind = db.Column(db.String(20), nullable=False)   # 'high_score' | 'milestone'
    trigger_label = db.Column(db.String(200))                 # human-readable, e.g. "Snake -- new #1"
    dedupe_key = db.Column(db.String(200), unique=True, nullable=False)
    text = db.Column(db.Text, nullable=False)                 # editable caption
    image_path = db.Column(db.String(500))                    # PNG under data/social_posts/
    status = db.Column(db.String(20), default='pending', nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    posted_at = db.Column(db.DateTime)
    result_json = db.Column(db.Text)   # {"bluesky": "https://...", "mastodon": "error: ..."}

    def __repr__(self):
        return f'<SocialPost {self.id} {self.trigger_kind} {self.status}>'


class Achievement(db.Model):
    """A badge a user can earn. Defined here so sysop sees the catalog."""
    __tablename__ = 'achievements'

    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(40), unique=True, nullable=False, index=True)
    name = db.Column(db.String(120), nullable=False)
    description = db.Column(db.Text)
    icon = db.Column(db.String(40))     # bootstrap-icon class fragment
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class UserAchievement(db.Model):
    """Award row — user X earned achievement Y at time Z."""
    __tablename__ = 'user_achievements'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                        nullable=False, index=True)
    achievement_id = db.Column(db.Integer, db.ForeignKey('achievements.id'),
                               nullable=False, index=True)
    earned_at = db.Column(db.DateTime, default=datetime.utcnow,
                          nullable=False, index=True)

    user = db.relationship('User', backref='achievements_earned')
    achievement = db.relationship('Achievement')

    __table_args__ = (db.UniqueConstraint('user_id', 'achievement_id',
                                           name='uq_user_achievement'),)


class UserSSHKey(db.Model):
    """A registered OpenSSH public key that can log a user straight in
    over SSH with no password prompt at all -- see
    anetbbs/core/ssh_server.py's validate_public_key() and
    anetbbs/core/user_manager.py's authenticate_by_public_key().

    The fingerprint (not the raw key text) is what auth actually
    checks against on every connection -- computed the same way both
    at registration time (Profile -> Security) and at connection time
    (asyncssh's own key.get_fingerprint()), so the two can never drift
    out of sync with each other. globally unique: a key can only ever
    be registered to one account, so a leaked/reused key can't grant
    access to a second account behind a sysop's back.
    """
    __tablename__ = 'user_ssh_keys'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                        nullable=False, index=True)
    public_key = db.Column(db.Text, nullable=False)
    fingerprint = db.Column(db.String(100), nullable=False,
                            unique=True, index=True)
    label = db.Column(db.String(100))
    created_at = db.Column(db.DateTime, default=datetime.utcnow,
                           nullable=False)

    user = db.relationship('User', backref='ssh_keys')

    def __repr__(self):
        return f'<UserSSHKey {self.fingerprint} user={self.user_id}>'


class MotdEntry(db.Model):
    """Random message-of-the-day pool. Login screens show one at random."""
    __tablename__ = 'motd_entries'

    id = db.Column(db.Integer, primary_key=True)
    text = db.Column(db.Text, nullable=False)
    weight = db.Column(db.Integer, default=1)
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class Tagline(db.Model):
    """Shared random-tagline pool (classic BBS feature) -- distinct from
    User.tagline (a single fixed FTN-style line a user sets once in their
    profile, auto-appended unconditionally to netmail/echomail) and from
    User.signature (shown at read time, never stored in the body). This
    is an opt-in-per-message pool of short one-liners; when a sysop/user
    checks "add a random tagline" while composing ANY message (local
    board post/reply, private message, netmail, echomail — terminal or
    web), one entry is picked at random and appended."""
    __tablename__ = 'taglines'

    id = db.Column(db.Integer, primary_key=True)
    text = db.Column(db.String(200), nullable=False)
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


    def localized_text(self, language=None, *, translations=None):
        """Resolve stock text for a composer; never mutate the canonical row."""
        from .features.tagline_catalogue import STOCK_TAGLINE_KEYS
        key = STOCK_TAGLINE_KEYS.get(self.text)
        if key is None:
            return self.text
        if translations is not None:
            return translations.get(key, self.text)
        from .features.i18n import translate
        return translate(key, self.text, _language=language)


def get_random_tagline(language=None):
    """Return one random active Tagline's text, or None if the pool is
    empty/all disabled. Shared helper for every compose path (web routes
    + the terminal ANEdit editor) so the selection logic lives in one
    place."""
    import random
    pool = Tagline.query.filter_by(is_active=True).all()
    return random.choice(pool).localized_text(language) if pool else None


def get_active_taglines():
    """Return every active Tagline, for a browsable picker (web <select>
    listbox / terminal lightbar) -- reported live ("you should be able
    to pick from a scrollable list, not just a random one. So you should
    be able to see it"), replacing the earlier "add a random one, blind"
    UX with an explicit browse-and-choose one."""
    return Tagline.query.filter_by(is_active=True).order_by(Tagline.text).all()


def get_active_tagline_choices(language=None):
    """Detached (id, label) choices, using one batched translation lookup.

    Native sessions must pass their account language explicitly: they have
    no HTTP current_user. Close the app context before waiting on terminal I/O.
    """
    from .features.i18n import current_language, get_translations
    from .features.tagline_catalogue import STOCK_TAGLINE_KEYS
    language = current_language() if language is None else language
    # Plain (id, text) rows, not ORM objects: building 200+ Tagline
    # instances for every post was about 4% of the terminal server's CPU
    # under load. Same order and filter as get_active_taglines().
    rows = (db.session.query(Tagline.id, Tagline.text)
            .filter_by(is_active=True)
            .order_by(Tagline.text).all())
    keys = {STOCK_TAGLINE_KEYS[text] for _id, text in rows
            if text in STOCK_TAGLINE_KEYS}
    translations = get_translations(language, keys)
    return [(tid, translations.get(STOCK_TAGLINE_KEYS[text], text)
             if text in STOCK_TAGLINE_KEYS else text)
            for tid, text in rows]


def format_tagline_append(tagline_text):
    """Classic Fidonet/Usenet '-- ' signature-separator format, so mail
    readers that recognize it can fold/hide it like a real signature."""
    return f'\n\n-- \n{tagline_text}\n'


_ANSI_SUBJECT_TAG = '[ANSI]'


def maybe_tag_ansi_subject(subject, body):
    """Prepend '[ANSI] ' to *subject* when *body* contains real ANSI
    escape sequences, so a reader on a non-ANSI-capable client (or just
    skimming a message list) knows to expect colored/box-drawing content
    before opening it -- rather than being surprised by garbled-looking
    escape codes or CP437 art that doesn't render on their client.

    A plain substring check for the CSI introducer ('\\x1b[') is the
    right signal here, not a CP437-block-character check: box-drawing
    characters alone show up constantly in ordinary quoted replies and
    taglines and don't need a warning; real ANSI escape sequences are
    what actually break on a client that can't interpret them.

    Idempotent (never double-tags an already-tagged subject) and
    case-insensitive on the existing tag so a reply to an already-tagged
    subject doesn't accumulate '[ANSI] [ANSI] ...'. Returns *subject*
    unchanged when body has no ANSI content, or is falsy.
    """
    if not body or '\x1b[' not in body:
        return subject
    subject = subject or ''
    if subject.upper().startswith(_ANSI_SUBJECT_TAG):
        return subject
    return f'{_ANSI_SUBJECT_TAG} {subject}'.rstrip()


class CallerLog(db.Model):
    """Per-login record — who connected, from where, on what protocol."""
    __tablename__ = 'caller_log'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), index=True)
    username = db.Column(db.String(80))
    service = db.Column(db.String(20))
    ip_address = db.Column(db.String(45))
    country = db.Column(db.String(60))
    duration_seconds = db.Column(db.Integer)
    started_at = db.Column(db.DateTime, default=datetime.utcnow,
                           nullable=False, index=True)
    # InterBBS Last Callers (anetbbs/echomail/interbbs_sync.py) -- same
    # shape/meaning as WallPost.origin_bbs/remote_msg_id. NULL = local
    # login. ip_address is NEVER populated for imported rows (privacy --
    # no precedent anywhere in this codebase for cross-BBS IP sharing).
    origin_bbs = db.Column(db.String(100), nullable=True)
    remote_msg_id = db.Column(db.String(100), nullable=True, index=True, unique=True)


class DialoutDestination(db.Model):
    """A registered remote BBS for the telnet/SSH dial-out menu.

    Sysop maintains the list via /admin/dialout. Users see the directory
    when picking 'Dial Out' from the BBS menu."""
    __tablename__ = 'dialout_destinations'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    hostname = db.Column(db.String(160), nullable=False)
    port = db.Column(db.Integer, default=23)
    protocol = db.Column(db.String(16), default='telnet')
    description = db.Column(db.Text)
    sort_order = db.Column(db.Integer, default=100)
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class SharedFileLink(db.Model):
    """Anonymous-access token for a file in a file area.

    Used to share a download URL with someone who isn't a registered user
    of this BBS. Token is opaque, optionally with an expiry and a
    download-count limit. Audit log of accesses kept for the sysop."""
    __tablename__ = 'shared_file_links'

    id = db.Column(db.Integer, primary_key=True)
    token = db.Column(db.String(32), unique=True, nullable=False, index=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                              nullable=False, index=True)
    file_area_id = db.Column(db.Integer, db.ForeignKey('file_areas.id'),
                             nullable=False, index=True)
    filename = db.Column(db.String(255), nullable=False)
    note = db.Column(db.String(200))
    expires_at = db.Column(db.DateTime, index=True)
    max_downloads = db.Column(db.Integer)               # null = unlimited
    download_count = db.Column(db.Integer, default=0)
    last_accessed_at = db.Column(db.DateTime)
    last_accessed_ip = db.Column(db.String(45))
    is_revoked = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow,
                           nullable=False, index=True)

    creator = db.relationship('User')
    file_area = db.relationship('FileArea')

    @property
    def is_valid(self):
        if self.is_revoked:
            return False
        if self.expires_at and self.expires_at <= datetime.utcnow():
            return False
        if self.max_downloads is not None and \
                (self.download_count or 0) >= self.max_downloads:
            return False
        return True


class AnsiArt(db.Model):
    """Reusable ANSI art piece — created via the web editor.

    Stored two ways:
        grid_json    JSON-encoded {width, height, cells: [...]} for editor reload
        ansi_text    pre-rendered escape-coded text for serving to telnet
    """
    __tablename__ = 'ansi_art'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    slug = db.Column(db.String(80), unique=True, nullable=False, index=True)
    description = db.Column(db.Text)
    width = db.Column(db.Integer, default=80)
    height = db.Column(db.Integer, default=25)
    grid_json = db.Column(db.Text)
    ansi_text = db.Column(db.Text)
    created_by_id = db.Column(db.Integer, db.ForeignKey('users.id'))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow,
                           onupdate=datetime.utcnow)

    created_by = db.relationship('User')

    def __repr__(self):
        return f'<AnsiArt {self.slug}>'


class Postcard(db.Model):
    """A shareable ANSI/PETSCII "postcard" -- any logged-in user's own
    art, made with the same grid editor as AnsiArt (web/ansi_editor.py),
    published at a public, no-login `/postcards/<slug>` link with a PNG
    export for off-platform sharing (social media, etc).

    Deliberately a SEPARATE table from AnsiArt rather than a shared one
    with a "user-made" flag: AnsiArt backs admin-curated, reusable BBS
    assets (menu banners, welcome/goodbye screens) and its own admin
    index page lists every row with no filter -- mixing in an arbitrary
    volume of user-made postcards would flood that sysop tool. Same
    storage shape as AnsiArt (grid_json for reload, ansi_text
    pre-rendered for telnet/download) since it's built by the exact same
    editor engine.
    """
    __tablename__ = 'postcards'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    slug = db.Column(db.String(80), unique=True, nullable=False, index=True)
    width = db.Column(db.Integer, default=60)
    height = db.Column(db.Integer, default=20)
    grid_json = db.Column(db.Text)
    ansi_text = db.Column(db.Text)
    # index=True -- real gap found in a security/performance audit:
    # web/postcards.py's "my postcards" listing (any logged-in user's
    # own postcards page, visited routinely) filters on this column
    # directly (`Postcard.query.filter_by(created_by_id=...)`), and it
    # was previously unindexed like every other FK column here except
    # slug.
    created_by_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                              nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow,
                           onupdate=datetime.utcnow)

    created_by = db.relationship('User')

    def __repr__(self):
        return f'<Postcard {self.slug}>'


class IrcChannelLog(db.Model):
    """Per-channel IRC log lines. Sysop opt-in via env var IRC_LOG_CHANNELS."""
    __tablename__ = 'irc_channel_logs'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), index=True)
    server = db.Column(db.String(120), index=True)
    channel = db.Column(db.String(80), index=True)
    nick = db.Column(db.String(40))
    kind = db.Column(db.String(16))   # message, action, join, part, etc.
    text = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow,
                           nullable=False, index=True)


class UserBlock(db.Model):
    """One user blocking another. Blocked target cannot send PMs to the
    blocker; @mentions of the blocker by the target are suppressed; and
    the UI can dim posts authored by blocked users."""
    __tablename__ = 'user_blocks'

    id = db.Column(db.Integer, primary_key=True)
    blocker_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                           nullable=False, index=True)
    blocked_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                           nullable=False, index=True)
    reason = db.Column(db.String(280))
    created_at = db.Column(db.DateTime, default=datetime.utcnow,
                           nullable=False, index=True)

    blocker = db.relationship('User', foreign_keys=[blocker_id],
                              backref=db.backref('blocks_made', lazy='dynamic'))
    blocked = db.relationship('User', foreign_keys=[blocked_id],
                              backref=db.backref('blocked_by', lazy='dynamic'))

    __table_args__ = (db.UniqueConstraint('blocker_id', 'blocked_id',
                                          name='uq_user_block'),)


class BoardModerator(db.Model):
    """Many-to-many: a user is a moderator of a board.

    Moderators can delete posts/replies in their board (in addition to
    sysops/admins). Sysop assigns moderators in /admin/boards/<id>/moderators."""
    __tablename__ = 'board_moderators'

    id = db.Column(db.Integer, primary_key=True)
    board_id = db.Column(db.Integer, db.ForeignKey('boards.id'),
                         nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                        nullable=False, index=True)
    granted_at = db.Column(db.DateTime, default=datetime.utcnow,
                           nullable=False)

    board = db.relationship('Board', backref=db.backref('moderators',
                                                        lazy='dynamic',
                                                        cascade='all, delete-orphan'))
    user = db.relationship('User', backref=db.backref('moderating',
                                                      lazy='dynamic'))

    __table_args__ = (db.UniqueConstraint('board_id', 'user_id',
                                          name='uq_board_moderator'),)


class UserGroup(db.Model):
    """A user-formed group/clan: name, tag, leader, members.

    Useful for door-game teams (e.g. tradewars factions) or BBS art crews.
    The `tag` is shown next to usernames as a badge."""
    __tablename__ = 'user_groups'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), nullable=False, unique=True, index=True)
    tag = db.Column(db.String(8))                       # short prefix tag
    description = db.Column(db.Text)
    leader_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                          nullable=False, index=True)
    is_open = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow,
                           nullable=False, index=True)

    leader = db.relationship('User', foreign_keys=[leader_id],
                             backref='groups_led')


class UserGroupMember(db.Model):
    """Membership of a user in a group."""
    __tablename__ = 'user_group_members'

    id = db.Column(db.Integer, primary_key=True)
    group_id = db.Column(db.Integer, db.ForeignKey('user_groups.id'),
                         nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                        nullable=False, index=True)
    joined_at = db.Column(db.DateTime, default=datetime.utcnow,
                          nullable=False)

    group = db.relationship('UserGroup',
                            backref=db.backref('members', lazy='dynamic',
                                               cascade='all, delete-orphan'))
    user = db.relationship('User', backref=db.backref('group_memberships',
                                                      lazy='dynamic'))

    __table_args__ = (db.UniqueConstraint('group_id', 'user_id',
                                          name='uq_group_member'),)


class BoardSubscription(db.Model):
    """User following a board — gets notifications for new top-level posts."""
    __tablename__ = 'board_subscriptions'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                        nullable=False, index=True)
    board_id = db.Column(db.Integer, db.ForeignKey('boards.id'),
                         nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow,
                           nullable=False)

    user = db.relationship('User', backref=db.backref('board_subs',
                                                      lazy='dynamic'))
    board = db.relationship('Board', backref=db.backref('subscribers',
                                                        lazy='dynamic'))

    __table_args__ = (db.UniqueConstraint('user_id', 'board_id',
                                          name='uq_board_subscription'),)


class IpBan(db.Model):
    """Sysop-banned IP / CIDR. Login + register routes refuse matching IPs."""
    __tablename__ = 'ip_bans'

    id = db.Column(db.Integer, primary_key=True)
    cidr = db.Column(db.String(45), nullable=False, unique=True, index=True)
    reason = db.Column(db.String(280))
    banned_by_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                             index=True)
    expires_at = db.Column(db.DateTime, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow,
                           nullable=False)

    banned_by = db.relationship('User')


class IpWhitelist(db.Model):
    """IPs / CIDRs that bypass all ban and country-block checks."""
    __tablename__ = 'ip_whitelist'

    id = db.Column(db.Integer, primary_key=True)
    cidr = db.Column(db.String(45), nullable=False, unique=True, index=True)
    note = db.Column(db.String(280))
    added_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    added_by = db.relationship('User')


class AutoBanConfig(db.Model):
    """Sysop-configurable thresholds for the login auto-ban (see
    anetbbs/web/auth.py _login_rate_exceeded). Singleton row, same
    pattern as SmtpConfig. Defaults match the feature-request resolution:
    same 10-attempts/5-minute trigger as before, but a 1-hour ban instead
    of permanent, with everything editable and a full on/off switch."""
    __tablename__ = 'auto_ban_config'

    id = db.Column(db.Integer, primary_key=True)
    enabled = db.Column(db.Boolean, default=True, nullable=False)
    attempt_limit = db.Column(db.Integer, default=10, nullable=False)
    window_seconds = db.Column(db.Integer, default=300, nullable=False)
    # 0 = permanent ban (matches IpBan.expires_at=None), same as the
    # manual ban form's "TTL days, 0 = permanent" convention.
    ban_duration_hours = db.Column(db.Integer, default=1, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow,
                           onupdate=datetime.utcnow)

    @classmethod
    def get(cls):
        """Return the singleton config row, creating it (with defaults) if absent."""
        row = cls.query.first()
        if row is None:
            row = cls()
            db.session.add(row)
            db.session.commit()
        return row


class BoardLastRead(db.Model):
    """Per-user last-visit timestamp per board, for unread counts."""
    __tablename__ = 'board_last_read'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                        nullable=False, index=True)
    board_id = db.Column(db.Integer, db.ForeignKey('boards.id'),
                         nullable=False, index=True)
    last_read_at = db.Column(db.DateTime, default=datetime.utcnow,
                             nullable=False)

    __table_args__ = (db.UniqueConstraint('user_id', 'board_id',
                                          name='uq_board_last_read'),)


class BbsAnsiScreen(db.Model):
    """Named raw ANSI/CP437 screen the BBS displays at lifecycle points.

    Built-in slots used by the session loop:
      - 'welcome'  : pre-login banner shown to telnet visitors. SSH/rlogin
                     auto-login users skip it (their client already gave
                     credentials).
      - 'goodbye'  : shown on logoff to every protocol.
      - 'newuser'  : shown after registration, before first login.
    The sysop can also create custom slots and reference them from menu
    items (action_type='ansi', action_args=<slot name>).
    """
    __tablename__ = 'bbs_ansi_screens'

    id = db.Column(db.Integer, primary_key=True)
    slot = db.Column(db.String(40), unique=True, nullable=False, index=True)
    title = db.Column(db.String(120))
    body = db.Column(db.Text, nullable=False)         # Raw ANSI bytes (text)
    pause_after = db.Column(db.Boolean, default=False)  # Wait for Enter
    is_active = db.Column(db.Boolean, default=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow,
                           onupdate=datetime.utcnow)


class UserTimeBudget(db.Model):
    """Mystic-style time budget per user.

    `time_limit_min` is the per-session ceiling (0 = unlimited).
    `daily_limit_min` is the per-24h ceiling.
    `bank_minutes` accumulates earned time the user can spend on doors etc.
    Counter columns are reset on demand by the daily roll-over."""
    __tablename__ = 'user_time_budgets'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                        unique=True, nullable=False, index=True)
    time_limit_min = db.Column(db.Integer, default=60)         # per session
    daily_limit_min = db.Column(db.Integer, default=240)       # per 24h
    bank_minutes = db.Column(db.Integer, default=0)
    used_today_min = db.Column(db.Integer, default=0)
    last_reset_at = db.Column(db.DateTime, default=datetime.utcnow)

    user = db.relationship('User', backref=db.backref('time_budget',
                                                       uselist=False))


class OneLiner(db.Model):
    """Logoff one-liners — short messages users leave on the way out.
    Like Mystic's 'one-liner' wall."""
    __tablename__ = 'one_liners'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                        nullable=False, index=True)
    text = db.Column(db.String(120), nullable=False)
    is_hidden = db.Column(db.Boolean, default=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow,
                           nullable=False, index=True)

    user = db.relationship('User')


class FileRatio(db.Model):
    """Per-user upload/download bytes tracker (Synchronet/Mystic style)."""
    __tablename__ = 'file_ratios'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                        unique=True, nullable=False, index=True)
    bytes_uploaded = db.Column(db.BigInteger, default=0)
    bytes_downloaded = db.Column(db.BigInteger, default=0)
    files_uploaded = db.Column(db.Integer, default=0)
    files_downloaded = db.Column(db.Integer, default=0)
    last_updated = db.Column(db.DateTime, default=datetime.utcnow,
                             onupdate=datetime.utcnow)

    user = db.relationship('User', backref=db.backref('file_ratio',
                                                       uselist=False))


class FileQuotaTier(db.Model):
    """Admin-configured daily download quota tier (FR: Firehawke, 2026-07-24).

    One row per (min_access_level, daily_quota_bytes) pair. A user's
    actual quota is whichever tier has the HIGHEST min_access_level
    that the user's own access_level still qualifies for -- e.g. tiers
    at level 50 and 100: a level-75 user gets the level-50 tier's quota
    (the highest one they clear), NOT the level-100 tier. A level-10
    user with no tier at or below their level configured gets no quota
    (unlimited) -- quotas are opt-in per level band, not a default cap.
    Admins always bypass quota entirely, same convention as
    evaluate_access()'s bypass_admin default.
    """
    __tablename__ = 'file_quota_tiers'

    id = db.Column(db.Integer, primary_key=True)
    min_access_level = db.Column(db.Integer, nullable=False, unique=True, index=True)
    daily_quota_bytes = db.Column(db.BigInteger, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class FileQuotaUsage(db.Model):
    """Per-user daily download-bytes counter for FileQuotaTier enforcement.

    Lazy day-bucket pattern (same convention as WebGameWallet's
    week_start -- see anetbbs/web/games.py's _week_start()): one row per
    user, `day` holds the current bucket's date string, and a request
    whose stored `day` doesn't match today's resets bytes_used_today to
    0 in place rather than a background job pruning/rolling old rows.
    `day` is Eastern-calendar-day (anetbbs.core.tz.EASTERN), not bare
    server-local wall clock -- deliberately diverges from
    WebGameWallet's precedent since this feature is new (no existing
    behavior to preserve) and Eastern is this codebase's now-established
    convention for anything day-boundary-sensitive that faces a user.
    """
    __tablename__ = 'file_quota_usage'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                        unique=True, nullable=False, index=True)
    day = db.Column(db.String(10), nullable=False)   # 'YYYY-MM-DD', Eastern
    bytes_used_today = db.Column(db.BigInteger, default=0, nullable=False)
    last_updated = db.Column(db.DateTime, default=datetime.utcnow,
                             onupdate=datetime.utcnow)

    user = db.relationship('User', backref=db.backref('file_quota_usage',
                                                       uselist=False))


class NewUserQuestion(db.Model):
    """Sysop-defined question shown on registration. Answer stored
    verbatim per user in NewUserAnswer."""
    __tablename__ = 'newuser_questions'

    id = db.Column(db.Integer, primary_key=True)
    prompt = db.Column(db.String(280), nullable=False)
    is_required = db.Column(db.Boolean, default=False)
    sort_order = db.Column(db.Integer, default=0, index=True)
    is_active = db.Column(db.Boolean, default=True, index=True)


class NewUserAnswer(db.Model):
    """A user's answer to a NewUserQuestion."""
    __tablename__ = 'newuser_answers'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                        nullable=False, index=True)
    question_id = db.Column(db.Integer, db.ForeignKey('newuser_questions.id'),
                            nullable=False, index=True)
    answer = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    user = db.relationship('User')
    question = db.relationship('NewUserQuestion')

    __table_args__ = (db.UniqueConstraint('user_id', 'question_id',
                                          name='uq_newuser_answer'),)


class NodeActivity(db.Model):
    """Terminal session live activity — heartbeat from each running
    telnet/SSH/rlogin session so the web sysop can see what each user
    is currently doing (NodeSpy-style)."""
    __tablename__ = 'node_activity'

    id = db.Column(db.Integer, primary_key=True)
    slot = db.Column(db.Integer, nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), index=True)
    username = db.Column(db.String(80), index=True)
    protocol = db.Column(db.String(16))                # telnet/ssh/rlogin
    peer = db.Column(db.String(80))
    page = db.Column(db.String(80))                    # current menu/area
    action = db.Column(db.String(120))                 # last action label
    last_screen = db.Column(db.Text)                   # snapshot of last screen
    # Last time a sysop viewer (web NodeSpy, Console, Windows tray) asked
    # for this node's screen. The session only mirrors its screen into
    # last_screen while this is recent -- see BBSSession._spy_buffer().
    spy_watched_at = db.Column(db.DateTime)
    SPY_WATCH_REFRESH = 10  # seconds between viewer timestamp writes

    def mark_spy_watched(self, now=None):
        """Record a viewer; True if the row changed (caller commits)."""
        now = now or datetime.utcnow()
        seen = self.spy_watched_at
        if seen is not None and (now - seen).total_seconds() < self.SPY_WATCH_REFRESH:
            return False
        self.spy_watched_at = now
        return True
    started_at = db.Column(db.DateTime, default=datetime.utcnow,
                           nullable=False)
    last_seen = db.Column(db.DateTime, default=datetime.utcnow,
                          nullable=False, index=True)
    # Sysop kick flag — set by /admin/control/nodespy/<slot>/kick.
    # The terminal session's periodic checker polls this on its own
    # asyncio loop and self-disconnects when set. Cross-process safe
    # since the flag lives in SQLite (anetbbs-web sets, anetbbs-telnet
    # reads).
    kick_requested = db.Column(db.Boolean, default=False, nullable=False,
                                index=True)
    kick_reason = db.Column(db.String(200))

    # One live row per node number, across every terminal process
    # (features/node_registry.py claims a node by inserting this row).
    # Named, so web_app.py can add it to databases created before it.
    __table_args__ = (
        db.Index('ux_node_activity_slot', 'slot', unique=True),
    )

    user = db.relationship('User')



class RateLimitHit(db.Model):
    """One counted attempt for a rate limit every process shares
    (features/rate_limit.py shared_check): terminal login attempts per
    address, sysop pages per user. Terminal callers can be spread over
    several worker processes, so an in-memory count would let each
    process allow the full limit. Rows older than an hour are pruned."""
    __tablename__ = 'rate_limit_hits'

    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(160), nullable=False, index=True)
    at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow,
                   index=True)


class NodeMessage(db.Model):
    """A message between terminal nodes that may live in different
    processes: node chat lines, whispers, join/part notices (kind
    'msg'/'whisper'/'join'/'part'/'sysop'), and one-line messages for a
    user's next menu (kind 'page': sysop page replies, node messages).

    Each terminal process reads new rows once a second and hands them to
    its own callers (features/node_registry.py). target_slot None means
    every node. Page rows wait for their user (delivered_at) instead."""
    __tablename__ = 'node_messages'

    id = db.Column(db.Integer, primary_key=True)
    kind = db.Column(db.String(16), nullable=False)
    sender = db.Column(db.String(80))
    sender_slot = db.Column(db.Integer)
    target_slot = db.Column(db.Integer)
    target_user_id = db.Column(db.Integer, index=True)
    text = db.Column(db.Text, nullable=False, default='')
    origin = db.Column(db.String(48))      # process that wrote it
    created_at = db.Column(db.DateTime, default=datetime.utcnow,
                           nullable=False, index=True)
    delivered_at = db.Column(db.DateTime)

class PresenceEvent(db.Model):
    """A login/logout event, for real-time "X just logged in/out" alerts
    to every other currently-online user -- terminal (telnet/SSH/rlogin/
    PETSCII) and web alike, classic multi-node BBS behavior.

    Deliberately NOT an audit log (CallerLog/UserActivity already cover
    that) -- purely a short-lived delivery queue. Two independent
    consumers poll it: each terminal session's own presence-alert
    watchdog (core/session.py), and a background relay thread in the
    web process (web_app.py) that re-emits new rows over SocketIO so
    browser tabs see them live too. The relay thread exists specifically
    because telnet/SSH/rlogin run in a SEPARATE process
    (anetbbs.service) from the web app (anetbbs-web.service) in a real
    deployment -- a terminal-originated login has no other way to reach
    a browser tab's live socket. `username` is denormalized (not just a
    user_id FK lookup) so a poll never needs a join and the event still
    reads sensibly if the user is deleted before it's swept. Rows are
    swept by the `cleanup_stale_presence_events` scheduled job well
    before they'd ever be mistaken for history."""
    __tablename__ = 'presence_events'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                        nullable=False, index=True)
    username = db.Column(db.String(80), nullable=False)
    kind = db.Column(db.String(10), nullable=False)  # 'login' | 'logout'
    protocol = db.Column(db.String(16))  # web/telnet/ssh/rlogin/petscii40/...
    created_at = db.Column(db.DateTime, default=datetime.utcnow,
                           nullable=False, index=True)

    def __repr__(self):
        return f'<PresenceEvent {self.username} {self.kind}>'


class MenuTranslation(db.Model):
    """Multi-language menu string overrides.

    Look up by (lang, key) — key is something like 'main.title' or
    'item.boards.label'. Falls back to the source text if missing."""
    __tablename__ = 'menu_translations'

    id = db.Column(db.Integer, primary_key=True)
    lang = db.Column(db.String(8), nullable=False, index=True)
    key = db.Column(db.String(200), nullable=False, index=True)
    text = db.Column(db.Text, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow,
                           onupdate=datetime.utcnow)

    __table_args__ = (db.UniqueConstraint('lang', 'key',
                                          name='uq_menu_trans'),)


class Newsletter(db.Model):
    """Sysop newsletter — broadcast a multi-paragraph message to all users
    via PM (and optionally email if SMTP is configured)."""
    __tablename__ = 'newsletters'

    id = db.Column(db.Integer, primary_key=True)
    subject = db.Column(db.String(200), nullable=False)
    body = db.Column(db.Text, nullable=False)
    sent_by_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                           nullable=False)
    sent_at = db.Column(db.DateTime)                   # null = draft
    recipients_count = db.Column(db.Integer, default=0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow,
                           nullable=False, index=True)

    sent_by = db.relationship('User')


class BbsDirectoryEntry(db.Model):
    """An entry in the inter-BBS directory.

    Refreshed daily from two sources:
      - `sbbsimsg.lst` from Vertrauen (Synchronet BBSes) — `source='sbbsimsg'`
      - `anetbbs.lst` from the federation hub (ANetBBS BBSes) — `source='anetbbs'`
    One row per known BBS that listens on UDP/SYSTAT + TCP/MSP. The
    `software` column lets the /imsg/ directory page filter or badge
    by BBS family."""
    __tablename__ = 'bbs_directory'

    id = db.Column(db.Integer, primary_key=True)
    hostname = db.Column(db.String(160), unique=True, nullable=False, index=True)
    ip_address = db.Column(db.String(45))
    name = db.Column(db.String(160))
    last_seen_at = db.Column(db.DateTime, default=datetime.utcnow,
                             index=True)
    notes = db.Column(db.Text)
    # Extended metadata (anetbbs.lst sources fill these; sbbsimsg rows
    # leave them NULL).
    sysop = db.Column(db.String(120))
    location = db.Column(db.String(120))
    software = db.Column(db.String(40))            # e.g. 'ANetBBS', 'Synchronet', 'Mystic'
    software_version = db.Column(db.String(40))
    msp_port = db.Column(db.Integer, default=18)
    systat_port = db.Column(db.Integer, default=11)
    source = db.Column(db.String(20), default='sbbsimsg', index=True)
    # source: 'sbbsimsg' / 'anetbbs' / 'manual'


class InstantMessage(db.Model):
    """Inter-BBS instant message (RFC 1312 MSP / Synchronet IMSG).

    A short, real-time message delivered from another BBS over MSP. We
    store it so it's visible in the user's IM inbox even if they were
    offline when it arrived. `origin` distinguishes how it got here in
    case we add other transports later (e.g. an MRC IM bridge)."""
    __tablename__ = 'instant_messages'

    id = db.Column(db.Integer, primary_key=True)
    recipient_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                             nullable=False, index=True)
    sender_label = db.Column(db.String(160))   # "user@bbsname" if known
    sender_host = db.Column(db.String(120))    # peer IP / hostname
    body = db.Column(db.Text, nullable=False)
    received_at = db.Column(db.DateTime, default=datetime.utcnow,
                            nullable=False, index=True)
    is_read = db.Column(db.Boolean, default=False, index=True)
    origin = db.Column(db.String(20), default='msp')

    recipient = db.relationship('User', backref='instant_messages')


class MessageVote(db.Model):
    """Per-user up/down vote on any kind of message.

    `message_type` selects the target table — one of 'post' (board posts),
    'echomail' (echomail messages), 'netmail' (FTN netmail), 'pm' (private
    messages). `value` is +1 (upvote) or -1 (downvote). The unique
    constraint keeps each user to one vote per message; the route layer
    handles toggling and switching."""
    __tablename__ = 'message_votes'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                        nullable=False, index=True)
    message_type = db.Column(db.String(20), nullable=False, index=True)
    message_id = db.Column(db.Integer, nullable=False, index=True)
    value = db.Column(db.Integer, nullable=False, default=1)  # +1 or -1
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint('user_id', 'message_type', 'message_id',
                             name='uq_message_vote_user'),
        db.Index('ix_message_vote_target', 'message_type', 'message_id'),
    )

    user = db.relationship('User')


class BadAreaLog(db.Model):
    """Echomail tags for messages dropped on import — sysop review queue.

    Mirrors SBBSecho's BadAreaFile semantics, extended to cover BOTH drop
    reasons `_import_message()` (echomail/poller.py) can hit:
      - 'unknown':      area tag not recognized at all (BinkP/FTN only --
                        QWK auto-creates unknown areas, so this reason
                        never applies to QWK networks). We don't auto-
                        create FTN areas on inbound traffic; the sysop
                        reviews this list and either subscribes or ignores.
      - 'unsubscribed': the area DOES exist locally, but is_subscribed or
                        is_active is False -- applies to any network type.
                        Previously silently dropped with no persisted
                        record at all (only a logger.debug line), so a
                        sysop had no way to see which areas were quietly
                        losing mail without grepping the log.
    A repeat-counter helps spot the noisy ones.
    """
    __tablename__ = 'bad_area_log'

    id = db.Column(db.Integer, primary_key=True)
    network_id = db.Column(db.Integer,
                           db.ForeignKey('echomail_networks.id'),
                           nullable=False, index=True)
    tag = db.Column(db.String(100), nullable=False, index=True)
    reason = db.Column(db.String(20), nullable=False, default='unknown')
    sample_from = db.Column(db.String(100))
    sample_subject = db.Column(db.String(200))
    count = db.Column(db.Integer, default=1)
    first_seen_at = db.Column(db.DateTime, default=datetime.utcnow)
    last_seen_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint('network_id', 'tag', name='uq_bad_area_per_net'),
    )

    network = db.relationship('EchomailNetwork')

    def __repr__(self):
        return f'<BadAreaLog {self.network_id}:{self.tag} x{self.count}>'


class RssFeed(db.Model):
    """A subscribed RSS / Atom feed.

    Sysops manage the list at /admin/rss/ ; the background poller fetches
    each active feed periodically (default 30 min) and stores items in
    RssItem. Per-user read state lives in RssReadStatus.
    """
    __tablename__ = 'rss_feeds'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    url = db.Column(db.String(500), nullable=False, unique=True)
    site_url = db.Column(db.String(500))   # human-facing homepage of the feed
    description = db.Column(db.String(500))
    category = db.Column(db.String(60), default='general')
    sort_order = db.Column(db.Integer, default=0)
    is_active = db.Column(db.Boolean, default=True)
    min_access_level = db.Column(db.Integer, default=0)  # 0 = all registered users
    last_fetched_at = db.Column(db.DateTime)
    last_error = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    items = db.relationship('RssItem', backref='feed',
                            cascade='all, delete-orphan',
                            order_by='RssItem.published_at.desc()')

    def __repr__(self):
        return f'<RssFeed {self.name} @ {self.url}>'


class RssItem(db.Model):
    """A single article from an RSS feed."""
    __tablename__ = 'rss_items'

    id = db.Column(db.Integer, primary_key=True)
    feed_id = db.Column(db.Integer,
                        db.ForeignKey('rss_feeds.id', ondelete='CASCADE'),
                        nullable=False, index=True)
    guid = db.Column(db.String(500), nullable=False, index=True)
    title = db.Column(db.String(500))
    link = db.Column(db.String(1000))
    author = db.Column(db.String(200))
    summary = db.Column(db.Text)         # plain-text or limited-HTML summary
    content_html = db.Column(db.Text)    # full HTML if available (atom:content)
    image_url = db.Column(db.String(1000))  # first image found in content/enclosure
    published_at = db.Column(db.DateTime, index=True)
    fetched_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint('feed_id', 'guid', name='uq_rss_item_per_feed'),
    )

    def __repr__(self):
        return f'<RssItem {self.feed_id}:{self.title!r}>'


class RssReadStatus(db.Model):
    """Per-user read marker for an RssItem.

    Presence of a row = user has read it. Absence = unread. We don't
    bother with explicit 'unread' rows.
    """
    __tablename__ = 'rss_read_status'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer,
                        db.ForeignKey('users.id', ondelete='CASCADE'),
                        nullable=False, index=True)
    item_id = db.Column(db.Integer,
                        db.ForeignKey('rss_items.id', ondelete='CASCADE'),
                        nullable=False, index=True)
    read_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint('user_id', 'item_id', name='uq_rss_read_per_user'),
    )


# ---------------------------------------------------------------------------
# Wiki — collaborative documentation pages with revision history.
# ---------------------------------------------------------------------------

class WikiPage(db.Model):
    """A single wiki page identified by a URL slug.

    Pages are markdown with `[[Wiki Link]]` cross-references rendered to
    `/wiki/<slug>` URLs. Edits write a new WikiRevision and bump the
    page's body/title/updated_at to match the latest revision.
    """
    __tablename__ = 'wiki_pages'

    id = db.Column(db.Integer, primary_key=True)
    slug = db.Column(db.String(160), nullable=False, unique=True, index=True)
    title = db.Column(db.String(200), nullable=False)
    body = db.Column(db.Text, nullable=False, default='')
    summary = db.Column(db.String(300))     # last edit summary, displayed in lists
    # JSON list of slugs this page's body [[links to]], recomputed and
    # cached whenever body is saved (see wiki.py's _cache_outgoing_links()).
    # NULL on rows that predate this column -- wiki.py's wanted()/
    # orphans() self-heal it lazily on first view instead of requiring a
    # bulk migration backfill. Avoids re-running the link-extraction
    # regex over every page's full body on every single visit to those
    # two pages (real perf issue found live: uncached, degrades linearly
    # as the wiki grows).
    outgoing_links_cache = db.Column(db.Text)
    is_locked = db.Column(db.Boolean, default=False, nullable=False)
    is_deleted = db.Column(db.Boolean, default=False, nullable=False, index=True)
    view_count = db.Column(db.Integer, default=0, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow,
                           nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow,
                           nullable=False, index=True)
    created_by_id = db.Column(db.Integer,
                              db.ForeignKey('users.id', ondelete='SET NULL'),
                              nullable=True)
    updated_by_id = db.Column(db.Integer,
                              db.ForeignKey('users.id', ondelete='SET NULL'),
                              nullable=True)

    revisions = db.relationship(
        'WikiRevision', backref='page', lazy='dynamic',
        cascade='all, delete-orphan',
        order_by='WikiRevision.rev_num.desc()')
    created_by = db.relationship('User', foreign_keys=[created_by_id])
    updated_by = db.relationship('User', foreign_keys=[updated_by_id])

    def __repr__(self):
        return f'<WikiPage {self.slug!r}>'


class WikiRevision(db.Model):
    """An immutable historical version of a WikiPage.

    Every edit writes one. rev_num is monotonic per-page (1, 2, 3, …)
    so revisions sort cleanly without relying on timestamp tie-breaks.
    """
    __tablename__ = 'wiki_revisions'

    id = db.Column(db.Integer, primary_key=True)
    page_id = db.Column(db.Integer,
                        db.ForeignKey('wiki_pages.id', ondelete='CASCADE'),
                        nullable=False, index=True)
    rev_num = db.Column(db.Integer, nullable=False)
    title = db.Column(db.String(200), nullable=False)
    body = db.Column(db.Text, nullable=False)
    edit_summary = db.Column(db.String(300))
    author_id = db.Column(db.Integer,
                          db.ForeignKey('users.id', ondelete='SET NULL'),
                          nullable=True)
    author_ip = db.Column(db.String(45))
    created_at = db.Column(db.DateTime, default=datetime.utcnow,
                           nullable=False, index=True)

    author = db.relationship('User')

    __table_args__ = (
        db.UniqueConstraint('page_id', 'rev_num', name='uq_wiki_rev_per_page'),
    )

    def __repr__(self):
        return f'<WikiRevision page={self.page_id} rev={self.rev_num}>'


class ScheduledEvent(db.Model):
    """Sysop-defined scheduled tasks — door maintenance, DB vacuum, log
    rotation, ad-hoc shell commands. Anything that needs to run on a
    cron-style cadence outside the web request lifecycle.

    Each row references one *handler* (``handler_key``) from the bundled
    registry in :mod:`anetbbs.events.handlers`. Handlers are functions
    that take a JSON params dict; the runner serializes the dict from
    ``params_json``. Adding a new scheduled action = adding a handler
    + a row, no scheduler-thread changes.

    The schedule itself is a JSON document so we don't need a new column
    per cadence kind. Shapes:

        {"kind": "daily", "time": "03:00"}                  — every day at HH:MM UTC
        {"kind": "hourly", "minute": 5}                     — every hour at :MM
        {"kind": "weekly", "day": 6, "time": "04:30"}       — DOW 0=Mon..6=Sun
        {"kind": "interval", "minutes": 30}                 — every N minutes after last run

    ``last_run_at`` plus the schedule define ``next_run_at`` (computed
    in code, not stored — recomputing keeps schedule edits simple).
    """
    __tablename__ = 'scheduled_events'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    # Stable identifier the runner looks up. e.g. 'tw2_maint', 'db_vacuum',
    # 'log_rotate', 'shell'.
    handler_key = db.Column(db.String(80), nullable=False, index=True)
    # JSON-encoded params; handler-specific shape. Empty {} when none.
    params_json = db.Column(db.Text, default='{}', nullable=False)
    # JSON-encoded schedule descriptor — see class docstring for shapes.
    schedule_json = db.Column(db.Text, default='{"kind": "daily", "time": "03:00"}',
                              nullable=False)
    is_enabled = db.Column(db.Boolean, default=True, nullable=False, index=True)
    # Liveness tracking — runner stamps these every fire.
    last_run_at = db.Column(db.DateTime, index=True)
    last_status = db.Column(db.String(20))   # 'ok' | 'fail' | 'skip'
    last_duration_ms = db.Column(db.Integer)
    # Truncated to first ~4 KB of stdout+stderr for the admin UI.
    last_output = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow,
                           onupdate=datetime.utcnow, nullable=False)

    def __repr__(self):
        return f'<ScheduledEvent {self.id} {self.handler_key} enabled={self.is_enabled}>'


# ---------------------------------------------------------------------------
# Graffiti Wall
# ---------------------------------------------------------------------------

class WallPost(db.Model):
    """One graffiti-wall post — up to two pipe-color-encoded lines."""
    __tablename__ = 'wall_posts'

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), nullable=False, index=True)
    display_name = db.Column(db.String(100))
    # Raw text with Synchronet/Mystic pipe color codes (|12Hello |07world).
    # Each line max ~160 bytes stored; 79 printable chars displayed.
    line1 = db.Column(db.String(200), nullable=False, default='')
    line2 = db.Column(db.String(200))
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    is_deleted = db.Column(db.Boolean, default=False, nullable=False)
    node = db.Column(db.Integer, default=1)
    # InterBBS Wall (anetbbs/echomail/interbbs_sync.py): NULL = authored
    # locally on this install. Non-NULL = imported from another ANetBBS
    # system over echomail -- origin_bbs is the sending system's name,
    # remote_msg_id is the source EchomailMessage.msg_id (dedup key, and
    # the load-bearing check that prevents this post from ever being
    # relayed back out again, which would bounce forever).
    origin_bbs = db.Column(db.String(100), nullable=True)
    remote_msg_id = db.Column(db.String(100), nullable=True, index=True, unique=True)

    def __repr__(self):
        return f'<WallPost {self.id} by {self.username}>'


class FsxnetOneliner(db.Model):
    """One post on the real fsxNet IBOL ("InterBBS Oneliners") wall --
    deliberately separate from WallPost/ANET_WALL (anetbbs/echomail/
    interbbs_sync.py), which is ANetBBS's own private node-to-node
    relay format. This table holds posts exchanged over fsxNet's real
    FSX_DAT echo area, speaking the actual wire format Synchronet/
    Mystic's IBOL mods use (see anetbbs/echomail/fsxnet_sync.py) --
    other fsxNet participants' posts land here verbatim, not
    translated into ANetBBS's own Wall format."""
    __tablename__ = 'fsxnet_oneliners'

    id = db.Column(db.Integer, primary_key=True)
    author = db.Column(db.String(80), nullable=False)
    source_bbs = db.Column(db.String(100), nullable=False)
    # Raw text, one "line" per \n -- may contain literal pipe-color
    # codes (|12red) same as WallPost.line1; word-wrapped at render
    # time, not storage time.
    body = db.Column(db.Text, nullable=False, default='')
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    # Dedup key against anetbbs/echomail/EchomailMessage.msg_id -- also
    # true for a message WE posted (see fsxnet_sync.py's own comment on
    # why there's no origin_bbs-style loop-prevention gate needed here:
    # IBOL/IBLC aren't relay protocols, this table is a pure read-only
    # display cache of what's in the FSX_DAT echo).
    remote_msg_id = db.Column(db.String(100), nullable=True, index=True, unique=True)

    def __repr__(self):
        return f'<FsxnetOneliner {self.id} by {self.author}@{self.source_bbs}>'


class FsxnetLastCaller(db.Model):
    """One login event shared over fsxNet's real IBLC ("InterBBS Last
    Callers") mod -- deliberately separate from CallerLog/
    ANET_LASTCALLERS (same reasoning as FsxnetOneliner above).

    remote_date_str/remote_time_str are stored as opaque display text,
    NEVER parsed -- the real iblc.js explicitly does not trust a remote
    BBS's own locale/timezone-dependent date-time strings for sorting;
    created_at (this row's own local arrival time) is the one
    authoritative, sortable timestamp, exactly matching iblc.js's own
    documented reasoning (see fsxnet_sync.py)."""
    __tablename__ = 'fsxnet_lastcallers'

    id = db.Column(db.Integer, primary_key=True)
    alias = db.Column(db.String(80), nullable=False)
    bbs_name = db.Column(db.String(100), nullable=False, index=True)
    remote_date_str = db.Column(db.String(20))
    remote_time_str = db.Column(db.String(20))
    location = db.Column(db.String(100))
    os = db.Column(db.String(40))
    # Telnet dial-out target, "host" or "host:port" -- used directly by
    # the BBS-directory screen's dial-out action (DialoutMenu._connect).
    address = db.Column(db.String(160))
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    remote_msg_id = db.Column(db.String(100), nullable=True, index=True, unique=True)

    def __repr__(self):
        return f'<FsxnetLastCaller {self.id} {self.alias}@{self.bbs_name}>'


class FsxnetSyncSkip(db.Model):
    """Permanent record of an inbound FSX_DAT message whose to/from/
    subject matched NEITHER IBOL's nor IBLC's known shape at all (see
    fsxnet_sync.py's sync_fsxnet_inbound) -- real other traffic sharing
    the same echo area (fsxNet's own infopack describes FSX_DAT as used
    by "software such as InterBBS Oneliners, Last Caller Mods etc",
    i.e. more than just these two). Without this, such a message has no
    remote_msg_id anywhere else to dedup against (it's neither a
    FsxnetOneliner nor a FsxnetLastCaller row), so every 15-minute sync
    tick would re-scan and re-skip it forever -- confirmed live
    (2026-10-22): a 214-message backlog reported as "skipped...
    unrecognized" by the SAME unchanging count on every single tick.

    Deliberately NOT used for a message that matched a KNOWN shape but
    failed to parse (e.g. a real IBLC post using a wire variant our
    parser doesn't handle yet) -- that failure class is exactly what
    just happened live (a second real fsxNet peer's last-caller format
    turned out to need a parser update, not a permanent skip), and a
    body-parse improvement should pick up old backlog automatically on
    its very next tick. Also not used when a message matches a known
    shape but that feature is simply disabled (FSXNET_IBOL_ENABLED/
    FSXNET_IBLC_ENABLED) -- re-enabling the feature must let it import,
    not find it silently pre-skipped forever."""
    __tablename__ = 'fsxnet_sync_skips'

    id = db.Column(db.Integer, primary_key=True)
    remote_msg_id = db.Column(db.String(100), nullable=False, index=True, unique=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    def __repr__(self):
        return f'<FsxnetSyncSkip {self.id} {self.remote_msg_id}>'


# ---------------------------------------------------------------------------
# Logon / Logoff Modules
# ---------------------------------------------------------------------------

class LoginModule(db.Model):
    """An action that runs automatically at logon or logoff for the user.

    module_type values:
      wall         — show/prompt on the graffiti wall (params: none)
      ansi         — display an ANSI screen slot (params: {"slot": "welcome"})
      file_bulletin — browse file bulletins (params: none; see FileBulletin)
      shell        — run a shell command (params: {"command": "/path/to/script"})
      door_native  — run a native Linux door (params: {"path": "...", "args": "..."})
      door_python  — run a Python door module (params: {"module": "...", ...})

    event_type:  'logon' | 'logoff'
    """
    __tablename__ = 'login_modules'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    description = db.Column(db.Text)
    event_type = db.Column(db.String(10), nullable=False, index=True)   # logon | logoff
    module_type = db.Column(db.String(20), nullable=False)              # wall | ansi | shell | …
    params_json = db.Column(db.Text, default='{}', nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False, index=True)
    # Minimum user access_level to see this module (0 = everyone after login).
    min_access_level = db.Column(db.Integer, default=0, nullable=False)
    # Sort order — lower numbers run first.
    sort_order = db.Column(db.Integer, default=0, nullable=False)
    # If True, skip this module when the user chooses fast logon.
    skip_on_fast_logon = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    def __repr__(self):
        return f'<LoginModule {self.id} {self.event_type}:{self.module_type} {self.name!r}>'


class FileBulletin(db.Model):
    """Admin-managed metadata for a file-based bulletin (.txt/.asc/.ans)
    living in FILE_BULLETINS_DIR (config.py). The file itself is the
    source of truth for content; this row is just display metadata
    (title/order/enabled) plus a hook for min_access_level gating —
    same split as BbsAnsiScreen's own file-on-disk-plus-DB-row pattern.

    Rows are created automatically the first time the admin bulletin
    list is viewed (any real, not-yet-known file gets a row, is_active
    defaults to False so a sysop consciously opts each one in — matches
    every other "auto-detected, off until confirmed" convention in this
    project, e.g. BUNDLED_DOORS' _active_default). A row whose file no
    longer exists on disk is simply skipped when building the terminal
    list, not auto-deleted (keeps the sysop's title/order intact if the
    file reappears, e.g. a door regenerating its own score file).
    """
    __tablename__ = 'file_bulletins'

    id = db.Column(db.Integer, primary_key=True)
    filename = db.Column(db.String(255), nullable=False, unique=True)
    title = db.Column(db.String(120), nullable=False)
    sort_order = db.Column(db.Integer, default=0, nullable=False)
    is_active = db.Column(db.Boolean, default=False, nullable=False)
    min_access_level = db.Column(db.Integer, default=0, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    def __repr__(self):
        return f'<FileBulletin {self.filename!r} title={self.title!r}>'


class UserField(db.Model):
    """Sysop-defined custom user profile fields.

    field_type values: text | url | number | select | textarea
    choices: JSON-encoded list of strings (select only), e.g. '["Option A","Option B"]'
    """
    __tablename__ = 'user_fields'

    id              = db.Column(db.Integer, primary_key=True)
    name            = db.Column(db.String(50), unique=True, nullable=False)   # internal slug
    label           = db.Column(db.String(100), nullable=False)               # display label
    field_type      = db.Column(db.String(20), default='text', nullable=False)
    choices         = db.Column(db.Text)                                      # JSON for select
    required        = db.Column(db.Boolean, default=False, nullable=False)
    show_in_profile = db.Column(db.Boolean, default=True, nullable=False)
    sort_order      = db.Column(db.Integer, default=0, nullable=False)
    created_at      = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    values = db.relationship('UserFieldValue', backref='field', lazy='dynamic',
                              cascade='all, delete-orphan')

    def __repr__(self):
        return f'<UserField {self.name!r}>'


class UserFieldValue(db.Model):
    """A single user's value for a sysop-defined custom field."""
    __tablename__ = 'user_field_values'

    id       = db.Column(db.Integer, primary_key=True)
    user_id  = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    field_id = db.Column(db.Integer, db.ForeignKey('user_fields.id'), nullable=False, index=True)
    value    = db.Column(db.Text)

    __table_args__ = (db.UniqueConstraint('user_id', 'field_id', name='uq_user_field'),)

    def __repr__(self):
        return f'<UserFieldValue user={self.user_id} field={self.field_id}>'


BUILTIN_FIELDS = [
    ('display_name', 'Display Name'),
    ('bio',          'Bio / About Me'),
    ('location',     'Location'),
    ('website',      'Website'),
    ('signature',    'Forum Signature'),
    ('tagline',      'FTN Tagline'),
    ('date_of_birth','Date of Birth'),
    ('show_email',   'Show Email Option'),
]


class BuiltinFieldConfig(db.Model):
    """Sysop-controlled enable/disable for each built-in profile field."""
    __tablename__ = 'builtin_field_configs'

    id         = db.Column(db.Integer, primary_key=True)
    field_name = db.Column(db.String(50), unique=True, nullable=False)
    enabled    = db.Column(db.Boolean, default=True, nullable=False)

    def __repr__(self):
        return f'<BuiltinFieldConfig {self.field_name!r} enabled={self.enabled}>'


def get_builtin_field_config():
    """Return {field_name: bool} for all built-in fields, defaulting to True."""
    rows = {r.field_name: r.enabled for r in BuiltinFieldConfig.query.all()}
    return {name: rows.get(name, True) for name, _label in BUILTIN_FIELDS}


# ---------------------------------------------------------------------------
# Hub functionality: downstream BinkP nodes, per-node echo subscriptions,
# outbound hold queue, and QWK node registry.
# ---------------------------------------------------------------------------

class HubIdentity(db.Model):
    """A distinct echomail/QWK hub identity this install operates.

    Most installs have exactly one (is_default=True), and nothing else
    in the app needs to know multi-hub identities exist at all --
    hub_identity_id FKs elsewhere default to this row automatically (see
    _default_hub_identity_id near the top of this file). A sysop running
    more than one real hub network -- own zone:net, own QWK hub ID, own
    downstream node pool, own nodelist, own join form -- creates
    additional rows via the admin HubIdentity CRUD.

    EchomailNetwork rows remain the *transport* config (BinkP or QWK) for
    a real-world hub; one HubIdentity can have a BinkP-transport row and
    a QWK-transport row both pointing at it here, mirroring how a hub's
    BinkP and QWK sides already share one real-world join process (see
    NetworkJoinConfig).
    """
    __tablename__ = 'hub_identities'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    # URL-safe, used in /join/<slug>/ and the per-identity nodelist route.
    slug = db.Column(db.String(50), nullable=False, unique=True, index=True)
    # Short QWK system ID (e.g. 'ANET') -- qnet-ftp convention: download
    # <hub_id>.qwk, upload <packet_id>.rep. Formalizes the previously
    # undocumented QWK_HUB_ID env var as this identity's value.
    qwk_hub_id = db.Column(db.String(16))
    binkp_zone = db.Column(db.Integer)
    binkp_net = db.Column(db.Integer)
    binkp_hub_node = db.Column(db.Integer, default=1)
    # Qualified-address domain suffix for this identity's nodelist/AKA
    # (see EchomailNetwork.ftn_domain for the same FSP-1028 constraint).
    binkp_domain = db.Column(db.String(8))
    # Nodelist metadata -- falls back to the install's generic
    # SYSOP_NAME/BBS_LOCATION config when blank.
    nodelist_sysop = db.Column(db.String(100))
    nodelist_location = db.Column(db.String(100))
    nodelist_phone = db.Column(db.String(50))
    nodelist_speed = db.Column(db.Integer, default=115200)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    # Exactly one row should have this set -- an application-level
    # invariant enforced in the admin CRUD form, not a DB constraint
    # (this codebase's SQLite migration helper only ever adds columns,
    # never adds/loosens real constraints on an existing table).
    is_default = db.Column(db.Boolean, default=False, nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def __repr__(self):
        return f'<HubIdentity {self.name!r} ({self.slug})>'


class BinkPNode(db.Model):
    """A downstream BinkP node that polls us as a hub.

    Unlike EchomailNetwork (which represents an *upstream* hub we connect to),
    a BinkPNode is a *downstream* peer: they authenticate to our listener,
    pick up mail we've tossed to them, and deliver their own outbound mail.

    Also pollable the OTHER direction (see poller.poll_node_now): if the
    node runs its own reachable BinkP listener (binkp_host set), the hub
    can dial OUT to push its hold queue immediately instead of waiting for
    the node to call in -- normal hub behavior, e.g. for crash-mode mail
    or a node behind an unreliable connection. binkp_host is optional --
    many real downstream nodes are poll-in-only (dynamic IP/NAT/firewalled)
    and simply can't be dialed; that's expected, not an error state.
    """
    __tablename__ = 'binkp_nodes'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    ftn_address = db.Column(db.String(60), nullable=False, unique=True, index=True)
    password = db.Column(db.String(255), nullable=False)
    sysop = db.Column(db.String(100))
    system_name = db.Column(db.String(100))
    location = db.Column(db.String(100))
    email = db.Column(db.String(200))
    phone = db.Column(db.String(50))
    baud = db.Column(db.Integer, default=115200)
    is_active = db.Column(db.Boolean, default=True, index=True)
    last_seen_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    notes = db.Column(db.Text)

    # Optional dial-out address for hub-initiated polling of this node.
    # Blank binkp_host means "poll-in only" -- Poll Now stays disabled.
    binkp_host = db.Column(db.String(255))
    binkp_port = db.Column(db.Integer, default=24554)
    binkp_tls = db.Column(db.Boolean, default=False)

    # Compress outbound .pkt bundles sent to this node -- same convention
    # as EchomailNetwork.compress_outbound (see that column's comment).
    # Settable here by the sysop, or by the node's own sysop via the
    # AreaFix "%COMPRESS GZIP" / "%COMPRESS OFF" command (areafix.py).
    compress_outbound = db.Column(db.Boolean, default=False)

    # Scheduled hub-initiated polling, mirroring EchomailNetwork's own
    # poll_interval_minutes/last_poll_at (see that model's comment) --
    # before this, dial-out to a downstream node only ever happened via
    # the manual "Poll Now" button (poller.poll_node_now), never on a
    # timer the way upstream hub polling already did. NULL means "don't
    # auto-poll this node" (only meaningful once binkp_host is also
    # set -- a poll-in-only node has nothing to dial regardless).
    # last_poll_at is intentionally separate from last_seen_at just
    # below: last_seen_at is stamped both when this node dials IN to us
    # AND when we successfully dial OUT to it, so using it as the
    # schedule's own "when did WE last poll" clock would let an
    # unrelated inbound call from the node reset our own dial-out timer
    # and silently suppress hub-initiated delivery.
    poll_interval_minutes = db.Column(db.Integer, nullable=True)
    last_poll_at = db.Column(db.DateTime, nullable=True)

    # Which hub identity this downstream peer belongs to (see
    # HubIdentity). Scopes inbound BinkP auth and outbound packet
    # sender-stamping so nodes of different hub identities can't
    # authenticate against each other's AKA.
    hub_identity_id = db.Column(db.Integer, db.ForeignKey('hub_identities.id'),
                                default=_default_hub_identity_id, nullable=True, index=True)

    # Which BinkP EchomailNetwork this node's mail actually belongs to.
    # A single HubIdentity can own more than one binkp EchomailNetwork row
    # (e.g. a sysop who is both hub of their own network AND a leaf member
    # of several other real-world networks under the same identity) --
    # hub_identity_id alone can't disambiguate which one a given downstream
    # node is polling for. Nullable for rows created before this column
    # existed; binkp_server.py falls back to the old hub_identity-based
    # (self-hub-filtered) lookup when unset. Always set going forward by
    # new_binkp_node/approve_join_request.
    network_id = db.Column(db.Integer, db.ForeignKey('echomail_networks.id'),
                           nullable=True, index=True)

    subscriptions = db.relationship('EchoAreaNode', backref='node',
                                    lazy='dynamic', cascade='all, delete-orphan')
    hold_queue = db.relationship('BinkPHoldQueue', backref='node',
                                 lazy='dynamic', cascade='all, delete-orphan')
    hub_identity = db.relationship('HubIdentity', backref=db.backref('binkp_nodes', lazy='dynamic'))
    network = db.relationship('EchomailNetwork', backref=db.backref('downstream_nodes', lazy='dynamic'))

    def __repr__(self):
        return f'<BinkPNode {self.ftn_address}>'


class EchoAreaNode(db.Model):
    """Per-node echo area subscription for hub fan-out.

    A row here means: toss new messages in `echo_area_id` to `node_id` when
    they arrive or are locally composed. The tosser reads these to build the
    BinkPHoldQueue entries.
    """
    __tablename__ = 'echo_area_nodes'

    id = db.Column(db.Integer, primary_key=True)
    node_id = db.Column(db.Integer, db.ForeignKey('binkp_nodes.id'),
                        nullable=False, index=True)
    echo_area_id = db.Column(db.Integer, db.ForeignKey('echo_areas.id'),
                             nullable=False, index=True)
    subscribed_at = db.Column(db.DateTime, default=datetime.utcnow)

    echo_area = db.relationship('EchoArea',
                                backref=db.backref('node_subscriptions', lazy='dynamic'))

    __table_args__ = (db.UniqueConstraint('node_id', 'echo_area_id',
                                          name='uq_echo_area_node'),)

    def __repr__(self):
        return f'<EchoAreaNode node={self.node_id} area={self.echo_area_id}>'


class BinkPHoldQueue(db.Model):
    """Outbound echomail message held for delivery to a downstream BinkP node.

    The BinkP listener checks these when a node connects and flushes all
    pending entries for that node's FTN address into one .pkt file.
    """
    __tablename__ = 'binkp_hold_queue'

    id = db.Column(db.Integer, primary_key=True)
    node_id = db.Column(db.Integer, db.ForeignKey('binkp_nodes.id'),
                        nullable=False, index=True)
    message_id = db.Column(db.Integer, db.ForeignKey('echomail_messages.id'),
                           nullable=False, index=True)
    status = db.Column(db.String(16), default='pending', index=True)
    queued_at = db.Column(db.DateTime, default=datetime.utcnow,
                          nullable=False, index=True)
    sent_at = db.Column(db.DateTime)
    retry_count = db.Column(db.Integer, default=0)

    message = db.relationship('EchomailMessage',
                               backref=db.backref('hold_entries', lazy='dynamic'))

    __table_args__ = (db.UniqueConstraint('node_id', 'message_id',
                                           name='uq_binkp_hold'),)

    def __repr__(self):
        return f'<BinkPHoldQueue node={self.node_id} msg={self.message_id} {self.status}>'


class QWKNode(db.Model):
    """A downstream QWK node registered with our hub.

    Nodes poll via HTTP GET /qwkhub/<packet_id>.qwk (or FTP) to download a
    per-node QWK packet and POST their REP packets to upload new messages.
    The packet_id is their unique identifier on this hub (e.g. "MYSYS").
    """
    __tablename__ = 'qwk_nodes'

    id = db.Column(db.Integer, primary_key=True)
    packet_id = db.Column(db.String(8), nullable=False, unique=True, index=True)
    name = db.Column(db.String(100), nullable=False)
    sysop = db.Column(db.String(100))
    email = db.Column(db.String(200))
    # Deliberately plaintext, NOT bcrypt-hashed like User.password_hash
    # -- reviewed in a security audit and kept this way on purpose: this
    # is a shared machine-to-machine credential (like an API key) the
    # sysop routinely needs to look back up and hand to the node's own
    # operator again (qwk_node_detail.html displays it in the admin
    # UI), unlike a personal user login password, which nobody
    # legitimately needs to retrieve after the fact. Brute-forcing is
    # mitigated instead via rate limiting on the auth endpoint itself
    # (see qwk_hub.py's _auth_node()).
    password = db.Column(db.String(255), nullable=False)
    is_active = db.Column(db.Boolean, default=True, index=True)
    last_poll_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    notes = db.Column(db.Text)

    # Which hub identity this downstream peer belongs to (see
    # HubIdentity). Resolves this node's QWK hub ID (packet filename
    # convention) -- packet_id itself stays globally unique across all
    # hub identities (not per-identity; a deliberate simplification, see
    # docs/CHANGELOG.md for the multi-hub-identity feature).
    hub_identity_id = db.Column(db.Integer, db.ForeignKey('hub_identities.id'),
                                default=_default_hub_identity_id, nullable=True, index=True)

    last_sent = db.relationship('QWKNodeLastSent', backref='node',
                                lazy='dynamic', cascade='all, delete-orphan')
    hub_identity = db.relationship('HubIdentity', backref=db.backref('qwk_nodes', lazy='dynamic'))

    def __repr__(self):
        return f'<QWKNode {self.packet_id}>'


class QWKNodeLastSent(db.Model):
    """Per-node, per-area high-water mark for QWK hub delivery.

    A row here means the node is subscribed to that echo area for QWK
    delivery. last_message_id is the id of the last EchomailMessage that
    was included in a packet for this node — NULL means subscribed but
    nothing sent yet. The QWK hub builder queries messages with id >
    last_message_id to build incremental packets.
    """
    __tablename__ = 'qwk_node_last_sent'

    id = db.Column(db.Integer, primary_key=True)
    node_id = db.Column(db.Integer, db.ForeignKey('qwk_nodes.id'),
                        nullable=False, index=True)
    echo_area_id = db.Column(db.Integer, db.ForeignKey('echo_areas.id'),
                             nullable=False, index=True)
    last_message_id = db.Column(db.Integer, db.ForeignKey('echomail_messages.id'),
                                nullable=True)
    conf_number = db.Column(db.Integer)

    echo_area = db.relationship('EchoArea',
                                backref=db.backref('qwk_subscriptions', lazy='dynamic'))
    last_message = db.relationship('EchomailMessage')

    __table_args__ = (db.UniqueConstraint('node_id', 'echo_area_id',
                                           name='uq_qwk_node_last_sent'),)

    def __repr__(self):
        return f'<QWKNodeLastSent node={self.node_id} area={self.echo_area_id}>'


class QWKNodeRequest(db.Model):
    """Self-service application from a BBS sysop to join as a QWK node.

    Submitted via BBS terminal (Option B flow). Hub sysop approves/denies
    through the web admin; on approval a QWKNode record is auto-created and
    credentials are shown to the applicant on their next terminal visit.
    """
    __tablename__ = 'qwk_node_requests'

    id                  = db.Column(db.Integer, primary_key=True)
    # Applicant-supplied
    bbs_name            = db.Column(db.String(100), nullable=False)
    packet_id           = db.Column(db.String(8),   nullable=False, index=True)
    sysop_name          = db.Column(db.String(100))
    email               = db.Column(db.String(200))
    bbs_address         = db.Column(db.String(200))
    notes               = db.Column(db.Text)
    # Submission meta
    status              = db.Column(db.String(20), default='pending', index=True)
    applied_via         = db.Column(db.String(20), default='terminal')
    applied_by_user_id  = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    applied_by_username = db.Column(db.String(100))
    created_at          = db.Column(db.DateTime, default=datetime.utcnow)
    # Review
    reviewed_at         = db.Column(db.DateTime)
    reviewed_by         = db.Column(db.String(100))
    deny_reason         = db.Column(db.Text)
    # Approval output
    generated_password  = db.Column(db.String(50))
    seen_by_applicant   = db.Column(db.Boolean, default=False)
    node_id             = db.Column(db.Integer, db.ForeignKey('qwk_nodes.id'), nullable=True)
    # Set by the hub on creation (whether created via the /qwkhub/apply
    # API from a remote BBS, or locally when this install IS the hub).
    # A remote applicant's terminal session doesn't have its own login
    # on the hub, so this opaque token is how it later re-identifies
    # its own request via GET /qwkhub/status/<token> without needing
    # one -- see anetbbs/web/qwk_hub.py.
    request_token       = db.Column(db.String(64), unique=True, index=True, nullable=True)
    # Which hub identity this application targets -- always the
    # install's default identity in practice today (the terminal
    # wizard and the /qwkhub/apply API are both default-identity-only
    # by design; see HubIdentity), but stamped explicitly so
    # approve_qwk_request() can propagate it onto the created QWKNode
    # without guessing.
    hub_identity_id     = db.Column(db.Integer, db.ForeignKey('hub_identities.id'),
                                    default=_default_hub_identity_id, nullable=True, index=True)

    hub_identity = db.relationship('HubIdentity', backref=db.backref('qwk_node_requests', lazy='dynamic'))

    def __repr__(self):
        return f'<QWKNodeRequest {self.packet_id} [{self.status}]>'


class NetworkJoinConfig(db.Model):
    """Config for the public "apply to join this network" page
    (anetbbs/web/network_join.py). One config per HubIdentity, not per
    EchomailNetwork row -- a hub's BinkP and QWK EchomailNetwork rows
    share one set of areas and one real-world join process (a real
    applicant's infopack has a single application template covering
    both transports), so one join-form config covers both transports of
    one hub identity.

    Was a true install-wide singleton before multi-hub-identity support;
    now there is one row per HubIdentity, addressed via
    NetworkJoinConfig.get(hub_identity_id) -- the classmethod's default
    argument resolves to the install's default identity, so the many
    existing zero-arg call sites keep working unchanged for installs
    with only one hub identity (the common case).
    """
    __tablename__ = 'network_join_config'

    id = db.Column(db.Integer, primary_key=True)
    hub_identity_id = db.Column(db.Integer, db.ForeignKey('hub_identities.id'),
                                default=_default_hub_identity_id, nullable=True, index=True)
    enabled = db.Column(db.Boolean, default=False, nullable=False)
    network_name = db.Column(db.String(100), default='')
    intro_text = db.Column(db.Text)
    # BinkP sequential node numbering (optional). When both are set, node
    # approval auto-assigns the next unused {zone}:{net}/N address instead
    # of trusting the applicant-submitted binkp_ftn_address verbatim. Leave
    # unset (either/both NULL) to keep the legacy behavior: use whatever
    # the applicant typed in as-is. QWK packet_id is never auto-numbered --
    # that stays fully applicant/sysop-chosen regardless of this setting.
    binkp_zone = db.Column(db.Integer)
    binkp_net = db.Column(db.Integer)
    infopack_filename = db.Column(db.String(255))
    infopack_original_filename = db.Column(db.String(255))
    infopack_uploaded_at = db.Column(db.DateTime)
    infopack_size = db.Column(db.Integer)
    rules_member_name = db.Column(db.String(255))
    rules_text = db.Column(db.Text)
    rules_text_extracted_at = db.Column(db.DateTime)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow,
                           onupdate=datetime.utcnow)

    hub_identity = db.relationship('HubIdentity', backref=db.backref('join_configs', lazy='dynamic'))

    @classmethod
    def get(cls, hub_identity_id=None):
        """Return this hub identity's join-form config row, creating it
        (disabled) if absent. hub_identity_id=None resolves to the
        install's default identity -- every pre-multi-hub call site
        keeps working unchanged for installs with only one identity."""
        if hub_identity_id is None:
            hub_identity_id = _default_hub_identity_id()
        row = cls.query.filter_by(hub_identity_id=hub_identity_id).first()
        if row is None:
            row = cls(hub_identity_id=hub_identity_id)
            db.session.add(row)
            db.session.commit()
        return row


class NetworkJoinRequest(db.Model):
    """A public application to join this hub's network, submitted via
    the anonymous /join/ web form. Generic across transports -- an
    applicant may fill in BinkP details, QWK details, or both, matching
    the real-world infopack application template (see NetworkJoinConfig)
    that asks for both in one form.

    No password-input fields anywhere: the real session/download
    password is always hub-generated at approval time (see
    approve_join_request in anetbbs/web/hub_admin.py), mirroring
    QWKNodeRequest's existing approval flow -- never trust a credential
    proposed by an unauthenticated web submitter.
    """
    __tablename__ = 'network_join_requests'

    id = db.Column(db.Integer, primary_key=True)
    # Which hub identity this application was submitted to -- set
    # explicitly by the /join/ (default identity) or /join/<slug>/
    # (a specific identity) route at submission time, so approval reads
    # NetworkJoinConfig.get(request.hub_identity_id) instead of always
    # the default identity's zone:net auto-numbering.
    hub_identity_id = db.Column(db.Integer, db.ForeignKey('hub_identities.id'),
                                default=_default_hub_identity_id, nullable=True, index=True)
    # Applicant-supplied, general info
    name = db.Column(db.String(100))
    location = db.Column(db.String(150))
    bbs_name = db.Column(db.String(100), nullable=False)
    bbs_software = db.Column(db.String(100))
    bbs_os = db.Column(db.String(100))
    telnet_address = db.Column(db.String(200))
    website_url = db.Column(db.String(400))
    email = db.Column(db.String(200), nullable=False)
    # BinkP section -- blank if not requesting BinkP
    binkp_ftn_address = db.Column(db.String(60))
    binkp_crash_or_hold = db.Column(db.String(10))
    # QWK section -- blank if not requesting QWK
    qwk_packet_id = db.Column(db.String(8))
    notes = db.Column(db.Text)
    # The read-and-checked rules gate. Rejected server-side on submit if
    # not true, not just disabled client-side.
    rules_ack = db.Column(db.Boolean, nullable=False, default=False)
    # Submission meta
    status = db.Column(db.String(20), default='pending', index=True)
    ip_address = db.Column(db.String(64))
    user_agent = db.Column(db.String(255))
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    # Review
    reviewed_at = db.Column(db.DateTime)
    reviewed_by = db.Column(db.String(100))
    deny_reason = db.Column(db.Text)
    # Approval output -- zero, one, or two of these get set depending on
    # which transport section(s) the applicant filled in.
    binkp_node_id = db.Column(db.Integer, db.ForeignKey('binkp_nodes.id'), nullable=True)
    qwk_node_id = db.Column(db.Integer, db.ForeignKey('qwk_nodes.id'), nullable=True)
    generated_binkp_password = db.Column(db.String(50))
    generated_qwk_password = db.Column(db.String(50))
    # Credentials-email delivery tracking. Real gap found live: the
    # send has always been a one-shot, best-effort attempt at approval
    # time with NOTHING persisted about whether it actually succeeded
    # -- only a flash message (gone on next page load) and a log line.
    # A sysop approving several requests in a row had no way to look
    # back and tell which ones' emails silently failed (SMTP relay
    # bounce/greylist on the recipient's end, etc.) short of grepping
    # the app log. email_sent_at is set only on a SUCCESSFUL send (and
    # is never cleared by a later failed retry); email_last_attempt_at
    # updates on every attempt, success or not; email_error holds the
    # most recent failure reason, cleared on a subsequent success.
    email_sent_at = db.Column(db.DateTime)
    email_last_attempt_at = db.Column(db.DateTime)
    email_error = db.Column(db.Text)

    hub_identity = db.relationship('HubIdentity', backref=db.backref('join_requests', lazy='dynamic'))

    def __repr__(self):
        return f'<NetworkJoinRequest {self.bbs_name} [{self.status}]>'


class EbookCache(db.Model):
    """Fetched-once, cached-forever ebook text. Book content never
    changes once published, so unlike RssItem (re-polled periodically)
    this is a fetch-on-first-request cache with no expiry.
    """
    __tablename__ = 'ebook_cache'
    __table_args__ = (
        db.UniqueConstraint('source', 'source_id', name='uq_ebook_cache_source_id'),
    )

    id = db.Column(db.Integer, primary_key=True)
    source = db.Column(db.String(20), nullable=False, default='gutenberg')
    source_id = db.Column(db.String(50), nullable=False, index=True)
    title = db.Column(db.String(300))
    author = db.Column(db.String(300))
    language = db.Column(db.String(10))
    content = db.Column(db.Text)          # cleaned plain-text body
    chapters_json = db.Column(db.Text)    # JSON list of {title, start_offset}
    fetched_at = db.Column(db.DateTime, default=datetime.utcnow)

    def __repr__(self):
        return f'<EbookCache {self.source}:{self.source_id} "{self.title}">'


class EbookBookmark(db.Model):
    """A named bookmark within a book, per user."""
    __tablename__ = 'ebook_bookmarks'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer,
                        db.ForeignKey('users.id', ondelete='CASCADE'),
                        nullable=False, index=True)
    source = db.Column(db.String(20), nullable=False, default='gutenberg')
    source_id = db.Column(db.String(50), nullable=False, index=True)
    title = db.Column(db.String(300))
    author = db.Column(db.String(300))
    name = db.Column(db.String(100))
    position = db.Column(db.Integer, default=0)  # character offset into content
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    user = db.relationship('User', backref='ebook_bookmarks')

    def __repr__(self):
        return f'<EbookBookmark {self.source}:{self.source_id} "{self.name}" user={self.user_id}>'


class EbookReadingHistory(db.Model):
    """Per-user 'last read here' marker, one row per (user, book) —
    mirrors RssReadStatus's presence-based idiom but also tracks position
    so 'continue reading' can resume exactly where the user left off.
    """
    __tablename__ = 'ebook_reading_history'
    __table_args__ = (
        db.UniqueConstraint('user_id', 'source', 'source_id',
                             name='uq_ebook_history_user_book'),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer,
                        db.ForeignKey('users.id', ondelete='CASCADE'),
                        nullable=False, index=True)
    source = db.Column(db.String(20), nullable=False, default='gutenberg')
    source_id = db.Column(db.String(50), nullable=False, index=True)
    title = db.Column(db.String(300))
    author = db.Column(db.String(300))
    last_position = db.Column(db.Integer, default=0)
    last_read_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)

    user = db.relationship('User', backref='ebook_history')

    def __repr__(self):
        return f'<EbookReadingHistory {self.source}:{self.source_id} user={self.user_id}>'


class MeadowlarkSave(db.Model):
    """Per-user save slot for the Meadowlark Valley town-builder web game.
    Mirrors the standalone (pre-migration) client's 3-slot localStorage
    scheme -- one row per (user, slot), state_json holding the same JSON
    blob serializeState()/deserializeState() (js/state.js) already
    produce/consume, so the client-side save format didn't need to
    change, only where it's persisted to.

    day/population/season are denormalized out of state_json purely so
    the slot-picker UI can list summaries (GET /games/meadowlark/saves)
    without deserializing every slot's full state server-side.
    """
    __tablename__ = 'meadowlark_saves'
    __table_args__ = (
        db.UniqueConstraint('user_id', 'slot', name='uq_meadowlark_save_user_slot'),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer,
                        db.ForeignKey('users.id', ondelete='CASCADE'),
                        nullable=False, index=True)
    slot = db.Column(db.Integer, nullable=False, default=1)
    state_json = db.Column(db.Text, nullable=False)
    day = db.Column(db.Integer, default=1)
    population = db.Column(db.Integer, default=0)
    season = db.Column(db.Integer, default=0)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow,
                           onupdate=datetime.utcnow, index=True)

    user = db.relationship('User', backref='meadowlark_saves')

    def __repr__(self):
        return f'<MeadowlarkSave user={self.user_id} slot={self.slot} day={self.day}>'


class DarkForcesSave(db.Model):
    """Per-user save slot for the ANetDarkForces web game. Mirrors
    MeadowlarkSave's pattern exactly -- one row per (user, slot),
    state_json holding the same JSON blob serializeState()/
    deserializeState() (js/state.js) already produce/consume, so the
    client-side save format didn't need to change, only where it's
    persisted to.

    level_name/level_index/player_level are denormalized out of
    state_json purely so the slot-picker UI can list summaries (GET
    /games/darkforces/saves) without deserializing every slot's full
    state server-side -- the server has no independent copy of the
    LEVELS array to look level_index up against, so the client computes
    and sends these three fields alongside state_json on every save.
    """
    __tablename__ = 'darkforces_saves'
    __table_args__ = (
        db.UniqueConstraint('user_id', 'slot', name='uq_darkforces_save_user_slot'),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer,
                        db.ForeignKey('users.id', ondelete='CASCADE'),
                        nullable=False, index=True)
    slot = db.Column(db.Integer, nullable=False, default=1)
    state_json = db.Column(db.Text, nullable=False)
    level_name = db.Column(db.String(64))
    level_index = db.Column(db.Integer, default=0)
    player_level = db.Column(db.Integer, default=1)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow,
                           onupdate=datetime.utcnow, index=True)

    user = db.relationship('User', backref='darkforces_saves')

    def __repr__(self):
        return f'<DarkForcesSave user={self.user_id} slot={self.slot} level={self.level_name}>'


# ---------------------------------------------------------------------------
# The Shattered Realm (native MUD door, anetbbs/features/mud/) -- Phase 5 of
# the door-games roadmap. See docs/40-mud.md for the full design writeup.
# ---------------------------------------------------------------------------

class MudMobTemplate(db.Model):
    """Admin-editable monster catalog (Admin -> MUD -> Mobs). A
    MudRoom's own mob_template_id points here -- combat.py instances a
    fresh copy of these stats per player encounter (mobs are instanced
    per player, not a single shared-HP mob synced across every
    process -- see docs/40-mud.md's "Multiplayer" section for why)."""
    __tablename__ = 'mud_mob_templates'

    id = db.Column(db.Integer, primary_key=True)
    slug = db.Column(db.String(80), unique=True, nullable=False)
    name = db.Column(db.String(100), nullable=False)
    description = db.Column(db.Text)
    level = db.Column(db.Integer, nullable=False, default=1)
    hp = db.Column(db.Integer, nullable=False, default=10)
    attack = db.Column(db.Integer, nullable=False, default=3)
    defense = db.Column(db.Integer, nullable=False, default=0)
    xp_reward = db.Column(db.Integer, nullable=False, default=10)
    gold_reward = db.Column(db.Integer, nullable=False, default=5)

    def __repr__(self):
        return f'<MudMobTemplate {self.slug}>'


class MudItemTemplate(db.Model):
    """Admin-editable item catalog (Admin -> MUD -> Items). A
    MudCharacter's own inventory_json references rows here by slug
    (not by id -- a slug survives a reseed/reimport, a raw id doesn't).
    """
    __tablename__ = 'mud_item_templates'

    id = db.Column(db.Integer, primary_key=True)
    slug = db.Column(db.String(80), unique=True, nullable=False)
    name = db.Column(db.String(100), nullable=False)
    description = db.Column(db.Text)
    item_type = db.Column(db.String(20), nullable=False, default='misc')
    # weapon/armor: db.String(20) in ('weapon', 'armor', 'consumable',
    # 'quest', 'misc') -- not an Enum column, matching Game.game_type's
    # own plain-string-discriminator convention elsewhere in this file.
    attack_bonus = db.Column(db.Integer, nullable=False, default=0)
    defense_bonus = db.Column(db.Integer, nullable=False, default=0)
    heal_amount = db.Column(db.Integer, nullable=False, default=0)
    value = db.Column(db.Integer, nullable=False, default=0)
    is_shop_stock = db.Column(db.Boolean, nullable=False, default=False)
    # Nullable -- blank means any class can wear/wield it. One of
    # anetbbs/features/mud/classes.py's CLASS_SLUGS, kept as a plain
    # string (not a FK) since classes are code-defined, not an
    # admin-editable table -- see that module's own docstring for why.
    required_class = db.Column(db.String(20), nullable=True)

    def __repr__(self):
        return f'<MudItemTemplate {self.slug}>'


class MudRoom(db.Model):
    """One room in the world graph. `mob_template_id` is the room's
    own wandering-mob spawn, if any -- nullable (a safe room, e.g. the
    starting village, has none). Exits are a separate table
    (MudExit) rather than fixed direction columns here, so a sysop can
    add rooms/connections through Admin -> MUD -> Rooms without a
    schema change."""
    __tablename__ = 'mud_rooms'

    id = db.Column(db.Integer, primary_key=True)
    slug = db.Column(db.String(80), unique=True, nullable=False)
    zone = db.Column(db.String(50), nullable=False, default='village')
    name = db.Column(db.String(100), nullable=False)
    description = db.Column(db.Text, nullable=False)
    mob_template_id = db.Column(db.Integer,
                                db.ForeignKey('mud_mob_templates.id'),
                                nullable=True, index=True)
    # A sysop-designatable special room feature -- 'shop'/'healer'/None
    # -- rather than hardcoding specific room slugs in game code, so
    # Admin -> MUD -> Rooms can relocate or add a shop/healer without a
    # code change (matches this codebase's broader data-driven
    # philosophy: menus/ANSI art/themes are all admin-editable, not
    # hardcoded either).
    feature = db.Column(db.String(20), nullable=True)

    mob_template = db.relationship('MudMobTemplate')

    def __repr__(self):
        return f'<MudRoom {self.slug}>'


class MudExit(db.Model):
    """One directional connection: `room_id` --<direction>--> `target_
    room_id`. Not auto-bidirectional -- a sysop building a one-way exit
    (a drop-down trapdoor, a locked gate) is a normal, valid MUD-
    building pattern, so a two-way corridor needs two MudExit rows, one
    each direction, same as any real MUD area-building tool."""
    __tablename__ = 'mud_exits'
    __table_args__ = (
        db.UniqueConstraint('room_id', 'direction', name='uq_mud_exit_room_direction'),
    )

    id = db.Column(db.Integer, primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey('mud_rooms.id'),
                        nullable=False, index=True)
    direction = db.Column(db.String(20), nullable=False)
    target_room_id = db.Column(db.Integer, db.ForeignKey('mud_rooms.id'),
                               nullable=False, index=True)

    room = db.relationship('MudRoom', foreign_keys=[room_id],
                           backref=db.backref('exits', lazy='dynamic'))
    target_room = db.relationship('MudRoom', foreign_keys=[target_room_id])

    def __repr__(self):
        return f'<MudExit {self.direction} from room={self.room_id} to room={self.target_room_id}>'


class MudQuestTemplate(db.Model):
    """Admin-editable quest catalog (Admin -> MUD -> Quests). A quest
    is given by whichever room has `giver_room_id` pointing at it (that
    room's own description/the `quests`/`accept` verbs surface it to a
    player standing there), and is completed by defeating
    `target_mob_slug` (anetbbs.models.MudMobTemplate.slug) anywhere in
    the world `target_count` times -- not scoped to one specific room,
    since a mob template is itself shared across every room that
    spawns it (a more flexible design than per-room kill tracking)."""
    __tablename__ = 'mud_quest_templates'

    id = db.Column(db.Integer, primary_key=True)
    slug = db.Column(db.String(80), unique=True, nullable=False)
    name = db.Column(db.String(100), nullable=False)
    description = db.Column(db.Text)
    giver_room_id = db.Column(db.Integer, db.ForeignKey('mud_rooms.id'),
                              nullable=False, index=True)
    target_mob_slug = db.Column(db.String(80), nullable=False)
    target_count = db.Column(db.Integer, nullable=False, default=1)
    reward_xp = db.Column(db.Integer, nullable=False, default=0)
    reward_gold = db.Column(db.Integer, nullable=False, default=0)
    reward_item_slug = db.Column(db.String(80), nullable=True)

    giver_room = db.relationship('MudRoom')

    def __repr__(self):
        return f'<MudQuestTemplate {self.slug}>'


class MudCharacter(db.Model):
    """One persistent character per account -- the MUD-genre
    convention (a character is a persistent identity, not a save slot
    the way MeadowlarkSave/DarkForcesSave's multi-slot pattern is for a
    single-player game), hence `user_id` is UNIQUE here rather than
    paired with a slot number.

    inventory_json is a compact JSON list (`[{"item_slug":str,
    "qty":int,"equipped":bool}, ...]`) referencing MudItemTemplate.slug
    -- a real join table isn't needed for a small per-character carry
    list, matching this codebase's own precedent of a JSON blob column
    for save-shaped state (MeadowlarkSave/DarkForcesSave) while keeping
    the admin-editable CATALOG itself (MudItemTemplate) a real table.

    quests_json is the same JSON-blob-for-per-character-progress
    pattern applied to quests: `[{"quest_slug":str, "progress":int,
    "completed":bool, "turned_in":bool}, ...]`, referencing
    MudQuestTemplate.slug -- the quest CATALOG is a real table, the
    per-character progress tracking isn't, same reasoning as inventory.

    char_class is one of anetbbs.features.mud.classes.CLASS_SLUGS,
    chosen once at character creation and permanent -- classes are
    code-defined (base stats, per-level growth, abilities), not an
    admin-editable table, since unlike rooms/items/mobs a class's
    actual BEHAVIOR (what its abilities do) is logic, not a flat stat
    block. mana/mana_max are 0 for a class with no spells (Warrior/
    Rogue) -- simplest shared schema, unused columns cost nothing.
    """
    __tablename__ = 'mud_characters'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer,
                        db.ForeignKey('users.id', ondelete='CASCADE'),
                        nullable=False, unique=True, index=True)
    name = db.Column(db.String(50), nullable=False)
    char_class = db.Column(db.String(20), nullable=False, default='warrior')
    level = db.Column(db.Integer, nullable=False, default=1)
    xp = db.Column(db.Integer, nullable=False, default=0)
    xp_next = db.Column(db.Integer, nullable=False, default=20)
    hp = db.Column(db.Integer, nullable=False, default=20)
    hp_max = db.Column(db.Integer, nullable=False, default=20)
    mana = db.Column(db.Integer, nullable=False, default=0)
    mana_max = db.Column(db.Integer, nullable=False, default=0)
    attack = db.Column(db.Integer, nullable=False, default=4)
    defense = db.Column(db.Integer, nullable=False, default=1)
    gold = db.Column(db.Integer, nullable=False, default=10)
    current_room_id = db.Column(db.Integer, db.ForeignKey('mud_rooms.id'),
                                nullable=True, index=True)
    inventory_json = db.Column(db.Text, nullable=False, default='[]')
    quests_json = db.Column(db.Text, nullable=False, default='[]')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    last_played_at = db.Column(db.DateTime, default=datetime.utcnow,
                               onupdate=datetime.utcnow)

    user = db.relationship('User', backref=db.backref(
        'mud_character', uselist=False))
    current_room = db.relationship('MudRoom')

    def __repr__(self):
        return f'<MudCharacter {self.name} user={self.user_id} lvl={self.level}>'
