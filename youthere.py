"""
YouThere?  -  desktop client

Talks to the YouThere? server running online, so parties are visible to
everyone wherever they are. Nothing is hosted on this machine.

Run:   python youthere.py
Build: pyinstaller --onefile --noconsole --name YouThere --icon icon.ico \
         --add-data "icon.ico;." --collect-all webview youthere.py

Needs: pip install websocket-client pywebview
"""

import json, multiprocessing, os, queue, secrets, sys, threading, time
import urllib.error, urllib.request
import tkinter as tk

try:
    import websocket   # websocket-client, feeds the overlay
    import webview     # pywebview, renders the UI in a native window
except ImportError:
    sys.exit("Run:  pip install websocket-client pywebview")

# ---------------------------------------------------------------- config

# Paste the address your host gave you after deploying, no https:// needed.
# Example: "youthere-abc123.onrender.com"
SERVER = "youthereapp.onrender.com"     # change here to move everyone to a new server

SETTINGS = os.path.join(os.path.expanduser("~"), ".youthere.json")


def load_server():
    try:
        with open(SETTINGS) as f:
            return json.load(f).get("server") or SERVER
    except Exception:
        return SERVER


def save_server(host):
    try:
        with open(SETTINGS, "w") as f:
            json.dump({"server": host}, f)
    except Exception:
        pass


# ---------------------------------------------------------------- overlay

WIDTH, MARGIN, HOLD_MS, MAX_BANNERS = 340, 18, 7800, 3
INK, PAPER, SHOUT, DIM, PANEL = "#0b0a10", "#f0ecfb", "#ff2e88", "#7d7599", "#1c1930"
CHROMA = "#010203"          # colour Windows renders as fully transparent

incoming: "queue.Queue[dict]" = queue.Queue()


class Link:
    """Background socket that feeds the overlay."""

    def __init__(self, host, token, secure=True):
        self.host, self.token, self.alive, self.ws = host, token, True, None
        self.scheme = "wss" if secure else "ws"
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        while self.alive:
            try:
                self.ws = websocket.create_connection(f"{self.scheme}://{self.host}/overlay", timeout=8)
                self.ws.send(json.dumps({"code": self.token}))
                while self.alive:
                    incoming.put(json.loads(self.ws.recv()))
            except Exception:
                if self.alive:
                    time.sleep(2.5)

    def stop(self):
        self.alive = False
        try:
            self.ws.close()
        except Exception:
            pass


class Overlay:
    def __init__(self, root):
        self.root, self.banners = root, []
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        try:
            root.attributes("-transparentcolor", CHROMA)
            root.configure(bg=CHROMA)
            self.bg = CHROMA
        except tk.TclError:                       # macOS / Linux fallback
            root.attributes("-alpha", 0.94)
            root.configure(bg=INK)
            self.bg = INK

        sw = root.winfo_screenwidth()
        root.geometry(f"{WIDTH}x{root.winfo_screenheight()}+{sw - WIDTH - MARGIN}+{MARGIN}")
        self.stack = tk.Frame(root, bg=self.bg)
        self.stack.pack(fill="both", expand=True)
        self.click_through()
        self.pump()

    def click_through(self):
        """Let clicks pass through to whatever is underneath."""
        if sys.platform != "win32":
            return
        try:
            import ctypes
            hwnd = ctypes.windll.user32.GetParent(self.root.winfo_id())
            GWL_EXSTYLE, WS_EX_LAYERED, WS_EX_TRANSPARENT = -20, 0x80000, 0x20
            style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            ctypes.windll.user32.SetWindowLongW(
                hwnd, GWL_EXSTYLE, style | WS_EX_LAYERED | WS_EX_TRANSPARENT)
        except Exception:
            pass

    def banner(self, sender, text, poke=False):
        bg = SHOUT if poke else PAPER
        fg = "#ffffff" if poke else INK
        accent = PAPER if poke else SHOUT

        wrap = tk.Frame(self.stack, bg=accent)
        wrap.pack(fill="x", pady=(0, 8))
        card = tk.Frame(wrap, bg=bg, padx=13, pady=9)
        card.pack(fill="x", padx=(5, 0))
        tk.Label(card, text=sender.upper(), bg=bg, fg=fg, anchor="w",
                 font=("Consolas", 8)).pack(fill="x")
        tk.Label(card, text=text, bg=bg, fg=fg, anchor="w", justify="left",
                 wraplength=WIDTH - 40, font=("Segoe UI", 13)).pack(fill="x")

        self.banners.append(wrap)
        while len(self.banners) > MAX_BANNERS:
            self.retire(self.banners[0])
        self.root.after(HOLD_MS, lambda: self.retire(wrap))

    def retire(self, wrap):
        if wrap in self.banners:
            self.banners.remove(wrap)
            wrap.destroy()

    def note(self, text):
        wrap = tk.Frame(self.stack, bg=self.bg)
        wrap.pack(fill="x", pady=(0, 6))
        tk.Label(wrap, text=text, bg=INK, fg=DIM, anchor="e", padx=8, pady=3,
                 font=("Consolas", 9)).pack(fill="x")
        self.root.after(3500, wrap.destroy)

    def pump(self):
        while not incoming.empty():
            m = incoming.get()
            t = m.get("type")
            if t == "banner":
                self.banner(m["from"], m["text"], m.get("poke"))
            elif t == "voice_prompt":
                self.banner(m["from"], "recorded something - accept it in the app")
            elif t == "joined":
                self.note("overlay on - " + m["party"]["name"])
        self.root.after(80, self.pump)


