#!/usr/bin/env python3
"""
Entropia Tracker v0.1
Liest das chat.log von Entropia Universe live aus (nur lesen, kein Speicherzugriff,
keine Automatisierung) und zeigt Kosten, Ertrag und Return % als Overlay.

Modi: Hunting, Mining, Crafting
Start: python entropia_tracker.py   (nur Python-Standardbibliothek noetig)
"""
import ctypes
import json
import math
import os
import queue
import re
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections import Counter, defaultdict, deque
from datetime import datetime
from pathlib import Path

FROZEN = bool(getattr(sys, "frozen", False))      # als .exe (PyInstaller) gestartet
APP_DIR = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "tracker_config.json"
DB_PATH = APP_DIR / "tracker_sessions.db"
UNMATCHED_PATH = APP_DIR / "unbekannte_zeilen.log"
LOADOUT_PATH = APP_DIR / "loadouts.json"
ITEM_CACHE_PATH = APP_DIR / "item_cache.json"
RUNNING_PATH = APP_DIR / "laufende_session.json"
RESTART_FLAG = APP_DIR / "neustart.flag"
NEXUS_DIR = APP_DIR / "nexus_cache"
API_TEST_PATH = APP_DIR / "api_selftest.json"
SHOT_DIR = APP_DIR / "screenshots"

MODES = ["Hunting", "Mining", "Fishing", "Crafting"]
FISH_RE = re.compile(r"(?i)fish|carp|pike|bass\b|\bcod\b|\beel\b|trout|salmon|tuna|sucker|longmouth")

# Muster sind in tracker_config.json editierbar. Leere Muster = deaktiviert.
DEFAULT_PATTERNS = {
    "loot": r"You received (?P<item>.+?) x \((?P<qty>[\d.]+)\) Value: (?P<value>[\d.]+) PED",
    "damage_dealt": r"You inflicted (?P<amount>[\d.]+) points of damage",
    "critical": r"Critical hit",
    "miss": r"You missed|The target (?:Evaded|Dodged|Jammed) your attack",
    "damage_taken": r"You took (?P<amount>[\d.]+) points of damage",
    "skill": r"You have gained (?P<amount>[\d.]+) (?:experience in your )?(?P<skill>.+?)(?: skill)?\.?$",
    "global": r"(?P<player>.+?) (?:killed a creature|found a deposit|constructed an item) "
              r"\((?P<target>.+?)\) (?:with a value of|worth) (?P<value>[\d.]+) PED",
    # Mining/Crafting: mit echten Zeilen aus deinem Log kalibrieren (siehe unbekannte_zeilen.log)
    "mining_drop": "",
    "mining_claim": r"You have claimed a resource",
    "craft_attempt": "",
    "enemy_miss": r"The attack missed you|You (?:Evaded|Dodged) the attack|Damage deflected",
    "killed_by": r"You were killed by (?:the )?(?P<mob>.+)$",
    "revived": r"You have been revived",
    "out_of_range": r"Target out of range",
    "buff": r"Received Effect Over Time: (?P<effect>.+)$",
    "attribute": r"Your (?P<attr>[A-Za-z]+) has improved by (?P<amount>[\d.]+)",
    "new_rank": r"You have gained a new rank in (?P<skill>.+?)!",
    "heal": r"You healed yourself (?P<amount>[\d.]+) points",
    "enhancer_break": r"Your enhancer (?P<enh>.+?) on your (?P<item>.+?) broke",
}

DEFAULT_CONFIG = {
    "chat_log": "",
    "avatar_name": "",
    "own_channel": "System",
    "globals_channel": "Globals",
    "cost_per_action": {"Hunting": 0.0, "Mining": 0.0, "Fishing": 0.0, "Crafting": 0.0},
    "probe_cost": 0.05,
    "probes_per_drop": {"Erz": 2, "Enmatter": 1},   # Sonden pro Drop je Suchart
    "mining_search": "Enmatter",
    "stop_loss_ped": 0.0,        # Warnung, wenn die Session (inkl. MU) so viel PED im Minus ist (0 = aus)
    "profit_target_ped": 0.0,    # Meldung, wenn dieses Plus erreicht ist (0 = aus)          # Survey Probe (0.50 PED / 10) - Mining-Kosten, falls kein Mining-Loadout
    "overlay_alpha": 0.92,
    "log_unmatched_system_lines": True,
    "ignore_loot_items": ["Universal Ammo"],
    "always_loot_items": ["Blazar Fragment"],   # zaehlen immer als Loot, auch ohne Kampf davor
    "hotkey_add_action": "F9",
    "active_loadout": "",
    "api_base": "https://api.entropiacentral.com",
    "kill_window_secs": 2,
    "sweat_items": ["Vibrant Sweat"],
    "swunt_alarm": False,          # Ton + Hinweis, wenn beim Swunten kein Sweat mehr kommt / du angegriffen wirst
    "swunt_idle_s": 20,
    "zero_tt_prices_per_k": {},
    "zero_tt_base_per_unit": {"Vibrant Sweat": 0.002},   # 2 PED pro 1000 Flaschen
    "markup_window": "markup_30d",
    "base_markup_pct": 100.0,
    "use_nexus_markup": True,
    "auto_start": True,
    "combat_gap_secs": 20,
    "hotkey_start_pause": "F8",
    "hotkey_toggle_hud": "F10",
    "hud": {"visible": True, "x": 300, "y": 4, "alpha": 0.9, "layout": "bar",
            "stats": ["return", "profit", "loot", "mu_part", "mu_profit", "cost_now", "kills", "loot_kill"],
            "popup": True, "popup_secs": 4},
    "popup_min_ped": 0.01,
    "shrapnel_ua_factor": 1.01,   # Shrapnel -> Universal Ammo: 101 % des TT-Werts
    "profit_color": "#5fd38d",
    "loss_color": "#ff6b6b",
    "enhancer_cost_default": 0.0,   # PED pro Enhancer-Bruch (TT + MU), falls kein eigener Preis
    "enhancer_costs": {},            # Name -> PED pro Bruch
    "screenshot_globals": True,
    "screenshot_delay": 0.8,
    "trade_watch": [],               # Suchbegriffe fuer den Trade-Radar
    "trade_bell": True,
    "planet": "Calypso",
    "pos_max_age": 120,          # s - aeltere Positionen werden nicht fuer Funde verwendet
    "route_reach_m": 40,
    "finder_radius_m": 54,       # Suchradius des Finders -> Rasterabstand sqrt(3)*r
    "run_speed_ms": 5.5,         # Laufgeschwindigkeit fuer die Zeitschaetzung
    "secs_per_drop": 8,
    "mine_area": [],             # gezeichnetes Gebiet [[x, y], ...]
    "route_auto_copy": True,
    "ocr_live": True,
    "ocr_interval": 2.0,         # s zwischen zwei Live-Positionen
    "map_follow": True,
    "map_track": True,
    "radar_region": None,        # Bildschirmbereich des Radars im Spiel
    "radar_m_across": 420.0,     # Radar-Durchmesser in Metern (aeusserer Ring = 210 m Radius)
    "map_auto": True,            # Karte beim Laufen aus dem Radar zusammensetzen
    "hotkey_position": "F7",
    "hotkey_mu_tt": "F6",
    "hotkey_auction_scan": "F5",
    "mu_autoscan": True,          # Markups automatisch vom Bildschirm lesen, wenn im Spiel sichtbar
    "mu_autoscan_s": 8,
    "config_version": 6,
    "patterns": DEFAULT_PATTERNS,
}

LINE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) \[([^\]]*)\] \[([^\]]*)\] (.*)$")


# ----------------------------------------------------------------- Config
def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if CONFIG_PATH.exists():
        try:
            user = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            for k, v in user.items():
                if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                    cfg[k].update(v)
                else:
                    cfg[k] = v
        except (OSError, json.JSONDecodeError) as e:
            print(f"Config fehlerhaft, nutze Standard: {e}")
    if cfg.get("config_version", 1) < 2:
        # Universal Ammo entsteht durch Umtausch von Shrapnel -> sonst doppelt gezaehlt
        if "Universal Ammo" not in cfg["ignore_loot_items"]:
            cfg["ignore_loot_items"].append("Universal Ammo")
        cfg["patterns"].setdefault("heal", DEFAULT_PATTERNS["heal"])
        cfg["config_version"] = 2
    if cfg.get("config_version", 1) < 4:
        # Sweat: jetzt 0.01 PED Basis pro Flasche + MU% (statt fester Preis pro 1000)
        cfg["zero_tt_prices_per_k"] = {}
        cfg.setdefault("zero_tt_base_per_unit", {"Vibrant Sweat": 0.01})
        cfg["_reset_sweat_mu"] = True
    if cfg.get("config_version", 1) < 3:
        # Bilanz jetzt inkl. geschaetztem MU-Wert (Sweat etc.); realisiert nur noch im Inventar
        cfg.setdefault("hud", {})["stats"] = list(DEFAULT_CONFIG["hud"]["stats"])
        cfg["config_version"] = 3
    if cfg.get("config_version", 1) < 4:
        cfg["config_version"] = 4
    for m_ in MODES:
        cfg.setdefault("cost_per_action", {}).setdefault(m_, 0.0)
    if cfg.get("config_version", 1) < 6:
        cfg["ocr_live"] = True     # Live-Position + Laufspur standardmaessig an
    if cfg.get("config_version", 1) < 5:
        # Sweat: 2 PED pro 1000 Flaschen (0.002 PED/Flasche) bei MU 100 %
        cfg.setdefault("zero_tt_base_per_unit", {})["Vibrant Sweat"] = 0.002
        cfg["_reset_sweat_mu"] = True
        cfg["config_version"] = 5
    if cfg.get("config_version", 1) < 6:
        cfg["config_version"] = 6
    for k, v in DEFAULT_PATTERNS.items():
        cfg["patterns"].setdefault(k, v)
    if not cfg["chat_log"]:
        found = find_chat_log()
        if found:
            cfg["chat_log"] = str(found)
    save_config(cfg)
    return cfg


def save_config(cfg):
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")


def find_chat_log():
    home = Path(os.environ.get("USERPROFILE", Path.home()))
    candidates = [
        home / "Documents" / "Entropia Universe" / "chat.log",
        home / "Dokumente" / "Entropia Universe" / "chat.log",
    ]
    candidates += list(home.glob("OneDrive*/*/Entropia Universe/chat.log"))
    for c in candidates:
        if c.exists():
            return c
    return None


# ----------------------------------------------------------------- Session
class Session:
    def __init__(self, mode, cost_per_action, heal_cost=0.0, loadout=""):
        self.mode = mode
        self.cost_per_action = cost_per_action
        self.heal_cost = heal_cost
        self.loadout = loadout
        self.heals = 0
        self.enemy_misses = 0
        self.healed = 0.0
        self.started = time.time()
        self.ended = None
        self.paused_total = 0.0
        self.pause_start = None
        self.actions = 0
        self.extra_cost = 0.0
        self.loot_total = 0.0
        self.loot_value = Counter()
        self.loot_qty = Counter()
        self.loot_events = 0
        self.recent = deque(maxlen=6)
        self.hits = 0
        self.misses = 0
        self.crits = 0
        self.damage_dealt = 0.0
        self.damage_taken = 0.0
        self.claims = 0
        self.skills = Counter()
        self.globals = []  # (zeit, text, wert, hof)
        self.kills = []    # [zeit, loot, kosten seit letztem Kill]
        self.combat_secs = 0.0
        self.timeline = []   # [sekunden, bilanz inkl. MU] fuer die Kurve
        self._last_combat = None
        self.heal_count_cost = 0.0
        self._last_loot_dt = None
        self._cost_mark = 0.0
        # exakte Kosten: laufend aufsummiert (Loadout-Wechsel aendern alte Aktionen nicht)
        self.action_cost = 0.0
        self.armor_cost = 0.0        # PED pro erlittenem Treffer (Ruestungs-Decay)
        self.extract_cost = 0.0      # PED pro Abbau (Extraktor)
        self.search_type = "Enmatter"   # Erz (2 Sonden) / Enmatter (1 Sonde)
        self.probe_cost = 0.05
        self.probes_map = {"Erz": 2, "Enmatter": 1}
        self.probes = 0
        self.probe_acc = 0.0
        self.drops_unconfirmed = 0   # Drops seit dem letzten Deed (Suchart noch nicht bestaetigt)
        self.extracts = 0
        self.extract_acc = 0.0
        self.armor_hits = 0
        self.heal_acc = 0.0          # Heilkosten, laufend aufsummiert
        self.armor_acc = 0.0         # Ruestungskosten, laufend aufsummiert
        self.loadout_spans = [[0.0, loadout]]
        self.by_loadout = {}         # name -> {"actions", "cost", "loot"}
        # erweiterte Kampfwerte
        self.target_dodged = self.target_evaded = self.target_jammed = 0
        self.player_evades = self.player_dodges = self.deflects = 0
        self.out_of_range = self.deaths = self.revives = self.buffs = 0
        self.max_hit = self.crit_damage = self.crit_taken = 0.0
        self.attributes = Counter()
        self.ranks = []
        # Sweat
        self.bottles = 0.0
        self.pulls = 0
        self.best_pull = 0.0
        self._shots_mark = 0
        self._group_kill = False
        self.other_loot_groups = 0
        # Fishing
        self.catches = 0
        self.fish = Counter()          # Fischart -> Stueck
        self.fish_value = Counter()    # Fischart -> geschaetzter Wert
        self.best_fish = ["", 0.0]
        self._catch_ts = ""
        # Enhancer
        self.enh_breaks = 0
        self.enh_acc = 0.0
        self.enh_log = []            # [zeit, enhancer, item, kosten]
        self.uncounted = []          # [zeit, item, menge, tt] - erhalten, aber nicht als Loot gezaehlt

    @property
    def paused(self):
        return self.pause_start is not None

    @property
    def active(self):
        return self.ended is None and not self.paused

    def toggle_pause(self):
        if self.paused:
            self.paused_total += time.time() - self.pause_start
            self.pause_start = None
        else:
            self.pause_start = time.time()

    def stop(self):
        if self.paused:
            self.toggle_pause()
        self.ended = time.time()

    @property
    def elapsed(self):
        end = self.ended or (self.pause_start or time.time())
        return max(0.0, end - self.started - self.paused_total)

    def add_action(self, n=1):
        """Aktion(en) mit dem AKTUELLEN Preis buchen."""
        self.actions += n
        c = n * self.cost_per_action
        self.action_cost += c
        b = self.by_loadout.setdefault(self.loadout or "(ohne)", {"actions": 0, "cost": 0.0, "loot": 0.0})
        b["actions"] += n
        b["cost"] += c

    def switch_loadout(self, name, cost_per_action, heal_cost, armor_cost):
        if name != self.loadout:
            prev = self.by_loadout.get(self.loadout or "(ohne)") or {}
            if self.loadout_spans and not prev.get("actions") and not prev.get("loot"):
                # vorheriges Loadout wurde gar nicht benutzt -> Abschnitt umschreiben statt neuen anlegen
                self.loadout_spans[-1][1] = name
                self.by_loadout.pop(self.loadout or "(ohne)", None)
            else:
                self.loadout_spans.append([round(self.elapsed, 1), name])
        self.loadout = name
        self.cost_per_action = cost_per_action
        self.heal_cost = heal_cost
        self.armor_cost = armor_cost

    def reprice_loadout(self, name, cost_per_action):
        """Bereits gebuchte Aktionen eines Loadouts mit neuem Preis neu berechnen (nach Korrektur)."""
        b = self.by_loadout.get(name)
        if not b or not b.get("actions"):
            return 0.0
        probe = b.get("probe", 0.0)
        new = b["actions"] * cost_per_action + probe
        delta = new - b["cost"]
        self.action_cost += delta
        b["cost"] = new
        if name == self.loadout:
            self.cost_per_action = cost_per_action
        return delta

    def add_heal(self):
        self.heals += 1
        self.heal_acc += self.heal_cost

    def add_armor_hit(self):
        self.armor_hits += 1
        self.armor_acc += self.armor_cost

    def add_drop_probes(self):
        n = int(self.probes_map.get(self.search_type, 1))
        self.probes += n
        self.probe_acc += n * self.probe_cost
        self.drops_unconfirmed += 1
        b = self.by_loadout.setdefault(self.loadout or "(ohne)", {"actions": 0, "cost": 0.0, "loot": 0.0})
        b["cost"] += n * self.probe_cost
        b["probe"] = b.get("probe", 0.0) + n * self.probe_cost

    def set_search_type(self, typ, confirm=False):
        """Suchart wechseln. confirm=True (Deed erkannt): die Drops seit dem letzten Deed nachtraeglich
        mit der richtigen Sondenzahl berechnen. -> Anzahl korrigierter Drops"""
        fixed = 0
        if typ != self.search_type:
            if confirm and self.drops_unconfirmed:
                d = (int(self.probes_map.get(typ, 1)) - int(self.probes_map.get(self.search_type, 1)))
                self.probes += d * self.drops_unconfirmed
                self.probe_acc += d * self.drops_unconfirmed * self.probe_cost
                fixed = self.drops_unconfirmed
            self.search_type = typ
        if confirm:
            self.drops_unconfirmed = 0
        return fixed

    def add_extract(self):
        self.extracts += 1
        self.extract_acc += self.extract_cost
        b = self.by_loadout.setdefault(self.loadout or "(ohne)", {"actions": 0, "cost": 0.0, "loot": 0.0})
        b["cost"] += self.extract_cost

    @property
    def heal_total(self):
        return self.heal_acc

    @property
    def armor_total(self):
        return self.armor_acc

    @property
    def cost(self):
        return self.action_cost + self.heal_total + self.armor_total + self.extra_cost + self.enh_acc + \
            self.extract_acc + self.probe_acc

    @property
    def return_pct(self):
        return (self.loot_total / self.cost * 100) if self.cost > 0 else 0.0

    @property
    def balance(self):
        return self.loot_total - self.cost

    def combat_tick(self, ts, gap):
        """Kampfzeit: Abstaende zwischen Kampfereignissen < gap Sekunden zaehlen als Kampf."""
        try:
            dt = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return
        if self._last_combat is not None:
            d = (dt - self._last_combat).total_seconds()
            if 0 < d <= gap:
                self.combat_secs += d
        self._last_combat = dt
        self._combat_wall = time.time()

    @property
    def in_combat(self):
        # Wanduhr statt Log-Zeit: das chat.log schreibt UTC, der PC hat Ortszeit
        return time.time() - (getattr(self, "_combat_wall", 0) or 0) < 20

    def to_dict(self):
        d = {}
        for k, v in self.__dict__.items():
            if isinstance(v, Counter):
                d[k] = {"__counter__": dict(v)}
            elif isinstance(v, deque):
                d[k] = {"__deque__": list(v)}
            elif isinstance(v, datetime):
                d[k] = {"__dt__": v.strftime("%Y-%m-%d %H:%M:%S")}
            else:
                d[k] = v
        return d

    @classmethod
    def from_dict(cls, d):
        s = cls(d.get("mode", "Hunting"), d.get("cost_per_action", 0.0))
        for k, v in d.items():
            if isinstance(v, dict) and "__counter__" in v:
                v = Counter(v["__counter__"])
            elif isinstance(v, dict) and "__deque__" in v:
                v = deque(v["__deque__"], maxlen=6)
            elif isinstance(v, dict) and "__dt__" in v:
                v = datetime.strptime(v["__dt__"], "%Y-%m-%d %H:%M:%S")
            setattr(s, k, v)
        if "action_cost" not in d:  # alte Sicherung: alte Formel uebernehmen
            s.action_cost = d.get("actions", 0) * d.get("cost_per_action", 0.0)
        if "heal_acc" not in d:
            s.heal_acc = d.get("heals", 0) * d.get("heal_cost", 0.0)
        return s

    def add_loot_event(self, ts, value, window):
        """Gruppiert Loot-Zeilen innerhalb von 'window' Sekunden.
        Eine Gruppe ist nur dann ein Kill, wenn seit dem letzten Kill geschossen wurde
        (Hunting) - Loot ohne Schuesse (z. B. Claim, Mission) zaehlt nicht als Kill."""
        try:
            dt = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            dt = None
        new = (dt is None or self._last_loot_dt is None
               or (dt - self._last_loot_dt).total_seconds() > window)
        self._last_loot_dt = dt
        if new:
            shots = self.hits + self.misses
            self._group_kill = self.mode != "Hunting" or shots > self._shots_mark
            if self._group_kill:
                spent = self.cost - self._cost_mark
                self._cost_mark = self.cost
                self._shots_mark = shots
                self.kills.append([ts[11:], value, spent])
                return True
            self.other_loot_groups += 1
            return False
        if self._group_kill and self.kills:
            self.kills[-1][1] += value
        return False

    @property
    def avg_loot_per_kill(self):
        return self.loot_total / len(self.kills) if self.kills else 0.0

    @property
    def avg_cost_per_kill(self):
        return self.cost / len(self.kills) if self.kills else 0.0

    def top_items(self, n=5):
        return self.loot_value.most_common(n)


# ----------------------------------------------------------------- Parser
class ChatParser:
    def __init__(self, cfg):
        self.cfg = cfg
        self.value_fn = None  # (item, qty, tt) -> geschaetzter Wert inkl. MU
        self.last_event = None  # (zeit, text, wert-text, tag) fuer den Live-Feed
        self.trade_hits = deque(maxlen=300)   # (ts, kanal, spieler, text, treffer, art)
        self.trade_new = 0
        self.mining_q = deque(maxlen=2000)   # Mining-Ereignisse fuer Karte/DB
        self.pos_q = deque(maxlen=200)       # Positionen aus dem Chat
        self.mine_open = None
        self.last_deed = None
        self.mine_drops = 0
        self._drop_wall = 0.0
        self.kill_line = False
        self.kill_item = None
        self._conv_ts = None          # Zeitstempel eines Shrapnel->Universal-Ammo-Umtauschs
        self._conv_items = []         # dabei ignorierte Items (falls es doch eine Missions-Belohnung war)
        self._mission_ts = None       # letzte "Mission completed"-Zeile
        self._attack_ts = None        # letzter eigener Angriff (fuer "Loot nur nach Kampf")
        self.last_sweat_wall = 0.0     # Zeitpunkt des letzten Drops (Doppelzaehlung Taste + Tier-Zeile vermeiden)
        self.last_fish = None
        self.last_warn = None
        self.last_buy = None
        self.type_change = None
        self.reload()

    def reload(self):
        self.p = {}
        for k, v in self.cfg["patterns"].items():
            if v:
                try:
                    self.p[k] = re.compile(v)
                except re.error as e:
                    print(f"Muster '{k}' ungueltig: {e}")

    def _m(self, key, text):
        rx = self.p.get(key)
        return rx.search(text) if rx else None

    def _mining(self, ts, hm_ts, text, s):
        """Mining unabhaengig von der Session erfassen: Drop (Finder-Tier-Zeile), Deed, Claim, Abbau, leer."""
        if "Finder" in text and "has reached tier" in text:
            finder = text[5:text.find(" has reached")].strip()
            self.register_drop(ts, finder, s)
            return "drop"
        if "has reached tier" in text and text.startswith("Your "):
            return "tier"     # Extraktor/Excavator/Ruestung: nur Tier-Fortschritt
        dm = DEED_RE.match(text)
        if dm:
            self.last_deed = dm.group("deed")
            if time.time() - self._drop_wall > 60:
                self.register_drop(ts, "Finder", s, "deed")   # Fund beweist einen Drop, auch ohne Tier-Zeile
            typ = "Enmatter" if "Energy" in self.last_deed else ("Erz" if "Mineral" in self.last_deed else None)
            if typ and s and s.active and s.mode == "Mining":
                fixed = s.set_search_type(typ, confirm=True)
                self.type_change = (typ, fixed) if fixed or typ != self.cfg.get("mining_search") else None
            return "deed"
        cm = CLAIM_RE.search(text)
        if cm:
            res = cm.group("res").strip()
            self.mine_open = res
            self.mining_q.append(("claim", ts, res, self.last_deed))
            self.last_deed = None
            if s and s.active:
                s.claims += 1
            self.last_event = (hm_ts, f"Claim: {res}", "", "acc")
            return "claim"
        if text.startswith("This resource is depleted"):
            self.mining_q.append(("depleted", ts))
            self.mine_open = None
            self.last_event = (hm_ts, "Claim leer abgebaut", "", "dim")
            return "depleted"
        if self.mine_open:
            lm = self._m("loot", text)
            if lm and lm.group("item").strip() == self.mine_open:
                self.mining_q.append(("extract", ts, float(lm.group("qty")), float(lm.group("value"))))
                if s and s.active:
                    s.add_extract()
        return None

    def _add_reward(self, s, ts, item, qty, val):
        """Belohnung (z. B. Mission) als Loot buchen - zaehlt nicht als Kill."""
        self.kill_line = False
        s.loot_total += val
        s.loot_value[item] += val
        s.loot_qty[item] += qty
        s.recent.appendleft((ts[11:], item, qty, val))
        est = self.value_fn(item, qty, val) if self.value_fn else val
        b = s.by_loadout.setdefault(s.loadout or "(ohne)", {"actions": 0, "cost": 0.0, "loot": 0.0})
        b["loot"] += est

    def register_drop(self, ts, finder, s, src="log"):
        """Einen Drop (Sonde) buchen. Taste und Tier-Zeile koennen denselben Drop melden -> nur einmal zaehlen."""
        now = time.time()
        if now - self._drop_wall < float(self.cfg.get("drop_dedupe_s", 5)):
            return False
        self._drop_wall = now
        self.mining_q.append(("drop", ts, finder))
        self.mine_drops += 1
        if s and s.active and s.mode == "Mining":
            s.add_action(1)
            s.add_drop_probes()
        self.last_event = (ts[11:16] if len(ts) >= 16 else ts, "Sonde/Drop" + (" (Taste)" if src != "log" else ""),
                           "", "dim")
        return True

    def _trade(self, ts, channel, name, text):
        """Trade-Radar: Nachrichten aus Handelskanaelen mit Suchbegriffen abgleichen."""
        words = [w.strip().lower() for w in self.cfg.get("trade_watch", []) if w.strip()]
        low = text.lower()
        hits = [w for w in words if w in low]
        if not hits:
            return None
        kind = "WTB" if re.search(r"\bwtb\b|\bbuying\b|\bbuy\b", low) else \
            "WTS" if re.search(r"\bwts\b|\bselling\b|\bsell\b", low) else ""
        self.trade_hits.appendleft((ts, channel, name, text, ", ".join(hits), kind))
        self.trade_new += 1
        self.last_event = (ts[11:], f"Radar {kind} {name[:14]}: {hits[0]}", "", "acc")
        return "trade"

    def is_own_activity(self, line):
        """True fuer eigene Kampf-/Loot-/Claim-Zeilen (fuer Auto-Start)."""
        m = LINE_RE.match(line)
        if not m or m.group(2) != self.cfg["own_channel"]:
            return False
        text = m.group(4)
        return any(self._m(k, text) for k in ("damage_dealt", "miss", "loot", "mining_claim")) or \
            ("Finder" in text and "has reached tier" in text)

    def feed(self, line, s):
        """Verarbeitet eine Log-Zeile. Gibt Ereignistyp zurueck oder None."""
        m = LINE_RE.match(line)
        if not m:
            return None
        ts, channel, name, text = m.groups()

        self.last_event = None
        hm_ts = ts[11:]
        if channel == self.cfg["globals_channel"]:
            g = self._m("global", text)
            if g:
                self.last_event = (hm_ts, f"{g.group('player')[:14]}: {g.group('target')}",
                                   f"{float(g.group('value')):.0f} PED", "acc")
            if g and s and s.ended is None:
                me = self.cfg["avatar_name"].strip()
                if me and g.group("player").strip() == me:
                    hof = "Hall of Fame" in text
                    s.globals.append((ts[11:], g.group("target"), float(g.group("value")), hof))
                    return "own_global"
            return "global" if g else None

        if "trade" in channel.lower() and channel != self.cfg["own_channel"]:
            return self._trade(ts, channel, name, text)

        if channel == self.cfg["own_channel"]:
            bm = re.match(r"You have bought the item: (?P<item>.+?)\. (?P<price>[\d.]+) PED has been withdrawn", text)
            if bm:
                self.last_buy = (ts, bm.group("item").strip(), float(bm.group("price")))
                self.last_event = (hm_ts, f"Gekauft: {bm.group('item')[:24]}", f"-{float(bm.group('price')):.2f}", "neg")
                return "purchase"
            cw = re.search(r"Your (?P<item>.+?) (?:is close to reaching minimum condition|items cannot be repaired)", text)
            if cw:
                self.last_warn = (ts, cw.group("item").strip(), "(L)" in text or "cannot be repaired" in text)
                self.last_event = (hm_ts, f"Zustand: {cw.group('item')[:24]}", "", "neg")
                return "condition"
            r = self._mining(ts, hm_ts, text, s)
            if r:
                return r
            pm = POS_SYS_RE.search(text)
            if pm and ("death location" in text or "Reached waypoint" in text):
                self.pos_q.append((ts, self.cfg.get("planet", "Calypso"), int(pm.group("x")), int(pm.group("y")),
                                   int(pm.group("z")), "Todesort" if "death" in text else "Wegpunkt erreicht"))
                return "pos"
        elif name.strip() and name.strip() == self.cfg.get("avatar_name", "").strip():
            pl = POS_LINK_RE.search(text)
            if pl:   # eigener Positions-Link im Chat (Positions-Knopf im Chatfenster)
                self.pos_q.append((ts, pl.group("planet").strip(), int(pl.group("x")), int(pl.group("y")),
                                   int(pl.group("z")), "Chat-Link"))
                return "pos"

        if channel != self.cfg["own_channel"] or not s or not s.active:
            return None

        if (eb := self._m("enhancer_break", text)):
            enh = eb.group("enh").strip()
            costs = self.cfg.get("enhancer_costs") or {}
            c = float(costs.get(enh, self.cfg.get("enhancer_cost_default", 0.0)) or 0.0)
            s.enh_breaks += 1
            s.enh_acc += c
            s.enh_log.append([hm_ts, enh, eb.group("item").strip(), round(c, 4)])
            b = s.by_loadout.setdefault(s.loadout or "(ohne)", {"actions": 0, "cost": 0.0, "loot": 0.0})
            b["cost"] += c
            sh = re.search(r"You received (?P<v>[\d.]+) PED Shrapnel", text)
            if sh:   # Shrapnel aus dem Bruch zaehlt als Loot (TT)
                v = float(sh.group("v"))
                s.loot_total += v
                s.loot_value["Shrapnel"] += v
                s.loot_qty["Shrapnel"] += round(v * 10000)
            self.last_event = (hm_ts, f"Enhancer gebrochen: {enh[:22]}", f"-{c:.4f}" if c else "Preis fehlt", "neg")
            return "enhancer"

        if text.startswith("Mission completed"):
            self._mission_ts = ts
            if self._conv_ts and 0 <= _secs_between(self._conv_ts, ts) <= 5 and self._conv_items:
                # das "Umtausch"-Universal-Ammo kam von der Mission -> doch als Belohnung zaehlen
                for it_, q_, v_ in self._conv_items:
                    self._add_reward(s, ts, it_, q_, v_)
                self.last_event = (hm_ts, "Missions-Belohnung gezählt", "", "pos")
                self._conv_items = []
                self._conv_ts = None
            return "mission"

        if (lm := self._m("loot", text)):
            item = lm.group("item").strip()
            val = float(lm.group("value"))
            qty = float(lm.group("qty"))
            if item == "Universal Ammo":
                if self._mission_ts and 0 <= _secs_between(self._mission_ts, ts) <= 5:
                    self._add_reward(s, ts, item, qty, val)      # Missions-Belohnung
                    self.last_event = (hm_ts, f"Missions-Belohnung: UA x{qty:g}", f"+{val:.2f}", "pos")
                    return "loot"
                self._conv_ts = ts        # Umtausch: alles mit derselben Sekunde (Blazar-Fragmente ...) gehoert dazu
                self._conv_items = [(item, qty, val)]
                return "ignored"
            if item in self.cfg["ignore_loot_items"]:
                return "ignored"
            if ts == self._conv_ts:
                # Beigaben zum UA (Blazar Fragment, Booster ...) zaehlen immer als Loot (Belohnung, kein Kill)
                self._add_reward(s, ts, item, qty, val)
                self.last_event = (hm_ts, f"{item[:22]} x{qty:g} (Belohnung)", f"+{val:.4f}", "pos")
                return "loot"
            # Nur echter Loot zaehlt: Fisch, Sweat, Mining-Ausbeute oder kurz nach eigenem Kampf.
            # Alles andere (Lager/Storage, Belohnungen, Handel, Crafting-Ergebnisse) -> "nicht gezaehlt".
            is_fish = bool(FISH_RE.search(item))
            is_sweat = item in self.cfg.get("sweat_items", [])
            is_mine = item == self.mine_open or (s.mode == "Mining" and item in MINING_RESOURCES)
            after_fight = self._attack_ts is not None and \
                0 <= _secs_between(self._attack_ts, ts) <= float(self.cfg.get("loot_after_combat_s", 90))
            if self.cfg.get("loot_need_combat", True) and s.mode in ("Hunting", "Mining") \
                    and not (is_fish or is_sweat or is_mine or after_fight or item == "Shrapnel"
                             or item in self.cfg.get("always_loot_items", ["Blazar Fragment"])):
                s.uncounted.append([ts, item, qty, val])
                s.uncounted = s.uncounted[-100:]
                self.last_event = (hm_ts, f"{item[:22]} x{qty:g} – nicht gezählt (kein Kampf)", "", "dim")
                return "uncounted"
            s.loot_total += val
            s.loot_value[item] += val
            s.loot_qty[item] += qty
            s.loot_events += 1
            s.recent.appendleft((ts[11:], item, qty, val))
            est = self.value_fn(item, qty, val) if self.value_fn else val
            b = s.by_loadout.setdefault(s.loadout or "(ohne)", {"actions": 0, "cost": 0.0, "loot": 0.0})
            b["loot"] += est
            if FISH_RE.search(item):
                # Angeln: Zeilen mit gleichem Zeitstempel = ein Fang; zaehlt nicht als Kill
                if ts != s._catch_ts:
                    s._catch_ts = ts
                    s.catches += 1
                    if s.mode == "Fishing":
                        s.add_action(1)
                s.fish[item] += qty
                s.fish_value[item] += est
                if est > s.best_fish[1] and item not in ("Baitfish", "Fish Scrap"):
                    s.best_fish = [item, round(est, 4)]
                self.last_event = (hm_ts, f"Fang: {item} x{qty:g}", f"+{est:.4f}", "pos")
                self.last_fish = (ts, item, qty, est)
                return "fish"
            if item in self.cfg.get("sweat_items", []):
                # Sweat: jede Zeile ist ein "Pull", die Menge sind Flaschen - KEIN Kill
                s.pulls += 1
                s.bottles += qty
                s.best_pull = max(s.best_pull, qty)
                self.last_sweat_wall = time.time()
                self.last_event = (hm_ts, f"Sweat x{qty:g}", f"+{est:.4f}", "pos")
                return "sweat"
            self.last_event = (hm_ts, f"{item} x{qty:g}", f"+{est:.4f}", "pos")
            new = s.add_loot_event(ts, est, float(self.cfg.get("kill_window_secs", 2)))
            self.kill_line = bool(s._group_kill and s.mode == "Hunting")
            self.kill_item = (item, qty, val)
            return "loot_new" if new else "loot"

        combat = any(self._m(k, text) for k in ("damage_dealt", "miss", "damage_taken", "enemy_miss"))
        if combat:
            s.combat_tick(ts, float(self.cfg.get("combat_gap_secs", 20)))

        if (dm := self._m("damage_dealt", text)):
            self._attack_ts = ts
            amt = float(dm.group("amount"))
            crit = bool(self._m("critical", text))
            self.last_event = (hm_ts, "Kritischer Treffer" if crit else "Treffer", dm.group("amount"), "dim")
            s.hits += 1
            s.damage_dealt += amt
            s.max_hit = max(s.max_hit, amt)
            if crit:
                s.crits += 1
                s.crit_damage += amt
            if s.mode == "Hunting":
                s.add_action(1)
            return "hit"

        if self._m("miss", text):
            self._attack_ts = ts
            if "Dodged" in text:
                s.target_dodged += 1
                label = "Ziel ausgewichen"
            elif "Evaded" in text:
                s.target_evaded += 1
                label = "Ziel entkommen"
            elif "Jammed" in text:
                s.target_jammed += 1
                label = "Waffe blockiert"
            else:
                label = "Verfehlt"
            self.last_event = (hm_ts, label, "", "dim")
            s.misses += 1
            if s.mode == "Hunting":
                s.add_action(1)
            return "miss"

        if (tm := self._m("damage_taken", text)):
            amt = float(tm.group("amount"))
            self.last_event = (hm_ts, "Schaden erlitten", f"-{tm.group('amount')}", "neg")
            s.damage_taken += amt
            s.add_armor_hit()
            if "Critical hit" in text:
                s.crit_taken += amt
            return "taken"

        if self._m("enemy_miss", text):
            if "Evaded" in text:
                s.player_evades += 1
                label = "Ausgewichen (Evade)"
            elif "Dodged" in text:
                s.player_dodges += 1
                label = "Ausgewichen (Dodge)"
            elif "deflected" in text:
                s.deflects += 1
                s.add_armor_hit()   # Ruestung hat den Treffer komplett geschluckt
                label = "Rüstung abgelenkt"
            else:
                s.enemy_misses += 1
                label = "Gegner verfehlt"
            self.last_event = (hm_ts, label, "", "dim")
            return "enemy_miss"

        if (hm := self._m("heal", text)):
            self.last_event = (hm_ts, "Geheilt", f"+{hm.group('amount')} HP", "pos")
            s.add_heal()
            s.healed += float(hm.group("amount"))
            return "heal"

        if (kb := self._m("killed_by", text)):
            s.deaths += 1
            self.last_event = (hm_ts, f"Gestorben: {kb.group('mob')[:22]}", "", "neg")
            return "death"

        if self._m("revived", text):
            s.revives += 1
            self.last_event = (hm_ts, "Wiederbelebt", "", "dim")
            return "revive"

        if self._m("out_of_range", text):
            s.out_of_range += 1
            return "out_of_range"

        if (bf := self._m("buff", text)):
            s.buffs += 1
            self.last_event = (hm_ts, f"Effekt: {bf.group('effect')[:24]}", "", "acc")
            return "buff"

        if (at := self._m("attribute", text)):
            s.attributes[at.group("attr")] += float(at.group("amount"))
            self.last_event = (hm_ts, at.group("attr"), f"+{float(at.group('amount')):.4f}", "acc")
            return "skill"

        if (nr := self._m("new_rank", text)):
            s.ranks.append((hm_ts, nr.group("skill")))
            self.last_event = (hm_ts, f"Neuer Rang: {nr.group('skill')}", "", "acc")
            return "skill"

        if (sk := self._m("skill", text)):
            name_ = sk.group("skill").strip()
            amt = float(sk.group("amount"))
            if "experience in your" in text:
                s.skills[name_] += amt
            else:
                s.attributes[name_] += amt
            self.last_event = (hm_ts, name_, f"+{amt:.4f}", "acc")
            return "skill"

        if self._m("mining_drop", text):
            if s.mode == "Mining":
                s.add_action(1)
            return "drop"

        if self._m("mining_claim", text):
            self.last_event = (hm_ts, text.replace("You have claimed a resource! ", "Claim "), "", "acc")
            s.claims += 1
            return "claim"

        if self._m("craft_attempt", text):
            if s.mode == "Crafting":
                s.add_action(1)
            return "craft"

        if self.cfg.get("log_unmatched_system_lines"):
            try:
                with open(UNMATCHED_PATH, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except OSError:
                pass
        return None


# ----------------------------------------------------------------- Log lesen
class LogTailer(threading.Thread):
    """Folgt dem chat.log wie 'tail -f'. Liest nur neue, vollstaendige Zeilen."""

    def __init__(self, path, out_q, from_start=False, start_pos=None):
        super().__init__(daemon=True)
        self.path = path
        self.q = out_q
        self.from_start = from_start
        self.start_pos = start_pos   # nach Auto-Neustart: genau dort weiterlesen
        self.pos = None
        self._halt = threading.Event()

    def stop(self):
        self._halt.set()

    def run(self):
        pos = 0 if self.from_start else self.start_pos
        missing_reported = False
        while not self._halt.is_set():
            try:
                size = os.path.getsize(self.path)
                missing_reported = False
                if pos is None:
                    pos = size
                    self.q.put(("status", "Log verbunden"))
                if size < pos:  # Log neu angelegt / geleert
                    pos = 0
                self.pos = pos
                if size > pos:
                    with open(self.path, "rb") as f:
                        f.seek(pos)
                        data = f.read()
                    cut = data.rfind(b"\n")
                    if cut != -1:
                        chunk = data[:cut + 1]
                        pos += len(chunk)
                        self.pos = pos
                        for raw in chunk.splitlines():
                            txt = raw.decode("utf-8", "replace").lstrip("﻿").rstrip("\r")
                            if txt:
                                self.q.put(("line", txt))
            except FileNotFoundError:
                if not missing_reported:
                    self.q.put(("status", "chat.log nicht gefunden"))
                    missing_reported = True
            except OSError as e:
                self.q.put(("status", f"Lesefehler: {e}"))
            self._halt.wait(0.25)


# ----------------------------------------------------------------- Datenbank
def db_init():
    con = sqlite3.connect(DB_PATH)
    con.executescript("""
        CREATE TABLE IF NOT EXISTS sessions(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            mode TEXT, started TEXT, ended TEXT, duration_s REAL,
            actions INTEGER, cost REAL, loot REAL, return_pct REAL,
            hits INTEGER, misses INTEGER, claims INTEGER,
            globals INTEGER, hofs INTEGER, loadout TEXT);
        CREATE TABLE IF NOT EXISTS loot(
            session_id INTEGER, item TEXT, qty REAL, value REAL);
        CREATE TABLE IF NOT EXISTS inventory(
            item TEXT PRIMARY KEY, qty REAL, tt REAL, mu_pct REAL DEFAULT 100);
        CREATE TABLE IF NOT EXISTS sales(
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, item TEXT,
            qty REAL, tt REAL, price REAL, kind TEXT);
        CREATE TABLE IF NOT EXISTS expenses(
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, kind TEXT, amount REAL, note TEXT);
    """)
    icols = [r[1] for r in con.execute("PRAGMA table_info(inventory)")]
    if "unit_price" not in icols:
        con.execute("ALTER TABLE inventory ADD COLUMN unit_price REAL")
    if "mu_plus" not in icols:   # Aufschlag in PED pro Stueck ueber TT (z. B. "TT + 5")
        con.execute("ALTER TABLE inventory ADD COLUMN mu_plus REAL")
    if "mu_user" not in icols:
        con.execute("ALTER TABLE inventory ADD COLUMN mu_user INTEGER NOT NULL DEFAULT 0")
        con.execute("UPDATE inventory SET mu_user=1 WHERE mu_pct IS NOT NULL AND mu_pct<>100")
    cols = [r[1] for r in con.execute("PRAGMA table_info(sessions)")]
    if "loadout" not in cols:
        con.execute("ALTER TABLE sessions ADD COLUMN loadout TEXT")
    if "kills" not in cols:
        con.execute("ALTER TABLE sessions ADD COLUMN kills INTEGER")
    if "loot_mu" not in cols:
        con.execute("ALTER TABLE sessions ADD COLUMN loot_mu REAL")
    if "name" not in cols:
        con.execute("ALTER TABLE sessions ADD COLUMN name TEXT")
    if "summary" not in cols:
        con.execute("ALTER TABLE sessions ADD COLUMN summary TEXT")
    if "notes" not in cols:
        con.execute("ALTER TABLE sessions ADD COLUMN notes TEXT")
    if "is_segment" not in cols:   # Abschnitt = Teil-Auswertung innerhalb einer laufenden Session
        con.execute("ALTER TABLE sessions ADD COLUMN is_segment INTEGER DEFAULT 0")
    con.commit()
    return con


def db_save(s, loot_mu=None, segment=False):
    con = db_init()
    fmt = lambda t: datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M:%S")
    cur = con.execute(
        "INSERT INTO sessions(mode,started,ended,duration_s,actions,cost,loot,return_pct,"
        "hits,misses,claims,globals,hofs,loadout) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (s.mode, getattr(s, "orig_started", None) or fmt(s.started), fmt(s.ended or time.time()),
         round(s.elapsed, 1),
         s.actions, round(s.cost, 4), round(s.loot_total, 4), round(s.return_pct, 2),
         s.hits, s.misses, s.claims,
         sum(1 for g in s.globals if not g[3]), sum(1 for g in s.globals if g[3]), s.loadout))
    sid = cur.lastrowid
    if getattr(s, "name_saved", None):     # fortgesetzte Session behaelt ihren Namen
        con.execute("UPDATE sessions SET name=? WHERE id=?", (s.name_saved, sid))
    summary = {
        "bottles": s.bottles, "pulls": s.pulls, "best_pull": s.best_pull,
        "skills": dict(s.skills), "attributes": dict(s.attributes), "ranks": s.ranks,
        "deaths": s.deaths, "revives": s.revives, "armor_hits": s.armor_hits,
        "damage_dealt": round(s.damage_dealt, 1), "damage_taken": round(s.damage_taken, 1),
        "crits": s.crits, "max_hit": s.max_hit, "heals": s.heals, "combat_secs": round(s.combat_secs),
        "cost_parts": {"waffe": round(s.action_cost, 4), "ruestung": round(s.armor_total, 4),
                       "heilung": round(s.heal_total, 4), "extra": round(s.extra_cost, 4),
                       "enhancer": round(s.enh_acc, 4), "sonden": round(s.probe_acc, 4),
                       "extraktor": round(s.extract_acc, 4)},
        "enh_breaks": s.enh_breaks, "enh_log": s.enh_log[-200:],
        "catches": s.catches, "fish": dict(s.fish), "best_fish": s.best_fish,
        "globals_list": s.globals[-200:],
        "loadout_spans": s.loadout_spans, "by_loadout": s.by_loadout,
        "best_kill": max((k[1] for k in s.kills), default=0.0),
        "kill_multis": [round(k[1] / k[2], 3) for k in s.kills if k[2] > 0][-500:],
    }
    con.execute("UPDATE sessions SET kills=?, loot_mu=?, summary=? WHERE id=?",
                (len(s.kills), round(loot_mu, 4) if loot_mu is not None else None,
                 json.dumps(summary, ensure_ascii=False), sid))
    con.executemany("INSERT INTO loot VALUES(?,?,?,?)",
                    [(sid, i, s.loot_qty[i], round(v, 4)) for i, v in s.loot_value.items()])
    if segment:   # Abschnitt: Loot ist schon in der Haupt-Session -> nicht nochmal ins Inventar
        con.execute("UPDATE sessions SET is_segment=1 WHERE id=?", (sid,))
        con.commit()
        con.close()
        return sid
    # Inventar: alles Gelootete ist gebundenes Kapital, bis es verkauft wird
    for i, v in s.loot_value.items():
        con.execute("INSERT INTO inventory(item,qty,tt,mu_pct) VALUES(?,?,?,100) "
                    "ON CONFLICT(item) DO UPDATE SET qty=qty+excluded.qty, tt=tt+excluded.tt",
                    (i, s.loot_qty[i], round(v, 4)))
    con.commit()
    con.close()
    return sid


def est_value(item, qty, tt, prices):
    """Geschaetzter Marktwert: Stueckpreis (z. B. Sweat) hat Vorrang, sonst TT * MU%."""
    if hasattr(prices, "value"):
        return prices.value(item, qty, tt)
    mu, unit = prices.get(item, (100.0, None))
    if unit:
        return qty * unit
    return tt * (mu if mu is not None else 100.0) / 100


def inv_list():
    """Bestand + realisierte Erloese je Item (auch fuer bereits komplett verkaufte Items)."""
    con = db_init()
    rows = con.execute(
        "SELECT i.item, i.qty, i.tt, i.mu_pct, i.unit_price, "
        "COALESCE(SUM(s.price),0), COALESCE(SUM(s.price - s.tt),0) "
        "FROM inventory i LEFT JOIN sales s ON s.item=i.item "
        "GROUP BY i.item HAVING i.qty>0.00001 OR i.tt>0.00001 OR COUNT(s.id)>0 "
        "ORDER BY i.tt*i.mu_pct DESC").fetchall()
    con.close()
    return rows


# ----------------------------------------------------------------- Konto-Inventar (account.entropiauniverse.com)
INV_CATS = ["Alle", "Waffen", "Rüstung", "Werkzeug", "Angeln", "Ressourcen", "Materialien", "Fische",
            "Blueprints", "Kleidung", "Fahrzeuge", "Sonstiges"]


def item_category(name):
    n = (name or "").lower()
    def has(*ws):
        return any(w in n for w in ws)
    if has("blueprint", "recipe"):
        return "Blueprints"
    if n in ("oil", "elysian tech chip") or has("tech chip"):
        return "Materialien"
    if has("angler", "fishing", "blank", "linelock", "surfcaster", "castermaster", "spinner", "bait (l)",
           "ball bait", "baitfishing rod", " lure", "reel"):
        return "Angeln"
    if FISH_RE.search(name or "") or has("snapper", "salmon", "bass", "carp", "pike", "tuna", "catfish",
                                         "sturgeon", "longtooth", "daggertooth", "grouper", "lynxfish", "eel",
                                         "calypsocod", "broadfin", "shortfin", "floaty", "swordfish",
                                         "terrormouth", "longmouth", "baitfish", "fish scrap"):
        return "Fische"
    if has("guards", "harness", "helmet", "gloves", "face guard", "plating", "armor plating", "thigh", "shin"):
        return "Rüstung"
    if has("pistol", "rifle", "carbine", "sidearm", "knife", "blade", "neutron", "proton", "isis ", "rubio",
           "azuro", "kallous", "elysia", "laser carbine", "omegaton b", "spark la", "surveyor s", "temposight",
           "wasp", "hammer", "bio attachment"):
        return "Waffen"
    if has("finder", "extractor (l)", "excavator", "refiner", "first aid", "f.a.p", "healing orb", "herbbox",
           "mining laser", "repair tool", "vivo", "scanner") or re.search(r"extractor\s*\(l\)|rookie extractor", n):
        return "Werkzeug"
    if has("vse mk", "sweat extractor", "vibrant sweat extractor"):
        return "Werkzeug"            # VSE = Sweat-Werkzeug
    if has("4x4", "sleipnir", "bumpercar", "thruster", "vehicle"):
        return "Fahrzeuge"
    if has("(m)", "(f)", "(c)", "jumpsuit", "shirt", "pants", "coat", "boots", "hat", "undersuit") \
            and not has("guards"):
        return "Kleidung"
    if name in MINING_RESOURCES or has(" stone", " ore", "crude oil", "melchi water", "alicenies liquid",
                                       "garcen grease", "force nexus", "growth molecules", "yellow crystal"):
        return "Ressourcen"
    if has(" oil", "hide", "skin", "wool", "residue", "extractor", "component", "filter", "nanocube",
           "plastic", "sweat", "shrapnel", "ammo", "tailings", "board", "conductors", "scrap", "wire",
           "power supply", "cable", "paint can", "hyperium", "tooth", "android", "spool cell", "weapon cells",
           "meat", "fragment", "tech chip", "manifold"):
        return "Materialien"
    return "Sonstiges"


def purchases_db():
    con = db_init()
    con.execute("CREATE TABLE IF NOT EXISTS purchases(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, item TEXT, "
                "qty REAL DEFAULT 1, price REAL, tt REAL, note TEXT)")
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS purchases_uni ON purchases(ts, item, price)")
    return con


def purchase_add(ts, item, price, tt=None, qty=1.0, note=None):
    con = purchases_db()
    cur = con.execute("INSERT OR IGNORE INTO purchases(ts,item,qty,price,tt,note) VALUES(?,?,?,?,?,?)",
                      (ts, item, qty, price, tt, note))
    con.commit()
    new = cur.rowcount
    con.close()
    return new


def purchase_list():
    con = purchases_db()
    rows = con.execute("SELECT id, ts, item, qty, price, tt, note FROM purchases ORDER BY ts DESC").fetchall()
    con.close()
    return rows


def purchase_update(pid, **kw):
    con = purchases_db()
    for k, v in kw.items():
        if k in ("qty", "price", "tt", "note", "item"):
            con.execute(f"UPDATE purchases SET {k}=? WHERE id=?", (v, pid))
    con.commit()
    con.close()


def purchase_delete(pid):
    con = purchases_db()
    con.execute("DELETE FROM purchases WHERE id=?", (pid,))
    con.commit()
    con.close()


def parse_account_inventory(text):
    """Text vom Konto-Inventar -> [(item, menge, tt, behaelter)].
    Versteht 'Name|Menge|Wert|Behaelter' und das CSV von 'COPY CSV' (Kopfzeile NAME, QUANTITY, VALUE, CONTAINER)."""
    import csv
    import io
    rows = []
    lines = [l for l in (text or "").splitlines() if l.strip()]
    if not lines:
        return rows
    if "|" in lines[0] and lines[0].count("|") >= 2:
        for l in lines:
            p = l.split("|")
            if len(p) >= 3:
                try:
                    rows.append((p[0].strip(), float(p[1]), float(p[2].replace("PED", "").strip() or 0),
                                 p[3].strip() if len(p) > 3 else ""))
                except ValueError:
                    continue
        return rows
    sample = "\n".join(lines[:5])
    delim = max([",", ";", "\t"], key=sample.count)
    rd = list(csv.reader(io.StringIO("\n".join(lines)), delimiter=delim))
    head = [h.strip().lower() for h in rd[0]]
    def col(*ks):
        return next((i for i, h in enumerate(head) if any(k in h for k in ks)), None)
    ci, cq, cv, cc = col("name", "item"), col("quant", "qty", "menge"), col("value", "wert", "tt"), col("contain")
    start = 1 if ci is not None else 0
    if ci is None:
        ci, cq, cv, cc = 0, 1, 2, 3
    for r in rd[start:]:
        try:
            nm = r[ci].strip()
            q = float(str(r[cq]).replace(",", ".")) if cq is not None and cq < len(r) else 1.0
            v = float(str(r[cv]).replace("PED", "").replace(",", ".").strip() or 0) if cv is not None and cv < len(r) else 0.0
            c = r[cc].strip() if cc is not None and cc < len(r) else ""
        except (ValueError, IndexError):
            continue
        if nm:
            rows.append((nm, q, v, c))
    return rows


def account_import(rows, session_loot=None):
    """Konto-Inventar uebernehmen: Bestand je Item = Summe ueber alle Behaelter (Lager, dabei, Auktion).
    Loot der laufenden Session wird abgezogen - er wird beim Beenden der Session ohnehin gebucht.
    Items, die es im Spiel nicht mehr gibt, gehen auf 0 (Preise/MU-Einstellungen bleiben erhalten)."""
    agg = {}
    for nm, q, v, c in rows:
        a = agg.setdefault(nm, [0.0, 0.0, []])
        a[0] += q
        a[1] += v
        a[2].append((c, q, v))
    sl = session_loot or {}
    con = db_init()
    con.execute("CREATE TABLE IF NOT EXISTS account_inv(item TEXT, qty REAL, tt REAL, container TEXT, "
                "category TEXT, ts TEXT)")
    con.execute("DELETE FROM account_inv")
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    con.executemany("INSERT INTO account_inv VALUES(?,?,?,?,?,?)",
                    [(nm, q, v, c, item_category(nm), ts) for nm, q, v, c in rows])
    have = {r[0] for r in con.execute("SELECT item FROM inventory")}
    n_new = n_upd = n_zero = 0
    for nm, (q, v, _c) in agg.items():
        sq, sv = sl.get(nm, (0.0, 0.0))
        q2, v2 = max(0.0, q - sq), max(0.0, v - sv)
        if nm in have:
            con.execute("UPDATE inventory SET qty=?, tt=? WHERE item=?", (q2, round(v2, 4), nm))
            n_upd += 1
        else:
            con.execute("INSERT INTO inventory(item,qty,tt,mu_pct) VALUES(?,?,?,100)", (nm, q2, round(v2, 4)))
            n_new += 1
    for nm in have - set(agg):
        if nm in sl:
            continue
        cur = con.execute("UPDATE inventory SET qty=0, tt=0 WHERE item=? AND (qty>0 OR tt>0)", (nm,))
        n_zero += cur.rowcount or 0
    con.commit()
    con.close()
    return {"items": len(agg), "rows": len(rows), "new": n_new, "updated": n_upd, "zeroed": n_zero,
            "tt": sum(a[1] for a in agg.values())}


def inv_hist_add(tt, mu, net=None):
    con = db_init()
    con.execute("CREATE TABLE IF NOT EXISTS inv_history(ts TEXT, tt REAL, mu REAL, net REAL)")
    con.execute("INSERT INTO inv_history VALUES(?,?,?,?)",
                (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), round(tt, 4), round(mu, 4),
                 round(net, 4) if net is not None else None))
    con.commit()
    con.close()


def inv_hist(days=3650):
    try:
        con = db_init()
        con.execute("CREATE TABLE IF NOT EXISTS inv_history(ts TEXT, tt REAL, mu REAL, net REAL)")
        rows = con.execute("SELECT ts, tt, mu, net FROM inv_history WHERE ts >= datetime('now', ?) ORDER BY ts",
                           (f"-{int(days)} days",)).fetchall()
        con.close()
        return rows
    except sqlite3.Error:
        return []


def account_inv_map():
    """item -> (kategorie, [(behaelter, menge, tt)]) aus dem letzten Konto-Import."""
    out = {}
    try:
        con = db_init()
        for nm, q, v, c, cat in con.execute("SELECT item, qty, tt, container, category FROM account_inv"):
            e = out.setdefault(nm, [item_category(nm), []])   # Kategorie immer nach aktueller Zuordnung
            e[1].append((c, q, v))
        con.close()
    except sqlite3.Error:
        pass
    return out


def container_short(c):
    c = c or ""
    if c.startswith("CARRIED"):
        return "dabei" + (" (" + c.split(">", 1)[1].strip() + ")" if ">" in c else "")
    m = re.match(r"STORAGE \((.+)\)", c)
    if m:
        return "Lager " + m.group(1).replace("Planet ", "")
    return c.title() if c else ""


def inv_price_map():
    con = db_init()
    m = {i: (mu, up, mu_user, plus) for i, mu, up, mu_user, plus in
         con.execute("SELECT item,mu_pct,unit_price,mu_user,mu_plus FROM inventory")}
    con.close()
    return m


def inv_mu_map():
    return {i: v[0] for i, v in inv_price_map().items()}


def inv_set_mu_user(item, pct):
    """Eigenes MU% setzen (None = zurueck auf automatisch/Nexus)."""
    con = db_init()
    con.execute("INSERT INTO inventory(item,qty,tt,mu_pct,mu_user) VALUES(?,0,0,?,?) "
                "ON CONFLICT(item) DO UPDATE SET mu_pct=excluded.mu_pct, mu_user=excluded.mu_user",
                (item, pct if pct is not None else 100.0, 1 if pct is not None else 0))
    con.commit()
    con.close()


def inv_set_unit_price(item, price):
    con = db_init()
    con.execute("INSERT INTO inventory(item,qty,tt,mu_pct,unit_price) VALUES(?,0,0,100,?) "
                "ON CONFLICT(item) DO UPDATE SET unit_price=excluded.unit_price", (item, price))
    con.commit()
    con.close()


def inv_set_plus(item, plus):
    """Aufschlag in PED pro Stueck ueber TT setzen (None = entfernen)."""
    con = db_init()
    con.execute("INSERT INTO inventory(item,qty,tt,mu_pct,mu_plus) VALUES(?,0,0,100,?) "
                "ON CONFLICT(item) DO UPDATE SET mu_plus=excluded.mu_plus", (item, plus))
    con.commit()
    con.close()


def inv_set_mu(item, pct):
    con = db_init()
    con.execute("INSERT INTO inventory(item,qty,tt,mu_pct) VALUES(?,0,0,?) "
                "ON CONFLICT(item) DO UPDATE SET mu_pct=excluded.mu_pct", (item, pct))
    con.commit()
    con.close()


def inv_sell(item, qty, price, kind):
    """Verkauf/Verbrauch buchen. TT-Anteil wird anteilig aus dem Bestand genommen."""
    con = db_init()
    row = con.execute("SELECT qty,tt FROM inventory WHERE item=?", (item,)).fetchone()
    if not row:
        con.close()
        return False
    have_q, have_tt = row
    qty = min(qty, have_q) if have_q > 0 else 0
    tt_part = have_tt * (qty / have_q) if have_q > 0 else have_tt
    if price is None:  # an TT verkauft / verbraucht -> Preis = TT
        price = tt_part
    con.execute("UPDATE inventory SET qty=qty-?, tt=tt-? WHERE item=?", (qty, tt_part, item))
    con.execute("INSERT INTO sales(ts,item,qty,tt,price,kind) VALUES(?,?,?,?,?,?)",
                (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), item, qty, round(tt_part, 4),
                 round(price, 4), kind))
    con.commit()
    con.close()
    return True


def sales_list(limit=100):
    con = db_init()
    rows = con.execute("SELECT id,ts,item,qty,tt,price,kind FROM sales ORDER BY id DESC LIMIT ?",
                       (limit,)).fetchall()
    con.close()
    return rows


def sale_undo(sale_id):
    """Verkauf/Verbrauch rueckgaengig: Menge und TT zurueck ins Inventar, Buchung loeschen."""
    con = db_init()
    row = con.execute("SELECT item,qty,tt FROM sales WHERE id=?", (sale_id,)).fetchone()
    if not row:
        con.close()
        return False
    item, qty, tt = row
    con.execute("INSERT INTO inventory(item,qty,tt,mu_pct) VALUES(?,?,?,100) "
                "ON CONFLICT(item) DO UPDATE SET qty=qty+excluded.qty, tt=tt+excluded.tt",
                (item, qty, tt))
    con.execute("DELETE FROM sales WHERE id=?", (sale_id,))
    con.commit()
    con.close()
    return True


def exp_add(kind, amount, note=""):
    con = db_init()
    con.execute("INSERT INTO expenses(ts,kind,amount,note) VALUES(?,?,?,?)",
                (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), kind, round(float(amount), 4), note))
    con.commit()
    con.close()


def exp_list(limit=200):
    con = db_init()
    rows = con.execute("SELECT id,ts,kind,amount,note FROM expenses ORDER BY id DESC LIMIT ?",
                       (limit,)).fetchall()
    con.close()
    return rows


def exp_delete(eid):
    con = db_init()
    con.execute("DELETE FROM expenses WHERE id=?", (eid,))
    con.commit()
    con.close()


def ledger_totals(prices=None):
    """Gesamtbilanz: nur realisierte Verkaeufe zaehlen als Erloes; Nebenkosten (Reparatur, Reise) mindern."""
    con = db_init()
    cost = con.execute("SELECT COALESCE(SUM(cost),0) FROM sessions WHERE COALESCE(is_segment,0)=0").fetchone()[0]
    expenses = con.execute("SELECT COALESCE(SUM(amount),0) FROM expenses").fetchone()[0]
    rev, sold_tt = con.execute("SELECT COALESCE(SUM(price),0), COALESCE(SUM(tt),0) FROM sales").fetchone()
    tied_tt, tied_mu = con.execute(
        "SELECT COALESCE(SUM(tt),0), COALESCE(SUM(CASE WHEN unit_price>0 THEN qty*unit_price "
        "ELSE tt*mu_pct/100.0 END),0) FROM inventory").fetchone()
    if prices is not None:
        tied_mu = sum(est_value(i, q or 0, t or 0, prices)
                      for i, q, t in con.execute("SELECT item,qty,tt FROM inventory"))
    con.close()
    return {"cost": cost, "revenue": rev, "sold_tt": sold_tt, "mu_gain": rev - sold_tt,
            "net": rev - cost - expenses, "expenses": expenses, "tied_tt": tied_tt, "tied_mu": tied_mu}


def sessions_all():
    con = db_init()
    con.row_factory = sqlite3.Row
    rows = [dict(r) for r in con.execute("SELECT * FROM sessions ORDER BY id DESC")]
    con.close()
    for r in rows:
        try:
            r["summary"] = json.loads(r.get("summary") or "{}")
        except json.JSONDecodeError:
            r["summary"] = {}
        r["value"] = r["loot_mu"] if r.get("loot_mu") is not None else (r.get("loot") or 0)
        r["profit"] = (r["value"] or 0) - (r.get("cost") or 0)
        r["ret"] = (r["value"] / r["cost"] * 100) if r.get("cost") else None
        r["profit_tt"] = (r.get("loot") or 0) - (r.get("cost") or 0)
        r["ret_tt"] = ((r.get("loot") or 0) / r["cost"] * 100) if r.get("cost") else None
        r["mu_part"] = (r["value"] or 0) - (r.get("loot") or 0)
        r["title"] = r.get("name") or f"{r.get('loadout') or r.get('mode')} #{r['id']}"
        if r.get("is_segment"):
            r["title"] = "◧ " + r["title"]
    return rows


def session_rename(sid, name):
    con = db_init()
    con.execute("UPDATE sessions SET name=? WHERE id=?", (name or None, sid))
    con.commit()
    con.close()


def session_update(sid, name=None, loadout=None, mode=None, cost=None, notes=None):
    """Session nachtraeglich aendern. Bei geaenderten Kosten wird der Return neu berechnet."""
    con = db_init()
    row = con.execute("SELECT loot, cost FROM sessions WHERE id=?", (sid,)).fetchone()
    if not row:
        con.close()
        return False
    loot, old_cost = row
    new_cost = old_cost if cost is None else float(cost)
    con.execute("UPDATE sessions SET name=?, loadout=?, mode=?, cost=?, return_pct=?, notes=? WHERE id=?",
                (name or None, loadout or "", mode, round(new_cost, 4),
                 round((loot or 0) / new_cost * 100, 2) if new_cost else 0, notes or None, sid))
    con.commit()
    con.close()
    return True


def session_delete(sid, remove_inventory=True):
    """Session loeschen; optional ihren Loot wieder aus dem Inventar abziehen (nie unter 0)."""
    con = db_init()
    if remove_inventory:
        for item, qty, val in con.execute("SELECT item, qty, value FROM loot WHERE session_id=?", (sid,)).fetchall():
            con.execute("UPDATE inventory SET qty=MAX(0, qty-?), tt=MAX(0, tt-?) WHERE item=?", (qty, val, item))
    con.execute("DELETE FROM loot WHERE session_id=?", (sid,))
    con.execute("DELETE FROM sessions WHERE id=?", (sid,))
    con.commit()
    con.close()


def log_local_hm(ts):
    """chat.log-Zeit (UTC) -> lokale Uhrzeit HH:MM."""
    try:
        from datetime import timezone
        return datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).astimezone().strftime("%H:%M")
    except (TypeError, ValueError):
        return (ts or "")[11:16]


# ----------------------------------------------------------------- Mob-Datenbank (Kills, Drops, Skills je Mob)
def mob_db():
    con = db_init()
    con.executescript("""
        CREATE TABLE IF NOT EXISTS mob_kills(
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, session TEXT, mob TEXT, level INTEGER,
            loot_tt REAL, loot_mu REAL, cost REAL, skill REAL, src TEXT);
        CREATE TABLE IF NOT EXISTS mob_loot(kill_id INTEGER, item TEXT, qty REAL, tt REAL);
        CREATE TABLE IF NOT EXISTS mob_skill(kill_id INTEGER, skill TEXT, amount REAL);
        CREATE INDEX IF NOT EXISTS mob_skill_kill ON mob_skill(kill_id);
        CREATE INDEX IF NOT EXISTS mob_loot_kill ON mob_loot(kill_id);
    """)
    return con


def mob_kill_add(k):
    con = mob_db()
    cur = con.execute("INSERT INTO mob_kills(ts,session,mob,level,loot_tt,loot_mu,cost,skill,src) "
                      "VALUES(?,?,?,?,?,?,?,?,?)",
                      (k["ts"], k["session"], k["mob"], k.get("level"), round(k["tt"], 4), round(k["mu"], 4),
                       round(k["cost"], 4), round(k["skill"], 4), k.get("src")))
    kid = cur.lastrowid
    agg = {}
    for it, q, v in k["items"]:
        a = agg.setdefault(it, [0.0, 0.0])
        a[0] += q
        a[1] += v
    con.executemany("INSERT INTO mob_loot VALUES(?,?,?,?)",
                    [(kid, it, round(a[0], 4), round(a[1], 4)) for it, a in agg.items()])
    con.executemany("INSERT INTO mob_skill VALUES(?,?,?)",
                    [(kid, sk, round(v, 5)) for sk, v in (k.get("skills") or {}).items() if v > 0])
    con.commit()
    con.close()
    return kid


def mob_stats():
    con = mob_db()
    rows = con.execute("SELECT mob, COUNT(*), SUM(loot_tt), SUM(loot_mu), SUM(cost), SUM(skill), MAX(ts), "
                       "MAX(loot_tt) FROM mob_kills GROUP BY mob ORDER BY COUNT(*) DESC").fetchall()
    con.close()
    return rows


def mob_drops(mob):
    """Drop-Tabelle: Item, Kills mit Drop, Summe Menge, Summe TT, Kills gesamt."""
    con = mob_db()
    n = con.execute("SELECT COUNT(*) FROM mob_kills WHERE mob=?", (mob,)).fetchone()[0]
    rows = con.execute("SELECT l.item, COUNT(DISTINCT l.kill_id), SUM(l.qty), SUM(l.tt) FROM mob_loot l "
                       "JOIN mob_kills k ON k.id=l.kill_id WHERE k.mob=? GROUP BY l.item "
                       "ORDER BY COUNT(DISTINCT l.kill_id) DESC", (mob,)).fetchall()
    con.close()
    return n, rows


def mob_skills(mob):
    """Skill-Zuwachs je Skill fuer einen Mob -> [(skill, summe)]."""
    con = mob_db()
    rows = con.execute("SELECT s.skill, SUM(s.amount) FROM mob_skill s JOIN mob_kills k ON k.id=s.kill_id "
                       "WHERE k.mob=? GROUP BY s.skill ORDER BY SUM(s.amount) DESC", (mob,)).fetchall()
    con.close()
    return rows


def mob_rename(old, new, kill_ids=None):
    con = mob_db()
    if kill_ids:
        con.executemany("UPDATE mob_kills SET mob=? WHERE id=?", [(new, i) for i in kill_ids])
    else:
        con.execute("UPDATE mob_kills SET mob=? WHERE mob=?", (new, old))
    con.commit()
    con.close()


def mob_delete(mob):
    con = mob_db()
    ids = [r[0] for r in con.execute("SELECT id FROM mob_kills WHERE mob=?", (mob,))]
    con.executemany("DELETE FROM mob_loot WHERE kill_id=?", [(i,) for i in ids])
    con.execute("DELETE FROM mob_kills WHERE mob=?", (mob,))
    con.commit()
    con.close()


def mob_names_from_log(path, limit_bytes=60_000_000):
    """Kreatur-Namen (mit Reifegrad, z. B. 'Feffox Young') aus Globals im chat.log sammeln."""
    names = Counter()
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - limit_bytes))
            for raw in f:
                if b"killed a creature (" in raw:
                    m = re.search(rb"killed a creature \((.+?)\)", raw)
                    if m:
                        names[m.group(1).decode("utf-8", "replace").strip()] += 1
    except OSError:
        pass
    return names


MOB_MATURITY = {"hatchling", "puny", "young", "mature", "old", "provider", "guardian", "dominant", "alpha",
                "prowler", "stalker", "elder", "leader", "weak", "strong", "fledgling", "juvenile", "adolescent",
                "adult", "gen", "guard", "drone", "soldier", "worker", "warrior", "queen", "king", "boss", "scout"}


def mob_name_plausible(name):
    """Sieht wie ein Kreatur-Name aus? (1-4 Woerter, nur Buchstaben, letztes Wort = Reifegrad)"""
    ws = name.split(" ")
    if not (2 <= len(ws) <= 4):
        return False
    if any(not re.fullmatch(r"[A-Za-z][A-Za-z'\-]*", w) or len(w) < 2 for w in ws):
        return False
    if max(len(w) for w in ws) < 5:
        return False
    if re.search(r"concentration|lost|received|gained|mission|attack|damage|healed", name, re.I):
        return False
    return ws[-1].lower() in MOB_MATURITY


NAMEPLATE_RE = re.compile(r"^\W*L\s?([0-9OoIl|]{1,3})\s+([A-Za-z][A-Za-z' .:\-]{2,48})")


def parse_nameplates(lines, rect, known=()):
    """Namensschilder 'L0 Sabakuma Hatchling' auf dem Bildschirm -> [(name, level, abstand_zur_mitte)].
    Namen werden auf bekannte Kreaturen (Globals-Liste) eingerastet."""
    import difflib
    out = []
    cx = (rect[0] + rect[2]) / 2 if rect else 960
    cy = (rect[1] + rect[3]) / 2 if rect else 540
    kl = {k.lower(): k for k in known}
    for x, y, w, h, txt in lines:
        m = NAMEPLATE_RE.match(txt)
        if not m:
            continue
        lv = m.group(1).translate(str.maketrans("OoIl|", "00111"))
        raw = re.sub(r"[^A-Za-z' \-]+", "", m.group(2)).strip()
        raw = re.sub(r"\s+", " ", raw)
        if len(raw) < 3:
            continue
        name = None
        low = raw.lower()
        if low in kl:
            name = kl[low]
        else:
            # bekannter Name + angeklebte Spiel-Ansage ("...Hatchlingconcentration was lost")
            head = [k for k in kl if low.startswith(k) and len(k) >= 6]
            if head:
                name = kl[max(head, key=len)]
            else:
                pref = [k for k in kl if k.startswith(low) and len(low) >= 6]
                if len(pref) == 1:
                    name = kl[pref[0]]
                else:
                    cm = difflib.get_close_matches(low, list(kl), 1, 0.78)
                    if cm:
                        name = kl[cm[0]]
        if not name:
            low = re.split(r"concentration|was lost|you |mission|received|gained|healed|damage|attack", low)[0]
            cand = " ".join(w_.capitalize() for w_ in low.strip(" -'").split(" "))
            if not mob_name_plausible(cand):
                continue
            name = cand
        d = math.hypot(x + w / 2 - cx, y + h / 2 - cy)
        try:
            lvl = int(lv)
        except ValueError:
            lvl = None
        out.append((name, lvl, d))
    out.sort(key=lambda r: r[2])
    return out


def session_loot_set(sid, item, qty, tt, prices=None):
    """Loot einer gespeicherten Session aendern/hinzufuegen (qty <= 0 = entfernen).
    Inventar wird um die Differenz angepasst; Loot TT, Marktwert und Return neu berechnet."""
    con = db_init()
    old = con.execute("SELECT qty, value FROM loot WHERE session_id=? AND item=?", (sid, item)).fetchone()
    oq, ov = (old or (0.0, 0.0))
    con.execute("DELETE FROM loot WHERE session_id=? AND item=?", (sid, item))
    qty, tt = float(qty or 0), float(tt or 0)
    if qty > 0 or tt > 0:
        con.execute("INSERT INTO loot VALUES(?,?,?,?)", (sid, item, qty, round(tt, 4)))
    dq, dv = qty - (oq or 0), tt - (ov or 0)
    if dq or dv:
        con.execute("INSERT INTO inventory(item,qty,tt,mu_pct) VALUES(?,0,0,100) ON CONFLICT(item) DO NOTHING",
                    (item,))
        con.execute("UPDATE inventory SET qty=MAX(0, qty+?), tt=MAX(0, tt+?) WHERE item=?", (dq, dv, item))
    rows = con.execute("SELECT item, qty, value FROM loot WHERE session_id=?", (sid,)).fetchall()
    loot = sum(v or 0 for _i, _q, v in rows)
    mu = sum(est_value(i, q or 0, v or 0, prices) for i, q, v in rows) if prices is not None else None
    cost = (con.execute("SELECT cost FROM sessions WHERE id=?", (sid,)).fetchone() or (0,))[0] or 0
    con.execute("UPDATE sessions SET loot=?, loot_mu=COALESCE(?, loot_mu), return_pct=? WHERE id=?",
                (round(loot, 4), round(mu, 4) if mu is not None else None,
                 round(loot / cost * 100, 2) if cost else 0, sid))
    con.commit()
    con.close()


def session_loot_all(sid):
    con = db_init()
    rows = con.execute("SELECT item, qty, value FROM loot WHERE session_id=? ORDER BY value DESC", (sid,)).fetchall()
    con.close()
    return rows


def session_loot(sid, n=10):
    con = db_init()
    rows = con.execute("SELECT item, qty, value FROM loot WHERE session_id=? ORDER BY value DESC LIMIT ?",
                       (sid, n)).fetchall()
    con.close()
    return rows


def skills_aggregate():
    """Skill-Zuwachs ueber alle gespeicherten Sessions."""
    agg = {}
    for r in sessions_all():
        if r.get("is_segment"):
            continue
        sm = r["summary"]
        for kind in ("skills", "attributes"):
            for k, v in (sm.get(kind) or {}).items():
                a = agg.setdefault(k, {"gain": 0.0, "sessions": 0, "last": "", "attr": kind == "attributes"})
                a["gain"] += v
                a["sessions"] += 1
                a["last"] = max(a["last"], r.get("started") or "")
    return agg


def loadout_performance(live=None, los=None):
    """Ergebnis je Loadout -> [(loadout, modus, sessions, sekunden, aktionen, kosten, loot_tt, loot_mu)].
    Sessions mit Loadout-Wechsel werden nach der Aufteilung je Loadout (by_loadout) verteilt, nicht alles
    dem zuletzt benutzten Loadout zugeschrieben. live = laufende Session (wird mitgezaehlt)."""
    con = db_init()
    con.row_factory = sqlite3.Row
    rows = [dict(r) for r in con.execute("SELECT * FROM sessions WHERE COALESCE(is_segment,0)=0")]
    con.close()
    agg = {}

    def add(lo, mode, secs, acts, cost, tt, mu, sid):
        a = agg.setdefault((lo or "(ohne)", mode), [set(), 0.0, 0, 0.0, 0.0, 0.0])
        a[0].add(sid)
        a[1] += secs
        a[2] += acts
        a[3] += cost
        a[4] += tt
        a[5] += mu

    def split(sid, mode, dur, tot_cost, tot_tt, tot_mu, last_lo, by, spans, acts_all):
        by = {k: v for k, v in (by or {}).items() if (v.get("actions") or v.get("cost") or v.get("loot"))}
        if not by:
            add(last_lo, mode, dur, acts_all, tot_cost, tot_tt, tot_mu, sid)
            return
        # Zeit je Loadout aus den Wechselzeitpunkten
        secs = {}
        sp = sorted(spans or [], key=lambda x: x[0])
        for i, (t0, nm) in enumerate(sp):
            t1 = sp[i + 1][0] if i + 1 < len(sp) else dur
            secs[nm] = secs.get(nm, 0.0) + max(0.0, min(t1, dur) - t0)
        cost_by = sum(v.get("cost", 0) for v in by.values()) or 0.0
        mu_by = sum(v.get("loot", 0) for v in by.values()) or 0.0
        ttf = (tot_tt / tot_mu) if tot_mu else 1.0
        rest_cost = max(0.0, tot_cost - cost_by)       # Ruestung/Heilung etc. anteilig
        for k, v in by.items():
            share = (v.get("cost", 0) / cost_by) if cost_by else 1.0 / len(by)
            lo_mode = (los or {}).get(k, {}).get("mode", mode)
            mu_k = v.get("loot", 0) if mu_by else tot_mu * share
            add(k, lo_mode, secs.get(k, dur * share), v.get("actions", 0), v.get("cost", 0) + rest_cost * share,
                mu_k * ttf, mu_k, sid)

    for r in rows:
        try:
            sm = json.loads(r.get("summary") or "{}")
        except json.JSONDecodeError:
            sm = {}
        loot = r.get("loot") or 0
        mu = r.get("loot_mu") if r.get("loot_mu") is not None else loot
        split(r["id"], r.get("mode"), r.get("duration_s") or 0, r.get("cost") or 0, loot, mu,
              r.get("loadout"), sm.get("by_loadout"), sm.get("loadout_spans"), r.get("actions") or 0)
    if live is not None and live.ended is None:
        mu_l = sum(v.get("loot", 0) for v in live.by_loadout.values()) or live.loot_total
        split("live", live.mode, live.elapsed, live.cost, live.loot_total, mu_l, live.loadout,
              live.by_loadout, live.loadout_spans, live.actions)
    out = [(lo, mode, len(a[0]), a[1], a[2], a[3], a[4], a[5]) for (lo, mode), a in agg.items()]
    out.sort(key=lambda r: -r[3])
    return out


def db_history(limit=50):
    con = db_init()
    rows = con.execute(
        "SELECT id,mode,COALESCE(loadout,''),started,duration_s,actions,cost,loot,return_pct,globals,hofs "
        "FROM sessions ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    con.close()
    return rows


# ----------------------------------------------------------------- Loadouts
# Kosten pro Benutzung (PED) = (Decay in PEC + Ammo-Burn / 100) / 100 + Extra in PED
# Ammo-Burn = Anzahl Ammo-Einheiten pro Schuss (1 Einheit = 0.01 PEC)
SLOTS = {
    "Waffe": "weapons",
    "Amp": "weapon-attachments",
    "Scope/Sight": "weapon-attachments",
    "Finder": "finders",
    "Finder-Amp": "finder-amplifiers",
    "Extraktor": "excavators",
    "Heilung": "healing-tools",
    "Rüstung (pro Treffer)": "",
    "Angelrute": "",
    "Blank": "",
    "Rolle (Reel)": "",
    "Schnur": "",
    "Lure/Köder": "",
    "Sonstiges": "",
}
HEAL_SLOT = "Heilung"
ARMOR_SLOT = "Rüstung (pro Treffer)"


def item_cost_ped(it):
    """Kosten pro Nutzung in PED: Decay x Kauf-Markup (bei (L)-Items zahlst du den MU mit) + Munition + Extra."""
    mu = float(it.get("mu_pct", 100) or 100) / 100
    return (float(it.get("decay_pec", 0) or 0) * mu + float(it.get("ammo_burn", 0) or 0) / 100) / 100 \
        + float(it.get("extra_ped", 0) or 0)


EXTRACT_SLOT = "Extraktor"


def loadout_costs(lo):
    """-> (Kosten pro Aktion, pro Heilung, pro erlittenem Treffer) in PED.
    Der Extraktor zaehlt NICHT pro Drop, sondern pro Abbau (siehe loadout_extract_cost)."""
    items = lo.get("items", [])
    heal = sum(item_cost_ped(i) for i in items if i.get("slot") == HEAL_SLOT)
    armor = sum(item_cost_ped(i) for i in items if i.get("slot") == ARMOR_SLOT)
    action = sum(item_cost_ped(i) for i in items if i.get("slot") not in (HEAL_SLOT, ARMOR_SLOT, EXTRACT_SLOT)
                 and not (lo.get("mode") == "Mining" and "survey probe" in (i.get("name") or "").lower()))
    return action, heal, armor


def finder_probe_base(lo, nexus=None):
    """Sonden pro Drop bei Enmatter-Suche fuer den Finder im Loadout (Nexus 'Ammo Burn', z. B. F-101 = 10).
    Erz braucht das Doppelte, beides zusammen das Dreifache."""
    for it in (lo or {}).get("items", []):
        if it.get("slot") != "Finder":
            continue
        if it.get("probes"):
            return max(1, int(float(it["probes"])))
        rows = None
        if nexus is not None:
            rows = nexus.cats.get("finders")
            if rows is None:
                try:
                    rows, _ = nexus._read("cat_finders", 1e9)
                    if rows:
                        nexus.cats["finders"] = rows
                except Exception:
                    rows = None
        nm = (it.get("name") or "").strip().lower()
        for r in rows or []:
            if (r.get("Name") or "").strip().lower() == nm:
                try:
                    b = float(((r.get("Properties") or {}).get("Economy") or {}).get("AmmoBurn") or 0)
                except (TypeError, ValueError):
                    b = 0
                if b > 0:
                    return int(b)
    return 1


def probes_map_for(lo, nexus=None):
    b = finder_probe_base(lo, nexus)
    return {"Enmatter": b, "Erz": 2 * b, "Beides": 3 * b}


def loadout_extract_cost(lo):
    """Kosten pro Abbau-Vorgang (jede Ausbeute aus einem Claim) in PED."""
    return sum(item_cost_ped(i) for i in (lo or {}).get("items", []) if i.get("slot") == EXTRACT_SLOT)


def load_loadouts():
    if LOADOUT_PATH.exists():
        try:
            return json.loads(LOADOUT_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass
    return {}


def save_loadouts(los):
    LOADOUT_PATH.write_text(json.dumps(los, indent=2, ensure_ascii=False), encoding="utf-8")


# ----------------------------------------------------------------- Datenbank-API
class ItemDB:
    """Oeffentliche, lesende REST-API von Entropia Central (ohne Login)."""

    def __init__(self, base):
        self.base = base.rstrip("/")
        try:
            self.cache = json.loads(ITEM_CACHE_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            self.cache = {}

    def _cache_put(self, category, row):
        d, a = self.extract_costs(row)
        self.cache.setdefault(category, {})[self.name_of(row)] = {"decay_pec": d, "ammo_burn": a}
        try:
            ITEM_CACHE_PATH.write_text(json.dumps(self.cache, indent=1, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

    def cached_search(self, category, text):
        t = text.lower()
        return [{"name": n, "decay": v["decay_pec"], "ammo": v["ammo_burn"], "_cached": True}
                for n, v in self.cache.get(category, {}).items() if t in n.lower()]

    def selftest(self):
        """Prueft die Verbindung und speichert eine Beispielantwort (zur Fehlersuche)."""
        try:
            raw = self._get("weapons", {"search": "Opalo", "pageSize": 2})
            rows = self._rows(raw)
            detail = self.detail("weapons", rows[0]) if rows else None
            API_TEST_PATH.write_text(json.dumps({"list": raw, "detail": detail}, indent=1,
                                                ensure_ascii=False)[:60000], encoding="utf-8")
            if not rows:
                return False, "Datenbank: Antwort ohne Treffer"
            d, a = self.extract_costs(detail or rows[0])
            if d is None:
                return False, "Datenbank erreichbar, Decay-Feld unbekannt"
            return True, f"Datenbank OK (Test: Decay {d}, Ammo {a})"
        except Exception as e:
            try:
                API_TEST_PATH.write_text(json.dumps({"error": repr(e)}), encoding="utf-8")
            except OSError:
                pass
            return False, f"Datenbank offline ({type(e).__name__}) – Werte von Hand/Cache"

    def _get(self, path, params=None):
        url = f"{self.base}/{path.lstrip('/')}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"User-Agent": "EntropiaTracker/0.2",
                                                   "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read().decode("utf-8"))

    @staticmethod
    def _rows(data):
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for k in ("items", "Items", "data", "Data", "results", "Results", "rows", "Rows"):
                if isinstance(data.get(k), list):
                    return data[k]
            for v in data.values():
                if isinstance(v, list) and v and isinstance(v[0], dict):
                    return v
        return []

    @staticmethod
    def name_of(row):
        for k in ("name", "Name", "title", "Title"):
            if row.get(k):
                return str(row[k])
        return "?"

    @staticmethod
    def slug_of(row):
        for k in ("slug", "Slug", "urlName", "UrlName"):
            if row.get(k):
                return str(row[k])
        return re.sub(r"[^a-z0-9]+", "-", ItemDB.name_of(row).lower()).strip("-")

    @staticmethod
    def _norm(t):
        return re.sub(r"[^a-z0-9]+", " ", t.lower()).strip()

    def search(self, category, text):
        """Tolerante Suche: erst ganzer Text, sonst einzelne Woerter; Treffer muessen alle Woerter enthalten."""
        rows = self._rows(self._get(category, {"search": text, "pageSize": 50}))
        if rows:
            return rows
        tokens = [t for t in self._norm(text).split() if len(t) >= 2]
        seen, found = set(), []
        for tok in sorted(tokens, key=len, reverse=True)[:3]:
            for r in self._rows(self._get(category, {"search": tok, "pageSize": 50})):
                n = self.name_of(r)
                if n not in seen:
                    seen.add(n)
                    found.append(r)
        nt = [t for t in tokens]
        strict = [r for r in found if all(t in self._norm(self.name_of(r)) for t in nt)]
        return strict or found

    def detail(self, category, row):
        try:
            d = self._get(f"{category}/{urllib.parse.quote(self.slug_of(row))}")
            if isinstance(d, dict):
                merged = dict(row)
                merged.update(d)
                return merged
        except Exception:
            pass
        return row

    @staticmethod
    def _flat(obj, prefix=""):
        out = {}
        if isinstance(obj, dict):
            for k, v in obj.items():
                out.update(ItemDB._flat(v, f"{prefix}{k}."))
        elif isinstance(obj, (int, float)) and not isinstance(obj, bool):
            out[prefix.rstrip(".").lower()] = float(obj)
        elif isinstance(obj, str):
            try:
                out[prefix.rstrip(".").lower()] = float(obj.replace(",", "."))
            except ValueError:
                pass
        return out

    @staticmethod
    def extract_costs(row):
        """Sucht Decay (PEC) und Ammo-Burn heraus, egal wie die Felder genau heissen."""
        f = ItemDB._flat(row)
        decay = next((v for k, v in f.items() if k.split(".")[-1] in ("decay", "decaypec", "decay_pec")), None)
        if decay is None:
            decay = next((v for k, v in f.items() if "decay" in k and "max" not in k), None)
        ammo = next((v for k, v in f.items()
                     if k.split(".")[-1] in ("ammo", "ammoburn", "ammo_burn", "ammoused", "ammouse")), None)
        if ammo is None:
            ammo = next((v for k, v in f.items() if "ammo" in k and "pec" not in k and "type" not in k), None)
        if ammo is None:  # nur 'Ammo (PEC)' vorhanden -> in Einheiten umrechnen
            pec = next((v for k, v in f.items() if "ammo" in k and "pec" in k), None)
            ammo = pec * 100 if pec is not None else None
        return decay, ammo


# ----------------------------------------------------------------- Entropia Nexus
class NexusDB:
    """Item-Katalog und Marktpreise (Markup) von Entropia Nexus, lokal zwischengespeichert.
    Katalog: https://api.entropianexus.com/{items|weapons|finders|...}
    Preise:  https://entropianexus.com/api/market/prices/snapshots/latest?all=true"""

    API = "https://api.entropianexus.com"
    PRICES = "https://entropianexus.com/api/market/prices/snapshots/latest?all=true"
    SLOT_CATS = {"Waffe": ["weapons"], "Amp": ["weaponamplifiers"],
                 "Scope/Sight": ["weaponvisionattachments", "absorbers"],
                 "Finder": ["finders"], "Finder-Amp": ["finderamplifiers"], "Extraktor": ["excavators"],
                 "Heilung": ["medicaltools"], "Sonstiges": ["misctools"],
                 "Angelrute": ["fishingrods"], "Blank": ["fishingblanks"], "Rolle (Reel)": ["fishingreels"],
                 "Schnur": ["fishinglines"], "Lure/Köder": ["fishinglures"]}

    def __init__(self):
        NEXUS_DIR.mkdir(exist_ok=True)
        self.names = {}      # name.lower() -> ItemId
        self.markups = {}    # ItemId -> {markup_1d, markup_7d, markup_30d, ...}
        self.cats = {}       # category -> [rohdaten]
        self.status = "Nexus: nicht geladen"
        self._load_cache()

    # -- Cache
    def _cache(self, name):
        return NEXUS_DIR / f"{name}.json"

    def _read(self, name, max_age_h):
        f = self._cache(name)
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            fresh = (time.time() - d.get("fetched", 0)) < max_age_h * 3600
            return d.get("data"), fresh
        except (OSError, json.JSONDecodeError):
            return None, False

    def _write(self, name, data):
        try:
            self._cache(name).write_text(json.dumps({"fetched": time.time(), "data": data}),
                                         encoding="utf-8")
        except OSError:
            pass

    def _load_cache(self):
        names, _ = self._read("names", 1e9)
        prices, _ = self._read("prices", 1e9)
        if names:
            self.names = names
        if prices:
            self.markups = {int(k): v for k, v in prices.items()}
        if self.names or self.markups:
            self.status = f"Nexus: {len(self.names)} Items, {len(self.markups)} Preise (Cache)"

    # -- Netz
    @staticmethod
    def _get(url):
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 EntropiaTracker/0.3",
                                                   "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode("utf-8"))

    @staticmethod
    def _rows(data):
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for k in ("items", "Items", "data", "Data", "results", "snapshots", "prices"):
                if isinstance(data.get(k), list):
                    return data[k]
            vals = list(data.values())
            if vals and all(isinstance(v, dict) for v in vals):
                return vals
        return []

    @staticmethod
    def _id(row):
        for k in ("ItemId", "itemId", "item_id", "item", "Id", "id"):
            v = row.get(k)
            if isinstance(v, (int, float)) or (isinstance(v, str) and v.isdigit()):
                return int(v)
        return None

    @staticmethod
    def _name(row):
        for k in ("Name", "name", "item_name", "itemName"):
            if row.get(k):
                return str(row[k])
        return None

    def sync(self, force=False):
        """Laedt Namen (7 Tage gueltig) und Preise (12 h gueltig). Gibt Statustext zurueck."""
        msgs = []
        _, fresh = self._read("names", 24 * 7)
        if force or not fresh or not self.names:
            try:
                rows = self._rows(self._get(f"{self.API}/items"))
                names = {}
                for r in rows:
                    n, i = self._name(r), self._id(r)
                    if n and i is not None:
                        names[n.lower()] = i
                if names:
                    self.names = names
                    self._write("names", names)
                msgs.append(f"{len(names)} Items")
            except Exception as e:
                msgs.append(f"Items-Fehler {type(e).__name__}")
        _, fresh = self._read("prices", 12)
        if force or not fresh or not self.markups:
            try:
                rows = self._rows(self._get(self.PRICES))
                mk = {}
                for r in rows:
                    i = self._id(r)
                    if i is None or int(r.get("tier", 0) or 0) != 0:
                        continue
                    mk[i] = {k: r.get(k) for k in ("markup_1d", "markup_7d", "markup_30d",
                                                     "markup_365d", "markup_3650d", "confidence")}
                if mk:
                    self.markups = mk
                    self._write("prices", {str(k): v for k, v in mk.items()})
                msgs.append(f"{len(mk)} Preise")
            except Exception as e:
                msgs.append(f"Preis-Fehler {type(e).__name__}")
        self.status = "Nexus: " + (", ".join(msgs) if msgs else
                                   f"{len(self.names)} Items, {len(self.markups)} Preise (aktuell)")
        return self.status

    def markup(self, item, window="markup_30d"):
        """Markup in % fuer ein Item (Fallback auf laengere Zeitraeume), sonst None."""
        i = self.names.get(item.lower())
        m = self.markups.get(i) if i is not None else None
        if not m:
            return None
        order = [window] + [k for k in ("markup_30d", "markup_7d", "markup_365d", "markup_3650d",
                                        "markup_1d") if k != window]
        try:
            conf = float(m.get("confidence") or 0)
        except (TypeError, ValueError):
            conf = 0.0
        if conf < 0.9:   # wenig Handel -> kurzfristiger Wert unzuverlaessig, Jahreswert zuerst
            order = ["markup_365d", "markup_3650d"] + [k for k in order if k not in ("markup_365d", "markup_3650d")]
        for k in order:
            try:
                v = float(m.get(k))   # Nexus liefert die Werte als Text, z. B. "100.8300"
            except (TypeError, ValueError):
                continue
            if v > 0:
                return v
        return None

    def category(self, cat):
        data, fresh = self._read(f"cat_{cat}", 24 * 7)
        if data is None or not fresh:
            try:
                data = self._rows(self._get(f"{self.API}/{cat}"))
                self._write(f"cat_{cat}", data)
            except Exception:
                if data is None:
                    raise
        self.cats[cat] = data
        return data

    def search(self, slot, text):
        """Lokale, tolerante Suche in den Nexus-Kategorien des Slots."""
        cats = self.SLOT_CATS.get(slot, [])
        toks = [t for t in re.sub(r"[^a-z0-9]+", " ", text.lower()).split() if t]
        out = []
        for c in cats:
            try:
                rows = self.cats.get(c) or self.category(c)
            except Exception:
                continue
            for r in rows:
                n = self._name(r) or ""
                nn = re.sub(r"[^a-z0-9]+", " ", n.lower())
                if toks and all(t in nn for t in toks):
                    out.append(r)
        out.sort(key=lambda r: len(self._name(r) or ""))
        return out[:60]


class PriceBook:
    """Bewertung eines Items: eigener Preis > eigenes MU% > fester Preis (z. B. Sweat) > Nexus > Basis."""

    def __init__(self, inv_map, nexus, cfg):
        self.inv = inv_map          # item -> (mu, unit, mu_user)
        self.nexus = nexus
        self.cfg = cfg

    def resolve(self, item):
        mu, unit, mu_user, *rest = self.inv.get(item, (100.0, None, 0, None))
        if unit:
            return 100.0, unit, "eigener Preis"
        if rest and rest[0] is not None:
            return 100.0, None, f"TT + {rest[0]:g} PED"
        zt = (self.cfg.get("zero_tt_prices_per_k") or {}).get(item)
        if zt:  # fester Preis pro 1000
            return 100.0, zt / 1000, "Einstellung"
        base = (self.cfg.get("zero_tt_base_per_unit") or {}).get(item)
        if base:  # Items ohne TT (Sweat): Basiswert pro Stueck + MU%
            m = mu if mu_user else 100.0
            return m, base * m / 100, "Basis/Stk + " + ("eigenes MU" if mu_user else "MU 100%")
        if mu_user:
            return mu, None, "eigenes MU"
        am = (self.cfg.get("auction_mu") or {}).get(item)
        if am:
            return float(am[0]), None, f"Spiel {am[1]}"
        if self.cfg.get("use_nexus_markup", True) and self.nexus:
            m = self.nexus.markup(item, self.cfg.get("markup_window", "markup_30d"))
            if m:
                return m, None, "Nexus"
        return float(self.cfg.get("base_markup_pct", 100.0)), None, "Basis"

    def get(self, item, default=None):
        mu, unit, _ = self.resolve(item)
        return mu, unit

    def plus(self, item):
        v = self.inv.get(item)
        return v[3] if v and len(v) > 3 and not v[1] else None

    def value(self, item, qty, tt):
        """Marktwert: Stueckpreis > TT + Aufschlag/Stk > TT * MU%."""
        mu, unit, _ = self.resolve(item)
        if unit:
            return qty * unit
        p = self.plus(item)
        if p is not None:
            return tt + qty * p
        return tt * (mu if mu is not None else 100.0) / 100

# ----------------------------------------------------------------- Hotkey (Windows)
VK_CODES = {f"F{i}": 0x6F + i for i in range(1, 13)}


def foreground_is_game():
    """True, wenn das Fenster vorne wirklich das Spiel (entropia.exe) ist - nicht z. B. ein Browser-Tab
    mit 'Entropia' im Titel."""
    if os.name != "nt":
        return False
    try:
        import ctypes.wintypes as wt_
        u_ = ctypes.windll.user32
        k_ = ctypes.windll.kernel32
        hw = u_.GetForegroundWindow()
        pid = wt_.DWORD()
        u_.GetWindowThreadProcessId(hw, ctypes.byref(pid))
        h = k_.OpenProcess(0x1000, False, pid.value)   # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            buf = ctypes.create_unicode_buffer(520)
            n = wt_.DWORD(519)
            ok = k_.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n))
        finally:
            k_.CloseHandle(h)
        return bool(ok) and os.path.basename(buf.value).lower() == "entropia.exe"
    except Exception:
        return False


class SurveyKeyWatcher(threading.Thread):
    """Zaehlt Drops ueber die Such-Taste (Standard E), solange das Spielfenster vorne ist.
    Liest nur den Tastenzustand (wie ein Hotkey) - kein Zugriff aufs Spiel."""

    def __init__(self, cfg, out_q):
        super().__init__(daemon=True)
        self.cfg = cfg
        self.q = out_q

    def run(self):
        if os.name != "nt":
            return
        user32 = ctypes.windll.user32
        buf = ctypes.create_unicode_buffer(256)
        down = False
        last = 0.0
        while True:
            time.sleep(0.03)
            if not self.cfg.get("survey_key_count", True):
                time.sleep(0.5)
                continue
            key = str(self.cfg.get("survey_key", "E") or "E").upper()
            vk = VK_CODES.get(key) or (ord(key) if len(key) == 1 else 0)
            if not vk:
                time.sleep(1)
                continue
            pressed = bool(user32.GetAsyncKeyState(vk) & 0x8000)
            if pressed and not down:
                if foreground_is_game() and \
                        time.time() - last >= float(self.cfg.get("survey_min_interval", 6)):
                    last = time.time()
                    self.q.put(("survey_key", 1))
            down = pressed


class GlobalHotkey(threading.Thread):
    """Systemweiter Hotkey (z. B. F9 = +1 Aktion). Zaehlt nur im Tracker, sendet nichts ans Spiel."""

    def __init__(self, key, out_q, event="hotkey"):
        super().__init__(daemon=True)
        self.vk = VK_CODES.get(key.upper())
        self.key = key
        self.q = out_q
        self.event = event

    def run(self):
        if os.name != "nt" or not self.vk:
            return
        user32 = ctypes.windll.user32
        if not user32.RegisterHotKey(None, 1, 0x4000, self.vk):  # MOD_NOREPEAT
            self.q.put(("status", f"Hotkey {self.key} belegt"))
            return
        import ctypes.wintypes as wt
        msg = wt.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
            if msg.message == 0x0312:  # WM_HOTKEY
                self.q.put((self.event, 1))


# ----------------------------------------------------------------- Angeln: Fischdaten + Spielzeit
# Quelle: Entropia Central Fisch-Wiki (Name|Planeten|Gewaesser|Seltenheit|Zeitfenster|Min. Koeder-Tiefe|Staerke|Groesse)
FISH_RAW = """Abyssal Salmon|Next Island|Sea Shore, Deep Ocean|0.15|04:48-14:24|20|30|65
Adult Drainwater Bass|Calypso, ARIS, Next Island, Rocktropia, Secret Island, Hell|River|0.40|00:00-24:00|5|25|30
Adult Longtooth|Calypso, Rocktropia, Secret Island|Lake|0.20|00:00-24:00|10|25|40
Adult Saltscale Sturgeon|Calypso|Sea Shore|0.05|12:00-19:12|30|30|60
Adult Siltswimmer|Calypso|River|0.25|04:48-14:24|5|30|45
Ancient Calypso Sturgeon|Calypso|Lake|0.03|02:24-09:36|20|55|70
Ancient Crystal Grouper|Calypso|Lake|0.02|07:12-19:12|20|55|90
Ancient Lumiscale Bass|Calypso|Sea Shore|0.10|00:00-24:00|20|40|75
Atlantian Sturgeon|Calypso|Lake|0.10|02:24-09:36|5|25|35
Atlantis Cod|Calypso|Deep Ocean|0.05|00:00-24:00|50|45|85
Bloodscale Hunter|Next Island|Lake|0.10|20:24-03:36|15|20|75
Blue Snapper|Calypso, ARIS, Next Island, Rocktropia, Secret Island|Sea Shore|0.75|00:00-24:00|0|4|8
Bluescale Carp|Calypso|Lake|0.25|00:00-24:00|5|5|25
Brightspear Swordfish|Calypso|Sea Shore|0.00|04:48-16:48|40|65|80
Calypso Smallmouth|Calypso|River|0.60|00:00-24:00|0|4|8
Calypso Sturgeon|Calypso|Lake|0.05|02:24-09:36|10|30|50
Calypso Swordfish|Calypso|Sea Shore|0.08|04:48-16:48|20|40|50
Charybdis Catfish|Calypso|Lake|0.05|18:00-06:00|10|45|70
Charybdis Eel|Calypso|River|0.01|19:12-04:48|10|45|95
Chemscale Stalker|ARIS|Sea Shore|0.20|16:48-04:48|10|5|35
Chud's Snapper|Calypso|Deep Ocean|0.75|00:00-24:00|50|2|12
Coastal Hookmouth|Calypso|Sea Shore, Deep Ocean|0.40|00:00-24:00|30|25|30
Corinthian Lynxfish|Calypso|Lake|0.08|18:00-06:00|10|35|55
Crystal Grouper|Calypso|Lake|0.10|00:00-24:00|15|20|70
Deep Sea Catfish|Calypso|Deep Ocean|0.15|18:00-06:00|50|25|50
Deep Sea Swordfish|Calypso|Deep Ocean|0.05|00:00-12:00|75|35|70
Depthstalker Sturgeon|Rocktropia, Secret Island|Sea Shore, Deep Ocean|0.00|12:00-19:12|75|75|90
Drainwater Bassling|Any planet|River|1.00|00:00-24:00|0|1|1
Dullshine Floaty|Calypso, ARIS, Next Island, Rocktropia, Secret Island|Lake|0.60|00:00-24:00|0|2|5
Electroscale Longmouth|Calypso|Deep Ocean|0.10|06:00-18:00|50|30|55
Emberbelly Shortfin|ARIS|Deep Ocean|0.10|06:00-19:12|50|35|60
Emerald Carp|Calypso|Lake|0.12|00:00-06:00|10|35|35
Exscaleibur Swordfish|Calypso|Deep Ocean|0.00|21:36-09:36|80|95|100
Fencer of the Sea|ARIS|Sea Shore|0.00|19:12-07:12|40|80|90
Ghostfin Ringmouth|Next Island|River|0.35|16:48-04:48|5|25|30
Glimmerroe Sturgeon|Calypso|Sea Shore|0.10|12:00-19:12|20|30|45
Hadesscale Salmon|Calypso|Sea Shore, Deep Ocean|0.01|04:48-14:24|30|65|90
Half Moon Longmouth|Calypso|Sea Shore|0.40|00:00-24:00|15|15|25
Ironscale Pike|Calypso, ARIS|Lake|0.01|04:48-16:48|20|45|75
Jetfin Tuna|Next Island|Sea Shore, Deep Ocean|0.35|00:00-24:00|10|15|30
Jormungandr Eel|Calypso|Deep Ocean|0.00|21:36-02:24|50|75|90
Juvenile Calypso Sturgeon|Calypso|Lake|0.15|02:24-09:36|5|20|30
Juvenile Calypsocod|Calypso|Sea Shore|1.00|00:00-24:00|0|1|5
Juvenile Crystal Grouper|Calypso|Lake|0.40|00:00-24:00|0|5|15
Juvenile Largemouth|Calypso|River|0.60|00:00-24:00|5|10|14
Juvenile Predatorfish|Calypso|River|0.35|04:48-14:24|5|15|35
Juvenile Saltscale Sturgeon|Calypso|Sea Shore|0.15|12:00-19:12|15|20|35
Juvenile Siltswimmer|Calypso|River|0.60|04:48-14:24|0|10|20
Juvenile Spikefin Catfish|Calypso|Lake|0.20|18:00-06:00|0|15|20
Juvenile Striped Basil Bass|Calypso, Setesh|Lake|0.80|00:00-24:00|0|3|6
King Tigerfish|Calypso|Lake|0.01|18:00-06:00|20|70|75
Longwhisker Catfish|Calypso|Lake|0.08|18:00-06:00|10|45|65
Lumiscale Bass|Calypso|Sea Shore|0.40|06:00-19:12|10|20|25
Lurebane Striker|Calypso|Sea Shore, Deep Ocean|0.05|00:00-24:00|60|45|75
Midnight Jaguarfish|Calypso|Lake|0.00|21:36-02:24|20|90|100
Migrating Calypso Salmon|Calypso|Sea Shore|0.25|04:48-14:24|20|30|50
Monstrous Calypso Swordfish|Calypso|Sea Shore|0.00|14:24-02:24|40|70|85
Monstrous Diamondscale Sturgeon|Calypso|Lake|0.00|02:24-09:36|40|90|100
Mudstalking Lynxfish|Calypso|Lake|0.15|18:00-06:00|5|20|25
Mutated Atlantian Sturgeon|Calypso, Rocktropia, Secret Island|Lake|0.05|02:24-09:36|20|50|60
Mutated Blooddrinker|Rocktropia, Secret Island, Hell|Lake, River|0.35|16:48-04:48|5|5|20
Mutated Blue Snapper|Calypso, Rocktropia, Secret Island|Sea Shore|0.25|18:00-06:00|20|30|45
Mutated Longtooth|Rocktropia, Secret Island, Hell|Lake|0.10|04:48-16:48|15|20|50
Ol' Toothy|Calypso|Lake|0.00|07:12-12:00|20|60|100
Old Daggertooth|Calypso|Lake|0.10|04:48-16:48|15|35|60
Old Striped Basil Bass|Calypso|Lake|0.30|07:12-16:48|10|15|30
Pulsing Snapper|Calypso|Sea Shore|0.50|06:00-18:00|10|10|20
Pyrotip Swordfish|ARIS|Sea Shore|0.02|12:00-00:00|30|55|70
Reedstalker Pike|Calypso, Next Island|Lake|0.30|00:00-24:00|5|15|20
Riverterror Predatorfish|Calypso|River|0.00|04:48-14:24|5|75|85
Ruby Carp|Calypso|Lake|0.12|18:00-00:00|10|25|40
Rusty's Pike|Calypso|Lake|0.20|06:00-12:00|10|15|25
Rusty's Shortfin|Calypso|Sea Shore|0.70|00:00-24:00|10|3|10
Sapphire Carp|Calypso|Lake|0.20|06:00-18:00|10|15|35
Scyllian Eel|Calypso|Lake, River|0.10|16:48-04:48|10|10|30
Sea Leopardfish|Calypso|Deep Ocean|0.05|18:00-06:00|50|35|85
Seabed Salmon|Calypso|Sea Shore, Deep Ocean|0.35|04:48-14:24|20|10|40
Seabed Stalker Salmon|Calypso|Sea Shore, Deep Ocean|0.15|04:48-14:24|25|45|60
Shoal Stalker Tuna|Next Island|Sea Shore|0.20|04:48-16:48|0|10|35
Shoalswallower Tuna|Calypso|Sea Shore, Deep Ocean|0.01|00:00-04:48|75|75|95
Siltscale Pike|Calypso|Lake|0.30|00:00-24:00|0|10|15
Snapjaw Tuna|Calypso|Sea Shore, Deep Ocean|0.25|00:00-24:00|20|15|45
Spawn of Jormungandr|Calypso|Sea Shore|0.08|16:48-04:48|25|50|60
Spawnhunter Longtooth|Calypso, Rocktropia, Secret Island, Hell, Setesh|Lake|0.50|00:00-24:00|0|5|5
Spikefin Catfish|Calypso|Lake|0.08|18:00-06:00|5|30|50
Stalking Terrormouth|Calypso|River|0.15|16:48-04:48|5|25|45
Striped Basil Bass|Calypso|Lake|0.60|00:00-24:00|0|8|12
Striped Stilletosnout|Rocktropia, Secret Island|Sea Shore, Deep Ocean|0.04|09:36-21:36|30|50|65
Stygian Swordfish|Calypso|Deep Ocean|0.04|16:48-04:48|75|40|80
Sweatsucker|Calypso, Setesh|River|0.50|00:00-24:00|0|2|3
Swiftstrike Tuna|ARIS|Sea Shore|0.10|06:00-19:12|30|35|50
Terrormouth Youngling|Calypso|Sea Shore|0.50|16:48-04:48|0|5|10
Thunderfin Tuna|Calypso|Sea Shore, Deep Ocean|0.20|00:00-24:00|20|25|45
Twin-Eyed Broadfin|Calypso|Sea Shore|0.30|00:00-24:00|10|15|25
Upwater Largemouth|Calypso|River|0.10|02:24-09:36|10|40|60
Whetstone Swordfish|Calypso|Sea Shore|0.07|07:12-19:12|30|45|55
Whiplash Bigjaw|Calypso|Sea Shore|0.01|06:00-12:00|30|70|90
Whirlpool Swallower|Calypso|Lake|0.05|09:36-14:24|20|35|80
Young Calypso Salmon|Calypso|Sea Shore|0.60|04:48-14:24|0|10|25"""


def _hm(t):
    h, m = t.split(":")
    return int(h) * 60 + int(m)


def _load_fish():
    db = {}
    for line in FISH_RAW.splitlines():
        try:
            name, planets, water, rar, win, dep, stren, size = line.split("|")
            a, b = win.split("-")
            db[name] = {"planets": [p_.strip() for p_ in planets.split(",")],
                        "water": [w_.strip() for w_ in water.split(",")], "rarity": float(rar),
                        "win": (_hm(a), _hm(b)), "allday": win == "00:00-24:00", "depth": int(dep),
                        "strength": int(stren), "size": int(size), "win_txt": win}
        except ValueError:
            continue
    return db


FISH_DB = _load_fish()
WATERS = ["Lake", "River", "Sea Shore", "Deep Ocean"]


def in_window(gmin, win):
    a, b = win
    if a <= b:
        return a <= gmin < b
    return gmin >= a or gmin < b          # ueber Mitternacht


def day_part(gmin):
    if gmin is None:
        return "unbekannt"
    h = gmin / 60
    if h < 2.4 or h >= 21.6:
        return "Mitternacht/Nacht"
    if h < 6:
        return "Nacht"
    if h < 12:
        return "Morgen"
    if h < 18:
        return "Nachmittag"
    return "Abend/Nacht"


def fish_matches(f, planet, water=None, max_depth=None):
    if planet and planet not in f["planets"] and "Any planet" not in f["planets"]:
        return False
    if water and water != "Alle" and water not in f["water"]:
        return False
    if max_depth is not None and f["depth"] > max_depth:
        return False
    return True


def fish_now(gmin, planet, water=None, max_depth=None):
    out = []
    for name, f in FISH_DB.items():
        if fish_matches(f, planet, water, max_depth) and (f["allday"] or in_window(gmin, f["win"])):
            out.append((name, f))
    return out


def minutes_until(gmin, start):
    return (start - gmin) % 1440


def infer_game_time(species):
    """Aus gefangenen Fischen mit Zeitfenster die moegliche Spielzeit eingrenzen -> Liste (von, bis) in Minuten."""
    ok = [True] * 144             # 10-Minuten-Schritte
    used = 0
    for sp in species:
        f = FISH_DB.get(sp)
        if not f or f["allday"]:
            continue
        used += 1
        for i in range(144):
            if not in_window(i * 10 + 5, f["win"]):
                ok[i] = False
    if not used or not any(ok):
        return [], used
    ranges = []
    i = 0
    while i < 144:
        if ok[i]:
            j = i
            while j + 1 < 144 and ok[j + 1]:
                j += 1
            ranges.append((i * 10, (j + 1) * 10))
            i = j + 1
        else:
            i += 1
    if len(ranges) > 1 and ranges[0][0] == 0 and ranges[-1][1] == 1440:
        ranges = [(ranges[-1][0], ranges[0][1])] + ranges[1:-1]
    return ranges, used


def fmt_gmin(m):
    m = int(m) % 1440
    return f"{m // 60:02d}:{m % 60:02d}"


class GameClock:
    """Spielzeit je Planet aus Ablesungen (Hand/OCR): 2 Ablesungen -> Tageslaenge wird berechnet."""

    def __init__(self, cfg):
        self.cfg = cfg

    def _c(self, planet):
        return self.cfg.setdefault("game_clock", {}).setdefault(planet, {"points": [], "day_len_min": None})

    def add_reading(self, planet, gmin, real_ts=None):
        c = self._c(planet)
        real_ts = real_ts or time.time()
        pts = c["points"]
        pts.append([real_ts, gmin])
        if len(pts) >= 2:
            (t0, g0), (t1, g1) = pts[0], pts[-1]
            dt = (t1 - t0) / 60.0
            if dt >= 3:
                guess = c.get("day_len_min")
                dg = (g1 - g0) % 1440
                if guess:   # ganze Spieltage dazwischen beruecksichtigen
                    full = round((dt * 1440 / guess - dg) / 1440)
                    dg += max(0, full) * 1440
                if dg > 0:
                    c["day_len_min"] = round(dt * 1440 / dg, 2)
        c["points"] = [pts[0], pts[-1]] if len(pts) > 2 else pts
        if len(pts) >= 2 and pts[-1][0] - pts[0][0] > 6 * 3600:
            c["points"] = [pts[-1]]       # zu alt -> neu anfangen, Tageslaenge bleibt
        return c.get("day_len_min")

    def now(self, planet):
        c = self.cfg.get("game_clock", {}).get(planet)
        if not c or not c.get("points"):
            return None
        t, g = c["points"][-1]
        dl = c.get("day_len_min")
        if not dl:
            return g if time.time() - t < 120 else None
        return (g + (time.time() - t) / 60.0 * 1440 / dl) % 1440


def fish_db():
    con = mine_db()
    con.execute("""CREATE TABLE IF NOT EXISTS fish_catches(
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, session TEXT, species TEXT, qty REAL, value REAL,
        planet TEXT, x REAL, y REAL, game_min REAL, water TEXT)""")
    return con


def fish_add(ts, session, species, qty, value, planet, pos, game_min, water):
    con = fish_db()
    con.execute("INSERT INTO fish_catches(ts,session,species,qty,value,planet,x,y,game_min,water) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (ts, session, species, qty, value, planet, (pos or {}).get("x"), (pos or {}).get("y"), game_min, water))
    con.commit()
    con.close()


def fish_stats(limit_days=None):
    con = fish_db()
    rows = con.execute("SELECT species, COUNT(*), SUM(qty), SUM(value), MAX(ts), "
                       "GROUP_CONCAT(game_min) FROM fish_catches GROUP BY species ORDER BY SUM(value) DESC").fetchall()
    con.close()
    return rows


# Angel-Ausruestung (Name|Kategorie|Decay PEC|Ammo-Burn Spool Cells|Max TT PED) - Stand Entropia Nexus, Dez. 2026
FISH_GEAR_RAW = """Adu Darcia Ultralight Fishing Blank C-01 (L)|fishingblanks|0.32|0|4
Castorian Heavy Duty Blank G-01 (L)|fishingblanks|0.24|0|6
Castorian Heavy Duty Blank G-02 (L)|fishingblanks|0.4|0|10
Castorian Heavy Duty Blank G-03 (L)|fishingblanks|0.56|0|14
Castorian Heavy Duty Blank G-04 (L)|fishingblanks|0.72|0|18
Castorian Heavy Duty Blank G-05 (L)|fishingblanks|0.88|0|22
Castorian Heavy Duty Blank G-06 (L)|fishingblanks|0|0|26
Castorian Heavy Duty Blank G-07 (L)|fishingblanks|0|0|30
Castorian Heavy Duty Blank G-08 (L)|fishingblanks|0|0|34
HighFly Blank B-01 (L)|fishingblanks|0.28|0|7
HighFly Blank B-02 (L)|fishingblanks|0.56|0|14
HighFly Blank B-03 (L)|fishingblanks|0.84|0|21
HighFly Blank B-04|fishingblanks|0|0|28
HighFly Blank B-05 (L)|fishingblanks|1.4|0|35
Omegaton X10 Deep Sea Blank (L)|fishingblanks|0.6|0|15
Omegaton X20 Deep Sea Blank (L)|fishingblanks|1.2|0|30
SET-FR1 Ultralight Blank (L)|fishingblanks|0.001|0|0.001
Adu Darcia ExStr Fishing Line (L)|fishinglines|0.88|0|22
Adu Darcia Fishing Line (L)|fishinglines|0.4|0|10
Reflex Gum Fishing Line (L)|fishinglines|1.12|0|28
SET-FR1 Fishing Line (L)|fishinglines|0.001|0|0.001
SL-100x Fishing Line (L)|fishinglines|1.36|0|34
SL-40x Fishing Line (L)|fishinglines|0.64|0|16
Weak SL-40x Fishing Line (L)|fishinglines|0.32|0|4
"Flesh Bag" Slug Bait (L)|fishinglures|1.44|0|36
"Rattler" Spoon Lure (L)|fishinglures|0|0|40
"Red Flash" Smallfish Jig (L)|fishinglures|0|0|45
"Sunny Side Up" Worm Bait (L)|fishinglures|0.8|0|20
Abyssal Smallfish Jig (L)|fishinglures|0|0|33
Blood Ball Bait (L)|fishinglures|0.8|0|20
Blue Twin-Eyed Globber Spinner (L)|fishinglures|0.96|0|24
Crimson Adu Darcia Spoon Lure (L)|fishinglures|0.4|0|10
Cyan Adu Darcia Spoon Lure (L)|fishinglures|0.2|0|5
Cyan Barnacle Slug Bait (L)|fishinglures|1.12|0|28
Electric Glowsquid Spawn Jig (L)|fishinglures|0.6|0|15
Golden "Swiggler" Spoon Lure (L)|fishinglures|0.8|0|20
Green "Caly River" Spinner (L)|fishinglures|0.48|0|12
Half-Moon Glow Worm Bait (L)|fishinglures|0.32|0|4
Himi "Swiggler" Spoon Lure (L)|fishinglures|1.0|0|25
Insect Bait 1 (L)|fishinglures|0.32|0|4
Insect Bait 2 (L)|fishinglures|0.4|0|10
Insect Bait 3 (L)|fishinglures|0.64|0|16
Insect Bait 4 (L)|fishinglures|0.88|0|22
Insect Bait 5 (L)|fishinglures|1.12|0|28
Insect Bait 6 (L)|fishinglures|1.36|0|34
Lazy Bigeye Jerkbait (L)|fishinglures|0.36|0|9
Lime Glowsquid Spawn Jig (L)|fishinglures|0.84|0|21
Mutant Flesh Worm Bait (L)|fishinglures|0.48|0|12
Narcanisum "Swiggler" Spoon Lure (L)|fishinglures|1.2|0|30
Red "Caly River" Spinner (L)|fishinglures|0.72|0|18
Red Glowsquid Spawn Jig (L)|fishinglures|1.08|0|27
Rugaritz "Swiggler" Spoon Lure (L)|fishinglures|0|0|0
SET-FR1 Spinning Lure (L)|fishinglures|0|0|0.001
Sallet Leech Bait (L)|fishinglures|0|0|44
Stardust Scalefish Jerkbait (L)|fishinglures|0.32|0|4
Striped Baitfish Spoon Lure (L)|fishinglures|1.4|0|35
Sweat Ball Bait (L)|fishinglures|0.48|0|12
Teal "Caly River" Spinner (L)|fishinglures|0.24|0|6
Yellow Adu Darcia Spoon Lure (L)|fishinglures|0.6|0|15
Yellow Twin-eyed Globber Spinner (L)|fishinglures|1.2|0|30
Adu Darcia SpinReeler A-01 (L)|fishingreels|0.24|0|6
Adu Darcia SpinReeler A-02 (L)|fishingreels|0.4|0|10
Adu Darcia SpinReeler A-03 (L)|fishingreels|0.56|0|14
Adu Darcia SpinReeler A-04 (L)|fishingreels|0.72|0|18
Adu Darcia SpinReeler A-05 (L)|fishingreels|0.88|0|22
Adu Darcia SpinReeler A-06 (L)|fishingreels|1.04|0|26
Castorian CasterMaster X-01 (L)|fishingreels|0.24|0|6
Castorian CasterMaster X-02 (L)|fishingreels|0.4|0|10
Castorian CasterMaster X-03 (L)|fishingreels|0.56|0|14
Castorian CasterMaster X-04 (L)|fishingreels|0.72|0|18
Castorian CasterMaster X-05 (L)|fishingreels|0.88|0|22
Castorian CasterMaster X-06 (L)|fishingreels|1.04|0|26
Castorian CasterMaster X-07 (L)|fishingreels|1.2|0|30
Castorian CasterMaster X-08 (L)|fishingreels|1.36|0|34
Castorian CasterMaster X-09 (L)|fishingreels|1.52|0|38
HighFly Highwind Reel F-01 (L)|fishingreels|0.32|0|8
HighFly Highwind Reel F-02 (L)|fishingreels|0.56|0|14
HighFly Highwind Reel F-03 (L)|fishingreels|0.8|0|20
HighFly Highwind Reel F-04 (L)|fishingreels|1.04|0|26
HighFly Highwind Reel F-05 (L)|fishingreels|1.28|0|32
HighFly Highwind Reel F-06 (L)|fishingreels|1.52|0|38
Omegaton DeepDiver Reel D-01 (L)|fishingreels|0.4|0|10
Omegaton DeepDiver Reel D-02 (L)|fishingreels|0.72|0|18
Omegaton DeepDiver Reel D-03 (L)|fishingreels|1.04|0|26
Omegaton DeepDiver Reel D-04 (L)|fishingreels|0|0|34
SET-FR1 Reel (L)|fishingreels|0.001|0|0.001
Sollomate LineLock B-01 (L)|fishingreels|0.32|0|4
Sollomate LineLock B-02 (L)|fishingreels|0.32|0|8
Sollomate LineLock B-03 (L)|fishingreels|0.48|0|12
Sollomate LineLock B-04 (L)|fishingreels|0.64|0|16
Sollomate LineLock B-05 (L)|fishingreels|0.8|0|20
Sollomate LineLock B-06 (L)|fishingreels|0.96|0|24
Castorian SurfCaster C-01 (L)|fishingrods|0.2|180|5
Castorian SurfCaster C-02 (L)|fishingrods|0.2|180|10
Castorian SurfCaster C-03 (L)|fishingrods|0.3|270|15
Castorian SurfCaster C-04 (L)|fishingrods|0.4|360|20
Castorian SurfCaster C-05 (L)|fishingrods|0.5|450|25
Castorian SurfCaster C-06 (L)|fishingrods|0.6|540|30
Castorian SurfCaster C-07 (L)|fishingrods|0.7|630|35
Castorian SurfCaster C-09 (L)|fishingrods|0|0|45
Herman Angler A-01 (L)|fishingrods|0.2|180|5
Herman Angler A-02 (L)|fishingrods|0.2|180|10
Herman Angler A-03 (L)|fishingrods|0.3|270|15
Herman Angler A-04 (L)|fishingrods|0.4|360|20
Herman Angler A-05 (L)|fishingrods|0.5|450|25
Herman Angler A-06 (L)|fishingrods|0.6|540|30
Herman Angler A-07 (L)|fishingrods|0.7|630|35
HighFly Drift F-01 (L)|fishingrods|0.1|90|5
HighFly Drift F-02 (L)|fishingrods|0.28|252|14
HighFly Drift F-03 (L)|fishingrods|0.46|414|23
HighFly Drift F-04 (L)|fishingrods|0.64|576|32
Omegaton Abyss D-100 (L)|fishingrods|0.2|180|10
Omegaton Abyss D-200|fishingrods|0|0|0
Omegaton Abyss D-200 (L)|fishingrods|0.4|360|20
Omegaton Abyss D-300 (L)|fishingrods|0.6|540|30
SET-FR1 Angling Rod (L)|fishingrods|2.0|1800|2"""
FISH_GEAR_CAT = {"Angelrute": "fishingrods", "Blank": "fishingblanks", "Rolle (Reel)": "fishingreels",
                 "Schnur": "fishinglines", "Lure/Köder": "fishinglures"}


def gear_max_tt(name):
    for line in FISH_GEAR_RAW.splitlines():
        p_ = line.split("|")
        if p_[0] == name and len(p_) > 4:
            return float(p_[4]) or None
    return None


def fish_gear_search(slot, text):
    """Offline-Suche in der eingebauten Angel-Ausruestung -> Zeilen im Nexus-Format."""
    cat = FISH_GEAR_CAT.get(slot)
    toks = [t for t in re.sub(r"[^a-z0-9]+", " ", text.lower()).split() if t]
    out = []
    for line in FISH_GEAR_RAW.splitlines():
        try:
            name, c, dec, ammo, _mt = line.split("|")
        except ValueError:
            continue
        if cat and c != cat:
            continue
        nn = re.sub(r"[^a-z0-9]+", " ", name.lower())
        if toks and all(t in nn for t in toks):
            out.append({"Name": name, "Properties": {"Economy": {"Decay": float(dec), "AmmoBurn": float(ammo)}},
                        "_src": "eingebaut"})
    out.sort(key=lambda r: len(r["Name"]))
    return out[:60]


# ----------------------------------------------------------------- Mining: Daten, Position, OCR, Routen
POS_LINK_RE = re.compile(r"\[(?P<planet>[A-Za-z][A-Za-z .'-]{1,30}),\s*(?P<x>-?\d{3,7}),\s*(?P<y>-?\d{3,7}),"
                         r"\s*(?P<z>-?\d{1,5})(?:,[^\]]*)?\]")
POS_SYS_RE = re.compile(r"\[position:\d+\$\([^)]*\)\$(?P<x>-?\d+),(?P<y>-?\d+),(?P<z>-?\d+)")
DEED_RE = re.compile(r"You received (?P<deed>.+? Resource Deed) x")
CLAIM_RE = re.compile(r"You have claimed a resource! \((?P<res>.+)\)")


def mine_db():
    con = db_init()
    try:
        con.execute("ALTER TABLE mining_claims ADD COLUMN pulls INTEGER")
    except sqlite3.OperationalError:
        pass
    con.executescript("""
        CREATE TABLE IF NOT EXISTS mining_drops(
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, session TEXT, planet TEXT,
            x REAL, y REAL, z REAL, pos_src TEXT, pos_age REAL, finder TEXT, hit INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS mining_claims(
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, session TEXT, drop_id INTEGER, planet TEXT,
            x REAL, y REAL, z REAL, pos_src TEXT, resource TEXT, deed TEXT, size TEXT, depth REAL,
            amount REAL DEFAULT 0, tt REAL DEFAULT 0, done INTEGER DEFAULT 0, notes TEXT, hidden INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS mining_track(
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, session TEXT, x REAL, y REAL, z REAL);
        CREATE INDEX IF NOT EXISTS idx_mdrops_ts ON mining_drops(ts);
        CREATE INDEX IF NOT EXISTS idx_mclaims_ts ON mining_claims(ts);
    """)
    return con


def mine_add_drop(ts, session, pos, finder):
    con = mine_db()
    p = pos or {}
    cur = con.execute("INSERT INTO mining_drops(ts,session,planet,x,y,z,pos_src,pos_age,finder) "
                      "VALUES(?,?,?,?,?,?,?,?,?)",
                      (ts, session, p.get("planet"), p.get("x"), p.get("y"), p.get("z"), p.get("src"),
                       p.get("age"), finder))
    con.commit()
    rid = cur.lastrowid
    con.close()
    return rid


def mine_add_claim(ts, session, drop_id, pos, resource, deed):
    con = mine_db()
    p = pos or {}
    if drop_id:
        con.execute("UPDATE mining_drops SET hit=1 WHERE id=?", (drop_id,))
    cur = con.execute("INSERT INTO mining_claims(ts,session,drop_id,planet,x,y,z,pos_src,resource,deed) "
                      "VALUES(?,?,?,?,?,?,?,?,?,?)",
                      (ts, session, drop_id, p.get("planet"), p.get("x"), p.get("y"), p.get("z"), p.get("src"),
                       resource, deed))
    con.commit()
    rid = cur.lastrowid
    con.close()
    return rid


def mine_update_claim(cid, **kw):
    if not kw:
        return
    con = mine_db()
    keys = [k for k in kw if k in ("size", "depth", "amount", "tt", "done", "notes", "hidden", "resource",
                                   "x", "y", "z", "pos_src", "planet")]
    con.execute(f"UPDATE mining_claims SET {', '.join(k + '=?' for k in keys)} WHERE id=?",
                [kw[k] for k in keys] + [cid])
    con.commit()
    con.close()


def radar_db():
    con = mine_db()
    con.execute("""CREATE TABLE IF NOT EXISTS radar_snaps(
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, planet TEXT, x REAL, y REAL, file TEXT)""")
    return con


def radar_add(planet, x, y, file):
    con = radar_db()
    con.execute("INSERT INTO radar_snaps(ts,planet,x,y,file) VALUES(?,?,?,?,?)",
                (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), planet, x, y, file))
    con.commit()
    con.close()


def radar_in_view(planet, x0, y0, x1, y1, margin, limit=600):
    con = radar_db()
    rows = con.execute("SELECT x,y,file FROM radar_snaps WHERE planet=? AND x BETWEEN ? AND ? AND y BETWEEN ? AND ? "
                       "ORDER BY id DESC LIMIT ?", (planet, x0 - margin, x1 + margin, y0 - margin, y1 + margin,
                                                   limit)).fetchall()
    con.close()
    return rows[::-1]


def track_add(session, x, y, z):
    con = mine_db()
    con.execute("INSERT INTO mining_track(ts,session,x,y,z) VALUES(?,?,?,?,?)",
                (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), session, x, y, z))
    con.commit()
    con.close()


def track_load(session=None, limit=20000):
    con = mine_db()
    if session:
        rows = con.execute("SELECT x,y FROM mining_track WHERE session=? ORDER BY id DESC LIMIT ?",
                           (session, limit)).fetchall()
    else:
        rows = con.execute("SELECT x,y FROM mining_track ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    con.close()
    return rows[::-1]


def mine_add_extract(cid, qty, tt):
    con = mine_db()
    con.execute("UPDATE mining_claims SET amount=amount+?, tt=tt+?, pulls=COALESCE(pulls,0)+1 WHERE id=?",
                (qty, tt, cid))
    con.commit()
    con.close()


def mine_delete_claim(cid):
    con = mine_db()
    row = con.execute("SELECT drop_id FROM mining_claims WHERE id=?", (cid,)).fetchone()
    con.execute("DELETE FROM mining_claims WHERE id=?", (cid,))
    if row and row[0]:
        con.execute("UPDATE mining_drops SET hit=0 WHERE id=?", (row[0],))
    con.commit()
    con.close()


def mine_load(session=None, with_pos_only=False):
    """-> (drops, claims) als Listen von dicts."""
    con = mine_db()
    con.row_factory = sqlite3.Row
    w, a = ("WHERE session=?", (session,)) if session else ("", ())
    drops = [dict(r) for r in con.execute(f"SELECT * FROM mining_drops {w} ORDER BY id", a)]
    claims = [dict(r) for r in con.execute(
        f"SELECT * FROM mining_claims {w + (' AND' if w else 'WHERE')} hidden=0 ORDER BY id", a)]
    con.close()
    if with_pos_only:
        drops = [d for d in drops if d["x"] is not None and d.get("planet") != INSTANCE_ZONE]
        claims = [c for c in claims if c["x"] is not None and c.get("planet") != INSTANCE_ZONE]
    return drops, claims


def mining_hotspots(drops, claims, cell=300, min_drops=3):
    """Gebiete (Raster) nach Ertrag: Drops, Treffer, TT pro Drop, Top-Ressource."""
    cells = {}
    dcell = {}
    for d in drops:
        if d.get("x") is None or d.get("planet") == INSTANCE_ZONE:
            continue
        k = (int(d["x"] // cell), int(d["y"] // cell))
        c = cells.setdefault(k, {"drops": 0, "claims": 0, "tt": 0.0, "res": Counter(), "xs": [], "ys": []})
        c["drops"] += 1
        c["xs"].append(d["x"])
        c["ys"].append(d["y"])
        dcell[d["id"]] = k
    for cl in claims:
        k = dcell.get(cl.get("drop_id"))
        if k is None and cl.get("x") is not None and cl.get("planet") != INSTANCE_ZONE:
            k = (int(cl["x"] // cell), int(cl["y"] // cell))
        if k not in cells:
            continue
        c = cells[k]
        c["claims"] += 1
        c["tt"] += cl.get("tt") or 0.0
        c["res"][cl.get("resource") or "?"] += cl.get("tt") or 0.0
    out = []
    for k, c in cells.items():
        if c["drops"] < min_drops:
            continue
        top = c["res"].most_common(1)
        out.append({"x": sum(c["xs"]) / len(c["xs"]), "y": sum(c["ys"]) / len(c["ys"]), "drops": c["drops"],
                    "claims": c["claims"], "hit": c["claims"] / c["drops"] * 100, "tt": c["tt"],
                    "tt_drop": c["tt"] / c["drops"], "avg_claim": c["tt"] / c["claims"] if c["claims"] else 0.0,
                    "top": top[0][0] if top else "–"})
    out.sort(key=lambda r: -r["tt_drop"])
    return out


def mining_runs():
    """Alle gespeicherten Mining-Sessions (ohne Abschnitte) mit Kennzahlen."""
    con = db_init()
    try:
        rows = con.execute("SELECT id, started, duration_s, actions, cost, loot, claims, loot_mu, loadout "
                           "FROM sessions WHERE mode='Mining' AND COALESCE(is_segment,0)=0 ORDER BY id DESC").fetchall()
    finally:
        con.close()
    out = []
    for sid, st, dur, act, cost, loot, cl, mu, lo in rows:
        cost, loot, mu = cost or 0.0, loot or 0.0, mu or loot or 0.0
        out.append({"id": sid, "started": st, "dur": dur or 0.0, "drops": act or 0, "claims": cl or 0,
                    "hit": (cl or 0) / act * 100 if act else 0.0, "cost": cost, "loot": loot, "mu": mu,
                    "ret": loot / cost * 100 if cost else 0.0, "ret_mu": mu / cost * 100 if cost else 0.0,
                    "ph": (mu - cost) / (dur / 3600) if dur and dur > 60 else 0.0, "loadout": lo or ""})
    return out


def mine_stats(drops, claims):
    """Kennzahlen gesamt + je Ressource."""
    n_d = len(drops)
    n_c = len(claims)
    per = defaultdict(lambda: {"claims": 0, "tt": 0.0, "amount": 0.0, "depths": [], "best": 0.0})
    for c in claims:
        r = per[c["resource"] or "?"]
        r["claims"] += 1
        r["tt"] += c["tt"] or 0
        r["amount"] += c["amount"] or 0
        r["best"] = max(r["best"], c["tt"] or 0)
        if c["depth"]:
            r["depths"].append(c["depth"])
    tt = sum(c["tt"] or 0 for c in claims)
    return {"drops": n_d, "claims": n_c, "hit_rate": (n_c / n_d * 100) if n_d else 0.0,
            "tt": tt, "avg_claim": tt / n_c if n_c else 0.0, "per": dict(per)}


def mine_backfill_from_log(path, max_mb=80):
    """Alte Mining-Funde aus dem chat.log nachtragen (ohne Position, Session 'Log-Import').
    Bereits vorhandene Zeitstempel werden uebersprungen."""
    con = mine_db()
    have_c = {r[0] for r in con.execute("SELECT ts FROM mining_claims")}
    have_d = {r[0] for r in con.execute("SELECT ts FROM mining_drops")}
    added_c = added_d = 0
    deed = None
    open_c = None
    open_res = None
    last_drop = None
    try:
        size = os.path.getsize(path)
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            if size > max_mb * 1024 * 1024:
                f.seek(size - max_mb * 1024 * 1024)
                f.readline()
            for line in f:
                m = LINE_RE.match(line.rstrip("\n"))
                if not m or m.group(2) != "System":
                    continue
                ts, text = m.group(1), m.group(4)
                if "Finder" in text and "has reached tier" in text:
                    if ts not in have_d:
                        cur = con.execute("INSERT INTO mining_drops(ts,session,pos_src,finder) VALUES(?,?,?,?)",
                                          (ts, "Log-Import", "keine", text[5:text.find(" has reached")]))
                        last_drop = (cur.lastrowid, ts)
                        added_d += 1
                    continue
                dm = DEED_RE.match(text)
                if dm:
                    deed = dm.group("deed")
                    continue
                cm = CLAIM_RE.search(text)
                if cm:
                    open_res = cm.group("res").strip()
                    if ts in have_c:
                        open_c = None
                        continue
                    did = last_drop[0] if last_drop and _secs_between(last_drop[1], ts) < 60 else None
                    if did:
                        con.execute("UPDATE mining_drops SET hit=1 WHERE id=?", (did,))
                    cur = con.execute("INSERT INTO mining_claims(ts,session,drop_id,pos_src,resource,deed) "
                                      "VALUES(?,?,?,?,?,?)", (ts, "Log-Import", did, "keine", open_res, deed))
                    open_c = cur.lastrowid
                    added_c += 1
                    deed = None
                    continue
                if text.startswith("This resource is depleted"):
                    if open_c:
                        con.execute("UPDATE mining_claims SET done=1 WHERE id=?", (open_c,))
                    open_c = open_res = None
                    continue
                if open_c and open_res:
                    lm = re.match(r"You received (?P<item>.+?) x \((?P<qty>[\d.]+)\) Value: (?P<value>[\d.]+) PED", text)
                    if lm and lm.group("item").strip() == open_res:
                        con.execute("UPDATE mining_claims SET amount=amount+?, tt=tt+?, pulls=COALESCE(pulls,0)+1 "
                                    "WHERE id=?",
                                    (float(lm.group("qty")), float(lm.group("value")), open_c))
        con.commit()
    finally:
        con.close()
    return added_d, added_c


def _secs_between(a, b):
    try:
        return abs((datetime.strptime(b, "%Y-%m-%d %H:%M:%S") -
                    datetime.strptime(a, "%Y-%m-%d %H:%M:%S")).total_seconds())
    except ValueError:
        return 1e9


# --- Routenplanung -------------------------------------------------------------
def _dist(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])


def order_route(start, pts):
    """Naechster Nachbar + 2-opt: kurze Rundreise-Reihenfolge ab 'start' (offene Route)."""
    if not pts:
        return []
    rest = list(pts)
    route = []
    cur = start
    while rest:
        i = min(range(len(rest)), key=lambda k: _dist(cur, rest[k]))
        cur = rest.pop(i)
        route.append(cur)
    improved = True
    loops = 0
    while improved and loops < 60:
        improved = False
        loops += 1
        path = [start] + route
        for i in range(1, len(path) - 2):
            for j in range(i + 1, len(path) - 1):
                a, b, c, d = path[i - 1], path[i], path[j], path[j + 1]
                if _dist(a, c) + _dist(b, d) < _dist(a, b) + _dist(c, d) - 1e-6:
                    path[i:j + 1] = reversed(path[i:j + 1])
                    improved = True
        route = path[1:]
    return route


def plan_material_route(drops, claims, resource, start, cell=200.0, max_pts=10, radius=3000.0):
    """Zellen (cell x cell m) mit den besten Erfahrungswerten fuer 'resource' -> geordnete Route.
    Bewertung: (Treffer der Ressource + 0.5) / (Drops + 2) * O TT der Ressource (Bayes-geglaettet)."""
    def key(x, y):
        return (int(x // cell), int(y // cell))
    cells = defaultdict(lambda: {"drops": 0, "hits": 0, "tt": 0.0, "xs": [], "ys": []})
    for d in drops:
        if d["x"] is None:
            continue
        c = cells[key(d["x"], d["y"])]
        c["drops"] += 1
    for cl in claims:
        if cl["x"] is None or cl["resource"] != resource:
            continue
        c = cells[key(cl["x"], cl["y"])]
        c["hits"] += 1
        c["tt"] += cl["tt"] or 0
        c["xs"].append(cl["x"])
        c["ys"].append(cl["y"])
        c["drops"] = max(c["drops"], c["hits"])
    all_tt = [cl["tt"] or 0 for cl in claims if cl["resource"] == resource]
    base_tt = (sum(all_tt) / len(all_tt)) if all_tt else 0.0
    scored = []
    for (cx, cy), c in cells.items():
        if not c["hits"]:
            continue
        x = sum(c["xs"]) / len(c["xs"])
        y = sum(c["ys"]) / len(c["ys"])
        if start and _dist(start, (x, y)) > radius:
            continue
        avg = c["tt"] / c["hits"] if c["hits"] else base_tt
        rate = (c["hits"] + 0.5) / (c["drops"] + 2)
        scored.append((rate * (avg or base_tt or 0.01), x, y, c))
    scored.sort(key=lambda t: -t[0])
    top = scored[:max_pts]
    info = {(round(x), round(y)): (sc, c) for sc, x, y, c in top}
    pts = order_route(start or (top[0][1], top[0][2]) if top else (0, 0), [(round(x), round(y)) for _, x, y, _ in top])
    out = []
    for p in pts:
        sc, c = info[p]
        out.append({"x": p[0], "y": p[1], "why": f"{c['hits']}/{c['drops']} Drops · Ø {c['tt'] / c['hits']:.2f} PED",
                    "score": sc})
    return out


def plan_explore_route(drops, start, radius=800.0, spacing=120.0, max_pts=40):
    """Schlangenlinien-Raster um 'start'; Punkte, an denen schon gedroppt wurde, werden ausgelassen."""
    if not start:
        return []
    known = [(d["x"], d["y"]) for d in drops if d["x"] is not None]
    pts = []
    n = int(radius // spacing)
    for row, j in enumerate(range(-n, n + 1)):
        xs = list(range(-n, n + 1))
        if row % 2:
            xs.reverse()
        for i in xs:
            p = (round(start[0] + i * spacing), round(start[1] + j * spacing))
            if _dist(p, start) > radius:
                continue
            if any(_dist(p, k) < spacing * 0.5 for k in known):
                continue
            pts.append(p)
    # Reihenfolge ab Startpunkt beibehalten (Schlange), am naechsten Punkt beginnen
    if pts:
        i0 = min(range(len(pts)), key=lambda k: _dist(start, pts[k]))
        pts = pts[i0:] + pts[:i0][::-1]
    return [{"x": p[0], "y": p[1], "why": "unerkundet", "score": 0} for p in pts[:max_pts]]


def point_in_poly(pt, poly):
    x, y = pt
    inside = False
    j = len(poly) - 1
    for i in range(len(poly)):
        xi, yi = poly[i]
        xj, yj = poly[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-9) + xi:
            inside = not inside
        j = i
    return inside


def circle_poly(center, radius, n=24):
    return [(center[0] + radius * math.cos(2 * math.pi * k / n), center[1] + radius * math.sin(2 * math.pi * k / n))
            for k in range(n)]


def poly_area(poly):
    return abs(sum(poly[i][0] * poly[i - 1][1] - poly[i - 1][0] * poly[i][1] for i in range(len(poly)))) / 2


def _dist_to_poly(pt, poly):
    best = 1e18
    for i in range(len(poly)):
        ax, ay = poly[i - 1]
        bx, by = poly[i]
        dx, dy = bx - ax, by - ay
        t = max(0.0, min(1.0, ((pt[0] - ax) * dx + (pt[1] - ay) * dy) / ((dx * dx + dy * dy) or 1e-9)))
        best = min(best, math.hypot(pt[0] - (ax + t * dx), pt[1] - (ay + t * dy)))
    return best


def map_transform(cal):
    """2+ Kalibrierpunkte [(bildx, bildy, weltx, welty)] -> (a, b, c, d) mit welt = a*px + b, welty = c*py + d."""
    if not cal or len(cal) < 2:
        return None
    (p1x, p1y, w1x, w1y), (p2x, p2y, w2x, w2y) = cal[0], cal[-1]
    if abs(p2x - p1x) < 5 or abs(p2y - p1y) < 5:
        # nur in einer Achse verschieden: gleiche Massstab fuer beide Achsen annehmen
        dpx = math.hypot(p2x - p1x, p2y - p1y)
        dw = math.hypot(w2x - w1x, w2y - w1y)
        if dpx < 5 or dw < 1:
            return None
        k = dw / dpx
        a, c = k, -k
    else:
        a = (w2x - w1x) / (p2x - p1x)
        c = (w2y - w1y) / (p2y - p1y)
    if abs(a) < 1e-6 or abs(c) < 1e-6 or math.hypot(w2x - w1x, w2y - w1y) < 20:
        return None          # ungueltig (z. B. zweimal dieselben Koordinaten)
    if abs(abs(a) / abs(c) - 1) > 0.5:
        # sehr unterschiedliche Massstaebe in X und Y -> einheitlichen Massstab aus der Gesamtstrecke nehmen
        k = math.hypot(w2x - w1x, w2y - w1y) / math.hypot(p2x - p1x, p2y - p1y)
        a, c = math.copysign(k, a), math.copysign(k, c)
    return a, w1x - a * p1x, c, w1y - c * p1y


def plan_area_route(poly, start, finder_r=54.0, drops=(), claims=(), resource=None, hotspots=False,
                    skip_known=True, max_pts=400):
    """Gebiet effizient abminen.
    1) Wabenraster (Abstand sqrt(3)*Finder-Radius): deckt die Flaeche mit den wenigsten Drops lueckenlos ab.
    2) Raster entlang der Hauptachse des Gebiets ausrichten -> lange Reihen, wenige Wenden.
    3) Schon beprobte Stellen auslassen.
    4) Reihenfolge: Schlangenlinie (Abdecken) ab der Ecke, die deiner Position am naechsten ist,
       oder 'Hotspots zuerst': erwarteter Wert aus bisherigen Funden / Laufweg (gierig)."""
    if not poly or len(poly) < 3:
        return []
    spacing = math.sqrt(3) * finder_r
    row_gap = spacing * math.sqrt(3) / 2
    # Hauptachse (PCA der Eckpunkte)
    mx = sum(p[0] for p in poly) / len(poly)
    my = sum(p[1] for p in poly) / len(poly)
    sxx = sum((p[0] - mx) ** 2 for p in poly)
    syy = sum((p[1] - my) ** 2 for p in poly)
    sxy = sum((p[0] - mx) * (p[1] - my) for p in poly)
    ang = 0.5 * math.atan2(2 * sxy, sxx - syy)
    ca, sa = math.cos(ang), math.sin(ang)

    def to_local(p):
        dx, dy = p[0] - mx, p[1] - my
        return (dx * ca + dy * sa, -dx * sa + dy * ca)

    def to_world(u, v):
        return (mx + u * ca - v * sa, my + u * sa + v * ca)
    loc = [to_local(p) for p in poly]
    umin, umax = min(p[0] for p in loc), max(p[0] for p in loc)
    vmin, vmax = min(p[1] for p in loc), max(p[1] for p in loc)
    known = [(d["x"], d["y"]) for d in drops if d.get("x") is not None] if skip_known else []
    rows = []
    n_rows = max(1, math.ceil((vmax - vmin) / row_gap))
    v = vmin + ((vmax - vmin) - (n_rows - 1) * row_gap) / 2     # Reihen mittig ins Gebiet legen
    r_i = 0
    while v <= vmax + 1e-6:
        row = []
        u = umin - spacing / 2 + (spacing / 2 if r_i % 2 else 0)
        while u <= umax + spacing / 2:
            if point_in_poly((u, v), loc) or _dist_to_poly((u, v), loc) < finder_r * 0.85:
                w = to_world(u, v)
                if not any(math.hypot(w[0] - k[0], w[1] - k[1]) < finder_r * 0.7 for k in known):
                    row.append(w)
            u += spacing
        if row:
            rows.append(row)
        v += row_gap
        r_i += 1
    if not rows:
        return []
    if not hotspots:
        best = None
        for rev_rows in (False, True):
            rr = rows[::-1] if rev_rows else rows
            for first_rev in (False, True):
                seq = []
                for i, row in enumerate(rr):
                    flip = (i % 2 == 1) != first_rev
                    seq.extend(row[::-1] if flip else row)
                d0 = math.hypot(seq[0][0] - start[0], seq[0][1] - start[1]) if start else 0
                if best is None or d0 < best[0]:
                    best = (d0, seq)
        seq = best[1][:max_pts]
        return [{"x": round(p[0]), "y": round(p[1]), "why": f"Raster Reihe", "score": 0} for p in seq]
    # Hotspots zuerst: Kernel-Schaetzung aus bisherigen Funden
    sig = max(finder_r * 2, 60.0)
    cl = [c for c in claims if c.get("x") is not None and (not resource or c.get("resource") == resource)]
    dr = [d for d in drops if d.get("x") is not None]
    avg_tt = (sum(c.get("tt") or 0 for c in cl) / len(cl)) if cl else 0.1

    def value(p):
        hits = tt = 0.0
        n = 0.0
        for c in cl:
            w = math.exp(-((c["x"] - p[0]) ** 2 + (c["y"] - p[1]) ** 2) / (2 * sig * sig))
            hits += w
            tt += w * (c.get("tt") or 0)
        for d in dr:
            n += math.exp(-((d["x"] - p[0]) ** 2 + (d["y"] - p[1]) ** 2) / (2 * sig * sig))
        rate = (hits + 0.3) / (max(n, hits) + 1.0)
        return rate * ((tt / hits) if hits > 0.05 else avg_tt), hits, n
    pts = [p for row in rows for p in row]
    vals = {p: value(p) for p in pts}
    out = []
    cur = start or pts[0]
    rest = set(pts)
    while rest and len(out) < max_pts:
        nxt = max(rest, key=lambda p: vals[p][0] / (1 + math.hypot(p[0] - cur[0], p[1] - cur[1]) / (spacing * 3)))
        rest.discard(nxt)
        val, h, n = vals[nxt]
        out.append({"x": round(nxt[0]), "y": round(nxt[1]),
                    "why": f"erwartet {val:.3f} PED/Drop" + (f" · {h:.1f} Funde in der Nähe" if h > 0.3 else ""),
                    "score": val})
        cur = nxt
    return out


MINING_RESOURCES = [   # exakte Item-Namen wie im Spiel / auf Entropia Nexus
    # Erze
    "Lysterium Stone", "Belkar Stone", "Zinc Stone", "Narcanisum Stone", "Copper Stone", "Iron Stone",
    "Caldorite Stone", "Alferix Stone", "Blausariam Stone", "Kanerium Ore", "Dianum Ore", "Gazzurdite Stone",
    "Megan Stone", "Petonium Stone", "Cobalt Stone", "Ganganite Stone", "Lanorium Stone", "Erdorium Stone",
    "Durulium Stone", "Redulite Ore", "Zorn Star Ore", "Kaisenite Stone", "Azzurdite Stone", "Frigulite Stone",
    "Quantium Stone", "Olerin Stone", "Hansidian Rock", "Valurite Stone", "Xeremite Ore", "Niksarium Stone",
    "Tridenite Ore", "Terrudite Stone", "Erionite Stone", "Ignisium Stone", "Yellow Crystal", "Blue Crystal",
    "Green Crystal", "Cumbriz Stone", "Morpheus Stone", "Maganite Ore", "Langotz Ore", "Pyrite Stone",
    # Enmatter
    "Crude Oil", "Melchi Water", "Alicenies Liquid", "Garcen Grease", "Typonolic Gas", "Dunkel Particle",
    "Lytairian Powder", "Angelic Flakes", "Magerian Mist", "Binary Fluid", "Energized Crystal",
    "Growth Molecules", "Force Nexus", "Dianthus Crystal Powder", "Henren Stems", "Fire Root Globule",
    "Solis Beans", "Star Particles", "Ares Powder",
]


def markup_check(drops, claims, prices, cost_per_drop, extra_items=()):
    """Lohnt sich Mining? -> (zusammenfassung, zeilen je Ressource).
    Break-even-MU = Kosten pro Drop / TT-Rueckfluss pro Drop deines Setups."""
    n_d = max(1, len(drops))
    tt_total = sum(c.get("tt") or 0 for c in claims)
    tt_per_drop = tt_total / n_d if drops else 0.0
    be = (cost_per_drop / tt_per_drop * 100) if tt_per_drop > 0 and cost_per_drop > 0 else None
    per = defaultdict(lambda: [0, 0.0])
    for c in claims:
        per[c.get("resource") or "?"][0] += 1
        per[c.get("resource") or "?"][1] += c.get("tt") or 0
    names = set(per) | set(extra_items)
    rows = []
    ev_total = 0.0
    for name in names:
        mu, unit, src = prices.resolve(name)
        if src == "Basis" and name not in per:
            continue                  # kein Marktpreis bekannt und nie gefunden -> weglassen
        n, tt = per.get(name, (0, 0.0))
        tt_drop = tt / n_d if drops else 0.0
        ev = tt_drop * mu / 100
        ev_total += ev
        rows.append({"res": name, "mu": mu, "src": src, "finds": n, "avg_tt": (tt / n) if n else 0.0,
                     "tt_drop": tt_drop, "ev_drop": ev, "profit_mu": (mu - (be or 0)) if be else None})
    rows.sort(key=lambda r: -r["mu"])
    summary = {"drops": len(drops), "tt_per_drop": tt_per_drop, "cost": cost_per_drop, "breakeven_mu": be,
               "ev_per_drop": ev_total, "profit_per_drop": ev_total - cost_per_drop}
    return summary, rows


def resource_intel(drops, claims, resource):
    """Was deine Daten ueber eine Ressource sagen: Anteil, O Wert, Tiefe."""
    cl = [c for c in claims if c.get("resource") == resource]
    depths = [c["depth"] for c in cl if c.get("depth")]
    n_d = len(drops)
    return {"finds": len(cl), "share": (len(cl) / len(claims) * 100) if claims else 0.0,
            "per_drop": (len(cl) / n_d) if n_d else 0.0,
            "avg_tt": (sum(c.get("tt") or 0 for c in cl) / len(cl)) if cl else 0.0,
            "depth_avg": (sum(depths) / len(depths)) if depths else None,
            "depth_min": min(depths) if depths else None, "depth_max": max(depths) if depths else None,
            "with_pos": sum(1 for c in cl if c.get("x") is not None)}


def depth_near(p, claims, resource, sig=150.0):
    """Gewichtete Tiefe bisheriger Funde der Ressource in der Naehe eines Punktes."""
    num = den = 0.0
    for c in claims:
        if c.get("resource") != resource or not c.get("depth") or c.get("x") is None:
            continue
        w = math.exp(-((c["x"] - p[0]) ** 2 + (c["y"] - p[1]) ** 2) / (2 * sig * sig))
        num += w * c["depth"]
        den += w
    return num / den if den > 0.2 else None


def densify_around(route, idx, center, finder_r, visited):
    """Adaptive Verdichtung: nach einem Fund der Zielressource 6 Nachbarpunkte (Wabe, halber Abstand)
    direkt als naechste Wegpunkte einfuegen - Vorkommen liegen oft in Gruppen."""
    step = math.sqrt(3) * finder_r * 0.6
    new = []
    for k in range(6):
        a = math.pi / 3 * k
        q = (round(center[0] + step * math.cos(a)), round(center[1] + step * math.sin(a)))
        if any(math.hypot(q[0] - v[0], q[1] - v[1]) < finder_r * 0.6 for v in visited):
            continue
        if any(math.hypot(q[0] - r["x"], q[1] - r["y"]) < finder_r * 0.6 for r in route[idx:]):
            continue
        new.append({"x": q[0], "y": q[1], "why": "Verdichtung um Fund", "score": 1})
    if new:
        new = order_route(center, [(n["x"], n["y"]) for n in new])
        new = [{"x": x, "y": y, "why": "Verdichtung um Fund", "score": 1} for x, y in new]
        route[idx:idx] = new
    return len(new)


def route_length(start, pts):
    tot = 0.0
    cur = start
    for p in pts:
        q = (p["x"], p["y"])
        if cur:
            tot += _dist(cur, q)
        cur = q
    return tot


# --- Bildschirmtext lesen (Windows-OCR, ohne Zusatzpakete) ----------------------------
OCR_PS1 = r'''
$ErrorActionPreference = "Stop"
Add-Type -Name D -Namespace W -MemberDefinition '[DllImport("user32.dll")] public static extern bool SetProcessDPIAware();'
[W.D]::SetProcessDPIAware() | Out-Null
Add-Type -AssemblyName System.Drawing, System.Windows.Forms
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($t, $type) { $a = $asTaskGeneric.MakeGenericMethod($type); $n = $a.Invoke($null, @($t)); $n.Wait(-1) | Out-Null; $n.Result }
[Windows.Storage.StorageFile,Windows.Storage,ContentType=WindowsRuntime] | Out-Null
[Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.BitmapDecoder,Windows.Graphics,ContentType=WindowsRuntime] | Out-Null
[Windows.Globalization.Language,Windows.Globalization,ContentType=WindowsRuntime] | Out-Null
$lang = New-Object Windows.Globalization.Language("en-US")
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
if ($engine -eq $null) { $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages() }
$tmp = Join-Path $env:TEMP "eutracker_ocr.png"
[Console]::Out.WriteLine("READY"); [Console]::Out.Flush()
while ($true) {
  $line = [Console]::In.ReadLine()
  if ($line -eq $null -or $line -eq "quit") { break }
  try {
    $p = $line.Split(" ")
    if ($p[0] -eq "find") {
      $out = @()
      foreach ($scr in [System.Windows.Forms.Screen]::AllScreens) {
        $b = $scr.Bounds
        $bmp = New-Object System.Drawing.Bitmap $b.Width, $b.Height
        $g = [System.Drawing.Graphics]::FromImage($bmp)
        $g.CopyFromScreen($b.Left, $b.Top, 0, 0, $bmp.Size); $g.Dispose()
        $sc = 1.0
        $mx = [Windows.Media.Ocr.OcrEngine]::MaxImageDimension
        if ($b.Width -gt $mx -or $b.Height -gt $mx) { $sc = [Math]::Min($mx / $b.Width, $mx / $b.Height) }
        if ($sc -lt 1.0) {
          $sm = New-Object System.Drawing.Bitmap ([int]($b.Width * $sc)), ([int]($b.Height * $sc))
          $g3 = [System.Drawing.Graphics]::FromImage($sm); $g3.DrawImage($bmp, 0, 0, $sm.Width, $sm.Height); $g3.Dispose()
          $bmp.Dispose(); $bmp = $sm
        }
        $bmp.Save($tmp, [System.Drawing.Imaging.ImageFormat]::Png); $bmp.Dispose()
        $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($tmp)) ([Windows.Storage.StorageFile])
        $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
        $dec = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $sb = Await ($dec.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
        $res = Await ($engine.RecognizeAsync($sb)) ([Windows.Media.Ocr.OcrResult])
        $stream.Dispose()
        foreach ($ln in $res.Lines) {
          $x1 = 99999; $y1 = 99999; $x2 = 0; $y2 = 0
          foreach ($w in $ln.Words) { $r = $w.BoundingRect
            if ($r.X -lt $x1) { $x1 = $r.X }; if ($r.Y -lt $y1) { $y1 = $r.Y }
            if ($r.X + $r.Width -gt $x2) { $x2 = $r.X + $r.Width }; if ($r.Y + $r.Height -gt $y2) { $y2 = $r.Y + $r.Height } }
          $out += ("{0},{1},{2},{3};{4}" -f [int]($x1 / $sc + $b.Left), [int]($y1 / $sc + $b.Top), [int](($x2 - $x1) / $sc), [int](($y2 - $y1) / $sc), $ln.Text.Replace("||", " "))
        }
      }
      [Console]::Out.WriteLine("OK " + ($out -join "||"))
    } elseif ($p[0] -eq "render") {
      $parts = $line.Substring(7).Split("|")
      $lines = Get-Content -LiteralPath $parts[0]
      $hd = $lines[0].Split(" ")
      $W = [int]$hd[0]; $H = [int]$hd[1]; $X0 = [double]$hd[2]; $Y0 = [double]$hd[3]; $S = [double]$hd[4]
      $out = New-Object System.Drawing.Bitmap $W, $H, ([System.Drawing.Imaging.PixelFormat]::Format32bppArgb)
      $g = [System.Drawing.Graphics]::FromImage($out)
      $g.Clear([System.Drawing.Color]::Transparent)
      $g.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBilinear
      for ($i = 1; $i -lt $lines.Count; $i++) {
        $f = $lines[$i].Split("|")
        if ($f.Count -lt 4) { continue }
        $sz = [double]$f[3] * $S
        $cx = ([double]$f[1] - $X0) * $S; $cy = ($Y0 - [double]$f[2]) * $S
        try {
          $img = [System.Drawing.Image]::FromFile($f[0])
          $gp = New-Object System.Drawing.Drawing2D.GraphicsPath
          $gp.AddEllipse([single]($cx - $sz / 2), [single]($cy - $sz / 2), [single]$sz, [single]$sz)
          $g.SetClip($gp)
          $g.DrawImage($img, [single]($cx - $sz / 2), [single]($cy - $sz / 2), [single]$sz, [single]$sz)
          $g.ResetClip(); $gp.Dispose(); $img.Dispose()
        } catch { }
      }
      $g.Dispose()
      $out.Save($parts[1], [System.Drawing.Imaging.ImageFormat]::Png); $out.Dispose()
      [Console]::Out.WriteLine("OK")
    } elseif ($p[0] -eq "crop") {
      $x = [int]$p[1]; $y = [int]$p[2]; $w = [int]$p[3]; $h = [int]$p[4]
      $bmp = New-Object System.Drawing.Bitmap $w, $h
      $g = [System.Drawing.Graphics]::FromImage($bmp)
      $g.CopyFromScreen($x, $y, 0, 0, $bmp.Size); $g.Dispose()
      $bmp.Save($line.Substring($line.IndexOf("|") + 1), [System.Drawing.Imaging.ImageFormat]::Png); $bmp.Dispose()
      [Console]::Out.WriteLine("OK")
    } elseif ($p[0] -eq "full") {
      $b = [System.Windows.Forms.SystemInformation]::VirtualScreen
      $bmp = New-Object System.Drawing.Bitmap $b.Width, $b.Height
      $g = [System.Drawing.Graphics]::FromImage($bmp)
      $g.CopyFromScreen($b.Left, $b.Top, 0, 0, $bmp.Size)
      $bmp.Save($line.Substring(5), [System.Drawing.Imaging.ImageFormat]::Png); $g.Dispose(); $bmp.Dispose()
      [Console]::Out.WriteLine("$($b.Left) $($b.Top) $($b.Width) $($b.Height)")
    } else {
      $x = [int]$p[0]; $y = [int]$p[1]; $w = [int]$p[2]; $h = [int]$p[3]; $sc = 3
      $src = New-Object System.Drawing.Bitmap $w, $h
      $g = [System.Drawing.Graphics]::FromImage($src)
      $g.CopyFromScreen($x, $y, 0, 0, $src.Size); $g.Dispose()
      $big = New-Object System.Drawing.Bitmap ($w * $sc), ($h * $sc)
      $g2 = [System.Drawing.Graphics]::FromImage($big)
      $g2.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
      $g2.DrawImage($src, 0, 0, $w * $sc, $h * $sc); $g2.Dispose(); $src.Dispose()
      $big.Save($tmp, [System.Drawing.Imaging.ImageFormat]::Png); $big.Dispose()
      $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($tmp)) ([Windows.Storage.StorageFile])
      $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
      $dec = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
      $sb = Await ($dec.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
      $res = Await ($engine.RecognizeAsync($sb)) ([Windows.Media.Ocr.OcrResult])
      $stream.Dispose()
      $txt = ($res.Lines | ForEach-Object { $_.Text }) -join " | "
      [Console]::Out.WriteLine("OK " + $txt)
    }
  } catch { [Console]::Out.WriteLine("ERR " + $_.Exception.Message) }
  [Console]::Out.Flush()
}
'''


class OcrWorker:
    """Dauerhaft laufende PowerShell mit Windows-OCR (schnell, ~0.2-0.5 s pro Lesung)."""

    def __init__(self):
        self.proc = None
        self.lock = threading.Lock()
        self.error = ""

    def _start(self):
        if os.name != "nt":
            self.error = "OCR nur unter Windows"
            return False
        if self.proc and self.proc.poll() is None:
            return True
        ps1 = APP_DIR / "ocr_helper.ps1"
        try:
            if not ps1.exists() or ps1.read_text(encoding="utf-8") != OCR_PS1:
                ps1.write_text(OCR_PS1, encoding="utf-8")
            self.proc = subprocess.Popen(
                ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(ps1)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                encoding="utf-8", errors="replace", bufsize=1, creationflags=0x08000000)
            first = self.proc.stdout.readline().strip()
            if first != "READY":
                self.error = f"OCR-Start fehlgeschlagen: {first[:120]}"
                self.proc.kill()
                self.proc = None
                return False
            return True
        except Exception as e:
            self.error = f"OCR nicht verfuegbar: {e}"
            self.proc = None
            return False

    def _ask(self, cmd):
        with self.lock:
            if not self._start():
                return None
            try:
                self.proc.stdin.write(cmd + "\n")
                self.proc.stdin.flush()
                return self.proc.stdout.readline().rstrip("\n")
            except Exception as e:
                self.error = str(e)
                self.proc = None
                return None

    def read(self, region):
        """region = [x, y, w, h] in echten Bildschirm-Pixeln -> erkannter Text oder None."""
        x, y, w, h = (int(v) for v in region)
        r = self._ask(f"{x} {y} {max(4, w)} {max(4, h)}")
        if r and r.startswith("OK"):
            return r[3:]
        if r:
            self.error = r
        return None

    def read_pos(self, region):
        """Entropia-HUD 'LON 78852 | 7 MS | LAT 91866': linke und rechte Haelfte getrennt lesen,
        damit die Geschwindigkeit in der Mitte nicht an die Zahl angehaengt wird. -> (x, y, None) oder None"""
        x, y, w, h = (int(v) for v in region)
        full = self.read(region)
        c = parse_hud_coords(full)
        if c:
            return c, full
        lw = int(w * 0.42)
        lt = self.read([x, y, lw, h]) or ""
        rt = self.read([x + w - lw, y, lw, h]) or ""
        nl = [int(n) for n in re.findall(r"\d{4,6}", lt)]
        nr = [int(n) for n in re.findall(r"\d{4,6}", rt)]
        if nl and nr:
            return (nl[0], nr[-1], None), f"{lt} | {rt}"
        return parse_coords(full), full

    def find_lines(self):
        """Ganzen Bildschirm lesen -> [(x, y, w, h, text)] in echten Pixeln."""
        r = self._ask("find")
        if not r or not r.startswith("OK"):
            if r:
                self.error = r
            return []
        out = []
        for part in r[3:].split("||"):
            try:
                box, txt = part.split(";", 1)
                x, y, w, h = (int(v) for v in box.split(","))
                out.append((x, y, w, h, txt))
            except ValueError:
                continue
        return out

    def render(self, listfile, outpath):
        r = self._ask(f"render {listfile}|{outpath}")
        return bool(r and r.startswith("OK"))

    def crop(self, region, path):
        x, y, w, h = (int(v) for v in region)
        r = self._ask(f"crop {x} {y} {w} {h} |{path}")
        return bool(r and r.startswith("OK"))

    def full_screenshot(self, path):
        """-> (left, top, width, height) des virtuellen Bildschirms oder None."""
        r = self._ask(f"full {path}")
        try:
            a = [int(v) for v in r.split()]
            return a if len(a) == 4 else None
        except Exception:
            return None

    def stop(self):
        try:
            if self.proc:
                self.proc.stdin.write("quit\n")
                self.proc.stdin.flush()
        except Exception:
            pass


MARKET_ROWS = {"day": "markup_1d", "week": "markup_7d", "month": "markup_30d", "year": "markup_365d",
               "decade": "markup_3650d"}


def _norm_name(t):
    return re.sub(r"[^a-z0-9()]+", "", (t or "").lower())


def detect_equipped(lines, rect, names, own=()):
    """Ausgeruestetes Item: der Name steht im Spiel unter der Lebensleiste (unten Mitte, Grossbuchstaben).
    Eigene Items (Inventar/Loadouts) haben Vorrang; Nexus-Namen nur bei exakter Uebereinstimmung.
    -> exakter Item-Name oder None."""
    import difflib
    if not names:
        return None
    x0, y0, x1, y1 = rect or (0, 0, 1920, 1080)
    w, h = x1 - x0, y1 - y0
    own_n = {_norm_name(n): n for n in own if n}
    all_n = {_norm_name(n): n for n in names if n}
    for x, y, lw, lh, txt in lines:
        if y < y0 + h * 0.85 or x < x0 + w * 0.25 or x > x0 + w * 0.65:
            continue
        t = _norm_name(txt)
        if len(t) < 5 or re.fullmatch(r"[0-9.()]+(ped)?", t):
            continue
        if t in own_n:
            return own_n[t]
        if t in all_n:
            return all_n[t]
        cm = difflib.get_close_matches(t, list(own_n), 1, 0.88)
        if cm:
            return own_n[cm[0]]
    return None


def parse_market_price(lines, names, window="markup_30d"):
    """Spiel-Fenster 'MARKET PRICE': Item-Name als Ueberschrift, darunter Zeilen DAY/WEEK/MONTH/YEAR/DECADE
    mit Markup-%. -> {item: mu} (Zeitraum wie in den Einstellungen, Standard MONTH)."""
    low = {n.lower(): n for n in names if n}
    rows = {}
    for x, y, w, h, txt in lines:
        t = txt.strip().lower()
        k = t.split(" ")[0] if t else ""
        if k in MARKET_ROWS:
            cy = y + h / 2
            vals = [float(m.group(1).replace(",", ".")) for m in
                    re.finditer(r"(?<![\d.,])(\d{2,6}(?:[.,]\d{1,3})?)\s*%", txt)]
            if not vals:   # Zahl steht als eigene OCR-Zeile rechts daneben
                for x2, y2, w2, h2, t2 in sorted(lines, key=lambda l: l[0]):
                    if x2 > x and abs((y2 + h2 / 2) - cy) < max(h, h2) * 0.6:
                        mm = re.search(r"(?<![\d.,])(\d{2,6}(?:[.,]\d{1,3})?)\s*%", t2)
                        if mm:
                            vals = [float(mm.group(1).replace(",", "."))]
                            break
            if vals and 50 <= vals[0] <= 1000000:
                rows[MARKET_ROWS[k]] = (vals[0], x, y)
    if len(rows) < 2:
        return {}
    top = min(r[2] for r in rows.values())
    lx = min(r[1] for r in rows.values())
    name = None
    for d_, t in sorted(((top - (y + h / 2), txt) for x, y, w, h, txt in lines
                         if 0 < top - (y + h / 2) < 400 and abs(x - lx) < 400), key=lambda a: a[0]):
        tl = re.sub(r"^[^\w(]+|[^\w)]+$", "", re.sub(r"\s+", " ", t).strip()).lower()
        if tl in low:
            name = low[tl]
            if name == name.lower():
                name = " ".join(w_.capitalize() if not re.match(r"^\(?[a-z]\)?$", w_) else w_.upper()
                                for w_ in tl.split(" "))
            break
    if not name:
        return {}
    for k in [window, "markup_30d", "markup_7d", "markup_365d", "markup_1d", "markup_3650d"]:
        if k in rows:
            return {name: rows[k][0]}
    return {}


def parse_auction_mu(lines, names):
    """OCR-Zeilen (Auktion, Item-Info, Markt-Fenster) -> {item: mu%}. Sucht Zeilen mit einer %-Zahl und
    in derselben Bildschirmzeile (links davon oder in derselben Zeile) einen bekannten Item-Namen.
    names: Iterable von Item-Namen (beliebige Schreibweise)."""
    low = {}
    for n in names:
        if n and len(n) >= 4:
            low.setdefault(n.lower(), n)
    pct_rows = []
    for x, y, w, h, txt in lines:
        for m in re.finditer(r"(?<![\d.,])(\d{2,6}(?:[.,]\d{1,3})?)\s*%", txt):
            v = float(m.group(1).replace(",", "."))
            if 90 <= v <= 1000000:
                pct_rows.append((x, y + h / 2, h, txt, m.start(), v))
    if not pct_rows:
        return {}
    hits = {}
    for px, cy, ph, ptxt, pidx, v in pct_rows:
        cands = [(x, txt) for x, y, w, h, txt in lines
                 if abs((y + h / 2) - cy) < max(h, ph) * 0.6 and x <= px]
        # gleiche Zeile: Text vor der Zahl; sonst Zeilen links davon (naechste zuerst)
        texts = [ptxt[:pidx]] + [t for _x, t in sorted(cands, key=lambda c: -c[0]) if t != ptxt]
        found = None
        for t in texts:
            tn = re.sub(r"\s+", " ", t).strip()
            tl = tn.lower()
            if not tl:
                continue
            if tl in low:
                found = low[tl]
            else:
                best = max((k for k in low if len(k) >= 6 and k in tl), key=len, default=None) \
                    if len(low) < 5000 else None
                if best is None:
                    # grosse Namensliste: nur exakte Teilstuecke pruefen (Woerter-Fenster)
                    ws = tl.split(" ")
                    for a in range(len(ws)):
                        for b in range(len(ws), a, -1):
                            k = " ".join(ws[a:b])
                            if k in low and len(k) >= 4:
                                best = k
                                break
                        if best:
                            break
                if best:
                    found = low[best]
            if found:
                break
        if not found and re.search(r"mark ?up|\bmu\b|markt", ptxt, re.I):
            # Item-Info-Fenster: Name steht als eigene Zeile weiter oben
            above = sorted(((cy - (y + h / 2), txt) for x, y, w, h, txt in lines
                            if 0 < cy - (y + h / 2) < 300 and abs(x - px) < 350), key=lambda a_: a_[0])
            for _d, t in above:
                tl = re.sub(r"\s+", " ", t).strip().lower()
                if tl in low:
                    found = low[tl]
                    texts = [t]
                    break
        if found and found not in hits:
            # Schreibweise aus dem Spiel uebernehmen, falls nur die kleingeschriebene Liste bekannt ist
            if found == found.lower():
                for t in texts:
                    mm = re.search(re.escape(found), re.sub(r"\s+", " ", t), re.I)
                    if mm:
                        found = mm.group(0)
                        break
            hits[found] = v
    return hits


OCR_CONFUSE = {"1": "7", "7": "1", "3": "8", "8": "36", "5": "6", "6": "58", "0": "8", "9": "8", "4": "1"}


def plausible_pos(c, last, dt, max_speed=40.0):
    """OCR-Position pruefen: Sprung zu gross? -> Ziffern-Verwechsler (1/7, 3/8 ...) gegen die letzte Position
    ausprobieren. -> (x, y) oder None"""
    if not last:
        return c[0], c[1]
    lim = max(120.0, max_speed * max(dt, 1.0))
    if math.hypot(c[0] - last[0], c[1] - last[1]) <= lim:
        return c[0], c[1]
    def variants(sv, depth):
        out = {sv}
        if depth == 0:
            return out
        for i, ch in enumerate(sv):
            for alt in OCR_CONFUSE.get(ch, ""):
                out |= variants(sv[:i] + alt + sv[i + 1:], depth - 1)
            if len(sv) > 3:                       # OCR hat eine Ziffer zu viel gelesen (z. B. 5078 -> 15078)
                out.add(sv[:i] + sv[i + 1:])
        return out
    best = None
    vx = [int(v) for v in variants(str(c[0]), 2)]
    vy = [int(v) for v in variants(str(c[1]), 2)]
    for x_ in vx:
        if abs(x_ - last[0]) > lim:
            continue
        for y_ in vy:
            d = math.hypot(x_ - last[0], y_ - last[1])
            if d <= lim and (best is None or d < best[0]):
                best = (d, (x_, y_))
    return best[1] if best else None


def parse_hud_coords(text):
    """'LON 78852 7 MS LAT 91866' -> (78852, 91866, None); nur wenn beide Werte sauber getrennt sind."""
    if not text:
        return None
    t = re.sub(r"(?<=\d)[Oo]|[Oo](?=\d)", "0", text)
    lo = re.search(r"(?i)\bL[O0]N\D{0,3}(\d{4,6})(?!\d)\s", t + " ")
    la = re.search(r"(?i)\bLAT\D{0,3}(\d{4,6})(?!\d)", t)
    if not (lo and la):
        return None
    sep = re.search(r"(?i)L[O0]N\D{0,3}\d{4,6}\D+\d{1,2}\s*M\s*/?\s*S", t)   # Tempo sauber getrennt
    has_ms = re.search(r"(?i)\bM\s*/?\s*S\b", t)
    if has_ms and not sep:
        return None          # Tempo evtl. an die Zahl geklebt -> Haelften einzeln lesen
    return int(lo.group(1)), int(la.group(1)), None


def parse_coords(text):
    """Koordinaten aus OCR-Text: erste zwei 4-6-stellige Zahlen = Lon/Lat, optional Hoehe."""
    if not text:
        return None
    t = re.sub(r"(?<=\d)[Oo]|[Oo](?=\d)", "0", text)          # typische OCR-Verwechsler nur neben Ziffern
    t = re.sub(r"(?<=\d)[lI|]|[lI|](?=\d)", "1", t)
    nums = [int(n) for n in re.findall(r"-?\d{1,6}", t)]
    big = [n for n in nums if 1000 <= abs(n) <= 999999]
    if len(big) < 2:
        return None
    i = nums.index(big[1])
    z = nums[i + 1] if i + 1 < len(nums) and abs(nums[i + 1]) < 5000 else None
    return big[0], big[1], z


def find_coord_region(lines, near=None):
    """Aus allen Textzeilen des Bildschirms die Koordinaten-Anzeige finden -> (region, coords) oder None.
    Bevorzugt Zeilen mit Lon/Lat-Woertern und Werte nahe einer bekannten Position."""
    best = None
    for x, y, w, h, txt in lines:
        c = parse_coords(txt)
        if not c:
            continue
        score = 1.0
        low = txt.lower()
        if "lon" in low and "lat" in low:
            score += 6
        elif any(k in low for k in ("lon", "lat", "pos", "x:", "y:")):
            score += 2
        if re.search(r"\d{4,6}\s*,\s*\d{4,6}", txt):
            score += 1
        if "ped" in low or "%" in low:
            score -= 2
        if near and math.hypot(c[0] - near[0], c[1] - near[1]) < 3000:
            score += 3
        if w > 600:
            score -= 1
        if best is None or score > best[0]:
            pad = max(6, h // 2)
            best = (score, [x - pad, y - pad, w + 2 * pad + 40, h + 2 * pad], c)
    if best and best[0] >= 1:
        return best[1], best[2]
    return None


SIZE_WORDS = ["Tiny", "Small", "Poor", "Modest", "Average", "Medium", "Ample", "Large", "Great", "Plenty",
              "Very Large", "Substantial", "Huge", "Massive", "Enormous", "Immense", "Gigantic", "Colossal",
              "Vast", "Monumental", "Mammoth", "Titanic", "Mighty", "Mother Lode", "Abundant", "Extremely Large"]


def parse_finder_panel(text):
    """Groesse und Tiefe aus dem Finder-/Deed-Text lesen (so gut es geht)."""
    out = {}
    if not text:
        return out
    m = re.search(r"(?i)depth\D{0,6}(\d+(?:[.,]\d+)?)", text) or re.search(r"(\d+(?:[.,]\d+)?)\s*m\b", text)
    if m:
        out["depth"] = float(m.group(1).replace(",", "."))
    for w in sorted(SIZE_WORDS, key=len, reverse=True):
        mm = re.search(rf"(?i)\b{re.escape(w)}\b\s*\(?\s*(\d+)?", text)
        if mm:
            out["size"] = w + (f" ({mm.group(1)})" if mm.group(1) else "")
            break
    return out


# ----------------------------------------------------------------- GUI
def fmt_ped(v, sign=False):
    """Kleine Betraege mit 4 Nachkommastellen (wie Artemis), grosse mit 2."""
    d = 4 if abs(v) < 10 else 2
    return f"{v:+.{d}f}" if sign else f"{v:.{d}f}"


def fmt_time(sec):
    sec = int(sec)
    return f"{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def take_screenshot(path):
    """Ganzen Bildschirm (alle Monitore) per PowerShell/.NET als PNG speichern - ohne Zusatzpakete."""
    if os.name != "nt":
        return False
    p = str(path).replace("'", "''")
    ps = ("Add-Type -Name D -Namespace W -MemberDefinition '[DllImport(\"user32.dll\")] public static extern "
          "bool SetProcessDPIAware();'; [W.D]::SetProcessDPIAware() | Out-Null; "
          "Add-Type -AssemblyName System.Windows.Forms,System.Drawing; "
          "$b=[System.Windows.Forms.SystemInformation]::VirtualScreen; "
          "$bmp=New-Object System.Drawing.Bitmap $b.Width,$b.Height; "
          "$g=[System.Drawing.Graphics]::FromImage($bmp); "
          "$g.CopyFromScreen($b.Left,$b.Top,0,0,$bmp.Size); "
          f"$bmp.Save('{p}',[System.Drawing.Imaging.ImageFormat]::Png); $g.Dispose(); $bmp.Dispose()")
    try:
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                        "-Command", ps], timeout=30, creationflags=0x08000000,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return Path(path).exists()
    except Exception:
        return False


# ---- Karten von ripcraze.com (Bild + Welt-Ausdehnung aus dem Ripcraze-Kartencode) ----
RIPCRAZE = "https://ripcraze.com"
RIPCRAZE_MAPS = {   # Planet: (Dateiname-Anfang, bekannter Pfad, left, top, right, bottom)
    "Calypso": ("Calypso-new-ui-map", "/static/media/Calypso-new-ui-map.B5b4pxEP.webp", 16384, 98304, 90112, 24576),
    "Aris": ("Aris-new-ui-map", "/static/media/Aris-new-ui-map.D5ZVcQAY.webp", 32768, 24576, 40960, 0),
    "Setesh": ("Setesh-new-ui-map", "/static/media/Setesh-new-ui-map.CHIYkvOu.webp", 65536, 73728, 73728, 65536),
    "Rocktropia": ("Rocktropia-map-new", "/static/media/Rocktropia-map-new.iWcn2XzR.webp", 131073, 98304, 139264, 81920),
    "Cyrene": ("Cyrene-map-new", "/static/media/Cyrene-map-new.CracPwwU.webp", 131072, 81920, 139264, 73728),
    "Arkadia": ("Arkadia", "/static/media/Arkadia.DQgBTKvr.webp", 8192, 32768, 32768, 8193),
}
INSTANCE_ZONE = "Instanz"


def planet_of(x, y, prefer=None, margin=600):
    """Planet anhand der Koordinaten (Kartengrenzen). None = ausserhalb jeder Planetenkarte (Instanz/Hoehle)."""
    order = ([prefer] if prefer in RIPCRAZE_MAPS else []) + [k for k in RIPCRAZE_MAPS if k != prefer]
    for pl in order:
        _s, _p, left, top, right, bottom = RIPCRAZE_MAPS[pl]
        if left - margin <= x <= right + margin and min(top, bottom) - margin <= y <= max(top, bottom) + margin:
            return pl
    return None


_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131 Safari/537.36"


def _mlog(where, msg):
    try:
        with open(APP_DIR / "fehler.log", "a", encoding="utf-8") as f:
            f.write(f"\n[{datetime.now():%Y-%m-%d %H:%M:%S}] {where}\n{msg}\n")
    except OSError:
        pass


def _http_get(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def ripcraze_find_url(planet):
    """Aktuellen Bildpfad suchen (Ripcraze haengt bei jedem Update einen neuen Hash an)."""
    stem = RIPCRAZE_MAPS[planet][0]
    html = _http_get(RIPCRAZE + "/").decode("utf-8", "replace")
    for js in re.findall(r'/static/js/[\w.\-]+\.js', html):
        try:
            txt = _http_get(RIPCRAZE + js).decode("utf-8", "replace")
        except Exception:
            continue
        for chunk in [txt] + [_http_get(RIPCRAZE + "/static/js/" + c).decode("utf-8", "replace")
                              for c in set(re.findall(r'(EntropiaMaps\.[\w\-]+\.chunk\.js)', txt))]:
            m = re.search(r'/static/media/' + re.escape(stem) + r'\.[\w\-]+\.webp', chunk)
            if m:
                return m.group(0)
    return None


def webp_to_png(src, dst):
    """WebP -> PNG ueber den Windows-Bildcodec (WPF/WIC). Gibt (breite, hoehe) zurueck oder None."""
    if os.name != "nt":
        return None
    a, b = str(src).replace("'", "''"), str(dst).replace("'", "''")
    ps = ("Add-Type -AssemblyName PresentationCore; "
          f"$s=[IO.File]::OpenRead('{a}'); "
          "$d=[Windows.Media.Imaging.BitmapDecoder]::Create($s,[Windows.Media.Imaging.BitmapCreateOptions]::None,"
          "[Windows.Media.Imaging.BitmapCacheOption]::OnLoad); $f=$d.Frames[0]; "
          "$e=New-Object Windows.Media.Imaging.PngBitmapEncoder; "
          "$e.Frames.Add([Windows.Media.Imaging.BitmapFrame]::Create($f)); "
          f"$o=[IO.File]::Create('{b}'); $e.Save($o); $o.Close(); $s.Close(); "
          "Write-Output ('SIZE ' + $f.PixelWidth + ' ' + $f.PixelHeight)")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                            "-Command", ps], timeout=180, creationflags=0x08000000,
                           capture_output=True, text=True)
        m = re.search(r"SIZE (\d+) (\d+)", r.stdout or "")
        if m and Path(dst).exists():
            return int(m.group(1)), int(m.group(2))
        _mlog("webp_to_png", (r.stderr or r.stdout or "")[-800:])
    except Exception as ex:
        _mlog("webp_to_png", repr(ex))
    return None


def ripcraze_download(planet):
    """Karte holen, in PNG umwandeln und mit den Weltkoordinaten verknuepfen.
    Rueckgabe: dict fuer cfg['map_images'][planet] oder Fehlertext."""
    if planet not in RIPCRAZE_MAPS:
        return f"Für {planet} gibt es keine Ripcraze-Karte."
    _stem, path, left, top, right, bottom = RIPCRAZE_MAPS[planet]
    data = None
    for attempt in (path, None):
        try:
            if attempt is None:
                attempt = ripcraze_find_url(planet)
                if not attempt:
                    break
            data = _http_get(RIPCRAZE + attempt, timeout=120)
            if data[:4] == b"RIFF":
                break
            data = None
        except Exception as ex:
            _mlog("ripcraze_download", repr(ex))
            data = None
    if not data:
        return "Konnte die Karte nicht von ripcraze.com laden."
    safe = re.sub(r"[^A-Za-z0-9]+", "_", planet)
    wp = APP_DIR / f"ripcraze_{safe}.webp"
    png = APP_DIR / f"ripcraze_{safe}.png"
    wp.write_bytes(data)
    size = webp_to_png(wp, png)
    if not size:
        return "Windows konnte das WebP-Bild nicht umwandeln (WebP-Bilderweiterung fehlt?)."
    try:
        wp.unlink()
    except OSError:
        pass
    w, h = size
    return {"file": png.name, "src": "ripcraze",
            "cal": [[0, 0, left, top], [w, h, right, bottom]]}


# ----------------------------------------------------------------- Sprache (Deutsch / English)
APP_NAME = "Entropia Tracker from Pax"
APP_VERSION = "1.0"
GITHUB_REPO = "Paxhou/entropia-tracker-from-pax"
RELEASES_URL = f"https://github.com/{GITHUB_REPO}/releases"


def _ver_tuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", str(v))[:4]) or (0,)


def check_latest_release(timeout=8):
    """Neueste Release-Version von GitHub (oder None)."""
    try:
        req = urllib.request.Request(f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest",
                                     headers={"User-Agent": APP_NAME, "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8"))
        tag = d.get("tag_name") or ""
        if tag and _ver_tuple(tag) > _ver_tuple(APP_VERSION):
            return tag
    except Exception:
        pass
    return None
LANG = "de"
I18N_EN = {
# Navigation / Seiten
"⬆ Update verfügbar": "⬆ Update available", "DASHBOARD": "DASHBOARD", "DETAILS": "DETAILS", "SESSIONS": "SESSIONS", "SKILLS": "SKILLS", "MOBS": "MOBS",
"LOADOUTS": "LOADOUTS", "INVENTAR": "INVENTORY", "MINING": "MINING", "FISHING": "FISHING",
"TRADE-RADAR": "TRADE RADAR", "EINSTELLUNGEN": "SETTINGS",
# Buttons / allgemein
"Abbrechen": "Cancel", "Aktualisieren": "Refresh", "Speichern": "Save", "Löschen": "Delete", "Schließen": "Close",
"Übernehmen": "Apply", "Umbenennen": "Rename", "Bearbeiten": "Edit", "Hinzufügen": "Add", "Entfernen": "Remove",
"Fortsetzen": "Resume", "Neue Session": "New session", "Session starten": "Start session", "SESSION STARTEN": "START SESSION",
"Stop & speichern": "Stop & save", "Pause": "Pause", "Pausiert": "Paused",
"zurück": "back", "Übersicht": "Overview", "Benutzen": "Use", "Duplizieren": "Duplicate", "Neu": "New",
"Speichern & benutzen": "Save & use", "Ändern": "Change", "Setzen": "Set", "Ordner öffnen": "Open folder",
"Jetzt aktualisieren": "Update now", "Tracker neu starten": "Restart tracker", "Hauptfenster zeigen": "Show main window",
"Liste leeren": "Clear list", "Auswahl löschen": "Delete selection", "Alle Sessions": "All sessions",
"Sessions ansehen": "View sessions", "Alle Loadouts": "All loadouts", "Deine Loadouts": "Your loadouts",
"DEINE LOADOUTS": "YOUR LOADOUTS", "Als CSV exportieren (Excel)": "Export as CSV (Excel)",
"Auswertung je Loadout": "Results per loadout", "Kauf nachtragen": "Add purchase", "MU in ein Loadout": "MU into a loadout",
"Verkauf rückgängig": "Undo sale", "Konto-Import": "Account import", "Abschnitt beenden": "End segment",
"Abschnitt": "Segment", "Loot bearbeiten": "Edit loot", "Zusammenführen": "Merge", "Item übernehmen": "Add item",
"weiteres Item": "another item", "Item entfernen": "Remove item", "Buchen": "Book", "Kosten PED": "cost PED",
"Aktionen": "actions",
# Zustand
"LIVE": "LIVE", "PAUSE": "PAUSED", "GESTOPPT": "STOPPED", "GESPEICHERT": "SAVED", "AUFNAHME": "RECORDING",
"IM KAMPF": "IN COMBAT", "NICHT IM KAMPF": "NOT IN COMBAT", "nicht gespeichert": "not saved",
"BEREIT · Auto-Start beim ersten Schuss": "READY · auto-start on first shot", "BEREIT": "READY",
"Keine Session": "No session", "keine Session": "no session", "Laufende Session": "Running session",
"Letzte Session": "Last session", "Session fortgesetzt": "Session resumed",
"Noch keine Sessions": "No sessions yet", "Noch keine gespeicherten Sessions.": "No saved sessions yet.",
# Kennzahlen
"Kosten gesamt": "Total cost", "Kosten": "Cost", "Gewinn inkl. MU": "Profit incl. MU", "Gewinn (TT)": "Profit (TT)",
"Gewinn (Marktwert)": "Profit (market value)", "Gewinn": "Profit", "Return inkl. MU": "Return incl. MU",
"Return (TT)": "Return (TT)", "Bilanz inkl. MU": "Balance incl. MU", "TT-Bilanz": "TT balance", "Bilanz": "Balance",
"Wert inkl. MU": "Value incl. MU", "MU-Aufschlag": "MU markup", "Loot inkl. MU": "Loot incl. MU",
"Loot dieser Session": "Loot of this session", "Loot TT": "Loot TT", "Loot (Marktwert)": "Loot (market value)",
"Marktwert": "Market value", "Umgesetzt": "Cycled", "Dauer": "Duration", "Laufzeit": "Runtime", "Kampfzeit": "Combat time",
"Trefferquote": "Hit rate", "Schaden": "Damage", "Heilung": "Healing", "Rüstung": "Armor", "Waffe & Werkzeug": "Weapon & tool",
"Waffe": "Weapon", "Werkzeug": "Tool", "Extra": "Extra", "Sonden": "Probes", "Extraktor": "Extractor",
"Kosten & Ertrag": "Cost & return", "Bester Kill": "Best kill", "Ø Loot / Kill": "Avg loot / kill", "Tode": "Deaths",
"Lifetime Return": "Lifetime return", "Lifetime Gewinn": "Lifetime profit", "Zeit getrackt": "Time tracked",
"Realisiert": "Realized", "nur echte Verkäufe": "real sales only", "pro Session": "per session",
"Lifetime-Return im Verlauf": "Lifetime return over time", "Nach Modus (inkl. Markup)": "By mode (incl. markup)",
"Inventarwert im Verlauf": "Inventory value over time", "Veränderung im Zeitraum": "Change in period",
"Messpunkte": "data points", "Punkte = einzelne Sessions": "Dots = single sessions", "Hoch": "High", "Tief": "Low",
"Return pro Session · letzte 12": "Return per session · last 12", "Wohin die PED gehen": "Where your PED go",
"Top Items": "Top items", "Top-Skills": "Top skills", "Größte Zuwächse": "Biggest gains", "Letzte Loots": "Recent loot",
"Letzte Sessions": "Recent sessions", "Live-Ereignisse": "Live events", "Jeder Kill": "Every kill",
"Diese Session": "This session", "Gesamt": "Total", "Pro Stunde": "Per hour", "Pro 100 PED Umsatz": "Per 100 PED cycled",
"Skill-Zuwachs": "Skill gain", "Was die Skills im Spiel bringen – Verlauf je Woche": "What your skills do in game – weekly",
"Woche": "Week", "Skills an diesem Mob (je 100 PED Einsatz)": "Skills on this mob (per 100 PED spent)",
"Drop-Tabelle aus": "Drop table from", "Drop-Chance": "Drop chance", "Ø Menge": "Avg qty", "Anteil am Loot": "Share of loot",
"Kills": "Kills", "Ø Kosten": "Avg cost", "Skill/Kill": "Skill/kill", "Funde": "Finds", "Claims aus": "claims from",
# Inventar
"Inventar & Bilanz": "Inventory & balance", "Menge": "Qty", "Wert/Stk": "Value/pc", "Wert gesamt": "Total value",
"Quelle": "Source", "Wo": "Where", "Verkäufe / Verbrauch": "Sales / usage", "Verkauft (Auktion/Handel)": "Sold (auction/trade)",
"An TT verkauft": "Sold to TT", "Verbraucht": "Used up", "Verkaufspreis PED (gesamt):": "Sale price PED (total):",
"Menge:": "Qty:", "Nebenkosten (Reparatur, Teleport, Missionen …)": "Other costs (repair, teleport, missions …)",
"Notiz": "Note", "Käufe": "Purchases", "Bezahlt": "Paid", "Sortieren:": "Sort:", "Ort / Planet:": "Location / planet:",
"Alle Orte": "All locations", "Alle": "All", "Waffen": "Weapons", "Angeln": "Fishing", "Ressourcen": "Resources",
"Materialien": "Materials", "Fische": "Fish", "Blueprints": "Blueprints", "Kleidung": "Clothing", "Fahrzeuge": "Vehicles",
"Sonstiges": "Other", "dabei": "carried", "Lager": "Storage", "Gebundenes Kapital": "Tied-up capital",
"REALISIERTES ERGEBNIS": "REALIZED RESULT", "Realisierte Erlöse": "Realized revenue", "Nebenkosten": "Other costs",
"Kosten gesamt (alle Sessions)": "Total cost (all sessions)",
# Loadouts
"Loadout": "Loadout", "Loadouts": "Loadouts", "Kosten/Aktion PED": "Cost/action PED", "pro Drop": "per drop",
"pro Abbau": "per extraction", "pro Schuss": "per shot", "Gesamt pro Drop": "Total per drop",
"Noch keine Loadouts – oben links auf LOADOUTS": "No loadouts yet – click LOADOUTS on the left",
"In Datenbank suchen": "Search database", "Automatisch suchen": "Search automatically",
"nichts gefunden – Werte bitte von Hand eintragen": "nothing found – please enter values manually",
"Decay nicht gefunden – bitte prüfen": "Decay not found – please check", "mind. 2 Buchstaben eingeben": "type at least 2 letters",
"suche …": "searching …", "Suche läuft …": "Searching …", "Lade Details …": "Loading details …",
# Mining / Karte
"Mining-Suche": "Mining search", "Karte / Overlay": "Map / overlay", "Karte": "Map", "Route planen": "Plan route",
"Aktuelle Position": "Current position", "Aktuelle Route": "Current route", "Gebiet löschen": "Clear area",
"Gebiet auf Karte zeichnen": "Draw area on map", "Gebiet": "Area", "Kreis um Position": "Circle around position",
"Ich will minen": "I want to mine", "Planet für Koordinaten": "Planet for coordinates", "Finder-Radius": "Finder radius",
"Radar-Bereich wählen": "Choose radar area", "Finder-Bereich wählen": "Choose finder area",
"Bereich von Hand wählen": "Choose area manually", "OCR testen": "Test OCR", "Test-Screenshot": "Test screenshot",
"Alte Funde aus chat.log importieren": "Import old finds from chat.log",
"Ressourcen – was du wo wie oft findest": "Resources – what you find where and how often",
"Position – woher der Tracker weiß, wo du bist": "Position – how the tracker knows where you are",
"Live-Position + Laufspur (alle 2 s)": "Live position + trail (every 2 s)",
"Karte automatisch aus dem Radar aufbauen": "Build map from radar automatically",
"Mausrad = Zoom · Ziehen = Verschieben · ⌖ = zur Position": "Wheel = zoom · drag = pan · ⌖ = go to position",
"Nächsten Wegpunkt kopieren": "Copy next waypoint", "bei Ankunft nächsten Wegpunkt automatisch kopieren": "copy next waypoint on arrival",
"Hotspots zuerst (nach bisherigen Funden der Ressource)": "Hotspots first (by previous finds of the resource)",
"Markup-Check – ab welchem MU lohnt sich Mining mit deinem Setup?": "Markup check – from which MU does mining pay off with your setup?",
"Kosten pro Drop": "Cost per drop", "Break-even-Markup": "Break-even markup", "kein Preis": "no price",
"Deine Funde": "Your finds", "über Break-even": "above break-even", "Wert/Drop": "Value/drop",
# Angeln
"Beißt jetzt": "Biting now", "Kommt bald (nächste 4 Spielstunden)": "Coming soon (next 4 game hours)",
"Spielzeit jetzt": "Game time now", "SPIELZEIT": "GAME TIME", "Köder-Tiefe": "Bait depth", "Gewässer": "Water",
"Deine Fänge (alle Zeiten)": "Your catches (all time)", "Fänge": "Catches", "Fang": "Catch",
# HUD / Popups
"Popups (Kill / Claim / Fang / Global)": "Popups (kill / claim / catch / global)", "Ton bei großen Treffern": "Sound on big hits",
"Popup-Einstellungen": "Popup settings", "Layout: Leiste": "Layout: bar", "HUD ausblenden": "Hide HUD",
"MU automatisch lesen (Auktion / Item-Info im Spiel)": "Read MU automatically (auction / item info in game)",
"Sweat-Flaschen": "Sweat bottles", "Flaschen/h": "Bottles/h", "Ø Flaschen/Pull": "Avg bottles/pull",
"Letzter Pull": "Last pull", "Claim-Quote": "Claim rate", "Drops (Mining)": "Drops (mining)", "Fänge/h": "Catches/h",
"Gebunden gesamt": "Tied up total", "Realisiert gesamt": "Realized total", "Kosten PED": "Cost PED",
# Sonstiges
"Modus:": "Mode:", "MODUS": "MODE", "Name:": "Name:", "Notiz:": "Note:", "Zeitraum:": "Period:", "Daten": "Data",
"nur Session": "session only", "Ton": "Sound", "Mob": "Mob", "Planet": "Planet", "Unbekannt": "Unknown",
"Kurve erscheint nach den ersten Minuten": "Chart appears after the first minutes",
"Suche: Name, Loadout, Item · Doppelklick = umbenennen": "Search: name, loadout, item · double-click = rename",
"Ab zwei Sessions mit Kosten erscheint hier der Verlauf.": "The chart appears after two sessions with costs.",
"Noch zu wenig Messpunkte": "Not enough data points yet", "Gespeichert": "Saved", "gespeichert": "saved",
"Fehler": "Error", "Hinweis": "Note", "automatisch": "automatic", "manuell": "manual", "erkannt": "detected",
"Ja": "Yes", "Nein": "No", "Sprache": "Language", "Erz": "Ore", "Sonde(n)": "probe(s)",
"Weiter": "Continue", "läuft": "running", "Laufende Session speichern?": "Save running session?",
'Swunt-Wecker: Sekunden einstellen …': 'Swunt alarm: set seconds …',
'+ weiteres Item': '+ another item',
'davon im Kampf': 'of it in combat',
'Baue .exe im Hintergrund …': 'Building .exe in the background …',
'Bereich zu klein – nochmal ziehen': 'Area too small – drag again',
'Bitte als HH:MM eintragen, z. B. 21:30.': 'Please enter as HH:MM, e.g. 21:30.',
'Bitte den erzielten Verkaufspreis eintragen.': 'Please enter the achieved sale price.',
'Bitte eine Ressource wählen.': 'Please choose a resource.',
'Bitte einen Betrag in PED (> 0) eintragen.': 'Please enter an amount in PED (> 0).',
'Bitte einen Namen eingeben.': 'Please enter a name.',
"Bitte unten in 'Verkäufe / Verbrauch' eine Buchung auswählen.": "Please select an entry below in 'Sales / usage'.",
"Bitte zuerst die Zeile 'Shrapnel' auswählen.": "Please select the 'Shrapnel' row first.",
'Bitte zuerst ein Item auswählen.': 'Please select an item first.',
'Bitte zuerst ein Loadout auswählen.': 'Please select a loadout first.',
'Bitte zuerst ein Rechteck ziehen.': 'Please drag a rectangle first.',
'Bitte zuerst einen Kauf auswählen.': 'Please select a purchase first.',
'Das ist ein Abschnitt einer anderen Session – Abschnitte': 'This is a segment of another session – segments',
'Decay nicht gefunden – bitte prüfen/ergänzen.': 'Decay not found – please check/add it.',
'Der 2. Punkt braucht andere Koordinaten als der erste': 'The 2nd point needs different coordinates than the first',
'Der 2. Punkt liegt zu nah am ersten – bitte weiter entfernt klicken.': 'The 2nd point is too close to the first – please click further away.',
'Einstellungen gespeichert': 'Settings saved',
'Entropia Tracker – keine Session (▶ oder Start)': 'Entropia Tracker – no session (▶ or Start)',
'Entropia Universe ist eine Marke von MindArk. Kein offizielles Tool.': 'Entropia Universe is a trademark of MindArk. Not an official tool.',
'Erhalten, aber nicht als Loot gezählt': 'Received, but not counted as loot',
'Es läuft keine Session. Der Tracker startet sie beim ersten Schuss,': 'No session running. The tracker starts one at the first shot,',
'Es läuft schon eine Session – bitte zuerst beenden.': 'A session is already running – please stop it first.',
'F7: zuerst unter MINING → Position & OCR den Koordinaten-Bereich wählen': 'F7: first choose the coordinate area under MINING → Position & OCR',
'Für diesen Kauf ist kein TT-Wert eingetragen – bitte erst TT eintragen': 'No TT value entered for this purchase – please enter TT first',
'Gebiet braucht mindestens 3 Ecken.': 'An area needs at least 3 corners.',
'Gebiet zeichnen: in der Karte Eckpunkte anklicken, Rechtsklick = fertig, Esc = abbrechen': 'Draw area: click corners on the map, right-click = done, Esc = cancel',
'Gebiets-Route': 'Area route',
'Im Gebiet ist schon alles beprobt (oder es ist zu klein).': 'Everything in the area is already probed (or it is too small).',
'Im Umkreis ist schon alles erkundet – Radius vergrößern.': 'Everything nearby is already explored – increase the radius.',
'In der Zwischenablage ist kein Inventar.': 'There is no inventory in the clipboard.',
'Item-Name:': 'Item name:',
'Kalibrieren: Punkt 1 auf dem Kartenbild anklicken (z. B. deine Position)': 'Calibrate: click point 1 on the map image (e.g. your position)',
'Karte kalibriert – Funde, Spur und Position liegen jetzt auf der Spielkarte': 'Map calibrated – finds, trail and position are now on the game map',
"Kein chat.log gesetzt – 'Log-Datei…' klicken": "No chat.log set – click 'Log file…'",
"Keine Menge im Bestand – bitte 'Wert/Stk' nutzen.": "No quantity in stock – please use 'Value/pc'.",
'Keine aktuelle Position bekannt.': 'No current position known.',
'Position lesen (F7) oder Start-X/Y eintragen.': 'Read position (F7) or enter start X/Y.',
'Keine laufende Session. Gespeicherte Sessions:': 'No running session. Saved sessions:',
'Lese Markups vom Bildschirm …': 'Reading markups from screen …',
'Lese chat.log … (kann ein paar Sekunden dauern)': 'Reading chat.log … (may take a few seconds)',
'Mining-Karte': 'Mining map',
'Name für diesen Abschnitt (z. B. Mob, Spot, Test):': 'Name for this segment (e.g. mob, spot, test):',
'MU aus dem Spiel übernommen': 'MU taken from game',
'Neue Version erkannt – starte neu …': 'New version detected – restarting …',
'Neuer Name:': 'New name:',
'Neuer Tag – Dauer-Tracking läuft in einer neuen Tages-Session weiter': 'New day – continuous tracking continues in a new daily session',
'Noch keine Funde mit Position.': 'No finds with position yet.',
'Position einrichten unter MINING → Position & OCR,': 'Set up position under MINING → Position & OCR,',
'Noch keine Route geplant.': 'No route planned yet.',
'Noch zu wenig Messpunkte – der Wert wird ab jetzt alle 10 Minuten festgehalten.': 'Not enough data points yet – the value is recorded every 10 minutes from now on.',
'Punkt 2 anklicken – möglichst weit vom ersten entfernt (z. B. ein Teleporter)': 'Click point 2 – as far as possible from the first (e.g. a teleporter)',
'Radar-Bereich gespeichert – beim Laufen wird die Karte jetzt automatisch aufgebaut': 'Radar area saved – the map now builds itself while you walk',
'Radar-Maßstab gespeichert': 'Radar scale saved',
'Route fertig!': 'Route done!',
'Slot wählen und mind. 2 Buchstaben vom Item-Namen eingeben.': 'Choose a slot and type at least 2 letters of the item name.',
'Speichere Kartenbild …': 'Saving map image …',
'Spielzeit gesetzt': 'Game time set',
'Suche die Koordinaten-Anzeige auf dem Bildschirm …': 'Searching the coordinate display on screen …',
'Welche Koordinaten hat dieser Punkt? (X, Y)': 'What coordinates does this point have? (X, Y)',
'Zuerst mit 🗺+ die Spielkarte übernehmen.': 'First load the game map with 🗺+.',
'automatisch aufbauen': 'build automatically',
'unbekannt – F7 drücken (Bildschirm lesen) oder Positions-Link im Chat posten': 'unknown – press F7 (read screen) or post a position link in chat',
'○ NICHT IM KAMPF': '○ NOT IN COMBAT',
'● IM KAMPF': '● IN COMBAT',
'● Aufnahme': '● Recording',
'● nicht gespeichert': '● not saved',
'◧ Abschnitt': '◧ Segment',
'◼ Abschnitt beenden': '◼ End segment',
'✎ Eckpunkte anklicken · Rechtsklick = fertig · Esc = abbrechen': '✎ Click corners · right-click = done · Esc = cancel',
'▶ Weiter': '▶ Continue',
'Nach Updates suchen': 'Check for updates',
'Du hast die neueste Version': 'You have the latest version',
'🐞 Fehler melden / Idee': '🐞 Report bug / idea',
'beim Start prüfen': 'check on start',
'Version / Feedback': 'Version / Feedback',
'Auswertung': 'Analysis',
'Mining-Läufe im Vergleich': 'Mining runs compared',
'Hotspots – wo deine Drops am meisten bringen': 'Hotspots – where your drops pay best',
'Rastergröße (m):': 'Grid size (m):',
'Mitte (X, Y)': 'Center (X, Y)',
'Top-Ressource': 'Top resource',
'Summe TT': 'Total TT',
'Treffer': 'Hits',
'Noch keine gespeicherten Mining-Sessions.': 'No saved mining sessions yet.',
'Hotspot kopiert': 'Hotspot copied',
'Noch zu wenige Drops mit Position (Position & OCR einrichten).': 'Too few drops with position yet (set up Position & OCR).',
'Nur Gebiete mit mind. 3 Drops.': 'Only areas with at least 3 drops.',
'Doppelklick = Wegpunkt in die Zwischenablage. Zeitraum oben rechts umschaltbar.': 'Double-click = waypoint to clipboard. Period switchable top right.',
'Instanz/Höhle erkannt – Position wird nicht auf die Planetenkarte übertragen': 'Instance/cave detected – position is not put on the planet map',
'Return TT': 'Return TT',
'Return MU': 'Return MU',
}

_TR_RE = None


def tr(text):
    """Deutsche Oberflaechentexte ins Englische uebersetzen (nur wenn Englisch gewaehlt ist)."""
    global _TR_RE
    if LANG != "en" or not isinstance(text, str) or not text:
        return text
    if text in I18N_EN:
        return I18N_EN[text]
    if _TR_RE is None:
        keys = sorted((k for k in I18N_EN if len(k) >= 4 and k not in ("läuft", "Weiter")), key=len, reverse=True)
        _TR_RE = re.compile(r"(?<![A-Za-zÄÖÜäöüß])(" + "|".join(re.escape(k) for k in keys) + r")(?![A-Za-zÄÖÜäöüß])")
    return _TR_RE.sub(lambda m: I18N_EN.get(m.group(1), m.group(1)), text)


def install_translation(tk, ttk, messagebox, simpledialog):
    try:
        _install_translation(tk, ttk, messagebox, simpledialog)
    except Exception:
        pass   # Uebersetzung ist Komfort - niemals den Start verhindern


def _install_translation(tk, ttk, messagebox, simpledialog):
    """Alle Texte der Oberflaeche beim Anzeigen uebersetzen (Labels, Buttons, Menues, Dialoge, Tabellenkoepfe)."""
    def wrap_init(cls):
        orig = cls.__init__

        def init(self, *a, **kw):
            for k in ("text", "label"):
                if k in kw:
                    kw[k] = tr(kw[k])
            orig(self, *a, **kw)
        cls.__init__ = init

    def wrap_cfg(cls):
        for nm in ("configure", "config"):
            orig = getattr(cls, nm)

            def cfg_(self, cnf=None, _o=orig, **kw):
                if "text" in kw:
                    kw["text"] = tr(kw["text"])
                return _o(self, cnf, **kw)
            setattr(cls, nm, cfg_)
    for c in (tk.Label, tk.Button, tk.Checkbutton, tk.Radiobutton, tk.LabelFrame):
        wrap_init(c)
        wrap_cfg(c)
    for nm in ("add_command", "add_checkbutton", "add_radiobutton", "add_cascade"):
        o_ = getattr(tk.Menu, nm)

        def m_(self, cnf=None, _o=o_, **kw):
            if "label" in kw:
                kw["label"] = tr(kw["label"])
            return _o(self, cnf or {}, **kw)
        setattr(tk.Menu, nm, m_)
    oh = ttk.Treeview.heading

    def heading(self, column, option=None, **kw):
        if "text" in kw:
            kw["text"] = tr(kw["text"])
        return oh(self, column, option, **kw)
    ttk.Treeview.heading = heading
    oct_ = tk.Canvas.create_text

    def create_text(self, *a, **kw):
        if "text" in kw:
            kw["text"] = tr(kw["text"])
        return oct_(self, *a, **kw)
    tk.Canvas.create_text = create_text
    ot = tk.Wm.title

    def title(self, string=None):
        return ot(self, tr(string) if string else string)
    tk.Wm.title = title
    tk.Wm.wm_title = title
    for nm in ("showinfo", "showwarning", "showerror", "askyesno", "askokcancel", "askyesnocancel"):
        o_ = getattr(messagebox, nm)

        def mb(title=None, message=None, _o=o_, **kw):
            return _o(tr(title), tr(message), **kw)
        setattr(messagebox, nm, mb)
    for nm in ("askstring", "askinteger", "askfloat"):
        o_ = getattr(simpledialog, nm)

        def sd(title, prompt, _o=o_, **kw):
            return _o(tr(title), tr(prompt), **kw)
        setattr(simpledialog, nm, sd)


def show_launcher(cfg):
    """Startfenster: Sprache waehlen und starten. -> False, wenn das Fenster geschlossen wurde."""
    import tkinter as tk
    res = {"go": False}
    w = tk.Tk()
    w.title(APP_NAME)
    w.configure(bg="#14161a")
    w.resizable(False, False)
    try:
        w.eval("tk::PlaceWindow . center")
    except tk.TclError:
        pass
    tk.Label(w, text="ENTROPIA TRACKER", bg="#14161a", fg="#e6e6e6", font=("Segoe UI Black", 20)).pack(padx=40, pady=(26, 0))
    tk.Label(w, text="from Pax", bg="#14161a", fg="#4aa3df", font=("Segoe UI Semibold", 12)).pack()
    lang = tk.StringVar(value=cfg.get("lang", "de"))
    f = tk.Frame(w, bg="#14161a")
    f.pack(pady=(22, 6))
    tk.Label(f, text="Sprache / Language", bg="#14161a", fg="#8a8f98", font=("Segoe UI", 9)).pack()
    for val, txt in (("de", "Deutsch"), ("en", "English")):
        tk.Radiobutton(f, text=txt, value=val, variable=lang, bg="#14161a", fg="#e6e6e6", selectcolor="#22262d",
                       activebackground="#14161a", activeforeground="#e6e6e6",
                       font=("Segoe UI", 11)).pack(side="left", padx=12, pady=4)
    skip = tk.BooleanVar(value=False)
    tk.Checkbutton(w, text="Beim nächsten Start nicht mehr fragen / don't ask again", variable=skip, bg="#14161a",
                   fg="#8a8f98", selectcolor="#22262d", activebackground="#14161a",
                   font=("Segoe UI", 8)).pack(pady=(6, 0))

    def go(_=None):
        res["go"] = True
        cfg["lang"] = lang.get()
        cfg["launcher_skip"] = bool(skip.get())
        save_config(cfg)
        w.destroy()
    b = tk.Label(w, text="▶  START", bg="#1f6f9e", fg="white", font=("Segoe UI Black", 12), padx=30, pady=8,
                 cursor="hand2")
    b.pack(pady=(16, 8))
    b.bind("<Button-1>", go)
    w.bind("<Return>", go)
    tk.Label(w, text="Entropia Universe ist eine Marke von MindArk. Kein offizielles Tool.", bg="#14161a",
             fg="#5a5f68", font=("Segoe UI", 7)).pack(pady=(4, 12))
    w.mainloop()
    return res["go"]


def run_gui():
    global LANG
    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog, ttk

    cfg = load_config()
    if not RESTART_FLAG.exists() and not cfg.get("launcher_skip") and not os.environ.get("ET_NO_LAUNCHER"):
        if not show_launcher(cfg):
            return
    LANG = cfg.get("lang", "de")
    if LANG == "en":
        install_translation(tk, ttk, messagebox, simpledialog)
    if cfg.pop("_reset_sweat_mu", False):
        try:  # altes MU (z. B. 20000%) fuer Sweat zuruecksetzen -> jetzt 0.01 PED/Flasche x 100%
            con = db_init()
            con.execute("UPDATE inventory SET mu_pct=100, mu_user=0, unit_price=NULL WHERE item='Vibrant Sweat'")
            con.commit()
            con.close()
        except sqlite3.Error:
            pass
        save_config(cfg)
    parser = ChatParser(cfg)
    q = queue.Queue()
    state = {"session": None, "tailer": None, "compact": False, "heal_cost": 0.0, "armor_cost": 0.0}
    loadouts = load_loadouts()
    db = ItemDB(cfg["api_base"])

    BG, FG, DIM, GOOD, BAD, ACC = "#14161a", "#e6e6e6", "#8a8f98", "#5fd38d", "#ff6b6b", "#e0b44c"

    root = tk.Tk()
    root.title(APP_NAME)
    root.configure(bg=BG)
    root.attributes("-alpha", float(cfg.get("main_alpha", 1.0)))

    style = ttk.Style()
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass
    style.configure("TCombobox", fieldbackground="#22252b", background="#2a2e36", foreground=FG,
                    arrowcolor=FG, selectbackground="#22252b", selectforeground=FG)
    style.map("TCombobox", fieldbackground=[("readonly", "#22252b"), ("disabled", "#1a1c20")],
              foreground=[("readonly", FG), ("disabled", DIM)],
              selectbackground=[("readonly", "#22252b")], selectforeground=[("readonly", FG)])
    root.option_add("*TCombobox*Listbox.background", "#22252b")
    root.option_add("*TCombobox*Listbox.foreground", FG)
    root.option_add("*TCombobox*Listbox.selectBackground", "#3a3f4a")
    style.configure("Treeview", background="#1b1e23", fieldbackground="#1b1e23", foreground=FG,
                    rowheight=22, borderwidth=0)
    style.configure("Treeview.Heading", background="#2a2e36", foreground=FG, relief="flat")
    style.map("Treeview", background=[("selected", "#3a3f4a")])

    def lbl(parent, text="", fg=FG, font=("Segoe UI", 10), **kw):
        return tk.Label(parent, text=text, bg=BG, fg=fg, font=font, anchor="w", **kw)

    def btn(parent, text, cmd, w=None):
        return tk.Button(parent, text=text, command=cmd, bg="#2a2e36", fg=FG,
                         activebackground="#3a3f4a", activeforeground=FG,
                         relief="flat", padx=8, pady=2, width=w)

    def entry(parent, w=8, val=""):
        e = tk.Entry(parent, width=w, bg="#22252b", fg=FG, insertbackground=FG, relief="flat")
        e.insert(0, val)
        return e

    def to_float(txt, default=0.0):
        try:
            return float(str(txt).replace(",", "."))
        except ValueError:
            return default

    # ================================================================ Layout im Artemis-Stil
    SIDE, CARD, CARD2, LINE, BLUE = "#0b0d10", "#15181d", "#1b1f25", "#262a31", "#3fb6ff"
    root.geometry(cfg.get("main_geometry", "1200x800"))
    root.minsize(980, 640)

    def card(parent, **kw):
        return tk.Frame(parent, bg=CARD, highlightthickness=1, highlightbackground=LINE, **kw)

    def clbl(parent, text="", fg=FG, font=("Segoe UI", 10), bg=CARD, **kw):
        return tk.Label(parent, text=text, bg=bg, fg=fg, font=font, anchor="w", **kw)

    def cap(parent, text, bg=CARD):
        return tk.Label(parent, text=text.upper(), bg=bg, fg=DIM, font=("Segoe UI Semibold", 8), anchor="w")

    def flat_btn(parent, text, cmd, bg="#22262d", fg=FG, bold=False, padx=12, pady=6):
        b = tk.Label(parent, text=text, bg=bg, fg=fg, cursor="hand2", padx=padx, pady=pady,
                     font=("Segoe UI Semibold" if bold else "Segoe UI", 9),
                     highlightthickness=1, highlightbackground=LINE)
        b.bind("<Button-1>", lambda e: cmd())
        b.bind("<Enter>", lambda e: b.config(highlightbackground=BLUE))
        b.bind("<Leave>", lambda e: b.config(highlightbackground=LINE))
        return b

    side = tk.Frame(root, bg=SIDE, width=210)
    side.pack(side="left", fill="y")
    side.pack_propagate(False)
    content = tk.Frame(root, bg=BG)
    content.pack(side="left", fill="both", expand=True)

    logo = tk.Frame(side, bg=SIDE)
    logo.pack(fill="x", padx=16, pady=(16, 18))
    tk.Label(logo, text="ENTROPIA", bg=SIDE, fg=FG, font=("Segoe UI Black", 13)).pack(side="left")
    tk.Label(logo, text=" TRACKER", bg=SIDE, fg=BLUE, font=("Segoe UI Black", 13)).pack(side="left")
    tk.Label(side, text=f"from Pax  ·  v{APP_VERSION}", bg=SIDE, fg=DIM, font=("Segoe UI Semibold", 8)).pack(
        anchor="w", padx=18, pady=(0, 8))
    upd_box = tk.Frame(side, bg=SIDE)
    upd_box.pack(anchor="w", fill="x")
    upd_l = tk.Label(upd_box, text="", bg=SIDE, fg="#3ecf8e", font=("Segoe UI Semibold", 9), cursor="hand2")

    def _show_update(tag):
        upd_l.config(text=tr("⬆ Update verfügbar") + f": {tag}")
        upd_l.pack(anchor="w", padx=18, pady=(0, 8))
        upd_l.bind("<Button-1>", lambda e: __import__("webbrowser").open(RELEASES_URL))

    def _upd_thread():
        if not cfg.get("update_check", True):
            return
        tag = check_latest_release()
        if tag:
            try:
                root.after(0, lambda: _show_update(tag))
            except Exception:
                pass
    threading.Thread(target=_upd_thread, daemon=True).start()

    mode_var = tk.StringVar(value=MODES[0])
    mode_box = ttk.Combobox(side, textvariable=mode_var, values=MODES, width=18, state="readonly")
    mode_box.pack(fill="x", padx=14, pady=(0, 12))

    nav_items = [("dash", "▦  DASHBOARD"), ("live", "◉  LIVE"), ("details", "≣  DETAILS"), ("sessions", "◷  SESSIONS"), ("skills", "✦  SKILLS"),
                 ("mobs", "🐾  MOBS"), ("loadouts", "⚙  LOADOUTS"), ("inventory", "▤  INVENTAR"),
                 ("mining", "⛏  MINING"), ("fishing", "🎣  FISHING"),
                 ("radar", "⇄  TRADE-RADAR"), ("settings", "☰  EINSTELLUNGEN")]
    nav_labels = {}
    for key, text in nav_items:
        nl = tk.Label(side, text=text, bg=SIDE, fg=DIM, font=("Segoe UI Semibold", 9), anchor="w",
                      padx=16, pady=8, cursor="hand2")
        nl.pack(fill="x", padx=6)
        nl.bind("<Button-1>", lambda e, k=key: show_page(k))
        nav_labels[key] = nl

    side_bottom = tk.Frame(side, bg=SIDE)
    side_bottom.pack(side="bottom", fill="x", padx=10, pady=12)
    live_box = tk.Frame(side_bottom, bg=SIDE, highlightthickness=1, highlightbackground=LINE)
    live_box.pack(fill="x")
    live_dot = tk.Label(live_box, text="▶  SESSION STARTEN", bg=SIDE, fg=BLUE,
                        font=("Segoe UI Semibold", 9), anchor="w", padx=10, pady=4, cursor="hand2")
    live_dot.pack(fill="x")
    live_name = tk.Label(live_box, text="", bg=SIDE, fg=DIM, font=("Segoe UI", 8), anchor="w", padx=10)
    live_name.pack(fill="x", pady=(0, 6))
    for w in (live_box, live_dot, live_name):
        w.bind("<Button-1>", lambda e: side_session_click())

    topbar = tk.Frame(content, bg=BG)
    topbar.pack(fill="x", padx=20, pady=(12, 6))
    page_title = tk.Label(topbar, text="", bg=BG, fg=DIM, font=("Segoe UI Semibold", 10))
    page_title.pack(side="left")
    rec_l = tk.Label(topbar, text="", bg=BG, fg=BAD, font=("Segoe UI Semibold", 9))
    rec_l.pack(side="right")
    av_l = tk.Label(topbar, text=cfg.get("avatar_name", ""), bg=BG, fg=FG, font=("Segoe UI", 9))
    av_l.pack(side="right", padx=10)

    holder = tk.Frame(content, bg=BG)
    holder.pack(fill="both", expand=True, padx=20, pady=(0, 6))
    pages = {k: tk.Frame(holder, bg=BG) for k, _ in nav_items}
    status_l = tk.Label(content, text="", bg=BG, fg=DIM, font=("Segoe UI", 8), anchor="w")
    status_l.pack(fill="x", padx=20, pady=(0, 6))

    # ---------------------------------------------------------------- LIVE-Seite
    live = pages["live"]
    live.columnconfigure(0, weight=3)
    live.columnconfigure(1, weight=2)

    hero = card(live)
    hero.grid(row=0, column=0, columnspan=2, sticky="nsew", pady=(0, 10))
    hero_l = tk.Frame(hero, bg=CARD)
    hero_l.pack(side="left", fill="both", expand=True, padx=18, pady=14)
    hdr_sub = clbl(hero_l, "LIVE", fg=DIM, font=("Segoe UI Semibold", 8))
    hdr_sub.pack(anchor="w")
    trow = tk.Frame(hero_l, bg=CARD)
    trow.pack(anchor="w", pady=(2, 4))
    hdr_title = clbl(trow, "Keine Session", font=("Segoe UI Black", 22))
    hdr_title.pack(side="left")
    hdr_badge = tk.Label(trow, text="GESTOPPT", bg="#2a2e36", fg=DIM, font=("Segoe UI Semibold", 8),
                         padx=8, pady=2)
    hdr_badge.pack(side="left", padx=12)
    kpis = tk.Frame(hero_l, bg=CARD)
    kpis.pack(anchor="w", pady=(6, 0))
    k1 = tk.Frame(kpis, bg=CARD)
    k1.pack(side="left", padx=(0, 30))
    cap(k1, "Gewinn dieser Session (inkl. MU)").pack(anchor="w")
    bal_l = clbl(k1, "+0.0000", fg=GOOD, font=("Segoe UI Black", 26))
    bal_l.pack(anchor="w")
    line_l = clbl(k1, "0.00 ausgegeben → 0.00 zurück", fg=DIM, font=("Segoe UI", 8))
    line_l.pack(anchor="w")
    k2 = tk.Frame(kpis, bg=CARD)
    k2.pack(side="left", padx=(0, 30), anchor="s")
    cap(k2, "Return").pack(anchor="w")
    ret_l = clbl(k2, "—", font=("Segoe UI Black", 16))
    ret_l.pack(anchor="w")
    k3 = tk.Frame(kpis, bg=CARD)
    k3.pack(side="left", anchor="s")
    cap(k3, "Kills").pack(anchor="w")
    kills_l = clbl(k3, "0", font=("Segoe UI Black", 16))
    kills_l.pack(anchor="w")

    hero_r = tk.Frame(hero, bg=CARD)
    hero_r.pack(side="right", fill="y", padx=18, pady=14)
    rt = tk.Frame(hero_r, bg=CARD2, highlightthickness=1, highlightbackground=LINE)
    rt.pack(fill="x")
    rth = tk.Frame(rt, bg=CARD2)
    rth.pack(fill="x", padx=12, pady=(8, 0))
    cap(rth, "Laufzeit", bg=CARD2).pack(side="left")
    combat_l = tk.Label(rth, text="○ NICHT IM KAMPF", bg=CARD2, fg=DIM, font=("Segoe UI Semibold", 8))
    combat_l.pack(side="right")
    time_l = tk.Label(rt, text="00:00:00", bg=CARD2, fg=FG, font=("Segoe UI Black", 28), anchor="w")
    time_l.pack(fill="x", padx=12)
    combat_bar = tk.Canvas(rt, height=6, bg=CARD2, highlightthickness=0, width=300)
    combat_bar.pack(fill="x", padx=12, pady=(2, 2))
    combat_txt = tk.Label(rt, text="0% davon im Kampf", bg=CARD2, fg=DIM, font=("Segoe UI", 8), anchor="w")
    combat_txt.pack(fill="x", padx=12, pady=(0, 8))
    hb = tk.Frame(hero_r, bg=CARD)
    hb.pack(fill="x", pady=(10, 0))
    flat_btn(hb, "▭ HUD", lambda: toggle_hud()).pack(side="left", padx=(0, 6))
    pause_b = flat_btn(hb, "⏸ Pause", lambda: toggle_pause())
    pause_b.pack(side="left", padx=(0, 6))
    start_b = flat_btn(hb, "▶ Start", lambda: start_session(), fg=BLUE, bold=True)
    start_b.pack(side="left", padx=(0, 6))
    stop_b = flat_btn(hb, "■ Stop & speichern", lambda: stop_session(), fg=BLUE, bold=True)
    stop_b.pack(side="left")

    # Steuerzeile: Loadout & Kosten
    ctrl = card(live)
    ctrl.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(0, 10))
    cin = tk.Frame(ctrl, bg=CARD)
    cin.pack(fill="x", padx=14, pady=8)
    cap(cin, "Loadout").pack(side="left")
    lo_var = tk.StringVar(value=cfg.get("active_loadout", ""))
    lo_box = ttk.Combobox(cin, textvariable=lo_var, width=26, state="readonly")
    lo_box.pack(side="left", padx=6)
    flat_btn(cin, "Loadouts…", lambda: show_page("loadouts"), pady=3).pack(side="left")
    lo_info = clbl(cin, "", fg=DIM, font=("Segoe UI", 8))
    lo_info.pack(side="left", padx=8)
    cap(cin, "Kosten/Aktion PED").pack(side="left", padx=(16, 4))
    cpa_e = entry(cin, 9, f"{cfg['cost_per_action'][mode_var.get()]}")
    cpa_e.config(bg=CARD2)
    cpa_e.pack(side="left")
    act_e = entry(cin, 4, "1")
    act_e.config(bg=CARD2)
    act_e.pack(side="left", padx=(16, 4))
    flat_btn(cin, "+ Aktionen", lambda: add_actions(), pady=3).pack(side="left")
    extra_e = entry(cin, 6, "0")
    extra_e.config(bg=CARD2)
    extra_e.pack(side="left", padx=(12, 4))
    flat_btn(cin, "+ Kosten PED", lambda: add_extra(), pady=3).pack(side="left")
    flat_btn(cin, "🎒 Loot", lambda: live_loot_editor(), pady=3).pack(side="left", padx=(8, 0))
    seg_b = flat_btn(cin, "◧ Abschnitt", lambda: segment_toggle(), pady=3)
    seg_b.pack(side="left", padx=(8, 0))
    seg_l = clbl(cin, "", fg=ACC, font=("Segoe UI", 8))
    seg_l.pack(side="left", padx=6)
    cap(cin, "Mob").pack(side="left", padx=(16, 4))
    mob_var = tk.StringVar(value="automatisch")
    mob_box = ttk.Combobox(cin, textvariable=mob_var, width=20,
                           values=["automatisch"] + sorted((cfg.get("mob_seen") or {}).keys()))
    mob_box.pack(side="left")
    mob_l = clbl(cin, "", fg=DIM, font=("Segoe UI", 8))
    mob_l.pack(side="left", padx=6)
    cap(cin, "Mining-Suche").pack(side="left", padx=(16, 4))
    search_var = tk.StringVar(value=cfg.get("mining_search", "Enmatter"))
    search_box = ttk.Combobox(cin, textvariable=search_var, values=["Enmatter", "Erz", "Beides"], width=9, state="readonly")
    search_box.pack(side="left")

    def on_search_change(_=None):
        cfg["mining_search"] = search_var.get()
        save_config(cfg)
        s_ = state.get("session")
        if s_ and s_.ended is None:
            s_.set_search_type(search_var.get())
        n_ = int(pmap().get(search_var.get(), 1))
        set_status(f"Mining-Suche: {search_var.get()} – {n_} Sonde(n) pro Drop")
    search_box.bind("<<ComboboxSelected>>", on_search_change)

    # KPI-Karten
    kpirow = tk.Frame(live, bg=BG)
    kpirow.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(0, 10))
    kpi_vals = {}
    for i, (key, title) in enumerate((("cycled", "PED umgesetzt"), ("ph", "Gewinn pro Stunde"),
                                      ("multi", "Ø Multiplikator"), ("mu", "Ø Markup"))):
        kpirow.columnconfigure(i, weight=1)
        kc = card(kpirow)
        kc.grid(row=0, column=i, sticky="ew", padx=(0 if i == 0 else 8, 0))
        cap(kc, title).pack(anchor="w", padx=14, pady=(10, 0))
        v = clbl(kc, "–", font=("Segoe UI Black", 18))
        v.pack(anchor="w", padx=14, pady=(0, 10))
        kpi_vals[key] = v

    # Gewinnkurve
    chart_card = card(live)
    chart_card.grid(row=3, column=0, sticky="nsew", pady=(0, 10), padx=(0, 10))
    live.rowconfigure(3, weight=1)
    chart_c = tk.Canvas(chart_card, bg=CARD, highlightthickness=0, height=200)
    chart_c.pack(fill="both", expand=True, padx=10, pady=(10, 0))
    chart_l = clbl(chart_card, "Gewinn dieser Session –", font=("Segoe UI", 9))
    chart_l.pack(anchor="w", padx=14, pady=(2, 10))

    # Live-Ereignisse
    feed_card = card(live)
    feed_card.grid(row=3, column=1, sticky="nsew", pady=(0, 10))
    fh = tk.Frame(feed_card, bg=CARD)
    fh.pack(fill="x", padx=14, pady=(10, 4))
    cap(fh, "Live-Ereignisse").pack(anchor="w")
    ff = tk.Frame(feed_card, bg=CARD)
    ff.pack(fill="x", padx=12)
    feed_filter_l = {}
    for fk, ft in (("all", "ALLE"), ("loot", "LOOT"), ("combat", "KAMPF"), ("skill", "SKILLS"), ("global", "GLOBALS")):
        fl = tk.Label(ff, text=ft, bg=CARD, fg=DIM, font=("Segoe UI Semibold", 8), padx=6, pady=2, cursor="hand2")
        fl.pack(side="left")
        fl.bind("<Button-1>", lambda e, k=fk: set_feed_filter(k))
        feed_filter_l[fk] = fl
    feed_t = tk.Text(feed_card, bg=CARD, fg=FG, relief="flat", height=10, font=("Segoe UI", 9),
                     highlightthickness=0, wrap="none", cursor="arrow")
    feed_t.pack(fill="both", expand=True, padx=12, pady=(4, 10))
    feed_t.tag_configure("time", foreground=DIM)
    feed_t.tag_configure("pos", foreground=GOOD)
    feed_t.tag_configure("neg", foreground=BAD)
    feed_t.tag_configure("acc", foreground=ACC)
    feed_t.tag_configure("dim", foreground=DIM)
    feed_t.config(state="disabled")

    # untere Reihe: Jeder Kill | Wohin die PED gehen | Loot
    low = tk.Frame(live, bg=BG)
    low.grid(row=4, column=0, columnspan=2, sticky="ew")
    for i in range(3):
        low.columnconfigure(i, weight=1)
    kc1 = card(low)
    kc1.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
    cap(kc1, "Jeder Kill").pack(anchor="w", padx=14, pady=(10, 4))
    each_row = tk.Frame(kc1, bg=CARD)
    each_row.pack(fill="x", padx=14, pady=(0, 10))
    each_vals = {}
    for ek, et in (("loot", "Ø Loot"), ("cost", "Ø Kosten"), ("best", "Bester")):
        ef = tk.Frame(each_row, bg=CARD)
        ef.pack(side="left", expand=True, fill="x")
        ev = clbl(ef, "–", font=("Segoe UI Black", 14))
        ev.pack(anchor="w")
        clbl(ef, et, fg=DIM, font=("Segoe UI", 8)).pack(anchor="w")
        each_vals[ek] = ev
    stats_l = clbl(kc1, "", fg=DIM, font=("Segoe UI", 8), justify="left")
    stats_l.pack(anchor="w", padx=14, pady=(0, 10))

    kc2 = card(low)
    kc2.grid(row=0, column=1, sticky="nsew", padx=(0, 10))
    wh = tk.Frame(kc2, bg=CARD)
    wh.pack(fill="x", padx=14, pady=(10, 4))
    cap(wh, "Wohin die PED gehen").pack(side="left")
    where_total = clbl(wh, "0.00 PED", fg=DIM, font=("Segoe UI", 8))
    where_total.pack(side="right")
    where_c = tk.Canvas(kc2, bg=CARD, highlightthickness=0, height=124)
    where_c.pack(fill="x", padx=14, pady=(0, 10))

    kc3 = card(low)
    kc3.grid(row=0, column=2, sticky="nsew")
    cap(kc3, "Letzte Loots").pack(anchor="w", padx=14, pady=(10, 2))
    recent_l = clbl(kc3, "–", font=("Consolas", 9), justify="left")
    recent_l.pack(anchor="w", padx=14)
    cap(kc3, "Top Items").pack(anchor="w", padx=14, pady=(6, 2))
    top_l = clbl(kc3, "–", font=("Consolas", 9), justify="left")
    top_l.pack(anchor="w", padx=14)
    glob_l = clbl(kc3, "", fg=ACC, font=("Consolas", 9), justify="left")
    glob_l.pack(anchor="w", padx=14, pady=(2, 10))


    # ---------------------------------------------------------------- DETAILS-Seite (wie Artemis-Tabs)
    def _pct(a, b):
        return f"{a / b * 100:.1f}%" if b else "–"

    def _ph(v, s):
        return f"{v / (s.elapsed / 3600):.1f}" if s.elapsed > 60 else "–"

    DETAIL_GROUPS = [
        ("Angriff", [
            ("Schüsse", lambda s: str(s.hits + s.misses)),
            ("Treffer", lambda s: f"{s.hits}  ({_pct(s.hits, s.hits + s.misses)})"),
            ("Kritische Treffer", lambda s: f"{s.crits}  ({_pct(s.crits, s.hits)})"),
            ("Schaden gesamt", lambda s: f"{s.damage_dealt:.0f}"),
            ("Kritischer Schaden", lambda s: f"{s.crit_damage:.0f}"),
            ("Größter Treffer", lambda s: f"{s.max_hit:.1f}"),
            ("Schaden / Treffer", lambda s: f"{s.damage_dealt / s.hits:.2f}" if s.hits else "–"),
            ("Ziel ausgewichen (Dodge)", lambda s: str(s.target_dodged)),
            ("Ziel entkommen (Evade)", lambda s: str(s.target_evaded)),
            ("Waffe blockiert", lambda s: str(s.target_jammed)),
            ("Außer Reichweite", lambda s: str(s.out_of_range)),
            ("DPP (Schaden pro PEC)", lambda s: f"{s.damage_dealt / (s.action_cost * 100):.3f}"
                                                 if s.action_cost > 0 else "–"),
            ("Schaden / Stunde", lambda s: _ph(s.damage_dealt, s)),
        ]),
        ("Verteidigung", [
            ("Angriffe erhalten", lambda s: str(s.armor_hits + s.enemy_misses + s.player_evades + s.player_dodges)),
            ("Abgewehrt gesamt", lambda s: _pct(s.enemy_misses + s.player_evades + s.player_dodges,
                                                s.armor_hits + s.enemy_misses + s.player_evades + s.player_dodges)),
            ("Gegner verfehlt", lambda s: str(s.enemy_misses)),
            ("Selbst ausgewichen (Evade)", lambda s: str(s.player_evades)),
            ("Selbst ausgewichen (Dodge)", lambda s: str(s.player_dodges)),
            ("Rüstungstreffer", lambda s: str(s.armor_hits)),
            ("davon abgelenkt", lambda s: str(s.deflects)),
            ("Schaden erlitten", lambda s: f"{s.damage_taken:.0f}"),
            ("Kritischer Schaden erlitten", lambda s: f"{s.crit_taken:.0f}"),
            ("Heilungen", lambda s: f"{s.heals}  ({s.healed:.0f} HP)"),
            ("Tode / Wiederbelebungen", lambda s: f"{s.deaths} / {s.revives}"),
            ("Effekte erhalten", lambda s: str(s.buffs)),
        ]),
        ("Loot & Kosten", [
            ("Loot (TT)", lambda s: fmt_ped(s.loot_total)),
            ("  + MU-Aufschlag", lambda s: fmt_ped(session_est(s) - s.loot_total, True)),
            ("  = Loot inkl. MU", lambda s: fmt_ped(session_est(s))),
            ("Kosten gesamt", lambda s: fmt_ped(s.cost)),
            ("  Waffe & Werkzeug", lambda s: fmt_ped(s.action_cost)),
            ("  Rüstung", lambda s: fmt_ped(s.armor_total)),
            ("  Heilung", lambda s: fmt_ped(s.heal_total)),
            ("  Extra", lambda s: fmt_ped(s.extra_cost)),
            ("  Enhancer-Brüche", lambda s: f"{fmt_ped(s.enh_acc)}  ({s.enh_breaks}x)"),
            ("  Extraktor (Abbau)", lambda s: f"{fmt_ped(s.extract_acc)}  ({s.extracts}x)"),
            ("  Sonden", lambda s: f"{fmt_ped(s.probe_acc)}  ({s.probes} Stk, Suche: {s.search_type})"),
            ("Gewinn (TT)", lambda s: fmt_ped(s.balance, True)),
            ("Return (TT)", lambda s: f"{s.return_pct:.1f} %" if s.cost else "–"),
            ("Gewinn inkl. MU", lambda s: fmt_ped(session_est(s) - s.cost, True)),
            ("Return inkl. MU", lambda s: f"{session_est(s) / s.cost * 100:.1f} %" if s.cost else "–"),
            ("Kills", lambda s: str(len(s.kills))),
            ("Loot-Gruppen ohne Kill", lambda s: str(s.other_loot_groups)),
            ("Schüsse pro Kill", lambda s: f"{(s.hits + s.misses) / len(s.kills):.1f}" if s.kills else "–"),
            ("Loot / Stunde", lambda s: _ph(session_est(s), s)),
            ("Kills / Stunde", lambda s: _ph(len(s.kills), s)),
        ]),
        ("Sweat, Skills & Sonstiges", [
            ("Sweat-Flaschen", lambda s: f"{s.bottles:g}"),
            ("Pulls (Sweat-Zeilen)", lambda s: str(s.pulls)),
            ("Ø Flaschen pro Pull", lambda s: f"{s.bottles / s.pulls:.2f}" if s.pulls else "–"),
            ("Bester Pull", lambda s: f"{s.best_pull:g}"),
            ("Flaschen / Stunde", lambda s: _ph(s.bottles, s)),
            ("Skill-Zuwachs", lambda s: f"{sum(s.skills.values()):.2f}  ({len(s.skills)} Skills)"),
            ("Attribute", lambda s: ", ".join(f"{k} +{v:.2f}" for k, v in s.attributes.most_common(3)) or "–"),
            ("Neue Ränge", lambda s: ", ".join(n for _, n in s.ranks[-3:]) or "–"),
            ("Claims (Mining)", lambda s: str(s.claims)),
            ("Fänge (Angeln)", lambda s: f"{s.catches}" + (f"  ·  bester: {s.best_fish[0]}" if s.best_fish[0] else "")),
            ("Fische", lambda s: ", ".join(f"{k} {v:g}" for k, v in s.fish.most_common(4)) or "–"),
            ("Globals / HoFs", lambda s: f"{sum(1 for g in s.globals if not g[3])} / {sum(1 for g in s.globals if g[3])}"),
            ("Loadout-Wechsel", lambda s: str(max(0, len(s.loadout_spans) - 1))),
        ]),
    ]
    det_pg = pages["details"]
    det_vals = []
    for gi, (gtitle, rows_) in enumerate(DETAIL_GROUPS):
        det_pg.columnconfigure(gi % 2, weight=1)
        gc = card(det_pg)
        gc.grid(row=gi // 2, column=gi % 2, sticky="nsew", padx=(0 if gi % 2 == 0 else 10, 0), pady=(0, 10))
        cap(gc, gtitle).pack(anchor="w", padx=14, pady=(10, 4))
        for lab, fn in rows_:
            rf = tk.Frame(gc, bg=CARD)
            rf.pack(fill="x", padx=14)
            clbl(rf, lab, fg=DIM, font=("Segoe UI", 9)).pack(side="left")
            vl = clbl(rf, "–", font=("Segoe UI Semibold", 9))
            vl.pack(side="right")
            det_vals.append((vl, fn))
        if gtitle == "Verteidigung":
            flat_btn(gc, "Rüstung kalibrieren…", lambda: calibrate_armor(), pady=3).pack(anchor="w", padx=14, pady=(6, 0))
        clbl(gc, "").pack(pady=2)

    def calibrate_armor():
        """Ruestungs-Decay pro Treffer aus dem TT-Verlust der Ruestung in einer Session ermitteln."""
        s = state["session"]
        if not s or s.armor_hits < 20:
            messagebox.showinfo("Rüstung kalibrieren",
                                "Dafür braucht es eine Session mit mindestens 20 erlittenen Treffern.\n"
                                "So geht's: Vor der Session den TT-Wert deiner Rüstung notieren, "
                                "danach erneut – die Differenz hier eintragen.")
            return
        v = simpledialog.askfloat("Rüstung kalibrieren",
                                  f"Diese Session: {s.armor_hits} Rüstungstreffer.\n\n"
                                  "Wie viel TT (PED) hat deine Rüstung in dieser Session verloren?",
                                  minvalue=0.0)
        if v is None:
            return
        per_hit = v / s.armor_hits
        name = lo_var.get()
        lo = loadouts.get(name)
        if not lo:
            messagebox.showinfo("Rüstung kalibrieren", "Bitte zuerst ein Loadout auswählen.")
            return
        lo["items"] = [i for i in lo.get("items", []) if i.get("slot") != ARMOR_SLOT]
        lo["items"].append({"slot": ARMOR_SLOT, "name": cfg.get("armor_name", "Frontier Armor Set, Adjusted"),
                            "decay_pec": round(per_hit * 100, 5), "ammo_burn": 0.0, "extra_ped": 0.0})
        save_loadouts(loadouts)
        apply_loadout()
        set_status(f"Rüstung kalibriert: {per_hit * 100:.4f} PEC pro Treffer (gilt ab jetzt)")

    def update_details(s):
        for vl, fn in det_vals:
            try:
                vl.config(text=fn(s) if s else "–")
            except Exception:
                vl.config(text="–")

    # ---------------------------------------------------------------- Einstellungen
    st_pg = pages["settings"]
    sc = card(st_pg)
    sc.pack(fill="x")
    def srow(label):
        r = tk.Frame(sc, bg=CARD)
        r.pack(fill="x", padx=16, pady=6)
        clbl(r, label, fg=DIM, width=26).pack(side="left")
        return r
    r1 = srow("Chat-Log")
    log_l = clbl(r1, cfg.get("chat_log", ""), font=("Segoe UI", 9))
    log_l.pack(side="left", padx=(0, 8))
    flat_btn(r1, "Ändern…", lambda: choose_log(), pady=3).pack(side="left")
    r0 = srow("Sprache / Language")
    lang_v = tk.StringVar(value="English" if cfg.get("lang", "de") == "en" else "Deutsch")
    lang_cb = ttk.Combobox(r0, textvariable=lang_v, values=["Deutsch", "English"], width=12, state="readonly")
    lang_cb.pack(side="left")

    def lang_change(_=None):
        new_ = "en" if lang_v.get() == "English" else "de"
        if new_ != cfg.get("lang", "de"):
            cfg["lang"] = new_
            save_config(cfg)
            if messagebox.askyesno("Sprache / Language", "Jetzt neu starten, damit die Sprache wechselt?\n"
                                   "Restart now to switch the language?"):
                restart_tracker("Sprache")
    lang_cb.bind("<<ComboboxSelected>>", lang_change)
    flat_btn(r0, "Startfenster wieder zeigen / show launcher", lambda: (cfg.__setitem__("launcher_skip", False),
                                                                      save_config(cfg)), pady=3).pack(side="left", padx=8)
    r0b = srow("Version / Feedback")
    clbl(r0b, f"v{APP_VERSION}", font=("Segoe UI", 9)).pack(side="left", padx=(0, 8))
    import webbrowser as _wb
    flat_btn(r0b, "Nach Updates suchen", lambda: threading.Thread(target=lambda: (
        lambda t_: root.after(0, lambda: (_show_update(t_) if t_ else set_status("Du hast die neueste Version")))
    )(check_latest_release()), daemon=True).start(), pady=3).pack(side="left")
    flat_btn(r0b, "🐞 Fehler melden / Idee", lambda: _wb.open(f"https://github.com/{GITHUB_REPO}/issues/new"),
             pady=3).pack(side="left", padx=8)
    upd_var = tk.BooleanVar(value=bool(cfg.get("update_check", True)))
    tk.Checkbutton(r0b, text="beim Start prüfen", variable=upd_var, bg=CARD, fg=DIM, activebackground=CARD,
                   selectcolor=CARD2, command=lambda: (cfg.__setitem__("update_check", upd_var.get()),
                                                      save_config(cfg))).pack(side="left")
    r2 = srow("Avatar-Name (für Globals)")
    name_e = entry(r2, 30, cfg["avatar_name"])
    name_e.config(bg=CARD2)
    name_e.pack(side="left")
    r3 = srow("Transparenz Hauptfenster")
    alpha = tk.Scale(r3, from_=0.4, to=1.0, resolution=0.05, orient="horizontal", showvalue=False,
                     length=160, bg=CARD, troughcolor=LINE, highlightthickness=0,
                     command=lambda v: root.attributes("-alpha", float(v)))
    alpha.set(float(cfg.get("main_alpha", 1.0)))
    alpha.pack(side="left")
    r4 = srow("Immer im Vordergrund")
    top_var = tk.BooleanVar(value=bool(cfg.get("main_topmost", False)))
    tk.Checkbutton(r4, variable=top_var, bg=CARD, activebackground=CARD, selectcolor=CARD2,
                   command=lambda: (root.attributes("-topmost", top_var.get()),
                                    cfg.__setitem__("main_topmost", top_var.get()), save_config(cfg))
                   ).pack(side="left")
    r5 = srow("Auto-Start bei erstem Schuss/Loot")
    auto_var = tk.BooleanVar(value=bool(cfg.get("auto_start", True)))
    tk.Checkbutton(r5, variable=auto_var, bg=CARD, activebackground=CARD, selectcolor=CARD2,
                   command=lambda: (cfg.__setitem__("auto_start", auto_var.get()), save_config(cfg))
                   ).pack(side="left")
    r6 = srow("Tastenkürzel")
    clbl(r6, f"{cfg.get('hotkey_start_pause', 'F8')} Start/Pause   ·   {cfg.get('hotkey_add_action', 'F9')} +1 Aktion"
             f"   ·   {cfg.get('hotkey_toggle_hud', 'F10')} HUD ein/aus   ·   {cfg.get('hotkey_mu_tt', 'F6')} MU/TT anzeigen"
             f"   ·   {cfg.get('hotkey_auction_scan', 'F5')} Markups aus Auktion lesen", font=("Segoe UI", 9)).pack(side="left")
    r7 = srow("Marktpreise (Entropia Nexus)")
    nexus_var = tk.BooleanVar(value=bool(cfg.get("use_nexus_markup", True)))
    tk.Checkbutton(r7, variable=nexus_var, bg=CARD, activebackground=CARD, selectcolor=CARD2,
                   command=lambda: (cfg.__setitem__("use_nexus_markup", nexus_var.get()), save_config(cfg),
                                    ledger_refresh(True))).pack(side="left")
    nexus_l = clbl(r7, "", fg=DIM, font=("Segoe UI", 8))
    nexus_l.pack(side="left", padx=8)
    flat_btn(r7, "Jetzt aktualisieren", lambda: threading.Thread(target=_nexus_sync, args=(True,),
                                                                  daemon=True).start(), pady=3).pack(side="left")
    r8 = srow("Markup-Zeitraum")
    win_var = tk.StringVar(value=cfg.get("markup_window", "markup_30d"))
    win_box = ttk.Combobox(r8, textvariable=win_var, width=14, state="readonly",
                           values=["markup_1d", "markup_7d", "markup_30d", "markup_365d", "markup_3650d"])
    win_box.pack(side="left")
    win_box.bind("<<ComboboxSelected>>", lambda e: (cfg.__setitem__("markup_window", win_var.get()),
                                                    save_config(cfg), ledger_refresh(True)))
    r9 = srow("Basis-Markup ohne Preis (%)")
    base_e = entry(r9, 8, f"{cfg.get('base_markup_pct', 100.0):g}")
    base_e.config(bg=CARD2)
    base_e.pack(side="left")
    r10 = srow("Sweat-Preis (PED pro 1000 Flaschen)")
    sweat_e = entry(r10, 8, f"{(cfg.get('zero_tt_base_per_unit') or {}).get('Vibrant Sweat', 0.002) * 1000:g}")
    sweat_e.config(bg=CARD2)
    sweat_e.pack(side="left")
    r11 = srow("Kill-Fenster (Sekunden)")
    kw_e = entry(r11, 8, f"{cfg.get('kill_window_secs', 2):g}")
    kw_e.config(bg=CARD2)
    kw_e.pack(side="left")

    r13 = srow("Enhancer-Bruch (PED inkl. MU)")
    enh_e = entry(r13, 8, f"{cfg.get('enhancer_cost_default', 0.0):g}")
    enh_e.config(bg=CARD2)
    enh_e.pack(side="left")
    clbl(r13, "  Kosten pro gebrochenem Enhancer (TT + Markup)", fg=DIM, font=("Segoe UI", 8)).pack(side="left")
    r14 = srow("Screenshot bei eigenem Global/HoF")
    shot_var = tk.BooleanVar(value=bool(cfg.get("screenshot_globals", True)))
    tk.Checkbutton(r14, variable=shot_var, bg=CARD, activebackground=CARD, selectcolor=CARD2,
                   command=lambda: (cfg.__setitem__("screenshot_globals", shot_var.get()), save_config(cfg))
                   ).pack(side="left")

    def open_shots():
        SHOT_DIR.mkdir(exist_ok=True)
        try:
            os.startfile(str(SHOT_DIR))
        except Exception as e:
            set_status(f"Ordner: {SHOT_DIR} ({type(e).__name__})")
    flat_btn(r14, "Ordner öffnen", open_shots, pady=3).pack(side="left", padx=8)
    flat_btn(r14, "Test-Screenshot", lambda: shoot("Test", 0), pady=3).pack(side="left")

    r15 = srow("Stop-Loss / Ziel pro Session (PED)")
    sl_e = entry(r15, 6, f"{cfg.get('stop_loss_ped', 0):g}")
    sl_e.config(bg=CARD2)
    sl_e.pack(side="left")
    clbl(r15, " Minus   ", fg=DIM).pack(side="left")
    tg_e = entry(r15, 6, f"{cfg.get('profit_target_ped', 0):g}")
    tg_e.config(bg=CARD2)
    tg_e.pack(side="left")
    clbl(r15, " Plus   (inkl. Markup, 0 = aus)", fg=DIM, font=("Segoe UI", 8)).pack(side="left")

    def save_price_settings():
        cfg["stop_loss_ped"] = abs(to_float(sl_e.get(), 0.0))
        cfg["profit_target_ped"] = abs(to_float(tg_e.get(), 0.0))
        cfg["enhancer_cost_default"] = to_float(enh_e.get(), 0.0)
        cfg["base_markup_pct"] = to_float(base_e.get(), 100.0)
        cfg.setdefault("zero_tt_base_per_unit", {})["Vibrant Sweat"] = to_float(sweat_e.get(), 2.0) / 1000
        cfg["kill_window_secs"] = to_float(kw_e.get(), 2.0)
        save_config(cfg)
        ledger_refresh(True)
        set_status("Einstellungen gespeichert")
    r12 = tk.Frame(sc, bg=CARD)
    r12.pack(fill="x", padx=16, pady=8)
    flat_btn(r12, "Speichern", save_price_settings, fg=BLUE, bold=True).pack(side="left")
    flat_btn(r12, "Tracker neu starten", lambda: restart_tracker("manuell")).pack(side="left", padx=8)
    clbl(sc, "", bg=CARD).pack(pady=4)
    root.attributes("-topmost", bool(cfg.get("main_topmost", False)))

    # ---------------------------------------------------------------- Seitenwechsel
    state["page"] = None
    state["feed"] = deque(maxlen=80)
    state["feed_filter"] = "all"
    state["feed_dirty"] = True

    def show_page(key):
        for k, f in pages.items():
            f.pack_forget()
            nav_labels[k].config(bg=SIDE, fg=DIM)
        nav_labels[key].config(bg="#161a20", fg=FG)
        page_title.config(text=dict(nav_items)[key].split("  ", 1)[1])
        pages[key].pack(fill="both", expand=True)
        state["page"] = key
        try:
            if key == "dash":
                build_dashboard(pages["dash"])
            elif key == "sessions":
                show_history(pages["sessions"])
            elif key == "skills":
                build_skills(pages["skills"])
            elif key == "mobs":
                build_mobs(pages["mobs"])
            elif key == "inventory":
                show_inventory(pages["inventory"])
            elif key == "loadouts":
                if lstate["sel"] is None and lo_var.get() in loadouts:
                    lstate["sel"] = lo_var.get()
                build_loadouts(pages["loadouts"])
            elif key == "mining":
                build_mining(pages["mining"])
            elif key == "fishing":
                build_fishing(pages["fishing"])
            elif key == "radar":
                parser.trade_new = 0
                build_radar(pages["radar"])
        except Exception as e:  # Seite darf die App nie abstuerzen lassen
            import traceback
            (APP_DIR / "fehler.log").write_text(traceback.format_exc(), encoding="utf-8")
            set_status(f"Fehler beim Anzeigen ({type(e).__name__}) – Details in fehler.log")

    def side_session_click():
        s = state["session"]
        show_page("live")
        if not (s and s.ended is None):
            start_session()

    def set_feed_filter(k):
        state["feed_filter"] = k
        state["feed_dirty"] = True

    FEED_CAT = {"loot": "loot", "loot_new": "loot", "hit": "combat", "miss": "combat", "taken": "combat",
                "enemy_miss": "combat", "heal": "combat", "skill": "skill", "own_global": "global",
                "global": "global", "claim": "loot",
                "enhancer": "combat", "trade": "global", "drop": "loot", "depleted": "loot", "fish": "loot",
                "condition": "combat", "purchase": "loot"}

    def feed_add(ev):
        le = parser.last_event
        if not le or ev not in FEED_CAT:
            return
        if ev == "global" and not cfg.get("feed_all_globals", False):
            return
        state["feed"].appendleft((FEED_CAT[ev],) + le)
        state["feed_dirty"] = True

    def redraw_feed():
        if not state["feed_dirty"]:
            return
        state["feed_dirty"] = False
        flt = state["feed_filter"]
        for k, l in feed_filter_l.items():
            l.config(bg="#22262d" if k == flt else CARD, fg=FG if k == flt else DIM)
        feed_t.config(state="normal")
        feed_t.delete("1.0", "end")
        for cat, ts, text, val, tag in list(state["feed"])[:40]:
            if flt != "all" and cat != flt:
                continue
            feed_t.insert("end", f"{ts}   ", "time")
            feed_t.insert("end", f"{text[:30]:<30}", "dim" if tag == "dim" else "")
            if val:
                feed_t.insert("end", f"  {val}", tag)
            feed_t.insert("end", "\n")
        feed_t.config(state="disabled")

    def draw_chart(s):
        c = chart_c
        c.delete("all")
        w, h = max(c.winfo_width(), 200), max(c.winfo_height(), 120)
        pts = list(s.timeline) if s else []
        pad_l, pad_b, pad_t = 44, 18, 10
        if len(pts) < 2:
            c.create_text(w / 2, h / 2, text="Kurve erscheint nach den ersten Minuten", fill=DIM,
                          font=("Segoe UI", 9))
            return
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        x0, x1 = xs[0], max(xs[-1], xs[0] + 1)
        lo, hi = min(min(ys), 0), max(max(ys), 0)
        if hi - lo < 0.01:
            hi, lo = hi + 0.01, lo - 0.01
        X = lambda x: pad_l + (x - x0) / (x1 - x0) * (w - pad_l - 8)
        Y = lambda y: pad_t + (hi - y) / (hi - lo) * (h - pad_t - pad_b)
        for frac in (0, 0.5, 1):
            yv = lo + (hi - lo) * frac
            c.create_line(pad_l, Y(yv), w - 8, Y(yv), fill=LINE, dash=(2, 4))
            c.create_text(pad_l - 6, Y(yv), text=f"{yv:.2f}", fill=DIM, anchor="e", font=("Segoe UI", 7))
        c.create_line(pad_l, Y(0), w - 8, Y(0), fill="#3a3f4a")
        col = GOOD if ys[-1] >= 0 else BAD
        poly = [X(xs[0]), Y(0)]
        for x, y in pts:
            poly += [X(x), Y(y)]
        poly += [X(xs[-1]), Y(0)]
        c.create_polygon(poly, fill="#173a26" if ys[-1] >= 0 else "#3a1717", outline="")
        line = []
        for x, y in pts:
            line += [X(x), Y(y)]
        c.create_line(line, fill=col, width=2)
        c.create_oval(X(xs[-1]) - 3, Y(ys[-1]) - 3, X(xs[-1]) + 3, Y(ys[-1]) + 3, fill=col, outline="")
        c.create_text(pad_l, h - 4, text="0:00", fill=DIM, anchor="sw", font=("Segoe UI", 7))
        c.create_text(w - 8, h - 4, text=fmt_time(xs[-1])[:-3], fill=DIM, anchor="se", font=("Segoe UI", 7))

    def draw_where(s):
        c = where_c
        c.delete("all")
        w = max(c.winfo_width(), 200)
        parts = [("Waffe & Werkzeug", s.action_cost if s else 0, BLUE),
                 ("Rüstung", s.armor_total if s else 0, "#9b7bff"),
                 ("Heilung", s.heal_total if s else 0, GOOD),
                 ("Extra", s.extra_cost if s else 0, ACC)]
        total = sum(p[1] for p in parts)
        where_total.config(text=f"{fmt_ped(total)} PED")
        for i, (name, val, col) in enumerate(parts):
            y = 4 + i * 30
            c.create_text(0, y, text=name, fill=FG, anchor="nw", font=("Segoe UI Semibold", 9))
            c.create_text(w, y, text=fmt_ped(val), fill=col, anchor="ne", font=("Segoe UI Semibold", 9))
            c.create_line(0, y + 20, w, y + 20, fill=LINE, width=4, capstyle="round")
            frac = val / total if total > 0 else 0
            if frac > 0:
                c.create_line(0, y + 20, max(4, w * frac), y + 20, fill=col, width=4, capstyle="round")

    def update_live(s):
        running = bool(s and s.ended is None and not s.paused)
        if not s:
            hdr_title.config(text="Keine Session")
            hdr_sub.config(text="BEREIT · Auto-Start beim ersten Schuss" if cfg.get("auto_start", True) else "BEREIT")
            hdr_badge.config(text="GESTOPPT", bg="#2a2e36", fg=DIM)
            live_dot.config(text="▶  SESSION STARTEN", fg=BLUE)
            live_name.config(text="")
            rec_l.config(text="")
            draw_where(None)
            return
        lo_name = s.loadout or "ohne Loadout"
        hdr_sub.config(text=f"{'LIVE' if s.ended is None else 'LETZTE SESSION'} · {lo_name.upper()}")
        hdr_title.config(text=s.mode)
        if s.ended is not None:
            hdr_badge.config(text="GESPEICHERT", bg="#2a2e36", fg=DIM)
            rec_l.config(text="")
        elif s.paused:
            hdr_badge.config(text="PAUSE", bg="#3a3220", fg=ACC)
            rec_l.config(text="Pausiert", fg=ACC)
        else:
            hdr_badge.config(text="AUFNAHME", bg="#3a1b1f", fg=BAD)
            rec_l.config(text="● Aufnahme", fg=BAD)
        live_dot.config(text=("●  LIVE SESSION" if running else ("⏸  PAUSIERT" if s.ended is None
                                                                  else "▶  SESSION STARTEN")),
                        fg=BAD if running else (ACC if s.ended is None else BLUE))
        live_name.config(text=f"{s.mode} · {lo_name}" if s.ended is None else "")
        pause_b.config(text="▶ Weiter" if s.paused else "⏸ Pause")
        est = session_est(s)
        mb = est - s.cost
        pct = est / s.cost * 100 if s.cost > 0 else 0
        bal_l.config(text=fmt_ped(mb, True), fg=pc(mb >= 0))
        line_l.config(text=f"{fmt_ped(s.cost)} ausgegeben → {fmt_ped(est)} zurück"
                           f"   (TT {fmt_ped(s.loot_total)} · {s.return_pct:.1f}%)")
        ret_l.config(text=f"{pct:.1f}%" if s.cost > 0 else "—", fg=pc(pct >= 100) if s.cost > 0 else FG)
        kills_l.config(text=str(len(s.kills)))
        time_l.config(text=fmt_time(s.elapsed))
        cpct = s.combat_secs / s.elapsed * 100 if s.elapsed > 0 else 0
        combat_l.config(text="● IM KAMPF" if s.in_combat and running else "○ NICHT IM KAMPF",
                        fg=GOOD if s.in_combat and running else DIM)
        combat_txt.config(text=f"{cpct:.0f}% davon im Kampf   ·   {s.actions} Aktionen")
        combat_bar.delete("all")
        bw = max(combat_bar.winfo_width(), 100)
        combat_bar.create_rectangle(0, 0, bw, 6, fill=LINE, outline="")
        combat_bar.create_rectangle(0, 0, bw * min(cpct, 100) / 100, 6, fill=BLUE, outline="")
        hrs = s.elapsed / 3600
        mults = [v / c for _, v, c in s.kills if c > 0]
        kpi_vals["cycled"].config(text=fmt_ped(s.cost))
        kpi_vals["ph"].config(text=(fmt_ped(mb / hrs, True) if s.elapsed > 60 else "–"),
                              fg=pc(mb >= 0) if s.elapsed > 60 else FG)
        kpi_vals["multi"].config(text=f"{sum(mults) / len(mults):.2f}x" if mults else "–")
        kpi_vals["mu"].config(text=f"{est / s.loot_total * 100:.1f}%" if s.loot_total > 0 else "–")
        chart_l.config(text=f"Gewinn dieser Session  {fmt_ped(mb, True)} PED   über {fmt_time(s.elapsed)}")
        each_vals["loot"].config(text=fmt_ped(s.avg_loot_per_kill))
        each_vals["cost"].config(text=fmt_ped(s.avg_cost_per_kill))
        each_vals["best"].config(text=fmt_ped(max((v for _, v, _ in s.kills), default=0)))
        if s.mode == "Hunting":
            shots = s.hits + s.misses
            st = (f"Treffer {s.hits / shots * 100 if shots else 0:.1f}%  ·  Crit "
                  f"{s.crits / s.hits * 100 if s.hits else 0:.1f}%  ·  DMG {s.damage_dealt:.0f}"
                  f"\nErlitten {s.damage_taken:.0f}  ·  abgewehrt {s.enemy_misses}  ·  Heilungen {s.heals}")
        elif s.mode == "Mining":
            drops_ = s.actions
            st = (f"Drops {drops_}  ·  Claims {s.claims}" + (f"  ·  Quote {s.claims / drops_ * 100:.0f}%" if drops_ else "")
                  + (f"  ·  Ø {fmt_ped(est / s.claims)} PED pro Claim" if s.claims else ""))
        elif s.mode == "Fishing":
            h_ = s.elapsed / 3600
            top = ", ".join(f"{k} {v:g}" for k, v in s.fish.most_common(3))
            st = (f"Fänge {s.catches}" + (f"  ·  {s.catches / h_:.0f}/h" if h_ > 0.02 else "")
                  + (f"  ·  bester: {s.best_fish[0]} ({s.best_fish[1]:.2f})" if s.best_fish[0] else "")
                  + (f"\n{top}" if top else ""))
        else:
            st = f"Loot-Ereignisse {s.loot_events}"
        if s.pulls:
            st += f"\nSweat: {s.bottles:g} Flaschen in {s.pulls} Pulls (Ø {s.bottles / s.pulls:.1f}, bester {s.best_pull:g})"
        if s.skills:
            st += f"\nSkills +{sum(s.skills.values()):.2f}  (Top: {s.skills.most_common(1)[0][0]})"
        stats_l.config(text=st)
        recent_l.config(text="\n".join(f"{t[:5]} {i[:15]:<15} {v:>7.4f}" for t, i, _, v in s.recent) or "–")
        top_l.config(text="\n".join(f"{i[:21]:<21} {v:>7.4f}" for i, v in s.top_items(4)) if s.loot_value else "–")
        glob_l.config(text="\n".join(f"{t} {'HoF' if h else 'Global'} {w[:14]} {v:.0f} PED"
                                     for t, w, v, h in s.globals[-3:]))
        draw_where(s)

    def build_dashboard(parent):
        for w in parent.winfo_children():
            w.destroy()
        con = db_init()
        rows = con.execute("SELECT id, mode, COALESCE(NULLIF(loadout,''),mode), started, duration_s, cost, "
                           "COALESCE(loot_mu, loot), COALESCE(kills, 0) FROM sessions WHERE COALESCE(is_segment,0)=0 "
                           "ORDER BY id DESC").fetchall()
        con.close()
        ls_ = state["session"]
        if ls_ and ls_.ended is None:   # laufende Session sofort mitzaehlen (nicht erst nach dem Speichern)
            rows.insert(0, (None, ls_.mode, ls_.loadout or ls_.mode,
                            datetime.fromtimestamp(ls_.started).strftime("%Y-%m-%d %H:%M"), ls_.elapsed,
                            ls_.cost, session_est(ls_), len(ls_.kills)))
        tot_cost = sum(r[5] or 0 for r in rows)
        tot_val = sum(r[6] or 0 for r in rows)
        tot_h = sum(r[4] or 0 for r in rows) / 3600
        n = len(rows)
        parent.columnconfigure(0, weight=3)
        parent.columnconfigure(1, weight=2)
        # Letzte Session
        hc = card(parent)
        hc.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 10))
        hi = tk.Frame(hc, bg=CARD)
        hi.pack(fill="x", padx=18, pady=14)
        if rows:
            r = rows[0]
            cap(hi, ("Laufende Session · " if r[0] is None else "Letzte Session · ") + r[3][:16]).pack(anchor="w")
            tk.Label(hi, text=r[2], bg=CARD, fg=FG, font=("Segoe UI Black", 22), anchor="w").pack(anchor="w")
            clbl(hi, f"{r[1]}  ·  {fmt_time(r[4] or 0)}", fg=DIM, font=("Segoe UI", 9)).pack(anchor="w")
            kr = tk.Frame(hi, bg=CARD)
            kr.pack(anchor="w", pady=(10, 0))
            prof = (r[6] or 0) - (r[5] or 0)
            for t, v, col in (("Return", f"{(r[6] or 0) / r[5] * 100:.1f}%" if r[5] else "—",
                               pc((r[6] or 0) >= (r[5] or 0))),
                              ("Gewinn", fmt_ped(prof, True), pc(prof >= 0)),
                              ("Umgesetzt", fmt_ped(r[5] or 0), FG), ("Kills", str(r[7]), FG)):
                f = tk.Frame(kr, bg=CARD)
                f.pack(side="left", padx=(0, 34))
                cap(f, t).pack(anchor="w")
                tk.Label(f, text=v, bg=CARD, fg=col, font=("Segoe UI Black", 18)).pack(anchor="w")
        else:
            tk.Label(hi, text="Noch keine Sessions", bg=CARD, fg=FG, font=("Segoe UI Black", 20)).pack(anchor="w")
        bb = tk.Frame(hi, bg=CARD)
        bb.pack(anchor="w", pady=(12, 0))
        flat_btn(bb, "Sessions ansehen", lambda: show_page("sessions")).pack(side="left", padx=(0, 6))
        flat_btn(bb, "▶ Neue Session", lambda: (show_page("live"), start_session()),
                 bg="#1f6f9e", bold=True).pack(side="left")
        # Lifetime-KPIs
        kr2 = tk.Frame(parent, bg=BG)
        kr2.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(0, 10))
        tot = led["totals"]
        prof_all = tot_val - tot_cost
        items = (("Lifetime Return", f"{tot_val / tot_cost * 100:.1f}%" if tot_cost else "—",
                  pc(tot_val >= tot_cost), f"{fmt_ped(prof_all, True)} PED inkl. MU"),
                 ("Lifetime Gewinn", fmt_ped(prof_all, True), pc(prof_all >= 0),
                  f"{fmt_ped(prof_all / n, True) if n else '0'} PED pro Session"),
                 ("Zeit getrackt", f"{int(tot_h)}h {int(tot_h * 60) % 60}m", FG, f"{n} Sessions"),
                 ("Realisiert", fmt_ped(tot["net"], True), pc(tot["net"] >= 0), "nur echte Verkäufe"),
                 ("Umgesetzt", fmt_ped(tot_cost), FG, f"{fmt_ped(tot_cost / n) if n else '0'} PED pro Session"))
        for i, (t, v, col, sub) in enumerate(items):
            kr2.columnconfigure(i, weight=1)
            kc = card(kr2)
            kc.grid(row=0, column=i, sticky="ew", padx=(0 if i == 0 else 8, 0))
            cap(kc, t).pack(anchor="w", padx=12, pady=(10, 0))
            tk.Label(kc, text=v, bg=CARD, fg=col, font=("Segoe UI Black", 18), anchor="w").pack(anchor="w", padx=12)
            clbl(kc, sub, fg=DIM, font=("Segoe UI", 8)).pack(anchor="w", padx=12, pady=(0, 10))
        # Loadouts
        lc = card(parent)
        lc.grid(row=2, column=0, sticky="nsew", padx=(0, 10))
        lh = tk.Frame(lc, bg=CARD)
        lh.pack(fill="x", padx=14, pady=(10, 6))
        cap(lh, "Deine Loadouts").pack(side="left")
        al = clbl(lh, "Alle Loadouts", fg=FG, font=("Segoe UI", 8))
        al.config(cursor="hand2")
        al.pack(side="right")
        al.bind("<Button-1>", lambda e: show_page("loadouts"))
        lrow = tk.Frame(lc, bg=CARD)
        lrow.pack(fill="x", padx=14, pady=(0, 12))
        perf = {}
        for r_ in loadout_performance(state["session"], loadouts):
            if r_[0] not in perf or r_[3] > perf[r_[0]][3]:
                perf[r_[0]] = r_
        names = sorted(loadouts, key=lambda k: -(perf.get(k, (0, 0, 0, 0))[3] or 0))[:3]
        if not names:
            clbl(lrow, "Noch keine Loadouts – oben links auf LOADOUTS", fg=DIM).pack(anchor="w")
        for i, nme in enumerate(names):
            lrow.columnconfigure(i, weight=1)
            p = perf.get(nme)
            cost, val = (p[5] or 0, p[7] or 0) if p else (0, 0)
            lf = tk.Frame(lrow, bg=CARD2, highlightthickness=1, highlightbackground=LINE)
            lf.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else 8, 0))
            top = tk.Frame(lf, bg=CARD2)
            top.pack(fill="x", padx=10, pady=(8, 0))
            flat_btn(top, "Benutzen", lambda n_=nme: (lo_var.set(n_), apply_loadout(), show_page("live")),
                     pady=2, padx=8).pack(side="right")
            tk.Label(lf, text=nme, bg=CARD2, fg=FG, font=("Segoe UI Black", 11), anchor="w").pack(fill="x", padx=10, pady=(14, 0))
            tk.Label(lf, text=loadouts[nme].get("mode", ""), bg=CARD2, fg=DIM, font=("Segoe UI", 8),
                     anchor="w").pack(fill="x", padx=10)
            br = tk.Frame(lf, bg=CARD2)
            br.pack(fill="x", padx=10, pady=(8, 10))
            tk.Label(br, text=fmt_ped(val - cost, True), bg=CARD2, fg=pc(val >= cost),
                     font=("Segoe UI Black", 14)).pack(side="left")
            tk.Label(br, text=(f"{val / cost * 100:.1f}% Return" if cost else "noch keine Daten"),
                     bg=CARD2, fg=DIM, font=("Segoe UI", 8)).pack(side="right")
        # Lifetime-Return im Verlauf (Hochs und Tiefs)
        rc_ = card(parent)
        rc_.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(10, 0))
        rh_ = tk.Frame(rc_, bg=CARD)
        rh_.pack(fill="x", padx=14, pady=(10, 2))
        cap(rh_, "Lifetime-Return im Verlauf").pack(side="left")
        rinfo_ = clbl(rh_, "", fg=DIM, font=("Segoe UI", 8))
        rinfo_.pack(side="left", padx=10)
        rcv_ = tk.Canvas(rc_, bg=CARD, height=170, highlightthickness=0)
        rcv_.pack(fill="x", padx=14, pady=(0, 12))
        pts_ = []   # (zeit, kum_kosten, kum_tt, kum_mu, session_return_mu)
        ck_ = ct_ = cm_ = 0.0
        for r_ in sorted(rows, key=lambda r: r[3] or ""):
            c_, v_ = float(r_[5] or 0), float(r_[6] or 0)
            if c_ <= 0:
                continue
            con2_ = None
            ck_ += c_
            cm_ += v_
            try:
                tt_r = v_ if r_[0] is None else None
            except Exception:
                tt_r = None
            pts_.append([r_[3], ck_, cm_, v_ / c_ * 100])
        # TT-Werte nachladen (rows enthaelt nur den Marktwert)
        try:
            con2_ = db_init()
            ttmap_ = {i_: (lt_ or 0) for i_, lt_ in con2_.execute("SELECT id, loot FROM sessions")}
            con2_.close()
        except sqlite3.Error:
            ttmap_ = {}
        ck2_ = ct2_ = 0.0
        tt_line = []
        for r_ in sorted(rows, key=lambda r: r[3] or ""):
            c_ = float(r_[5] or 0)
            if c_ <= 0:
                continue
            ck2_ += c_
            if r_[0] is None:
                ls2_ = state["session"]
                ct2_ += ls2_.loot_total if ls2_ else 0
            else:
                ct2_ += ttmap_.get(r_[0], 0)
            tt_line.append(ct2_ / ck2_ * 100)

        def draw_ret(_=None):
            rcv_.delete("all")
            w_ = max(300, rcv_.winfo_width() or 900)
            h_ = 170
            if len(pts_) < 2:
                rcv_.create_text(w_ / 2, h_ / 2, fill=DIM, font=("Segoe UI", 9),
                                 text="Ab zwei Sessions mit Kosten erscheint hier der Verlauf.")
                return
            mu_line = [p_[2] / p_[1] * 100 for p_ in pts_]
            ses = [p_[3] for p_ in pts_]
            vals = mu_line + tt_line + [100.0] + [min(max(x, 0), 300) for x in ses]
            lo_, hi_ = min(vals), max(vals)
            lo_, hi_ = min(lo_, 90), max(hi_, 110)
            pl, pr, pt, pb = 44, 10, 8, 18
            n_ = len(pts_)

            def xy(i, v):
                return (pl + i / (n_ - 1) * (w_ - pl - pr), pt + (hi_ - v) / (hi_ - lo_) * (h_ - pt - pb))
            for k_ in range(5):
                v = lo_ + (hi_ - lo_) * k_ / 4
                _x, y = xy(0, v)
                rcv_.create_line(pl, y, w_ - pr, y, fill=LINE)
                rcv_.create_text(pl - 4, y, text=f"{v:.0f}%", anchor="e", fill=DIM, font=("Segoe UI", 7))
            _x, y100 = xy(0, 100)
            rcv_.create_line(pl, y100, w_ - pr, y100, fill=DIM, dash=(4, 3))
            for i, v in enumerate(ses):   # einzelne Sessions als Punkte (gruen = ueber 100 %)
                x, y = xy(i, min(max(v, lo_), hi_))
                col_ = GOOD if v >= 100 else BAD
                rcv_.create_oval(x - 2.5, y - 2.5, x + 2.5, y + 2.5, fill=col_, outline="")
            for line_, col_ in ((tt_line, BLUE), (mu_line, ACC)):
                if len(line_) >= 2:
                    c2 = []
                    for i, v in enumerate(line_):
                        c2 += list(xy(i, v))
                    rcv_.create_line(*c2, fill=col_, width=2)
            for i in (0, n_ // 2, n_ - 1):
                x, _y = xy(i, lo_)
                rcv_.create_text(x, h_ - 7, text=(pts_[i][0] or "")[5:10], fill=DIM, font=("Segoe UI", 7))
            rcv_.create_text(w_ - pr - 4, pt + 2, anchor="ne", fill=ACC, font=("Segoe UI Semibold", 8),
                             text=f"inkl. MU {mu_line[-1]:.1f} %")
            rcv_.create_text(w_ - pr - 4, pt + 16, anchor="ne", fill=BLUE, font=("Segoe UI Semibold", 8),
                             text=f"TT {tt_line[-1]:.1f} %")
            best_ = max(range(n_), key=lambda i: mu_line[i])
            worst_ = min(range(n_), key=lambda i: mu_line[i])
            rinfo_.config(text=f"Punkte = einzelne Sessions · Hoch {mu_line[best_]:.1f} % ({(pts_[best_][0] or '')[5:10]}) "
                               f"· Tief {mu_line[worst_]:.1f} % ({(pts_[worst_][0] or '')[5:10]})")
        rcv_.bind("<Configure>", draw_ret)
        root.after(200, draw_ret)
        # Ergebnis je Modus
        if rows:
            mc = card(parent)
            mc.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(10, 0))
            cap(mc, "Nach Modus (inkl. Markup)").pack(anchor="w", padx=14, pady=(10, 4))
            mrow = tk.Frame(mc, bg=CARD)
            mrow.pack(fill="x", padx=14, pady=(0, 12))
            agg = {}
            for r in rows:
                a_ = agg.setdefault(r[1] or "?", [0, 0.0, 0.0, 0.0])
                a_[0] += 1
                a_[1] += (r[4] or 0) / 3600
                a_[2] += r[5] or 0
                a_[3] += r[6] or 0
            for i, (mo, (n_, hrs, cst, val)) in enumerate(sorted(agg.items(), key=lambda kv: -kv[1][2])):
                mrow.columnconfigure(i, weight=1)
                f_ = tk.Frame(mrow, bg=CARD2, highlightthickness=1, highlightbackground=LINE)
                f_.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else 8, 0))
                pr = val - cst
                tk.Label(f_, text=mo.upper(), bg=CARD2, fg=DIM, font=("Segoe UI Semibold", 8)).pack(anchor="w", padx=10,
                                                                                                    pady=(8, 0))
                tk.Label(f_, text=fmt_ped(pr, True), bg=CARD2, fg=pc(pr >= 0),
                         font=("Segoe UI Black", 15)).pack(anchor="w", padx=10)
                tk.Label(f_, text=(f"{val / cst * 100:.1f}% Return · " if cst else "") + f"{n_} Sessions · "
                         f"{hrs:.1f} h" + (f" · {pr / hrs:+.2f} PED/h" if hrs > 0.05 else ""),
                         bg=CARD2, fg=DIM, font=("Segoe UI", 8)).pack(anchor="w", padx=10, pady=(0, 8))
        # Letzte Sessions
        rc = card(parent)
        rc.grid(row=2, column=1, sticky="nsew")
        rh = tk.Frame(rc, bg=CARD)
        rh.pack(fill="x", padx=14, pady=(10, 6))
        cap(rh, "Letzte Sessions").pack(side="left")
        alls = clbl(rh, "Alle Sessions", fg=FG, font=("Segoe UI", 8))
        alls.config(cursor="hand2")
        alls.pack(side="right")
        alls.bind("<Button-1>", lambda e: show_page("sessions"))
        grid = tk.Frame(rc, bg=CARD)
        grid.pack(fill="x", padx=14, pady=(0, 12))
        for j, h in enumerate(("SESSION", "KILLS", "RETURN", "GEWINN")):
            tk.Label(grid, text=h, bg=CARD, fg=DIM, font=("Segoe UI Semibold", 7),
                     anchor="w" if j == 0 else "e").grid(row=0, column=j, sticky="ew", padx=4)
            grid.columnconfigure(j, weight=2 if j == 0 else 1)
        for i, r in enumerate(rows[:7], start=1):
            prof = (r[6] or 0) - (r[5] or 0)
            vals = (r[2][:16], str(r[7]), f"{(r[6] or 0) / r[5] * 100:.1f}%" if r[5] else "—", fmt_ped(prof, True))
            cols = (FG, FG, pc((r[6] or 0) >= (r[5] or 0)) if r[5] else DIM, pc(prof >= 0))
            for j, (v, col) in enumerate(zip(vals, cols)):
                tk.Label(grid, text=v, bg=CARD, fg=col, font=("Segoe UI Semibold", 9),
                         anchor="w" if j == 0 else "e").grid(row=i, column=j, sticky="ew", padx=4, pady=2)


    # --- Logik
    def set_status(t):
        status_l.config(text=tr(t))

    def start_tailer():
        if state["tailer"]:
            state["tailer"].stop()
        path = cfg["chat_log"]
        if not path:
            set_status("Kein chat.log gesetzt – 'Log-Datei…' klicken")
            return
        state["tailer"] = LogTailer(path, q, start_pos=state.pop("restart_log_pos", None))
        state["tailer"].start()
        set_status(f"Lese: {path}")

    def autosave():
        s = state["session"]
        if s and s.ended is None:
            try:
                d = s.to_dict()
                d["_saved_at"] = time.time()
                RUNNING_PATH.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
            except (OSError, TypeError) as e:
                set_status(f"Autosave-Fehler: {e}")

    def autosave_loop():
        autosave()
        inv_snapshot()
        root.after(30000, autosave_loop)

    def inv_value_now():
        ledger_refresh(True)
        t_ = led["totals"]
        tt_, mu_ = t_.get("tied_tt", 0.0), t_.get("tied_mu", 0.0)
        s_ = state["session"]
        if s_ and s_.ended is None:      # Loot der laufenden Session gehoert schon zum Inventar
            tt_ += s_.loot_total
            mu_ += session_est(s_)
        return tt_, mu_, t_.get("net", 0.0)

    def inv_snapshot(force=False):
        """Inventarwert festhalten: alle 10 Minuten, wenn er sich geaendert hat (oder erzwungen)."""
        now_ = time.time()
        if not force and now_ - state.get("invh_t", 0) < 600:
            return
        try:
            tt_, mu_, net_ = inv_value_now()
        except Exception:
            return
        last_ = state.get("invh_last")
        if force or not last_ or abs(last_[0] - tt_) > 0.01 or abs(last_[1] - mu_) > 0.01:
            inv_hist_add(tt_, mu_, net_)
            state["invh_last"] = (tt_, mu_)
        state["invh_t"] = now_

    def mining_retro_fix(s):
        """Laufende Mining-Session nachtragen: jeder Fund war mindestens ein Drop, und alle Drops mit der
        Sondenzahl des aktuellen Finders (z. B. F-101: 10 Enmatter / 20 Erz) neu berechnen."""
        lo = loadouts[s.loadout]
        act, heal, armor = loadout_costs(lo)
        s.cost_per_action = act
        s.extract_cost = loadout_extract_cost(lo)
        missing = max(0, s.claims - s.actions)
        if missing:
            s.add_action(missing)
        s.extract_acc = s.extracts * s.extract_cost
        s.probes_map = pmap(lo)
        n_ = int(s.probes_map.get(s.search_type, 1))
        s.probes = s.actions * n_
        s.probe_acc = s.probes * s.probe_cost
        # Decay je Loadout neu: Aktionen x aktueller Preis (Sonden getrennt in probe_acc)
        tot = 0.0
        for k_, b_ in s.by_loadout.items():
            cpa_ = loadout_costs(loadouts[k_])[0] if k_ in loadouts else s.cost_per_action
            pr_ = b_.get("actions", 0) * n_ * s.probe_cost if (loadouts.get(k_) or {}).get("mode") == "Mining" else 0.0
            b_["cost"] = b_.get("actions", 0) * cpa_ + pr_
            b_["probe"] = pr_
            tot += b_.get("actions", 0) * cpa_
        s.action_cost = tot
        s.drops_unconfirmed = 0
        if missing:
            set_status(f"{missing} fehlende Drops nachgetragen")

    def try_resume():
        if not RUNNING_PATH.exists():
            return
        try:
            d = json.loads(RUNNING_PATH.read_text(encoding="utf-8"))
            s = Session.from_dict({k: v for k, v in d.items() if k != "_saved_at"})
        except Exception:
            return
        age = time.time() - d.get("_saved_at", time.time())
        if state.get("auto_restarted") or messagebox.askyesno("Session fortsetzen?",
                               f"Es gibt eine nicht beendete {s.mode}-Session "
                               f"({s.loadout or 'ohne Loadout'}, {fmt_time(s.elapsed)}, "
                               f"Return {s.return_pct:.1f}%).\n\nFortsetzen? (Nein = speichern und beenden)"):
            if not s.paused:
                s.paused_total += age  # Zeit ohne Tracker nicht mitzaehlen
            state["session"] = s
            kn = "Frontier Combat Knife, Adjusted"   # einmalige Korrektur: Messer war mit SET-P1-Werten angelegt
            b = s.by_loadout.get(kn)
            if not cfg.get("fix_knife_1") and b and b.get("actions") and kn in loadouts \
                    and abs(b["cost"] / b["actions"] - 0.00071) < 1e-6:
                s.reprice_loadout(kn, loadout_costs(loadouts[kn])[0])
                cfg["fix_knife_1"] = True
                save_config(cfg)
            if not cfg.get("fix_knife_2") and b and b.get("actions") and kn in loadouts \
                    and abs(b["cost"] / b["actions"] - 0.0121) < 1e-6:   # Finder war im Messer-Loadout
                s.reprice_loadout(kn, loadout_costs(loadouts[kn])[0])
                cfg["fix_knife_2"] = True
                save_config(cfg)
            if s.mode == "Mining" and s.loadout in loadouts:
                mining_retro_fix(s)
            used_ = {k_ for k_, v_ in s.by_loadout.items() if v_.get("actions") or v_.get("loot")}
            if len(s.loadout_spans) > 1 and used_:
                sp_ = [x_ for x_ in s.loadout_spans if x_[1] in used_ or x_[1] == s.loadout]
                if sp_ and sp_ != s.loadout_spans:
                    sp_[0][0] = 0.0
                    s.loadout_spans = sp_
                    for k_ in [k_ for k_ in s.by_loadout if k_ not in used_]:
                        s.by_loadout.pop(k_, None)
            mode_var.set(s.mode)
            mode_box.config(state="disabled")
            set_status("Session fortgesetzt" + (" (nach Update)" if state.get("auto_restarted") else ""))
        else:
            state["session"] = s
            stop_session()

    def restart_tracker(reason="Update"):
        """Startet den Tracker neu (z. B. nach einem Update); laufende Session + Log-Position bleiben erhalten."""
        me = Path(sys.executable if FROZEN else __file__).resolve()
        if not FROZEN:
            try:
                import py_compile
                py_compile.compile(str(me), doraise=True)
            except Exception as e:
                set_status(f"Update fehlerhaft, Neustart abgebrochen: {type(e).__name__}")
                return
        autosave()
        t = state.get("tailer")
        try:
            RESTART_FLAG.write_text(json.dumps({"log_pos": t.pos if t else None, "reason": reason}),
                                    encoding="utf-8")
        except OSError:
            pass
        persist_inputs()
        try:
            cfg["main_geometry"] = root.geometry()
            save_config(cfg)
        except Exception:
            pass
        exe = Path(sys.executable)
        w = exe.with_name(exe.name.replace("python", "pythonw"))
        if os.name == "nt" and w.exists():
            exe = w
        flags = 0x00000008 if os.name == "nt" else 0  # DETACHED_PROCESS
        cmd_ = [str(exe)] if FROZEN else [str(exe), str(me)]
        subprocess.Popen(cmd_, cwd=str(APP_DIR), creationflags=flags)
        if t:
            t.stop()
        root.destroy()

    state["self_mtime"] = os.path.getmtime(sys.executable if FROZEN else __file__)

    def check_build_flag():
        """build_exe.flag im Tracker-Ordner -> build_exe.bat unsichtbar starten."""
        try:
            fl = APP_DIR / "build_exe.flag"
            bat = APP_DIR / "build_exe.bat"
            if fl.exists() and bat.exists() and os.name == "nt":
                fl.unlink()
                log = APP_DIR / "build_log.txt"
                subprocess.Popen(
                    f'cmd /c ""{bat}" < nul > "{log}" 2>&1"',
                    cwd=str(APP_DIR), creationflags=0x08000000)
                set_status("Baue .exe im Hintergrund …")
        except Exception as e:
            log_error(f"build flag: {e}")

    def watch_update():
        check_build_flag()
        if FROZEN:      # als .exe kein Selbst-Update ueber die .py-Datei
            return
        try:
            m = os.path.getmtime(__file__)
            if m != state["self_mtime"]:
                state["self_mtime"] = m
                set_status("Neue Version erkannt – starte neu …")
                root.after(1500, restart_tracker)
                return
        except OSError:
            pass
        root.after(3000, watch_update)

    def persist_inputs():
        cfg["cost_per_action"][mode_var.get()] = to_float(cpa_e.get())
        cfg["avatar_name"] = name_e.get().strip()
        cfg["main_alpha"] = float(alpha.get())
        av_l.config(text=cfg["avatar_name"])
        save_config(cfg)

    def on_mode_change(_=None):
        cpa_e.delete(0, "end")
        cpa_e.insert(0, f"{cfg['cost_per_action'][mode_var.get()]}")

    mode_box.bind("<<ComboboxSelected>>", on_mode_change)

    def refresh_loadout_list():
        names = sorted(loadouts)
        lo_box.config(values=["(keins)"] + names)
        if lo_var.get() not in names:
            lo_var.set("(keins)")
        apply_loadout()

    def pmap(lo=None):
        """Sonden je Suchart fuer das aktive (oder angegebene) Loadout."""
        lo = lo if lo is not None else loadouts.get(lo_var.get())
        if lo and lo.get("mode") == "Mining":
            try:
                nx_ = nexus
            except NameError:
                nx_ = None
            return probes_map_for(lo, nx_)
        return dict(cfg.get("probes_per_drop") or {"Erz": 2, "Enmatter": 1})

    def apply_loadout(_=None):
        lo = loadouts.get(lo_var.get())
        cfg["active_loadout"] = lo_var.get() if lo else ""
        if not lo:
            state["heal_cost"] = state["armor_cost"] = state["extract_cost"] = 0.0
            lo_info.config(text="")
            return
        act, heal, armor = loadout_costs(lo)
        state["heal_cost"], state["armor_cost"] = heal, armor
        state["extract_cost"] = loadout_extract_cost(lo)
        s = state["session"]
        if not (s and s.ended is None):
            mode_var.set(lo.get("mode", MODES[0]))
        cpa_e.delete(0, "end")
        cpa_e.insert(0, f"{act:.5f}")
        cfg["cost_per_action"][mode_var.get()] = act
        lo_info.config(text=f"{act * 100:.3f} PEC/Aktion" + (f" | {heal * 100:.2f} PEC/Heal" if heal else "")
                       + (f" | {armor * 100:.2f} PEC/Treffer" if armor else ""))
        if s and s.ended is None:
            s.switch_loadout(lo_var.get(), act, heal, armor)
            s.extract_cost = state["extract_cost"]
            if lo.get("mode") == "Mining":
                new_ = pmap(lo)
                if new_ != s.probes_map and s.mode == "Mining" and s.actions:
                    # bisherige Drops dieser Session mit der richtigen Sondenzahl neu rechnen
                    n_ = int(new_.get(s.search_type, 1))
                    s.probes = s.actions * n_
                    s.probe_acc = s.probes * s.probe_cost
                s.probes_map = new_
        if state["extract_cost"]:
            lo_info.config(text=lo_info.cget("text") + f" | {state['extract_cost'] * 100:.2f} PEC/Abbau")
        save_config(cfg)

    lo_box.bind("<<ComboboxSelected>>", apply_loadout)

    # --- Loadout-Verwaltung
    def open_loadout_manager():
        win = tk.Toplevel(root)
        win.title("Loadouts")
        win.configure(bg=BG)
        win.attributes("-topmost", True)
        left = tk.Frame(win, bg=BG)
        left.pack(side="left", fill="y", padx=8, pady=8)
        lb = tk.Listbox(left, width=24, height=14, bg="#22252b", fg=FG, relief="flat",
                        selectbackground="#3a3f4a", exportselection=False)
        lb.pack(fill="y", expand=True)
        right = tk.Frame(win, bg=BG)
        right.pack(side="left", fill="both", expand=True, padx=8, pady=8)

        hdr = tk.Frame(right, bg=BG)
        hdr.pack(fill="x")
        lbl(hdr, "Name:", fg=DIM).pack(side="left")
        name_v = entry(hdr, 22)
        name_v.pack(side="left", padx=4)
        lbl(hdr, "Modus:", fg=DIM).pack(side="left", padx=(8, 0))
        lmode = tk.StringVar(value=MODES[0])
        ttk.Combobox(hdr, textvariable=lmode, values=MODES, width=9, state="readonly").pack(side="left", padx=4)

        cols = ("Slot", "Item", "Decay PEC", "Ammo-Burn", "Extra PED", "PEC/Nutzung")
        tv = ttk.Treeview(right, columns=cols, show="headings", height=8)
        for c, w in zip(cols, (90, 220, 75, 75, 70, 85)):
            tv.heading(c, text=c)
            tv.column(c, width=w, anchor="w" if c in ("Slot", "Item") else "e")
        tv.pack(fill="both", expand=True, pady=6)
        items = []

        form = tk.Frame(right, bg=BG)
        form.pack(fill="x")
        slot_v = tk.StringVar(value="Waffe")
        ttk.Combobox(form, textvariable=slot_v, values=list(SLOTS), width=11, state="readonly").grid(row=0, column=0)
        iname = entry(form, 26)
        iname.grid(row=0, column=1, padx=4)
        idecay, iammo, iextra = entry(form, 8, "0"), entry(form, 8, "0"), entry(form, 7, "0")
        idecay.grid(row=0, column=2)
        iammo.grid(row=0, column=3, padx=4)
        iextra.grid(row=0, column=4)
        for col, t in enumerate(("Slot", "Item-Name", "Decay PEC", "Ammo-Burn", "Extra PED")):
            lbl(form, t, fg=DIM, font=("Segoe UI", 8)).grid(row=1, column=col, sticky="w")
        fb = tk.Frame(right, bg=BG)
        fb.pack(fill="x", pady=4)
        btn(fb, "🔍 In Datenbank suchen", lambda: db_search()).pack(side="left")
        btn(fb, "+ Item übernehmen", lambda: add_item()).pack(side="left", padx=4)
        btn(fb, "– Item entfernen", lambda: del_item()).pack(side="left")
        sum_l = lbl(right, "", fg=ACC, font=("Segoe UI Semibold", 10))
        sum_l.pack(fill="x", pady=(4, 0))
        lbl(right, "Hinweis: Extra PED z. B. Sonde 0.5 PED pro Drop (Mining) oder Material pro Klick (Crafting).",
            fg=DIM, font=("Segoe UI", 8)).pack(fill="x")
        bb = tk.Frame(right, bg=BG)
        bb.pack(fill="x", pady=6)
        btn(bb, "💾 Speichern", lambda: save_lo()).pack(side="left")
        btn(bb, "Neu", lambda: load_lo(None)).pack(side="left", padx=4)
        btn(bb, "Löschen", lambda: delete_lo()).pack(side="left")
        btn(bb, "Benutzen", lambda: use_lo()).pack(side="right")

        def redraw():
            tv.delete(*tv.get_children())
            for it in items:
                tv.insert("", "end", values=(it["slot"], it["name"], f"{float(it['decay_pec']):.4f}",
                                             f"{float(it['ammo_burn']):.1f}", f"{float(it['extra_ped']):.4f}",
                                             f"{item_cost_ped(it) * 100:.4f}"))
            act, heal, armor = loadout_costs({"items": items})
            sum_l.config(text=f"Kosten pro Aktion: {act * 100:.4f} PEC ({act:.5f} PED)"
                              + (f"   |   pro Heilung: {heal * 100:.4f} PEC" if heal else "")
                              + (f"   |   pro Treffer: {armor * 100:.4f} PEC" if armor else ""))

        def refill_list(select=None):
            lb.delete(0, "end")
            for n in sorted(loadouts):
                lb.insert("end", n)
            if select in loadouts:
                i = sorted(loadouts).index(select)
                lb.selection_set(i)

        def load_lo(name):
            items.clear()
            name_v.delete(0, "end")
            if name and name in loadouts:
                lo = loadouts[name]
                name_v.insert(0, name)
                lmode.set(lo.get("mode", MODES[0]))
                items.extend(json.loads(json.dumps(lo.get("items", []))))
            redraw()

        lb.bind("<<ListboxSelect>>", lambda e: load_lo(lb.get(lb.curselection()[0]) if lb.curselection() else None))

        def add_item():
            if not iname.get().strip():
                return
            new = {"slot": slot_v.get(), "name": iname.get().strip(),
                   "decay_pec": to_float(idecay.get()), "ammo_burn": to_float(iammo.get()),
                   "extra_ped": to_float(iextra.get())}
            old = [i for i, it in enumerate(items) if it["slot"] == new["slot"]]
            if old and new["slot"] != "Sonstiges":
                items[old[0]] = new          # pro Slot nur ein Item: ersetzen statt anhaengen
            else:
                items.append(new)
            for e, v in ((iname, ""), (idecay, "0"), (iammo, "0"), (iextra, "0")):
                e.delete(0, "end")
                e.insert(0, v)
            redraw()

        def del_item():
            sel = tv.selection()
            if sel:
                items.pop(tv.index(sel[0]))
                redraw()

        def save_lo():
            n = name_v.get().strip()
            if not n:
                messagebox.showwarning("Loadout", "Bitte einen Namen eingeben.", parent=win)
                return
            weap = next((it["name"] for it in items if it["slot"] == "Waffe"), "")
            twin = next((k for k, v in loadouts.items() if k != n and v.get("items") == items), None)
            if twin and not messagebox.askyesno(
                    "Loadout", f"„{n}“ hat exakt dieselben Items wie „{twin}“ (Waffe: {weap or '–'}).\n\n"
                               "Hast du vergessen, die Waffe zu tauschen? Trotzdem speichern?", parent=win):
                return
            loadouts[n] = {"mode": lmode.get(), "items": json.loads(json.dumps(items))}
            save_loadouts(loadouts)
            s = state["session"]
            if s and s.ended is None and (s.by_loadout.get(n) or {}).get("actions"):
                act = loadout_costs(loadouts[n])[0]
                b = s.by_loadout[n]
                if abs(b["cost"] - b["actions"] * act) > 1e-6 and messagebox.askyesno(
                        "Kosten korrigieren?", f"In der laufenden Session wurden {b['actions']} Aktionen mit „{n}“ "
                        f"gebucht ({b['cost']:.4f} PED).\n\nMit den neuen Werten neu berechnen "
                        f"({b['actions'] * act:.4f} PED)?", parent=win):
                    s.reprice_loadout(n, act)
            refill_list(n)
            refresh_loadout_list()

        def delete_lo():
            n = name_v.get().strip()
            if n in loadouts and messagebox.askyesno("Löschen", f"Loadout '{n}' löschen?", parent=win):
                del loadouts[n]
                save_loadouts(loadouts)
                refill_list()
                load_lo(None)
                refresh_loadout_list()

        def use_lo():
            save_lo()
            if name_v.get().strip() in loadouts:
                lo_var.set(name_v.get().strip())
                apply_loadout()

        def db_search():
            cat = SLOTS.get(slot_v.get())
            slot_name = slot_v.get()
            text = iname.get().strip()
            if (not cat and slot_name not in NexusDB.SLOT_CATS) or len(text) < 2:
                messagebox.showinfo("Suche", "Slot wählen und mind. 2 Buchstaben vom Item-Namen eingeben.", parent=win)
                return
            res = tk.Toplevel(win)
            res.title(f"Suche: {text}")
            res.attributes("-topmost", True)
            res.configure(bg=BG)
            info = lbl(res, "Suche läuft …", fg=DIM)
            info.pack(fill="x", padx=8, pady=4)
            rl = tk.Listbox(res, width=50, height=14, bg="#22252b", fg=FG, relief="flat")
            rl.pack(fill="both", expand=True, padx=8)
            rows = []

            def worker():
                # 1. Entropia Nexus (vollstaendiger, auch neue Starter-Items), 2. Entropia Central, 3. Cache
                try:
                    found = nexus.search(slot_name, text)
                    for r in found:
                        r["_src"] = "Nexus"
                except Exception:
                    found = []
                if found:
                    root.after(0, lambda: show(found, None))
                    return
                try:
                    found = db.search(cat, text) if cat else []
                    for r in found:
                        r["_src"] = "Central"
                    root.after(0, lambda: show(found, None))
                except Exception as e:
                    cached = db.cached_search(cat, text) if cat else []
                    root.after(0, lambda e=e, c=cached: show(c, None if c else e))

            def show(found, err):
                if not res.winfo_exists():
                    return
                if err:
                    info.config(text=f"Datenbank nicht erreichbar: {err}\nWerte bitte von Hand eintragen.")
                    return
                rows.extend(found)
                for r in found:
                    d, a = ItemDB.extract_costs(r)
                    rl.insert("end", f"{ItemDB.name_of(r)}   (Decay {d if d is not None else '?'} PEC | "
                                     f"Ammo {a if a is not None else '?'})  [{r.get('_src', 'Cache')}]")
                info.config(text=f"{len(found)} Treffer – Doppelklick übernimmt die Werte" if found else "Nichts gefunden")

            def pick(_=None):
                if not rl.curselection():
                    return
                row = rows[rl.curselection()[0]]
                info.config(text="Lade Details …")

                def w2():
                    if row.get("_cached") or row.get("_src") == "Nexus" or not cat:
                        full = row
                    else:
                        full = db.detail(cat, row)
                    if not row.get("_cached") and cat:
                        db._cache_put(cat, full)
                    root.after(0, lambda: done(full))

                def done(full):
                    d, a = ItemDB.extract_costs(full)
                    iname.delete(0, "end")
                    iname.insert(0, ItemDB.name_of(full))
                    idecay.delete(0, "end")
                    idecay.insert(0, f"{d or 0}")
                    iammo.delete(0, "end")
                    iammo.insert(0, f"{a or 0}")
                    if res.winfo_exists():
                        res.destroy()
                    if d is None:
                        messagebox.showinfo("Hinweis", "Decay nicht gefunden – bitte prüfen/ergänzen.", parent=win)
                threading.Thread(target=w2, daemon=True).start()

            rl.bind("<Double-Button-1>", pick)
            threading.Thread(target=worker, daemon=True).start()

        refill_list(lo_var.get())
        load_lo(lo_var.get() if lo_var.get() in loadouts else None)

    def start_session(auto=False):
        persist_inputs()
        s = state["session"]
        if s and s.ended is None:
            return
        lo_name = lo_var.get() if lo_var.get() in loadouts else ""
        state["session"] = Session(mode_var.get(), to_float(cpa_e.get()), state["heal_cost"], lo_name)
        state["session"].armor_cost = state.get("armor_cost", 0.0)
        state["session"].extract_cost = state.get("extract_cost", 0.0)
        state["session"].probe_cost = float(cfg.get("probe_cost", 0.05))
        state["session"].probes_map = pmap(loadouts.get(lo_name))
        state["session"].search_type = cfg.get("mining_search", "Enmatter")
        mode_box.config(state="disabled")
        state["session"].auto = bool(auto)
        set_status(f"{mode_var.get()}-Session läuft" + (" (Auto-Start)" if auto else ""))
        autosave()

    def resume_saved_session(sid):
        """Gespeicherte Session wieder aufnehmen: wird zur laufenden Session (Werte bleiben erhalten),
        der gespeicherte Eintrag wird entfernt und beim naechsten Beenden neu gespeichert."""
        s0 = state["session"]
        if s0 and s0.ended is None:
            messagebox.showinfo("Session fortsetzen", "Es läuft schon eine Session – bitte zuerst beenden.")
            return
        con = db_init()
        con.row_factory = sqlite3.Row
        r = con.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
        con.close()
        if not r:
            return
        r = dict(r)
        if r.get("is_segment"):
            messagebox.showinfo("Session fortsetzen", "Das ist ein Abschnitt einer anderen Session – Abschnitte "
                                "können nicht fortgesetzt werden.")
            return
        if not messagebox.askyesno("Session fortsetzen?",
                                   f"„{r.get('name') or r.get('loadout') or r.get('mode')}“ vom "
                                   f"{(r.get('started') or '')[:16]} wieder aufnehmen?\n\n"
                                   "Alle Werte laufen weiter, beim Beenden wird sie neu gespeichert."):
            return
        try:
            sm = json.loads(r.get("summary") or "{}")
        except json.JSONDecodeError:
            sm = {}
        lo_name = r.get("loadout") or ""
        lo = loadouts.get(lo_name) or {}
        act, heal, armor = loadout_costs(lo) if lo else (to_float(cpa_e.get()), state["heal_cost"], 0.0)
        s = Session(r.get("mode") or "Hunting", act, heal, lo_name)
        s.armor_cost = armor
        s.extract_cost = loadout_extract_cost(lo) if lo else 0.0
        s.probe_cost = float(cfg.get("probe_cost", 0.05))
        s.probes_map = pmap(lo) if lo else pmap()
        s.search_type = cfg.get("mining_search", "Enmatter")
        dur = float(r.get("duration_s") or 0)
        s.started = time.time() - dur          # bisherige Dauer weiterzaehlen
        for f_ in ("actions", "hits", "misses", "claims"):
            setattr(s, f_, int(r.get(f_) or 0))
        cp = sm.get("cost_parts") or {}
        s.action_cost = float(cp.get("waffe", 0) or 0)
        s.armor_acc = float(cp.get("ruestung", 0) or 0)
        s.heal_acc = float(cp.get("heilung", 0) or 0)
        s.extra_cost = float(cp.get("extra", 0) or 0)
        s.enh_acc = float(cp.get("enhancer", 0) or 0)
        s.probe_acc = float(cp.get("sonden", 0) or 0)
        s.extract_acc = float(cp.get("extraktor", 0) or 0)
        rest = float(r.get("cost") or 0) - s.cost
        if rest > 0.0001:
            s.extra_cost += rest               # Teile ohne Aufschluesselung, damit die Summe stimmt
        for it_, q_, v_ in session_loot_all(sid):
            s.loot_value[it_] += v_ or 0
            s.loot_qty[it_] += q_ or 0
        s.loot_total = sum(s.loot_value.values())
        s.skills = Counter(sm.get("skills") or {})
        s.attributes = Counter(sm.get("attributes") or {})
        for f_ in ("deaths", "revives", "armor_hits", "crits", "heals", "enh_breaks", "catches", "bottles",
                   "pulls"):
            if f_ in sm:
                setattr(s, f_, sm[f_])
        for f_ in ("damage_dealt", "damage_taken", "max_hit", "best_pull", "combat_secs"):
            if f_ in sm:
                setattr(s, f_, float(sm[f_] or 0))
        s.globals = [list(g) for g in (sm.get("globals_list") or [])]
        s.by_loadout = sm.get("by_loadout") or {}
        s.loadout_spans = sm.get("loadout_spans") or [[0.0, lo_name]]
        nk = int(r.get("kills") or 0)
        if nk:   # einzelne Kills sind nicht gespeichert -> Durchschnitt je Kill nachbilden
            s.kills = [["", s.loot_total / nk, s.cost / nk] for _ in range(nk)]
            s._cost_mark = s.cost
            s._shots_mark = s.hits + s.misses
        s.name_saved = r.get("name")
        s.orig_started = r.get("started")
        session_delete(int(sid), remove_inventory=True)   # Loot kommt beim Beenden wieder ins Inventar
        state["session"] = s
        if lo_name in loadouts:
            lo_var.set(lo_name)
        mode_var.set(s.mode)
        mode_box.config(state="disabled")
        autosave()
        ledger_refresh(True)
        set_status(f"Session fortgesetzt: {r.get('name') or lo_name or s.mode}")
        show_page("live")

    def toggle_pause():
        s = state["session"]
        if s and s.ended is None:
            s.toggle_pause()
            pause_b.config(text="▶" if s.paused else "⏸")
            set_status("Pausiert" if s.paused else f"{s.mode}-Session läuft")

    SEG_NUM = ("actions", "hits", "misses", "claims", "action_cost", "armor_acc", "heal_acc", "extra_cost", "enh_acc",
               "probe_acc", "extract_acc", "loot_total", "loot_events", "damage_dealt", "damage_taken", "crits",
               "crit_damage", "deaths", "revives", "heals", "armor_hits", "bottles", "pulls", "catches", "enh_breaks",
               "probes", "extracts", "combat_secs")
    SEG_CNT = ("loot_value", "loot_qty", "skills", "attributes", "fish", "fish_value")

    def segment_toggle():
        """Abschnitt: Teil der laufenden Session getrennt auswerten (die Session laeuft einfach weiter)."""
        s = state["session"]
        sg = state.get("segment")
        if sg:
            segment_stop()
            return
        if not (s and s.ended is None):
            messagebox.showinfo("Abschnitt", "Es läuft keine Session. Der Tracker startet sie beim ersten Schuss, "
                                "Drop oder Fang automatisch – danach kannst du Abschnitte setzen.")
            return
        nm = simpledialog.askstring("Abschnitt starten", "Name für diesen Abschnitt (z. B. Mob, Spot, Test):",
                                    initialvalue=f"{s.loadout or s.mode} {datetime.now():%H:%M}")
        if nm is None:
            return
        state["segment"] = {"name": nm.strip() or f"Abschnitt {datetime.now():%H:%M}", "t_wall": time.time(),
                            "t_el": s.elapsed, "kills0": len(s.kills), "glob0": len(s.globals),
                            "num": {f: getattr(s, f, 0) or 0 for f in SEG_NUM},
                            "cnt": {f: dict(getattr(s, f, {}) or {}) for f in SEG_CNT},
                            "by": json.loads(json.dumps(s.by_loadout))}
        seg_b.config(text="◼ Abschnitt beenden", fg=BAD)
        set_status(f"Abschnitt „{state['segment']['name']}“ läuft – die Session läuft normal weiter")

    def segment_diff(s, sg):
        seg = Session(s.mode, s.cost_per_action, s.heal_cost, s.loadout)
        for f in SEG_NUM:
            setattr(seg, f, (getattr(s, f, 0) or 0) - sg["num"].get(f, 0))
        for f in SEG_CNT:
            c_ = Counter()
            old = sg["cnt"].get(f, {})
            for k, v in (getattr(s, f, {}) or {}).items():
                d = v - old.get(k, 0)
                if abs(d) > 1e-9:
                    c_[k] = d
            setattr(seg, f, c_)
        seg.kills = [list(k) for k in s.kills[sg["kills0"]:]]
        seg.globals = [list(g) for g in s.globals[sg["glob0"]:]]
        el = max(0.0, s.elapsed - sg["t_el"])
        seg.started = time.time() - el
        seg.orig_started = datetime.fromtimestamp(sg["t_wall"]).strftime("%Y-%m-%d %H:%M:%S")
        by = {}
        for k, v in s.by_loadout.items():
            o = sg["by"].get(k, {})
            d = {f: (v.get(f, 0) or 0) - (o.get(f, 0) or 0) for f in ("actions", "cost", "loot", "probe")}
            if any(abs(x) > 1e-9 for x in d.values()):
                by[k] = d
        seg.by_loadout = by
        seg.loadout_spans = [[0.0, s.loadout]]
        seg.name_saved = "Abschnitt: " + sg["name"]
        return seg

    def segment_stop(silent=False):
        s = state["session"]
        sg = state.pop("segment", None)
        try:
            seg_b.config(text="◧ Abschnitt", fg=FG)
            seg_l.config(text="")
        except Exception:
            pass
        if not sg or not s:
            return
        seg = segment_diff(s, sg)
        seg.ended = time.time()
        sid = db_save(seg, session_est(seg), segment=True)
        if not silent:
            set_status(f"Abschnitt „{sg['name']}“ gespeichert (#{sid}) – Kosten {seg.cost:.2f}, Loot TT "
                       f"{seg.loot_total:.2f}, Return {seg.return_pct:.1f} %")

    def segment_tick():
        sg = state.get("segment")
        s = state["session"]
        if not sg:
            return
        if not (s and s.ended is None):
            state.pop("segment", None)
            return
        seg = segment_diff(s, sg)
        try:
            seg_l.config(text=f"◧ {sg['name'][:20]}: {fmt_time(seg.elapsed)} · Kosten {seg.cost:.2f} · "
                              f"Loot {seg.loot_total:.2f} TT · {seg.return_pct:.0f} %")
        except Exception:
            pass

    def daily_rotate():
        """Dauer-Tracking: automatisch gestartete Sessions um Mitternacht abschliessen und neu beginnen."""
        s = state["session"]
        if not (s and s.ended is None and getattr(s, "auto", False) and cfg.get("auto_daily", True)):
            return
        if datetime.fromtimestamp(s.started).date() == datetime.now().date() or getattr(s, "orig_started", None):
            return
        mode_, lo_ = s.mode, s.loadout
        stop_session()
        mode_var.set(mode_)
        if lo_ in loadouts:
            lo_var.set(lo_)
        start_session(auto=True)
        set_status("Neuer Tag – Dauer-Tracking läuft in einer neuen Tages-Session weiter")

    def stop_session():
        s = state["session"]
        if not s or s.ended is not None:
            return
        if state.get("segment"):
            segment_stop(silent=True)    # offener Abschnitt wird mit der Session abgeschlossen
        s.stop()
        persist_inputs()
        sid = db_save(s, session_est(s))
        ledger_refresh(True)
        try:
            RUNNING_PATH.unlink()
        except OSError:
            pass
        mode_box.config(state="readonly")
        pause_b.config(text="⏸")
        set_status(f"Session #{sid} gespeichert – {s.return_pct:.1f}% Return")

    def add_actions(n=None):
        s = state["session"]
        if s and s.active:
            k = n if n is not None else int(to_float(act_e.get(), 1))
            if s.mode == "Mining":
                for _ in range(max(0, k)):      # F9 beim Minen = 1 Drop inkl. Sonden
                    s.add_action(1)
                    s.add_drop_probes()
                parser._drop_wall = time.time()
            else:
                s.add_action(k)

    def loot_editor(title, get_rows, set_row, on_close=None):
        """Fenster: Loot-Liste ansehen, Items hinzufuegen, Menge/TT aendern, entfernen."""
        w = tk.Toplevel(root)
        w.title(title)
        w.configure(bg=BG)
        w.attributes("-topmost", True)
        cols = ("Item", "Menge", "TT PED", "MU", "+MU PED", "Gesamt")
        tv = ttk.Treeview(w, columns=cols, show="headings", height=16)
        for c_, wd in zip(cols, (240, 70, 80, 80, 80, 80)):
            tv.heading(c_, text=c_)
            tv.column(c_, width=wd, anchor="w" if c_ == "Item" else "e")
        tv.pack(fill="both", expand=True, padx=10, pady=(10, 4))
        sum_l = clbl(w, "", fg=DIM, font=("Segoe UI", 9))
        sum_l.pack(anchor="w", padx=10)

        def fill_():
            tv.delete(*tv.get_children())
            tt_ = mv_ = 0.0
            for it_, q_, v_ in get_rows():
                pb = led["prices"]
                m_ = est_value(it_, q_ or 0, v_ or 0, pb)
                mu_, unit_, src_ = pb.resolve(it_)
                tv.insert("", "end", iid=it_, values=(it_, f"{q_:g}", f"{v_:.4f}",
                                                      "Stk-Preis" if unit_ else f"{mu_:.0f} %",
                                                      f"{m_ - (v_ or 0):+.2f}", f"{m_:.2f}"))
                tt_ += v_ or 0
                mv_ += m_
            sum_l.config(text=f"Summe: {tt_:.2f} PED TT  +  {mv_ - tt_:.2f} PED MU  =  {mv_:.2f} PED")

        def ask_(it_=None, q_=None, v_=None):
            d = tk.Toplevel(w)
            d.title("Loot")
            d.configure(bg=BG)
            d.attributes("-topmost", True)
            f_ = tk.Frame(d, bg=BG)
            f_.pack(padx=12, pady=10)
            names = sorted(set(inv_price_map()) | set(MINING_RESOURCES))
            iv = tk.StringVar(value=it_ or "")
            ib = ttk.Combobox(f_, textvariable=iv, values=names, width=34)
            if it_:
                ib.config(state="disabled")
            qe, ve = entry(f_, 10, f"{q_:g}" if q_ is not None else "1"), entry(f_, 10, f"{v_:.4f}" if v_ is not None else "")
            for i_, (t_, wd_) in enumerate((("Item", ib), ("Menge", qe), ("TT-Wert gesamt (PED)", ve))):
                tk.Label(f_, text=t_, bg=BG, fg=DIM, font=("Segoe UI", 9)).grid(row=i_, column=0, sticky="w", pady=3)
                wd_.grid(row=i_, column=1, sticky="ew", pady=3, padx=(8, 0))

            def ok_():
                n_ = (iv.get() or "").strip()
                if not n_:
                    return
                set_row(n_, to_float(qe.get(), 0), to_float(ve.get(), 0))
                d.destroy()
                fill_()
            bf = tk.Frame(d, bg=BG)
            bf.pack(fill="x", padx=12, pady=(0, 10))
            flat_btn(bf, "Übernehmen", ok_, fg=BLUE, bold=True).pack(side="left")
            flat_btn(bf, "Abbrechen", d.destroy).pack(side="left", padx=8)

        def sel_():
            s_ = tv.selection()
            if not s_:
                messagebox.showinfo("Loot", "Bitte zuerst ein Item auswählen.", parent=w)
                return None
            v = tv.item(s_[0], "values")
            return s_[0], to_float(v[1], 0), to_float(v[2], 0)

        def edit_():
            r_ = sel_()
            if r_:
                ask_(*r_)

        def del_():
            r_ = sel_()
            if r_ and messagebox.askyesno("Entfernen?", f"„{r_[0]}“ aus dem Loot entfernen?", parent=w):
                set_row(r_[0], 0, 0)
                fill_()

        def close_():
            w.destroy()
            if on_close:
                on_close()
        bb = tk.Frame(w, bg=BG)
        bb.pack(fill="x", padx=10, pady=8)
        flat_btn(bb, "+ Hinzufügen", lambda: ask_(), fg=BLUE).pack(side="left")
        flat_btn(bb, "✎ Ändern", edit_).pack(side="left", padx=6)
        flat_btn(bb, "🗑 Entfernen", del_, fg=BAD).pack(side="left")
        flat_btn(bb, "Schließen", close_).pack(side="right")
        tv.bind("<Double-1>", lambda e: edit_())
        w.protocol("WM_DELETE_WINDOW", close_)
        fill_()

    def live_loot_editor():
        s = state["session"]
        if not (s and s.ended is None):
            messagebox.showinfo("Loot", "Keine laufende Session. Gespeicherte Sessions: SESSIONS → Session "
                                "auswählen → Loot bearbeiten.")
            return

        def rows_():
            return sorted(((i, s.loot_qty[i], v) for i, v in s.loot_value.items()), key=lambda r: -r[2])

        def set_(item, qty, tt):
            old_v = s.loot_value.get(item, 0.0)
            if qty <= 0 and tt <= 0:
                s.loot_value.pop(item, None)
                s.loot_qty.pop(item, None)
            else:
                s.loot_value[item] = tt
                s.loot_qty[item] = qty
            s.loot_total += (tt if (qty > 0 or tt > 0) else 0.0) - old_v
            autosave()
        loot_editor("Loot der laufenden Session", rows_, set_)
        if s.uncounted:
            uw = tk.Toplevel(root)
            uw.title("Erhalten, aber nicht als Loot gezählt")
            uw.configure(bg=BG)
            uw.attributes("-topmost", True)
            clbl(uw, "Kam ohne Kampf davor (Lager, Belohnung, Handel, Crafting) bzw. beim Shrapnel-Umtausch.\n"
                     "Doppelklick = doch als Loot zählen.", fg=DIM, font=("Segoe UI", 8),
                 justify="left").pack(anchor="w", padx=10, pady=(8, 2))
            ut = ttk.Treeview(uw, columns=("Zeit", "Item", "Menge", "TT"), show="headings", height=10)
            for c_, wd in zip(("Zeit", "Item", "Menge", "TT"), (60, 220, 70, 80)):
                ut.heading(c_, text=c_)
                ut.column(c_, width=wd, anchor="w" if c_ in ("Zeit", "Item") else "e")
            for i_, (ts_, it_, q_, v_) in enumerate(s.uncounted):
                ut.insert("", "end", iid=str(i_), values=(log_local_hm(ts_), it_, f"{q_:g}", f"{v_:.4f}"))
            ut.pack(fill="both", expand=True, padx=10, pady=(0, 10))

            def count_(e=None):
                sel = ut.selection()
                if not sel:
                    return
                i_ = int(sel[0])
                ts_, it_, q_, v_ = s.uncounted[i_]
                s.loot_value[it_] += v_
                s.loot_qty[it_] += q_
                s.loot_total += v_
                s.uncounted[i_] = [ts_, it_, 0, 0]
                ut.delete(sel[0])
                autosave()
                set_status(f"{it_} ×{q_:g} als Loot gezählt")
            ut.bind("<Double-1>", count_)

    def add_extra():
        s = state["session"]
        if s and s.ended is None:
            s.extra_cost += to_float(extra_e.get())

    def choose_log():
        p = filedialog.askopenfilename(title="chat.log wählen",
                                       filetypes=[("Chat-Log", "chat.log"), ("Alle", "*.*")])
        if p:
            cfg["chat_log"] = p
            save_config(cfg)
            log_l.config(text=p)
            start_tailer()

    def toggle_compact():
        state["compact"] = not state["compact"]
        if state["compact"]:
            side.pack_forget()
        else:
            side.pack(side="left", fill="y", before=content)

    def show_history(parent=None):
        """Sessions-Seite im Artemis-Stil: Liste mit Suche links, Uebersicht/Details rechts."""
        if parent is None:
            win = tk.Toplevel(root)
            win.title("Sessions")
            win.configure(bg=BG)
            win.geometry("1100x720")
        else:
            for w in parent.winfo_children():
                w.destroy()
            win = parent
        rows = sessions_all()
        win.columnconfigure(1, weight=1)
        win.rowconfigure(0, weight=1)

        # ---- linke Spalte: Suche + Liste
        left = card(win)
        left.grid(row=0, column=0, sticky="nsw", padx=(0, 10))
        sv = tk.StringVar()
        se = tk.Entry(left, textvariable=sv, bg=CARD2, fg=FG, insertbackground=FG, relief="flat", width=30)
        se.pack(fill="x", padx=10, pady=(10, 4), ipady=4)
        clbl(left, "Suche: Name, Loadout, Item · Doppelklick = umbenennen", fg=DIM,
             font=("Segoe UI", 7)).pack(anchor="w", padx=10)
        mf = tk.Frame(left, bg=CARD)
        mf.pack(fill="x", padx=10, pady=(4, 0))
        mflt = tk.StringVar(value=state.get("sess_mode", "Alle"))
        mfl = {}
        for m_ in ["Alle"] + MODES:
            l_ = tk.Label(mf, text=m_, bg="#22262d" if mflt.get() == m_ else CARD, fg=FG if mflt.get() == m_ else DIM,
                          font=("Segoe UI", 8), padx=6, pady=2, cursor="hand2")
            l_.pack(side="left", padx=(0, 2))
            mfl[m_] = l_
        lst = ttk.Treeview(left, columns=("name", "date", "profit"), show="headings", height=24)
        for c, t, w_, a in (("name", "SESSION", 150, "w"), ("date", "DATUM", 80, "w"), ("profit", "GEWINN", 80, "e")):
            lst.heading(c, text=t)
            lst.column(c, width=w_, anchor=a)
        lst.pack(fill="both", expand=True, padx=10, pady=(4, 10))
        lst.tag_configure("pos", foreground=cfg.get("profit_color", GOOD))
        lst.tag_configure("neg", foreground=cfg.get("loss_color", BAD))
        by_id = {r["id"]: r for r in rows}

        def fill(_=None):
            q_ = (sv.get() or "").strip().lower()
            lst.delete(*lst.get_children())
            for k_, l_ in mfl.items():
                l_.config(bg="#22262d" if mflt.get() == k_ else CARD, fg=FG if mflt.get() == k_ else DIM)
            for r in rows:
                if mflt.get() != "Alle" and r.get("mode") != mflt.get():
                    continue
                hay = f"{r['title']} {r.get('loadout') or ''} {r.get('mode')}".lower()
                if q_ and q_ not in hay:
                    items = " ".join(i.lower() for i, _, _ in session_loot(r["id"], 50))
                    if q_ not in items:
                        continue
                lst.insert("", "end", iid=str(r["id"]), values=(r["title"][:22], (r.get("started") or "")[:10],
                                                               fmt_ped(r["profit"], True)),
                           tags=("pos" if r["profit"] >= 0 else "neg",))
        sv.trace_add("write", lambda *a: fill())
        for k_, l_ in mfl.items():
            l_.bind("<Button-1>", lambda e, k__=k_: (mflt.set(k__), state.__setitem__("sess_mode", k__), fill()))
        fill()

        right = tk.Frame(win, bg=BG)
        right.grid(row=0, column=1, sticky="nsew")

        def clear_right():
            for w in right.winfo_children():
                w.destroy()

        def kpi(parent_, title, value, sub="", col=FG):
            k = card(parent_)
            cap(k, title).pack(anchor="w", padx=12, pady=(10, 0))
            tk.Label(k, text=value, bg=CARD, fg=col, font=("Segoe UI Black", 17), anchor="w").pack(anchor="w", padx=12)
            clbl(k, sub, fg=DIM, font=("Segoe UI", 8)).pack(anchor="w", padx=12, pady=(0, 10))
            return k

        def overview():
            clear_right()
            if not rows:
                clbl(right, "Noch keine gespeicherten Sessions.", bg=BG, font=("Segoe UI", 12)).pack(anchor="w")
                return
            rws_ = [r for r in rows if not r.get("is_segment")] or rows   # Abschnitte nicht doppelt zaehlen
            tot_cost = sum(r.get("cost") or 0 for r in rws_)
            tot_val = sum(r["value"] or 0 for r in rws_)
            tot_h = sum(r.get("duration_s") or 0 for r in rws_) / 3600
            hero = card(right)
            hero.pack(fill="x", pady=(0, 10))
            hi = tk.Frame(hero, bg=CARD)
            hi.pack(fill="x", padx=18, pady=12)
            cap(hi, f"Deine Sessions · {rows[-1]['started'][:10]} bis {rows[0]['started'][:10]}").pack(anchor="w")
            tk.Label(hi, text=f"{len(rows)} Sessions", bg=CARD, fg=FG, font=("Segoe UI Black", 20)).pack(anchor="w")
            clbl(hi, f"{int(tot_h)}h {int(tot_h * 60) % 60}m getrackt", fg=DIM, font=("Segoe UI", 9)).pack(anchor="w")
            kr = tk.Frame(hi, bg=CARD)
            kr.pack(anchor="w", pady=(8, 0))
            for t, v, c in (("Gewinn (Marktwert)", fmt_ped(tot_val - tot_cost, True), pc(tot_val >= tot_cost)),
                            ("Return", f"{tot_val / tot_cost * 100:.1f}%" if tot_cost else "—", pc(tot_val >= tot_cost)),
                            ("Umgesetzt", fmt_ped(tot_cost), FG)):
                f = tk.Frame(kr, bg=CARD)
                f.pack(side="left", padx=(0, 34))
                cap(f, t).pack(anchor="w")
                tk.Label(f, text=v, bg=CARD, fg=c, font=("Segoe UI Black", 16)).pack(anchor="w")
            # KPIs
            month = datetime.now().strftime("%Y-%m")
            mrows = [r for r in rows if (r.get("started") or "").startswith(month)]
            mprof = sum(r["profit"] for r in mrows)
            be = sum(1 for r in rows if r["ret"] is not None and r["ret"] >= 100)
            glob = sum((r.get("globals") or 0) + (r.get("hofs") or 0) for r in rows)
            avg_h = tot_h / len(rows)
            kg = tk.Frame(right, bg=BG)
            kg.pack(fill="x", pady=(0, 10))
            for i, (t, v, sub, c) in enumerate((
                    ("Diesen Monat", fmt_ped(mprof, True), f"{len(mrows)} Sessions", pc(mprof >= 0)),
                    ("Globals / HoFs", str(glob), "über alle Sessions", ACC),
                    ("Über Break-even", str(be), f"von {len(rows)} Sessions", FG),
                    ("Ø Session", f"{int(avg_h)}h {int(avg_h * 60) % 60}m", f"{fmt_ped(tot_cost / len(rows))} PED umgesetzt", FG))):
                kg.columnconfigure(i, weight=1)
                kpi(kg, t, v, sub, c).grid(row=0, column=i, sticky="ew", padx=(0 if i == 0 else 8, 0))
            # Return pro Session (letzte 12)
            cc = card(right)
            cc.pack(fill="x", pady=(0, 10))
            cap(cc, "Return pro Session · letzte 12").pack(anchor="w", padx=14, pady=(10, 0))
            cv = tk.Canvas(cc, bg=CARD, highlightthickness=0, height=120)
            cv.pack(fill="x", padx=14, pady=(4, 4))
            clbl(cc, "Gestrichelt: Break-even (100 %) · gekappt bei 160 % · Klick auf Balken öffnet Session",
                 fg=DIM, font=("Segoe UI", 7)).pack(anchor="w", padx=14, pady=(0, 8))
            last = list(reversed(rows[:12]))

            def draw_bars(_=None):
                cv.delete("all")
                w_ = max(cv.winfo_width(), 300)
                h_ = 120
                n = max(len(last), 1)
                bw = w_ / n
                y100 = h_ - (100 / 160) * (h_ - 6)
                cv.create_line(0, y100, w_, y100, fill=DIM, dash=(3, 3))
                for i, r in enumerate(last):
                    rv = min(r["ret"] or 0, 160)
                    top = h_ - (rv / 160) * (h_ - 6)
                    col = pc((r["ret"] or 0) >= 100)
                    x0, x1 = i * bw + 3, (i + 1) * bw - 3
                    bid = cv.create_rectangle(x0, max(top, 2), x1, h_, fill=col, outline="")
                    cv.tag_bind(bid, "<Button-1>", lambda e, sid=r["id"]: detail(sid))
            cv.bind("<Configure>", draw_bars)
            draw_bars()
            # Beste / schlechteste
            bw_ = tk.Frame(right, bg=BG)
            bw_.pack(fill="x")
            srt = sorted(rows, key=lambda r: r["profit"])
            for col_i, (title, sel) in enumerate((("Beste Sessions", list(reversed(srt))[:2]),
                                                  ("Schlechteste Sessions", srt[:2]))):
                bw_.columnconfigure(col_i, weight=1)
                bc = card(bw_)
                bc.grid(row=0, column=col_i, sticky="nsew", padx=(0 if col_i == 0 else 10, 0))
                cap(bc, title).pack(anchor="w", padx=14, pady=(10, 4))
                for r in sel:
                    f = tk.Frame(bc, bg=CARD2, highlightthickness=1, highlightbackground=LINE, cursor="hand2")
                    f.pack(fill="x", padx=14, pady=(0, 8))
                    t1 = tk.Label(f, text=r["title"], bg=CARD2, fg=FG, font=("Segoe UI Black", 11), anchor="w")
                    t1.pack(fill="x", padx=10, pady=(6, 0))
                    t2 = tk.Label(f, text=f"{(r.get('started') or '')[:10]} · {fmt_time(r.get('duration_s') or 0)}",
                                  bg=CARD2, fg=DIM, font=("Segoe UI", 8), anchor="w")
                    t2.pack(fill="x", padx=10)
                    t3 = tk.Label(f, text=fmt_ped(r["profit"], True), bg=CARD2, fg=pc(r["profit"] >= 0),
                                  font=("Segoe UI Black", 14), anchor="w")
                    t3.pack(fill="x", padx=10, pady=(0, 6))
                    for w_ in (f, t1, t2, t3):
                        w_.bind("<Button-1>", lambda e, sid=r["id"]: detail(sid))
            bb = tk.Frame(right, bg=BG)
            bb.pack(fill="x", pady=8)
            flat_btn(bb, "Auswertung je Loadout", loadout_window, pady=4).pack(side="left")
            flat_btn(bb, "Als CSV exportieren (Excel)", export_csv, pady=4).pack(side="left", padx=8)

        def detail(sid):
            r = by_id.get(int(sid))
            if not r:
                return
            clear_right()
            sm = r["summary"]
            top = tk.Frame(right, bg=BG)
            top.pack(fill="x", pady=(0, 6))
            flat_btn(top, "← Übersicht", overview, pady=3).pack(side="left")
            flat_btn(top, "Umbenennen", lambda: rename(sid), pady=3).pack(side="left", padx=6)
            flat_btn(top, "✎ Bearbeiten", lambda: edit_session(sid), pady=3).pack(side="left")
            flat_btn(top, "▶ Fortsetzen", lambda: resume_saved_session(sid), fg=BLUE, pady=3).pack(side="left",
                                                                                              padx=(6, 0))
            flat_btn(top, "🗑 Löschen", lambda: delete_session(sid), fg=BAD, pady=3).pack(side="left", padx=6)
            hero = card(right)
            hero.pack(fill="x", pady=(0, 10))
            hi = tk.Frame(hero, bg=CARD)
            hi.pack(fill="x", padx=18, pady=12)
            cap(hi, f"{r.get('mode')} · {r.get('loadout') or 'ohne Loadout'} · {(r.get('started') or '')[:16]}").pack(anchor="w")
            tk.Label(hi, text=r["title"], bg=CARD, fg=FG, font=("Segoe UI Black", 20)).pack(anchor="w")
            kr = tk.Frame(hi, bg=CARD)
            kr.pack(anchor="w", pady=(8, 0))
            kills = r.get("kills") or 0
            for t, v, c in (("Gewinn (TT)", fmt_ped(r["profit_tt"], True), pc(r["profit_tt"] >= 0)),
                            ("Return (TT)", f"{r['ret_tt']:.1f}%" if r["ret_tt"] is not None else "—",
                             pc((r["ret_tt"] or 0) >= 100)),
                            ("Gewinn inkl. MU", fmt_ped(r["profit"], True), pc(r["profit"] >= 0)),
                            ("Return inkl. MU", f"{r['ret']:.1f}%" if r["ret"] is not None else "—",
                             pc((r["ret"] or 0) >= 100)),
                            ("Dauer", fmt_time(r.get("duration_s") or 0), FG), ("Kills", str(kills), FG)):
                f = tk.Frame(kr, bg=CARD)
                f.pack(side="left", padx=(0, 30))
                cap(f, t).pack(anchor="w")
                tk.Label(f, text=v, bg=CARD, fg=c, font=("Segoe UI Black", 16)).pack(anchor="w")
            g = tk.Frame(right, bg=BG)
            g.pack(fill="both", expand=True)
            g.columnconfigure(0, weight=1)
            g.columnconfigure(1, weight=1)
            c1 = card(g)
            c1.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
            cap(c1, "Kosten & Ertrag").pack(anchor="w", padx=14, pady=(10, 4))
            cp = sm.get("cost_parts") or {}
            multis = sm.get("kill_multis") or []
            lines = [("Kosten gesamt", fmt_ped(r.get("cost") or 0)),
                     ("  Waffe & Werkzeug", fmt_ped(cp.get("waffe", r.get("cost") or 0))),
                     ("  Rüstung", fmt_ped(cp.get("ruestung", 0))), ("  Heilung", fmt_ped(cp.get("heilung", 0))),
                     ("  Extra", fmt_ped(cp.get("extra", 0))),
                     *([("  Sonden", fmt_ped(cp["sonden"]))] if cp.get("sonden") else []),
                     *([("  Extraktor", fmt_ped(cp["extraktor"]))] if cp.get("extraktor") else []),
                     *([("  Enhancer", fmt_ped(cp["enhancer"]))] if cp.get("enhancer") else []),
                     ("Loot TT", fmt_ped(r.get("loot") or 0)),
                     ("  + MU-Aufschlag", fmt_ped(r["mu_part"], True)),
                     ("  = Loot inkl. MU", fmt_ped(r["value"] or 0)),
                     ("Ø Loot / Kill", fmt_ped((r["value"] or 0) / kills) if kills else "–"),
                     ("Bester Kill", fmt_ped(sm.get("best_kill", 0))),
                     ("Ø Multiplikator", f"{sum(multis) / len(multis):.2f}x" if multis else "–"),
                     ("Sweat", f"{sm.get('bottles', 0):g} Flaschen / {sm.get('pulls', 0)} Pulls"),
                     ("Tode", str(sm.get("deaths", 0)))]
            for a, b in lines:
                rf = tk.Frame(c1, bg=CARD)
                rf.pack(fill="x", padx=14)
                clbl(rf, a, fg=DIM, font=("Segoe UI", 9)).pack(side="left")
                clbl(rf, b, font=("Segoe UI Semibold", 9)).pack(side="right")
            clbl(c1, "").pack()
            c2 = card(g)
            c2.grid(row=0, column=1, sticky="nsew")
            lh = tk.Frame(c2, bg=CARD)
            lh.pack(fill="x", padx=14, pady=(10, 4))
            cap(lh, "Loot dieser Session").pack(side="left")
            flat_btn(lh, "✎ Loot bearbeiten", lambda: loot_editor(
                f"Loot – {r['title']}", lambda: session_loot_all(r["id"]),
                lambda it_, q_, v_: session_loot_set(r["id"], it_, q_, v_, led["prices"]),
                on_close=lambda: (ledger_refresh(True), detail_after_reload(sid))), pady=2).pack(side="right")
            all_l = session_loot_all(r["id"])
            for item, qty, val in all_l[:25]:
                rf = tk.Frame(c2, bg=CARD)
                rf.pack(fill="x", padx=14)
                mv_ = est_value(item, qty or 0, val or 0, led["prices"])
                clbl(rf, f"{item} ×{qty:g}", font=("Segoe UI", 9)).pack(side="left")
                clbl(rf, f"{fmt_ped(val)} TT  {mv_ - (val or 0):+.2f} MU  = {fmt_ped(mv_)}", fg=DIM,
                     font=("Segoe UI", 9)).pack(side="right")
            if len(all_l) > 25:
                clbl(c2, f"… und {len(all_l) - 25} weitere (Loot bearbeiten)", fg=DIM,
                     font=("Segoe UI", 8)).pack(anchor="w", padx=14)
            if not all_l:
                clbl(c2, "Kein Loot gespeichert – mit „Loot bearbeiten“ nachtragen.", fg=DIM,
                     font=("Segoe UI", 8)).pack(anchor="w", padx=14)
            if r.get("mode") == "Mining":
                try:
                    con_ = mine_db()
                    cl_ = con_.execute("SELECT ts, resource, amount, tt, depth, size FROM mining_claims "
                                       "WHERE session=? ORDER BY ts", (r.get("started"),)).fetchall()
                    nd_ = con_.execute("SELECT COUNT(*) FROM mining_drops WHERE session=?",
                                       (r.get("started"),)).fetchone()[0]
                    con_.close()
                except sqlite3.Error:
                    cl_, nd_ = [], 0
                c3 = card(g)
                c3.grid(row=1, column=0, columnspan=2, sticky="nsew", pady=(10, 0))
                drops_ = max(nd_, r.get("actions") or 0)
                cap(c3, f"Funde ({len(cl_)} Claims aus {drops_} Drops"
                        + (f" · Trefferquote {len(cl_) / drops_ * 100:.0f} %" if drops_ else "") + ")").pack(
                    anchor="w", padx=14, pady=(10, 4))
                for ts_, res_, am_, tt_, dp_, sz_ in cl_[-30:]:
                    rf = tk.Frame(c3, bg=CARD)
                    rf.pack(fill="x", padx=14)
                    clbl(rf, f"{log_local_hm(ts_)}  {res_}" + (f"  · {sz_}" if sz_ else ""),
                         font=("Segoe UI", 9)).pack(side="left")
                    clbl(rf, f"{am_ or 0:g} Stk · {tt_ or 0:.2f} TT" + (f" · {dp_:g} m" if dp_ else ""),
                         fg=DIM, font=("Segoe UI", 9)).pack(side="right")
                if not cl_:
                    clbl(c3, "Keine Claims zu dieser Session gespeichert.", fg=DIM,
                         font=("Segoe UI", 8)).pack(anchor="w", padx=14)
                clbl(c3, "").pack()
            cap(c2, "Top-Skills").pack(anchor="w", padx=14, pady=(10, 4))
            sk = sorted((sm.get("skills") or {}).items(), key=lambda kv: -kv[1])[:6]
            for k_, v_ in sk or [("–", 0)]:
                rf = tk.Frame(c2, bg=CARD)
                rf.pack(fill="x", padx=14)
                clbl(rf, k_, font=("Segoe UI", 9)).pack(side="left")
                clbl(rf, f"+{v_:.2f}" if v_ else "", fg=GOOD, font=("Segoe UI", 9)).pack(side="right")
            clbl(c2, "").pack()

        def edit_session(sid):
            r = by_id.get(int(sid))
            if not r:
                return
            ew = tk.Toplevel(root)
            ew.title(f"Session bearbeiten – {r['title']}")
            ew.configure(bg=BG)
            ew.attributes("-topmost", True)
            frm = tk.Frame(ew, bg=BG)
            frm.pack(padx=16, pady=12)
            fields = {}

            def row_(lbl_text, widget, i):
                tk.Label(frm, text=lbl_text, bg=BG, fg=DIM, font=("Segoe UI", 9), anchor="w").grid(
                    row=i, column=0, sticky="w", pady=4, padx=(0, 10))
                widget.grid(row=i, column=1, sticky="ew", pady=4)

            fields["name"] = entry(frm, 32, r.get("name") or "")
            row_("Name", fields["name"], 0)
            lo_v = tk.StringVar(value=r.get("loadout") or "")
            fields["loadout"] = ttk.Combobox(frm, textvariable=lo_v, values=[""] + sorted(loadouts), width=30)
            row_("Loadout", fields["loadout"], 1)
            mo_v = tk.StringVar(value=r.get("mode") or MODES[0])
            fields["mode"] = ttk.Combobox(frm, textvariable=mo_v, values=MODES, width=30, state="readonly")
            row_("Modus", fields["mode"], 2)
            fields["cost"] = entry(frm, 14, f"{r.get('cost') or 0:.4f}")
            row_("Kosten gesamt (PED)", fields["cost"], 3)
            fields["notes"] = entry(frm, 32, r.get("notes") or "")
            row_("Notiz", fields["notes"], 4)
            tk.Label(frm, text=f"Loot: {fmt_ped(r.get('loot') or 0)} TT · {fmt_ped(r['value'] or 0)} Marktwert "
                               "(Loot ändern: Inventar)", bg=BG, fg=DIM, font=("Segoe UI", 8)).grid(
                row=5, column=0, columnspan=2, sticky="w", pady=(6, 0))

            def save_():
                session_update(int(sid), name=fields["name"].get().strip(), loadout=lo_v.get().strip(),
                               mode=mo_v.get(), cost=to_float(fields["cost"].get(), r.get("cost") or 0),
                               notes=fields["notes"].get().strip())
                ew.destroy()
                ledger_refresh(True)
                detail_after_reload(sid)   # Seite neu laden und Session wieder oeffnen

            bb_ = tk.Frame(ew, bg=BG)
            bb_.pack(fill="x", padx=16, pady=(0, 12))
            flat_btn(bb_, "Speichern", save_, fg=BLUE, bold=True).pack(side="left")
            flat_btn(bb_, "Abbrechen", ew.destroy).pack(side="left", padx=8)

        def detail_after_reload(sid):
            # nach dem Neuaufbau der Seite die bearbeitete Session wieder oeffnen
            q.put(("open_session", int(sid)))

        def delete_session(sid):
            r = by_id.get(int(sid))
            if not r:
                return
            if not messagebox.askyesno("Session löschen?",
                                       f"Session '{r['title']}' ({(r.get('started') or '')[:16]}, "
                                       f"Gewinn {fmt_ped(r['profit'], True)}) endgültig löschen?"):
                return
            inv = False if r.get("is_segment") else messagebox.askyesno("Inventar anpassen?",
                                      "Den Loot dieser Session auch wieder aus dem Inventar abziehen?\n\n"
                                      "Ja = Inventar korrigieren (empfohlen bei Fehl-Sessions)\n"
                                      "Nein = Inventar unverändert lassen")
            session_delete(int(sid), remove_inventory=inv)
            ledger_refresh(True)
            set_status(f"Session '{r['title']}' gelöscht")
            if parent is not None:
                show_history(win)
            else:
                win.destroy()

        def rename(sid):
            r = by_id.get(int(sid))
            if not r:
                return
            nm = simpledialog.askstring("Session umbenennen", "Neuer Name:", initialvalue=r.get("name") or "")
            if nm is None:
                return
            session_rename(int(sid), nm.strip())
            r["name"] = nm.strip() or None
            r["title"] = r["name"] or f"{r.get('loadout') or r.get('mode')} #{r['id']}"
            fill()
            detail(sid)

        lst.bind("<<TreeviewSelect>>", lambda e: detail(lst.selection()[0]) if lst.selection() else None)
        lst.bind("<Double-1>", lambda e: rename(lst.identify_row(e.y)) if lst.identify_row(e.y) else None)

        def loadout_window():
            lw = tk.Toplevel(root)
            lw.title("Auswertung je Loadout")
            lw.configure(bg=BG)
            pcols = ("Loadout", "Modus", "Sessions", "Stunden", "Aktionen", "Kosten", "Loot TT", "Marktwert",
                     "Return %", "PED/h")
            pv = ttk.Treeview(lw, columns=pcols, show="headings", height=12)
            for c in pcols:
                pv.heading(c, text=c)
                pv.column(c, width=150 if c == "Loadout" else 80, anchor="w" if c == "Loadout" else "e")
            for lo, mode, n, secs, acts, cost, loot, mu in loadout_performance(state["session"], loadouts):
                h = (secs or 0) / 3600
                pv.insert("", "end", values=(lo, mode, n, f"{h:.1f}", acts or 0, f"{cost or 0:.2f}",
                                             f"{loot or 0:.2f}", f"{mu or 0:.2f}",
                                             f"{(mu or 0) / cost * 100:.1f}" if cost else "–",
                                             f"{((mu or 0) - (cost or 0)) / h:+.2f}" if h > 0.01 else "–"))
            pv.pack(fill="both", expand=True, padx=8, pady=8)

        def export_csv():
            import csv
            p = filedialog.asksaveasfilename(defaultextension=".csv",
                                             initialfile="entropia_sessions.csv", filetypes=[("CSV", "*.csv")])
            if not p:
                return
            con = db_init()
            rows_ = con.execute("SELECT * FROM sessions ORDER BY id").fetchall()
            names = [d[0] for d in con.execute("SELECT * FROM sessions LIMIT 0").description]
            con.close()
            with open(p, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f, delimiter=";")
                w.writerow(names)
                w.writerows(rows_)
            messagebox.showinfo("Export", f"{len(rows_)} Sessions exportiert.")

        pend = state.pop("pending_session", None)
        if pend and pend in by_id:
            detail(pend)
        else:
            overview()

    # ---------------------------------------------------------------- Mobs: Erkennung, Kills, Drop-Datenbank
    mobst = {"cur": None, "lvl": None, "t": 0.0, "busy": False, "scan_t": 0.0, "pending": None,
             "skill_mark": None, "known": Counter(), "recent": deque(maxlen=12),
             "seen": Counter({n_: c_ for n_, c_ in (cfg.get("mob_seen") or {}).items() if mob_name_plausible(n_)})}

    def mob_known():
        k_ = set(mobst["known"])
        k_ |= {n for n, c in mobst["seen"].items() if c >= 3 and mob_name_plausible(n)}
        return k_

    def mob_load_names():
        def work():
            q.put(("mob_names", mob_names_from_log(cfg.get("chat_log", ""))))
        threading.Thread(target=work, daemon=True).start()

    def mob_seen(plates):
        if not plates:
            return
        plates = [p_ for p_ in plates if p_[0] in mobst["known"] or mob_name_plausible(p_[0])]
        if not plates:
            return
        name, lvl, _d = plates[0]
        # abgeschnittene Namen ("Sabakuma Hatchl") auf den laengsten passenden bekannten Namen erweitern
        longer = [n for n in mobst["seen"] if n.lower().startswith(name.lower()) and len(n) > len(name)]
        if longer:
            name = max(longer, key=lambda n: mobst["seen"][n])
        mobst["seen"][name] += 1
        mobst["recent"].append((time.time(), name, lvl))
        mobst["cur"], mobst["lvl"], mobst["t"] = name, lvl, time.time()
        if sum(mobst["seen"].values()) % 20 == 0:
            cfg["mob_seen"] = dict(mobst["seen"].most_common(400))
            save_config(cfg)
        try:
            mob_l.config(text=f"🐾 {name}" + (f" (L{lvl})" if lvl is not None else ""))
        except Exception:
            pass

    def mob_current():
        man = (mob_var.get() or "").strip()
        if man and man != "automatisch":
            return man, None, "manuell"
        now = time.time()
        kn_ = mob_known()
        rec = [(n, l) for t, n, l in mobst["recent"] if now - t < 90 and (n in kn_ or mobst["seen"][n] >= 5)]
        if rec:
            n_ = Counter(n for n, _l in rec).most_common(1)[0][0]
            l_ = next((l for n, l in reversed(rec) if n == n_), None)
            return n_, l_, "erkannt"
        return "Unbekannt", None, "–"

    def mob_scan_tick():
        s_ = state["session"]
        if not (cfg.get("mob_scan", True) and s_ and s_.active and s_.mode == "Hunting" and s_.in_combat):
            return
        if mobst["busy"] or time.time() - mobst["scan_t"] < float(cfg.get("mob_scan_s", 4)) or not game_foreground():
            return
        mobst["busy"] = True
        mobst["scan_t"] = time.time()
        rect_ = game_rect()
        known_ = mob_known()

        def work():
            try:
                ln_ = ocr.find_lines()
                if rect_:
                    ln_ = [l_ for l_ in ln_ if rect_[0] <= l_[0] < rect_[2] and rect_[1] <= l_[1] < rect_[3]]
                pl_ = parse_nameplates(ln_, rect_, known_)
                try:   # Diagnose (nur Spielfenster, nur Zeilen, die wie Namensschilder aussehen)
                    (APP_DIR / "mob_scan_debug.txt").write_text(
                        f"{datetime.now():%H:%M:%S} rect={rect_} zeilen={len(ln_)}\n"
                        + "\n".join(l_[4] for l_ in ln_ if re.match(r"^\W*L\s?\S{1,3}\s", l_[4]))
                        + f"\nERKANNT: {pl_[:3]}\n", encoding="utf-8")
                except OSError:
                    pass
            except Exception:
                pl_ = []
            mobst["busy"] = False
            q.put(("mob_seen", pl_))
        threading.Thread(target=work, daemon=True).start()

    def mob_finish():
        k = mobst["pending"]
        mobst["pending"] = None
        if not k or not k["items"]:
            return
        s_ = state["session"]
        if s_ is not None:   # Skills seit dem letzten Kill (inkl. der Zeilen kurz nach dem Loot) diesem Kill zuschreiben
            snap = mobst.get("sk_snap") or Counter()
            diff = {sk: v - snap.get(sk, 0.0) for sk, v in s_.skills.items() if v - snap.get(sk, 0.0) > 1e-9}
            k["skills"] = diff
            k["skill"] = sum(diff.values())
            mobst["sk_snap"] = Counter(s_.skills)
        k["tt"] = sum(v for _i, _q, v in k["items"])
        k["mu"] = sum(est_value(i, q_, v, led["prices"]) for i, q_, v in k["items"])
        try:
            mob_kill_add(k)
        except sqlite3.Error as e_:
            set_status(f"Mob-Datenbank: {e_}")

    def mob_on_loot(new, s_):
        it_, q_, v_ = parser.kill_item
        sk_now = sum(s_.skills.values())
        if new:
            mob_finish()
            if mobst.get("sk_snap") is None or mobst.get("sk_sess") is not s_:
                mobst["sk_sess"] = s_
                # erster Kill der Session: alles seit Session-Start; nach Neustart des Trackers: ab jetzt
                mobst["sk_snap"] = Counter() if len(s_.kills) <= 1 else Counter(s_.skills)
            if mobst["skill_mark"] is None:
                mobst["skill_mark"] = sk_now
            name, lvl, src = mob_current()
            mobst["pending"] = {"ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "session": session_key(),
                                "mob": name, "level": lvl, "src": src, "items": [],
                                "cost": s_.kills[-1][2] if s_.kills else 0.0,
                                "skill": max(0.0, sk_now - mobst["skill_mark"]), "deadline": time.time() + 6}
            mobst["skill_mark"] = sk_now
        if mobst["pending"]:
            mobst["pending"]["items"].append((it_, q_, v_))
            mobst["pending"]["deadline"] = time.time() + 6

    def mob_tick():
        if mobst["pending"] and time.time() > mobst["pending"]["deadline"]:
            mob_finish()
        mob_scan_tick()

    def build_mobs(parent):
        for w in parent.winfo_children():
            w.destroy()
        parent.columnconfigure(1, weight=1)
        lc = card(parent)
        lc.grid(row=0, column=0, sticky="nsw", padx=(0, 10))
        st_ = mob_stats()
        cap(lc, f"{len(st_)} Mobs · {sum(r[1] for r in st_)} Kills").pack(anchor="w", padx=12, pady=(10, 4))
        cols = ("Mob", "Kills", "Ø Loot TT", "Return TT", "Ø Kosten", "Skill/Kill", "Skill/100 PED")
        tv = ttk.Treeview(lc, columns=cols, show="headings", height=24)
        for c_, w_ in zip(cols, (170, 45, 70, 70, 65, 60, 80)):
            tv.heading(c_, text=c_)
            tv.column(c_, width=w_, anchor="w" if c_ == "Mob" else "e")
        for mob, n, tt, mu, cost, sk, last, best in st_:
            tv.insert("", "end", iid=mob, values=(mob, n, f"{(tt or 0) / n:.3f}",
                                                  f"{(tt or 0) / cost * 100:.0f} %" if cost else "–",
                                                  f"{(cost or 0) / n:.3f}", f"{(sk or 0) / n:.2f}",
                                                  f"{(sk or 0) / cost * 100:.1f}" if cost else "–"))
        tv.pack(fill="both", expand=True, padx=12, pady=(0, 6))
        bb = tk.Frame(lc, bg=CARD)
        bb.pack(fill="x", padx=12, pady=(0, 10))
        rc = tk.Frame(parent, bg=BG)
        rc.grid(row=0, column=1, sticky="nsew")

        def show_(mob):
            for w in rc.winfo_children():
                w.destroy()
            r_ = next((r for r in st_ if r[0] == mob), None)
            if not r_:
                return
            _m, n, tt, mu, cost, sk, last, best = r_
            hero = card(rc)
            hero.pack(fill="x", pady=(0, 10))
            hi = tk.Frame(hero, bg=CARD)
            hi.pack(fill="x", padx=18, pady=12)
            tk.Label(hi, text=mob, bg=CARD, fg=FG, font=("Segoe UI Black", 18)).pack(anchor="w")
            kr = tk.Frame(hi, bg=CARD)
            kr.pack(anchor="w", pady=(6, 0))
            for t, v, c in (("Kills", str(n), FG), ("Ø Loot TT", fmt_ped((tt or 0) / n), FG),
                            ("Return TT", f"{(tt or 0) / cost * 100:.1f} %" if cost else "–",
                             pc((tt or 0) >= (cost or 0))),
                            ("+ MU", fmt_ped((mu or 0) - (tt or 0), True), ACC),
                            ("Bester Kill", fmt_ped(best or 0), GOOD), ("Skill / Kill", f"{(sk or 0) / n:.2f}", GOOD),
                            ("Skill / 100 PED", f"{(sk or 0) / cost * 100:.1f}" if cost else "–", GOOD),
                            ("PED je Skillpunkt", f"{cost / sk:.3f}" if sk else "–", FG)):
                f = tk.Frame(kr, bg=CARD)
                f.pack(side="left", padx=(0, 26))
                cap(f, t).pack(anchor="w")
                tk.Label(f, text=v, bg=CARD, fg=c, font=("Segoe UI Black", 14)).pack(anchor="w")
            dc = card(rc)
            dc.pack(fill="both", expand=True)
            nk, drops = mob_drops(mob)
            cap(dc, f"Drop-Tabelle aus {nk} Kills").pack(anchor="w", padx=14, pady=(10, 4))
            dcols = ("Item", "Drop-Chance", "Ø Menge", "Ø TT je Drop", "Anteil am Loot")
            dt = ttk.Treeview(dc, columns=dcols, show="headings", height=14)
            for c_, w_ in zip(dcols, (230, 90, 80, 90, 95)):
                dt.heading(c_, text=c_)
                dt.column(c_, width=w_, anchor="w" if c_ == "Item" else "e")
            tot_tt = sum(r[3] or 0 for r in drops) or 1
            for it_, kc, qs, tts in drops:
                dt.insert("", "end", values=(it_, f"{kc / max(1, nk) * 100:.1f} %", f"{(qs or 0) / kc:.1f}",
                                             f"{(tts or 0) / kc:.4f}", f"{(tts or 0) / tot_tt * 100:.1f} %"))
            dt.pack(fill="both", expand=True, padx=14, pady=(0, 6))
            clbl(dc, "Drop-Chance = Anteil der Kills, in denen das Item dabei war. Erst ab ~50 Kills belastbar.",
                 fg=DIM, font=("Segoe UI", 8)).pack(anchor="w", padx=14, pady=(0, 10))
            skc = card(rc)
            skc.pack(fill="x", pady=(10, 0))
            sks = mob_skills(mob)
            cap(skc, "Skills an diesem Mob (je 100 PED Einsatz)").pack(anchor="w", padx=14, pady=(10, 4))
            for sk_, v_ in sks[:10]:
                rf = tk.Frame(skc, bg=CARD)
                rf.pack(fill="x", padx=14)
                clbl(rf, sk_, font=("Segoe UI", 9)).pack(side="left")
                clbl(rf, f"+{v_:.2f}" + (f"   ({v_ / cost * 100:.2f} / 100 PED)" if cost else ""), fg=GOOD,
                     font=("Segoe UI", 9)).pack(side="right")
            if not sks:
                clbl(skc, "Noch keine Skill-Daten für diesen Mob (werden ab jetzt je Kill gespeichert).", fg=DIM,
                     font=("Segoe UI", 8)).pack(anchor="w", padx=14)
            clbl(skc, "").pack()

        def rename_():
            sel = tv.selection()
            if not sel:
                return
            nm = simpledialog.askstring("Mob umbenennen / zusammenführen",
                                        f"Neuer Name für „{sel[0]}“ (vorhandener Name = zusammenführen):",
                                        initialvalue=sel[0])
            if nm and nm.strip() and nm.strip() != sel[0]:
                mob_rename(sel[0], nm.strip())
                build_mobs(parent)

        def delete_():
            sel = tv.selection()
            if sel and messagebox.askyesno("Löschen?", f"Alle Kills von „{sel[0]}“ aus der Mob-Datenbank löschen?"):
                mob_delete(sel[0])
                build_mobs(parent)
        flat_btn(bb, "✎ Umbenennen / Zusammenführen", rename_, pady=2).pack(side="left")
        flat_btn(bb, "🗑", delete_, fg=BAD, pady=2).pack(side="left", padx=6)
        tv.bind("<<TreeviewSelect>>", lambda e: show_(tv.selection()[0]) if tv.selection() else None)
        if st_:
            show_(st_[0][0])
        else:
            clbl(rc, "Noch keine Kills mit Mob gespeichert. Beim Jagen liest der Tracker die Namensschilder "
                     "(z. B. „L0 Sabakuma Hatchling“) vom Bildschirm und ordnet jeden Kill samt Loot und Skills "
                     "dem Mob zu. Falsch erkannt? Oben im LIVE-Bereich den Mob von Hand wählen.",
                 fg=DIM, wraplength=600, justify="left").pack(anchor="w", padx=10, pady=10)

    def build_skills(parent):
        """SKILLS-Reiter: Zuwachs (laufend + gesamt), Tempo, Skill pro 100 PED Umsatz und was es im Spiel bringt."""
        for w in parent.winfo_children():
            w.destroy()
        agg = skills_aggregate()
        s_ = state["session"]
        live = s_ if (s_ and s_.ended is None) else None
        if live:   # laufende Session dazurechnen
            for kind_, src_ in (("skills", live.skills), ("attributes", live.attributes)):
                for k_, v_ in src_.items():
                    a_ = agg.setdefault(k_, {"gain": 0.0, "sessions": 0, "last": "", "attr": kind_ == "attributes"})
                    a_["gain"] += v_
                    a_["live"] = a_.get("live", 0.0) + v_
        rows = [r for r in sessions_all() if not r.get("is_segment")]
        hours = sum((r.get("duration_s") or 0) for r in rows) / 3600 + ((live.elapsed / 3600) if live else 0)
        cycled = sum((r.get("cost") or 0) for r in rows) + (live.cost if live else 0)
        items = sorted(agg.items(), key=lambda kv: -kv[1]["gain"])
        tot = sum(v["gain"] for v in agg.values() if not v["attr"])
        parent.columnconfigure(1, weight=1)
        lc = card(parent)
        lc.grid(row=0, column=0, sticky="nsw", padx=(0, 10))
        cap(lc, f"{len(items)} Skills & Attribute").pack(anchor="w", padx=12, pady=(10, 4))
        tv = ttk.Treeview(lc, columns=("s", "l", "g", "h", "n"), show="headings", height=26)
        for c, t, w_, a in (("s", "SKILL", 190, "w"), ("l", "JETZT", 60, "e"), ("g", "GESAMT", 70, "e"),
                            ("h", "PRO STD", 65, "e"), ("n", "SESS.", 45, "e")):
            tv.heading(c, text=t)
            tv.column(c, width=w_, anchor=a)
        for k, v in items:
            tv.insert("", "end", values=(k + (" (Attribut)" if v["attr"] else ""),
                                         f"+{v['live']:.2f}" if v.get("live") else "",
                                         f"+{v['gain']:.2f}", f"{v['gain'] / hours:.2f}" if hours > 0.05 else "–",
                                         v["sessions"]))
        tv.pack(fill="both", expand=True, padx=12, pady=(0, 10))
        rc = tk.Frame(parent, bg=BG)
        rc.grid(row=0, column=1, sticky="nsew")
        hero = card(rc)
        hero.pack(fill="x", pady=(0, 10))
        hi = tk.Frame(hero, bg=CARD)
        hi.pack(fill="x", padx=18, pady=12)
        kr = tk.Frame(hi, bg=CARD)
        kr.pack(anchor="w")
        live_tot = sum(v for v in (live.skills.values() if live else []))
        for t, v, c in (("Diese Session", f"+{live_tot:.2f}" if live else "–", GOOD),
                        ("Gesamt", f"+{tot:.2f}", GOOD),
                        ("Pro Stunde", f"{tot / hours:.1f}" if hours > 0.05 else "–", FG),
                        ("Pro 100 PED Umsatz", f"{tot / cycled * 100:.1f}" if cycled > 0 else "–", FG)):
            f = tk.Frame(kr, bg=CARD)
            f.pack(side="left", padx=(0, 30))
            cap(f, t).pack(anchor="w")
            tk.Label(f, text=v, bg=CARD, fg=c, font=("Segoe UI Black", 16)).pack(anchor="w")
        clbl(hi, "Skill-Punkte (ohne Attribute). Skills haben keinen TT-Wert: du kannst sie nicht am Terminal "
                 "verkaufen – sie wirken über bessere Treffer, mehr Schaden und Effizienz. Was das bei dir bringt, "
                 "zeigt die Tabelle unten.", fg=DIM, font=("Segoe UI", 8), wraplength=700,
             justify="left").pack(anchor="w", pady=(6, 0))
        # --- Wirkung im Spiel: Wochenverlauf
        wc = card(rc)
        wc.pack(fill="x", pady=(0, 10))
        cap(wc, "Was die Skills im Spiel bringen – Verlauf je Woche").pack(anchor="w", padx=14, pady=(10, 4))
        wk = {}
        for r in rows:
            try:
                d_ = datetime.strptime((r.get("started") or "")[:10], "%Y-%m-%d")
            except ValueError:
                continue
            key_ = f"{d_.isocalendar()[0]}-KW{d_.isocalendar()[1]:02d}"
            a_ = wk.setdefault(key_, {"n": 0, "cost": 0.0, "loot": 0.0, "hits": 0, "miss": 0, "crit": 0, "dmg": 0.0,
                                      "drops": 0, "claims": 0, "skill": 0.0, "h": 0.0})
            sm_ = r.get("summary") or {}
            a_["n"] += 1
            a_["cost"] += r.get("cost") or 0
            a_["loot"] += r.get("loot") or 0
            a_["h"] += (r.get("duration_s") or 0) / 3600
            a_["skill"] += sum((sm_.get("skills") or {}).values())
            if r.get("mode") == "Hunting":
                a_["hits"] += r.get("hits") or 0
                a_["miss"] += r.get("misses") or 0
                a_["crit"] += sm_.get("crits") or 0
                a_["dmg"] += sm_.get("damage_dealt") or 0
            if r.get("mode") == "Mining":
                a_["drops"] += r.get("actions") or 0
                a_["claims"] += r.get("claims") or 0
        cols = ("Woche", "Sess.", "Skill +", "Return TT", "Trefferquote", "Crit", "Ø Schaden", "Claim-Quote")
        wt = ttk.Treeview(wc, columns=cols, show="headings", height=8)
        for c_, w_ in zip(cols, (90, 50, 70, 85, 90, 60, 80, 85)):
            wt.heading(c_, text=c_)
            wt.column(c_, width=w_, anchor="w" if c_ == "Woche" else "e")
        for key_ in sorted(wk, reverse=True)[:12]:
            a_ = wk[key_]
            sh_ = a_["hits"] + a_["miss"]
            wt.insert("", "end", values=(
                key_, a_["n"], f"+{a_['skill']:.1f}",
                f"{a_['loot'] / a_['cost'] * 100:.1f} %" if a_["cost"] else "–",
                f"{a_['hits'] / sh_ * 100:.1f} %" if sh_ else "–",
                f"{a_['crit'] / a_['hits'] * 100:.1f} %" if a_["hits"] else "–",
                f"{a_['dmg'] / a_['hits']:.1f}" if a_["hits"] else "–",
                f"{a_['claims'] / a_['drops'] * 100:.0f} %" if a_["drops"] else "–"))
        wt.pack(fill="x", padx=14, pady=(0, 6))
        clbl(wc, "Steigen Trefferquote, Crit und Ø Schaden mit den Wochen, wirken deine Skills. Der TT-Return "
                 "schwankt stark mit Glück – erst über viele Sessions aussagekräftig.", fg=DIM,
             font=("Segoe UI", 8), wraplength=700, justify="left").pack(anchor="w", padx=14, pady=(0, 10))
        bc = card(rc)
        bc.pack(fill="x")
        cap(bc, "Größte Zuwächse").pack(anchor="w", padx=14, pady=(10, 4))
        top = [kv for kv in items if not kv[1]["attr"]][:8]
        mx = max((v["gain"] for _, v in top), default=1) or 1
        for k, v in top:
            rf = tk.Frame(bc, bg=CARD)
            rf.pack(fill="x", padx=14, pady=2)
            clbl(rf, k, font=("Segoe UI Semibold", 9), width=26).pack(side="left")
            bar = tk.Canvas(rf, bg=CARD, highlightthickness=0, height=8, width=260)
            bar.pack(side="left", padx=6)
            bar.create_rectangle(0, 0, 260, 8, fill=LINE, outline="")
            bar.create_rectangle(0, 0, 260 * v["gain"] / mx, 8, fill=BLUE, outline="")
            clbl(rf, f"+{v['gain']:.2f}", fg=GOOD, font=("Segoe UI", 9)).pack(side="right")
        if not items:
            clbl(bc, "Noch keine Skill-Daten – sie werden ab jetzt mit jeder Session gespeichert.",
                 fg=DIM).pack(anchor="w", padx=14, pady=8)
        clbl(bc, "").pack()

    # ---------------------------------------------------------------- Screenshots (Globals/HoF)
    def shoot(label, delay):
        SHOT_DIR.mkdir(exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9 ._-]+", "", label).strip().replace(" ", "_")[:80]
        path = SHOT_DIR / f"{datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}_{safe}.png"

        def work():
            time.sleep(max(0.0, delay))
            ok = take_screenshot(path)
            q.put(("status", f"Screenshot gespeichert: {path.name}" if ok else
                   "Screenshot fehlgeschlagen (nur unter Windows möglich)"))
        threading.Thread(target=work, daemon=True).start()

    def missions_tick():   # nur noch Radar-Zaehler in der Seitenleiste
        rn = parser.trade_new
        nav_labels["radar"].config(text=f"⇄  TRADE-RADAR  ({rn})" if rn else "⇄  TRADE-RADAR")

    # ---------------------------------------------------------------- Trade-Radar
    radar_ui = {}

    def radar_fill():
        tv = radar_ui.get("tv")
        if not tv:
            return
        try:
            tv.delete(*tv.get_children())
        except tk.TclError:
            return
        for i, (ts, ch, who, text, hits, kind) in enumerate(parser.trade_hits):
            tv.insert("", "end", iid=str(i), values=(ts[5:16], kind, ch, who, hits, text))

    def build_radar(parent):
        for w in parent.winfo_children():
            w.destroy()
        top = card(parent)
        top.pack(fill="x", pady=(0, 10))
        cap(top, "Suchbegriffe (Komma-getrennt) – Treffer in Handelskanälen werden gemeldet").pack(
            anchor="w", padx=14, pady=(10, 4))
        fr = tk.Frame(top, bg=CARD)
        fr.pack(fill="x", padx=14, pady=(0, 6))
        w_e = entry(fr, 70, ", ".join(cfg.get("trade_watch", [])))
        w_e.config(bg=CARD2)
        w_e.pack(side="left")

        def save():
            cfg["trade_watch"] = [w.strip() for w in (w_e.get() or "").split(",") if w.strip()]
            save_config(cfg)
            set_status(f"Trade-Radar: {len(cfg['trade_watch'])} Suchbegriffe aktiv")
        flat_btn(fr, "Speichern", save, fg=BLUE, bold=True, pady=3).pack(side="left", padx=8)
        bell_var = tk.BooleanVar(value=bool(cfg.get("trade_bell", True)))
        tk.Checkbutton(fr, text="Ton", variable=bell_var, bg=CARD, fg=DIM, activebackground=CARD,
                       selectcolor=CARD2, command=lambda: (cfg.__setitem__("trade_bell", bell_var.get()),
                                                           save_config(cfg))).pack(side="left")
        clbl(top, "Tipp: z. B. „Vibrant Sweat, Shrapnel, Frontier, wtb ammo“. Im Spiel musst du den Kanälen "
                  "(#calytrade, #arktrade, #cyrenetrade, #nitrade, #rocktrading, #toulan_trade …) beigetreten sein, "
                  "sonst landen sie nicht im Chat-Log.", fg=DIM, font=("Segoe UI", 8), wraplength=900,
             justify="left").pack(anchor="w", padx=14, pady=(0, 10))
        lc = card(parent)
        lc.pack(fill="both", expand=True)
        cols = ("Zeit", "Art", "Kanal", "Spieler", "Treffer", "Nachricht")
        tv = ttk.Treeview(lc, columns=cols, show="headings", height=18)
        for c, w_ in zip(cols, (90, 45, 110, 140, 120, 520)):
            tv.heading(c, text=c)
            tv.column(c, width=w_, anchor="w")
        tv.pack(fill="both", expand=True, padx=12, pady=(12, 6))
        radar_ui["tv"] = tv
        bf = tk.Frame(lc, bg=CARD)
        bf.pack(fill="x", padx=12, pady=(0, 12))

        def copy_name():
            sel = tv.selection()
            if not sel:
                return
            who = tv.item(sel[0])["values"][3]
            root.clipboard_clear()
            root.clipboard_append(f"/w {who} ")
            set_status(f"„/w {who}“ in die Zwischenablage kopiert – im Spiel einfügen")
        flat_btn(bf, "Flüstern kopieren (/w Name)", copy_name, pady=3).pack(side="left")
        flat_btn(bf, "Liste leeren", lambda: (parser.trade_hits.clear(), radar_fill()), pady=3).pack(
            side="left", padx=8)
        tv.bind("<Double-1>", lambda e: copy_name())
        radar_fill()

    # ================================================================ MINING: Position, Karte, Routen
    ocr = OcrWorker()
    mstate = {"pos": None, "last_drop": None, "open_claim": None, "route": [], "route_i": 0,
              "scope": "session", "tab": "overview", "map": None, "live_busy": False, "live_t": 0.0,
              "track": [], "fails": 0, "find_t": 0.0, "finding": False, "drawing": None, "route_info": "",
              "target": ""}
    mine_db().close()
    if not cfg.get("fix_hud_1"):
        # Entropia-HUD (1920x1080): Radar und Finder-Anzeige liegen fest - Bereiche passend zur Koordinatenzeile setzen
        pr_ = cfg.get("ocr_pos_region")
        if pr_ and abs(pr_[0] - 1664) < 40 and abs(pr_[1] - 269) < 40:
            cfg.setdefault("radar_region", None)
            if not cfg.get("radar_region"):
                cfg["radar_region"] = [1692, 52, 213, 214]
            if not cfg.get("ocr_finder_region"):
                cfg["ocr_finder_region"] = [200, 600, 215, 100]
        cfg["radar_m_across"] = 420.0
        mi_ = (cfg.get("map_images") or {}).get(cfg.get("planet", "Calypso"))
        if mi_ and not map_transform(mi_.get("cal")):
            mi_["cal"] = []                    # ungueltige Kalibrierung verwerfen
        try:   # falsch gelesene Positionen (Tempo an LON geklebt, z. B. 775004) entfernen
            con_ = mine_db()
            con_.execute("DELETE FROM mining_track WHERE x > 200000")
            for t_ in ("mining_drops", "mining_claims"):
                con_.execute(f"UPDATE {t_} SET x=NULL, y=NULL, z=NULL WHERE x > 200000")
            con_.commit()
            con_.close()
            con_ = fish_db()
            con_.execute("UPDATE fish_catches SET x=NULL, y=NULL WHERE x > 200000")
            con_.commit()
            con_.close()
        except Exception:
            pass
        cfg["fix_hud_1"] = True
        save_config(cfg)
    kf_ = APP_DIR / "konto_inventar.txt"
    if kf_.exists() and not cfg.get("account_import_1"):
        try:
            s_ = None
            if RUNNING_PATH.exists():
                try:
                    s_ = Session.from_dict({k_: v_ for k_, v_ in json.loads(RUNNING_PATH.read_text(encoding="utf-8")).items()
                                            if k_ != "_saved_at"})
                except Exception:
                    s_ = None
            sl_ = {i_: (s_.loot_qty[i_], v_) for i_, v_ in s_.loot_value.items()} if s_ else {}
            account_import(parse_account_inventory(kf_.read_text(encoding="utf-8")), sl_)
        except (OSError, sqlite3.Error):
            pass
        cfg["account_import_1"] = True
        save_config(cfg)
    if not cfg.get("fix_auto_lo_1"):
        # falsch erkanntes Auto-Loadout (Name ohne ", Adjusted") entfernen
        if (loadouts.get("Frontier Hunting Rifle") or {}).get("auto"):
            loadouts.pop("Frontier Hunting Rifle", None)
            save_loadouts(loadouts)
        cfg["fix_auto_lo_1"] = True
        save_config(cfg)
    if not cfg.get("fix_lo_mining_1"):
        try:
            con_ = db_init()
            for sid_, sm_txt, lo_, h_, m_ in con_.execute(
                    "SELECT id, summary, loadout, hits, misses FROM sessions WHERE mode='Mining'").fetchall():
                if (h_ or 0) + (m_ or 0) > 0 or (loadouts.get(lo_) or {}).get("mode") != "Mining":
                    continue
                sm_ = json.loads(sm_txt or "{}")
                by_ = sm_.get("by_loadout") or {}
                moved_ = [k_ for k_ in by_ if k_ != lo_ and (loadouts.get(k_) or {}).get("mode") != "Mining"]
                if not moved_:
                    continue
                tgt_ = by_.setdefault(lo_, {"actions": 0, "cost": 0.0, "loot": 0.0})
                for k_ in moved_:   # kein Kampf in dieser Session -> das waren Mining-Drops
                    v_ = by_.pop(k_)
                    for f_ in ("actions", "cost", "loot", "probe"):
                        if f_ in v_:
                            tgt_[f_] = tgt_.get(f_, 0) + v_[f_]
                sm_["loadout_spans"] = [[0.0, lo_]]
                sm_["by_loadout"] = by_
                con_.execute("UPDATE sessions SET summary=? WHERE id=?", (json.dumps(sm_, ensure_ascii=False), sid_))
            con_.commit()
            con_.close()
        except (sqlite3.Error, json.JSONDecodeError):
            pass
        cfg["fix_lo_mining_1"] = True
        save_config(cfg)
    if not cfg.get("fix_mob_names_2"):
        cfg["mob_seen"] = {n_: c_ for n_, c_ in (cfg.get("mob_seen") or {}).items() if mob_name_plausible(n_)}
        try:
            con_ = mob_db()
            good_ = [r_[0] for r_ in con_.execute("SELECT DISTINCT mob FROM mob_kills") if mob_name_plausible(r_[0])]
            good_ = sorted(set(good_) | set(cfg["mob_seen"]), key=len, reverse=True)
            for (m_,) in con_.execute("SELECT DISTINCT mob FROM mob_kills").fetchall():
                if m_ == "Unbekannt" or mob_name_plausible(m_):
                    continue
                to_ = next((g_ for g_ in good_ if m_.lower().startswith(g_.lower())), "Unbekannt")
                con_.execute("UPDATE mob_kills SET mob=? WHERE mob=?", (to_, m_))
            con_.commit()
            con_.close()
        except sqlite3.Error:
            pass
        cfg["fix_mob_names_2"] = True
        save_config(cfg)
    if not cfg.get("fix_mob_seen_1"):
        ms_ = cfg.get("mob_seen") or {}
        cfg["mob_seen"] = {n_: c_ for n_, c_ in ms_.items() if mob_name_plausible(n_) and c_ >= 3}
        cfg["fix_mob_seen_1"] = True
        save_config(cfg)
    if not cfg.get("fix_mu_scan_1"):
        # Fehltreffer der ersten automatischen MU-Erkennung entfernen
        for k_ in ("Shrapnel", "Animal Muscle Oil"):
            (cfg.get("auction_mu") or {}).pop(k_, None)
        cfg["fix_mu_scan_1"] = True
        save_config(cfg)
    if not cfg.get("fix_tt_first"):
        # Anzeige: zuerst alles auf TT-Basis, MU-Aufschlag getrennt daneben
        h_ = cfg.setdefault("hud", {})
        h_["stats"] = ["return", "profit", "loot", "mu_part", "mu_profit", "cost_now", "kills", "loot_kill"]
        h_.pop("stats_mode", None)
        cfg["fix_tt_first"] = True
        save_config(cfg)
    if not cfg.get("fix_swunt_off"):
        cfg["swunt_alarm"] = False            # Swunt-Erinnerungen auf Wunsch aus
        cfg["fix_swunt_off"] = True
        save_config(cfg)
    if not cfg.get("fix_finder_54"):
        cfg["finder_radius_m"] = 54          # Finder-Radius laut Spieler: 54 m
        cfg["fix_finder_54"] = True
        save_config(cfg)
    if not cfg.get("fix_radar_2"):
        try:
            con_ = radar_db()
            rows_ = con_.execute("SELECT id,x,y FROM radar_snaps").fetchall()
            if len(rows_) >= 3:
                mx_ = sorted(r[1] for r in rows_)[len(rows_) // 2]
                my_ = sorted(r[2] for r in rows_)[len(rows_) // 2]
                for id_, x_, y_ in rows_:
                    if math.hypot(x_ - mx_, y_ - my_) > 400:
                        con_.execute("DELETE FROM radar_snaps WHERE id=?", (id_,))
                trs_ = con_.execute("SELECT id,x,y FROM mining_track").fetchall()
                if len(trs_) >= 3:
                    tx_ = sorted(r[1] for r in trs_)[len(trs_) // 2]
                    ty_ = sorted(r[2] for r in trs_)[len(trs_) // 2]
                    for id_, x_, y_ in trs_:
                        if math.hypot(x_ - tx_, y_ - ty_) > 3000:
                            con_.execute("DELETE FROM mining_track WHERE id=?", (id_,))
                con_.commit()
            con_.close()
        except Exception:
            pass
        cfg["fix_radar_2"] = True
        save_config(cfg)
    try:   # letzte bekannte Position (fuer die Plausibilitaetspruefung nach einem Neustart)
        con_ = mine_db()
        r_ = con_.execute("SELECT x,y,ts FROM mining_track ORDER BY id DESC LIMIT 1").fetchone()
        con_.close()
        if r_ and _secs_between(r_[2], datetime.now().strftime("%Y-%m-%d %H:%M:%S")) < 1800:
            mstate["anchor"] = (r_[0], r_[1])
    except Exception:
        pass
    if not cfg.get("fix_probe_1"):
        # Sonden werden jetzt je Suchart von der Session berechnet -> aus Finder-Extra entfernen
        ch_ = False
        pc_ = float(cfg.get("probe_cost", 0.05))
        for lo_ in loadouts.values():
            if lo_.get("mode") != "Mining":
                continue
            for it_ in list(lo_.get("items", [])):
                if it_.get("slot") == "Finder" and abs(float(it_.get("extra_ped", 0) or 0) - pc_) < 1e-9:
                    it_["extra_ped"] = 0.0
                    ch_ = True
                if "survey probe" in (it_.get("name") or "").lower():
                    lo_["items"].remove(it_)
                    ch_ = True
        if ch_:
            save_loadouts(loadouts)
        cfg["fix_probe_1"] = True
        save_config(cfg)
    if not cfg.get("fix_track_inst_1"):
        # einmalig: Spur-Punkte aus Instanzen/Hoehlen (eigene Koordinaten) und OCR-Ausreisser von der Planetenkarte nehmen
        try:
            con_ = mine_db()
            rows_ = con_.execute("SELECT id,x,y FROM mining_track ORDER BY id").fetchall()
            bad_ = [r_[0] for r_ in rows_ if planet_of(r_[1], r_[2], cfg.get("planet", "Calypso")) is None]
            for i_ in range(1, len(rows_) - 1):    # Einzel-Ausreisser: weit weg von beiden Nachbarn
                a_, b_, c_ = rows_[i_ - 1], rows_[i_], rows_[i_ + 1]
                if math.hypot(b_[1] - a_[1], b_[2] - a_[2]) > 1500 and math.hypot(b_[1] - c_[1], b_[2] - c_[2]) > 1500 \
                        and math.hypot(a_[1] - c_[1], a_[2] - c_[2]) < 300:
                    bad_.append(b_[0])
            for i_ in set(bad_):
                con_.execute("DELETE FROM mining_track WHERE id=?", (i_,))
            for t_ in ("mining_drops", "mining_claims"):
                for id_, x_, y_ in con_.execute(f"SELECT id,x,y FROM {t_} WHERE x IS NOT NULL").fetchall():
                    if planet_of(x_, y_, cfg.get("planet", "Calypso")) is None:
                        con_.execute(f"UPDATE {t_} SET planet=? WHERE id=?", (INSTANCE_ZONE, id_))
            con_.commit()
            con_.close()
            mstate["track"].clear()          # wird beim Kartenzeichnen neu aus der Datenbank geladen
        except Exception as e_:
            _mlog("fix_track_inst_1", e_)
        cfg["fix_track_inst_1"] = True
        save_config(cfg)
    if not cfg.get("fix_bait_1"):
        # einmalig: 0.005 PED/Stk war versehentlich bei Vibrant Sweat statt bei Baitfish gelandet
        pm = inv_price_map()
        sw, bf = pm.get("Vibrant Sweat"), pm.get("Baitfish")
        if sw and len(sw) > 3 and sw[3] is not None and abs(sw[3] - 0.005) < 1e-9 and bf and not bf[1]:
            inv_set_plus("Vibrant Sweat", None)
            inv_set_mu_user("Baitfish", None)
            inv_set_unit_price("Baitfish", 0.005)
        cfg["fix_bait_1"] = True
        save_config(cfg)

    def session_key():
        s = state["session"]
        if s and s.ended is None:
            return getattr(s, "orig_started", None) or datetime.fromtimestamp(s.started).strftime("%Y-%m-%d %H:%M:%S")
        return "ohne Session"

    def pos_now():
        p = mstate["pos"]
        if not p:
            return None
        d = dict(p)
        d["age"] = round(time.time() - p["t"], 1)
        return d

    def set_pos(planet, x, y, z, src):
        old = mstate["pos"]
        pl_ = planet_of(float(x), float(y), planet or cfg.get("planet", "Calypso"))
        if pl_ is None:
            # Instanz / Hoehle mit eigenen Koordinaten: nicht auf die Planetenkarte, Spur oder Route
            if not (old and old.get("planet") == INSTANCE_ZONE):
                mstate["track"].append(None)
                set_status("Instanz/Höhle erkannt – Position wird nicht auf die Planetenkarte übertragen")
            mstate["pos"] = {"planet": INSTANCE_ZONE, "x": float(x), "y": float(y),
                             "z": float(z) if z is not None else None, "src": src, "t": time.time()}
            mining_pos_label()
            return
        planet = pl_
        if pl_ != cfg.get("planet") and pl_ in RIPCRAZE_MAPS and "OCR" in src:
            cfg["planet"] = pl_
            save_config(cfg)
        if "OCR" in src:
            tr = mstate["track"]
            last = tr[-1] if tr else None
            if last is None or math.hypot(x - last[0], y - last[1]) >= 4:
                if last is not None and math.hypot(x - last[0], y - last[1]) > 1500:
                    tr.append(None)          # Teleport: Linie unterbrechen
                tr.append((float(x), float(y)))
                if len(tr) > 20000:
                    del tr[:5000]
                track_add(session_key(), x, y, z)
            maybe_radar_snap(float(x), float(y))
        mstate["pos"] = {"planet": planet or cfg.get("planet", "Calypso"), "x": float(x), "y": float(y),
                         "z": float(z) if z is not None else None, "src": src, "t": time.time()}
        route_check_reached()
        mining_pos_label()
        map_redraw()

    def ocr_read_pos(reason, drop_id=None):
        reg = cfg.get("ocr_pos_region")
        if not reg:
            return

        def work():
            c, txt = ocr.read_pos(reg)
            q.put(("pos_ocr", (c, txt, reason, drop_id)))
        threading.Thread(target=work, daemon=True).start()

    def ocr_read_panel(cid):
        reg = cfg.get("ocr_finder_region")
        if not reg:
            return

        def work():
            time.sleep(0.4)
            txt = ocr.read(reg)
            q.put(("panel_ocr", (cid, parse_finder_panel(txt), txt)))
        threading.Thread(target=work, daemon=True).start()

    def mining_events():
        """Ereignisse des Parsers in die Mining-Datenbank schreiben."""
        changed = False
        while parser.pos_q:
            ts, planet, x, y, z, src = parser.pos_q.popleft()
            set_pos(planet, x, y, z, src)
        while parser.mining_q:
            ev = parser.mining_q.popleft()
            changed = True
            kind, ts = ev[0], ev[1]
            if kind == "drop":
                pos = pos_now()
                use = pos if pos and pos["age"] < float(cfg.get("pos_max_age", 120)) else None
                did = mine_add_drop(ts, session_key(), use, ev[2])
                mstate["last_drop"] = {"id": did, "ts": ts, "pos": use}
                ocr_read_pos("drop", did)
            elif kind == "claim":
                ld = mstate["last_drop"]
                did, pos = None, None
                if ld and _secs_between(ld["ts"], ts) < 60:
                    did, pos = ld["id"], ld["pos"]
                if not pos:
                    p = pos_now()
                    pos = p if p and p["age"] < float(cfg.get("pos_max_age", 120)) else None
                cid = mine_add_claim(ts, session_key(), did, pos, ev[2], ev[3])
                mstate["open_claim"] = cid
                tgt = mstate.get("target")
                if tgt and ev[2] == tgt and pos and mstate["route"] and cfg.get("route_densify", True):
                    visited = [(d_["x"], d_["y"]) for d_ in mine_load(session_key(), with_pos_only=True)[0]]
                    n_ = densify_around(mstate["route"], mstate["route_i"], (pos["x"], pos["y"]),
                                        float(cfg.get("finder_radius_m", 54)), visited)
                    if n_:
                        root.bell()
                        set_status(f"{tgt} gefunden! {n_} Zusatzpunkte rund um den Fund eingeplant")
                        route_fill()
                        copy_wp()
                ocr_read_panel(cid)
            elif kind == "extract" and mstate["open_claim"]:
                mine_add_extract(mstate["open_claim"], ev[2], ev[3])
            elif kind == "depleted" and mstate["open_claim"]:
                mine_update_claim(mstate["open_claim"], done=1)
                popup_claim(mstate["open_claim"])
                mstate["open_claim"] = None
        if changed:
            if state.get("page") == "mining":
                mining_refresh()
            map_redraw()

    def mining_queue_event(kind, payload):
        """Ergebnisse aus OCR-Threads (laufen ueber die Haupt-Queue)."""
        if kind == "pos_ocr":
            c, txt, reason, did = payload
            if c:
                p0 = mstate["pos"]
                last = (p0["x"], p0["y"]) if p0 and "OCR" in p0.get("src", "") else None
                dt = time.time() - p0["t"] if p0 else 99
                if last is None:
                    lt_ = next((t_ for t_ in reversed(mstate["track"]) if t_), None) or mstate.get("anchor")
                    if lt_:
                        last, dt = lt_, 60.0          # nach Neustart: letzte Spur-Position als Anker
                fixed = plausible_pos(c, last, dt)
                if fixed is None:
                    # Ausreisser - oder Teleport: 2x hintereinander dieselbe neue Stelle = akzeptieren
                    cand = mstate.get("jump_cand")
                    if cand and math.hypot(c[0] - cand[0], c[1] - cand[1]) < 60:
                        mstate["jump_cand"] = None
                    else:
                        mstate["jump_cand"] = (c[0], c[1])
                        c = None
                else:
                    mstate["jump_cand"] = None
                    c = (fixed[0], fixed[1], c[2])
            if c:
                set_pos(cfg.get("planet", "Calypso"), c[0], c[1], c[2], "Bildschirm (OCR)")
                if did:
                    con = mine_db()
                    con.execute("UPDATE mining_drops SET x=?,y=?,z=?,pos_src=?,pos_age=0 WHERE id=?",
                                (c[0], c[1], c[2], "OCR", did))
                    con.execute("UPDATE mining_claims SET x=?,y=?,z=?,pos_src=? WHERE drop_id=?",
                                (c[0], c[1], c[2], "OCR", did))
                    con.commit()
                    con.close()
                    ld = mstate["last_drop"]
                    if ld and ld["id"] == did:
                        ld["pos"] = pos_now()
                if reason == "hotkey":
                    set_status(f"Position: {c[0]}, {c[1]}" + (f", {c[2]}" if c[2] is not None else ""))
            elif reason in ("hotkey", "test"):
                set_status(f"Position nicht lesbar – OCR las: „{(txt or ocr.error or '–')[:80]}“")
            mstate["fails"] = 0 if c else mstate["fails"] + 1
            if reason == "test":
                messagebox.showinfo("OCR-Test", f"Gelesener Text:\n{txt or '(nichts)'}\n\n"
                                    f"Erkannte Koordinaten: {c if c else '–'}\n{ocr.error if not txt else ''}")
            mstate["live_busy"] = False
        elif kind == "region_found":
            res, reason = payload
            mstate["finding"] = False
            if res:
                region, c = res
                cfg["ocr_pos_region"] = region
                save_config(cfg)
                mstate["fails"] = 0
                set_pos(cfg.get("planet", "Calypso"), c[0], c[1], c[2], "Bildschirm (OCR)")
                set_status(f"Spiel verbunden: Koordinaten-Anzeige gefunden ({c[0]}, {c[1]}) – Laufspur wird aufgezeichnet")
                if state.get("page") == "mining":
                    build_mining(pages["mining"])
            elif reason == "manual":
                messagebox.showinfo("Automatisch suchen",
                                    "Keine Koordinaten auf dem Bildschirm gefunden.\n\nBitte im Spiel die Anzeige "
                                    "mit deinen Koordinaten einblenden (Radar/Karte) und nochmal suchen – oder den "
                                    f"Bereich von Hand wählen.\n\n{ocr.error or ''}")
        elif kind == "panel_ocr":
            cid, parsed, txt = payload
            if parsed:
                mine_update_claim(cid, **parsed)
                set_status(f"Claim: {parsed.get('size', '')} {('Tiefe ' + str(parsed['depth'])) if 'depth' in parsed else ''}")
                if state.get("page") == "mining":
                    mining_refresh()

    # ---------------------------------------------------------------- Bildschirmbereich waehlen
    def virtual_screen():
        try:
            import ctypes
            u = ctypes.windll.user32
            return u.GetSystemMetrics(76), u.GetSystemMetrics(77), u.GetSystemMetrics(78), u.GetSystemMetrics(79)
        except Exception:
            return 0, 0, root.winfo_screenwidth(), root.winfo_screenheight()

    def pick_region(key, title, on_done=None):
        """Halbtransparente Ebene ueber allen Monitoren: Rechteck direkt ueber dem Spiel aufziehen."""
        vx, vy, vw, vh = virtual_screen()
        ov = tk.Toplevel(root)
        ov.overrideredirect(True)
        ov.geometry(f"{vw}x{vh}+{vx}+{vy}")
        ov.attributes("-topmost", True)
        try:
            ov.attributes("-alpha", 0.35)
        except tk.TclError:
            pass
        ov.configure(bg="black", cursor="crosshair")
        cv = tk.Canvas(ov, bg="black", highlightthickness=0, cursor="crosshair")
        cv.pack(fill="both", expand=True)
        hint = {"Koordinaten-Bereich": "deine KOORDINATEN (z. B. unter dem Radar)",
                "Finder-/Claim-Anzeige": "die FINDER-/CLAIM-Anzeige (Größe, Tiefe)",
                "Spieluhr": "die SPIELUHR", "Spielkarte": "die offene KARTE im Spiel (Taste M)",
                "Radar": "das RADAR (eng um den runden Kreis)"}.get(title, title)
        px, py = root.winfo_pointerx() - vx, root.winfo_pointery() - vy
        for cx_, cy_ in ((vw // 2, 60), (px, max(40, py - 80))):
            cv.create_text(cx_, cy_, fill="white", font=("Segoe UI Black", 16),
                           text=f"Rechteck um {hint} ziehen  ·  Esc = abbrechen")
        sel = {"x0": 0, "y0": 0, "r": None}

        def down(e):
            sel["x0"], sel["y0"] = e.x, e.y
            if sel["r"]:
                cv.delete(sel["r"])
            sel["r"] = cv.create_rectangle(e.x, e.y, e.x, e.y, outline="#3fb6ff", width=3)

        def drag(e):
            if sel["r"]:
                cv.coords(sel["r"], sel["x0"], sel["y0"], e.x, e.y)

        def up(e):
            x0, y0 = min(sel["x0"], e.x), min(sel["y0"], e.y)
            w_, h_ = abs(e.x - sel["x0"]), abs(e.y - sel["y0"])
            ov.destroy()
            if w_ < 6 or h_ < 6:
                set_status("Bereich zu klein – nochmal ziehen")
                return
            if on_done:
                on_done([int(x0 + vx), int(y0 + vy), int(w_), int(h_)])
                return
            cfg[key] = [int(x0 + vx), int(y0 + vy), int(w_), int(h_)]
            save_config(cfg)
            set_status(f"{title} gespeichert – teste Texterkennung …")

            def work():
                if key == "ocr_pos_region":
                    c_, txt = ocr.read_pos(cfg[key])
                    txt = f"{c_[0]}, {c_[1]}" if c_ else txt
                else:
                    txt = ocr.read(cfg[key])
                q.put(("region_test", (key, title, txt, ocr.error)))
            threading.Thread(target=work, daemon=True).start()
        cv.bind("<ButtonPress-1>", down)
        cv.bind("<B1-Motion>", drag)
        cv.bind("<ButtonRelease-1>", up)
        ov.bind("<Escape>", lambda e: ov.destroy())
        ov.focus_force()

    def region_test(key, title, txt, err):
        if key == "ocr_pos_region":
            c = parse_coords(txt)
            if c:
                set_pos(cfg.get("planet", "Calypso"), c[0], c[1], c[2], "Bildschirm (OCR)")
                messagebox.showinfo(title, f"Erkannt: {c[0]}, {c[1]}" + (f", {c[2]}" if c[2] is not None else "")
                                    + "\n\nDie Position wird jetzt automatisch gelesen.")
            else:
                messagebox.showinfo(title, f"Gelesener Text: „{txt or '(nichts)'}“\n\nKeine Koordinaten erkannt. "
                                    "Rechteck etwas größer um die Zahlen ziehen.\n" + (err or ""))
        elif key == "radar_region":
            set_status("Radar-Bereich gespeichert – beim Laufen wird die Karte jetzt automatisch aufgebaut")
            radar["last"] = None
        elif key == "ocr_clock_region":
            m = re.search(r"(\d{1,2})\s*[:.]\s*(\d{2})", txt or "")
            messagebox.showinfo(title, (f"Spielzeit erkannt: {m.group(1)}:{m.group(2)}" if m else
                                        f"Keine Uhrzeit erkannt. Gelesen: „{txt or '(nichts)'}“\n{err or ''}"))
            if m:
                clock_event(int(m.group(1)) * 60 + int(m.group(2)))
        else:
            p_ = parse_finder_panel(txt)
            messagebox.showinfo(title, f"Gelesen: „{(txt or '(nichts)')[:200]}“\n\nErkannt: "
                                + (", ".join(f"{k}: {v}" for k, v in p_.items()) or "noch nichts – sichtbar, "
                                   "sobald ein Claim angezeigt wird") + (f"\n{err}" if err and not txt else ""))
        if state.get("page") == "mining":
            build_mining(pages["mining"])
        elif state.get("page") == "fishing":
            build_fishing(pages["fishing"])

    def region_window(key, title, geo):
        if not geo or not (APP_DIR / "kalibrierung.png").exists():
            messagebox.showinfo("Bereich wählen", f"Bildschirmfoto nicht möglich.\n{ocr.error}")
            return
        left, top, _w, _h = geo
        win = tk.Toplevel(root)
        win.title(title)
        win.configure(bg=BG)
        win.attributes("-topmost", True)
        win.geometry("1400x820+20+20")
        tk.Label(win, text=f"{title}: mit der Maus ein Rechteck um den Text ziehen, dann „Übernehmen“. "
                           "(Scrollen mit Mausrad / Shift+Mausrad)", bg=BG, fg=FG,
                 font=("Segoe UI Semibold", 10)).pack(fill="x", padx=8, pady=6)
        fr = tk.Frame(win, bg=BG)
        fr.pack(fill="both", expand=True)
        img = tk.PhotoImage(file=str(APP_DIR / "kalibrierung.png"))
        cv = tk.Canvas(fr, bg="black", highlightthickness=0,
                       scrollregion=(0, 0, img.width(), img.height()))
        hs = tk.Scrollbar(fr, orient="horizontal", command=cv.xview)
        vs = tk.Scrollbar(fr, orient="vertical", command=cv.yview)
        cv.configure(xscrollcommand=hs.set, yscrollcommand=vs.set)
        vs.pack(side="right", fill="y")
        hs.pack(side="bottom", fill="x")
        cv.pack(side="left", fill="both", expand=True)
        cv.create_image(0, 0, image=img, anchor="nw")
        cv.img = img
        sel = {"r": None, "x0": 0, "y0": 0, "box": None}
        old = cfg.get(key)
        if old:
            x, y, w_, h_ = old
            sel["box"] = (x - left, y - top, x - left + w_, y - top + h_)
            sel["r"] = cv.create_rectangle(*sel["box"], outline="#3fb6ff", width=2)
            cv.xview_moveto(max(0, (x - left - 300) / max(1, img.width())))
            cv.yview_moveto(max(0, (y - top - 200) / max(1, img.height())))

        def down(e):
            sel["x0"], sel["y0"] = cv.canvasx(e.x), cv.canvasy(e.y)
            if sel["r"]:
                cv.delete(sel["r"])
            sel["r"] = cv.create_rectangle(sel["x0"], sel["y0"], sel["x0"], sel["y0"], outline="#3fb6ff", width=2)

        def drag(e):
            if sel["r"]:
                cv.coords(sel["r"], sel["x0"], sel["y0"], cv.canvasx(e.x), cv.canvasy(e.y))

        def up(e):
            x1, y1 = cv.canvasx(e.x), cv.canvasy(e.y)
            sel["box"] = (min(sel["x0"], x1), min(sel["y0"], y1), max(sel["x0"], x1), max(sel["y0"], y1))

        cv.bind("<ButtonPress-1>", down)
        cv.bind("<B1-Motion>", drag)
        cv.bind("<ButtonRelease-1>", up)
        cv.bind("<MouseWheel>", lambda e: cv.yview_scroll(-1 if e.delta > 0 else 1, "units"))
        cv.bind("<Shift-MouseWheel>", lambda e: cv.xview_scroll(-1 if e.delta > 0 else 1, "units"))

        def take():
            b = sel["box"]
            if not b or b[2] - b[0] < 6 or b[3] - b[1] < 6:
                messagebox.showinfo("Bereich", "Bitte zuerst ein Rechteck ziehen.", parent=win)
                return
            cfg[key] = [int(b[0] + left), int(b[1] + top), int(b[2] - b[0]), int(b[3] - b[1])]
            save_config(cfg)
            win.destroy()
            if key == "ocr_pos_region":
                ocr_read_pos("test")
            else:
                def work():
                    txt = ocr.read(cfg[key])
                    q.put(("status", f"Finder-Bereich gespeichert – gelesen: {(txt or ocr.error or '–')[:100]}"))
                threading.Thread(target=work, daemon=True).start()
            if state.get("page") == "mining":
                mining_refresh()
        bf = tk.Frame(win, bg=BG)
        bf.pack(fill="x", pady=6)
        flat_btn(bf, "Übernehmen", take, fg=BLUE, bold=True).pack(side="left", padx=8)
        flat_btn(bf, "Abbrechen", win.destroy).pack(side="left")

    # ---------------------------------------------------------------- Route
    def route_start():
        p = pos_now()
        if p:
            return (p["x"], p["y"])
        try:
            return (float(mui["sx"].get()), float(mui["sy"].get()))
        except (ValueError, KeyError, TypeError):
            return None

    def route_check_reached():
        r = mstate["route"]
        i = mstate["route_i"]
        p = mstate["pos"]
        if not r or i >= len(r) or not p:
            return
        if math.hypot(p["x"] - r[i]["x"], p["y"] - r[i]["y"]) <= float(cfg.get("route_reach_m", 40)):
            mstate["route_i"] = i + 1
            root.bell()
            if mstate["route_i"] < len(r):
                set_status(f"Wegpunkt {i + 1} erreicht – weiter zu {mstate['route_i'] + 1}/{len(r)}")
                if cfg.get("route_auto_copy", True):
                    copy_wp(mstate["route_i"])
            else:
                set_status("Route fertig!")
            route_fill()

    def wp_cmd(i):
        r = mstate["route"][i]
        planet = (mstate["pos"] or {}).get("planet") or cfg.get("planet", "Calypso")
        z = int(r.get("z") or (mstate["pos"] or {}).get("z") or 100)
        return f"/wp [{planet}, {int(r['x'])}, {int(r['y'])}, {z}, Route {i + 1}]"

    def copy_wp(i=None):
        r = mstate["route"]
        if not r:
            set_status("Noch keine Route geplant.")
            return
        i = mstate["route_i"] if i is None else i
        i = min(i, len(r) - 1)
        root.clipboard_clear()
        root.clipboard_append(wp_cmd(i))
        set_status(f"Wegpunkt {i + 1}/{len(r)} kopiert: {wp_cmd(i)} – im Spiel in den Chat einfügen + Enter")

    def plan_route():
        drops, claims = mine_load(with_pos_only=True)
        start = route_start()
        if not start:
            messagebox.showinfo("Route", "Keine aktuelle Position bekannt.\nPosition lesen (F7) oder Start-X/Y eintragen.")
            return
        try:
            radius = float(mui["radius"].get() or 800)
            step = float(mui["step"].get() or 150)
            maxp = int(float(mui["maxp"].get() or 12))
        except ValueError:
            radius, step, maxp = 800.0, 150.0, 12
        if mui["rmode"].get().startswith("Gebiet"):
            fr_ = to_float(mui["finder"].get(), 54) or 54
            cfg["finder_radius_m"] = fr_
            area = cfg.get("mine_area") or []
            if len(area) < 3:
                area = circle_poly(start, radius)
                cfg["mine_area"] = [list(map(round, a_)) for a_ in area]
            target = (mui["res"].get() or "").strip()
            hot = bool(mui["hot"].get()) or bool(target and resource_intel(drops, claims, target)["with_pos"] >= 3)
            r = plan_area_route([tuple(a_) for a_ in area], start, fr_, drops, claims, target or None,
                                hotspots=hot, max_pts=max(maxp, 400))
            mstate["target"] = target
            for wp in r:
                d_ = depth_near((wp["x"], wp["y"]), claims, target) if target else None
                if d_:
                    wp["why"] += f" · Tiefe ~{d_:.0f} m"
            if not r:
                messagebox.showinfo("Route", "Im Gebiet ist schon alles beprobt (oder es ist zu klein).")
                return
            L = route_length(start, r)
            t_min = (L / float(cfg.get("run_speed_ms", 5.5)) + len(r) * float(cfg.get("secs_per_drop", 8))) / 60
            mstate["route"], mstate["route_i"] = r, 0
            mstate["route_info"] = (f"{'Ziel ' + target + ' · ' if target else ''}{len(r)} Drops · {L / 1000:.2f} km · "
                                    f"ca. {t_min:.0f} min · Gebiet {poly_area(area) / 1e6:.2f} km² · Raster "
                                    f"{math.sqrt(3) * fr_:.0f} m · {'Hotspots zuerst' if hot else 'lückenlos abdecken'}"
                                    " · verdichtet automatisch bei Funden")
            set_status("Gebiets-Route: " + mstate["route_info"])
            route_fill()
            map_redraw()
            copy_wp(0)
            if state.get("page") == "mining" and mstate["tab"] == "route":
                build_mining(pages["mining"])
            return
        if mui["rmode"].get().startswith("Material"):
            res = mui["res"].get()
            if not res:
                messagebox.showinfo("Route", "Bitte eine Ressource wählen.")
                return
            r = plan_material_route(drops, claims, res, start, cell=step, max_pts=maxp, radius=radius)
            if not r:
                messagebox.showinfo("Route", f"Für „{res}“ gibt es im Umkreis von {radius:.0f} m noch keine Funde "
                                             "mit Position.\nTipp: zuerst eine Erkundungs-Route laufen.")
                return
        else:
            r = plan_explore_route(drops, start, radius=radius, spacing=step, max_pts=maxp)
            if not r:
                messagebox.showinfo("Route", "Im Umkreis ist schon alles erkundet – Radius vergrößern.")
                return
        mstate["route"], mstate["route_i"] = r, 0
        mstate["route_info"] = f"{len(r)} Punkte · {route_length(start, r) / 1000:.2f} km"
        set_status("Route: " + mstate["route_info"])
        route_fill()
        map_redraw()
        copy_wp(0)

    def route_fill():
        tv = mui.get("rtv")
        if not tv:
            return
        try:
            tv.delete(*tv.get_children())
        except tk.TclError:
            return
        prev = route_start()
        for i, p in enumerate(mstate["route"]):
            d = math.hypot(p["x"] - prev[0], p["y"] - prev[1]) if prev else 0
            prev = (p["x"], p["y"])
            mark = "✓" if i < mstate["route_i"] else ("▶" if i == mstate["route_i"] else "")
            tv.insert("", "end", iid=str(i), values=(mark, i + 1, int(p["x"]), int(p["y"]), f"{d:.0f} m", p["why"]))

    # ---------------------------------------------------------------- Mining-Seite
    mui = {}
    RES_COLORS = ["#3fb6ff", "#ffb347", "#7bd88f", "#ff6b81", "#c792ea", "#ffd866", "#4dd0e1", "#f78c6c",
                  "#a3be8c", "#ff9ff3", "#82aaff", "#e6c07b"]

    def res_color(name, _cache={}):
        if name not in _cache:
            _cache[name] = RES_COLORS[len(_cache) % len(RES_COLORS)]
        return _cache[name]

    def mining_pos_label():
        l_ = mui.get("pos_l")
        if not l_:
            return
        p = pos_now()
        try:
            if p:
                l_.config(text=f"{p['planet']}  {p['x']:.0f}, {p['y']:.0f}" + (f", {p['z']:.0f}" if p['z'] is not None else "")
                          + f"   ·  {p['src']}, vor {fmt_time(p['age'])}", fg=GOOD if p["age"] < 60 else ACC)
            else:
                l_.config(text="unbekannt – F7 drücken (Bildschirm lesen) oder Positions-Link im Chat posten", fg=DIM)
        except tk.TclError:
            pass

    def build_mining(parent):
        for w in parent.winfo_children():
            w.destroy()
        mui.clear()
        tabs = tk.Frame(parent, bg=BG)
        tabs.pack(fill="x", pady=(0, 8))
        body = tk.Frame(parent, bg=BG)
        body.pack(fill="both", expand=True)
        tab_l = {}
        for k, t in (("overview", "Übersicht"), ("analysis", "Auswertung"), ("claims", "Claims"),
                     ("route", "Route planen"), ("setup", "Position & OCR")):
            l_ = tk.Label(tabs, text=t, bg=CARD, fg=DIM, padx=14, pady=6, cursor="hand2",
                          font=("Segoe UI Semibold", 9))
            l_.pack(side="left", padx=(0, 4))
            l_.bind("<Button-1>", lambda e, k_=k: (mstate.__setitem__("tab", k_), build_mining(parent)))
            tab_l[k] = l_
        tab_l[mstate["tab"]].config(bg="#22262d", fg=FG)
        flat_btn(tabs, "🗺 Karte / Overlay", open_map, fg=BLUE, bold=True, pady=4).pack(side="right")
        scope = tk.StringVar(value=mstate["scope"])
        cb = ttk.Combobox(tabs, textvariable=scope, values=["session", "alle"], width=9, state="readonly")
        cb.pack(side="right", padx=8)
        cb.bind("<<ComboboxSelected>>", lambda e: (mstate.__setitem__("scope", scope.get()), build_mining(parent)))
        clbl(tabs, "Zeitraum:", fg=DIM, bg=BG).pack(side="right")
        mui["body"] = body
        {"overview": mining_overview, "analysis": mining_analysis, "claims": mining_claims, "route": mining_route,
         "setup": mining_setup}.get(mstate["tab"], mining_overview)(body)

    def mining_refresh():
        if state.get("page") == "mining" and mstate["tab"] in ("overview", "claims"):
            build_mining(pages["mining"])
        mining_pos_label()

    def scoped():
        return mine_load(session_key() if mstate["scope"] == "session" else None)

    def mining_overview(body):
        drops, claims = scoped()
        st = mine_stats(drops, claims)
        kp = tk.Frame(body, bg=BG)
        kp.pack(fill="x")
        for i, (t, v, col) in enumerate((("DROPS", f"{st['drops']}", FG), ("CLAIMS", f"{st['claims']}", FG),
                                         ("TREFFERQUOTE", f"{st['hit_rate']:.1f} %", BLUE),
                                         ("Ø PRO CLAIM", f"{st['avg_claim']:.2f} PED", ACC),
                                         ("ABGEBAUT (TT)", f"{st['tt']:.2f} PED", GOOD))):
            c = card(kp)
            c.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else 8, 0))
            kp.columnconfigure(i, weight=1)
            cap(c, t).pack(anchor="w", padx=12, pady=(10, 0))
            tk.Label(c, text=v, bg=CARD, fg=col, font=("Segoe UI Black", 16)).pack(anchor="w", padx=12, pady=(0, 10))
        pc = card(body)
        pc.pack(fill="x", pady=8)
        cap(pc, "Aktuelle Position").pack(anchor="w", padx=12, pady=(8, 0))
        mui["pos_l"] = clbl(pc, "", font=("Segoe UI Semibold", 10))
        mui["pos_l"].pack(anchor="w", padx=12, pady=(0, 8))
        mining_pos_label()
        rc = card(body)
        rc.pack(fill="both", expand=True)
        cap(rc, "Ressourcen – was du wo wie oft findest").pack(anchor="w", padx=12, pady=(10, 4))
        cols = ("Ressource", "Claims", "Anteil", "Ø Menge", "Ø TT PED", "Bester PED", "Ø Tiefe")
        tv = ttk.Treeview(rc, columns=cols, show="headings", height=10)
        for c_, w in zip(cols, (220, 70, 70, 90, 90, 90, 80)):
            tv.heading(c_, text=c_)
            tv.column(c_, width=w, anchor="w" if c_ == "Ressource" else "e")
        tv.pack(fill="both", expand=True, padx=12, pady=(0, 10))
        for res, r in sorted(st["per"].items(), key=lambda kv: -kv[1]["tt"]):
            tv.insert("", "end", values=(res, r["claims"], f"{r['claims'] / max(1, st['claims']) * 100:.0f} %",
                                         f"{r['amount'] / r['claims']:.1f}", f"{r['tt'] / r['claims']:.3f}",
                                         f"{r['best']:.2f}",
                                         f"{sum(r['depths']) / len(r['depths']):.0f} m" if r["depths"] else "–"))
        if not claims:
            clbl(rc, "Noch keine Funde in diesem Zeitraum. Tipp: unter „Position & OCR“ alte Funde aus dem "
                     "chat.log importieren.", fg=DIM).pack(anchor="w", padx=12, pady=(0, 10))
        mining_markup_card(body)

    def pulls_per_drop():
        """Wie oft im Schnitt pro Drop abgebaut wird (fuer den Extraktor-Anteil)."""
        con = mine_db()
        d_ = con.execute("SELECT COUNT(*) FROM mining_drops").fetchone()[0]
        c_, p_ = con.execute("SELECT COUNT(*), SUM(COALESCE(pulls,0)) FROM mining_claims").fetchone()
        known = con.execute("SELECT COUNT(*), SUM(pulls) FROM mining_claims WHERE pulls > 0").fetchone()
        con.close()
        if not d_:
            return 0.0
        per_claim = (known[1] / known[0]) if known[0] else 2.0
        return (c_ or 0) * per_claim / d_

    def mining_cost_parts():
        """Kosten pro Drop, aufgeschluesselt: Sonden, Finder/Amp-Decay (inkl. MU), Extraktor, Sonstiges."""
        s_ = state["session"]
        n_probe = int(pmap().get(cfg.get("mining_search", "Enmatter"), 1))
        live = bool(s_ and s_.ended is None and s_.mode == "Mining")
        if live:
            n_probe = int((getattr(s_, "probes_map", None) or pmap()).get(
                s_.search_type, n_probe))
        probe_ = n_probe * float(cfg.get("probe_cost", 0.05))
        lo = loadouts.get(s_.loadout) if live and s_.loadout in loadouts else loadouts.get(lo_var.get())
        if not (lo and lo.get("mode") == "Mining"):
            ml = [v_ for v_ in loadouts.values() if v_.get("mode") == "Mining"]
            lo = ml[0] if ml else None
        ppd = pulls_per_drop()
        if lo:
            dec = loadout_costs(lo)[0]
            ext = loadout_extract_cost(lo)
        else:
            dec = float((cfg.get("cost_per_action") or {}).get("Mining", 0) or 0)
            ext = 0.0
        if live and s_.cost_per_action:
            dec = s_.cost_per_action
        if live and s_.extract_cost:
            ext = s_.extract_cost
        other = 0.0
        if live:
            drops_ = max(1, s_.actions)
            other = (s_.armor_total + s_.heal_total + s_.extra_cost + s_.enh_acc) / drops_
        other += float(cfg.get("mining_extra_per_drop", 0) or 0)
        parts = [("Sonden", probe_, f"{n_probe}× {float(cfg.get('probe_cost', 0.05)):.2f}"),
                 ("Finder/Amp-Decay", dec, (lo or {}).get("name") or lo_var.get() or "Mining-Loadout"),
                 ("Extraktor-Decay", ext * ppd, f"{ext * 100:.2f} PEC × {ppd:.1f} Abbau/Drop"),
                 ("Rüstung/Heilung/Sonstiges", other, "aus der laufenden Session" if live else "Einstellung")]
        return parts

    def mining_cost_per_drop():
        """Kosten pro Drop: Sonden + Decay (Finder, Amp, inkl. Kauf-MU) + Extraktor + Sonstiges."""
        return sum(p_[1] for p_ in mining_cost_parts())

    def mining_markup_card(body):
        all_d, all_c = mine_load()
        cost = mining_cost_per_drop()
        sm, rows = markup_check(all_d, all_c, led["prices"], cost, MINING_RESOURCES)
        mc = card(body)
        mc.pack(fill="both", expand=True, pady=(8, 0))
        cap(mc, "Markup-Check – ab welchem MU lohnt sich Mining mit deinem Setup?").pack(anchor="w", padx=12,
                                                                                          pady=(10, 2))
        if sm["breakeven_mu"]:
            col = GOOD if sm["profit_per_drop"] >= 0 else BAD
            parts_ = mining_cost_parts()
            txt = ("Kosten pro Drop: " + " + ".join(f"{n_} {v_:.4f}" for n_, v_, _i in parts_ if v_ > 0)
                   + f" = {cost:.4f} PED\n"
                   f"TT-Rückfluss pro Drop "
                   f"{sm['tt_per_drop']:.3f} PED ({sm['drops']} Drops)  →  Break-even-Markup {sm['breakeven_mu']:.0f} %\n"
                   f"Mit deinem bisherigen Fund-Mix und aktuellen Preisen: {sm['ev_per_drop']:.3f} PED Marktwert pro Drop = "
                   f"{sm['profit_per_drop']:+.3f} PED pro Drop. Grün = Ressourcen über deinem Break-even.")
        else:
            col = DIM
            txt = ("Für den Break-even fehlen noch Daten: ein Mining-Loadout mit Sonde + Finder-Decay anlegen "
                   "(LOADOUTS, Modus Mining) und ein paar Drops machen / alte Funde importieren.")
        clbl(mc, txt, fg=col, font=("Segoe UI", 9), wraplength=1000, justify="left").pack(anchor="w", padx=12,
                                                                                         pady=(0, 6))
        cols = ("Ressource", "Markup", "Quelle", "Deine Funde", "Ø TT/Claim", "Wert/Drop", "über Break-even")
        tv = ttk.Treeview(mc, columns=cols, show="headings", height=8)
        for c_, w in zip(cols, (200, 80, 110, 90, 90, 90, 120)):
            tv.heading(c_, text=c_)
            tv.column(c_, width=w, anchor="w" if c_ in ("Ressource", "Quelle") else "e")
        tv.tag_configure("good", foreground=GOOD)
        tv.tag_configure("bad", foreground=DIM)
        for r in rows:
            tag = ("good" if r["profit_mu"] is not None and r["profit_mu"] > 0 else "bad")
            tv.insert("", "end", tags=(tag,), values=(
                r["res"], f"{r['mu']:.0f} %" if r["src"] != "Basis" else "? (100 %)",
                r["src"] if r["src"] != "Basis" else "kein Preis", r["finds"] or "–",
                f"{r['avg_tt']:.2f}" if r["finds"] else "–", f"{r['ev_drop']:.4f}" if r["finds"] else "–",
                f"{r['profit_mu']:+.0f} %" if r["profit_mu"] is not None else "–"))
        clbl(mc, f"Echte Markups: im Spiel Auktion öffnen, Ressource suchen und "
                 f"{cfg.get('hotkey_auction_scan', 'F5')} drücken – der Tracker liest Name + % vom Bildschirm "
                 "(Quelle „Auktion“, hat Vorrang vor Nexus). Doppelklick = eigenes MU.",
             fg=DIM, font=("Segoe UI", 8), wraplength=1000, justify="left").pack(anchor="w", padx=12)
        tv.pack(fill="both", expand=True, padx=12, pady=(0, 6))
        tv.bind("<Double-1>", lambda e: tv.identify_row(e.y) and (
            cfg.__setitem__("route_res", tv.item(tv.identify_row(e.y))["values"][0]),
            cfg.__setitem__("route_mode", "Gebiet effizient abminen"),
            mstate.__setitem__("tab", "route"), build_mining(pages["mining"])))
        clbl(mc, "Doppelklick auf eine Ressource = Route dafür planen. Markups kommen von Entropia Nexus (7 Tage) "
                 "bzw. deinen eigenen Preisen im Inventar.", fg=DIM, font=("Segoe UI", 8)).pack(anchor="w", padx=12,
                                                                                               pady=(0, 10))

    def mining_analysis(body):
        runs = mining_runs()
        rc = card(body)
        rc.pack(fill="x")
        cap(rc, "Mining-Läufe im Vergleich").pack(anchor="w", padx=12, pady=(10, 4))
        cols = ("Start", "Dauer", "Loadout", "Drops", "Claims", "Treffer", "Kosten", "Loot TT", "Return TT",
                "Return MU", "PED/h (MU)")
        tv = ttk.Treeview(rc, columns=cols, show="headings", height=min(8, max(3, len(runs))))
        for c_, w in zip(cols, (125, 65, 150, 55, 55, 65, 70, 70, 75, 75, 85)):
            tv.heading(c_, text=c_)
            tv.column(c_, width=w, anchor="w" if c_ in ("Start", "Loadout") else "e")
        tv.tag_configure("good", foreground=GOOD)
        tv.tag_configure("bad", foreground=BAD)
        tot = {"drops": 0, "claims": 0, "cost": 0.0, "loot": 0.0, "mu": 0.0, "dur": 0.0}
        for r in runs:
            for k_ in tot:
                tot[k_] += r[k_]
            tv.insert("", "end", tags=("good" if r["ret_mu"] >= 100 else "bad",), values=(
                r["started"][:16], fmt_time(r["dur"]), r["loadout"], r["drops"], r["claims"], f"{r['hit']:.0f} %",
                f"{r['cost']:.2f}", f"{r['loot']:.2f}", f"{r['ret']:.0f} %", f"{r['ret_mu']:.0f} %",
                f"{r['ph']:+.2f}"))
        tv.pack(fill="x", padx=12, pady=(0, 4))
        if runs and tot["cost"]:
            clbl(rc, f"Gesamt: {len(runs)} Läufe · {tot['drops']} Drops · Treffer "
                     f"{tot['claims'] / max(1, tot['drops']) * 100:.0f} % · Kosten {tot['cost']:.2f} PED · "
                     f"Return TT {tot['loot'] / tot['cost'] * 100:.0f} % · mit MU {tot['mu'] / tot['cost'] * 100:.0f} % · "
                     f"Ø pro Drop {tot['cost'] / max(1, tot['drops']):.3f} PED Kosten / "
                     f"{tot['loot'] / max(1, tot['drops']):.3f} PED TT",
                 fg=GOOD if tot["mu"] >= tot["cost"] else BAD, font=("Segoe UI Semibold", 9)).pack(
                anchor="w", padx=12, pady=(0, 10))
        elif not runs:
            clbl(rc, "Noch keine gespeicherten Mining-Sessions.", fg=DIM).pack(anchor="w", padx=12, pady=(0, 10))

        drops, claims = scoped()
        cell_v = tk.StringVar(value=str(cfg.get("hotspot_cell", 300)))
        hc = card(body)
        hc.pack(fill="both", expand=True, pady=(8, 0))
        top_ = tk.Frame(hc, bg=CARD)
        top_.pack(fill="x", padx=12, pady=(10, 4))
        cap(top_, "Hotspots – wo deine Drops am meisten bringen").pack(side="left")
        clbl(top_, "Rastergröße (m):", fg=DIM).pack(side="right", padx=(0, 4))
        cb_ = ttk.Combobox(top_, textvariable=cell_v, values=["150", "300", "500", "1000"], width=6,
                           state="readonly")
        cb_.pack(side="right")
        cb_.bind("<<ComboboxSelected>>", lambda e: (cfg.__setitem__("hotspot_cell", int(cell_v.get())),
                                                    save_config(cfg), build_mining(pages["mining"])))
        spots = mining_hotspots(drops, claims, int(cfg.get("hotspot_cell", 300)))
        cols = ("Mitte (X, Y)", "Drops", "Claims", "Treffer", "TT/Drop", "Ø Claim", "Summe TT", "Top-Ressource")
        hv = ttk.Treeview(hc, columns=cols, show="headings", height=10)
        for c_, w in zip(cols, (130, 60, 60, 70, 75, 75, 80, 170)):
            hv.heading(c_, text=c_)
            hv.column(c_, width=w, anchor="w" if c_ in ("Mitte (X, Y)", "Top-Ressource") else "e")
        hv.tag_configure("good", foreground=GOOD)
        cpd = mining_cost_per_drop()
        for i_, r in enumerate(spots):
            hv.insert("", "end", iid=str(i_), tags=("good" if cpd and r["tt_drop"] >= cpd else "",), values=(
                f"{r['x']:.0f}, {r['y']:.0f}", r["drops"], r["claims"], f"{r['hit']:.0f} %", f"{r['tt_drop']:.3f}",
                f"{r['avg_claim']:.2f}", f"{r['tt']:.2f}", r["top"]))
        hv.pack(fill="both", expand=True, padx=12, pady=(0, 4))

        def copy_spot(_=None):
            sel = hv.selection()
            if not sel:
                return
            r = spots[int(sel[0])]
            planet = cfg.get("planet", "Calypso")
            cmd = f"/wp [{planet}, {int(r['x'])}, {int(r['y'])}, 100, Hotspot]"
            root.clipboard_clear()
            root.clipboard_append(cmd)
            set_status(f"Hotspot kopiert: {cmd} – im Spiel in den Chat einfügen + Enter")
        hv.bind("<Double-1>", copy_spot)
        clbl(hc, (f"Nur Gebiete mit mind. 3 Drops. Grün = TT pro Drop über deinen Kosten ({cpd:.3f} PED/Drop). "
                  if cpd else "Nur Gebiete mit mind. 3 Drops. ")
             + "Doppelklick = Wegpunkt in die Zwischenablage. Zeitraum oben rechts umschaltbar.",
             fg=DIM, font=("Segoe UI", 8), wraplength=1000, justify="left").pack(anchor="w", padx=12, pady=(0, 10))
        if not spots:
            clbl(hc, "Noch zu wenige Drops mit Position (Position & OCR einrichten).", fg=DIM).pack(
                anchor="w", padx=12, pady=(0, 10))

    def mining_claims(body):
        drops, claims = scoped()
        c = card(body)
        c.pack(fill="both", expand=True)
        cap(c, "Claims – Doppelklick auf Größe, Tiefe oder Notiz zum Bearbeiten · Entf = löschen").pack(
            anchor="w", padx=12, pady=(10, 4))
        cols = ("Zeit", "Ressource", "Deed", "Größe ✎", "Tiefe ✎", "Menge", "TT PED", "Position", "Quelle", "Notiz ✎")
        tv = ttk.Treeview(c, columns=cols, show="headings", height=18)
        for c_, w in zip(cols, (130, 150, 150, 90, 70, 65, 70, 120, 80, 160)):
            tv.heading(c_, text=c_)
            tv.column(c_, width=w, anchor="e" if c_ in ("Menge", "TT PED", "Tiefe ✎") else "w")
        tv.pack(fill="both", expand=True, padx=12, pady=(0, 6))
        for cl in reversed(claims):
            tv.insert("", "end", iid=str(cl["id"]), values=(
                cl["ts"], cl["resource"], (cl["deed"] or "").replace(" Resource Deed", ""), cl["size"] or "",
                f"{cl['depth']:g}" if cl["depth"] else "", f"{cl['amount']:g}", f"{cl['tt']:.2f}",
                f"{cl['x']:.0f}, {cl['y']:.0f}" if cl["x"] is not None else "–", cl["pos_src"] or "",
                cl["notes"] or ""))
        colkey = {"#4": "size", "#5": "depth", "#10": "notes"}

        def edit(e):
            iid = tv.identify_row(e.y)
            col = tv.identify_column(e.x)
            if not iid or col not in colkey:
                return
            x, y, w, h = tv.bbox(iid, col)
            ed = tk.Entry(tv, bg="#2a2e36", fg=FG, insertbackground=FG, relief="flat")
            ed.insert(0, str(tv.set(iid, col)))
            ed.place(x=x, y=y, width=w, height=h)
            ed.focus_set()

            def ok(_=None):
                v = (ed.get() or "").strip()
                ed.destroy()
                k = colkey[col]
                if k == "depth":
                    v = to_float(v, None) if v else None
                mine_update_claim(int(iid), **{k: v or None})
                build_mining(pages["mining"])
            ed.bind("<Return>", ok)
            ed.bind("<FocusOut>", ok)
            ed.bind("<Escape>", lambda _e: ed.destroy())

        def delete(_=None):
            sel = tv.selection()
            if sel and messagebox.askyesno("Claim löschen", f"{len(sel)} Claim(s) löschen?"):
                for i in sel:
                    mine_delete_claim(int(i))
                build_mining(pages["mining"])
        tv.bind("<Double-1>", edit)
        tv.bind("<Delete>", delete)
        bf = tk.Frame(c, bg=CARD)
        bf.pack(fill="x", padx=12, pady=(0, 10))
        flat_btn(bf, "Auswahl löschen", delete, pady=3).pack(side="left")

    def mining_route(body):
        drops, claims = mine_load(with_pos_only=True)
        resources = sorted({c["resource"] for c in claims if c["resource"]})
        c = card(body)
        c.pack(fill="x")
        cap(c, "Route planen").pack(anchor="w", padx=12, pady=(10, 4))
        f1 = tk.Frame(c, bg=CARD)
        f1.pack(fill="x", padx=12, pady=4)
        mui["rmode"] = tk.StringVar(value=cfg.get("route_mode", "Material sammeln"))
        ttk.Combobox(f1, textvariable=mui["rmode"], values=["Gebiet effizient abminen", "Material sammeln",
                                                            "Gebiet erkunden (Daten)"],
                     width=24, state="readonly").pack(side="left")
        clbl(f1, "  Ich will minen:", fg=FG, font=("Segoe UI Semibold", 9)).pack(side="left")
        all_d, all_c = mine_load()
        known = sorted({c["resource"] for c in all_c if c["resource"]} | set(resources))
        mui["res"] = tk.StringVar(value=cfg.get("route_res", known[0] if known else ""))
        rcb = ttk.Combobox(f1, textvariable=mui["res"], values=known, width=22)
        rcb.pack(side="left", padx=6)
        intel_l = clbl(c, "", fg=ACC, font=("Segoe UI", 9), wraplength=1000, justify="left")

        def show_intel(_=None):
            res = (mui["res"].get() or "").strip()
            if not res:
                intel_l.config(text="")
                return
            it = resource_intel(all_d, all_c, res)
            mu, unit, src = led["prices"].resolve(res)
            cost = state["session"].cost_per_action if state["session"] else to_float(cpa_e.get(), 0)
            ev = it["per_drop"] * it["avg_tt"] * (mu / 100)
            dep = (f"Tiefe Ø {it['depth_avg']:.0f} m ({it['depth_min']:.0f}–{it['depth_max']:.0f})"
                   if it["depth_avg"] else "Tiefe: noch keine Daten (Finder-Bereich einrichten oder unter Claims eintragen)")
            intel_l.config(text=(
                f"{res}: Markup {mu:.0f} % ({src}) · deine Funde {it['finds']} ({it['share']:.0f} % aller Claims, "
                f"{it['with_pos']} mit Position) · Ø {it['avg_tt']:.2f} PED TT pro Claim · {dep}\n"
                f"Erwarteter Marktwert pro Drop ≈ {ev:.3f} PED  vs.  Kosten pro Drop {cost:.3f} PED"
                + ("  → lohnt sich nach deinen Daten" if ev > cost > 0 else
                   ("  → nach deinen Daten aktuell Verlust" if cost > 0 and it["finds"] >= 5 else
                    "  → zu wenig Daten für eine Aussage – Erkunden sammelt sie"))))
        rcb.bind("<<ComboboxSelected>>", show_intel)
        rcb.bind("<FocusOut>", show_intel)
        intel_l.pack(anchor="w", padx=12, pady=(0, 4))
        show_intel()
        mui["hot"] = tk.BooleanVar(value=bool(cfg.get("route_hot", False)))
        tk.Checkbutton(f1, text="Hotspots zuerst (nach bisherigen Funden der Ressource)", variable=mui["hot"],
                       bg=CARD, fg=DIM, activebackground=CARD, selectcolor=CARD2,
                       command=lambda: cfg.__setitem__("route_hot", mui["hot"].get())).pack(side="left", padx=8)
        fa = tk.Frame(c, bg=CARD)
        fa.pack(fill="x", padx=12, pady=4)
        clbl(fa, "Gebiet:", fg=DIM).pack(side="left")
        area = cfg.get("mine_area") or []
        clbl(fa, (f" {len(area)} Ecken, {poly_area(area) / 1e6:.2f} km²" if len(area) >= 3 else
                  " keins – zeichnen oder Kreis um deine Position (Umkreis)") + "   ", fg=FG).pack(side="left")
        flat_btn(fa, "✎ Gebiet auf Karte zeichnen", lambda: start_area_draw(), fg=BLUE, pady=3).pack(side="left")
        flat_btn(fa, "○ Kreis um Position", lambda: (cfg.__setitem__("mine_area", []), save_config(cfg),
                                                    plan_route()), pady=3).pack(side="left", padx=6)
        flat_btn(fa, "Gebiet löschen", lambda: (cfg.__setitem__("mine_area", []), save_config(cfg), map_redraw(),
                                               build_mining(pages["mining"])), pady=3).pack(side="left")
        clbl(fa, "   Finder-Radius m", fg=DIM).pack(side="left")
        mui["finder"] = entry(fa, 5, f"{cfg.get('finder_radius_m', 54):g}")
        mui["finder"].config(bg=CARD2)
        mui["finder"].pack(side="left", padx=4)
        f2 = tk.Frame(c, bg=CARD)
        f2.pack(fill="x", padx=12, pady=4)
        for key, label, dv in (("radius", "Umkreis m", cfg.get("route_radius", 800)),
                               ("step", "Raster/Abstand m", cfg.get("route_step", 150)),
                               ("maxp", "max. Punkte", cfg.get("route_max", 12)),
                               ("sx", "Start X (ohne Position)", ""), ("sy", "Start Y", "")):
            clbl(f2, label, fg=DIM).pack(side="left", padx=(0, 4))
            e = entry(f2, 7, f"{dv}")
            e.config(bg=CARD2)
            e.pack(side="left", padx=(0, 12))
            mui[key] = e

        def go():
            cfg.update({"route_mode": mui["rmode"].get(), "route_res": mui["res"].get(),
                        "route_radius": to_float(mui["radius"].get(), 800), "route_step": to_float(mui["step"].get(), 150),
                        "route_max": int(to_float(mui["maxp"].get(), 12))})
            save_config(cfg)
            plan_route()
        f3 = tk.Frame(c, bg=CARD)
        f3.pack(fill="x", padx=12, pady=(4, 10))
        flat_btn(f3, "▶ Route planen", go, fg=BLUE, bold=True, pady=4).pack(side="left")
        flat_btn(f3, "Nächsten Wegpunkt kopieren", lambda: copy_wp(), pady=4).pack(side="left", padx=8)
        flat_btn(f3, "◀ zurück", lambda: (mstate.__setitem__("route_i", max(0, mstate["route_i"] - 1)),
                                          route_fill(), copy_wp()), pady=4).pack(side="left")
        flat_btn(f3, "weiter ▶", lambda: (mstate.__setitem__("route_i", min(len(mstate["route"]) - 1,
                                                                            mstate["route_i"] + 1)),
                                         route_fill(), copy_wp()), pady=4).pack(side="left", padx=4)
        auto_v = tk.BooleanVar(value=bool(cfg.get("route_auto_copy", True)))
        tk.Checkbutton(f3, text="bei Ankunft nächsten Wegpunkt automatisch kopieren", variable=auto_v, bg=CARD,
                       fg=DIM, activebackground=CARD, selectcolor=CARD2,
                       command=lambda: (cfg.__setitem__("route_auto_copy", auto_v.get()), save_config(cfg))
                       ).pack(side="left", padx=10)
        if mstate.get("route_info"):
            clbl(c, "Aktuelle Route: " + mstate["route_info"], fg=ACC, font=("Segoe UI Semibold", 9)).pack(
                anchor="w", padx=12, pady=(0, 8))
        lc = card(body)
        lc.pack(fill="both", expand=True, pady=(8, 0))
        cols = ("", "#", "X", "Y", "Strecke", "Warum")
        tv = ttk.Treeview(lc, columns=cols, show="headings", height=12)
        for c_, w in zip(cols, (30, 40, 90, 90, 90, 380)):
            tv.heading(c_, text=c_)
            tv.column(c_, width=w, anchor="w")
        tv.pack(fill="both", expand=True, padx=12, pady=(12, 6))
        tv.bind("<Double-1>", lambda e: (tv.identify_row(e.y) and (
            mstate.__setitem__("route_i", int(tv.identify_row(e.y))), route_fill(), copy_wp())))
        mui["rtv"] = tv
        clbl(lc, "Gebiet effizient abminen: Wabenraster mit Abstand √3 × Finder-Radius – damit wird jede Stelle im "
                 "Gebiet von genau einem Drop erfasst, ohne Lücken und mit den wenigsten Drops. Das Raster liegt entlang "
                 "der längsten Seite (lange Reihen, wenig Wenden), läuft als Schlange ab der Ecke, die dir am nächsten ist, "
                 "und lässt Stellen aus, an denen du schon gedroppt hast. „Hotspots zuerst“ sortiert stattdessen nach "
                 "erwartetem Wert aus deinen bisherigen Funden.\n"
                 "So geht's: „Route planen“ kopiert den ersten Wegpunkt als /wp-Befehl – im Spiel in den Chat "
                 "einfügen (Strg+V) und Enter. Mit Bildschirm-Position (F7/Live-OCR) springt der Tracker bei Ankunft "
                 "automatisch zum nächsten Punkt. Material-Routen nutzen deine bisherigen Funde (Zellen mit der besten "
                 "Trefferquote × Ø Wert); Erkunden legt ein Schlangenraster über noch nicht beprobte Stellen.",
             fg=DIM, font=("Segoe UI", 8), wraplength=1000, justify="left").pack(anchor="w", padx=12, pady=(0, 10))
        route_fill()

    def mining_setup(body):
        c = card(body)
        c.pack(fill="x")
        cap(c, "Position – woher der Tracker weiß, wo du bist").pack(anchor="w", padx=12, pady=(10, 4))
        mui["pos_l"] = clbl(c, "", font=("Segoe UI Semibold", 10))
        mui["pos_l"].pack(anchor="w", padx=12)
        mining_pos_label()
        clbl(c, "1) Automatisch (empfohlen): Sobald das Spiel läuft, sucht der Tracker die Koordinaten-Anzeige selbst "
                "auf dem Bildschirm und liest danach alle 2 s deine Position – daraus entsteht die Laufspur auf der Karte. "
                "Die Koordinaten müssen dafür im Spiel sichtbar sein (Radar/Karte). Nur Windows-Texterkennung, "
                "nichts wird ins Spiel geschickt.\n"
                "2) Ohne OCR: Positions-Knopf im Chatfenster drücken und in einen Kanal senden – eigene Positions-Links, "
                "Todesort und erreichte Wegpunkte werden automatisch übernommen.", fg=DIM, font=("Segoe UI", 9),
             wraplength=1000, justify="left").pack(anchor="w", padx=12, pady=6)
        f = tk.Frame(c, bg=CARD)
        f.pack(fill="x", padx=12, pady=(0, 10))
        reg = cfg.get("ocr_pos_region")
        flat_btn(f, "🔍 Automatisch suchen", lambda: auto_find("manual"), fg=BLUE, bold=True, pady=4).pack(side="left")
        flat_btn(f, "Bereich von Hand wählen", lambda: pick_region("ocr_pos_region", "Koordinaten-Bereich"),
                 pady=4).pack(side="left", padx=6)
        clbl(f, f"  {reg}" if reg else "  (noch nicht gesetzt)", fg=DIM).pack(side="left")
        flat_btn(f, "OCR testen", lambda: ocr_read_pos("test"), pady=4).pack(side="left", padx=8)
        live_v = tk.BooleanVar(value=bool(cfg.get("ocr_live", False)))
        tk.Checkbutton(f, text="Live-Position + Laufspur (alle 2 s)", variable=live_v, bg=CARD, fg=DIM,
                       activebackground=CARD, selectcolor=CARD2,
                       command=lambda: (cfg.__setitem__("ocr_live", live_v.get()), save_config(cfg))).pack(side="left")
        cr = card(body)
        cr.pack(fill="x", pady=(8, 0))
        cap(cr, "Karte automatisch aus dem Radar aufbauen").pack(anchor="w", padx=12, pady=(10, 4))
        clbl(cr, "Beim Laufen fotografiert der Tracker dein Radar ab und setzt die Bilder an der gelesenen Position "
                 "auf der Overlay-Karte zusammen. Radar-Bereich einmal markieren; den Maßstab (wie viele Meter der "
                 "Radar-Kreis breit ist) stellst du in der Karte mit − / + so ein, dass die Bilder nahtlos passen.",
             fg=DIM, font=("Segoe UI", 9), wraplength=1000, justify="left").pack(anchor="w", padx=12)
        fr_ = tk.Frame(cr, bg=CARD)
        fr_.pack(fill="x", padx=12, pady=(4, 10))
        flat_btn(fr_, "📡 Radar-Bereich wählen", lambda: pick_region("radar_region", "Radar"), fg=BLUE,
                 pady=4).pack(side="left")
        clbl(fr_, f"  {cfg.get('radar_region') or '(nicht gesetzt)'}   Maßstab:", fg=DIM).pack(side="left")
        re_ = entry(fr_, 6, f"{cfg.get('radar_m_across', 200):g}")
        re_.config(bg=CARD2)
        re_.pack(side="left", padx=4)
        clbl(fr_, "m Durchmesser", fg=DIM).pack(side="left")
        re_.bind("<Return>", lambda e: (cfg.__setitem__("radar_m_across", to_float(re_.get(), 200) or 200),
                                        save_config(cfg), map_redraw(), set_status("Radar-Maßstab gespeichert")))
        av_ = tk.BooleanVar(value=bool(cfg.get("map_auto", True)))
        tk.Checkbutton(fr_, text="automatisch aufbauen", variable=av_, bg=CARD, fg=DIM, activebackground=CARD,
                       selectcolor=CARD2, command=lambda: (cfg.__setitem__("map_auto", av_.get()), save_config(cfg))
                       ).pack(side="left", padx=10)
        c2 = card(body)
        c2.pack(fill="x", pady=8)
        cap(c2, "Finder-Anzeige (optional): Größe und Tiefe automatisch mitlesen").pack(anchor="w", padx=12, pady=(10, 4))
        f2 = tk.Frame(c2, bg=CARD)
        f2.pack(fill="x", padx=12, pady=(0, 10))
        flat_btn(f2, "Finder-Bereich wählen", lambda: pick_region("ocr_finder_region", "Finder-/Claim-Anzeige"),
                 pady=4).pack(side="left")
        freg = cfg.get("ocr_finder_region")
        clbl(f2, f"  {freg}" if freg else "  (nicht gesetzt – Größe/Tiefe sonst unter „Claims“ eintragen)",
             fg=DIM).pack(side="left")
        c3 = card(body)
        c3.pack(fill="x")
        cap(c3, "Daten").pack(anchor="w", padx=12, pady=(10, 4))
        f3 = tk.Frame(c3, bg=CARD)
        f3.pack(fill="x", padx=12, pady=(0, 10))

        def backfill():
            set_status("Lese chat.log … (kann ein paar Sekunden dauern)")

            def work():
                try:
                    d, c_ = mine_backfill_from_log(cfg["chat_log"])
                    q.put(("status", f"Import fertig: {d} Drops und {c_} Claims aus dem chat.log (ohne Position)"))
                except Exception as e:
                    q.put(("status", f"Import fehlgeschlagen: {e}"))
            threading.Thread(target=work, daemon=True).start()
        flat_btn(f3, "Alte Funde aus chat.log importieren", backfill, pady=4).pack(side="left")
        clbl(f3, "  Planet für Koordinaten:", fg=DIM).pack(side="left", padx=(12, 4))
        pl = tk.StringVar(value=cfg.get("planet", "Calypso"))
        pcb = ttk.Combobox(f3, textvariable=pl, width=16, values=["Calypso", "Arkadia", "Cyrene", "Rocktropia",
                                                                   "Next Island", "Toulan", "Monria", "ROCKtropia"])
        pcb.pack(side="left")
        pcb.bind("<<ComboboxSelected>>", lambda e: (cfg.__setitem__("planet", pl.get()), save_config(cfg)))

    # ---------------------------------------------------------------- Karte / Overlay
    radar = {"last": None, "t": 0.0, "busy": False, "pending": None, "done": None, "img": None, "n": 0}

    def maybe_radar_snap(x, y):
        """Beim Laufen das Radar abfotografieren und mit der gelesenen Position speichern."""
        reg = cfg.get("radar_region")
        if not reg or not cfg.get("map_auto", True) or radar["busy"]:
            return
        across = float(cfg.get("radar_m_across", 200) or 200)
        last = radar["last"]
        if last and math.hypot(x - last[0], y - last[1]) < across * 0.25 and time.time() - radar["t"] < 60:
            return
        if time.time() - radar["t"] < 2:
            return
        radar["busy"] = True
        radar["t"] = time.time()
        pl = cfg.get("planet", "Calypso")
        d_ = APP_DIR / "radar" / re.sub(r"[^A-Za-z0-9]+", "_", pl)
        d_.mkdir(parents=True, exist_ok=True)
        f_ = d_ / f"{datetime.now():%Y%m%d_%H%M%S}_{int(x)}_{int(y)}.png"

        def work():
            ok = ocr.crop(reg, str(f_))
            q.put(("radar_snap", (pl, x, y, str(f_), ok)))
        threading.Thread(target=work, daemon=True).start()

    def radar_snap_done(pl, x, y, f_, ok):
        radar["busy"] = False
        if ok:
            radar_add(pl, x, y, f_)
            radar["last"] = (x, y)
            radar["n"] += 1
            map_redraw()

    def radar_render_request(w, h):
        m = mstate.get("map")
        if not m or not cfg.get("map_auto", True) or w < 10 or h < 10:
            return
        x0, y1 = map_to_world(0, 0)
        x1, y0 = map_to_world(w, h)
        key = (round(x0), round(y1), round(m["scale"], 5), w, h, radar["n"], cfg.get("radar_m_across"))
        if key == radar.get("done_key") or key == radar.get("pending"):
            return
        radar["pending"] = key
        pl = cfg.get("planet", "Calypso")
        across = float(cfg.get("radar_m_across", 200) or 200)
        scale = m["scale"]

        def work():
            time.sleep(0.25)
            if radar["pending"] != key:
                return
            rows = radar_in_view(pl, x0, y0, x1, y1, across)
            if not rows:
                q.put(("radar_rendered", (key, None, x0, y1, scale)))
                return
            lst = APP_DIR / "radar" / "_view.txt"
            out = APP_DIR / "radar" / "_view.png"
            lst.parent.mkdir(exist_ok=True)
            with open(lst, "w", encoding="utf-8") as f:
                f.write(f"{w} {h} {x0:.2f} {y1:.2f} {scale:.6f}\n")
                for rx, ry, rf in rows:
                    f.write(f"{rf}|{rx:.1f}|{ry:.1f}|{across:.1f}\n")
            ok = ocr.render(str(lst), str(out))
            q.put(("radar_rendered", (key, str(out) if ok else None, x0, y1, scale)))
        threading.Thread(target=work, daemon=True).start()

    def radar_rendered(key, path, x0, y1, scale):
        if radar.get("pending") == key:
            radar["pending"] = None
        radar["done_key"] = key
        if path:
            try:
                radar["img"] = (tk.PhotoImage(file=path), x0, y1, scale)
            except tk.TclError:
                radar["img"] = None
        else:
            radar["img"] = None
        map_redraw(no_request=True)

    def draw_radar_bg(cv, w, h):
        if not cfg.get("map_auto", True) or not radar.get("img"):
            return
        img, x0, y1, sc = radar["img"]
        m = mstate["map"]
        if abs(sc - m["scale"]) > 1e-9:
            return                                   # anderer Zoom: neues Bild ist unterwegs
        sx, sy = map_to_screen(x0, y1)
        cv.create_image(sx, sy, image=img, anchor="nw")

    def radar_scale(f):
        cfg["radar_m_across"] = round(float(cfg.get("radar_m_across", 200)) * f, 1)
        save_config(cfg)
        set_status(f"Radar-Maßstab: {cfg['radar_m_across']:g} m Durchmesser")
        map_redraw()

    BG_LEVELS = [1 / 16, 1 / 12, 1 / 10, 1 / 8, 1 / 6, 1 / 5, 1 / 4, 1 / 3, 1 / 2, 1, 2, 3, 4, 5, 6, 8, 10, 12]
    mapimg = {"planet": None, "img": None, "view": None}

    def map_img_cfg():
        return (cfg.get("map_images") or {}).get(cfg.get("planet", "Calypso"))

    def map_img_load():
        mc = map_img_cfg()
        pl = cfg.get("planet", "Calypso")
        if not mc or not (APP_DIR / mc["file"]).exists():
            mapimg.update(planet=None, img=None)
            return None
        if mapimg["planet"] != pl or mapimg["img"] is None or mapimg.get("file") != mc["file"]:
            try:
                mapimg.update(planet=pl, img=tk.PhotoImage(file=str(APP_DIR / mc["file"])), file=mc["file"])
            except tk.TclError:
                mapimg.update(planet=None, img=None)
        return mapimg["img"]

    def map_bg_transform():
        mc = map_img_cfg()
        return map_transform(mc.get("cal")) if mc else None

    def draw_map_bg(cv, w, h):
        if not cfg.get("map_bg", True):
            return
        tr_ = map_bg_transform()
        img = map_img_load()
        if not tr_ or img is None:
            return
        m = mstate["map"]
        a, b, c, d = tr_
        f = m["scale"] * abs(a)                 # Bildschirm-Pixel pro Kartenbild-Pixel
        k = min(range(len(BG_LEVELS)), key=lambda i: abs(BG_LEVELS[i] - f))
        lev = BG_LEVELS[k]
        if abs(lev - f) > 0.01:                  # auf exakte Stufe einrasten
            m["scale"] = lev / abs(a)
        wx0, wy1 = map_to_world(0, 0)
        wx1, wy0 = map_to_world(w, h)
        pxs = sorted(((wx0 - b) / a, (wx1 - b) / a))
        pys = sorted(((wy0 - d) / c, (wy1 - d) / c))
        iw, ih = img.width(), img.height()
        x1, x2 = max(0, int(pxs[0]) - 1), min(iw, int(pxs[1]) + 2)
        y1, y2 = max(0, int(pys[0]) - 1), min(ih, int(pys[1]) + 2)
        if x2 - x1 < 2 or y2 - y1 < 2:
            return
        view = tk.PhotoImage()
        try:
            if lev >= 1:
                view.tk.call(view, "copy", img, "-from", x1, y1, x2, y2, "-zoom", int(round(lev)))
            else:
                view.tk.call(view, "copy", img, "-from", x1, y1, x2, y2, "-subsample", int(round(1 / lev)))
        except tk.TclError:
            return
        mapimg["view"] = view
        sx, sy = map_to_screen(a * x1 + b, c * y1 + d)
        cv.create_image(sx, sy, image=view, anchor="nw")

    def ripcraze_map(quiet=False):
        pl = cfg.get("planet", "Calypso")
        if pl not in RIPCRAZE_MAPS:
            if not quiet:
                messagebox.showinfo("Ripcraze-Karte", f"Für {pl} gibt es keine Ripcraze-Karte.")
            return
        if mstate.get("rc_busy"):
            return
        mstate["rc_busy"] = True
        set_status(f"Lade {pl}-Karte von ripcraze.com …")

        def work():
            res = ripcraze_download(pl)
            q.put(("ripcraze_map", (pl, res, quiet)))
        threading.Thread(target=work, daemon=True).start()

    def ripcraze_done(pl, res, quiet):
        mstate["rc_busy"] = False
        if not isinstance(res, dict):
            set_status(str(res))
            if not quiet:
                messagebox.showinfo("Ripcraze-Karte", str(res))
            return
        cfg.setdefault("map_images", {})[pl] = res
        cfg["map_bg"] = True
        save_config(cfg)
        mapimg.update(planet=None, img=None)
        set_status(f"{pl}-Karte von ripcraze.com übernommen – deine Koordinaten werden darauf angezeigt.")
        if mstate.get("map") and mstate["map"].get("win"):
            map_redraw()

    def capture_game_map():
        if not messagebox.askokcancel("Spielkarte übernehmen",
                                      "1. Im Spiel die Karte öffnen (Taste M) und so zoomen, dass dein Gebiet "
                                      "drauf ist.\n2. OK klicken und ein Rechteck um die Karte ziehen.\n"
                                      "3. Danach 2 Punkte auf dem Bild anklicken und ihre Koordinaten bestätigen "
                                      "(z. B. deine Position und einen Teleporter)."):
            return
        pl = cfg.get("planet", "Calypso")
        fname = f"karte_{re.sub(r'[^A-Za-z0-9]+', '_', pl)}.png"

        def done(rect):
            set_status("Speichere Kartenbild …")

            def work():
                ok = ocr.crop(rect, str(APP_DIR / fname))
                q.put(("map_captured", (pl, fname, ok)))
            threading.Thread(target=work, daemon=True).start()
        root.after(300, lambda: pick_region("map", "Spielkarte", on_done=done))

    def map_captured(pl, fname, ok):
        if not ok:
            messagebox.showinfo("Spielkarte", f"Konnte das Kartenbild nicht speichern.\n{ocr.error}")
            return
        cfg.setdefault("map_images", {})[pl] = {"file": fname, "cal": []}
        save_config(cfg)
        mapimg.update(planet=None, img=None)
        open_map()
        start_map_cal()

    def start_map_cal():
        if not map_img_cfg():
            messagebox.showinfo("Kalibrieren", "Zuerst mit 🗺+ die Spielkarte übernehmen.")
            return
        cfg["map_images"][cfg.get("planet", "Calypso")]["cal"] = []
        mstate["cal_mode"] = True
        set_status("Kalibrieren: Punkt 1 auf dem Kartenbild anklicken (z. B. deine Position)")
        map_redraw()

    def draw_cal_view(cv, w, h):
        img = map_img_load()
        if img is None:
            mstate["cal_mode"] = False
            return
        sub = max(1, math.ceil(max(img.width() / max(w, 1), img.height() / max(h, 1))))
        view = img.subsample(sub) if sub > 1 else img
        mapimg["view"] = view
        mapimg["cal_sub"] = sub
        cv.create_image(0, 0, image=view, anchor="nw")
        n = len(map_img_cfg().get("cal", []))
        cv.create_text(10, h - 14, anchor="w", fill="#ffd24a", font=("Segoe UI Semibold", 10),
                       text=f"Kalibrieren: Punkt {n + 1} von 2 anklicken · Esc = abbrechen")
        for px, py, _wx, _wy in map_img_cfg().get("cal", []):
            cv.create_oval(px / sub - 5, py / sub - 5, px / sub + 5, py / sub + 5, outline="#ffd24a", width=2)

    def map_cal_click(e):
        sub = mapimg.get("cal_sub", 1)
        px, py = e.x * sub, e.y * sub
        p = mstate["pos"]
        dv = f"{p['x']:.0f}, {p['y']:.0f}" if p and not map_img_cfg().get("cal") else ""
        ans = simpledialog.askstring("Koordinaten", "Welche Koordinaten hat dieser Punkt? (X, Y)\n"
                                     "Vorgabe = deine aktuelle Position", initialvalue=dv,
                                     parent=mstate["map"]["win"])
        if not ans:
            return
        nums = re.findall(r"-?\d+(?:\.\d+)?", ans)
        if len(nums) < 2:
            return
        mc = map_img_cfg()
        if mc.get("cal") and math.hypot(float(nums[0]) - mc["cal"][0][2], float(nums[1]) - mc["cal"][0][3]) < 20:
            messagebox.showinfo("Kalibrieren", "Der 2. Punkt braucht andere Koordinaten als der erste (mind. 20 m "
                                "entfernt) – z. B. einen Teleporter oder eine Stelle, deren Koordinaten du kennst.",
                                parent=mstate["map"]["win"])
            return
        mc.setdefault("cal", []).append([px, py, float(nums[0]), float(nums[1])])
        if len(mc["cal"]) >= 2:
            if map_transform(mc["cal"]):
                mstate["cal_mode"] = False
                set_status("Karte kalibriert – Funde, Spur und Position liegen jetzt auf der Spielkarte")
                save_config(cfg)
                map_fit(center_on_pos=True)
                return
            mc["cal"] = mc["cal"][:1]
            messagebox.showinfo("Kalibrieren", "Der 2. Punkt liegt zu nah am ersten – bitte weiter entfernt klicken.")
        else:
            set_status("Punkt 2 anklicken – möglichst weit vom ersten entfernt (z. B. ein Teleporter)")
        save_config(cfg)
        map_redraw()

    def start_area_draw():
        open_map()
        mstate["drawing"] = []
        set_status("Gebiet zeichnen: in der Karte Eckpunkte anklicken, Rechtsklick = fertig, Esc = abbrechen")
        m = mstate.get("map")
        if m:
            m["fol"].set(False)
            m["info"].config(text="✎ Eckpunkte anklicken · Rechtsklick = fertig · Esc = abbrechen", fg=ACC)
            map_redraw()

    def finish_area_draw(cancel=False):
        pts = mstate.get("drawing")
        mstate["drawing"] = None
        if not cancel and pts and len(pts) >= 3:
            cfg["mine_area"] = [[round(x), round(y)] for x, y in pts]
            save_config(cfg)
            set_status(f"Gebiet gespeichert: {len(pts)} Ecken, {poly_area(pts) / 1e6:.2f} km² – jetzt „Route planen“")
            mui.setdefault("rmode", tk.StringVar()).set("Gebiet effizient abminen")
            cfg["route_mode"] = "Gebiet effizient abminen"
            mstate["tab"] = "route"
            show_page("mining")
        elif not cancel:
            set_status("Gebiet braucht mindestens 3 Ecken.")
        map_redraw()

    def open_map():
        if mstate["map"] and mstate["map"]["win"].winfo_exists():
            mstate["map"]["win"].lift()
            return
        win = tk.Toplevel(root)
        win.title("Mining-Karte")
        win.configure(bg="#0b0d10")
        win.geometry(cfg.get("map_geometry", "560x560+60+60"))
        win.attributes("-topmost", bool(cfg.get("map_topmost", True)))
        try:
            win.attributes("-alpha", float(cfg.get("map_alpha", 0.92)))
        except tk.TclError:
            pass
        top = tk.Frame(win, bg="#0b0d10")
        top.pack(fill="x")
        flt = tk.StringVar(value="alle Ressourcen")
        drops, claims = mine_load(with_pos_only=True)
        fcb = ttk.Combobox(top, textvariable=flt, width=18, state="readonly",
                           values=["alle Ressourcen"] + sorted({c["resource"] for c in claims if c["resource"]}))
        fcb.pack(side="left", padx=4, pady=3)
        only_s = tk.BooleanVar(value=False)
        tk.Checkbutton(top, text="nur Session", variable=only_s, bg="#0b0d10", fg=DIM, selectcolor=CARD2,
                       activebackground="#0b0d10", command=lambda: map_redraw()).pack(side="left")
        fol = tk.BooleanVar(value=bool(cfg.get("map_follow", True)))
        trk = tk.BooleanVar(value=bool(cfg.get("map_track", True)))
        fsh = tk.BooleanVar(value=bool(cfg.get("map_fish", True)))
        for t_, v_, k_ in (("folgen", fol, "map_follow"), ("Spur", trk, "map_track"), ("Fänge", fsh, "map_fish")):
            tk.Checkbutton(top, text=t_, variable=v_, bg="#0b0d10", fg=DIM, selectcolor=CARD2,
                           activebackground="#0b0d10",
                           command=lambda v_=v_, k_=k_: (cfg.__setitem__(k_, v_.get()), map_redraw())).pack(side="left")
        a = tk.Scale(top, from_=0.3, to=1.0, resolution=0.05, orient="horizontal", length=80, showvalue=False,
                     bg="#0b0d10", highlightthickness=0, troughcolor=CARD2,
                     command=lambda v: (win.attributes("-alpha", float(v)), cfg.__setitem__("map_alpha", float(v))))
        a.set(float(cfg.get("map_alpha", 0.92)))
        a.pack(side="right", padx=4)
        tk.Label(top, text="⌖", bg="#0b0d10", fg=BLUE, cursor="hand2", font=("Segoe UI", 12)).pack(side="right")
        top.winfo_children()[-1].bind("<Button-1>", lambda e: map_fit(center_on_pos=True))
        bgv = tk.BooleanVar(value=bool(cfg.get("map_bg", True)))
        tk.Checkbutton(top, text="Karte", variable=bgv, bg="#0b0d10", fg=DIM, selectcolor=CARD2,
                       activebackground="#0b0d10",
                       command=lambda: (cfg.__setitem__("map_bg", bgv.get()), map_redraw())).pack(side="right")
        for t_, fn_ in (("📍", lambda: start_map_cal()), ("🗺+", lambda: capture_game_map()),
                        ("🌐", lambda: ripcraze_map()),
                        ("−", lambda: radar_scale(1 / 1.1)), ("+", lambda: radar_scale(1.1)),
                        ("📡", lambda: pick_region("radar_region", "Radar"))):
            l_ = tk.Label(top, text=t_, bg="#0b0d10", fg=BLUE, cursor="hand2", font=("Segoe UI", 10))
            l_.pack(side="right", padx=3)
            l_.bind("<Button-1>", lambda e, f_=fn_: f_())
        cv = tk.Canvas(win, bg="#0e1116", highlightthickness=0)
        cv.pack(fill="both", expand=True)
        info = tk.Label(win, text="Mausrad = Zoom · Ziehen = Verschieben · ⌖ = zur Position", bg="#0b0d10",
                        fg=DIM, font=("Segoe UI", 8), anchor="w")
        info.pack(fill="x")
        m = {"win": win, "cv": cv, "flt": flt, "only": only_s, "info": info, "cx": 0.0, "cy": 0.0, "scale": 0.2,
             "drag": None, "fitted": False, "fol": fol}
        if not mstate["track"]:    # Spur der laufenden Session aus der Datenbank holen
            prev = None
            for x_, y_ in track_load(session_key()):
                if prev and math.hypot(x_ - prev[0], y_ - prev[1]) > 1500:
                    mstate["track"].append(None)
                mstate["track"].append((x_, y_))
                prev = (x_, y_)
        mstate["map"] = m
        fcb.bind("<<ComboboxSelected>>", lambda e: map_redraw())

        def wheel(e):
            f = 1.25 if e.delta > 0 else 0.8
            wx, wy = map_to_world(e.x, e.y)
            tr_ = map_bg_transform()
            if tr_ and cfg.get("map_bg", True):      # mit Kartenbild: feste Zoomstufen (scharfes Bild)
                a_ = abs(tr_[0])
                cur = m["scale"] * a_
                i_ = min(range(len(BG_LEVELS)), key=lambda k: abs(BG_LEVELS[k] - cur))
                i_ = max(0, min(len(BG_LEVELS) - 1, i_ + (1 if e.delta > 0 else -1)))
                m["scale"] = BG_LEVELS[i_] / a_
            else:
                m["scale"] = min(20.0, max(0.002, m["scale"] * f))
            sx, sy = map_to_screen(wx, wy)
            m["cx"] += (sx - e.x) / m["scale"]
            m["cy"] -= (sy - e.y) / m["scale"]
            map_redraw()

        def press(e):
            if mstate.get("cal_mode"):
                map_cal_click(e)
                return
            if mstate.get("drawing") is not None:
                mstate["drawing"].append(map_to_world(e.x, e.y))
                map_redraw()
                return
            m["drag"] = (e.x, e.y, m["cx"], m["cy"])
            fol.set(False)      # selbst verschieben = nicht mehr folgen

        def move(e):
            if m["drag"]:
                x0, y0, cx, cy = m["drag"]
                m["cx"] = cx - (e.x - x0) / m["scale"]
                m["cy"] = cy + (e.y - y0) / m["scale"]
                map_redraw()

        def hover(e):
            wx, wy = map_to_world(e.x, e.y)
            best = None
            for c in m.get("claims", []):
                sx, sy = map_to_screen(c["x"], c["y"])
                d = math.hypot(sx - e.x, sy - e.y)
                if d < 9 and (best is None or d < best[0]):
                    best = (d, c)
            fb = None
            for fx_, fy_, ts_, sp, qt, val, gm in m.get("fish", []):
                d_ = math.hypot(fx_ - e.x, fy_ - e.y)
                if d_ < 8 and (fb is None or d_ < fb[0]):
                    fb = (d_, ts_, sp, qt, val, gm)
            if fb and (not best or fb[0] < best[0]):
                info.config(text=f"🎣 {fb[1][5:16]}  {fb[2]} ×{fb[3]:g}  {fb[4]:.2f} PED"
                                 + (f"  · Spielzeit {fmt_gmin(fb[5])}" if fb[5] is not None else ""), fg=FG)
            elif best:
                c = best[1]
                info.config(text=f"{c['ts'][5:16]}  {c['resource']}  {c['tt']:.2f} PED  {c['amount']:g} Stk"
                                 + (f"  {c['size']}" if c["size"] else "") + (f"  Tiefe {c['depth']:g}" if c["depth"] else "")
                                 + f"  ({c['x']:.0f}, {c['y']:.0f})", fg=FG)
            else:
                info.config(text=f"{wx:.0f}, {wy:.0f}", fg=DIM)

        cv.bind("<MouseWheel>", wheel)
        cv.bind("<ButtonPress-1>", press)
        cv.bind("<B1-Motion>", move)
        cv.bind("<ButtonRelease-1>", lambda e: m.__setitem__("drag", None))
        cv.bind("<Motion>", hover)
        cv.bind("<Configure>", lambda e: map_redraw())
        cv.bind("<Button-3>", lambda e: finish_area_draw() if mstate.get("drawing") is not None else None)
        win.bind("<Escape>", lambda e: (finish_area_draw(cancel=True) if mstate.get("drawing") is not None else None,
                                        mstate.__setitem__("cal_mode", False), map_redraw()))

        def close():
            cfg["map_geometry"] = win.geometry()
            save_config(cfg)
            mstate["map"] = None
            win.destroy()
        win.protocol("WM_DELETE_WINDOW", close)
        root.after(80, lambda: map_fit())

    def map_to_screen(x, y):
        m = mstate["map"]
        w, h = m["cv"].winfo_width(), m["cv"].winfo_height()
        return w / 2 + (x - m["cx"]) * m["scale"], h / 2 - (y - m["cy"]) * m["scale"]

    def map_to_world(sx, sy):
        m = mstate["map"]
        w, h = m["cv"].winfo_width(), m["cv"].winfo_height()
        return m["cx"] + (sx - w / 2) / m["scale"], m["cy"] - (sy - h / 2) / m["scale"]

    def map_fit(center_on_pos=False):
        m = mstate["map"]
        if not m:
            return
        drops, claims = mine_load(with_pos_only=True)
        pts = [(d["x"], d["y"]) for d in drops] + [(c["x"], c["y"]) for c in claims] + \
              [(p["x"], p["y"]) for p in mstate["route"]]
        p = mstate["pos"]
        if p:
            pts.append((p["x"], p["y"]))
        if center_on_pos and p:
            m["cx"], m["cy"] = p["x"], p["y"]
            m["scale"] = max(m["scale"], 0.3)
        elif pts:
            xs, ys = [a for a, _ in pts], [b for _, b in pts]
            m["cx"], m["cy"] = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
            span = max(max(xs) - min(xs), max(ys) - min(ys), 300)
            m["scale"] = min(m["cv"].winfo_width(), m["cv"].winfo_height()) * 0.85 / span
        map_redraw()

    def map_redraw(no_request=False):
        m = mstate.get("map")
        if not m:
            return
        try:
            if not m["win"].winfo_exists():
                mstate["map"] = None
                return
        except tk.TclError:
            mstate["map"] = None
            return
        cv = m["cv"]
        cv.delete("all")
        w, h = cv.winfo_width(), cv.winfo_height()
        p_ = mstate["pos"]
        if p_ and m["fol"].get() and not m["drag"]:
            m["cx"], m["cy"] = p_["x"], p_["y"]
        if mstate.get("cal_mode"):
            draw_cal_view(cv, w, h)
            return
        draw_map_bg(cv, w, h)
        draw_radar_bg(cv, w, h)
        if not no_request:
            radar_render_request(w, h)
        # Gitter: Abstand passend zum Zoom
        step = 100
        for st_ in (100, 250, 500, 1000, 2500, 5000, 10000):
            if st_ * m["scale"] >= 60:
                step = st_
                break
        else:
            step = 10000
        x0, y1 = map_to_world(0, 0)
        x1, y0 = map_to_world(w, h)
        gx = math.floor(x0 / step) * step
        while gx <= x1:
            sx, _ = map_to_screen(gx, 0)
            cv.create_line(sx, 0, sx, h, fill="#1a1f27")
            cv.create_text(sx + 2, h - 8, text=f"{gx:.0f}", fill="#3a4250", anchor="w", font=("Segoe UI", 7))
            gx += step
        gy = math.floor(y0 / step) * step
        while gy <= y1:
            _, sy = map_to_screen(0, gy)
            cv.create_line(0, sy, w, sy, fill="#1a1f27")
            cv.create_text(2, sy - 6, text=f"{gy:.0f}", fill="#3a4250", anchor="w", font=("Segoe UI", 7))
            gy += step
        sess = session_key() if m["only"].get() else None
        drops, claims = mine_load(sess, with_pos_only=True)
        f = m["flt"].get()
        if f and f != "alle Ressourcen":
            claims = [c for c in claims if c["resource"] == f]
        m["claims"] = claims
        for d in drops:
            if d["hit"]:
                continue
            sx, sy = map_to_screen(d["x"], d["y"])
            if -5 <= sx <= w + 5 and -5 <= sy <= h + 5:
                cv.create_oval(sx - 2, sy - 2, sx + 2, sy + 2, outline="#4a5160", fill="")
        for c in claims:
            sx, sy = map_to_screen(c["x"], c["y"])
            if not (-10 <= sx <= w + 10 and -10 <= sy <= h + 10):
                continue
            r = 3 + min(9, math.sqrt(max(0.0, c["tt"] or 0)) * 3)
            col = res_color(c["resource"])
            cv.create_oval(sx - r, sy - r, sx + r, sy + r, fill=col, outline="")
        # Abbau-Gebiet
        area = cfg.get("mine_area") or []
        if len(area) >= 3:
            ap = []
            for a_ in area + [area[0]]:
                ap += list(map_to_screen(*a_))
            cv.create_line(*ap, fill="#7bd88f", dash=(6, 4), width=2)
        dr_ = mstate.get("drawing")
        if dr_:
            ap = []
            for a_ in dr_:
                sx, sy = map_to_screen(*a_)
                ap += [sx, sy]
                cv.create_oval(sx - 3, sy - 3, sx + 3, sy + 3, fill="#7bd88f", outline="")
            if len(ap) >= 4:
                cv.create_line(*ap, fill="#7bd88f", width=2)
        # Laufspur
        if cfg.get("map_track", True) and mstate["track"]:
            seg = []
            for pt in mstate["track"][-6000:] + [None]:
                if pt is None:
                    if len(seg) >= 4:
                        cv.create_line(*seg, fill="#2f7fb8", width=2)
                    seg = []
                    continue
                sx, sy = map_to_screen(*pt)
                seg += [sx, sy]
        # Angel-Faenge
        m["fish"] = []
        if cfg.get("map_fish", True):
            con = fish_db()
            q_ = "SELECT ts,species,qty,value,x,y,game_min FROM fish_catches WHERE x IS NOT NULL"
            rows_ = con.execute(q_ + (" AND session=?" if sess else ""), (sess,) if sess else ()).fetchall()
            con.close()
            for ts_, sp, qt, val, fx, fy, gm in rows_:
                if sp in ("Baitfish", "Fish Scrap") or "Oil" in sp:
                    continue
                sx, sy = map_to_screen(fx, fy)
                if not (-10 <= sx <= w + 10 and -10 <= sy <= h + 10):
                    continue
                fd = FISH_DB.get(sp)
                rare = fd and fd["rarity"] <= 0.1
                rr = 6 if rare else 4
                cv.create_polygon(sx, sy - rr, sx + rr, sy, sx, sy + rr, sx - rr, sy,
                                  fill="#ffd24a" if rare else "#4dd0e1", outline="")
                m["fish"].append((sx, sy, ts_, sp, qt, val, gm))
        # Route
        r = mstate["route"]
        if r:
            pts = []
            p = mstate["pos"]
            if p:
                pts += list(map_to_screen(p["x"], p["y"]))
            for i, wp in enumerate(r[mstate["route_i"]:], start=mstate["route_i"]):
                pts += list(map_to_screen(wp["x"], wp["y"]))
            if len(pts) >= 4:
                cv.create_line(*pts, fill="#ffb347", dash=(4, 3), width=2)
            fr_px = float(cfg.get("finder_radius_m", 54)) * m["scale"]
            for i, wp in enumerate(r):
                sx, sy = map_to_screen(wp["x"], wp["y"])
                if not (-20 <= sx <= w + 20 and -20 <= sy <= h + 20):
                    continue
                done = i < mstate["route_i"]
                cur = i == mstate["route_i"]
                if 6 <= fr_px <= 400:      # Suchradius des Finders als Kreis
                    cv.create_oval(sx - fr_px, sy - fr_px, sx + fr_px, sy + fr_px,
                                   outline="#3a2f1c" if not done else "#1d2a1f")
                rr = 7 if (len(r) <= 60 or cur or m["scale"] > 0.4) else 3
                cv.create_oval(sx - rr, sy - rr, sx + rr, sy + rr, outline="#ffb347" if not done else "#4a5160",
                               width=3 if cur else 1, fill="#2a1f10" if cur else ("#203222" if done else ""))
                if rr == 7:
                    cv.create_text(sx, sy, text=str(i + 1), fill="#ffb347" if not done else "#4a5160",
                                   font=("Segoe UI", 7, "bold"))
        # eigene Position
        p = mstate["pos"]
        if p:
            sx, sy = map_to_screen(p["x"], p["y"])
            cv.create_polygon(sx, sy - 9, sx - 6, sy + 6, sx + 6, sy + 6, fill=BLUE, outline="white")
        # Legende
        y = 8
        seen = []
        for c in claims:
            if c["resource"] not in seen:
                seen.append(c["resource"])
        for res in seen[:10]:
            cv.create_oval(8, y, 16, y + 8, fill=res_color(res), outline="")
            cv.create_text(20, y + 4, text=res, fill="#c8ccd4", anchor="w", font=("Segoe UI", 8))
            y += 14
        if not claims and not drops:
            cv.create_text(w / 2, h / 2, fill=DIM, font=("Segoe UI", 9), justify="center",
                           text="Noch keine Funde mit Position.\nPosition einrichten unter MINING → Position & OCR,\n"
                                "dann werden Drops und Claims hier eingetragen.")

    def auto_find(reason="auto"):
        if mstate["finding"]:
            return
        mstate["finding"] = True
        mstate["find_t"] = time.time()
        p = mstate["pos"]
        near = (p["x"], p["y"]) if p else None
        if reason == "manual":
            set_status("Suche die Koordinaten-Anzeige auf dem Bildschirm …")

        def work():
            res = find_coord_region(ocr.find_lines(), near)
            q.put(("region_found", (res, reason)))
        threading.Thread(target=work, daemon=True).start()

    def game_active():
        try:
            return time.time() - os.path.getmtime(cfg["chat_log"]) < 180
        except OSError:
            return False

    def mining_tick():
        """Live-OCR fuer Position/Laufspur + automatisches Finden der Koordinaten-Anzeige."""
        if os.name == "nt" and cfg.get("ocr_live") and game_active() and not mstate["finding"]:
            need = not cfg.get("ocr_pos_region") or mstate["fails"] >= 8
            if need and time.time() - mstate["find_t"] >= 45:
                if mstate["fails"] >= 8:
                    mstate["fails"] = 0
                auto_find("auto")
        if cfg.get("ocr_live") and cfg.get("ocr_pos_region") and not mstate["live_busy"] \
                and time.time() - mstate["live_t"] >= float(cfg.get("ocr_interval", 2.0)):
            mstate["live_busy"] = True
            mstate["live_t"] = time.time()
            ocr_read_pos("live")
        if state.get("page") == "mining" and int(time.time()) % 5 == 0:
            mining_pos_label()

    # ================================================================ ANGELN: Spielzeit + was beisst
    gclock = GameClock(cfg)
    fstate = {"clock_t": 0.0, "clock_busy": False, "ui": {}}

    def fish_planet():
        return cfg.get("fish_planet") or cfg.get("planet", "Calypso")

    def game_now():
        return gclock.now(fish_planet())

    def on_fish_event():
        lf = parser.last_fish
        if not lf:
            return
        ts, item, qty, est = lf
        g = game_now()
        fish_add(ts, session_key(), item, qty, est, fish_planet(), pos_now(), g, cfg.get("fish_water"))
        f = FISH_DB.get(item)
        if f and not f["allday"]:
            # seltene Fische mit Zeitfenster grenzen die Spielzeit ein
            if g is not None and not in_window(g, f["win"]):
                set_status(f"Hinweis: {item} beißt laut Daten nur {f['win_txt']} – die Spieluhr ist evtl. verstellt")
        if state.get("page") == "fishing":
            fishing_refresh()

    def clock_tick():
        reg = cfg.get("ocr_clock_region")
        if not reg or fstate["clock_busy"] or time.time() - fstate["clock_t"] < 30 or not game_active():
            return
        fstate["clock_busy"] = True
        fstate["clock_t"] = time.time()

        def work():
            txt = ocr.read(reg)
            m = re.search(r"(\d{1,2})\s*[:.]\s*(\d{2})", txt or "")
            q.put(("clock_ocr", (int(m.group(1)) * 60 + int(m.group(2))) if m and int(m.group(1)) < 24 else None))
        threading.Thread(target=work, daemon=True).start()

    def clock_event(gmin):
        fstate["clock_busy"] = False
        if gmin is not None:
            gclock.add_reading(fish_planet(), gmin)
            save_config(cfg)

    def fishing_refresh():
        if state.get("page") == "fishing":
            build_fishing(pages["fishing"])

    def build_fishing(parent):
        for w in parent.winfo_children():
            w.destroy()
        ui = fstate["ui"] = {}
        planet = fish_planet()
        g = game_now()
        c = card(parent)
        c.pack(fill="x")
        top = tk.Frame(c, bg=CARD)
        top.pack(fill="x", padx=12, pady=(10, 4))
        cap(top, "SPIELZEIT").pack(side="left")
        ui["clock"] = tk.Label(top, text=(fmt_gmin(g) + f"  ·  {day_part(g)}") if g is not None else "unbekannt",
                               bg=CARD, fg=BLUE if g is not None else DIM, font=("Segoe UI Black", 18))
        ui["clock"].pack(side="left", padx=12)
        cc = (cfg.get("game_clock") or {}).get(planet) or {}
        clbl(top, f"Tageslänge: {cc['day_len_min']:.0f} echte Min." if cc.get("day_len_min") else
             "Tageslänge noch unbekannt – 2× Spielzeit eintragen (mind. 3 Min. Abstand) oder Uhr-Bereich wählen",
             fg=DIM, font=("Segoe UI", 8)).pack(side="left", padx=8)
        f2 = tk.Frame(c, bg=CARD)
        f2.pack(fill="x", padx=12, pady=(0, 10))
        clbl(f2, "Planet", fg=DIM).pack(side="left")
        pv = tk.StringVar(value=planet)
        pcb = ttk.Combobox(f2, textvariable=pv, width=12, state="readonly",
                           values=["Calypso", "Next Island", "Rocktropia", "ARIS", "Setesh", "Secret Island", "Hell"])
        pcb.pack(side="left", padx=(4, 10))
        pcb.bind("<<ComboboxSelected>>", lambda e: (cfg.__setitem__("fish_planet", pv.get()), save_config(cfg),
                                                     fishing_refresh()))
        clbl(f2, "Gewässer", fg=DIM).pack(side="left")
        wv = tk.StringVar(value=cfg.get("fish_water") or "Alle")
        wcb = ttk.Combobox(f2, textvariable=wv, width=10, state="readonly", values=["Alle"] + WATERS)
        wcb.pack(side="left", padx=(4, 10))
        wcb.bind("<<ComboboxSelected>>", lambda e: (cfg.__setitem__("fish_water", wv.get()), save_config(cfg),
                                                     fishing_refresh()))
        clbl(f2, "Köder-Tiefe", fg=DIM).pack(side="left")
        de = entry(f2, 4, f"{cfg.get('lure_depth', '') or ''}")
        de.config(bg=CARD2)
        de.pack(side="left", padx=(4, 10))
        de.bind("<Return>", lambda e: (cfg.__setitem__("lure_depth", to_float(de.get(), 0) or None),
                                       save_config(cfg), fishing_refresh()))
        clbl(f2, "Spielzeit jetzt", fg=DIM).pack(side="left")
        te = entry(f2, 6, "")
        te.config(bg=CARD2)
        te.pack(side="left", padx=4)

        def set_time(_=None):
            m = re.match(r"^\s*(\d{1,2})\s*[:.]?\s*(\d{2})\s*$", te.get() or "")
            if not m or int(m.group(1)) > 23:
                messagebox.showinfo("Spielzeit", "Bitte als HH:MM eintragen, z. B. 21:30.")
                return
            dl = gclock.add_reading(fish_planet(), int(m.group(1)) * 60 + int(m.group(2)))
            save_config(cfg)
            set_status("Spielzeit gesetzt" + (f" – Tageslänge berechnet: {dl:.1f} echte Minuten" if dl else
                                               " – nach 3+ Minuten nochmal eintragen, dann läuft die Uhr von selbst"))
            fishing_refresh()
        te.bind("<Return>", set_time)
        flat_btn(f2, "Setzen", set_time, fg=BLUE, pady=3).pack(side="left", padx=4)
        flat_btn(f2, "Uhr-Bereich wählen (automatisch)", lambda: pick_region("ocr_clock_region", "Spieluhr"),
                 pady=3).pack(side="left", padx=8)
        # Zeit aus Faengen
        con = fish_db()
        recent = [r[0] for r in con.execute(
            "SELECT species FROM fish_catches WHERE ts >= ? ORDER BY id DESC LIMIT 40",
            (datetime.fromtimestamp(time.time() - 1800).strftime("%Y-%m-%d %H:%M:%S"),))]
        con.close()
        rng, used = infer_game_time(recent)
        if used:
            clbl(c, "Deine Fänge der letzten 30 Min. sagen: Spielzeit liegt bei "
                 + (", ".join(f"{fmt_gmin(a)}–{fmt_gmin(b)}" for a, b in rng) if rng else "– (Fänge widersprechen sich)"),
                 fg=ACC, font=("Segoe UI", 9)).pack(anchor="w", padx=12, pady=(0, 8))
        md = cfg.get("lure_depth")
        water = cfg.get("fish_water") or "Alle"
        body = tk.Frame(parent, bg=BG)
        body.pack(fill="both", expand=True, pady=(8, 0))
        body.columnconfigure(0, weight=3)
        body.columnconfigure(1, weight=2)
        lc = card(body)
        lc.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        cap(lc, "Beißt jetzt" + ("" if g is not None else " (Spielzeit unbekannt → nur Ganztags-Fische sicher)")
            ).pack(anchor="w", padx=12, pady=(10, 4))
        cols = ("Fisch", "Gewässer", "Zeit", "noch", "Tiefe", "Stärke", "Selten", "Markup")
        tv = ttk.Treeview(lc, columns=cols, show="headings", height=16)
        for c_, w in zip(cols, (190, 120, 90, 60, 50, 55, 55, 70)):
            tv.heading(c_, text=c_)
            tv.column(c_, width=w, anchor="w" if c_ in ("Fisch", "Gewässer", "Zeit") else "e")
        tv.tag_configure("rare", foreground=ACC)
        tv.pack(fill="both", expand=True, padx=12, pady=(0, 10))
        if g is not None:
            now_list = fish_now(g, planet, water, md)
        else:
            now_list = [(n, f) for n, f in FISH_DB.items() if f["allday"] and fish_matches(f, planet, water, md)]
        now_list.sort(key=lambda nf: (nf[1]["rarity"], -nf[1]["size"]))
        for name, f in now_list:
            left = "–" if f["allday"] or g is None else f"{minutes_until(g, f['win'][1]) / 60:.1f} h"
            mu, unit, src = led["prices"].resolve(name)
            tv.insert("", "end", tags=("rare",) if f["rarity"] <= 0.1 else (), values=(
                name, ", ".join(f["water"]), "ganztags" if f["allday"] else f["win_txt"], left, f["depth"],
                f["strength"], f"{f['rarity']:.2f}", f"{mu:.0f} %" if src != "Basis" else "–"))
        rc = card(body)
        rc.grid(row=0, column=1, sticky="nsew")
        cap(rc, "Kommt bald (nächste 4 Spielstunden)").pack(anchor="w", padx=12, pady=(10, 4))
        tv2 = ttk.Treeview(rc, columns=("Fisch", "ab", "in"), show="headings", height=7)
        for c_, w in zip(("Fisch", "ab", "in"), (190, 60, 70)):
            tv2.heading(c_, text=c_)
            tv2.column(c_, width=w, anchor="w")
        tv2.pack(fill="x", padx=12)
        if g is not None:
            soon = []
            for name, f in FISH_DB.items():
                if f["allday"] or not fish_matches(f, planet, water, md) or in_window(g, f["win"]):
                    continue
                dm = minutes_until(g, f["win"][0])
                if dm <= 240:
                    soon.append((dm, name, f))
            for dm, name, f in sorted(soon)[:20]:
                dl = (cc.get("day_len_min") or 0)
                real = f" (~{dm / 1440 * dl:.0f} min)" if dl else ""
                tv2.insert("", "end", values=(name, fmt_gmin(f["win"][0]), f"{dm / 60:.1f} h{real}"))
        cap(rc, "Deine Fänge (alle Zeiten)").pack(anchor="w", padx=12, pady=(10, 4))
        tv3 = ttk.Treeview(rc, columns=("Fisch", "Fänge", "Stk", "Wert", "zuletzt"), show="headings", height=8)
        for c_, w in zip(("Fisch", "Fänge", "Stk", "Wert", "zuletzt"), (170, 50, 50, 60, 95)):
            tv3.heading(c_, text=c_)
            tv3.column(c_, width=w, anchor="w" if c_ in ("Fisch", "zuletzt") else "e")
        tv3.pack(fill="both", expand=True, padx=12, pady=(0, 10))
        for sp, n, qty, val, last, gm in fish_stats():
            tv3.insert("", "end", values=(sp, n, f"{qty or 0:g}", f"{val or 0:.2f}", (last or "")[5:16]))
        clbl(parent, "Fischdaten (Zeitfenster, Gewässer, Mindest-Ködertiefe, Stärke, Seltenheit) laut Entropia Central "
                     "Fisch-Wiki. Die Spielzeit hängt vom Planeten und vom Längengrad ab – deshalb hier einstellen oder "
                     "per Bildschirm mitlesen lassen.", fg=DIM, font=("Segoe UI", 8), bg=BG).pack(anchor="w", pady=4)

    def fishing_tick():
        clock_tick()
        ui = fstate.get("ui") or {}
        if state.get("page") == "fishing" and ui.get("clock"):
            g = game_now()
            try:
                ui["clock"].config(text=(fmt_gmin(g) + f"  ·  {day_part(g)}") if g is not None else "unbekannt")
            except tk.TclError:
                pass
            if g is not None and int(g) % 30 == 0 and fstate.get("last_rebuild") != int(g):
                fstate["last_rebuild"] = int(g)   # Liste alle 30 Spielminuten neu
                fishing_refresh()

    # ================================================================ LOADOUTS (Seite)
    SLOT_GROUPS = {"Hunting": ["Waffe", "Amp", "Scope/Sight", "Heilung", "Rüstung (pro Treffer)", "Sonstiges"],
                   "Mining": ["Finder", "Finder-Amp", "Extraktor", "Sonstiges"],
                   "Fishing": ["Angelrute", "Blank", "Rolle (Reel)", "Schnur", "Lure/Köder", "Sonstiges"],
                   "Crafting": ["Sonstiges"]}
    SLOT_HINT = {"Waffe": "pro Schuss", "Amp": "pro Schuss", "Scope/Sight": "pro Schuss",
                 "Heilung": "pro Heilung", "Rüstung (pro Treffer)": "pro erlittenem Treffer",
                 "Finder": "pro Drop (nur Decay – Sonden rechnet der Tracker selbst: Erz 2, Enmatter 1)", "Finder-Amp": "pro Drop", "Extraktor": "pro Abbau (jede Ausbeute aus einem Claim) – nicht pro Drop",
                 "Angelrute": "pro Wurf (Decay + Spool Cells)", "Blank": "pro Wurf", "Rolle (Reel)": "pro Wurf",
                 "Schnur": "pro Wurf",
                 "Lure/Köder": "pro Wurf/Fang", "Sonstiges": "pro Aktion (z. B. Sonde 0.05 PED)"}
    lstate = {"sel": None, "dirty": False, "rows": [], "orig": None}

    def item_max_tt(name):
        mt = gear_max_tt(name)
        if mt:
            return mt
        for cats in NexusDB.SLOT_CATS.values():
            for c_ in cats:
                for row in (getattr(nexus, "cats", {}) or {}).get(c_) or []:
                    try:
                        if (row.get("Name") or "") == name:
                            v = ((row.get("Properties") or {}).get("Economy") or {}).get("MaxTT")
                            return float(v) if v else None
                    except AttributeError:
                        continue
        return None

    def suggest_mu(name):
        """MU fuer ein Ausruestungsteil: eigener Kauf > Nexus-Markup ((L)) > 100 %."""
        try:   # letzter eigener Kauf dieses Items als Vorschlag (gilt nur fuer dieses Loadout-Item)
            con_ = purchases_db()
            r_ = con_.execute("SELECT price, tt FROM purchases WHERE lower(item)=lower(?) AND tt>0 "
                              "ORDER BY ts DESC LIMIT 1", (name,)).fetchone()
            con_.close()
            if r_:
                return round(r_[0] / r_[1] * 100, 1), "aus deinem letzten Kauf"
        except sqlite3.Error:
            pass
        known = (cfg.get("item_mu") or {}).get(name)
        if known:
            return known, "aus deinem Kauf berechnet"
        if "(L)" in name:
            mu, _u, src = led["prices"].resolve(name)
            if src.startswith("Nexus") and mu > 100:
                return round(mu, 1), "Nexus-Marktpreis"
            return 100.0, "(L)-Item: MU unbekannt – trag ihn ein, wenn du ihn kennst"
        return 100.0, ""

    def handle_purchase(item, price, silent=False, ts=None):
        """Kauf einzeln erfassen (mit Preis, TT und MU). Der MU gilt nur fuer DIESEN Kauf - er wird nicht
        automatisch auf alle Items gleichen Namens oder alle Loadouts uebertragen (Inventar → Käufe)."""
        mt = item_max_tt(item)
        ts = ts or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        purchase_add(ts, item, price, mt)
        if not silent:
            mu = f"{price / mt * 100:.1f} % MU" if mt else "TT unbekannt"
            toast("Kauf", ts[11:19], f"{price:.2f} PED", item,
                  [("MU", mu), ("Ändern / ins Loadout", "Inventar → Käufe")], ACC)

    def scan_purchases():
        """Einmalig: alte Kaeufe aus dem chat.log lesen, um den Kauf-MU der Ausruestung zu kennen."""
        found = []
        try:
            with open(cfg["chat_log"], "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if "You have bought the item:" in line:
                        m = re.search(r"You have bought the item: (.+?)\. ([\d.]+) PED has been withdrawn", line)
                        if m:
                            found.append((m.group(1).strip(), float(m.group(2)), line[:19]))
        except OSError:
            pass
        q.put(("purchase_hist", found))

    def build_loadouts(parent):
        for w in parent.winfo_children():
            w.destroy()
        lstate["rows"] = []
        parent.columnconfigure(0, weight=0)
        parent.columnconfigure(1, weight=1)
        parent.rowconfigure(0, weight=1)
        # ---- linke Spalte: Liste
        left = card(parent)
        left.grid(row=0, column=0, sticky="nsw", padx=(0, 10))
        hdr = tk.Frame(left, bg=CARD)
        hdr.pack(fill="x", padx=12, pady=(10, 6))
        cap(hdr, "DEINE LOADOUTS").pack(side="left")
        flat_btn(hdr, "+ Neu", lambda: lo_select(None, new_mode=mode_var.get()), fg=BLUE, bold=True,
                 pady=2, padx=8).pack(side="right")
        lst = tk.Frame(left, bg=CARD, width=250)
        lst.pack(fill="both", expand=True, padx=8, pady=(0, 10))
        active = lo_var.get()
        if not loadouts:
            clbl(lst, "Noch keine Loadouts.\n„+ Neu“ klicken.", fg=DIM, justify="left").pack(anchor="w", padx=6, pady=6)
        for mode_ in MODES:
            names = sorted(n for n, lo in loadouts.items() if lo.get("mode", "Hunting") == mode_)
            if not names:
                continue
            clbl(lst, mode_.upper(), fg=DIM, font=("Segoe UI Semibold", 8)).pack(anchor="w", padx=6, pady=(8, 2))
            for n in names:
                act, heal, armor = loadout_costs(loadouts[n])
                sel = n == lstate["sel"]
                bgc = "#22262d" if sel else CARD2
                cf = tk.Frame(lst, bg=bgc, highlightthickness=1,
                              highlightbackground=BLUE if n == active else LINE, cursor="hand2", width=230)
                cf.pack(fill="x", pady=2)
                l1 = tk.Label(cf, text=("● " if n == active else "") + n, bg=bgc, fg=FG,
                              font=("Segoe UI Semibold", 9), anchor="w", wraplength=220, justify="left")
                l1.pack(fill="x", padx=8, pady=(5, 0))
                l2 = tk.Label(cf, text=f"{act * 100:.3f} PEC/Aktion" + ("  ·  aktiv" if n == active else ""),
                              bg=bgc, fg=BLUE if n == active else DIM, font=("Segoe UI", 8), anchor="w")
                l2.pack(fill="x", padx=8, pady=(0, 5))
                for w_ in (cf, l1, l2):
                    w_.bind("<Button-1>", lambda e, n_=n: lo_select(n_))
        # ---- rechte Spalte: Editor
        right = tk.Frame(parent, bg=BG)
        right.grid(row=0, column=1, sticky="nsew")
        lstate["right"] = right
        lo_editor(right)

    def lo_select(name, new_mode=None):
        if lstate["dirty"] and not messagebox.askyesno("Loadout", "Ungespeicherte Änderungen verwerfen?"):
            return
        lstate["sel"] = name
        lstate["new_mode"] = new_mode
        lstate["dirty"] = False
        build_loadouts(pages["loadouts"])

    def lo_editor(right):
        for w in right.winfo_children():
            w.destroy()
        name = lstate["sel"]
        lo = loadouts.get(name) if name else None
        mode_ = (lo or {}).get("mode") or lstate.get("new_mode") or mode_var.get()
        lstate["orig"] = name
        top = card(right)
        top.pack(fill="x")
        tf = tk.Frame(top, bg=CARD)
        tf.pack(fill="x", padx=14, pady=(12, 4))
        cap(tf, "NAME").pack(side="left")
        ne = tk.Entry(tf, bg=CARD2, fg=FG, insertbackground=FG, relief="flat", font=("Segoe UI Semibold", 12),
                      width=30)
        ne.insert(0, name or "")
        ne.pack(side="left", padx=10, ipady=3)
        cap(tf, "MODUS").pack(side="left", padx=(10, 0))
        mv = tk.StringVar(value=mode_)
        mcb = ttk.Combobox(tf, textvariable=mv, values=MODES, width=10, state="readonly")
        mcb.pack(side="left", padx=8)
        lstate["name_e"], lstate["mode_v"] = ne, mv
        dirty_l = clbl(tf, "", fg=ACC, font=("Segoe UI", 8))
        dirty_l.pack(side="right")
        lstate["dirty_l"] = dirty_l
        ne.bind("<KeyRelease>", lambda e: lo_mark_dirty())

        def mode_changed(_=None):
            cur = lo_collect()
            lstate["new_mode"] = mv.get()
            lo_mark_dirty()
            lo_draw_rows(rows_f, mv.get(), cur)
            lo_recalc()
        mcb.bind("<<ComboboxSelected>>", mode_changed)
        clbl(top, "Pro Slot ein Item. Namen tippen + Enter (oder 🔍) sucht in Entropia Nexus und übernimmt Decay und "
                  "Ammo automatisch. Werte kannst du jederzeit überschreiben.", fg=DIM,
             font=("Segoe UI", 8)).pack(anchor="w", padx=14, pady=(0, 10))
        rc = card(right)
        rc.pack(fill="x", pady=(10, 0))
        head = tk.Frame(rc, bg=CARD)
        head.pack(fill="x", padx=14, pady=(10, 2))
        for t, w in (("SLOT", 16), ("ITEM", 36), ("DECAY PEC", 10), ("MU %", 7), ("AMMO", 8), ("EXTRA PED", 10),
                     ("PEC/NUTZUNG", 12)):
            tk.Label(head, text=t, bg=CARD, fg=DIM, font=("Segoe UI Semibold", 8), width=w, anchor="w").pack(side="left")
        rows_f = tk.Frame(rc, bg=CARD)
        rows_f.pack(fill="x", padx=14, pady=(0, 10))
        lstate["rows_f"] = rows_f
        lo_draw_rows(rows_f, mode_, (lo or {}).get("items", []))
        # Zusammenfassung
        sc = card(right)
        sc.pack(fill="x", pady=(10, 0))
        lstate["sum_big"] = tk.Label(sc, text="", bg=CARD, fg=BLUE, font=("Segoe UI Black", 18), anchor="w")
        lstate["sum_big"].pack(fill="x", padx=14, pady=(10, 0))
        lstate["sum_l"] = clbl(sc, "", fg=FG, font=("Segoe UI", 9), justify="left")
        lstate["sum_l"].pack(fill="x", padx=14, pady=(0, 10))
        bf = tk.Frame(right, bg=BG)
        bf.pack(fill="x", pady=10)
        flat_btn(bf, "💾 Speichern", lambda: lo_save(False), fg=BLUE, bold=True).pack(side="left")
        flat_btn(bf, "✔ Speichern & benutzen", lambda: lo_save(True), fg=GOOD, bold=True).pack(side="left", padx=8)
        if name:
            flat_btn(bf, "⧉ Duplizieren", lo_duplicate).pack(side="left")
            flat_btn(bf, "🗑 Löschen", lo_delete, fg=BAD).pack(side="right")
        lo_recalc()
        lstate["dirty"] = False
        dirty_l.config(text="")

    def lo_mark_dirty():
        lstate["dirty"] = True
        try:
            lstate["dirty_l"].config(text="● nicht gespeichert")
        except (tk.TclError, KeyError):
            pass

    def lo_draw_rows(rows_f, mode_, items):
        for w in rows_f.winfo_children():
            w.destroy()
        lstate["rows"] = []
        slots = list(SLOT_GROUPS.get(mode_, ["Sonstiges"]))
        pending = list(items)
        layout = []
        for sl in slots:
            it = next((i for i in pending if i.get("slot") == sl), None)
            if it:
                pending.remove(it)
            layout.append((sl, it))
        for it in pending:                  # weitere Items (z. B. zweites "Sonstiges")
            layout.append((it.get("slot", "Sonstiges"), it))
        for sl, it in layout:
            lo_add_row(rows_f, sl, it)
        add = tk.Label(rows_f, text="+ weiteres Item", bg=CARD, fg=BLUE, cursor="hand2", font=("Segoe UI", 8))
        add.pack(anchor="w", pady=(6, 0))
        add.bind("<Button-1>", lambda e: (add.destroy(), lo_add_row(rows_f, "Sonstiges", None),
                                          lo_draw_add(rows_f)))

    def lo_draw_add(rows_f):
        add = tk.Label(rows_f, text="+ weiteres Item", bg=CARD, fg=BLUE, cursor="hand2", font=("Segoe UI", 8))
        add.pack(anchor="w", pady=(6, 0))
        add.bind("<Button-1>", lambda e: (add.destroy(), lo_add_row(rows_f, "Sonstiges", None), lo_draw_add(rows_f)))

    def lo_add_row(rows_f, slot, it):
        wrap = tk.Frame(rows_f, bg=CARD)
        wrap.pack(fill="x", pady=2)
        row = tk.Frame(wrap, bg=CARD)
        row.pack(fill="x")
        sv = tk.StringVar(value=slot)
        scb = ttk.Combobox(row, textvariable=sv, values=list(SLOTS), width=14, state="readonly")
        scb.pack(side="left", padx=(0, 6))

        def mk(w, val):
            e = tk.Entry(row, bg=CARD2, fg=FG, insertbackground=FG, relief="flat", width=w, font=("Segoe UI", 9))
            e.insert(0, val)
            e.pack(side="left", padx=(0, 6), ipady=3)
            return e
        it = it or {}
        ne = mk(34, it.get("name", ""))
        de = mk(9, f"{float(it.get('decay_pec', 0) or 0):g}")
        me = mk(6, f"{float(it.get('mu_pct', 100) or 100):g}")
        ae = mk(7, f"{float(it.get('ammo_burn', 0) or 0):g}")
        xe = mk(9, f"{float(it.get('extra_ped', 0) or 0):g}")
        cl = tk.Label(row, text="", bg=CARD, fg=ACC, font=("Consolas", 9), width=10, anchor="e")
        cl.pack(side="left", padx=(0, 6))
        sb = tk.Label(row, text="🔍", bg=CARD, fg=BLUE, cursor="hand2")
        sb.pack(side="left", padx=2)
        xb = tk.Label(row, text="✕", bg=CARD, fg=DIM, cursor="hand2")
        xb.pack(side="left", padx=4)
        hint = tk.Label(wrap, text=SLOT_HINT.get(slot, ""), bg=CARD, fg="#4a5160", font=("Segoe UI", 7), anchor="w")
        hint.pack(fill="x", padx=(118, 0))
        drop = tk.Frame(wrap, bg=CARD)
        drop.pack(fill="x")
        r = {"wrap": wrap, "slot": sv, "name": ne, "decay": de, "mu": me, "ammo": ae, "extra": xe, "cost": cl,
             "drop": drop, "hint": hint}
        lstate["rows"].append(r)

        def changed(_=None):
            lo_mark_dirty()
            lo_recalc()
        for e in (de, me, ae, xe):
            e.bind("<KeyRelease>", changed)
        ne.bind("<KeyRelease>", lambda e: lo_mark_dirty() if e.keysym not in ("Return", "Down") else None)
        ne.bind("<Return>", lambda e: lo_search(r))
        sb.bind("<Button-1>", lambda e: lo_search(r))
        scb.bind("<<ComboboxSelected>>", lambda e: (hint.config(text=SLOT_HINT.get(sv.get(), "")), changed()))

        def clear(_=None):
            for e, v in ((ne, ""), (de, "0"), (me, "100"), (ae, "0"), (xe, "0")):
                e.delete(0, "end")
                e.insert(0, v)
            changed()
        xb.bind("<Button-1>", clear)

    def lo_search(r):
        text = (r["name"].get() or "").strip()
        slot = r["slot"].get()
        drop = r["drop"]
        for w in drop.winfo_children():
            w.destroy()
        if len(text) < 2:
            clbl(drop, "mind. 2 Buchstaben eingeben", fg=DIM, font=("Segoe UI", 8)).pack(anchor="w", padx=118)
            return
        info = clbl(drop, "suche …", fg=DIM, font=("Segoe UI", 8))
        info.pack(anchor="w", padx=118)
        cat = SLOTS.get(slot)

        def worker():
            found = []
            try:
                found = nexus.search(slot, text)
                for x in found:
                    x["_src"] = "Nexus"
            except Exception:
                found = []
            if not found and slot in FISH_GEAR_CAT:
                found = fish_gear_search(slot, text)
            if not found and cat:
                try:
                    found = db.search(cat, text)
                    for x in found:
                        x["_src"] = "Central"
                except Exception:
                    found = db.cached_search(cat, text) if cat else []
            root.after(0, lambda: show(found))

        def show(found):
            try:
                for w in drop.winfo_children():
                    w.destroy()
            except tk.TclError:
                return
            if not found:
                clbl(drop, "nichts gefunden – Werte bitte von Hand eintragen", fg=DIM,
                     font=("Segoe UI", 8)).pack(anchor="w", padx=118)
                return
            box = tk.Frame(drop, bg=CARD2, highlightthickness=1, highlightbackground=LINE)
            box.pack(anchor="w", padx=118, pady=(2, 4))
            for x in found[:8]:
                d, a = ItemDB.extract_costs(x)
                cost = ((d or 0) + (a or 0) / 100)
                t_ = (f"{ItemDB.name_of(x)}   ·   Decay {d if d is not None else '?'} PEC · Ammo "
                      f"{a if a is not None else '?'}  →  {cost:.4f} PEC   [{x.get('_src', '')}]")
                l_ = tk.Label(box, text=t_, bg=CARD2, fg=FG, anchor="w", cursor="hand2", font=("Segoe UI", 8),
                              padx=8, pady=3)
                l_.pack(fill="x")
                l_.bind("<Enter>", lambda e, w_=l_: w_.config(bg="#2a2f38"))
                l_.bind("<Leave>", lambda e, w_=l_: w_.config(bg=CARD2))
                l_.bind("<Button-1>", lambda e, x_=x: pick(x_))
            more = f"{len(found)} Treffer" + (" – Suche genauer eingeben" if len(found) > 8 else "")
            clbl(box, more, fg=DIM, font=("Segoe UI", 7), bg=CARD2).pack(anchor="w", padx=8, pady=(0, 3))

        def pick(x):
            def w2():
                full = x
                if x.get("_src") == "Central" and cat and not x.get("_cached"):
                    try:
                        full = db.detail(cat, x)
                        db._cache_put(cat, full)
                    except Exception:
                        full = x
                root.after(0, lambda: done(full))

            def done(full):
                d, a = ItemDB.extract_costs(full)
                extra = None
                if slot == "Finder" and a:
                    # Finder verbrauchen Survey Probes - die rechnet der Tracker je Suchart selbst (Erz 2 / Enmatter 1)
                    extra, a = 0.0, 0
                    for o in lstate["rows"]:       # separate Sonden-Zeile dann leeren (sonst doppelt)
                        try:
                            if o is not r and "probe" in (o["name"].get() or "").lower():
                                for e, v in ((o["name"], ""), (o["extra"], "0")):
                                    e.delete(0, "end")
                                    e.insert(0, v)
                        except tk.TclError:
                            pass
                for e, v in ((r["name"], ItemDB.name_of(full)), (r["decay"], f"{d or 0:g}"), (r["ammo"], f"{a or 0:g}")):
                    e.delete(0, "end")
                    e.insert(0, v)
                if extra is not None:
                    r["extra"].delete(0, "end")
                    r["extra"].insert(0, f"{extra:g}")
                mu_ = suggest_mu(ItemDB.name_of(full))
                r["mu"].delete(0, "end")
                r["mu"].insert(0, f"{mu_[0]:g}")
                if mu_[1]:
                    clbl(drop, f"MU {mu_[0]:g} % – {mu_[1]}", fg=DIM, font=("Segoe UI", 8)).pack(anchor="w", padx=118)
                for w in drop.winfo_children():
                    w.destroy()
                if d is None:
                    clbl(drop, "Decay nicht gefunden – bitte prüfen", fg=ACC, font=("Segoe UI", 8)).pack(anchor="w",
                                                                                                         padx=118)
                lo_mark_dirty()
                lo_recalc()
            threading.Thread(target=w2, daemon=True).start()
        threading.Thread(target=worker, daemon=True).start()

    def lo_collect():
        items = []
        for r in lstate["rows"]:
            try:
                n = (r["name"].get() or "").strip()
                it = {"slot": r["slot"].get(), "name": n, "decay_pec": to_float(r["decay"].get(), 0),
                      "mu_pct": to_float(r["mu"].get(), 100) or 100,
                      "ammo_burn": to_float(r["ammo"].get(), 0), "extra_ped": to_float(r["extra"].get(), 0)}
            except tk.TclError:
                continue
            if n or item_cost_ped(it) > 0:
                items.append(it)
        return items

    def lo_recalc():
        items = lo_collect()
        for r in lstate["rows"]:
            try:
                it = {"decay_pec": to_float(r["decay"].get(), 0), "ammo_burn": to_float(r["ammo"].get(), 0),
                      "extra_ped": to_float(r["extra"].get(), 0), "mu_pct": to_float(r["mu"].get(), 100) or 100}
                c = item_cost_ped(it) * 100
                r["cost"].config(text=f"{c:.4f}" if c else "–")
            except tk.TclError:
                pass
        act, heal, armor = loadout_costs({"items": items})
        mode_ = lstate["mode_v"].get() if lstate.get("mode_v") else mode_var.get()
        unit = {"Mining": "Drop", "Fishing": "Wurf/Fang", "Crafting": "Klick"}.get(mode_, "Schuss")
        lines = []
        if act > 0:
            lines.append(f"≈ {1 / act:,.0f} {unit}s pro PED".replace(",", "."))
            if mode_ == "Hunting":
                lines.append(f"bei 40 Schuss/Minute ≈ {act * 40 * 60:.2f} PED pro Stunde (ohne Heilung/Rüstung)")
            if mode_ == "Mining":
                try:
                    d_, c_ = mine_load()
                    pm_ = probes_map_for({"items": items}, nexus)
                    pr_ = int(pm_.get(cfg.get("mining_search", "Enmatter"), 1)) * float(cfg.get("probe_cost", 0.05))
                    lines.append(f"+ Sonden je Drop: Enmatter {pm_['Enmatter']} / Erz {pm_['Erz']} / beides "
                                 f"{pm_['Beides']} × {cfg.get('probe_cost', 0.05)} PED "
                                 f"(aktuell {cfg.get('mining_search', 'Enmatter')}: {pr_ * 100:.1f} PEC)")
                    ex_ = loadout_extract_cost({"items": items}) * pulls_per_drop()
                    lines.append(f"Gesamt pro Drop: Decay {act * 100:.2f} + Sonden {pr_ * 100:.1f} + Extraktor "
                                 f"{ex_ * 100:.2f} PEC = {(act + pr_ + ex_):.4f} PED")
                    sm, _ = markup_check(d_, c_, led["prices"], act + pr_ + ex_)
                    if sm["breakeven_mu"]:
                        lines.append(f"Break-even-Markup mit deinen bisherigen Funden: {sm['breakeven_mu']:.0f} % "
                                     f"(TT-Rückfluss {sm['tt_per_drop']:.3f} PED pro Drop)")
                except Exception:
                    pass
        mu_part = sum(float(i.get("decay_pec", 0) or 0) * (float(i.get("mu_pct", 100) or 100) - 100) / 100
                      for i in items if i.get("slot") not in (HEAL_SLOT, ARMOR_SLOT))
        if mu_part > 0.00001:
            lines.append(f"davon Kauf-Markup auf den Decay: {mu_part:.4f} PEC ((L)-Items: du zahlst den MU beim "
                         f"Kauf und verbrauchst ihn mit)")
        ext = loadout_extract_cost({"items": items})
        if ext:
            lines.append(f"Extraktor: {ext * 100:.4f} PEC pro Abbau (wird nur beim Abbauen eines Claims berechnet)")
        if heal:
            lines.append(f"Heilung: {heal * 100:.4f} PEC pro Heilung")
        if armor:
            lines.append(f"Rüstung: {armor * 100:.4f} PEC pro erlittenem Treffer")
        try:
            lstate["sum_big"].config(text=f"{act * 100:.4f} PEC pro {unit}   ({act:.5f} PED)")
            lstate["sum_l"].config(text="\n".join(lines) or "Noch keine Kosten eingetragen.")
        except (tk.TclError, KeyError):
            pass

    def lo_save(use):
        n = (lstate["name_e"].get() or "").strip()
        if not n:
            messagebox.showinfo("Loadout", "Bitte einen Namen eingeben.")
            return
        items = lo_collect()
        orig = lstate.get("orig")
        if n != orig and n in loadouts and not messagebox.askyesno("Loadout", f"„{n}“ gibt es schon – überschreiben?"):
            return
        weap = next((it["name"] for it in items if it["slot"] == "Waffe"), "")
        twin = next((k for k, v in loadouts.items() if k not in (n, orig) and v.get("items") == items), None)
        if twin and not messagebox.askyesno(
                "Loadout", f"„{n}“ hat exakt dieselben Items wie „{twin}“ (Waffe: {weap or '–'}).\n\n"
                           "Hast du vergessen, die Waffe zu tauschen? Trotzdem speichern?"):
            return
        loadouts[n] = {"mode": lstate["mode_v"].get(), "items": items}
        if orig and orig != n and orig in loadouts:      # umbenannt
            del loadouts[orig]
            if lo_var.get() == orig:
                lo_var.set(n)
        save_loadouts(loadouts)
        s = state["session"]
        if s and s.ended is None and (s.by_loadout.get(n) or {}).get("actions"):
            act = loadout_costs(loadouts[n])[0]
            b = s.by_loadout[n]
            if abs(b["cost"] - b["actions"] * act) > 1e-6 and messagebox.askyesno(
                    "Kosten korrigieren?", f"In der laufenden Session wurden {b['actions']} Aktionen mit „{n}“ "
                    f"gebucht ({b['cost']:.4f} PED).\n\nMit den neuen Werten neu berechnen "
                    f"({b['actions'] * act:.4f} PED)?"):
                s.reprice_loadout(n, act)
        lstate["dirty"] = False
        lstate["sel"] = n
        if use or lo_var.get() == n:
            lo_var.set(n)
        refresh_loadout_list()
        set_status(f"Loadout „{n}“ gespeichert" + (" und aktiv" if lo_var.get() == n else ""))
        build_loadouts(pages["loadouts"])

    def lo_duplicate():
        n = lstate.get("orig")
        if not n or n not in loadouts:
            return
        k = 2
        while f"{n} ({k})" in loadouts:
            k += 1
        loadouts[f"{n} ({k})"] = json.loads(json.dumps(loadouts[n]))
        save_loadouts(loadouts)
        refresh_loadout_list()
        lstate["dirty"] = False
        lo_select(f"{n} ({k})")

    def lo_delete():
        n = lstate.get("orig")
        if n in loadouts and messagebox.askyesno("Löschen", f"Loadout „{n}“ löschen?"):
            del loadouts[n]
            save_loadouts(loadouts)
            lstate["dirty"] = False
            lstate["sel"] = None
            refresh_loadout_list()
            build_loadouts(pages["loadouts"])

    def log_error(where):
        import traceback
        try:
            with open(APP_DIR / "fehler.log", "a", encoding="utf-8") as f:
                f.write(f"\n[{datetime.now():%Y-%m-%d %H:%M:%S}] {where}\n{traceback.format_exc()}")
        except OSError:
            pass

    def refresh():
        try:
            refresh_body()
        except Exception as e:
            log_error("refresh")
            try:
                set_status(f"Fehler im Tracker ({type(e).__name__}) – steht in fehler.log, Tracker läuft weiter")
            except Exception:
                pass
        root.after(250, refresh)

    def refresh_body():
        # neue Zeilen verarbeiten
        n = 0
        while n < 2000:
            try:
                kind, payload = q.get_nowait()
            except queue.Empty:
                break
            n += 1
            if kind == "status":
                set_status(payload)
            elif kind == "hotkey":
                add_actions(1)
            elif kind == "toggle_hud":
                toggle_hud()
            elif kind == "survey_key":
                s_ = state["session"]
                if s_ and s_.active and s_.mode == "Mining":
                    lo_ = loadouts.get(s_.loadout) or {}
                    fn_ = next((i_.get("name") for i_ in lo_.get("items", []) if i_.get("slot") == "Finder"), "Finder")
                    if parser.register_drop(datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"), fn_, s_, "key"):
                        set_status(f"Drop gezählt (Taste {cfg.get('survey_key', 'E')}) – {s_.actions} Drops")
            elif kind == "equipped":
                equip_switch(payload)
            elif kind == "equip_new":
                equip_new(payload)
            elif kind == "equip_att":
                equip_att(payload)
            elif kind == "mob_seen":
                mob_seen(payload)
            elif kind == "mob_names":
                mobst["known"] = payload
            elif kind == "mu_tt":
                show_mu_tt()
            elif kind == "auction_scan":
                auction_scan()
            elif kind == "auction_done":
                auction_done(payload)
            elif kind == "start_pause":
                hud_play()
            elif kind in ("pos_ocr", "panel_ocr", "region_found"):
                mining_queue_event(kind, payload)
            elif kind == "purchase_hist":
                for it_, pr_, ts_ in payload:
                    handle_purchase(it_, pr_, silent=True, ts=ts_)
                cfg["purchases_scanned"] = True
                cfg["purchases_scanned_2"] = True
                save_config(cfg)
                if payload:
                    set_status(f"{len(payload)} Käufe aus dem Log gelesen (Inventar → Käufe)")
            elif kind == "clock_ocr":
                clock_event(payload)
            elif kind == "radar_snap":
                radar_snap_done(*payload)
            elif kind == "radar_rendered":
                radar_rendered(*payload)
            elif kind == "ripcraze_map":
                ripcraze_done(*payload)
            elif kind == "map_captured":
                map_captured(*payload)
            elif kind == "region_test":
                region_test(*payload)
            elif kind == "pos_hotkey":
                if cfg.get("ocr_pos_region"):
                    ocr_read_pos("hotkey")
                else:
                    set_status("F7: zuerst unter MINING → Position & OCR den Koordinaten-Bereich wählen")
            elif kind == "open_session":
                state["pending_session"] = payload
                show_page("sessions")
            elif kind == "nexus_done":
                ledger_refresh(True)
                nexus_l.config(text=nexus.status)
                if state.get("page") == "inventory":
                    show_inventory(pages["inventory"])
            elif not isinstance(payload, str):
                continue                      # unbekanntes Ereignis nie als Chatzeile behandeln
            else:
                cur = state["session"]
                if cfg.get("auto_start", True) and (cur is None or cur.ended is not None) \
                        and parser.is_own_activity(payload):
                    if "Finder" in payload and "has reached tier" in payload:
                        mode_var.set("Mining")
                    elif "You received" in payload and FISH_RE.search(payload.split("You received", 1)[1].split(" x (")[0]):
                        mode_var.set("Fishing")
                    start_session(auto=True)
                ev = parser.feed(payload, state["session"])
                if ev:
                    feed_add(ev)
                if ev == "own_global":
                    s_ = state["session"]
                    if s_ and s_.globals:
                        popup_global(s_.globals[-1][1], s_.globals[-1][2], s_.globals[-1][3])
                    else:
                        root.bell()
                    if s_ and s_.globals and cfg.get("screenshot_globals", True):
                        _t, tgt, val, hof = s_.globals[-1]
                        shoot(f"{'HoF' if hof else 'Global'}_{tgt}_{val:.0f}PED",
                              float(cfg.get("screenshot_delay", 0.8)))
                elif ev == "deed" and parser.type_change:
                    typ, fixed = parser.type_change
                    parser.type_change = None
                    search_var.set(typ)
                    cfg["mining_search"] = typ
                    save_config(cfg)
                    n_ = int(pmap().get(typ, 1))
                    set_status(f"Suchart erkannt: {typ} ({n_} Sonde(n)/Drop)"
                               + (f" – {fixed} Drops nachträglich korrigiert" if fixed else ""))
                elif ev == "purchase" and parser.last_buy:
                    handle_purchase(parser.last_buy[1], parser.last_buy[2])
                elif ev == "condition" and parser.last_warn:
                    _t, it_, lim = parser.last_warn
                    if state.get("warned_item") != it_:
                        state["warned_item"] = it_
                        toast("Zustand", _t[11:], it_[:26], ("Limitiert (L) – kann nicht repariert werden, bald leer!"
                                                            if lim else "Bitte bald reparieren"), (), BAD, hero=True)
                elif ev == "fish":
                    on_fish_event()
                    if parser.last_fish:
                        popup_fish(parser.last_fish[1], parser.last_fish[2], parser.last_fish[3])
                elif ev == "trade":
                    if cfg.get("trade_bell", True):
                        root.bell()
                    h = parser.trade_hits[0]
                    set_status(f"Trade-Radar: {h[2]} in {h[1]}: {h[3][:90]}")
                    if state.get("page") == "radar":
                        parser.trade_new = 0
                        radar_fill()
                if ev in ("loot_new", "loot") and parser.kill_line and parser.kill_item and state["session"]:
                    mob_on_loot(ev == "loot_new", state["session"])
                if ev == "loot_new" and state["session"]:
                    idx = len(state["session"].kills) - 1
                    win_ms = int((float(cfg.get("kill_window_secs", 2)) + 0.5) * 1000)
                    root.after(win_ms, lambda i=idx: show_popup(i))

        s = state["session"]
        if s and s.ended is None:
            if s.cost_per_action != to_float(cpa_e.get(), s.cost_per_action):
                s.cost_per_action = to_float(cpa_e.get(), s.cost_per_action)  # gilt nur fuer kuenftige Aktionen
            if s.active and (not s.timeline or s.elapsed - s.timeline[-1][0] >= 5):
                s.timeline.append([round(s.elapsed, 1), round(mu_balance(s), 4)])
                if len(s.timeline) > 1500:   # lange Sessions ausduennen
                    s.timeline = s.timeline[::2]
                state["chart_dirty"] = True
        if state.get("page") == "details":
            update_details(s)
        if state.get("page") == "live":
            try:
                update_live(s)
                redraw_feed()
                if state.get("chart_dirty") or time.time() - state.get("chart_t", 0) > 5:
                    draw_chart(s)
                    state["chart_dirty"], state["chart_t"] = False, time.time()
            except Exception as e:
                set_status(f"Anzeigefehler: {type(e).__name__}: {e}")
        hud_update(s)
        mining_events()
        if s and s.ended is None and s.cost > 0:
            bal = mu_balance(s)
            sl = float(cfg.get("stop_loss_ped", 0) or 0)
            tg = float(cfg.get("profit_target_ped", 0) or 0)
            if sl > 0 and bal <= -sl and state.get("sl_done") != s.started:
                state["sl_done"] = s.started
                toast("Stop-Loss", fmt_time(s.elapsed), f"{bal:+.2f} PED",
                      f"Deine Grenze von -{sl:g} PED ist erreicht – Pause machen?", (), BAD, hero=True, secs=12)
            if tg > 0 and bal >= tg and state.get("tg_done") != s.started:
                state["tg_done"] = s.started
                toast("Ziel erreicht", fmt_time(s.elapsed), f"{bal:+.2f} PED",
                      f"Dein Ziel von +{tg:g} PED ist erreicht – Gewinn mitnehmen?", (), GOOD, hero=True, secs=12)
        if time.time() - state.get("mis_t", 0) >= 1:
            state["mis_t"] = time.time()
            missions_tick()
            swunt_tick()
            segment_tick()
            daily_rotate()
            mu_autoscan_tick()
            mob_tick()
            if state.get("page") == "dash" and state["session"] and state["session"].ended is None \
                    and time.time() - state.get("dash_t", 0) >= 10:
                state["dash_t"] = time.time()
                build_dashboard(pages["dash"])     # laufende Session live im Dashboard
            if state.get("page") == "skills" and time.time() - state.get("sk_t", 0) >= 30:
                state["sk_t"] = time.time()
                build_skills(pages["skills"])      # laufende Session-Zuwaechse aktuell halten
            mining_tick()
            fishing_tick()

    def on_close():
        s = state["session"]
        if s and s.ended is None:
            if messagebox.askyesno("Session läuft", "Laufende Session speichern?"):
                stop_session()
        autosave()
        persist_inputs()
        try:
            cfg["main_geometry"] = root.geometry()
            save_config(cfg)
        except Exception:
            pass
        if state["tailer"]:
            state["tailer"].stop()
        root.destroy()



    # --- Inventar & Bilanz (Gewinn nur aus realisierten Verkaeufen)
    nexus = NexusDB()
    led = {"prices": PriceBook(inv_price_map(), nexus, cfg), "t": time.time()}
    led["totals"] = ledger_totals(led["prices"])

    def ledger_refresh(force=False):
        if force or time.time() - led["t"] > 10:
            led["prices"] = PriceBook(inv_price_map(), nexus, cfg)
            led["totals"], led["t"] = ledger_totals(led["prices"]), time.time()

    def _nexus_sync(force=False):
        msg = nexus.sync(force)
        q.put(("status", msg))
        q.put(("nexus_done", 1))

    threading.Thread(target=_nexus_sync, daemon=True).start()

    def session_est(s):
        """Loot der Session zum geschaetzten Marktwert (MU% bzw. Stueckpreis, z. B. Sweat)."""
        return sum(est_value(i, s.loot_qty[i], v, led["prices"]) for i, v in s.loot_value.items())

    session_tied_mu = session_est
    parser.value_fn = lambda item, qty, tt: est_value(item, qty, tt, led["prices"])

    def mu_balance(s):
        return session_est(s) - s.cost

    def mu_return(s):
        return session_est(s) / s.cost * 100 if s.cost > 0 else 0.0

    def show_inventory(parent=None):
        if parent is None:
            win = tk.Toplevel(root)
            win.title("Inventar & Bilanz")
            win.configure(bg=BG)
            win.attributes("-topmost", True)
        else:
            for w in parent.winfo_children():
                w.destroy()
            win = parent
        sum_l = lbl(win, "", fg=FG, justify="left", font=("Consolas", 10))
        sum_l.pack(fill="x", padx=8, pady=(8, 4))
        chf = tk.Frame(win, bg=BG)
        chf.pack(fill="x", padx=8)
        lbl(chf, "Inventarwert im Verlauf", fg=ACC, font=("Segoe UI Semibold", 9)).pack(side="left")
        ch_days = tk.StringVar(value=cfg.get("invh_days", "30 Tage"))
        cb_d = ttk.Combobox(chf, textvariable=ch_days, width=10, state="readonly",
                            values=["1 Tag", "7 Tage", "30 Tage", "90 Tage", "alles"])
        cb_d.pack(side="left", padx=8)
        ch_info = lbl(chf, "", fg=DIM, font=("Segoe UI", 8))
        ch_info.pack(side="left", padx=8)
        chc = tk.Canvas(win, bg=CARD, height=150, highlightthickness=0)
        chc.pack(fill="x", padx=8, pady=(2, 6))

        def draw_inv_chart(_=None):
            cfg["invh_days"] = ch_days.get()
            d_ = {"1 Tag": 1, "7 Tage": 7, "30 Tage": 30, "90 Tage": 90}.get(ch_days.get(), 3650)
            rows_h = inv_hist(d_)
            chc.delete("all")
            w_ = max(300, chc.winfo_width() or 900)
            h_ = 150
            if len(rows_h) < 2:
                chc.create_text(w_ / 2, h_ / 2, fill=DIM, font=("Segoe UI", 9),
                                text="Noch zu wenig Messpunkte – der Wert wird ab jetzt alle 10 Minuten festgehalten.")
                ch_info.config(text="")
                return
            ts_ = [datetime.strptime(r[0], "%Y-%m-%d %H:%M:%S").timestamp() for r in rows_h]
            tt_ = [r[1] for r in rows_h]
            mu_ = [r[2] for r in rows_h]
            lo_, hi_ = min(tt_ + mu_), max(tt_ + mu_)
            if hi_ - lo_ < 1:
                lo_, hi_ = lo_ - 0.5, hi_ + 0.5
            pad_l, pad_r, pad_t, pad_b = 52, 10, 10, 20
            t0, t1 = ts_[0], ts_[-1] if ts_[-1] > ts_[0] else ts_[0] + 1

            def xy(t, v):
                return (pad_l + (t - t0) / (t1 - t0) * (w_ - pad_l - pad_r),
                        pad_t + (hi_ - v) / (hi_ - lo_) * (h_ - pad_t - pad_b))
            for i in range(5):
                v = lo_ + (hi_ - lo_) * i / 4
                _x, y = xy(t0, v)
                chc.create_line(pad_l, y, w_ - pad_r, y, fill=LINE)
                chc.create_text(pad_l - 4, y, text=f"{v:.0f}", anchor="e", fill=DIM, font=("Segoe UI", 7))
            for t_lab in (t0, (t0 + t1) / 2, t1):
                x, _y = xy(t_lab, lo_)
                chc.create_text(x, h_ - 8, text=datetime.fromtimestamp(t_lab).strftime("%d.%m. %H:%M"),
                                fill=DIM, font=("Segoe UI", 7))
            for vals, col_ in ((mu_, ACC), (tt_, BLUE)):
                pts = []
                for t, v in zip(ts_, vals):
                    pts += list(xy(t, v))
                chc.create_line(*pts, fill=col_, width=2)
            chc.create_text(w_ - pad_r - 4, pad_t + 2, anchor="ne", fill=BLUE, font=("Segoe UI Semibold", 8),
                            text=f"TT {tt_[-1]:.2f}")
            chc.create_text(w_ - pad_r - 4, pad_t + 16, anchor="ne", fill=ACC, font=("Segoe UI Semibold", 8),
                            text=f"inkl. MU {mu_[-1]:.2f}")
            ch_info.config(text=f"Veränderung im Zeitraum: TT {tt_[-1] - tt_[0]:+.2f} PED · "
                                f"inkl. MU {mu_[-1] - mu_[0]:+.2f} PED ({len(rows_h)} Messpunkte)")
        cb_d.bind("<<ComboboxSelected>>", draw_inv_chart)
        chc.bind("<Configure>", draw_inv_chart)
        lbl(win, "Preis je Item frei wählbar – Doppelklick auf 'MU %' (z. B. 120), '+PED/Stk' (Handel als TT + x PED), "
                 "'Wert/Stk' oder 'Wert gesamt' (fester Preis). Leer = automatisch (Nexus/Basis). "
                 "⚠ = noch kein Marktpreis. Items der laufenden Session stehen mit „(Session)“ auch schon drin.",
            fg=DIM, font=("Segoe UI", 8)).pack(fill="x", padx=8)
        topf = tk.Frame(win, bg=BG)
        topf.pack(fill="x", padx=8, pady=(4, 2))
        lbl(topf, "🔍", fg=DIM).pack(side="left")
        inv_search = tk.StringVar(value="")
        se_ = tk.Entry(topf, textvariable=inv_search, bg=CARD2, fg=FG, insertbackground=FG, relief="flat", width=28)
        se_.pack(side="left", padx=(4, 12), ipady=3)
        inv_cat = tk.StringVar(value=cfg.get("inv_cat", "Alle"))
        tabf = tk.Frame(topf, bg=BG)
        tabf.pack(side="left")
        tab_lbls = {}

        def set_cat(c_):
            inv_cat.set(c_)
            cfg["inv_cat"] = c_
            for k_, l_ in tab_lbls.items():
                l_.config(fg=FG if k_ == c_ else DIM, bg="#161a20" if k_ == c_ else BG)
            reload()
        for c_ in INV_CATS:
            l_ = tk.Label(tabf, text=c_, bg=BG, fg=DIM, font=("Segoe UI Semibold", 8), padx=6, pady=3,
                          cursor="hand2")
            l_.pack(side="left", padx=1)
            l_.bind("<Button-1>", lambda e, c_=c_: set_cat(c_))
            tab_lbls[c_] = l_

        def import_account():
            try:
                txt_ = win.clipboard_get()
            except tk.TclError:
                txt_ = ""
            rows_i = parse_account_inventory(txt_)
            if not rows_i:
                messagebox.showinfo("Konto-Inventar", "In der Zwischenablage ist kein Inventar.\n\n"
                                    "account.entropiauniverse.com → Inventory → „COPY CSV“ klicken, dann hier "
                                    "nochmal auf „Konto-Import“.", parent=win)
                return
            s_ = state["session"]
            sl_ = {i_: (s_.loot_qty[i_], v_) for i_, v_ in s_.loot_value.items()} if s_ and s_.ended is None else {}
            r_ = account_import(rows_i, sl_)
            cb_l.config(values=loc_values())
            inv_snapshot(force=True)
            reload()
            draw_inv_chart()
            messagebox.showinfo("Konto-Inventar", f"{r_['items']} Items übernommen ({r_['tt']:.2f} PED TT).\n"
                                f"Neu: {r_['new']} · aktualisiert: {r_['updated']} · nicht mehr vorhanden: "
                                f"{r_['zeroed']}\nDie laufende Session wurde nicht verändert.", parent=win)
        btn(topf, "⇩ Konto-Import", import_account).pack(side="right")
        sortf = tk.Frame(win, bg=BG)
        sortf.pack(fill="x", padx=8, pady=(0, 2))
        lbl(sortf, "Sortieren:", fg=DIM).pack(side="left")
        SORTS = ["Wert ↓", "Wert ↑", "TT ↓", "TT ↑", "Menge ↓", "Menge ↑", "A–Z", "Z–A", "Unbepreist zuerst"]
        inv_sort = tk.StringVar(value=cfg.get("inv_sort", "Unbepreist zuerst"))
        cb_s = ttk.Combobox(sortf, textvariable=inv_sort, values=SORTS, width=16, state="readonly")
        cb_s.pack(side="left", padx=(4, 14))
        lbl(sortf, "Ort / Planet:", fg=DIM).pack(side="left")
        inv_loc = tk.StringVar(value=cfg.get("inv_loc", "Alle Orte"))
        cb_l = ttk.Combobox(sortf, textvariable=inv_loc, width=22, state="readonly")
        cb_l.pack(side="left", padx=4)

        def loc_values():
            locs = set()
            for _cat, lst_ in account_inv_map().values():
                for c_, _q, _v in lst_:
                    cs_ = container_short(c_)
                    locs.add("dabei" if cs_.startswith("dabei") else cs_)
            return ["Alle Orte"] + sorted(l_ for l_ in locs if l_)
        cb_l.config(values=loc_values())

        def on_sort(_=None):
            cfg["inv_sort"] = inv_sort.get()
            cfg["inv_loc"] = inv_loc.get()
            reload()
        cb_s.bind("<<ComboboxSelected>>", on_sort)
        cb_l.bind("<<ComboboxSelected>>", on_sort)
        cols = ("Item", "Menge", "TT PED", "MU % ✎", "+PED/Stk ✎", "Quelle", "Wert/Stk PED ✎",
                "Wert gesamt PED ✎", "Realisiert (Erlös | Gewinn)", "Wo")
        tv = ttk.Treeview(win, columns=cols, show="headings", height=14)
        HSORT = {"Item": ("A–Z", "Z–A"), "Menge": ("Menge ↓", "Menge ↑"), "TT PED": ("TT ↓", "TT ↑"),
                 "Wert gesamt PED ✎": ("Wert ↓", "Wert ↑")}

        def head_sort(c_):
            a_, b_ = HSORT[c_]
            inv_sort.set(b_ if inv_sort.get() == a_ else a_)
            on_sort()
        for c, w in zip(cols, (220, 85, 75, 65, 75, 105, 95, 105, 150, 170)):
            if c in HSORT:
                tv.heading(c, text=c, command=lambda c_=c: head_sort(c_))
            else:
                tv.heading(c, text=c)
            tv.column(c, width=w, anchor="w" if c == "Item" else "e")
        tv.pack(fill="both", expand=True, padx=8)
        f = tk.Frame(win, bg=BG)
        f.pack(fill="x", padx=8, pady=6)
        lbl(f, "Menge:", fg=DIM).pack(side="left")
        q_e = entry(f, 8)
        q_e.pack(side="left", padx=4)
        lbl(f, "Verkaufspreis PED (gesamt):", fg=DIM).pack(side="left", padx=(8, 0))
        p_e = entry(f, 9)
        p_e.pack(side="left", padx=4)
        f2 = tk.Frame(win, bg=BG)
        f2.pack(fill="x", padx=8, pady=(0, 6))
        lbl(win, "Verkäufe / Verbrauch", fg=ACC, font=("Segoe UI Semibold", 9)).pack(fill="x", padx=8)
        scols = ("Zeit", "Item", "Menge", "TT", "Preis", "Gewinn über TT", "Art")
        sv = ttk.Treeview(win, columns=scols, show="headings", height=6)
        for c, w in zip(scols, (130, 200, 70, 70, 70, 100, 90)):
            sv.heading(c, text=c)
            sv.column(c, width=w, anchor="w" if c in ("Zeit", "Item", "Art") else "e")
        sv.pack(fill="both", padx=8, pady=(0, 8))
        sv.bind("<Delete>", lambda e: undo_sale())
        # Nebenkosten (Reparatur, Reise ...) - mindern das realisierte Ergebnis
        ef = tk.Frame(win, bg=BG)
        ef.pack(fill="x", padx=8)
        lbl(ef, "Nebenkosten (Reparatur, Teleport, Missionen …)", fg=ACC,
            font=("Segoe UI Semibold", 9)).pack(side="left")
        ek_var = tk.StringVar(value="Reparatur")
        ttk.Combobox(ef, textvariable=ek_var, width=14, state="readonly",
                     values=["Reparatur", "Teleport/Reise", "Mission/Quest", "Gebühr", "Sonstiges"]
                     ).pack(side="left", padx=(12, 4))
        lbl(ef, "PED:", fg=DIM).pack(side="left")
        ea_e = entry(ef, 8)
        ea_e.pack(side="left", padx=4)
        lbl(ef, "Notiz:", fg=DIM).pack(side="left")
        en_e = entry(ef, 24)
        en_e.pack(side="left", padx=4)
        ecols = ("Zeit", "Art", "PED", "Notiz")
        ev_ = ttk.Treeview(win, columns=ecols, show="headings", height=4)
        for c, w in zip(ecols, (130, 110, 80, 380)):
            ev_.heading(c, text=c)
            ev_.column(c, width=w, anchor="e" if c == "PED" else "w")
        ev_.pack(fill="both", padx=8, pady=(4, 8))
        kf = tk.Frame(win, bg=BG)
        kf.pack(fill="x", padx=8)
        lbl(kf, "Käufe (je Kauf eigener Preis/MU – Doppelklick auf Preis oder TT zum Ändern)", fg=ACC,
            font=("Segoe UI Semibold", 9)).pack(side="left")
        pcols = ("Zeit", "Item", "Menge", "Bezahlt PED ✎", "TT PED ✎", "MU", "Notiz ✎")
        pv_ = ttk.Treeview(win, columns=pcols, show="headings", height=5)
        for c, w in zip(pcols, (130, 220, 60, 95, 85, 75, 200)):
            pv_.heading(c, text=c)
            pv_.column(c, width=w, anchor="w" if c in ("Zeit", "Item", "Notiz ✎") else "e")
        pv_.pack(fill="both", padx=8, pady=(4, 8))

        def pur_fill():
            pv_.delete(*pv_.get_children())
            for pid, pts, pit, pq, ppr, ptt, pno in purchase_list():
                pv_.insert("", "end", iid=f"pur{pid}", values=(
                    pts, pit, f"{pq or 1:g}", f"{ppr or 0:.2f}", f"{ptt:.2f}" if ptt else "?",
                    f"{(ppr or 0) / ptt * 100:.1f} %" if ptt else "–", pno or ""))

        def pur_edit(e):
            iid = pv_.identify_row(e.y)
            col = pv_.identify_column(e.x)
            fld = {"#3": "qty", "#4": "price", "#5": "tt", "#7": "note"}.get(col)
            if not iid or not fld:
                return
            x, y, w, h = pv_.bbox(iid, col)
            ed = tk.Entry(pv_, bg="#2a2e36", fg=FG, insertbackground=FG, relief="flat",
                          justify="left" if fld == "note" else "right")
            cur_ = str(pv_.set(iid, col)).replace("?", "")
            ed.insert(0, cur_)
            ed.select_range(0, "end")
            ed.place(x=x, y=y, width=w, height=h)
            ed.focus_set()

            def commit(_=None):
                t_ = ed.get().strip()
                ed.destroy()
                if fld == "note":
                    purchase_update(int(iid[3:]), note=t_ or None)
                else:
                    v_ = to_float(t_, None)
                    if v_ is None or v_ < 0:
                        return
                    purchase_update(int(iid[3:]), **{fld: v_})
                pur_fill()
            ed.bind("<Return>", commit)
            ed.bind("<KP_Enter>", commit)
            ed.bind("<FocusOut>", commit)
            ed.bind("<Escape>", lambda _e: ed.destroy())
        pv_.bind("<Double-1>", pur_edit)

        def pur_add():
            nm_ = simpledialog.askstring("Kauf nachtragen", "Item-Name:", parent=win)
            if not nm_:
                return
            pr_ = simpledialog.askfloat("Kauf nachtragen", f"Bezahlt für „{nm_}“ (PED):", parent=win, minvalue=0)
            if pr_ is None:
                return
            tt_ = simpledialog.askfloat("Kauf nachtragen", "TT-Wert (PED, leer lassen = unbekannt):", parent=win,
                                        minvalue=0)
            purchase_add(datetime.now().strftime("%Y-%m-%d %H:%M:%S"), nm_.strip(), pr_, tt_ or item_max_tt(nm_))
            pur_fill()

        def pur_del():
            sel = pv_.selection()
            if sel and messagebox.askyesno("Kauf löschen", "Ausgewählten Kauf löschen?", parent=win):
                purchase_delete(int(sel[0][3:]))
                pur_fill()

        def pur_to_loadout():
            """MU dieses einen Kaufs in GENAU EIN Loadout-Item uebernehmen (nicht alle gleichen Namens)."""
            sel = pv_.selection()
            if not sel:
                messagebox.showinfo("Käufe", "Bitte zuerst einen Kauf auswählen.", parent=win)
                return
            v = pv_.item(sel[0])["values"]
            item_, pr_, tt_ = str(v[1]), to_float(v[3], 0), to_float(str(v[4]).replace("?", ""), 0)
            if not tt_:
                messagebox.showinfo("Käufe", "Für diesen Kauf ist kein TT-Wert eingetragen – bitte erst TT eintragen "
                                    "(Doppelklick).", parent=win)
                return
            mu_ = round(pr_ / tt_ * 100, 1)
            opts = [(ln, i_) for ln, lo_ in loadouts.items() for i_, it_ in enumerate(lo_.get("items", []))
                    if (it_.get("name") or "").lower() == item_.lower()]
            if not opts:
                messagebox.showinfo("Käufe", f"„{item_}“ ist in keinem Loadout.", parent=win)
                return
            names_ = [f"{i + 1}: {ln}" for i, (ln, _i) in enumerate(opts)]
            ch = simpledialog.askinteger("MU ins Loadout", f"{mu_:.1f} % MU in welches Loadout übernehmen?\n\n"
                                         + "\n".join(names_), parent=win, minvalue=1, maxvalue=len(opts),
                                         initialvalue=1)
            if not ch:
                return
            ln, i_ = opts[ch - 1]
            loadouts[ln]["items"][i_]["mu_pct"] = mu_
            save_loadouts(loadouts)
            refresh_loadout_list()
            if lo_var.get() == ln:
                apply_loadout()
            set_status(f"{mu_:.1f} % MU für {item_} in „{ln}“ übernommen (nur dort)")
        btn(kf, "+ Kauf nachtragen", pur_add).pack(side="left", padx=(12, 4))
        btn(kf, "→ MU in ein Loadout", pur_to_loadout).pack(side="left", padx=4)
        btn(kf, "Löschen", pur_del).pack(side="left")
        pv_.bind("<Delete>", lambda e: pur_del())
        pur_fill()

        def exp_add_ui():
            a = to_float(ea_e.get(), 0)
            if a <= 0:
                messagebox.showinfo("Nebenkosten", "Bitte einen Betrag in PED (> 0) eintragen.", parent=win)
                return
            exp_add(ek_var.get(), a, (en_e.get() or "").strip())
            ea_e.delete(0, "end")
            en_e.delete(0, "end")
            reload()

        def exp_del_ui(_=None):
            sel = ev_.selection()
            if sel and messagebox.askyesno("Nebenkosten", "Ausgewählte Buchung löschen?", parent=win):
                exp_delete(int(str(sel[0]).replace("exp", "")))
                reload()
        btn(ef, "+ Buchen", exp_add_ui).pack(side="left", padx=4)
        btn(ef, "Löschen", exp_del_ui).pack(side="left")
        ev_.bind("<Delete>", exp_del_ui)
        rowdata = {}  # iid -> (item, qty, tt)

        def selected():
            sel = tv.selection()
            return tv.item(sel[0])["values"] if sel else None

        def on_select(_=None):
            r = selected()
            if r:
                q_e.delete(0, "end")
                q_e.insert(0, str(r[1]))
                p_e.delete(0, "end")

        tv.bind("<<TreeviewSelect>>", on_select)

        def edit_cell(e):
            """Inline-Bearbeitung: Marktwert pro Stueck oder gesamt in PED."""
            iid = tv.identify_row(e.y)
            col = tv.identify_column(e.x)  # '#4' MU %, '#5' +PED/Stk, '#7' Wert/Stk, '#8' Wert gesamt
            if not iid or col not in ("#4", "#5", "#7", "#8"):
                return
            x, y, w, h = tv.bbox(iid, col)
            item, qty, tt = rowdata[iid]
            cur = str(tv.set(iid, col)).replace(" (TT)", "").replace("⚠ ", "").replace("–", "")
            ed = tk.Entry(tv, bg="#2a2e36", fg=FG, insertbackground=FG, relief="flat", justify="right")
            ed.insert(0, cur)
            ed.select_range(0, "end")
            ed.place(x=x, y=y, width=w, height=h)
            ed.focus_set()

            def commit(_=None):
                txt = ed.get().strip()
                ed.destroy()
                if not txt:
                    if col == "#4":
                        inv_set_mu_user(item, None)     # zurueck auf Nexus/Basis
                    elif col == "#5":
                        inv_set_plus(item, None)
                    else:
                        inv_set_unit_price(item, None)  # Stueckpreis entfernen
                elif col == "#4":
                    v = to_float(txt, -1)
                    if v < 0:
                        return
                    if (tt or 0) <= 0 and (qty or 0) > 0:
                        # MU% wirkt nur auf TT - bei TT 0 ist fast immer ein Stueckpreis gemeint
                        if messagebox.askyesno("Kein TT-Wert", f"„{item}“ hat 0 PED TT – ein MU % ergibt hier immer 0.\n\n"
                                               f"„{txt}“ stattdessen als Preis pro Stück (PED) übernehmen?", parent=win):
                            inv_set_plus(item, None)
                            inv_set_mu_user(item, None)
                            inv_set_unit_price(item, v)
                            reload()
                        return
                    inv_set_unit_price(item, None)
                    inv_set_plus(item, None)
                    inv_set_mu_user(item, v)
                elif col == "#5":
                    v = to_float(txt.replace("+", ""), None)
                    if v is None:
                        return
                    inv_set_unit_price(item, None)
                    inv_set_mu_user(item, None)
                    inv_set_plus(item, v)
                else:
                    v = to_float(txt, -1)
                    if v < 0:
                        return
                    inv_set_plus(item, None)
                    if col == "#7":
                        unit = v
                    else:
                        if qty <= 0:
                            messagebox.showinfo("Inventar", "Keine Menge im Bestand – bitte 'Wert/Stk' nutzen.",
                                                parent=win)
                            return
                        unit = v / qty
                    inv_set_unit_price(item, unit)
                reload()
                mu_r, unit_r, src = led["prices"].resolve(item)
                set_status(f"Preis gespeichert: {item} → {src}" + (f" {unit_r:g} PED/Stk" if unit_r else
                                                                   (f" {mu_r:g} %" if 'MU' in src else "")))

            ed.bind("<Return>", commit)
            ed.bind("<KP_Enter>", commit)
            ed.bind("<FocusOut>", commit)
            ed.bind("<Escape>", lambda _e: ed.destroy())

        tv.bind("<Double-1>", edit_cell)

        def sell(kind):
            r = selected()
            if not r:
                messagebox.showinfo("Inventar", "Bitte zuerst ein Item auswählen.", parent=win)
                return
            qty = to_float(q_e.get(), 0)
            price = None if kind != "Verkauf" else to_float(p_e.get(), -1)
            if kind == "Verkauf" and price < 0:
                messagebox.showinfo("Inventar", "Bitte den erzielten Verkaufspreis eintragen.", parent=win)
                return
            inv_sell(str(r[0]), qty, price, kind)
            reload()

        btn(f2, "Verkauft (Auktion/Handel)", lambda: sell("Verkauf")).pack(side="left")
        btn(f2, "An TT verkauft", lambda: sell("TT")).pack(side="left", padx=4)
        btn(f2, "Verbraucht", lambda: sell("Verbrauch")).pack(side="left")

        def to_ua():
            """Shrapnel in Universal Ammo umwandeln: TT x Faktor (101 %) wird als realisiert gebucht."""
            r = selected()
            if not r or str(r[0]) != "Shrapnel":
                messagebox.showinfo("Universal Ammo", "Bitte zuerst die Zeile 'Shrapnel' auswählen.", parent=win)
                return
            have = to_float(r[1], 0)
            qty = to_float(q_e.get(), have) or have
            qty = min(qty, have)
            fac = float(cfg.get("shrapnel_ua_factor", 1.01))
            tt = qty * 0.0001
            if messagebox.askyesno("Shrapnel → Universal Ammo",
                                   f"{qty:g} Shrapnel ({tt:.4f} PED TT) in {qty * fac:g} Universal Ammo "
                                   f"umwandeln?\n\nWert: {tt * fac:.4f} PED ({(fac - 1) * 100:.0f} % Bonus). "
                                   "Die Ammo kommt deinen Schusskosten zugute, deshalb wird der Wert als "
                                   "realisiert gebucht.", parent=win):
                inv_sell("Shrapnel", qty, tt * fac, "Universal Ammo")
                reload()

        btn(f2, "Shrapnel → Universal Ammo", to_ua).pack(side="left", padx=4)
        btn(f2, "Aktualisieren", lambda: reload()).pack(side="right")

        def undo_sale(_=None):
            sel = sv.selection()
            if not sel:
                messagebox.showinfo("Rückgängig", "Bitte unten in 'Verkäufe / Verbrauch' eine Buchung auswählen.",
                                    parent=win)
                return
            v = sv.item(sel[0])["values"]
            if messagebox.askyesno("Rückgängig machen?",
                                   f"{v[6]} von {v[2]}x {v[1]} für {v[4]} PED rückgängig machen?\n\n"
                                   "Die Menge kommt zurück ins Inventar, der Erlös wird ausgebucht.", parent=win):
                sale_undo(int(str(sel[0]).replace("sale", "")))
                reload()

        btn(f2, "↶ Verkauf rückgängig", undo_sale).pack(side="right", padx=4)

        def num(v):
            return f"{v:.6f}".rstrip("0").rstrip(".") if abs(v) < 1 else f"{v:.4f}"

        def reload():
            ledger_refresh(True)
            tv.delete(*tv.get_children())
            rowdata.clear()
            pb = led["prices"]
            rows_ = []
            known = set()
            for item, qty, tt, mu, unit, rev, gain in inv_list():
                known.add(item)
                rows_.append((item, qty, tt, rev, gain, ""))
            s_ = state["session"]
            if s_ and s_.ended is None:   # Loot der laufenden Session schon bepreisbar
                for item, v in s_.loot_value.items():
                    if item not in known and item not in cfg.get("ignore_loot_items", []):
                        rows_.append((item, s_.loot_qty[item], v, 0.0, 0.0, " (Session)"))
            full = []
            for item, qty, tt, rev, gain, tag in rows_:
                mu_r, unit_r, src = pb.resolve(item)
                est = est_value(item, qty, tt, pb)
                full.append((src == "Basis" and (qty or 0) > 0, item, qty, tt, mu_r, unit_r, src, est, rev, gain, tag))
            so_ = inv_sort.get()
            keyf = {"Wert ↓": lambda r: -r[7], "Wert ↑": lambda r: r[7], "TT ↓": lambda r: -(r[3] or 0),
                    "TT ↑": lambda r: r[3] or 0, "Menge ↓": lambda r: -(r[2] or 0), "Menge ↑": lambda r: r[2] or 0,
                    "A–Z": lambda r: r[1].lower(), "Z–A": lambda r: r[1].lower()}.get(so_)
            if keyf:
                full.sort(key=keyf, reverse=(so_ == "Z–A"))
            else:
                full.sort(key=lambda r: (not r[0], -r[7]))   # unbepreiste zuerst, dann nach Wert
            acc_ = account_inv_map()
            cat_ = inv_cat.get()
            loc_ = inv_loc.get()
            q_ = (inv_search.get() or "").strip().lower()
            for unpriced, item, qty, tt, mu_r, unit_r, src, est, rev, gain, tag in full:
                ic_ = (acc_.get(item) or [item_category(item)])[0]
                if cat_ != "Alle" and ic_ != cat_:
                    continue
                if q_ and q_ not in item.lower():
                    continue
                places_ = (acc_.get(item) or [None, []])[1]
                if loc_ and loc_ != "Alle Orte":
                    if not any((("dabei" if container_short(c).startswith("dabei") else container_short(c)) == loc_)
                               for c, _q, _v in places_):
                        continue
                where_ = " · ".join(f"{container_short(c)} {cq:g}" for c, cq, _v in places_)
                per = num(unit_r) if unit_r else (num(est / qty) if qty > 0 else "0")
                plus = pb.plus(item)
                iid = tv.insert("", "end", values=(
                    item, f"{qty:g}{tag}", f"{tt:.4f}",
                    "–" if (unit_r and not src.startswith("Basis/Stk")) or plus is not None else f"{mu_r:.2f}",
                    f"{plus:+g}" if plus is not None else "–",
                    ("⚠ " if unpriced else "") + src, per, f"{est:.4f}",
                    f"{rev:.2f} | {gain:+.2f}" if rev or gain else "–", where_))
                rowdata[iid] = (item, qty, tt)
            sv.delete(*sv.get_children())
            for sid, ts, item, qty, tt, price, kind in sales_list():
                sv.insert("", "end", iid=f"sale{sid}", values=(ts, item, f"{qty:g}", f"{tt:.2f}",
                                                              f"{price:.2f}", f"{price - tt:+.2f}", kind))
            ev_.delete(*ev_.get_children())
            for eid, ets, ek, ea, en in exp_list():
                ev_.insert("", "end", iid=f"exp{eid}", values=(ets, ek, f"{ea:.2f}", en or ""))
            t = led["totals"]
            s = state["session"]
            run = ""
            if s and s.ended is None:
                run = (f"\nLaufende Session (noch nicht gebucht): Kosten {s.cost:.2f} | "
                       f"Loot TT {s.loot_total:.2f} | Marktwert {session_tied_mu(s):.2f}")
            sum_l.config(text=(
                f"Kosten gesamt (alle Sessions):  {t['cost']:10.2f} PED\n"
                f"Realisierte Erlöse:             {t['revenue']:10.2f} PED  (davon MU-Gewinn {t['mu_gain']:+.2f})\n"
                f"Nebenkosten:                    {t.get('expenses', 0):10.2f} PED\n"
                f"REALISIERTES ERGEBNIS:          {t['net']:+10.2f} PED\n"
                f"Gebundenes Kapital:             {t['tied_tt']:10.2f} PED TT  |  Marktwert ~{t['tied_mu']:.2f} PED"
                + run))

        inv_search.trace_add("write", lambda *a: reload())
        root.after(300, draw_inv_chart)
        set_cat(inv_cat.get() if inv_cat.get() in INV_CATS else "Alle")

    # --- HUD-Overlay (rahmenlos, verschiebbar, Werte per Rechtsklick waehlbar)
    hcfg = cfg.setdefault("hud", {})
    for k, v in DEFAULT_CONFIG["hud"].items():
        hcfg.setdefault(k, v)

    def pc(ok):
        return cfg.get("profit_color", GOOD) if ok else cfg.get("loss_color", BAD)

    def _last_kill(s):
        if not s.kills:
            return "–", FG
        t, v, c = s.kills[-1]
        m = v / c if c > 0 else 0
        return (f"{fmt_ped(v)} ({m:.1f}x)" if c > 0 else fmt_ped(v)), pc(m >= 1 or c == 0)

    HUD_STATS = {
        "return": ("Return (TT)", lambda s: (f"{s.return_pct:.1f}%" if s.cost else "—",
                                        pc(s.return_pct >= 100) if s.cost else FG)),
        "profit": ("TT-Bilanz", lambda s: (fmt_ped(s.balance, True), pc(s.balance >= 0))),
        "spend": ("Kosten PED", lambda s: (fmt_ped(s.cost), FG)),
        "loot": ("Loot TT", lambda s: (fmt_ped(s.loot_total), FG)),
        "ped_h": ("PED/h", lambda s: ((f"{s.balance / (s.elapsed / 3600):+.2f}" if s.elapsed > 60 else "–"),
                                      pc(s.balance >= 0))),
        "time": ("Zeit", lambda s: (fmt_time(s.elapsed), FG)),
        "kills": ("Kills/Claims", lambda s: (str(len(s.kills)), FG)),
        "loot_kill": ("Ø Loot/Kill", lambda s: (fmt_ped(s.avg_loot_per_kill), FG)),
        "cost_kill": ("Ø Kosten/Kill", lambda s: (fmt_ped(s.avg_cost_per_kill), FG)),
        "last_kill": ("Letzter Kill", _last_kill),
        "actions": ("Aktionen", lambda s: (str(s.actions), FG)),
        "hit_rate": ("Trefferquote", lambda s: ((f"{s.hits / (s.hits + s.misses) * 100:.1f}%"
                                                 if s.hits + s.misses else "–"), FG)),
        "mu_return": ("Return inkl. MU", lambda s: (f"{mu_return(s):.1f}%" if s.cost else "—",
                                                    pc(mu_return(s) >= 100) if s.cost else FG)),
        "mu_profit": ("Bilanz inkl. MU", lambda s: (fmt_ped(mu_balance(s), True), pc(mu_balance(s) >= 0))),
        "loot_mu": ("Wert inkl. MU", lambda s: (fmt_ped(session_est(s)), FG)),
        "mu_part": ("MU-Aufschlag", lambda s: (fmt_ped(session_est(s) - s.loot_total, True), ACC)),
        "cost_now": ("Kosten", lambda s: (fmt_ped(s.cost), FG)),
        "combat": ("Kampfzeit", lambda s: ((f"{s.combat_secs / s.elapsed * 100:.0f}%" if s.elapsed > 0 else "–"),
                                            GOOD if s.in_combat else DIM)),
        "bottles": ("Sweat-Flaschen", lambda s: (f"{s.bottles:g}", FG)),
        "bottles_h": ("Flaschen/h", lambda s: ((f"{s.bottles / (s.elapsed / 3600):.0f}" if s.elapsed > 60 else "–"), FG)),
        "sweat_pull": ("Ø Flaschen/Pull", lambda s: ((f"{s.bottles / s.pulls:.1f}" if s.pulls else "–"), FG)),
        "sweat_gap": ("Letzter Pull", lambda s: ((f"vor {time.time() - parser.last_sweat_wall:.0f} s"
                                                  if parser.last_sweat_wall else "–"),
                                                 BAD if parser.last_sweat_wall and time.time() - parser.last_sweat_wall
                                                 >= float(cfg.get("swunt_idle_s", 20)) else GOOD)),
        "tied": ("Gebunden (~MU)", lambda s: (fmt_ped(session_tied_mu(s)), ACC)),
        "real_net": ("Realisiert gesamt", lambda s: (f"{led['totals']['net']:+.2f}",
                                                     pc(led['totals']['net'] >= 0))),
        "tied_total": ("Gebunden gesamt", lambda s: (f"{led['totals']['tied_mu']:.0f}", ACC)),
        "drops": ("Drops (Mining)", lambda s: (str(s.actions if s.mode == "Mining" else parser.mine_drops), FG)),
        "claims": ("Claims", lambda s: (str(s.claims), ACC)),
        "claim_rate": ("Claim-Quote", lambda s: ((f"{s.claims / s.actions * 100:.0f}%" if s.mode == "Mining" and s.actions
                                                  else "–"), FG)),
        "catches": ("Fänge", lambda s: (str(s.catches), ACC)),
        "catch_h": ("Fänge/h", lambda s: ((f"{s.catches / (s.elapsed / 3600):.0f}" if s.elapsed > 60 else "–"), FG)),
        "globals": ("Globals/HoF", lambda s: (f"{sum(1 for g in s.globals if not g[3])}/"
                                             f"{sum(1 for g in s.globals if g[3])}", ACC)),
    }
    SHORT = {"return": "RET (TT)", "profit": "BILANZ (TT)", "spend": "KOSTEN", "loot": "LOOT (TT)",
             "ped_h": "PED/H", "time": "T", "kills": "K", "loot_kill": "Ø LOOT/K", "cost_kill": "Ø KOST/K",
             "last_kill": "LETZTER", "actions": "AKT", "hit_rate": "HIT", "tied": "GEBUNDEN",
             "real_net": "REALISIERT", "combat": "KAMPF", "mu_return": "RET (MU)",
             "bottles": "SWEAT", "bottles_h": "SWEAT/H", "sweat_pull": "Ø/PULL", "sweat_gap": "PULL",
             "mu_profit": "BILANZ (MU)", "loot_mu": "WERT (MU)", "mu_part": "+MU", "cost_now": "KOSTEN", "tied_total": "GEB. GES.", "globals": "GLOB/HOF",
             "drops": "DROPS", "claims": "CLAIMS", "claim_rate": "QUOTE", "catches": "FÄNGE", "catch_h": "FÄNGE/H"}
    HBG = "#0e1014"
    hud = tk.Toplevel(root)
    hud.overrideredirect(True)
    hud.attributes("-topmost", True)
    hud.attributes("-alpha", hcfg["alpha"])
    hud.configure(bg=HBG, highlightthickness=1, highlightbackground="#2a2e36")
    hud.geometry(f"+{hcfg['x']}+{hcfg['y']}")
    hud_state = {"tiles": {}, "drag": (0, 0)}
    hud_head = tk.Label(hud, text="", bg=HBG, fg=DIM, font=("Segoe UI", 8), anchor="w")
    hud_body = tk.Frame(hud, bg=HBG)

    def hud_play():
        s = state["session"]
        if s and s.ended is None:
            toggle_pause()
        else:
            start_session()

    def all_children(w):
        out = [w]
        for c in w.winfo_children():
            out += all_children(c)
        return out

    MODE_STATS = {"Mining": ["return", "profit", "loot", "mu_part", "mu_profit", "drops", "claims", "claim_rate"],
                  "Fishing": ["return", "profit", "loot", "mu_part", "mu_profit", "catches", "catch_h"],
                  "Crafting": ["return", "profit", "loot", "mu_part", "mu_profit", "actions"]}

    def hud_mode():
        s_ = state.get("session")
        return (s_.mode if s_ and s_.ended is None else mode_var.get()) or "Hunting"

    def hud_stat_list():
        """Je Modus eigene HUD-Werte (Hunting = bisherige Liste)."""
        m_ = hud_mode()
        s_ = state.get("session")
        if m_ == "Hunting" and s_ and s_.ended is None and s_.pulls >= 3 and s_.pulls > 2 * len(s_.kills) \
                and hcfg.get("stats_per_mode", True):
            return ["bottles", "bottles_h", "sweat_pull", "profit", "mu_part", "mu_profit"]   # Swunten
        if m_ == "Hunting" or not hcfg.get("stats_per_mode", True):
            return hcfg["stats"]
        return hcfg.setdefault("stats_mode", {}).setdefault(m_, list(MODE_STATS.get(m_, hcfg["stats"])))

    def build_hud():
        for w in hud_body.winfo_children():
            w.destroy()
        hud_state["tiles"].clear()
        hud_state["mode"] = hud_mode()
        hud_head.pack_forget()
        keys = [k for k in hud_stat_list() if k in HUD_STATS]
        hud_state["keys"] = keys
        if hcfg.get("layout", "bar") == "bar":
            # schmale Leiste wie bei Artemis: Griff | Logo | Zeit | Play | Loadout | Werte | x
            hud_body.pack(fill="both", padx=4, pady=3)
            tk.Label(hud_body, text="⠿", bg=HBG, fg=DIM, font=("Segoe UI", 11), cursor="fleur").pack(side="left")
            tk.Label(hud_body, text="ET", bg=HBG, fg=ACC, font=("Segoe UI Black", 11)).pack(side="left", padx=(2, 8))
            hud_state["clock"] = tk.Label(hud_body, text="00:00:00", bg=HBG, fg=FG, font=("Consolas", 10, "bold"))
            hud_state["clock"].pack(side="left")
            hud_state["play"] = tk.Label(hud_body, text=" ▶ ", bg="#1b2a3a", fg="#7fb6ff",
                                         font=("Segoe UI", 9, "bold"), cursor="hand2")
            hud_state["play"].pack(side="left", padx=6)
            hud_state["lo"] = tk.Label(hud_body, text="", bg="#1b1e23", fg=FG, font=("Segoe UI", 8), padx=6)
            hud_state["lo"].pack(side="left", padx=(0, 8))
            for key in keys:
                tk.Label(hud_body, text=SHORT.get(key, key).upper(), bg=HBG, fg=DIM,
                         font=("Segoe UI", 7)).pack(side="left", padx=(8, 3))
                v = tk.Label(hud_body, text="–", bg=HBG, fg=FG, font=("Segoe UI Semibold", 11))
                v.pack(side="left")
                hud_state["tiles"][key] = v
            x = tk.Label(hud_body, text=" × ", bg=HBG, fg=DIM, font=("Segoe UI", 10), cursor="hand2")
            x.pack(side="left", padx=(10, 0))
            x.bind("<Button-1>", lambda e: (toggle_hud(), "break")[1])
            hud_state["lo"].bind("<Button-1>", lambda e: (loadout_menu(e), "break")[1])
            hud_state["play"].bind("<Button-1>", lambda e: (hud_play(), "break")[1])
        else:
            hud_state["clock"] = hud_state["play"] = hud_state["lo"] = None
            hud_head.pack(fill="x", padx=8, pady=(4, 0))
            hud_body.pack(fill="both", padx=6, pady=(0, 6))
            for i, key in enumerate(keys):
                f = tk.Frame(hud_body, bg=HBG)
                f.grid(row=i // 2, column=i % 2, sticky="w", padx=4, pady=1)
                tk.Label(f, text=HUD_STATS[key][0], bg=HBG, fg=DIM, font=("Segoe UI", 7)).pack(anchor="w")
                v = tk.Label(f, text="–", bg=HBG, fg=FG, font=("Segoe UI Semibold", 12), width=11, anchor="w")
                v.pack(anchor="w")
                hud_state["tiles"][key] = v
        for w in all_children(hud):
            if w in (hud_state.get("play"), hud_state.get("lo")):
                continue
            w.bind("<ButtonPress-1>", hud_press, add="+")
            w.bind("<B1-Motion>", hud_move)
            w.bind("<ButtonRelease-1>", hud_release)
            w.bind("<Button-3>", hud_menu)
        hud.geometry("")

    def hud_press(e):
        hud_state["drag"] = (e.x_root - hud.winfo_x(), e.y_root - hud.winfo_y())

    def hud_move(e):
        dx, dy = hud_state["drag"]
        hud.geometry(f"+{e.x_root - dx}+{e.y_root - dy}")

    def hud_release(_e):
        hcfg["x"], hcfg["y"] = hud.winfo_x(), hud.winfo_y()
        save_config(cfg)

    def loadout_menu(e):
        m = tk.Menu(hud, tearoff=0)
        for n in ["(keins)"] + sorted(loadouts):
            m.add_command(label=n, command=lambda n=n: (lo_var.set(n), apply_loadout()))
        m.tk_popup(e.x_root, e.y_root)

    def toggle_stat(key):
        lst_ = hud_stat_list()
        if key in lst_:
            lst_.remove(key)
        else:
            lst_.append(key)
        save_config(cfg)
        build_hud()

    def toggle_hud(_=None):
        hcfg["visible"] = not hcfg["visible"]
        hud.deiconify() if hcfg["visible"] else hud.withdraw()
        save_config(cfg)

    def hud_menu(e):
        m = tk.Menu(hud, tearoff=0)
        for key, (label, _) in HUD_STATS.items():
            var = tk.BooleanVar(value=key in hud_stat_list())
            m.add_checkbutton(label=label, variable=var, command=lambda k=key: toggle_stat(k))
        m.add_separator()
        m.add_command(label="Layout: Leiste" if hcfg.get("layout") != "bar" else "Layout: Kacheln",
                      command=lambda: (hcfg.__setitem__("layout", "grid" if hcfg.get("layout") == "bar" else "bar"),
                                       save_config(cfg), build_hud()))
        muv = tk.BooleanVar(value=cfg.get("mu_autoscan", True))
        m.add_checkbutton(label="MU automatisch lesen (Auktion / Item-Info im Spiel)", variable=muv,
                          command=lambda: (cfg.__setitem__("mu_autoscan", not cfg.get("mu_autoscan", True)),
                                           save_config(cfg)))
        swv = tk.BooleanVar(value=cfg.get("swunt_alarm", False))
        m.add_checkbutton(label=f"Swunt-Hinweis (Popup nach {cfg.get('swunt_idle_s', 20)} s ohne Sweat / bei Angriff)",
                          variable=swv, command=lambda: (cfg.__setitem__("swunt_alarm", not cfg.get("swunt_alarm", False)),
                                                         save_config(cfg)))

        def set_idle_():
            v_ = simpledialog.askinteger("Swunt-Wecker", "Nach wie vielen Sekunden ohne Sweat piepen?",
                                         initialvalue=int(cfg.get("swunt_idle_s", 20)), minvalue=5, maxvalue=300)
            if v_:
                cfg["swunt_idle_s"] = v_
                save_config(cfg)
        m.add_command(label="   Swunt-Wecker: Sekunden einstellen …", command=set_idle_)
        pv = tk.BooleanVar(value=hcfg["popup"])
        m.add_checkbutton(label="Popups (Kill / Claim / Fang / Global)", variable=pv,
                          command=lambda: (hcfg.__setitem__("popup", not hcfg["popup"]), save_config(cfg)))
        pm = tk.Menu(m, tearoff=0)
        for a_ in ("hud", "oben rechts", "unten rechts", "Mitte oben"):
            pm.add_command(label=("✓ " if hcfg.get("popup_anchor", "hud") == a_ else "   ")
                           + ("unter dem HUD" if a_ == "hud" else a_),
                           command=lambda a_=a_: (hcfg.__setitem__("popup_anchor", a_), save_config(cfg),
                                                  toast("Test", "Position", "+1.23 PED", "So sieht das Popup aus",
                                                        [("Shrapnel ×1230", "0.1230")], GOOD, 1.4)))
        pm.add_separator()
        for sec in (3, 5, 8):
            pm.add_command(label=("✓ " if hcfg.get("popup_secs", 4) == sec else "   ") + f"{sec} Sekunden",
                           command=lambda sec=sec: (hcfg.__setitem__("popup_secs", sec), save_config(cfg)))
        sv_ = tk.BooleanVar(value=hcfg.get("popup_sound", True))
        pm.add_checkbutton(label="Ton bei großen Treffern", variable=sv_,
                           command=lambda: (hcfg.__setitem__("popup_sound", not hcfg.get("popup_sound", True)),
                                            save_config(cfg)))
        m.add_cascade(label="Popup-Einstellungen", menu=pm)
        for a in (0.6, 0.75, 0.85, 1.0):
            m.add_command(label=f"Transparenz {int(a * 100)}%",
                          command=lambda a=a: (hud.attributes("-alpha", a), hcfg.__setitem__("alpha", a),
                                               save_config(cfg)))
        m.add_separator()
        m.add_command(label="Hauptfenster zeigen", command=lambda: (root.deiconify(), root.lift()))
        m.add_command(label=f"HUD ausblenden ({cfg.get('hotkey_toggle_hud', 'F10')})", command=toggle_hud)
        m.tk_popup(e.x_root, e.y_root)

    def hud_update(s):
        if (hud_state.get("mode") and hud_state["mode"] != hud_mode()) or \
                hud_state.get("keys") != [k for k in hud_stat_list() if k in HUD_STATS]:
            build_hud()          # Modus gewechselt / Swunten erkannt -> passende Werte zeigen
        ledger_refresh()
        if not hcfg["visible"]:
            return
        if hud_state.get("lo") is not None:
            hud_state["lo"].config(text=(lo_var.get() if lo_var.get() in loadouts else "kein Loadout") + " ▾")
        if hud_state.get("play") is not None:
            running = bool(s and s.ended is None and not s.paused)
            hud_state["play"].config(text=" ⏸ " if running else " ▶ ")
            hud_state["clock"].config(text=fmt_time(s.elapsed) if s else "00:00:00")
        if not s:
            hud_head.config(text="Entropia Tracker – keine Session (▶ oder Start)")
            return
        state_txt = "⏸ Pause" if s.paused else ("■ beendet" if s.ended else "● läuft")
        hud_head.config(text=f"{s.mode}  {('· ' + s.loadout) if s.loadout else ''}  {state_txt}")
        for key, lab in hud_state["tiles"].items():
            txt, col = HUD_STATS[key][1](s)
            lab.config(text=txt, fg=col)

    # ---------------------------------------------------------------- Popups ("Toasts")
    toasts = []          # aktive Popups, neuestes zuerst
    POP_W = 270

    def toast_anchor():
        """Ankerpunkt (x, y, richtung) fuer den Popup-Stapel."""
        mode_ = hcfg.get("popup_anchor", "hud")
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        if mode_ == "oben rechts":
            return sw - POP_W - 20, 60, 1
        if mode_ == "unten rechts":
            return sw - POP_W - 20, sh - 80, -1
        if mode_ == "Mitte oben":
            return sw // 2 - POP_W // 2, 40, 1
        try:
            if hcfg["visible"]:
                return hud.winfo_x(), hud.winfo_y() + hud.winfo_height() + 6, 1
        except tk.TclError:
            pass
        return sw - POP_W - 20, 60, 1

    def place_toasts():
        x, y, d = toast_anchor()
        for t in toasts:
            try:
                h = t["win"].winfo_reqheight()
                yy = y if d > 0 else y - h
                t["win"].geometry(f"{POP_W}x{h}+{x}+{yy}")
                y += d * (h + 6)
            except tk.TclError:
                pass

    def close_toast(t):
        if t in toasts:
            toasts.remove(t)
        try:
            t["win"].destroy()
        except tk.TclError:
            pass
        place_toasts()

    def fade(t, a, target, step, then=None):
        try:
            a = a + step
            if (step > 0 and a >= target) or (step < 0 and a <= target):
                t["win"].attributes("-alpha", target)
                if then:
                    then()
                return
            t["win"].attributes("-alpha", a)
            root.after(25, lambda: fade(t, a, target, step, then))
        except tk.TclError:
            pass

    def toast(kind, title, value, sub="", lines=(), color=None, mult=None, secs=None, hero=False, force=False):
        """kind: Kill/Claim/Fang/Global. lines: [(links, rechts)]. mult: Multiplikator fuer Balken."""
        if not hcfg.get("popup", True) and not force:
            return
        color = color or BLUE
        win = tk.Toplevel(root)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        try:
            win.attributes("-alpha", 0.0)
        except tk.TclError:
            pass
        win.configure(bg=color)
        inner = tk.Frame(win, bg=HBG)
        inner.pack(fill="both", expand=True, padx=(4, 1), pady=1)
        hd = tk.Frame(inner, bg=HBG)
        hd.pack(fill="x", padx=10, pady=(7, 0))
        tk.Label(hd, text=kind.upper(), bg=HBG, fg=color, font=("Segoe UI Black", 8)).pack(side="left")
        tk.Label(hd, text=title, bg=HBG, fg=DIM, font=("Segoe UI", 8)).pack(side="left", padx=6)
        x_ = tk.Label(hd, text="✕", bg=HBG, fg=DIM, cursor="hand2", font=("Segoe UI", 8))
        x_.pack(side="right")
        vf = tk.Frame(inner, bg=HBG)
        vf.pack(fill="x", padx=10)
        tk.Label(vf, text=value, bg=HBG, fg=color, font=("Segoe UI Black", 20 if hero else 15)).pack(side="left")
        if mult is not None:
            tk.Label(vf, text=f"{mult:.1f}×", bg=HBG, fg=color,
                     font=("Segoe UI Black", 14 if hero else 11)).pack(side="right", pady=(6, 0))
        if sub:
            tk.Label(inner, text=sub, bg=HBG, fg=FG, font=("Segoe UI", 8), anchor="w",
                     justify="left").pack(fill="x", padx=10)
        if mult is not None:     # Balken: 1x = halbe Breite, ab 2x voll
            bar = tk.Canvas(inner, height=4, bg="#1b1f25", highlightthickness=0, width=POP_W - 30)
            bar.pack(fill="x", padx=10, pady=(4, 0))
            frac = max(0.02, min(1.0, mult / 2))
            bar.create_rectangle(0, 0, int((POP_W - 30) * frac), 4, fill=color, outline="")
            bar.create_line((POP_W - 30) // 2, 0, (POP_W - 30) // 2, 4, fill="#5a6270")
        for l_, r_ in list(lines)[:4]:
            row = tk.Frame(inner, bg=HBG)
            row.pack(fill="x", padx=10)
            tk.Label(row, text=l_[:30], bg=HBG, fg=DIM, font=("Segoe UI", 8)).pack(side="left")
            tk.Label(row, text=r_, bg=HBG, fg=FG, font=("Consolas", 8)).pack(side="right")
        tk.Frame(inner, bg=HBG, height=6).pack()
        t = {"win": win}
        toasts.insert(0, t)
        while len(toasts) > int(hcfg.get("popup_max", 4)):
            close_toast(toasts[-1])
        for w_ in [win, inner, hd, vf] + list(inner.winfo_children()):
            try:
                w_.bind("<Button-1>", lambda e, t_=t: close_toast(t_))
            except tk.TclError:
                pass
        win.update_idletasks()
        place_toasts()
        target = float(hcfg.get("popup_alpha", 0.94))
        fade(t, 0.0, target, 0.12)
        dur = (secs or float(hcfg.get("popup_secs", 4))) * (2 if hero else 1)
        root.after(int(dur * 1000), lambda: fade(t, target, 0.0, -0.08, lambda: close_toast(t)))
        if hero and hcfg.get("popup_sound", True):
            root.bell()

    def alarm_sound(kind="warn"):
        if not cfg.get("swunt_alarm", False) or not cfg.get("swunt_sound", False):
            return
        if os.name == "nt":
            def b_():
                try:
                    import winsound
                    for f_ in ((880, 1100) if kind == "warn" else (1300, 900, 1300)):
                        winsound.Beep(f_, 180)
                except Exception:
                    pass
            threading.Thread(target=b_, daemon=True).start()
        else:
            root.bell()

    sw = {"alarmed": 0.0, "dmg": 0.0, "dmg_t": 0.0}

    def swunt_tick():
        """Swunt-Wecker: piept, wenn seit X s kein Sweat mehr kam (Mob leer/tot/weggelaufen)
        oder wenn du beim Swunten Schaden bekommst."""
        s = state["session"]
        if not (s and s.active and cfg.get("swunt_alarm", False)):
            return
        last = parser.last_sweat_wall
        now = time.time()
        if not last or now - last > 600:
            sw["dmg"] = s.damage_taken
            return
        gap = now - last
        idle = float(cfg.get("swunt_idle_s", 20))
        if gap >= idle and sw["alarmed"] != last:
            sw["alarmed"] = last
            alarm_sound("warn")
            toast("Swunt", "Kein Sweat mehr", f"{gap:.0f} s", sub="Mob leer, tot oder weg? Nächsten Mob suchen.",
                  color=BAD, secs=8, force=True)
        if s.damage_taken > sw["dmg"] + 0.01 and gap < 60 and now - sw["dmg_t"] > 10:
            sw["dmg_t"] = now
            alarm_sound("hit")
            toast("Swunt", "Du wirst angegriffen!", f"-{s.damage_taken - sw['dmg']:.0f} HP",
                  sub="Heilen oder Mob wechseln", color=BAD, secs=6, force=True)
        sw["dmg"] = s.damage_taken

    def show_popup(idx):
        s = state["session"]
        if not s or not hcfg["popup"] or idx >= len(s.kills) or s.mode != "Hunting":
            return
        t, v, c = s.kills[idx]
        if v < float(cfg.get("popup_min_ped", 0.01)):
            return
        m = v / c if c > 0 else None
        ok = m is None or m >= 1
        col = "#ffd24a" if (m or 0) >= 5 else pc(ok)
        # Items dieses Kills (gleiche Sekunde bzw. Kill-Fenster)
        items = [(f"{it} ×{q:g}", f"{val:.4f}") for ts_, it, q, val in list(s.recent) if ts_ >= t][:4]
        n = idx + 1
        avg = s.avg_loot_per_kill
        sub = f"Kosten {fmt_ped(c)} PED · Ø Kill {fmt_ped(avg)}" if c > 0 else "Kosten unbekannt"
        toast("Kill", f"#{n} · {t}", f"+{fmt_ped(v)} PED", sub, items, col, m, hero=(m or 0) >= 5)

    def popup_claim(cid):
        con = mine_db()
        con.row_factory = sqlite3.Row
        r = con.execute("SELECT * FROM mining_claims WHERE id=?", (cid,)).fetchone()
        con.close()
        if not r:
            return
        r = dict(r)
        est = est_value(r["resource"], r["amount"] or 0, r["tt"] or 0, led["prices"])
        mu, _, src = led["prices"].resolve(r["resource"])
        cost = mining_cost_per_drop()
        lines = [("Menge", f"{r['amount'] or 0:g} Stk"), ("TT", f"{r['tt'] or 0:.4f}"),
                 ("Markup", f"{mu:.0f} % ({src})")]
        if r.get("depth") or r.get("size"):
            lines.append((r.get("size") or "", f"Tiefe {r['depth']:g} m" if r.get("depth") else ""))
        m = est / cost if cost > 0 else None
        hero = (r["tt"] or 0) >= 5 or (m or 0) >= 10
        toast("Claim", r["ts"][11:], f"+{est:.2f} PED", r["resource"] + (f" · {r['deed']}" if r.get("deed") else ""),
              lines, "#ffd24a" if hero else GOOD, m, hero=hero)

    def popup_fish(item, qty, est):
        if item in ("Baitfish", "Fish Scrap") or "Oil" in item:
            return
        f = FISH_DB.get(item)
        rare = f and f["rarity"] <= 0.1
        lines = []
        if f:
            lines = [("Seltenheit", f"{f['rarity']:.2f}"), ("Zeitfenster", "ganztags" if f["allday"] else f["win_txt"]),
                     ("Gewässer", ", ".join(f["water"]))]
        g = game_now()
        toast("Fang", datetime.now().strftime("%H:%M:%S") + (f" · Spielzeit {fmt_gmin(g)}" if g is not None else ""),
              f"+{est:.2f} PED", f"{item} ×{qty:g}" + ("  ★ selten!" if rare else ""), lines,
              "#ffd24a" if rare else "#4dd0e1", hero=bool(rare))

    def popup_global(target, value, hof):
        toast("Hall of Fame" if hof else "Global", datetime.now().strftime("%H:%M:%S"), f"{value:.0f} PED",
              target, (), "#ffd24a", hero=True, secs=8)

    build_hud()
    if not hcfg["visible"]:
        hud.withdraw()

    root.protocol("WM_DELETE_WINDOW", on_close)
    refresh_loadout_list()
    if RESTART_FLAG.exists():
        try:
            fl = json.loads(RESTART_FLAG.read_text(encoding="utf-8"))
            state["restart_log_pos"] = fl.get("log_pos")
            state["auto_restarted"] = True
        except (OSError, json.JSONDecodeError):
            pass
        try:
            RESTART_FLAG.unlink()
        except OSError:
            pass
    if state.get("auto_restarted"):
        try_resume()          # sofort, bevor der Log weitergelesen wird
    else:
        root.after(300, try_resume)
    root.after(3000, watch_update)
    root.after(50, lambda: show_page("live"))
    root.after(30000, autosave_loop)
    def show_mu_tt():
        """Hotkey: Loot der laufenden Session als TT und mit Markup anzeigen."""
        s_ = state["session"]
        if not s_ or not s_.loot_value:
            toast("Info", "MU / TT", "noch kein Loot", sub="Session starten und looten", color=DIM, secs=4, force=True)
            return
        pb = led["prices"]
        tt = sum(s_.loot_value.values())
        mv = session_est(s_)
        rows_ = []
        for it_, v_ in sorted(s_.loot_value.items(), key=lambda kv: -est_value(kv[0], s_.loot_qty[kv[0]], kv[1], pb)):
            mu_, unit_, src_ = pb.resolve(it_)
            val_ = est_value(it_, s_.loot_qty[it_], v_, pb)
            mu_txt = f"{val_ / v_ * 100:.0f}%" if v_ > 0 else ("Stk-Preis" if unit_ else f"{mu_:.0f}%")
            rows_.append((f"{it_[:22]} ×{s_.loot_qty[it_]}", f"{v_:.2f} TT · {mu_txt} · {val_:.2f}"))
        cost_ = s_.cost
        sub_ = (f"TT {tt:.2f} PED · mit MU {mv:.2f} PED (+{mv - tt:.2f})"
                + (f"\nKosten {cost_:.2f} · Rückfluss TT {tt / cost_ * 100:.0f}% · MU {mv / cost_ * 100:.0f}%"
                   if cost_ > 0 else ""))
        toast("Info", "Loot: TT / MU", f"{mv:.2f} PED", sub=sub_, lines=rows_[:8],
              color=GOOD if cost_ <= 0 or mv >= cost_ else BAD, secs=12, force=True)

    mu_scan = {"busy": False, "t": 0.0}

    def mu_scan_names():
        names_ = set(MINING_RESOURCES) | set(inv_price_map().keys())
        names_ |= {n.replace(" Stone", " Ingot").replace(" Ore", " Ingot") for n in MINING_RESOURCES}
        try:
            names_ |= set(nexus.names.keys())       # alle Item-Namen von Nexus (klein geschrieben)
        except Exception:
            pass
        return names_

    def auction_scan(quiet=False):
        """Hotkey / automatisch: Markups vom Bildschirm lesen (Auktion, Item-Info, Markt) und speichern."""
        if mu_scan["busy"]:
            return
        mu_scan["busy"] = True
        mu_scan["t"] = time.time()
        if not quiet:
            set_status("Lese Markups vom Bildschirm …")
        names_ = mu_scan_names()

        def work():
            try:
                ln_ = ocr.find_lines()
                gm_ = game_rect()
                if gm_:   # nur das Spielfenster auswerten (keine anderen Monitore/Fenster)
                    ln_ = [l_ for l_ in ln_ if gm_[0] <= l_[0] < gm_[2] and gm_[1] <= l_[1] < gm_[3]]
                hits_ = parse_market_price(ln_, names_, cfg.get("markup_window", "markup_30d"))
                if not hits_ and not quiet:      # allgemeine Suche nur auf Tastendruck (sonst Fehltreffer im Chat)
                    hits_ = parse_auction_mu(ln_, names_)
                eq_ = detect_equipped(ln_, gm_, equip_names(), state.get("own_tools") or ())
                try:   # Diagnose: Zeilen unten in der Mitte (dort steht die ausgeruestete Waffe)
                    x0_, y0_, x1_, y1_ = gm_ or (0, 0, 1920, 1080)
                    (APP_DIR / "equip_debug.txt").write_text(
                        f"{datetime.now():%H:%M:%S} erkannt: {eq_}\n" + "\n".join(
                            f"{l_[0]},{l_[1]};{l_[4]}" for l_ in ln_
                            if l_[1] > y0_ + (y1_ - y0_) * 0.85 and x0_ + (x1_ - x0_) * 0.25 < l_[0] < x0_ + (x1_ - x0_) * 0.65),
                        encoding="utf-8")
                except OSError:
                    pass
                if eq_:
                    q.put(("equipped", eq_))

            except Exception:
                hits_ = {}
            q.put(("auction_done", (hits_, quiet)))
        threading.Thread(target=work, daemon=True).start()

    def equip_names():
        """Namen moeglicher Werkzeuge/Waffen: Loadout-Items + Waffen/Werkzeug/Angeln aus dem Konto-Inventar."""
        n_ = set()
        for lo_ in loadouts.values():
            if lo_.get("auto"):
                continue
            for it_ in lo_.get("items", []):
                if it_.get("slot") in ("Waffe", "Finder", "Angelrute", "Heilung", "Extraktor", "Sonstiges"):
                    n_.add(it_.get("name") or "")
        for nm_, (cat_, _l) in account_inv_map().items():
            if cat_ in ("Waffen", "Werkzeug", "Angeln"):
                n_.add(nm_)
        state["own_tools"] = set(n_)
        if "nx_tools" not in state:     # alle Waffen/Finder/Ruten aus dem Nexus-Cache (einmal laden)
            tl_ = set()
            for c_ in ("weapons", "finders", "fishingrods", "medicaltools", "excavators"):
                try:
                    rows_ = nexus.cats.get(c_) or nexus._read(f"cat_{c_}", 1e9)[0] or []
                except Exception:
                    rows_ = []
                tl_ |= {ItemDB.name_of(r_) for r_ in rows_ if ItemDB.name_of(r_)}
            state["nx_tools"] = tl_
        n_ |= state["nx_tools"]
        return {x for x in n_ if x}

    def attachments_of(name):
        """Anbauteile (Amp, Scope, Sight ...) an einer Waffe laut letztem Konto-Import -> [(slot, item)]."""
        out = []
        for it_, (_cat, lst_) in account_inv_map().items():
            for c_, _q, _v in lst_:
                if ">" in (c_ or "") and c_.split(">", 1)[1].strip().lower() == name.lower():
                    low_ = it_.lower()
                    slot_ = "Scope/Sight" if any(k in low_ for k in ("sight", "scope", "surveyor")) else \
                        ("Amp" if any(k in low_ for k in ("omegaton b", "spark la", "amp", "amplifier")) else None)
                    if slot_:
                        out.append((slot_, it_))
        return out

    def ensure_attachments(ln_, name):
        """Fehlen im Loadout Amps/Visiere, die laut Konto an der Waffe stecken -> mit Nexus-Kosten ergaenzen."""
        att_ = attachments_of(name)
        lo_ = loadouts.get(ln_) or {}
        have_ = {(it_.get("name") or "").lower() for it_ in lo_.get("items", [])}
        miss_ = [(sl_, it_) for sl_, it_ in att_ if it_.lower() not in have_]
        if not miss_:
            return

        def work():
            rows_out = []
            for sl_, it_ in miss_:
                try:
                    rs_ = nexus.search(sl_, it_)
                except Exception:
                    rs_ = []
                r_ = next((x for x in rs_ if (ItemDB.name_of(x) or "").lower() == it_.lower()), None)
                rows_out.append((sl_, it_, r_))
            q.put(("equip_att", (ln_, rows_out)))
        threading.Thread(target=work, daemon=True).start()

    def equip_att(payload):
        ln_, rows_out = payload
        lo_ = loadouts.get(ln_)
        if not lo_:
            return
        added_ = []
        for sl_, it_, r_ in rows_out:
            d_, a_ = ItemDB.extract_costs(r_) if r_ else (None, None)
            mu_, _src = suggest_mu(it_)
            lo_["items"].append({"slot": sl_, "name": it_, "decay_pec": float(d_ or 0), "ammo_burn": float(a_ or 0),
                                 "extra_ped": 0.0, "mu_pct": mu_})
            added_.append(it_)
        save_loadouts(loadouts)
        refresh_loadout_list()
        if lo_var.get() == ln_:
            apply_loadout()
        set_status(f"Anbauteile ins Loadout „{ln_}“ übernommen: " + ", ".join(added_))

    def equip_switch(name):
        """Ausgeruestetes Item erkannt -> passendes Loadout aktivieren oder aus Nexus-Daten anlegen."""
        if not cfg.get("auto_loadout", True) or not name or state.get("equip_last") == name:
            return
        state["equip_last"] = name
        cur_ = loadouts.get(lo_var.get()) or {}
        if any((it_.get("name") or "").lower() == name.lower() for it_ in cur_.get("items", [])):
            return
        for ln_, lo_ in loadouts.items():
            if any((it_.get("name") or "").lower() == name.lower()
                   and it_.get("slot") in ("Waffe", "Finder", "Angelrute", "Sonstiges")
                   for it_ in lo_.get("items", [])):
                lo_var.set(ln_)
                apply_loadout()
                set_status(f"Ausgerüstet erkannt: {name} → Loadout „{ln_}“ aktiv")
                ensure_attachments(ln_, name)
                return
        cat_ = (account_inv_map().get(name) or [item_category(name)])[0]
        low_ = name.lower()
        if cat_ == "Waffen" and not any(k in low_ for k in ("omegaton b", "spark la", "surveyor", "temposight")):
            slot_, mode_ = "Waffe", "Hunting"
        elif "finder" in low_:
            slot_, mode_ = "Finder", "Mining"
        elif cat_ == "Angeln" and any(k in low_ for k in ("angler", "rod", "surfcaster", "castermaster")):
            slot_, mode_ = "Angelrute", "Fishing"
        elif low_.startswith("vse") or "sweat extractor" in low_:
            slot_, mode_ = "Sonstiges", "Hunting"      # Swunten: Sweat-Werkzeug
        else:
            return

        def work():
            try:
                rows_ = nexus.search(slot_, name)
            except Exception:
                rows_ = []
            row_ = next((r_ for r_ in rows_ if (ItemDB.name_of(r_) or "").lower() == low_), None)
            q.put(("equip_new", (name, slot_, mode_, row_)))
        threading.Thread(target=work, daemon=True).start()

    def equip_new(payload):
        name, slot_, mode_, row_ = payload
        d_, a_ = ItemDB.extract_costs(row_) if row_ else (None, None)
        mu_, _src = suggest_mu(name)
        item_ = {"slot": slot_, "name": name, "decay_pec": float(d_ or 0), "ammo_burn": float(a_ or 0),
                 "extra_ped": 0.0, "mu_pct": mu_}
        ln_ = name if name not in loadouts else f"{name} (auto)"
        loadouts[ln_] = {"mode": mode_, "items": [item_], "auto": True}
        if mode_ == "Mining":   # vorhandenen Extraktor aus einem anderen Mining-Loadout mitnehmen
            ex_ = next((it_ for lo_ in loadouts.values() if lo_.get("mode") == "Mining"
                        for it_ in lo_.get("items", []) if it_.get("slot") == "Extraktor"), None)
            if ex_:
                loadouts[ln_]["items"].append(dict(ex_))
        save_loadouts(loadouts)
        refresh_loadout_list()
        lo_var.set(ln_)
        apply_loadout()
        set_status(f"Neues Loadout aus dem Spiel angelegt: „{ln_}“ ({slot_}) – "
                   + (f"Decay {d_} PEC, Ammo {a_}" if row_ else "Kosten bitte im Loadout eintragen (nicht auf Nexus gefunden)"))
        ensure_attachments(ln_, name)

    def game_rect():
        """Bildschirm-Rechteck des Spielfensters (links, oben, rechts, unten) oder None."""
        if os.name != "nt":
            return None
        try:
            import ctypes.wintypes as wt_
            u_ = ctypes.windll.user32
            hw_ = u_.GetForegroundWindow()
            if not foreground_is_game():
                return None
            r_ = wt_.RECT()
            u_.GetWindowRect(hw_, ctypes.byref(r_))
            return (r_.left, r_.top, r_.right, r_.bottom)
        except Exception:
            return None

    def game_foreground():
        return foreground_is_game()

    def mu_autoscan_tick():
        if cfg.get("mu_autoscan", True) and not mu_scan["busy"] and \
                time.time() - mu_scan["t"] >= float(cfg.get("mu_autoscan_s", 8)) and game_foreground():
            auction_scan(quiet=True)

    def auction_done(payload):
        hits, quiet = payload if isinstance(payload, tuple) else (payload, False)
        mu_scan["busy"] = False
        if quiet:
            am_ = cfg.setdefault("auction_mu", {})
            new_ = {n_: v_ for n_, v_ in hits.items() if not am_.get(n_) or abs(am_[n_][0] - v_) > 0.05}
            if new_:
                d_ = datetime.now().strftime("%d.%m.")
                for n_, v_ in new_.items():
                    am_[n_] = [round(v_, 1), d_]
                save_config(cfg)
                set_status("MU aus dem Spiel übernommen: " + ", ".join(f"{n_} {v_:.1f} %" for n_, v_ in
                                                                        list(new_.items())[:4]))
            return
        if not hits:
            toast("Info", "Auktion lesen", "nichts erkannt", color=DIM, secs=6,
                  sub="Auktion/Markt öffnen, Item suchen, sodass Name + Markup-% sichtbar sind, dann "
                      f"{cfg.get('hotkey_auction_scan', 'F5')} drücken", force=True)
            return
        d_ = datetime.now().strftime("%d.%m.")
        am_ = cfg.setdefault("auction_mu", {})
        for n_, v_ in hits.items():
            am_[n_] = [round(v_, 1), d_]
        save_config(cfg)
        toast("Info", "Markups übernommen", f"{len(hits)} Items",
              lines=[(n_[:24], f"{v_:.1f} %") for n_, v_ in list(hits.items())[:8]], color=GOOD, secs=8, force=True)
        try:
            show_page(state.get("page") or "live")
        except Exception:
            pass

    def start_hotkeys():
        GlobalHotkey(cfg.get("hotkey_add_action", "F9"), q).start()
        GlobalHotkey(cfg.get("hotkey_toggle_hud", "F10"), q, "toggle_hud").start()
        GlobalHotkey(cfg.get("hotkey_start_pause", "F8"), q, "start_pause").start()
        GlobalHotkey(cfg.get("hotkey_position", "F7"), q, "pos_hotkey").start()
        GlobalHotkey(cfg.get("hotkey_mu_tt", "F6"), q, "mu_tt").start()
        SurveyKeyWatcher(cfg, q).start()
        GlobalHotkey(cfg.get("hotkey_auction_scan", "F5"), q, "auction_scan").start()
    # nach Auto-Neustart kurz warten, bis die alte Instanz die Hotkeys freigegeben hat
    root.after(4000 if state.get("auto_restarted") else 10, start_hotkeys)

    def _selftest():
        ok, msg = db.selftest()
        q.put(("status", msg))
    threading.Thread(target=_selftest, daemon=True).start()
    if not cfg.get("purchases_scanned_2"):
        threading.Thread(target=scan_purchases, daemon=True).start()
    start_tailer()
    refresh()
    mi0_ = (cfg.get("map_images") or {}).get(cfg.get("planet", "Calypso")) or {}
    if mi0_.get("src") != "ripcraze" and cfg.get("planet", "Calypso") in RIPCRAZE_MAPS \
            and cfg.get("rc_auto") != cfg.get("planet", "Calypso"):
        cfg["rc_auto"] = cfg.get("planet", "Calypso")      # nur einmal automatisch versuchen
        save_config(cfg)
        root.after(4000, lambda: ripcraze_map(quiet=True))
    root.after(5000, mob_load_names)
    root.after(8000, lambda: inv_snapshot(force=True))
    root.mainloop()


if __name__ == "__main__":
    try:
        run_gui()
    except Exception:
        import traceback
        err = traceback.format_exc()
        (APP_DIR / "fehler.log").write_text(err, encoding="utf-8")
        print(err)
        if FROZEN or not sys.stdin or not sys.stdin.isatty():
            try:
                import tkinter.messagebox as _mb
                _mb.showerror(APP_NAME, "Fehler / Error – siehe fehler.log\n\n" + err[-800:])
            except Exception:
                pass
        else:
            input("Fehler – siehe oben bzw. fehler.log. Enter zum Schliessen...")
