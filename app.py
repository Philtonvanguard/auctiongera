from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, session
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, UserMixin, login_user, logout_user, login_required, current_user
from werkzeug.security import generate_password_hash, check_password_hash
from datetime import datetime, timezone, timedelta
import os
import uuid
import threading
from collections import Counter, namedtuple
import requests as http_requests
from sqlalchemy import text
from i18n import _, page_lang

# No default webhook URLs. These used to default to a duckdns host that was
# decommissioned, so every notification POSTed into the void and the failure was
# swallowed. Unset now means "do nothing", which is at least honest.
N8N_BID_WEBHOOK = os.environ.get('N8N_BID_WEBHOOK', '')
N8N_PAYMENT_WEBHOOK = os.environ.get('N8N_PAYMENT_WEBHOOK', '')

# Bid alerts go straight to Emailit. The only n8n instance is local, so routing
# mail through it would mean alerts stopped whenever that machine was off.
EMAILIT_ENDPOINT = 'https://api.emailit.com/v2/emails'
EMAILIT_API_KEY = os.environ.get('EMAILIT_API_KEY', '')
# Must be on a domain verified in Emailit. vipelex.com is verified.
ALERT_FROM_EMAIL = os.environ.get('ALERT_FROM_EMAIL', 'AuctionGera <noreply@vipelex.com>')
ALERT_TO_EMAIL = os.environ.get('ALERT_TO_EMAIL', '')


def _in_background(fn):
    threading.Thread(target=fn, daemon=True).start()


def notify_n8n(url, data):
    """POST to an n8n webhook in the background. No-op when the URL is unset."""
    if not url:
        return

    def _send():
        try:
            http_requests.post(url, json=data, timeout=5)
        except Exception as exc:
            print('[WARN] webhook post failed: %s' % exc)
    _in_background(_send)


def send_alert_email(subject, text, reply_to=None):
    """Email the operator via Emailit, in the background so a bidder never waits
    on mail latency. Failures are logged rather than swallowed: a bid alert that
    vanishes silently is exactly the bug this replaces."""
    if not (EMAILIT_API_KEY and ALERT_TO_EMAIL):
        print('[WARN] Emailit not configured (EMAILIT_API_KEY/ALERT_TO_EMAIL); '
              'alert not sent: %s' % subject)
        return

    payload = {
        'from': ALERT_FROM_EMAIL,
        'to': ALERT_TO_EMAIL,
        # Strip newlines: the subject carries user-supplied names.
        'subject': ' '.join(subject.split()),
        'text': text,
    }
    if reply_to:
        payload['reply_to'] = reply_to

    def _send():
        try:
            res = http_requests.post(
                EMAILIT_ENDPOINT, json=payload, timeout=10,
                headers={'Authorization': 'Bearer ' + EMAILIT_API_KEY})
            if res.status_code >= 400:
                print('[WARN] Emailit returned %s: %s' % (res.status_code, res.text[:200]))
        except Exception as exc:
            print('[WARN] Emailit send failed: %s' % exc)
    _in_background(_send)

app = Flask(__name__)

# Use environment variables in production (Railway sets these automatically)
# No hardcoded fallback: this repo is public, so a known key means forgeable sessions.
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY') or os.urandom(32)
if not os.environ.get('SECRET_KEY'):
    print('[WARN] SECRET_KEY unset - using a random key. Logins drop on every restart, '
          'and break entirely with more than one gunicorn worker. Set SECRET_KEY in Render.')

# Use PostgreSQL on Railway if DATABASE_URL is set, else fall back to local SQLite
database_url = os.environ.get('DATABASE_URL', 'sqlite:///auctiongera.db')
# Railway provides postgres:// but SQLAlchemy needs postgresql://
if database_url.startswith('postgres://'):
    database_url = database_url.replace('postgres://', 'postgresql://', 1)
app.config['SQLALCHEMY_DATABASE_URI'] = database_url
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

# Render sets RENDER=true. Local dev runs on plain http, where a Secure cookie never comes back.
app.config['SESSION_COOKIE_SECURE'] = bool(os.environ.get('RENDER'))
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'

# The static half gets the same set from web/public/_headers. Change both together.
# script-src is what stops Cloudflare's auto-injected Web Analytics beacon
# (static.cloudflareinsights.com), which would otherwise run before any consent.
# The tawk.to and jsdelivr entries are for the optional chat widget.
SECURITY_HEADERS = {
    'Strict-Transport-Security': 'max-age=31536000; includeSubDomains',
    'X-Content-Type-Options': 'nosniff',
    'Referrer-Policy': 'strict-origin-when-cross-origin',
    'X-Frame-Options': 'SAMEORIGIN',
    'Permissions-Policy': 'camera=(), microphone=(), geolocation=()',
    'Content-Security-Policy': "frame-ancestors 'self'; object-src 'none'; base-uri 'self'; script-src 'self' 'unsafe-inline' https://*.tawk.to https://cdn.jsdelivr.net; upgrade-insecure-requests",
}


