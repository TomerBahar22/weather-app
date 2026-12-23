"""Flask weather app: city search, from WeatherAPI, Redis cache, MongoDB search history,
PostgreSQL user accounts."""
import os
import json
import uuid
import hmac
import logging
from collections import deque
from datetime import datetime, timezone, timedelta
from flask import Flask , render_template , request , abort, make_response, session, redirect
from flask.logging import default_handler
import requests
import redis
from pymongo import MongoClient, DESCENDING
from pymongo.errors import PyMongoError
import psycopg
from werkzeug.security import generate_password_hash, check_password_hash
import geonamescache
from prometheus_client import Counter, Histogram
from prometheus_flask_exporter import PrometheusMetrics
from opentelemetry import trace
from opentelemetry.trace import SpanKind, StatusCode
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.flask import FlaskInstrumentor
from opentelemetry.instrumentation.pymongo import PymongoInstrumentor
from opentelemetry.instrumentation.redis import RedisInstrumentor
from opentelemetry.instrumentation.psycopg import PsycopgInstrumentor


def setup_tracing():
    """send traces over OTLP/HTTP when OTEL_EXPORTER_OTLP_ENDPOINT is set (Alloy -> Tempo).
    Must run before the Mongo/Redis/Postgres clients are created so they get instrumented.
    Service name and extra attributes come from OTEL_SERVICE_NAME / OTEL_RESOURCE_ATTRIBUTES."""
    if not os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return False  # local runs and tests: no tracing, the trace API stays a no-op
    provider = TracerProvider(resource=Resource.create())
    # batches spans in a background thread; the exporter appends /v1/traces to the endpoint
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    PymongoInstrumentor().instrument()   # span per MongoDB command
    RedisInstrumentor().instrument()     # span per Redis command (cache get/set)
    PsycopgInstrumentor().instrument()   # span per SQL query (statement only, no values)
    # WeatherAPI calls get a manual span in fetch_weather(): auto-instrumenting `requests`
    # would record the full URL, and the URL contains the API key (?key=...)
    return True


TRACING_ENABLED = setup_tracing()
TRACER = trace.get_tracer(__name__)


class TraceIdFilter(logging.Filter):  # pylint: disable=too-few-public-methods
    """add trace_id to every app log line, so Grafana can jump from a Loki log to its trace"""
    def filter(self, record):
        ctx = trace.get_current_span().get_span_context()
        record.trace_id = trace.format_trace_id(ctx.trace_id) if ctx.is_valid else "-"
        return True


LOG_FORMAT = "[%(asctime)s] %(levelname)s in %(module)s: %(message)s trace_id=%(trace_id)s"

app = Flask(__name__)
app.logger.setLevel(logging.INFO)
app.logger.addFilter(TraceIdFilter())
default_handler.setFormatter(logging.Formatter(LOG_FORMAT))
if TRACING_ENABLED:
    # span per incoming request; skip health checks and static files (noise)
    FlaskInstrumentor().instrument_app(app, excluded_urls="healthz,static")

# Prometheus metrics: /metrics endpoint, grouped by URL rule, excluding health and static
metrics = PrometheusMetrics(app, path=None, group_by="url_rule",
                            excluded_paths=["^/healthz$", "^/static/"])
METRICS_PORT = os.getenv("METRICS_PORT", "9200")
if METRICS_PORT:
    metrics.start_http_server(int(METRICS_PORT))

# outgoing calls to WeatherAPI
WEATHER_API_CALLS = Counter("weather_api_requests_total",
                            "Calls to WeatherAPI by result", ["result"])
WEATHER_API_LATENCY = Histogram("weather_api_request_duration_seconds",
                                "WeatherAPI call latency in seconds")
for _result in ("ok", "api_error", "bad_response", "request_failed"):
    WEATHER_API_CALLS.labels(_result)  # export every result at 0 from the start

# Redis cache for WeatherAPI responses (cache-aside). Empty REDIS_URL disables it
REDIS_URL = os.getenv("REDIS_URL", "")
CACHE_TTL = int(os.getenv("CACHE_TTL_SECONDS", "900"))  # 15 min
cache = (redis.Redis.from_url(REDIS_URL, decode_responses=True,
                              socket_timeout=0.5, socket_connect_timeout=0.5)
         if REDIS_URL else None)

