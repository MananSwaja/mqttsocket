import asyncio
import json
import struct
import os
import sys
import threading
import time
import random
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, scrolledtext
import logging
logging.basicConfig(level=logging.DEBUG)

# ── Try importing bleak ───────────────────────────────────────────────────
try:
    from bleak import BleakScanner, BleakClient
    BLEAK_AVAILABLE = True
except ImportError:
    BLEAK_AVAILABLE = False

# ── BLE Mesh Proxy GATT UUIDs ─────────────────────────────────────────────
MESH_PROXY_SERVICE_UUID  = "00001828-0000-1000-8000-00805f9b34fb"
MESH_PROXY_DATA_IN_UUID  = "00002add-0000-1000-8000-00805f9b34fb"   # Write (host→node)
MESH_PROXY_DATA_OUT_UUID = "00002ade-0000-1000-8000-00805f9b34fb"   # Notify (node→host)

# ── Mesh Access Opcodes ───────────────────────────────────────────────────
OP_ONOFF_SET     = 0x8202
OP_ONOFF_SET_UN  = 0x8203
OP_LEVEL_SET     = 0x8206
OP_LEVEL_SET_UN  = 0x8207

# ── UI Theme ──────────────────────────────────────────────────────────────
BG       = "#0a0c10"
SURFACE  = "#111419"
SURFACE2 = "#161b22"
BORDER   = "#21262d"
ACCENT   = "#58a6ff"
ACCENT2  = "#3fb950"
ACCENT3  = "#f78166"
ACCENT4  = "#d2a8ff"
ACCENT5  = "#ffa657"
TEXT     = "#e6edf3"
MUTED    = "#7d8590"


# ═════════════════════════════════════════════════════════════════════════
# MESH PDU BUILDER
# ═════════════════════════════════════════════════════════════════════════
class MeshPDUBuilder:
    """
    Builds Bluetooth Mesh Proxy PDUs carrying Generic OnOff / Level messages.

    This builds raw Network PDUs wrapped in Mesh Proxy protocol. Actual
    encryption/auth is handled by the proxy node which already has the keys.
    """

    def __init__(self, app_key_hex: str, net_key_hex: str,
                 src_addr: int = 0x0001, ttl: int = 5):
        self.app_key  = bytes.fromhex(app_key_hex)
        self.net_key  = bytes.fromhex(net_key_hex)
        self.src      = src_addr
        self.ttl      = ttl
        self._tid     = random.randint(0, 255)
        self._seq     = random.randint(0, 0xFFFFFF)

    # ── TID / SEQ ─────────────────────────────────────────────────────────
    def _next_tid(self) -> int:
        self._tid = (self._tid + 1) & 0xFF
        return self._tid

    def _next_seq(self) -> int:
        self._seq = (self._seq + 1) & 0xFFFFFF
        return self._seq

    # ── Public API ────────────────────────────────────────────────────────
    def onoff_set(self, dst: int, on: bool, ack: bool = False) -> bytes:
        """Generic OnOff Set (or Unacknowledged)."""
        opcode  = OP_ONOFF_SET if ack else OP_ONOFF_SET_UN
        payload = struct.pack(">HBB", opcode, 1 if on else 0, self._next_tid())
        return self._proxy_wrap(dst, payload)

    def level_set(self, dst: int, value_0_65535: int, ack: bool = False) -> bytes:
        """
        Generic Level Set.
        Maps value 0-65535 linearly to signed int16 range -32768..32767.
        """
        opcode       = OP_LEVEL_SET if ack else OP_LEVEL_SET_UN
        level_signed = int(value_0_65535 / 65535 * 65535) - 32768
        level_signed = max(-32768, min(32767, level_signed))
        payload      = struct.pack(">HhB", opcode, level_signed, self._next_tid())
        return self._proxy_wrap(dst, payload)

    # ── Internal PDU construction ─────────────────────────────────────────
    def _proxy_wrap(self, dst: int, access_payload: bytes) -> bytes:
        """
        Build a Mesh Proxy PDU (MshPRTv1.1 §6.3).

        PDU structure:
          Byte 0: SAR[7:6] | Message-Type[5:0]
                  SAR=0b00 → complete message
                  Message-Type=0x00 → Network PDU
          Bytes 1+: Network PDU
            Byte 0: IVI[7] | NID[6:0]
            Byte 1: CTL[7] | TTL[6:0]
            Bytes 2-4: SEQ  (24 bit, big-endian)
            Bytes 5-6: SRC  (16 bit)
            Bytes 7-8: DST  (16 bit)
            Bytes 9+: Transport PDU (access payload)
        """
        ivi_nid = 0x68   # IVI=0, NID=0x68 (placeholder; real NID from NetKey derivation)
        ctl_ttl = (0 << 7) | (self.ttl & 0x7F)
        seq     = self._next_seq()

        net_pdu = struct.pack(">BBIBHH",
                              ivi_nid,
                              ctl_ttl,
                              seq,
                              self.src,
                              dst) + access_payload

        # Proxy header: SAR=0b00 (complete), Type=0x00 (Network PDU)
        return bytes([0x00]) + net_pdu