@app.after_request
def _security_headers(response):
    for k, v in SECURITY_HEADERS.items():
        response.headers.setdefault(k, v)
    return response

# Single source for the password rule: the register route enforces it and
# register.html quotes it, so the hint and the check cannot drift apart again.
MIN_PASSWORD_LENGTH = 8
app.jinja_env.globals['MIN_PASSWORD_LENGTH'] = MIN_PASSWORD_LENGTH

# Published business identity. CAN-SPAM wants a real postal address in any
# marketing mail, and the footer, the contact details and the legal pages all
# have to agree, so they read these rather than each carrying their own copy.
# The address is the LLC's registered commercial mailbox, never a home address.
BUSINESS = {
    'entity': 'Vipelex LLC',
    'jurisdiction': 'Delaware',
    'email': 'spinner@vipelex.com',
    # Digits only for tel:/sms: links, formatted separately for display.
    'phone': '+13022768934',
    'phone_display': '(302) 276-8934',
    'address_line': '254 Chapman Rd, Ste 208, PMB 20052',
    'address_city': 'Newark, DE 19702',
}
app.jinja_env.globals['BUSINESS'] = BUSINESS

# Same default as web/app/layout.tsx, so canonical URLs on both halves name one origin.
app.jinja_env.globals['SITE_URL'] = os.environ.get('SITE_URL', 'https://auctiongera.bid').rstrip('/')

# ─── Spanish ─────────────────────────────────────────────────────────────────
# A handful of pages also answer under /es/. bilingual() registers a view twice,
# passing lang='en' or lang='es', and url_for(endpoint, lang=...) builds either.
# A bare url_for(endpoint) still gives the English URL, so existing links and
# login_manager.login_view are unchanged.

def bilingual(rule, **options):
    def register(view):
        app.add_url_rule(rule, view_func=view, defaults={'lang': 'en'}, **options)
        app.add_url_rule('/es' + rule, view_func=view, defaults={'lang': 'es'}, **options)
        return view
    return register


def home_url(lang):
    # The Spanish home page is a static Next.js page, not a Flask route.
    return '/es' if lang == 'es' else url_for('index')


def localized(template, lang):
    return 'es/' + template if lang == 'es' else template


@app.context_processor
def _language():
    lang = page_lang()
    other = 'en' if lang == 'es' else 'es'
    twin = request.endpoint if 'lang' in (request.view_args or {}) else None
    return {
        'lang': lang,
        'home': home_url(lang),
        # Pages with a twin get hreflang links and a switch to it. The rest
        # (lot pages, admin) switch to the other language's home page.
        'alternates': {code: url_for(twin, lang=code) for code in ('en', 'es')} if twin else None,
        'lang_switch': url_for(twin, lang=other) if twin else home_url(other),
        'lang_switch_label': 'English' if lang == 'es' else 'Español',
        'lang_switch_code': other,
    }


app.jinja_env.globals['_'] = _

# Tawk.to chat widget renders only when BOTH are set (Render > Environment).
# Get the two IDs from the widget embed code: embed.tawk.to/<property>/<widget>
app.config['TAWK_PROPERTY_ID'] = os.environ.get('TAWK_PROPERTY_ID', '')
app.config['TAWK_WIDGET_ID'] = os.environ.get('TAWK_WIDGET_ID', '')

db = SQLAlchemy(app)
login_manager = LoginManager(app)
login_manager.login_view = 'login'
login_manager.login_message_category = 'info'


# ─── Models ───────────────────────────────────────────────────────────────────

class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)
    is_admin = db.Column(db.Boolean, default=False)
    # Separate from the account itself: the register form offers it as an
    # optional tick, the privacy policy promises marketing only on opt-in, and
    # /opt-out clears it. Nullable on purpose so the ALTER on the live table
    # needs no backfill, and a NULL reads as "never opted in".
    marketing_opt_in = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    bids = db.relationship('Bid', backref='bidder', lazy=True)

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)


