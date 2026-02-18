import time
import os
from dataclasses import dataclass, field
from typing import List, Dict, Optional
from flask import Flask, render_template, request, abort
from flask_socketio import SocketIO, emit
import socket
import webbrowser
import qrcode





def get_lan_ip() -> str:
    """
    Ermittelt die lokale LAN/WLAN-IP des Laptops (ohne Internet-Request).
    Fällt auf 127.0.0.1 zurück, falls nicht bestimmbar.
    """
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        # Trick: wir "connecten" nur lokal zur IP-Routenentscheidung, es wird nichts gesendet
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


# ======================
# Konfiguration (MVP)
# ======================
REF_TOKEN = "ref123"     # Link fürs Handy: /ref/ref123
TK_PIN    = "0000"       # Link fürs Laptop: /tk?pin=0000
DEFAULT_PERIOD_SECONDS = 20 * 60  # 20:00
USE_HTTPS = os.getenv("USE_HTTPS", "0").strip().lower() in {"1", "true", "yes", "on"}
SSL_CERT_FILE = os.getenv("SSL_CERT_FILE", "").strip()
SSL_KEY_FILE = os.getenv("SSL_KEY_FILE", "").strip()

# Broadcast-Frequenz (klein genug für 2 Clients)
BROADCAST_INTERVAL_SEC = 0.25

# ======================
# App Setup
# ======================
app = Flask(__name__)
app.config["SECRET_KEY"] = "dev-secret"
socketio = SocketIO(app, cors_allowed_origins="*")  # für LAN ok

# ======================
# Game State (Single Source of Truth)
# ======================
@dataclass
class StopEntry:
    id: int
    remaining_ms_at_stop: int
    reason: str = ""      # wird nach STOP vom Ref gesetzt
    by: str = "REF"       # source label, e.g. REF_TAP / REF_WHISTLE
    server_ts: float = field(default_factory=time.time)

@dataclass
class GameState:
    duration_ms: int = DEFAULT_PERIOD_SECONDS * 1000
    remaining_ms_base: int = DEFAULT_PERIOD_SECONDS * 1000  # Stand beim letzten State-Update
    running: bool = False
    start_monotonic: Optional[float] = None
    stops: List[StopEntry] = field(default_factory=list)
    next_stop_id: int = 1

    def _now_remaining_ms(self) -> int:
        """Berechnet aktuellen remaining_ms exakt via monotonic time (keine Drift)."""
        if not self.running or self.start_monotonic is None:
            return max(0, int(self.remaining_ms_base))
        elapsed_ms = int((time.monotonic() - self.start_monotonic) * 1000)
        return max(0, int(self.remaining_ms_base - elapsed_ms))

    def snapshot(self) -> Dict:
        rem = self._now_remaining_ms()
        return {
            "running": self.running,
            "remaining_ms": rem,
            "duration_ms": self.duration_ms,
            "stops": [
                {
                    "id": s.id,
                    "remaining_ms_at_stop": s.remaining_ms_at_stop,
                    "reason": s.reason,
                    "by": s.by,
                    "server_ts": s.server_ts,
                }
                for s in self.stops
            ],
        }

    def start_or_resume(self) -> None:
        if self.running:
            return
        # Wenn bereits 0, nicht mehr starten
        if self._now_remaining_ms() <= 0:
            self.running = False
            self.start_monotonic = None
            self.remaining_ms_base = 0
            return
        self.remaining_ms_base = self._now_remaining_ms()
        self.running = True
        self.start_monotonic = time.monotonic()

    def stop(self, by: str = "REF") -> Optional[int]:
        if not self.running:
            return None
        by = (by or "REF").strip() or "REF"
        rem = self._now_remaining_ms()
        self.running = False
        self.start_monotonic = None
        self.remaining_ms_base = rem

        stop_id = self.next_stop_id
        self.next_stop_id += 1
        self.stops.append(StopEntry(id=stop_id, remaining_ms_at_stop=rem, reason="", by=by))
        return stop_id

    def reset(self) -> None:
        self.running = False
        self.start_monotonic = None
        self.remaining_ms_base = self.duration_ms
        self.stops.clear()
        self.next_stop_id = 1

    def set_duration_seconds(self, seconds: int) -> None:
        seconds = max(1, int(seconds))
        self.duration_ms = seconds * 1000
        # Setzt auch remaining auf volle Zeit
        self.reset()

    def set_reason_for_stop(self, stop_id: int, reason: str) -> bool:
        reason = (reason or "").strip()
        for s in reversed(self.stops):
            if s.id == stop_id:
                s.reason = reason
                return True
        return False

state = GameState()

# ======================
# Background Broadcaster
# ======================
_broadcast_started = False

def broadcaster():
    while True:
        # Auto-finish: wenn running und Zeit abgelaufen -> stoppen
        if state.running and state._now_remaining_ms() <= 0:
            state.running = False
            state.start_monotonic = None
            state.remaining_ms_base = 0
        socketio.emit("state_update", state.snapshot())
        socketio.sleep(BROADCAST_INTERVAL_SEC)

@socketio.on("connect")
def on_connect():
    global _broadcast_started
    if not _broadcast_started:
        _broadcast_started = True
        socketio.start_background_task(broadcaster)
    emit("state_update", state.snapshot())