WEATHER_CACHE = Counter("weather_cache_requests_total",
                        "Weather cache lookups by result", ["result"])
for _result in ("hit", "miss", "error"):
    WEATHER_CACHE.labels(_result)  # export every result at 0 from the start

# MongoDB search history, per browser (visitor cookie). Empty MONGO_URI disables it.
# The database name comes from the URI path (weather_stage / weather_prod).
MONGO_URI = os.getenv("MONGO_URI", "")
HISTORY_TTL = int(os.getenv("HISTORY_TTL_SECONDS", "3600"))  # 1 hour
history = (MongoClient(MONGO_URI, serverSelectionTimeoutMS=500, connectTimeoutMS=500,
                       socketTimeoutMS=1000).get_default_database()["searches"]
           if MONGO_URI else None)
HISTORY_INDEXES = {"ready": False}  # created on the first successful write

WEATHER_HISTORY = Counter("weather_history_requests_total",
                          "Search history reads/writes by result", ["op", "result"])
for _op in ("read", "write"):
    for _result in ("ok", "error"):
        WEATHER_HISTORY.labels(_op, _result)  # export every result at 0 from the start

# PostgreSQL user accounts (register / login). Empty DATABASE_URL or SECRET_KEY disables them.
# SECRET_KEY signs the login cookie: it must be the same on every pod and stay the same.
DATABASE_URL = os.getenv("DATABASE_URL", "")
app.secret_key = os.getenv("SECRET_KEY", "")
AUTH_ENABLED = bool(DATABASE_URL and app.secret_key)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.getenv("COOKIE_SECURE", "true") == "true",  # "false" for local http
    PERMANENT_SESSION_LIFETIME=timedelta(days=7),
)
USERS_TABLE = {"ready": False}  # created on first use

AUTH_REQUESTS = Counter("weather_auth_requests_total",
                        "Register/login attempts by result", ["action", "result"])
for _action in ("register", "login"):
    for _result in ("ok", "fail", "error"):
        AUTH_REQUESTS.labels(_action, _result)  # export every result at 0 from the start

# "stage" enables the on-demand log feature; any other value (default: prod) disables it
APP_ENV = os.getenv("APP_ENV", "prod")

# requests from the kubelet probes and the ALB health check - too noisy to log
HEALTH_CHECK_AGENTS = ("kube-probe", "ELB-HealthChecker")


@app.after_request
def log_request(response):
    """log each request, skipping health checks, static files and log endpoint"""
    agent = request.headers.get("User-Agent", "")
    skip = (agent.startswith(HEALTH_CHECK_AGENTS)
            or request.path.startswith("/static")
            or request.path in ("/debug/logs", "/healthz"))
    if not skip:
        app.logger.info("%s %s -> %s", request.method, request.path, response.status_code)
    return response


if APP_ENV == "stage":
    LOG_BUFFER = deque(maxlen=int(os.getenv("LOG_BUFFER_LINES", "500")))

    class BufferHandler(logging.Handler):
        """keep the last N log lines in memory"""
        def emit(self, record):
            LOG_BUFFER.append(self.format(record))

    buffer_handler = BufferHandler()
    buffer_handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s "
                          "trace_id=%(trace_id)s"))
    app.logger.addHandler(buffer_handler)

    @app.route('/debug/logs')
    def debug_logs():
        """stage only: return recent log lines (needs X-Logs-Token)"""
        token = os.getenv("LOGS_TOKEN", "")
        sent = request.headers.get("X-Logs-Token", "")
        if not token or not hmac.compare_digest(sent, token):
            abort(401)
        lines = request.args.get("lines", default=100, type=int)
        lines = max(0, min(lines, len(LOG_BUFFER)))
        return {
            "env": APP_ENV,
            "pod": os.getenv("HOSTNAME"),
            "lines": list(LOG_BUFFER)[-lines:] if lines else []
        }


@app.route('/healthz')
def healthz():
    """health probe, no external calls"""
    return {"status": "ok"}