class Auction(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=False)
    shed_type = db.Column(db.String(100), nullable=False)
    dimensions = db.Column(db.String(100))
    location = db.Column(db.String(200))
    condition = db.Column(db.String(50))
    starting_price = db.Column(db.Float, nullable=False)
    reserve_price = db.Column(db.Float, default=0)
    bid_increment = db.Column(db.Float, default=50.0)
    current_price = db.Column(db.Float, nullable=False)
    image_url = db.Column(db.String(500), default='')
    # Additional photos, one URL per line. A delimited column rather than a
    # LotImage table: a lot has a handful of photos in a fixed order and no
    # per-photo data, so a join table would buy ordering we already get for
    # free. Revisit if photos ever need captions or their own upload records.
    extra_images = db.Column(db.Text, default='')
    start_time = db.Column(db.DateTime, nullable=False)
    end_time = db.Column(db.DateTime, nullable=False)
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    bids = db.relationship('Bid', backref='auction', lazy=True, order_by='Bid.created_at.desc()')

    @property
    def status(self):
        now = datetime.utcnow()
        if not self.is_active:
            return 'cancelled'
        if now < self.start_time:
            return 'upcoming'
        if now > self.end_time:
            return 'ended'
        return 'live'

    @property
    def images(self):
        """Every photo for this lot, cover first.

        One accessor so the card, the detail page, and the JSON feed cannot
        disagree about which image leads. Duplicates are dropped, since pasting
        the cover into the extras box is the obvious mistake to make.
        """
        urls = [self.image_url] if self.image_url else []
        urls += [line.strip() for line in (self.extra_images or '').splitlines()
                 if line.strip()]
        seen = set()
        return [u for u in urls if not (u in seen or seen.add(u))]

    @property
    def highest_bid(self):
        if self.bids:
            return max(self.bids, key=lambda b: b.amount)
        return None

    @property
    def bid_count(self):
        return len(self.bids)


class Bid(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    amount = db.Column(db.Float, nullable=False)
    auction_id = db.Column(db.Integer, db.ForeignKey('auction.id'), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    ip_address = db.Column(db.String(50))


# ── Privacy-first analytics — no IP, no cookies, no PII ─────────────────────
class PageView(db.Model):
    __tablename__ = 'pageview'
    id   = db.Column(db.Integer, primary_key=True)
    path = db.Column(db.String(255), nullable=False, index=True)
    ref  = db.Column(db.String(255))          # referrer hostname only
    ts   = db.Column(db.Integer, nullable=False, index=True)  # unix epoch


# ── Privacy rights requests (CCPA/CPRA, GDPR) ───────────────────────────────
# The row is written before any email is attempted, and the visitor is only
# told the request was received once that commit succeeds. The old page built a
# mailto: link, opened the mail client, and displayed "we've recorded your
# request" whether or not mail ever left. Anyone without a mail handler lost
# their request and was told it had worked.
class PrivacyRequest(db.Model):
    __tablename__ = 'privacy_request'
    id         = db.Column(db.Integer, primary_key=True)
    email      = db.Column(db.String(120), nullable=False, index=True)
    username   = db.Column(db.String(80))
    kind       = db.Column(db.String(32), nullable=False)
    notes      = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)


@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))


# ─── Routes ───────────────────────────────────────────────────────────────────

@app.route('/')
def index():
    now = datetime.utcnow()
    live_auctions = Auction.query.filter(
        Auction.is_active == True,
        Auction.start_time <= now,
        Auction.end_time >= now
    ).order_by(Auction.end_time.asc()).all()

    upcoming_auctions = Auction.query.filter(
        Auction.is_active == True,
        Auction.start_time > now
    ).order_by(Auction.start_time.asc()).all()

    ended_auctions = Auction.query.filter(
        Auction.end_time < now
    ).order_by(Auction.end_time.desc()).limit(6).all()

    return render_template('index.html',
                           live_auctions=live_auctions,
                           upcoming_auctions=upcoming_auctions,
                           ended_auctions=ended_auctions)


@app.route('/auction/<int:auction_id>')
def auction_detail(auction_id):
    auction = Auction.query.get_or_404(auction_id)
    recent_bids = Bid.query.filter_by(auction_id=auction_id)\
        .order_by(Bid.created_at.desc()).limit(20).all()
    return render_template('auction_detail.html', auction=auction, recent_bids=recent_bids)