# ======================
# HTTP Routes (UI)
# ======================
@app.get("/tk")
def tk_page():
    pin = request.args.get("pin", "")
    if pin != TK_PIN:
        abort(403)
    return render_template("tk.html")

@app.get("/ref/<token>")
def ref_page(token: str):
    if token != REF_TOKEN:
        abort(404)
    return render_template("ref.html")

@app.get("/")
def index():
    ip = get_lan_ip()

    # Port robust aus request.host ziehen (Fallback 5000)
    host = request.host  # z.B. "192.168.0.10:5000" oder "localhost:5000"
    if ":" in host:
        port = host.rsplit(":", 1)[1]
    else:
        port = "5000"

    scheme = "https" if USE_HTTPS else "http"
    base_lan = f"{scheme}://{ip}:{port}"

    return {
        "ok": True,
        "use_https": USE_HTTPS,
        "timekeeper_url": f"/tk?pin={TK_PIN}",
        "ref_url": f"/ref/{REF_TOKEN}",
        # ✅ neu: absolute LAN-Links für Handy
        "timekeeper_url_lan": f"{base_lan}/tk?pin={TK_PIN}",
        "ref_url_lan": f"{base_lan}/ref/{REF_TOKEN}",
    }


# ======================
# Socket Events
# ======================
@socketio.on("tk_start")
def tk_start():
    # Timekeeper only (einfach: PIN als Query im Socket? MVP: wir lassen UI nur über /tk rein)
    state.start_or_resume()
    emit("state_update", state.snapshot(), broadcast=True)

@socketio.on("tk_reset")
def tk_reset():
    state.reset()
    emit("state_update", state.snapshot(), broadcast=True)

@socketio.on("tk_set_duration")
def tk_set_duration(data):
    seconds = int(data.get("seconds", DEFAULT_PERIOD_SECONDS))
    state.set_duration_seconds(seconds)
    emit("state_update", state.snapshot(), broadcast=True)

@socketio.on("ref_stop")
def ref_stop(data=None):
    source = ""
    if isinstance(data, dict):
        source = str(data.get("source", "")).strip().lower()
    by = "REF_WHISTLE" if source == "whistle" else "REF_TAP"
    stop_id = state.stop(by=by)
    emit("state_update", state.snapshot(), broadcast=True)
    # an den Ref zurück: welche Stop-ID ist offen für Grund?
    emit("ref_stop_ack", {"stop_id": stop_id})

@socketio.on("ref_set_reason")
def ref_set_reason(data):
    stop_id = int(data.get("stop_id", 0))
    reason = str(data.get("reason", "")).strip()
    if reason not in ("Abseits", "Foul", "Tor"):
        reason = "Sonstiges"
    ok = state.set_reason_for_stop(stop_id, reason)
    if ok:
        emit("state_update", state.snapshot(), broadcast=True)

if __name__ == "__main__":
    ip = get_lan_ip()
    port = 5000
    scheme = "https" if USE_HTTPS else "http"
    ssl_context = None
    if USE_HTTPS:
        ssl_context = (SSL_CERT_FILE, SSL_KEY_FILE) if (SSL_CERT_FILE and SSL_KEY_FILE) else "adhoc"

    tk_url_lan = f"{scheme}://{ip}:{port}/tk?pin={TK_PIN}"
    ref_url_lan = f"{scheme}://{ip}:{port}/ref/{REF_TOKEN}"
    tk_url_local = f"{scheme}://127.0.0.1:{port}/tk?pin={TK_PIN}"

        # ========= QR Code im Terminal (für Handy) =========
    print("📱 Referee-Link als QR-Code (einfach scannen):\n")

    try:
        qr = qrcode.QRCode(border=1)
        qr.add_data(ref_url_lan)
        qr.make(fit=True)
        qr.print_ascii(invert=True)  # invert=True ist in Terminals meist besser lesbar
        print("\n" + ref_url_lan + "\n")
    except Exception as e:
        print("⚠️ QR-Code konnte nicht angezeigt werden:", e)
        print("Referee-Link:", ref_url_lan, "\n")

    print("\n✅ Server läuft / Links:")
    print(f"   Timekeeper (Laptop, lokal): {tk_url_local}")
    print(f"   Timekeeper (Laptop, LAN):   {tk_url_lan}")
    print(f"   Referee (Handy, LAN):       {ref_url_lan}\n")
    if not USE_HTTPS:
        print("   Hinweis: Mic/Whistle Auto-Stop funktioniert in Browsern meist nur mit HTTPS oder localhost.\n")
    print("👉 Tipp: In vielen Terminals kannst du die Links direkt anklicken.\n")

    # Optional: öffnet automatisch die Laptop-UI im Browser (nur einmal)
    try:
        webbrowser.open(tk_url_local)
    except Exception:
        pass

    # Wichtig: reloader aus, sonst wird (bei debug) ggf. doppelt gestartet/ geöffnet
    run_kwargs = {"host": "0.0.0.0", "port": port, "debug": True, "use_reloader": False}
    if ssl_context is not None:
        run_kwargs["ssl_context"] = ssl_context
    socketio.run(app, **run_kwargs)