def overlay_process(host, token, secure):
    """Runs as its own process.

    Tkinter and the webview toolkit each insist on owning the main thread of
    whatever process they're in. That's fine on Windows but segfaults on Linux
    and macOS, so the overlay gets a process of its own rather than a thread.
    """
    link = Link(host, token, secure=secure)
    try:
        root = tk.Tk()
        Overlay(root)
        root.mainloop()
    except Exception:
        pass                      # no display, no overlay - the app still works
    finally:
        link.stop()


# ---------------------------------------------------------------- launcher


def resource(name):
    """Find a bundled file whether running from source or from a PyInstaller exe."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


def window_title():
    return "YouThere?"


def check_server(host, timeout=25):
    """Confirm a YouThere? server is actually answering before we show the app."""
    local = host.startswith("localhost") or host.startswith("127.")
    url = f"{'http' if local else 'https'}://{host}/"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            body = r.read(4000).decode("utf-8", "ignore")
        if "YouThere?" in body:
            return True, ""
        return False, "Something answered, but it isn't a YouThere? server."
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return False, "Reached the host, but no app is deployed there."
        return False, f"Server replied {e.code}."
    except urllib.error.URLError:
        return False, "Can't reach that address. Check the spelling, or the server is asleep."
    except Exception as e:
        return False, str(e)[:60]


def launcher():
    """Confirm which server to talk to, then get out of the way."""
    win = tk.Tk()
    win.title("YouThere?")
    try:
        win.iconbitmap(resource("icon.ico"))
    except Exception:
        pass
    win.configure(bg=INK, padx=30, pady=24)
    win.resizable(False, False)
    picked = {}

    tk.Label(win, text="YOUTHERE?", bg=INK, fg=PAPER, font=("Impact", 30)).pack()
    tk.Label(win, text="everyone connects to the same server", bg=INK, fg=DIM,
             font=("Consolas", 9)).pack(pady=(0, 14))

    entry = tk.Entry(win, bg=PANEL, fg=PAPER, insertbackground=SHOUT, relief="flat",
                     justify="center", font=("Consolas", 11), width=30)
    entry.insert(0, load_server())
    entry.pack(ipady=7)

    status = tk.Label(win, text="", bg=INK, fg=DIM, font=("Consolas", 9),
                      wraplength=270, justify="center")
    status.pack(pady=(10, 0))

    def go(_=None):
        host = entry.get().strip().replace("https://", "").replace("http://", "").rstrip("/")
        if not host:
            status.config(text="Paste the server address first.", fg=SHOUT)
            return

        btn.config(state="disabled", text="Checking...")
        status.config(text="free servers can take ~30s to wake up", fg=DIM)
        win.update()

        ok, why = check_server(host)
        if not ok:
            btn.config(state="normal", text="Connect")
            status.config(text=why, fg=SHOUT)
            return

        picked["host"] = host
        save_server(host)
        win.destroy()

    btn = tk.Button(win, text="Connect", command=go, relief="flat", cursor="hand2",
                    bg=PAPER, fg=INK, font=("Consolas", 11), padx=16, pady=8,
                    width=24)
    btn.pack(pady=(14, 0))
    entry.bind("<Return>", go)
    entry.focus_set()
    win.mainloop()
    return picked


def main():
    picked = launcher()
    if not picked:
        return

    host = picked["host"]
    token = secrets.token_hex(8)
    local = host.startswith("localhost") or host.startswith("127.")
    scheme = "http" if local else "https"

    overlay = multiprocessing.Process(
        target=overlay_process, args=(host, token, not local), daemon=True)
    try:
        overlay.start()
    except Exception:
        overlay = None            # overlay is a bonus, never a blocker

    webview.create_window(
        window_title(),
        f"{scheme}://{host}/?t={token}",
        width=1120, height=740, min_size=(760, 520),
        background_color="#0b0a10",
    )
    try:
        webview.start()
    except Exception as e:
        fatal("Couldn't open the app window.\n\n" + str(e)[:200] +
              "\n\nOn Linux this usually means WebKitGTK is missing:\n"
              "sudo apt install gir1.2-webkit2-4.0")
    finally:
        if overlay and overlay.is_alive():
            overlay.terminate()


def fatal(message):
    """Show a problem in a window rather than dying silently."""
    try:
        win = tk.Tk()
        win.title("YouThere?")
        win.configure(bg=INK, padx=26, pady=22)
        tk.Label(win, text="YOUTHERE?", bg=INK, fg=PAPER, font=("Impact", 22)).pack()
        tk.Label(win, text=message, bg=INK, fg=DIM, font=("Consolas", 9),
                 wraplength=380, justify="left").pack(pady=(10, 14))
        tk.Button(win, text="Close", command=win.destroy, relief="flat",
                  bg=PAPER, fg=INK, font=("Consolas", 10), padx=14, pady=6).pack()
        win.mainloop()
    except Exception:
        print(message)


if __name__ == "__main__":
    multiprocessing.freeze_support()   # required for PyInstaller one-file builds
    main()