@app.route('/auction/<int:auction_id>/bid', methods=['POST'])
@login_required
def place_bid(auction_id):
    auction = Auction.query.get_or_404(auction_id)
    now = datetime.utcnow()

    if auction.status != 'live':
        return jsonify({'success': False, 'message': 'Auction is not currently active.'})

    try:
        bid_amount = float(request.json.get('amount', 0))
    except (ValueError, TypeError):
        return jsonify({'success': False, 'message': 'Invalid bid amount.'})

    min_bid = auction.current_price + auction.bid_increment
    if bid_amount < min_bid:
        return jsonify({'success': False,
                        'message': f'Minimum bid is ${min_bid:,.2f}'})

    bid = Bid(
        amount=bid_amount,
        auction_id=auction_id,
        user_id=current_user.id,
        ip_address=request.remote_addr
    )
    previous_price = auction.current_price
    auction.current_price = bid_amount
    db.session.add(bid)
    db.session.commit()

    # Notify n8n — bid notification email
    notify_n8n(N8N_BID_WEBHOOK, {
        'type': 'new_bid',
        'auction_id': auction.id,
        'auction_title': auction.title,
        'bidder': current_user.username,
        'bidder_email': current_user.email,
        'amount': bid_amount,
        'bid_count': auction.bid_count,
        'previous_price': previous_price,
        'end_time': auction.end_time.isoformat(),
    })

    # Notify n8n — log bid as transaction in Firefly III
    notify_n8n(N8N_PAYMENT_WEBHOOK, {
        'type': 'sale',
        'auction_id': auction.id,
        'auction_title': auction.title,
        'buyer': current_user.username,
        'seller': 'AuctionGera',
        'amount': bid_amount,
    })

    send_alert_email(
        'New bid: ${:,.2f} on {}'.format(bid_amount, auction.title),
        '\n'.join([
            '{} bid ${:,.2f} on "{}".'.format(current_user.username, bid_amount, auction.title),
            '',
            'Previous price: ${:,.2f}'.format(previous_price),
            'Total bids:     {}'.format(auction.bid_count),
            'Closes:         {} UTC'.format(auction.end_time.strftime('%Y-%m-%d %H:%M')),
            'Bidder email:   {}'.format(current_user.email),
        ]),
        reply_to=current_user.email,
    )

    return jsonify({
        'success': True,
        'message': f'Bid of ${bid_amount:,.2f} placed successfully!',
        'new_price': bid_amount,
        'bid_count': auction.bid_count,
        'bidder': current_user.username
    })


@app.route('/auction/<int:auction_id>/status')
def auction_status(auction_id):
    auction = Auction.query.get_or_404(auction_id)
    recent_bids = Bid.query.filter_by(auction_id=auction_id)\
        .order_by(Bid.created_at.desc()).limit(5).all()

    bids_data = [{
        'bidder': b.bidder.username,
        'amount': b.amount,
        'time': b.created_at.strftime('%H:%M:%S')
    } for b in recent_bids]

    status = auction.status
    winner = None
    if status == 'ended' and auction.highest_bid:
        winner = auction.highest_bid.bidder.username
        # Check if we already notified about this auction ending
        session_key = f'ended_notified_{auction_id}'
        if not session.get(session_key):
            session[session_key] = True
            # Log platform fee (e.g. 10% commission)
            commission = round(auction.current_price * 0.10, 2)
            notify_n8n(N8N_PAYMENT_WEBHOOK, {
                'type': 'fee',
                'auction_id': auction.id,
                'auction_title': auction.title,
                'buyer': winner,
                'seller': 'AuctionGera',
                'amount': commission,
            })

    return jsonify({
        'status': status,
        'current_price': auction.current_price,
        'bid_count': auction.bid_count,
        'end_time': auction.end_time.isoformat(),
        'start_time': auction.start_time.isoformat(),
        'recent_bids': bids_data,
        'winner': winner
    })


# ─── Auth ─────────────────────────────────────────────────────────────────────

@bilingual('/register', methods=['GET', 'POST'])
def register(lang):
    if current_user.is_authenticated:
        return redirect(home_url(lang))
    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        email = request.form.get('email', '').strip()
        password = request.form.get('password', '')
        confirm = request.form.get('confirm_password', '')

        if not all([username, email, password, confirm]):
            flash(_('All fields are required.'), 'danger')
            return render_template('register.html')
        if password != confirm:
            flash(_('Passwords do not match.'), 'danger')
            return render_template('register.html')
        # The form said "Min. 8 characters" while the input allowed 6 and the
        # server checked nothing at all, so a direct POST could set a one-
        # character password on an account that places money bids. One number,
        # enforced here, and the template hints now quote this same constant.
        if len(password) < MIN_PASSWORD_LENGTH:
            flash(_('Password must be at least %d characters.') % MIN_PASSWORD_LENGTH,
                  'danger')
            return render_template('register.html')
        # Case-insensitive, because login now matches that way. Allowing both
        # "Phil" and "phil" to exist would make a sign-in attempt ambiguous and
        # hand the account to whichever row came back first.
        if User.query.filter(db.func.lower(User.username) == username.lower()).first():
            flash(_('Username already taken.'), 'danger')
            return render_template('register.html')
        if User.query.filter(db.func.lower(User.email) == email.lower()).first():
            flash(_('Email already registered.'), 'danger')
            return render_template('register.html')

        user = User(username=username, email=email,
                    marketing_opt_in=bool(request.form.get('marketing_opt_in')))
        user.set_password(password)
        db.session.add(user)
        db.session.commit()
        flash(_('Account created! Please log in.'), 'success')
        return redirect(url_for('login', lang=lang))

    return render_template('register.html')