@app.route('/', methods=['GET', 'POST'])
def home():
    """render the search page; on POST, look up weather by coords or city"""
    weather_data = None
    error = None
    lat = lon = ""
    visitor = request.cookies.get("visitor") or uuid.uuid4().hex
    # logged in -> history follows the account; otherwise it follows this browser
    history_owner = f"user-{session['user_id']}" if session.get("user_id") else visitor

    if request.method == 'POST':
        lat = request.form.get('lat', '').strip()
        lon = request.form.get('lon', '').strip()
        city = request.form.get('city', '').strip()

        if lat and lon:  # user picked a suggestion -> exact coordinates
            weather_location = f"{lat},{lon}"
        elif city:
            weather_location = city
        else:
            weather_location = None
            error = "Please enter a city or country."

        if weather_location:
            app.logger.info("weather lookup: %s", weather_location)
            weather_data = get_weather(weather_location)
            if weather_data is None:
                app.logger.warning("no weather found for: %s", weather_location)
                error = "Couldn't find weather for that location. Try again."
            elif lat and lon and city:  # picked from dropdown -> show the picked label
                weather_data["display_name"] = city
            else:  # free-typed -> show what the API resolved
                weather_data["display_name"] = f'{weather_data["city"]}, {weather_data["country"]}'

    if weather_data:
        save_search(history_owner, weather_data["display_name"], lat, lon)

    response = make_response(render_template('home.html', weather=weather_data, error=error,
                                             recent=recent_searches(history_owner),
                                             auth_enabled=AUTH_ENABLED, user=session.get("email")))
    if "visitor" not in request.cookies:  # first visit -> remember this browser for a year
        response.set_cookie("visitor", visitor, max_age=365 * 24 * 3600,
                            httponly=True, samesite="Lax")
    return response

@app.route('/register', methods=['GET', 'POST'])
def register():
    """create an account (email + password), then log in"""
    if not AUTH_ENABLED:
        abort(404)
    error = None
    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower()
        password = request.form.get('password', '')
        if "@" not in email or len(password) < 8:
            error = "Enter a valid email and a password of at least 8 characters."
        else:
            try:
                user_id = create_user(email, password)
            except psycopg.Error as e:
                AUTH_REQUESTS.labels("register", "error").inc()
                app.logger.warning("register failed: %s", type(e).__name__)
                error = "Registration is unavailable right now. Try again later."
            else:
                if user_id is None:
                    AUTH_REQUESTS.labels("register", "fail").inc()
                    error = "That email is already registered."
                else:
                    AUTH_REQUESTS.labels("register", "ok").inc()
                    return log_in(user_id, email)
    return render_template('auth.html', mode="register", error=error)


@app.route('/login', methods=['GET', 'POST'])
def login():
    """check email + password and start a session"""
    if not AUTH_ENABLED:
        abort(404)
    error = None
    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower()
        password = request.form.get('password', '')
        try:
            row = find_user(email)
        except psycopg.Error as e:
            AUTH_REQUESTS.labels("login", "error").inc()
            app.logger.warning("login failed: %s", type(e).__name__)
            error = "Login is unavailable right now. Try again later."
        else:
            if row and check_password_hash(row[1], password):
                AUTH_REQUESTS.labels("login", "ok").inc()
                return log_in(row[0], email)
            AUTH_REQUESTS.labels("login", "fail").inc()
            error = "Wrong email or password."  # same message either way: don't reveal which
    return render_template('auth.html', mode="login", error=error)


@app.route('/logout', methods=['POST'])
def logout():
    """end the session"""
    session.clear()
    return redirect('/')


@app.route('/api/suggest')
def suggest():
    """return up to 10 cities matching the prefix, biggest first"""
    q = request.args.get('q', '').strip().lower()
    if len(q) < 2:
        return {"results": []}
    results = []
    for c in CITIES:
        if c["name_lower"].startswith(q):
            results.append({
                "label": f'{c["name"]}, {c["country"]}' if c["country"] else c["name"],
                "lat": c["lat"],
                "lon": c["lon"]
            })
            if len(results) == 10:
                break
    return {"results": results}

@app.errorhandler(404)
def handle_not_found(_e):
    """render the custom 404 page"""
    return render_template("not_found.html"), 404