# ═════════════════════════════════════════════════════════════════════════
# BLE WORKER  – background thread + asyncio loop
# ═════════════════════════════════════════════════════════════════════════
class BLEWorker:
    def __init__(self, log_fn):
        self.log       = log_fn
        self.loop      = asyncio.new_event_loop()
        self.client    = None
        self.connected = False
        self._connect_lock = asyncio.Lock()
        t = threading.Thread(target=self._run, daemon=True)
        t.start()

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def submit(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    # ── Scan ──────────────────────────────────────────────────────────────
    async def _scan(self, secs, cb):
        try:
            devs = await BleakScanner.discover(timeout=8.0)
            cb(devs)
        except Exception as e:
            self.log(f"Scan error: {e}", "error")
            cb([])

    def scan(self, secs, cb):
        self.submit(self._scan(secs, cb))

    # ── Connect ───────────────────────────────────────────────────────────
    async def _connect(self, addr, on_ok, on_fail, on_notify):
        """
        Robust connect that plays nicely with BlueZ (Linux) and Windows.

        On Linux/BlueZ, Bleak needs the device to still be present in the
        BlueZ device list when we call connect, so we re-resolve it by
        address just before connecting. This helps avoid the common error:
        "Device with address XX:XX:XX... was not found. It may have been
        removed from BlueZ when scanning stopped."
        """
        async with self._connect_lock:
            # Clean up any prior connection first
            if self.client:
                try:
                    await self.client.disconnect()
                except Exception:
                    pass
                self.client = None
                self.connected = False

            last_err = None

            for attempt in range(1, 4):
                try:
                    self.log(f"Connecting → {addr}  (attempt {attempt}/3)", "info")

                    # On Linux/BlueZ, re-find the device by address so BlueZ
                    # definitely has it when we connect.
                    target = addr
                    if sys.platform.startswith("linux"):
                        try:
                            self.log(f"Re-resolving {addr} via BlueZ…", "info")
                            dev = await BleakScanner.find_device_by_address(
                                addr, timeout=10.0
                            )
                        except Exception as se:
                            dev = None
                            self.log(f"BlueZ lookup error for {addr}: {se}", "warn")

                        if dev is None:
                            raise RuntimeError(
                                f"Device {addr} not found by BlueZ. "
                                "Make sure it is powered, advertising, and close to the adapter, "
                                "then press Scan and Connect again quickly."
                            )
                        target = dev

                        

                    self.client = BleakClient(
                        target,
                        disconnected_callback=lambda _c: on_fail(),
                        address_type="public",
                    )

                    # Some Bleak backends support timeout kwarg, some don't.
                    try:
                        await self.client.connect(timeout=30.0)
                    except TypeError:
                        await self.client.connect()

                    # Verify Mesh Proxy characteristics exist
                    try:
                        svcs = await self.client.get_services()
                        has_in = svcs.get_characteristic(MESH_PROXY_DATA_IN_UUID) is not None
                        has_out = svcs.get_characteristic(MESH_PROXY_DATA_OUT_UUID) is not None
                    except Exception as se:
                        await self.client.disconnect()
                        raise RuntimeError(f"Service discovery failed: {se}")

                    if not (has_in and has_out):
                        await self.client.disconnect()
                        raise RuntimeError(
                            "Connected to device, but Mesh Proxy GATT characteristics "
                            "were not found. Select the BLE Mesh Proxy node (not an end node)."
                        )

                    self.connected = True
                    self.log(f"Connected ✓  {addr}", "success")

                    # Subscribe to Mesh Proxy OUT (optional – for receiving mesh traffic)
                    try:
                        await self.client.start_notify(MESH_PROXY_DATA_OUT_UUID, on_notify)
                        self.log("Subscribed to Mesh Proxy notifications", "success")
                    except Exception as e:
                        self.log(f"Notify sub skipped: {e}", "warn")

                    on_ok()
                    return

                except Exception as e:
                    last_err = e
                    self.log(f"Connect attempt {attempt} failed: {e}", "error")
                    self.connected = False
                    try:
                        if self.client:
                            await self.client.disconnect()
                    except Exception:
                        pass
                    self.client = None

                    if attempt < 3:
                        await asyncio.sleep(0.8)

            # If we reach here, all attempts failed
            if last_err is not None and (
                "Device with address" in str(last_err)
                and "BlueZ" in str(last_err)
            ):
                self.log(
                    "Hint: This usually means the BLE device stopped advertising "
                    "or is no longer known to BlueZ. Ensure the Mesh Proxy device "
                    "is powered and advertising, then re-scan and try again.",
                    "warn",
                )

            self.connected = False
            on_fail()

    def connect(self, addr, on_ok, on_fail, on_notify):
        self.submit(self._connect(addr, on_ok, on_fail, on_notify))

    # ── Disconnect ────────────────────────────────────────────────────────
    async def _disconnect(self):
        if self.client and self.connected:
            try:
                await self.client.disconnect()
            except Exception:
                pass
            self.connected = False
            self.log("Disconnected", "info")

    def disconnect(self):
        self.submit(self._disconnect())

    # ── Send ──────────────────────────────────────────────────────────────
    async def _send(self, data: bytes, label: str):
        if not (self.client and self.connected):
            self.log("Not connected – cannot send PDU", "error")
            return
        try:
            await self.client.write_gatt_char(
                MESH_PROXY_DATA_IN_UUID, data, response=False)
            self.log(f"Sent {len(data)}B  {label}", "send")
        except Exception as e:
            self.log(f"Send error: {e}", "error")

    def send(self, data: bytes, label: str = ""):
        self.submit(self._send(data, label))


# ═════════════════════════════════════════════════════════════════════════
# MAIN APPLICATION
# ═════════════════════════════════════════════════════════════════════════
class App(tk.Tk):

    # ── Init ──────────────────────────────────────────────────────────────
    def __init__(self, preload_json: str | None = None):
        super().__init__()
        self.title("nRF Mesh BLE Controller")
        self.geometry("1150x800")
        self.minsize(900, 660)
        self.configure(bg=BG)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        # State
        self.mesh_data      = None
        self.devices        = []
        self.dev_values     = {}
        self.pdu            = None
        self.ble            = BLEWorker(self._log) if BLEAK_AVAILABLE else None
        self.scanned        = []
        self.scanned_by_addr = {}
        self.selected_dev   = None

        self._build_ui()

        if not BLEAK_AVAILABLE:
            self._log("⚠  'bleak' not installed – install with: pip install bleak", "warn")
        else:
            self._log("BLE stack ready", "success")

        # Auto-load JSON passed as argument
        if preload_json and os.path.isfile(preload_json):
            self._do_load_json(preload_json)

        self._log("Ready. Load JSON config, then scan & connect BLE.", "info")

    # ─────────────────────────────────────────────────────────────────────
    # UI LAYOUT
    # ─────────────────────────────────────────────────────────────────────
    def _build_ui(self):
        self._init_styles()

        # ── Title bar ─────────────────────────────────────────────────────
        bar = tk.Frame(self, bg=SURFACE, height=54)
        bar.pack(fill=tk.X)
        bar.pack_propagate(False)

        tk.Label(bar, text="  ⬡  nRF MESH BLE CONTROLLER",
                 bg=SURFACE, fg=ACCENT, font=("Courier", 14, "bold")).pack(side=tk.LEFT, padx=8, pady=12)

        self._mk_btn(bar, "✕  Close Program", self._on_close,
                     bg="#3d1010", fg=ACCENT3, abg="#501515").pack(
                     side=tk.RIGHT, padx=16, pady=10, ipady=4, ipadx=8)

        # ── Paned window ──────────────────────────────────────────────────
        pw = tk.PanedWindow(self, orient=tk.HORIZONTAL,
                            bg=BORDER, sashwidth=4, sashpad=0)
        pw.pack(fill=tk.BOTH, expand=True)

        pw.add(self._panel_left(pw),  minsize=360, width=400)
        pw.add(self._panel_right(pw), minsize=500)

    def _init_styles(self):
        s = ttk.Style(self)
        s.theme_use("clam")

        s.configure("Treeview",
                    background=SURFACE, foreground=TEXT,
                    fieldbackground=SURFACE, rowheight=26,
                    font=("DM Sans", 10), borderwidth=0)
        s.configure("Treeview.Heading",
                    background=SURFACE2, foreground=MUTED,
                    font=("Courier", 9, "bold"), relief="flat")
        s.map("Treeview",
              background=[("selected", "#1a2d45")],
              foreground=[("selected", ACCENT)])

        s.configure("TCombobox",
                    background=SURFACE2, foreground=TEXT,
                    fieldbackground=SURFACE2, selectbackground=SURFACE2,
                    font=("DM Sans", 10))
        s.configure("Vertical.TScrollbar",
                    background=SURFACE2, troughcolor=BG,
                    borderwidth=0, arrowcolor=MUTED)

    # ─────────────────────────────────────────────────────────────────────
    # LEFT PANEL  (config + BLE + device list)
    # ─────────────────────────────────────────────────────────────────────
    def _panel_left(self, parent):
        f = tk.Frame(parent, bg=SURFACE)

        # ── 1. JSON Config ────────────────────────────────────────────────
        self._section_hdr(f, "1  NETWORK CONFIG")

        row = tk.Frame(f, bg=SURFACE)
        row.pack(fill=tk.X, padx=14, pady=(0, 6))
        self._mk_btn(row, "📂 Load JSON", self._load_json,
                     bg="#122232", fg=ACCENT).pack(side=tk.LEFT, ipady=4)
        self.lbl_file = tk.Label(row, text="No file loaded",
                                  bg=SURFACE, fg=MUTED, font=("DM Sans", 10))
        self.lbl_file.pack(side=tk.LEFT, padx=10)

        # Stats strip
        stats = tk.Frame(f, bg=SURFACE2)
        stats.pack(fill=tk.X, padx=14, pady=(0, 10))
        for col, (var, lbl) in enumerate([
            ("_sv_nodes",  "Nodes"),
            ("_sv_groups", "Groups"),
            ("_sv_keys",   "App Keys"),
        ]):
            sv = tk.StringVar(value="—")
            setattr(self, var, sv)
            c = tk.Frame(stats, bg=SURFACE2)
            c.grid(row=0, column=col, padx=14, pady=8, sticky="w")
            tk.Label(c, textvariable=sv, bg=SURFACE2, fg=ACCENT,
                     font=("Courier", 16, "bold")).pack()
            tk.Label(c, text=lbl, bg=SURFACE2, fg=MUTED,
                     font=("DM Sans", 9)).pack()

        self._sep(f)

        # ── 2. BLE Connection ─────────────────────────────────────────────
        self._section_hdr(f, "2  BLE CONNECTION")

        row2 = tk.Frame(f, bg=SURFACE)
        row2.pack(fill=tk.X, padx=14, pady=(0, 6))
        self._mk_btn(row2, "🔍 Scan (5s)", self._scan_ble,
                     bg="#122232", fg=ACCENT).pack(side=tk.LEFT, ipady=4)
        self.lbl_conn = tk.Label(row2, text="⬤  Disconnected",
                                  bg=SURFACE, fg=ACCENT3, font=("Courier", 10))
        self.lbl_conn.pack(side=tk.LEFT, padx=12)

        ble_sel = tk.Frame(f, bg=SURFACE)
        ble_sel.pack(fill=tk.X, padx=14, pady=(0, 6))
        tk.Label(ble_sel, text="Device:", bg=SURFACE, fg=MUTED,
                  font=("DM Sans", 10)).pack(anchor=tk.W)
        self.ble_combo = ttk.Combobox(ble_sel, state="readonly",
                                       font=("DM Sans", 10))
        self.ble_combo.pack(fill=tk.X, pady=3)

        conn_row = tk.Frame(f, bg=SURFACE)
        conn_row.pack(fill=tk.X, padx=14, pady=(0, 10))
        self.btn_conn = self._mk_btn(conn_row, "⚡ Connect",
                                      self._connect_ble, bg="#122d1a", fg=ACCENT2)
        self.btn_conn.pack(side=tk.LEFT, ipady=5, ipadx=6)
        self.btn_disc = self._mk_btn(conn_row, "⊗ Disconnect",
                                      self._disconnect_ble, bg="#3d1010", fg=ACCENT3)
        self.btn_disc.pack(side=tk.LEFT, padx=8, ipady=5, ipadx=6)
        self.btn_disc.config(state=tk.DISABLED)

        self._sep(f)

        # ── 3. Device Selection ───────────────────────────────────────────
        self._section_hdr(f, "3  SELECT DEVICE")

        # Search + filter
        sf = tk.Frame(f, bg=SURFACE)
        sf.pack(fill=tk.X, padx=14, pady=(0, 4))
        self._sv_search = tk.StringVar()
        self._sv_search.trace_add("write", lambda *_: self._refresh_tree())
        tk.Entry(sf, textvariable=self._sv_search,
                 bg=SURFACE2, fg=TEXT, insertbackground=TEXT,
                 relief=tk.FLAT, font=("DM Sans", 10),
                 width=20).pack(side=tk.LEFT, ipady=4)
        tk.Label(sf, text="  Filter:", bg=SURFACE, fg=MUTED,
                  font=("DM Sans", 10)).pack(side=tk.LEFT)
        self._sv_filter = tk.StringVar(value="All")
        fc = ttk.Combobox(sf, textvariable=self._sv_filter, state="readonly",
                           font=("DM Sans", 10), width=14,
                           values=["All", "Lights", "Fans/Exhaust", "AC/Climate",
                                   "Sensors", "Relays", "Strip Lights",
                                   "Control Nodes", "Other"])
        fc.pack(side=tk.LEFT, padx=6)
        fc.bind("<<ComboboxSelected>>", lambda _: self._refresh_tree())

        # Tree
        tf = tk.Frame(f, bg=SURFACE)
        tf.pack(fill=tk.BOTH, expand=True, padx=14, pady=(4, 14))

        self.tree = ttk.Treeview(tf,
                                  columns=("addr", "type", "pub"),
                                  show="tree headings",
                                  selectmode="browse")
        self.tree.heading("#0",   text="Device Name")
        self.tree.heading("addr", text="Address")
        self.tree.heading("type", text="Type")
        self.tree.heading("pub",  text="Pub →")
        self.tree.column("#0",   width=190, stretch=True)
        self.tree.column("addr", width=80,  anchor=tk.CENTER)
        self.tree.column("type", width=80,  anchor=tk.CENTER)
        self.tree.column("pub",  width=80,  anchor=tk.CENTER)

        vsb = ttk.Scrollbar(tf, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)

        self.tree.bind("<<TreeviewSelect>>", self._on_select)

        return f

    # ─────────────────────────────────────────────────────────────────────
    # RIGHT PANEL  (control + log)
    # ─────────────────────────────────────────────────────────────────────
    def _panel_right(self, parent):
        f = tk.Frame(parent, bg=BG)

        # ── 4. Send Command ───────────────────────────────────────────────
        ctrl = tk.Frame(f, bg=SURFACE)
        ctrl.pack(fill=tk.X, padx=16, pady=(16, 0))

        self._section_hdr(ctrl, "4  SEND COMMAND")

        # Selected device info box
        info = tk.Frame(ctrl, bg=SURFACE2)
        info.pack(fill=tk.X, padx=14, pady=(0, 10))

        tk.Label(info, text="Selected Device", bg=SURFACE2, fg=MUTED,
                  font=("DM Sans", 9)).pack(anchor=tk.W, padx=10, pady=(8, 0))
        self.lbl_dev_name = tk.Label(info, text="— None selected —",
                                      bg=SURFACE2, fg=TEXT,
                                      font=("Courier", 12, "bold"),
                                      wraplength=500, justify=tk.LEFT)
        self.lbl_dev_name.pack(anchor=tk.W, padx=10, pady=(2, 0))

        meta = tk.Frame(info, bg=SURFACE2)
        meta.pack(fill=tk.X, padx=10, pady=(4, 8))
        for attr, (lbl, color) in [
            ("lbl_dev_addr", ("Addr:", ACCENT)),
            ("lbl_dev_pub",  ("Pub →:", ACCENT4)),
            ("lbl_dev_type", ("Type:", ACCENT5)),
        ]:
            tk.Label(meta, text=lbl, bg=SURFACE2, fg=MUTED,
                      font=("DM Sans", 10)).pack(side=tk.LEFT)
            lab = tk.Label(meta, text="—", bg=SURFACE2, fg=color,
                            font=("Courier", 11, "bold"))
            setattr(self, attr, lab)
            lab.pack(side=tk.LEFT, padx=(2, 16))

        # ── Value area ────────────────────────────────────────────────────
        vbox = tk.Frame(ctrl, bg=SURFACE)
        vbox.pack(fill=tk.X, padx=14, pady=(0, 10))

        top_val = tk.Frame(vbox, bg=SURFACE)
        top_val.pack(fill=tk.X)
        tk.Label(top_val, text="Value  (0 = OFF   65535 = Full ON)",
                  bg=SURFACE, fg=MUTED, font=("DM Sans", 10)).pack(side=tk.LEFT)
        self.lbl_pct = tk.Label(top_val, text="0%", bg=SURFACE,
                                  fg=MUTED, font=("Courier", 14, "bold"))
        self.lbl_pct.pack(side=tk.RIGHT, padx=8)
        self.lbl_val = tk.Label(top_val, text="0", bg=SURFACE,
                                  fg=ACCENT, font=("Courier", 18, "bold"))
        self.lbl_val.pack(side=tk.RIGHT, padx=4)

        self.slider_var = tk.IntVar(value=0)
        self.slider = tk.Scale(vbox, from_=0, to=65535,
                               orient=tk.HORIZONTAL,
                               variable=self.slider_var,
                               bg=SURFACE, fg=TEXT,
                               troughcolor=SURFACE2,
                               highlightthickness=0, bd=0,
                               activebackground=ACCENT,
                               sliderrelief=tk.FLAT,
                               showvalue=False,
                               length=480,
                               command=self._on_slider_move)
        self.slider.pack(fill=tk.X, pady=(4, 0))

        # Numeric entry
        ne_row = tk.Frame(vbox, bg=SURFACE)
        ne_row.pack(fill=tk.X, pady=(8, 0))
        tk.Label(ne_row, text="Enter value:", bg=SURFACE, fg=MUTED,
                  font=("DM Sans", 10)).pack(side=tk.LEFT)
        self.num_entry = tk.Entry(ne_row, width=9, bg=SURFACE2, fg=TEXT,
                                   insertbackground=TEXT, relief=tk.FLAT,
                                   font=("Courier", 13), justify=tk.CENTER)
        self.num_entry.insert(0, "0")
        self.num_entry.pack(side=tk.LEFT, padx=8, ipady=5)
        self.num_entry.bind("<Return>",   self._on_num_commit)
        self.num_entry.bind("<FocusOut>", self._on_num_commit)

        tk.Label(ne_row, text="Quick presets:", bg=SURFACE, fg=MUTED,
                  font=("DM Sans", 10)).pack(side=tk.LEFT, padx=(20, 4))
        for label, v in [("OFF", 0), ("25%", 16383), ("50%", 32767),
                          ("75%", 49151), ("MAX", 65535)]:
            self._mk_btn(ne_row, label,
                          lambda val=v: self._set_slider(val),
                          bg=SURFACE2, fg=MUTED, abg=SURFACE).pack(side=tk.LEFT, padx=2, ipady=3)

        # ── Action buttons ────────────────────────────────────────────────
        ab = tk.Frame(ctrl, bg=SURFACE)
        ab.pack(fill=tk.X, padx=14, pady=(6, 14))

        self._mk_btn(ab, "⊗  Send OFF  (0)",
                     lambda: self._send_cmd(0),
                     bg="#3d1010", fg=ACCENT3, abg="#501515",
                     width=18).pack(side=tk.LEFT, ipady=8, ipadx=4)

        self._mk_btn(ab, "⊙  Send ON  (65535)",
                     lambda: self._send_cmd(65535),
                     bg="#122d1a", fg=ACCENT2, abg="#1a3d24",
                     width=18).pack(side=tk.LEFT, padx=8, ipady=8, ipadx=4)

        self._mk_btn(ab, "  ⚡ SEND VALUE  ",
                     self._send_current,
                     bg=ACCENT, fg=BG, abg="#79b8ff",
                     width=16).pack(side=tk.LEFT, ipady=8, ipadx=4)

        self._sep(f)

        # ── 5. Broadcast ──────────────────────────────────────────────────
        brow = tk.Frame(f, bg=SURFACE)
        brow.pack(fill=tk.X, padx=16, pady=(0, 4))
        self._section_hdr(brow, "5  BROADCAST TO ALL")

        br2 = tk.Frame(brow, bg=SURFACE)
        br2.pack(fill=tk.X, padx=14, pady=(0, 10))
        self._mk_btn(br2, "⊘  All OFF",
                     lambda: self._broadcast(0),
                     bg="#3d1010", fg=ACCENT3).pack(side=tk.LEFT, ipady=5, ipadx=8)
        self._mk_btn(br2, "⊙  All ON",
                     lambda: self._broadcast(65535),
                     bg="#122d1a", fg=ACCENT2).pack(side=tk.LEFT, padx=8, ipady=5, ipadx=8)
        tk.Label(br2, text="Sends to every loaded node",
                  bg=SURFACE, fg=MUTED, font=("DM Sans", 10)).pack(side=tk.LEFT, padx=10)

        self._sep(f)

        # ── Log ───────────────────────────────────────────────────────────
        lf = tk.Frame(f, bg=BG)
        lf.pack(fill=tk.BOTH, expand=True, padx=16, pady=(0, 16))

        lh = tk.Frame(lf, bg=SURFACE)
        lh.pack(fill=tk.X)
        tk.Label(lh, text="  🗒  COMMAND LOG",
                  bg=SURFACE, fg=MUTED, font=("Courier", 9)).pack(side=tk.LEFT, pady=6)
        self._mk_btn(lh, "Clear", self._clear_log,
                     bg=SURFACE, fg=MUTED, abg=SURFACE2).pack(side=tk.RIGHT, padx=8, pady=4)

        self.logbox = scrolledtext.ScrolledText(
            lf, bg=BG, fg=TEXT, font=("Courier", 10),
            relief=tk.FLAT, state=tk.DISABLED,
            wrap=tk.WORD, padx=10, pady=6)
        self.logbox.pack(fill=tk.BOTH, expand=True)
        self.logbox.tag_config("info",    foreground=TEXT)
        self.logbox.tag_config("success", foreground=ACCENT2)
        self.logbox.tag_config("error",   foreground=ACCENT3)
        self.logbox.tag_config("warn",    foreground=ACCENT5)
        self.logbox.tag_config("send",    foreground=ACCENT)
        self.logbox.tag_config("ts",      foreground=MUTED)

        return f

    # ─────────────────────────────────────────────────────────────────────
    # WIDGET HELPERS
    # ─────────────────────────────────────────────────────────────────────
    def _mk_btn(self, parent, text, cmd,
                bg=SURFACE2, fg=TEXT, abg=None, width=None):
        if abg is None: abg = SURFACE
        kw = dict(text=text, command=cmd, bg=bg, fg=fg,
                  activebackground=abg, activeforeground=fg,
                  relief=tk.FLAT, bd=0, padx=10, pady=4,
                  font=("Courier", 10), cursor="hand2")
        if width: kw["width"] = width
        return tk.Button(parent, **kw)

    def _section_hdr(self, parent, title):
        h = tk.Frame(parent, bg=SURFACE)
        h.pack(fill=tk.X)
        tk.Label(h, text=title, bg=SURFACE, fg=ACCENT,
                  font=("Courier", 10, "bold")).pack(side=tk.LEFT, padx=14, pady=8)
        tk.Frame(h, bg=BORDER, height=1).pack(side=tk.LEFT, fill=tk.X,
                                               expand=True, padx=(0, 12))

    def _sep(self, parent):
        tk.Frame(parent, bg=BORDER, height=1).pack(fill=tk.X, pady=6)

    # ─────────────────────────────────────────────────────────────────────
    # LOGGING
    # ─────────────────────────────────────────────────────────────────────
    def _log(self, msg: str, tag: str = "info"):
        ts = time.strftime("%H:%M:%S")
        self.logbox.config(state=tk.NORMAL)
        self.logbox.insert(tk.END, f"[{ts}] ", "ts")
        self.logbox.insert(tk.END, msg + "\n", tag)
        self.logbox.see(tk.END)
        self.logbox.config(state=tk.DISABLED)

    def _clear_log(self):
        self.logbox.config(state=tk.NORMAL)
        self.logbox.delete("1.0", tk.END)
        self.logbox.config(state=tk.DISABLED)

    # ─────────────────────────────────────────────────────────────────────
    # JSON LOAD
    # ─────────────────────────────────────────────────────────────────────
    def _load_json(self):
        path = filedialog.askopenfilename(
            title="Open nRF Mesh Network Config",
            filetypes=[("JSON", "*.json"), ("All", "*.*")])
        if path:
            self._do_load_json(path)

    def _do_load_json(self, path: str):
        try:
            with open(path) as f:
                data = json.load(f)
            self._parse_mesh(data)
            self.lbl_file.config(text=os.path.basename(path), fg=ACCENT2)
            self._log(f"Loaded: {os.path.basename(path)}", "success")
        except Exception as e:
            messagebox.showerror("Load Error", str(e))
            self._log(f"Error: {e}", "error")

    def _parse_mesh(self, data):
        self.mesh_data = data

        # PDU builder from config keys
        ak = (data.get("appKeys") or [{}])[0].get("key", "00" * 16)
        nk = (data.get("netKeys") or [{}])[0].get("key", "00" * 16)
        self.pdu = MeshPDUBuilder(app_key_hex=ak, net_key_hex=nk)
        self._log(f"App Key …{ak[-8:].upper()}  Net Key …{nk[-8:].upper()}", "info")

        prov_uuids = {p["UUID"] for p in data.get("provisioners", [])}
        self.devices = []

        for node in data.get("nodes", []):
            if node.get("excluded") or node["UUID"] in prov_uuids:
                continue

            addr  = node.get("unicastAddress", "")
            name  = node.get("name", "").strip()
            dtype = self._classify(name)
            pub   = None
            subs  = []

            for el in node.get("elements", []):
                for m in el.get("models", []):
                    if not pub and m.get("publish", {}).get("address"):
                        pub = m["publish"]["address"]
                    for s in m.get("subscribe", []):
                        if s not in subs:
                            subs.append(s)

            self.devices.append({"name": name, "addr": addr,
                                  "type": dtype, "pub": pub, "subs": subs,
                                  "ttl": node.get("defaultTTL", 5)})
            self.dev_values[addr] = 0

        self._sv_nodes.set(str(len(self.devices)))
        self._sv_groups.set(str(len(data.get("groups", []))))
        self._sv_keys.set(str(len(data.get("appKeys", []))))

        self._refresh_tree()
        self._log(f"Parsed {len(self.devices)} nodes, "
                  f"{len(data.get('groups',[]))} groups", "success")

    def _classify(self, name: str) -> str:
        n = name.lower()
        if any(x in n for x in ["occupancy", "temperature", "knob", "wardrobe", "flow", " sensor"]):
            return "sensor"
        if "control node" in n or "control " in n:
            return "control"
        if any(x in n for x in ["strip", "rgbw", "dimmer", "lc node", "feeder"]):
            return "strip"
        if any(x in n for x in ["fan", "exhaust"]):
            return "fan"
        if any(x in n for x in [" ac ", "ac node", "geyser", "gyser",
                                   "oven", "coffee", "motor", "chandelier"]):
            return "ac"
        if any(x in n for x in ["relay", "switch", "subnode"]):
            return "relay"
        if any(x in n for x in ["light", "bulb", "hanging", "plant"]):
            return "light"
        return "other"

    # ─────────────────────────────────────────────────────────────────────
    # TREE
    # ─────────────────────────────────────────────────────────────────────
    def _refresh_tree(self):
        q   = self._sv_search.get().lower()
        ft  = self._sv_filter.get()
        tmap = {"Lights": "light", "Fans/Exhaust": "fan",
                 "AC/Climate": "ac", "Sensors": "sensor",
                 "Relays": "relay", "Strip Lights": "strip",
                 "Control Nodes": "control", "Other": "other"}
        want_type = tmap.get(ft)

        self.tree.delete(*self.tree.get_children())

        for d in self.devices:
            if want_type and d["type"] != want_type:
                continue
            if q and q not in d["name"].lower() and q not in d["addr"].lower():
                continue
            pub = ("0x" + d["pub"].upper()) if d["pub"] else "—"
            self.tree.insert("", tk.END, iid=d["addr"],
                              text=d["name"],
                              values=("0x" + d["addr"].upper(), d["type"], pub))

    # ─────────────────────────────────────────────────────────────────────
    # SELECTION
    # ─────────────────────────────────────────────────────────────────────
    def _on_select(self, _evt=None):
        sel = self.tree.selection()
        if not sel:
            return
        addr = sel[0]
        dev  = next((d for d in self.devices if d["addr"] == addr), None)
        if not dev:
            return
        self.selected_dev = dev
        self.lbl_dev_name.config(text=dev["name"])
        self.lbl_dev_addr.config(text="0x" + dev["addr"].upper())
        self.lbl_dev_pub.config(text=("0x" + dev["pub"].upper()) if dev["pub"] else "—")
        self.lbl_dev_type.config(text=dev["type"])
        self._set_slider(self.dev_values.get(addr, 0))

    # ─────────────────────────────────────────────────────────────────────
    # VALUE CONTROL
    # ─────────────────────────────────────────────────────────────────────
    def _on_slider_move(self, raw):
        v = int(float(raw))
        pct = round(v / 65535 * 100)
        self.lbl_val.config(text=str(v),
                             fg=ACCENT2 if pct == 100 else (MUTED if pct == 0 else ACCENT))
        self.lbl_pct.config(text=f"{pct}%",
                             fg=ACCENT2 if pct == 100 else (MUTED if pct == 0 else TEXT))
        self.num_entry.delete(0, tk.END)
        self.num_entry.insert(0, str(v))

    def _on_num_commit(self, _evt=None):
        try:
            v = int(self.num_entry.get())
        except ValueError:
            v = 0
        self._set_slider(max(0, min(65535, v)))

    def _set_slider(self, v: int):
        v = max(0, min(65535, v))
        self.slider_var.set(v)
        self._on_slider_move(v)

    # ─────────────────────────────────────────────────────────────────────
    # SEND
    # ─────────────────────────────────────────────────────────────────────
    def _send_cmd(self, value: int):
        if not self.selected_dev:
            messagebox.showwarning("No selection",
                                   "Select a device from the list first.")
            return
        if not self.pdu:
            messagebox.showwarning("No config", "Load a JSON config first.")
            return

        dev      = self.selected_dev
        dst      = int(dev["addr"], 16)
        name     = dev["name"]
        self._set_slider(value)
        self.dev_values[dev["addr"]] = value

        # Choose PDU type
        if value == 0 or value == 65535:
            data   = self.pdu.onoff_set(dst, on=(value > 0))
            action = "ON" if value > 0 else "OFF"
        else:
            data   = self.pdu.level_set(dst, value)
            action = f"LEVEL {value}"

        label = f"[0x{dev['addr'].upper()}] '{name}' → {action}"
        self._log(f"SEND → {label}", "send")
        self._log(f"PDU hex: {data.hex().upper()}", "info")

        if self.ble and self.ble.connected:
            self.ble.send(data, label)
        else:
            self._log("⚠  Not connected – PDU built but not transmitted", "warn")

    def _send_current(self):
        self._send_cmd(self.slider_var.get())

    def _broadcast(self, value: int):
        if not self.devices:
            messagebox.showwarning("No devices", "Load a JSON config first.")
            return
        if not self.pdu:
            messagebox.showwarning("No config", "Load a JSON config first.")
            return
        if not messagebox.askyesno("Broadcast",
                f"Send value={value} to ALL {len(self.devices)} nodes?"):
            return

        action = "ON" if value == 65535 else ("OFF" if value == 0 else str(value))
        self._log(f"BROADCAST → {len(self.devices)} nodes  =  {action}", "send")

        for dev in self.devices:
            dst  = int(dev["addr"], 16)
            data = (self.pdu.onoff_set(dst, on=(value > 0))
                    if value in (0, 65535)
                    else self.pdu.level_set(dst, value))
            self.dev_values[dev["addr"]] = value
            if self.ble and self.ble.connected:
                self.ble.send(data, dev["name"][:30])

        self._log(f"Broadcast queued for {len(self.devices)} nodes", "success")

    # ─────────────────────────────────────────────────────────────────────
    # BLE OPERATIONS
    # ─────────────────────────────────────────────────────────────────────
    def _scan_ble(self):
        if not self.ble:
            self._log("bleak not available – install with: pip install bleak", "error")
            return
        self._log("BLE scan started (5s)…", "info")
        self.ble_combo.set("Scanning…")
        self.ble.scan(5.0, self._on_scan_done)

    def _on_scan_done(self, devs):
        # Sort by RSSI (may emit FutureWarning in newer Bleak, but works)
        self.scanned = sorted(
            devs,
            key=lambda d: getattr(d, "rssi", None) if getattr(d, "rssi", None) is not None else -999,
            reverse=True,
        )
        self.scanned_by_addr = {d.address: d for d in self.scanned}
        entries = [
            f"{d.name or 'Unknown'}  [{d.address}]  RSSI:{getattr(d, 'rssi', None)}"
            for d in self.scanned
        ]
        self.after(0, lambda: self._update_combo(entries))
        self._log(f"Found {len(entries)} BLE device(s)", "success" if entries else "warn")

    def _update_combo(self, entries):
        self.ble_combo["values"] = entries or ["No devices found"]
        if entries:
            self.ble_combo.current(0)
        else:
            self.ble_combo.set("No devices found")

    def _connect_ble(self):
        if not self.ble:
            self._log("bleak not installed", "error")
            return
        sel = self.ble_combo.get()
        if not sel or "Scanning" in sel or "No devices" in sel:
            messagebox.showwarning("No BLE device",
                                   "Scan first and select a BLE device.")
            return
        try:
            addr = sel.split("[")[1].split("]")[0].strip()
        except IndexError:
            messagebox.showerror("Parse error", "Could not extract BLE address.")
            return

        self._conn_addr = addr
        self.btn_conn.config(state=tk.DISABLED)
        self._log(f"Connecting to BLE device {addr} (Mesh Proxy expected)…", "info")
        self.ble.connect(
            addr,
            on_ok=self._on_ble_ok,
            on_fail=self._on_ble_fail,
            on_notify=self._on_ble_notify,
        )

    def _disconnect_ble(self):
        if self.ble:
            self.ble.disconnect()

    def _on_ble_ok(self):
        self.after(0, lambda: (
            self.lbl_conn.config(text=f"⬤  Connected  {self._conn_addr}", fg=ACCENT2),
            self.btn_conn.config(state=tk.DISABLED),
            self.btn_disc.config(state=tk.NORMAL),
        ))

    def _on_ble_fail(self):
        self.after(0, lambda: (
            self.lbl_conn.config(text="⬤  Disconnected", fg=ACCENT3),
            self.btn_conn.config(state=tk.NORMAL),
            self.btn_disc.config(state=tk.DISABLED),
        ))

    def _on_ble_notify(self, _char, data: bytes):
        self._log(f"← Notify {data.hex().upper()}", "success")

    # ─────────────────────────────────────────────────────────────────────
    # CLOSE
    # ─────────────────────────────────────────────────────────────────────
    def _on_close(self):
        if not messagebox.askyesno("Exit", "Close nRF Mesh BLE Controller?"):
            return
        self._log("Shutting down…", "warn")
        if self.ble:
            if self.ble.connected:
                self.ble.disconnect()
                time.sleep(0.4)
            self.ble.loop.call_soon_threadsafe(self.ble.loop.stop)
        self.destroy()
        sys.exit(0)


# ═════════════════════════════════════════════════════════════════════════
if __name__ == "__main__":
    json_arg = sys.argv[1] if len(sys.argv) > 1 else None
    app = App(preload_json=json_arg)
    app.mainloop()