def safe_next(target):
    """Return `target` only if it is a path on this site, else None.

    Two problems at once. Anything absolute is an open redirect: /login?next=
    https://evil.example lands a freshly authenticated user on someone else's
    page. And "//evil.example" is protocol-relative, so it leaves the site
    while looking like a path. Only a single leading slash is accepted.
    """
    if not target:
        return None
    # Browsers read "/\evil.example" as "//evil.example", so a backslash in the
    # second position is the same escape.
    if not target.startswith('/') or target[1:2] in ('/', '\\'):
        return None
    return target


# Failed sign-ins per account, so a password cannot be guessed at full speed.
# Keyed on the typed name rather than the IP: behind the Pages proxy Render
# sees Cloudflare's address, not the visitor's.
# ponytail: per-process dict. Render runs one gunicorn worker; move to the DB
# if the service ever scales past one instance.
LOGIN_FAILS = {}
LOGIN_WINDOW = timedelta(minutes=15)
LOGIN_MAX_FAILS = 10


def recent_login_fails(key):
    cutoff = datetime.now(timezone.utc) - LOGIN_WINDOW
    fails = [t for t in LOGIN_FAILS.get(key, []) if t > cutoff]
    if fails:
        LOGIN_FAILS[key] = fails
    else:
        LOGIN_FAILS.pop(key, None)
    return len(fails)


def record_login_fail(key):
    if len(LOGIN_FAILS) > 10000:  # a spray of junk names cannot grow this forever
        LOGIN_FAILS.clear()
    LOGIN_FAILS.setdefault(key, []).append(datetime.now(timezone.utc))


@bilingual('/login', methods=['GET', 'POST'])
def login(lang):
    if current_user.is_authenticated:
        # Silently bouncing an already-signed-in user to a static page that
        # still says "Sign in to bid" is what makes login look broken.
        flash(_('You are already signed in as %s.') % current_user.username, 'info')
        return redirect(safe_next(request.args.get('next')) or home_url(lang))

    if request.method == 'POST':
        identifier = request.form.get('username', '').strip()
        password = request.form.get('password', '')
        # People type the email they registered with, and they capitalise
        # names. Matching only an exact-case username turns both into
        # "invalid username or password", which reads as a broken login.
        lowered = identifier.lower()
        user = (User.query
                .filter(db.or_(db.func.lower(User.username) == lowered,
                               db.func.lower(User.email) == lowered))
                .first())
        # One counter per account, whether they typed the username or the email.
        key = f'user:{user.id}' if user else lowered
        if recent_login_fails(key) >= LOGIN_MAX_FAILS:
            flash(_('Too many failed sign-in attempts for this account. Wait 15 minutes and try again.'), 'danger')
            return render_template('login.html'), 429
        if user and user.check_password(password):
            LOGIN_FAILS.pop(key, None)
            login_user(user, remember=request.form.get('remember') == 'on')
            flash(_('Welcome back, %s!') % user.username, 'success')
            return redirect(safe_next(request.args.get('next')) or home_url(lang))
        record_login_fail(key)
        flash(_('Invalid username or password.'), 'danger')
    return render_template('login.html')


@app.route('/logout')
@login_required
def logout():
    logout_user()
    flash('You have been logged out.', 'info')
    return redirect(url_for('index'))


@app.errorhandler(404)
def page_not_found(_e):
    """Cloudflare only serves the marketing 404 for paths it owns. Everything
    proxied here - every lot page, every mistyped /auction/<id> - was getting
    Werkzeug's bare white default, which is a dead end with no way back into
    the site. Sold lots are deleted, so this is a page real buyers reach."""
    return render_template('404.html'), 404


# ─── Legal / Compliance ───────────────────────────────────────────────────────

@bilingual('/terms')
def terms(lang):
    return render_template(localized('terms.html', lang))