def ensure_history_indexes():
    """create the TTL index (auto-delete old searches) and the per-visitor index, once"""
    if HISTORY_INDEXES["ready"]:
        return
    history.create_index("ts", expireAfterSeconds=HISTORY_TTL)
    history.create_index([("visitor", 1), ("ts", DESCENDING)])
    HISTORY_INDEXES["ready"] = True


def save_search(visitor, name, lat, lon):
    """save a successful search for this browser; errors are logged, never raised"""
    if history is None:
        return
    try:
        ensure_history_indexes()
        history.insert_one({"visitor": visitor, "name": name, "lat": lat, "lon": lon,
                            "ts": datetime.now(timezone.utc)})
        WEATHER_HISTORY.labels("write", "ok").inc()
    except PyMongoError as e:
        WEATHER_HISTORY.labels("write", "error").inc()
        app.logger.warning("history write failed: %s", type(e).__name__)


def recent_searches(visitor, limit=5):
    """last searches of this browser, newest first, one per place; [] on any error"""
    if history is None:
        return []
    try:
        docs = list(history.find({"visitor": visitor}, {"_id": 0, "name": 1, "lat": 1, "lon": 1})
                    .sort("ts", DESCENDING).limit(20))
        WEATHER_HISTORY.labels("read", "ok").inc()
    except PyMongoError as e:
        WEATHER_HISTORY.labels("read", "error").inc()
        app.logger.warning("history read failed: %s", type(e).__name__)
        return []
    recent, seen = [], set()
    for doc in docs:
        if doc["name"] not in seen:
            seen.add(doc["name"])
            recent.append(doc)
    return recent[:limit]


def db():
    """open a Postgres connection; short timeout so an outage fails fast"""
    return psycopg.connect(DATABASE_URL, connect_timeout=2)