@bilingual('/privacy')
def privacy(lang):
    return render_template(localized('privacy.html', lang))


@bilingual('/accessibility')
def accessibility(lang):
    return render_template(localized('accessibility.html', lang))


# The five choices offered on the opt-out page. Anything else is rejected
# rather than stored: this is the statutory rights channel, so a request we
# cannot act on must fail visibly instead of landing in the table as junk.
PRIVACY_REQUEST_KINDS = {
    'unsubscribe', 'all-comms', 'access', 'delete', 'ccpa-no-sale',
}


@bilingual('/opt-out', methods=['GET', 'POST'])
def opt_out(lang):
    if request.method == 'GET':
        return render_template(localized('opt_out.html', lang))

    data = request.get_json(silent=True) or request.form
    email = (data.get('email') or '').strip()[:120]
    kind = (data.get('request') or '').strip()
    local, _at, domain = email.partition('@')

    if not local or '.' not in domain:
        return jsonify({'error': _('Enter a valid email address.')}), 400
    if kind not in PRIVACY_REQUEST_KINDS:
        return jsonify({'error': _('Choose what you would like us to do.')}), 400

    privacy_request = PrivacyRequest(
        email=email,
        username=(data.get('username') or '').strip()[:80] or None,
        notes=(data.get('notes') or '').strip()[:2000] or None,
        kind=kind,
    )
    db.session.add(privacy_request)

    # Act on it here rather than waiting for the alert to be read. The statute
    # allows 10 business days; a flag that flips on submit cannot be forgotten
    # on a busy week. Access and deletion still need a human.
    if kind in ('unsubscribe', 'all-comms'):
        user = User.query.filter(db.func.lower(User.email) == email.lower()).first()
        if user is not None:
            user.marketing_opt_in = False

    db.session.commit()

    # Durable first, notification second. Emailit failing must not cost the
    # visitor their request, so this runs after the commit and never blocks it.
    send_alert_email(
        'AuctionGera privacy request: %s' % kind,
        'Request #%d\n'
        'Type: %s\n'
        'Email: %s\n'
        'Username: %s\n'
        'Notes: %s\n'
        'Language: %s\n'
        'Received: %s UTC\n'
        % (privacy_request.id, kind, email,
           privacy_request.username or '(not given)',
           privacy_request.notes or '(none)',
           'Spanish (sent from /es/opt-out)' if lang == 'es' else 'English',
           privacy_request.created_at.strftime('%Y-%m-%d %H:%M:%S')),
        reply_to=email)

    return jsonify({'ok': True, 'id': privacy_request.id}), 201


# ─── Analytics hit endpoint ───────────────────────────────────────────────────
# Same-origin beacon — no CORS needed. No IP stored. No cookies.
@app.route('/api/hit', methods=['POST'])
def analytics_hit():
    try:
        data = request.get_json(silent=True) or request.form
        path = str(data.get('p') or data.get('path') or '/')[:255]
        ref  = str(data.get('r') or data.get('ref') or '')[:255] or None
        db.session.add(PageView(path=path, ref=ref, ts=int(datetime.utcnow().timestamp())))
        db.session.commit()
    except Exception:
        pass
    return '', 204


# ─── Public JSON feed ─────────────────────────────────────────────────────────
# Read by the Next.js front end (server-side, so no CORS handling is needed).

def _lot_json(auction):
    return {
        'id': auction.id,
        'title': auction.title,
        'description': auction.description,
        'category': auction.shed_type,
        'dimensions': auction.dimensions,
        'location': auction.location,
        'condition': auction.condition,
        'starting_price': auction.starting_price,
        'current_price': auction.current_price,
        'bid_increment': auction.bid_increment,
        'bid_count': auction.bid_count,
        'image_url': auction.image_url,
        # Cover plus any extras. image_url stays for anything already reading it.
        'images': auction.images,
        'start_time': auction.start_time.isoformat(),
        'end_time': auction.end_time.isoformat(),
        'status': auction.status,
        # Relative on purpose. This feed is served through a proxy on the
        # public domain, so an absolute Render URL would send visitors off-site.
        'url': url_for('auction_detail', auction_id=auction.id),
    }


@app.route('/api/me')
def api_me():
    """Sign-in state for the static marketing pages.

    Those pages are prerendered files on Cloudflare and cannot know who is
    reading them, so the header advertised "Sign in to bid" to people who were
    already signed in. Returns the username only: enough to greet someone,
    nothing worth leaking. Never cached, or one visitor's name would be served
    to the next from the CDN.
    """
    if current_user.is_authenticated:
        body = {'authenticated': True, 'username': current_user.username,
                'is_admin': current_user.is_admin}
    else:
        body = {'authenticated': False}
    response = jsonify(body)
    response.headers['Cache-Control'] = 'no-store, private'
    return response