def ensure_users_table(conn):
    """create the users table once (on first use, so the app starts even if Postgres is down)"""
    if USERS_TABLE["ready"]:
        return
    conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id            BIGSERIAL PRIMARY KEY,
            email         TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
        )""")
    conn.commit()
    USERS_TABLE["ready"] = True


def create_user(email, password):
    """insert a user with a hashed password; returns the new id, or None if the email exists"""
    try:
        with db() as conn:
            ensure_users_table(conn)
            row = conn.execute(
                "INSERT INTO users (email, password_hash) VALUES (%s, %s) RETURNING id",
                (email, generate_password_hash(password))).fetchone()
    except psycopg.errors.UniqueViolation:
        return None
    return row[0]


def find_user(email):
    """return (id, password_hash) for this email, or None"""
    with db() as conn:
        ensure_users_table(conn)
        return conn.execute("SELECT id, password_hash FROM users WHERE email = %s",
                            (email,)).fetchone()


def log_in(user_id, email):
    """store the user in the signed session cookie and go back to the home page"""
    session.clear()
    session.permanent = True  # keep the login for PERMANENT_SESSION_LIFETIME (7 days)
    session["user_id"] = user_id
    session["email"] = email
    return redirect('/')


def cache_key(location):
    """normalized cache key: lowercase name or coords rounded to 2 decimals"""
    if "," in location:
        try:
            lat, lon = (float(x) for x in location.split(",", 1))
            return f"weather:v1:{lat:.2f},{lon:.2f}"
        except ValueError:
            pass  # a name like "Paris, France", not coordinates
    return f"weather:v1:{location.strip().lower()}"


def cache_get(key):
    """return the cached forecast, or None on miss or error"""
    if cache is None:
        return None
    try:
        raw = cache.get(key)
    except redis.RedisError as e:
        WEATHER_CACHE.labels("error").inc()
        app.logger.warning("cache read failed: %s", type(e).__name__)
        return None
    WEATHER_CACHE.labels("hit" if raw else "miss").inc()
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return None  # corrupted entry -> treat as a miss


def cache_set(key, value):
    """cache a forecast with a TTL; errors are logged, never raised"""
    if cache is None:
        return
    try:
        cache.set(key, json.dumps(value), ex=CACHE_TTL)
    except redis.RedisError as e:
        WEATHER_CACHE.labels("error").inc()
        app.logger.warning("cache write failed: %s", type(e).__name__)


def get_weather(weather_location):
    """Redis first, WeatherAPI on a miss; cache only successes"""
    key = cache_key(weather_location)
    cached = cache_get(key)
    # visible on the request span in Tempo: hit = no WeatherAPI call underneath
    trace.get_current_span().set_attribute("weather.cache_hit", cached is not None)
    if cached is not None:
        return cached
    data = fetch_weather(weather_location)
    if data is not None:
        cache_set(key, data)
    return data


def fetch_weather(weather_location):
    """call WeatherAPI for a 7-day forecast and return the filtered dict, or None"""
    api_key = os.getenv("API_WEATHER")

    # manual client span: safe attributes only (never the URL, it holds the API key)
    with TRACER.start_as_current_span("WeatherAPI forecast", kind=SpanKind.CLIENT) as span:
        span.set_attribute("server.address", "api.weatherapi.com")
        span.set_attribute("weather.location", weather_location)
        try: # URL for API
            with WEATHER_API_LATENCY.time():
                response = requests.get(
                    "https://api.weatherapi.com/v1/forecast.json",
                    params={
                        "key": api_key,
                        "q": weather_location,
                        "days": 7
                    },
                    timeout=10
                )
        except requests.exceptions.RequestException as e:
            span.set_status(StatusCode.ERROR, type(e).__name__)
            WEATHER_API_CALLS.labels("request_failed").inc()
            app.logger.error("weather API request failed: %s", type(e).__name__)
            return None
        span.set_attribute("http.response.status_code", response.status_code)
        if not response.ok:
            span.set_status(StatusCode.ERROR, f"HTTP {response.status_code}")

    try:
        data = response.json() # API response saved in json
    except ValueError:
        WEATHER_API_CALLS.labels("bad_response").inc()
        app.logger.error("weather API returned non-JSON (HTTP %s)", response.status_code)
        return None

    if not response.ok or "error" in data:
        WEATHER_API_CALLS.labels("api_error").inc()
        app.logger.warning("weather API error (HTTP %s): %s", response.status_code,
                           data.get("error", {}).get("message", "unknown"))
        return None

    WEATHER_API_CALLS.labels("ok").inc()

    #The dict after filtering the json to what i need
    filtered = {
        "city": data["location"]["name"],
        "country": data["location"]["country"],
        "days": get_days_table(data)
    }

    return filtered

def get_day_month(data):
    """format YYYY-MM-DD as 'Weekday MM-DD'"""
    date = datetime.strptime(data, "%Y-%m-%d")
    return date.strftime("%A %m-%d")

def get_days_table(data):
    """build {date: temperatures + humidity} for each forecast day"""
    days = {}
    for day in data["forecast"]["forecastday"]:
        date = get_day_month(day["date"])
        hours = day.get("hour", [])
        days[date] = {
            "average_temperature": day["day"]["avgtemp_c"],
            "average_humidity": day["day"]["avghumidity"],
            "day_temperature": hours[12]["temp_c"] if len(hours) > 12 else day["day"]["avgtemp_c"],
            "night_temperature": hours[0]["temp_c"] if hours else day["day"]["avgtemp_c"]
        }
    return days

def load_cities():
    """load world cities and countries, sorted by population"""
    gc = geonamescache.GeonamesCache()
    countries = gc.get_countries()
    cities_raw = gc.get_cities().values()

    # index capitals: countrycode -> (lat, lon), to give countries coordinates
    capitals = {}
    for c in cities_raw:
        if c["name"] == countries.get(c["countrycode"], {}).get("capital"):
            capitals[c["countrycode"]] = (c["latitude"], c["longitude"])

    entries = []
    for c in cities_raw:
        entries.append({
            "name": c["name"],
            "name_lower": c["name"].lower(),
            "country": countries.get(c["countrycode"], {}).get("name", c["countrycode"]),
            "lat": c["latitude"],
            "lon": c["longitude"],
            "population": c["population"]
        })

    for code, country in countries.items():
        if code in capitals:
            lat, lon = capitals[code]
            entries.append({
                "name": country["name"],
                "name_lower": country["name"].lower(),
                "country": "",                    # it IS the country
                "lat": lat,
                "lon": lon,
                "population": country["population"]
            })

    entries.sort(key=lambda c: c["population"], reverse=True)
    return entries

CITIES = load_cities()

if __name__ == '__main__':
    app.run()