@app.route('/api/lots')
def api_lots():
    """All active lots, soonest to close first. Reserve price is deliberately
    omitted: it is private to the seller."""
    lots = Auction.query.filter(Auction.is_active == True)        .order_by(Auction.end_time.asc()).all()
    return jsonify([_lot_json(a) for a in lots])


# ─── Admin ────────────────────────────────────────────────────────────────────

def admin_required(f):
    from functools import wraps
    @wraps(f)
    def decorated(*args, **kwargs):
        if not current_user.is_authenticated or not current_user.is_admin:
            flash('Admin access required.', 'danger')
            return redirect(url_for('index'))
        return f(*args, **kwargs)
    return decorated


@app.route('/admin')
@login_required
@admin_required
def admin_dashboard():
    auctions = Auction.query.order_by(Auction.created_at.desc()).all()
    users = User.query.order_by(User.created_at.desc()).all()
    total_bids = Bid.query.count()
    now = datetime.utcnow()
    live_count = sum(1 for a in auctions if a.status == 'live')
    return render_template('admin/dashboard.html',
                           auctions=auctions, users=users,
                           total_bids=total_bids, live_count=live_count, now=now)


@app.route('/admin/auction/new', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_new_auction():
    if request.method == 'POST':
        try:
            start_time = datetime.strptime(request.form['start_time'], '%Y-%m-%dT%H:%M')
            end_time = datetime.strptime(request.form['end_time'], '%Y-%m-%dT%H:%M')
            starting_price = float(request.form['starting_price'])
            reserve_price = float(request.form.get('reserve_price', 0) or 0)
            bid_increment = float(request.form.get('bid_increment', 50) or 50)

            if end_time <= start_time:
                flash('End time must be after start time.', 'danger')
                return render_template('admin/auction_form.html', auction=None)

            auction = Auction(
                title=request.form['title'],
                description=request.form['description'],
                shed_type=request.form['shed_type'],
                dimensions=request.form.get('dimensions', ''),
                location=request.form.get('location', ''),
                condition=request.form.get('condition', 'Good'),
                starting_price=starting_price,
                reserve_price=reserve_price,
                bid_increment=bid_increment,
                current_price=starting_price,
                image_url=request.form.get('image_url', ''),
                extra_images=request.form.get('extra_images', ''),
                start_time=start_time,
                end_time=end_time
            )
            db.session.add(auction)
            db.session.commit()
            flash('Auction created successfully!', 'success')
            return redirect(url_for('admin_dashboard'))
        except Exception as e:
            flash(f'Error creating auction: {str(e)}', 'danger')

    return render_template('admin/auction_form.html', auction=None)


@app.route('/admin/auction/<int:auction_id>/edit', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_edit_auction(auction_id):
    auction = Auction.query.get_or_404(auction_id)
    if request.method == 'POST':
        try:
            auction.title = request.form['title']
            auction.description = request.form['description']
            auction.shed_type = request.form['shed_type']
            auction.dimensions = request.form.get('dimensions', '')
            auction.location = request.form.get('location', '')
            auction.condition = request.form.get('condition', 'Good')
            auction.starting_price = float(request.form['starting_price'])
            auction.reserve_price = float(request.form.get('reserve_price', 0) or 0)
            auction.bid_increment = float(request.form.get('bid_increment', 50) or 50)
            auction.image_url = request.form.get('image_url', '')
            auction.extra_images = request.form.get('extra_images', '')
            auction.start_time = datetime.strptime(request.form['start_time'], '%Y-%m-%dT%H:%M')
            auction.end_time = datetime.strptime(request.form['end_time'], '%Y-%m-%dT%H:%M')
            db.session.commit()
            flash('Auction updated!', 'success')
            return redirect(url_for('admin_dashboard'))
        except Exception as e:
            flash(f'Error: {str(e)}', 'danger')
    return render_template('admin/auction_form.html', auction=auction)


@app.route('/admin/auction/<int:auction_id>/delete', methods=['POST'])
@login_required
@admin_required
def admin_delete_auction(auction_id):
    auction = Auction.query.get_or_404(auction_id)
    Bid.query.filter_by(auction_id=auction_id).delete()
    db.session.delete(auction)
    db.session.commit()
    flash('Auction deleted.', 'info')
    return redirect(url_for('admin_dashboard'))


@app.route('/admin/analytics')
@login_required
@admin_required
def admin_analytics():
    days = int(request.args.get('days', 30))
    since_ts = int((datetime.utcnow() - timedelta(days=days)).timestamp())

    totals   = db.session.execute(text('SELECT COUNT(*) as hits, COUNT(DISTINCT path) as pages FROM pageview WHERE ts >= :s'), {'s': since_ts}).fetchone()
    # Day bucketing happens in Python, not SQL. The previous version used
    # date(ts,'unixepoch'), which is SQLite-only syntax and raised on Postgres,
    # so this whole page was broken in production.
    # ponytail: reads every row in the window. Fine at this traffic; push the
    # grouping back into SQL with a dialect branch if it ever gets slow.
    rows = db.session.execute(
        text('SELECT ts FROM pageview WHERE ts >= :s'), {'s': since_ts}).fetchall()
    counts = Counter(
        datetime.utcfromtimestamp(r[0]).strftime('%Y-%m-%d') for r in rows)
    Day = namedtuple('Day', 'day hits')
    by_day = [Day(d, n) for d, n in sorted(counts.items(), reverse=True)[:days]]
    top_pages= db.session.execute(text('SELECT path, COUNT(*) as hits FROM pageview WHERE ts >= :s GROUP BY path ORDER BY hits DESC LIMIT 15'), {'s': since_ts}).fetchall()
    top_refs = db.session.execute(text('SELECT ref, COUNT(*) as hits FROM pageview WHERE ts >= :s AND ref IS NOT NULL AND ref != \'\' GROUP BY ref ORDER BY hits DESC LIMIT 10'), {'s': since_ts}).fetchall()

    return render_template('admin/analytics.html',
        totals=totals, by_day=list(reversed(by_day)),
        top_pages=top_pages, top_refs=top_refs, days=days)


@app.route('/admin/auction/<int:auction_id>/toggle', methods=['POST'])
@login_required
@admin_required
def admin_toggle_auction(auction_id):
    auction = Auction.query.get_or_404(auction_id)
    auction.is_active = not auction.is_active
    db.session.commit()
    return jsonify({'is_active': auction.is_active})


# ─── Init DB ──────────────────────────────────────────────────────────────────

def _add_missing_columns():
    """Add columns that exist on the models but not yet in the database.

    db.create_all() creates missing tables and silently ignores missing
    columns on tables that already exist. On a fresh local SQLite file
    everything looks fine; on the live Postgres, which already has an auction
    table, the new column never appears and every query against it fails. This
    is the smallest thing that closes that gap without adding Alembic.

    Idempotent: it inspects first, so restarts and redeploys are no-ops.
    """
    from sqlalchemy import inspect
    inspector = inspect(db.engine)
    tables = set(inspector.get_table_names())
    # Table names are quoted because "user" is reserved in Postgres and an
    # unquoted ALTER TABLE user is a syntax error there, not a no-op.
    wanted = {
        'auction': (('extra_images', 'TEXT'),),
        'user': (('marketing_opt_in', 'BOOLEAN'),),
    }
    for table, columns in wanted.items():
        if table not in tables:
            continue
        existing = {col['name'] for col in inspector.get_columns(table)}
        for name, ddl in columns:
            if name in existing:
                continue
            db.session.execute(
                text('ALTER TABLE "%s" ADD COLUMN %s %s' % (table, name, ddl)))
            db.session.commit()
            print('[OK] added %s.%s' % (table, name))


def init_db():
    with app.app_context():
        db.create_all()
        _add_missing_columns()
        # ADMIN_PASSWORD (Render > Environment) is the source of truth for the
        # admin login. When set, it creates the admin if missing and resets the
        # password if it already exists, so a forgotten or leaked password is
        # fixed by editing one env var and redeploying. No default password:
        # this repo is public.
        # Leaving it set means every restart re-applies it, which is the point.
        password = os.environ.get('ADMIN_PASSWORD')
        if password:
            admin = User.query.filter_by(username='admin').first()
            if admin is None:
                admin = User(username='admin',
                             email=os.environ.get('ADMIN_EMAIL', BUSINESS['email']),
                             is_admin=True)
                db.session.add(admin)
                print('[OK] Admin user created from ADMIN_PASSWORD')
            else:
                print('[OK] Admin password reset from ADMIN_PASSWORD')
            admin.is_admin = True
            admin.set_password(password)
            db.session.commit()


# Always run init_db so gunicorn (Railway) also creates tables on startup
init_db()

if __name__ == '__main__':
    print('[OK] AuctionGera running at http://localhost:5000')
    app.run(debug=True, host='0.0.0.0', port=5000)
