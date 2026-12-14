import json
import os
import queue
import re
import sys
import threading
import time
import traceback
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

import fitz
import requests

try:  # texte net sur les écrans Windows haute densité
    import ctypes
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
except Exception:
    pass

APP_NAME = "Ethique-QCM"
DEFAULT_MODELS = [
    "openai/gpt-4.1",
    "anthropic/claude-sonnet-4.5",
    "google/gemini-2.5-pro",
]
API_URL = "https://openrouter.ai/api/v1/chat/completions"
MAX_CHARS_PER_DOC = 42000

# --- Garde-fous anti-boucle ------------------------------------------------
MAX_OUTPUT_TOKENS = 16000   # plafond de sortie : un modèle ne peut plus "radoter" sans fin
MODEL_DEADLINE = 360        # secondes max par modèle (les 3 tournent en parallèle)
CONNECT_TIMEOUT = 20        # secondes pour établir la connexion
STALL_TIMEOUT = 60          # secondes sans aucun octet reçu = on arrête
REASONING_RE = re.compile(r"(gemini-2\.5|gemini-3|gpt-5|/o[134](-|$)|deepseek-r1|grok-4)")


def app_dir():
    p = Path(os.getenv("APPDATA", str(Path.home()))) / "EthiqueQCM"
    p.mkdir(parents=True, exist_ok=True)
    return p


CONFIG_PATH = app_dir() / "config.json"
HISTORY_PATH = app_dir() / "sessions.json"
LIB_DIR = app_dir() / "library"
LIB_DIR.mkdir(parents=True, exist_ok=True)


def load_config():
    default = {"api_key": "", "models": DEFAULT_MODELS[:]}
    try:
        if CONFIG_PATH.exists():
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            default.update(data)
            if len(default.get("models", [])) != 3:
                default["models"] = DEFAULT_MODELS[:]
    except Exception:
        pass
    return default


def save_config(config):
    CONFIG_PATH.write_text(json.dumps(config, indent=2, ensure_ascii=False), encoding="utf-8")


# --- Bibliothèque : les QCM restent dans l'application ----------------------
def lib_list():
    items = []
    for p in LIB_DIR.glob("*.json"):
        try:
            items.append(json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            pass
    return sorted(items, key=lambda i: i.get("id", ""), reverse=True)


def lib_save(item):
    (LIB_DIR / f"{item['id']}.json").write_text(json.dumps(item, indent=2, ensure_ascii=False), encoding="utf-8")


def lib_delete(item):
    try:
        (LIB_DIR / f"{item['id']}.json").unlink()
    except OSError:
        pass


def pdf_text(path):
    doc = fitz.open(path)
    chunks = []
    for i, page in enumerate(doc):
        txt = page.get_text("text")
        if txt.strip():
            chunks.append(f"\n--- PAGE {i+1} ---\n{txt}")
    doc.close()
    result = "\n".join(chunks).strip()
    if len(result) < 80:
        raise ValueError("Aucun texte exploitable trouvé. Le PDF semble scanné ou protégé. Cette version nécessite un PDF avec texte sélectionnable.")
    if len(result) > MAX_CHARS_PER_DOC:
        result = result[:MAX_CHARS_PER_DOC] + "\n[Document tronqué pour respecter la limite de traitement.]"
    return result


class Cancelled(Exception):
    pass


class ApiError(Exception):
    def __init__(self, status, msg):
        super().__init__(msg)
        self.status = status


def extract_json(content):
    content = content.strip()
    content = re.sub(r"^```(?:json)?\s*", "", content)
    content = re.sub(r"\s*```$", "", content)
    try:
        data = json.loads(content)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", content, re.S)
        if not match:
            raise ValueError("Le modèle n'a pas renvoyé un JSON valide.")
        data = json.loads(match.group(0))
    if isinstance(data, list):
        data = {"questions": data}
    if not isinstance(data, dict):
        raise ValueError("Le modèle n'a pas renvoyé un JSON valide.")
    return data


def salvage_questions(text):
    """Récupère les questions complètes d'une réponse JSON coupée en plein milieu."""
    i = text.find('"questions"')
    j = text.find("[", i) if i >= 0 else -1
    if j < 0:
        raise ValueError("Réponse inexploitable.")
    dec, pos, out = json.JSONDecoder(), j + 1, []
    sep = re.compile(r"\s*,?\s*")
    while True:
        pos = sep.match(text, pos).end()
        if pos >= len(text) or text[pos] != "{":
            break
        try:
            obj, pos = dec.raw_decode(text, pos)
        except json.JSONDecodeError:
            break
        out.append(obj)
    if not out:
        raise ValueError("Réponse inexploitable.")
    return {"questions": out}


def _stream(api_key, payload, on_chars, cancel):
    """Appel en streaming : progression visible, annulation possible, durée bornée."""
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://github.com/",
        "X-Title": "Ethique QCM",
    }
    start, text, finish = time.time(), "", None
    try:
        with requests.post(API_URL, headers=headers, json=payload, stream=True,
                           timeout=(CONNECT_TIMEOUT, STALL_TIMEOUT)) as r:
            if r.status_code >= 400:
                raise ApiError(r.status_code, r.text[:600])
            r.encoding = "utf-8"
            for line in r.iter_lines(decode_unicode=True):
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                if time.time() - start > MODEL_DEADLINE:
                    finish = "deadline"
                    break
                if not line or not line.startswith("data:"):
                    continue  # lignes keep-alive d'OpenRouter
                chunk = line[5:].strip()
                if chunk == "[DONE]":
                    break
                try:
                    obj = json.loads(chunk)
                except json.JSONDecodeError:
                    continue
                if obj.get("error"):
                    raise ApiError(int(obj["error"].get("code", 500) or 500), str(obj["error"])[:600])
                ch = (obj.get("choices") or [{}])[0]
                piece = (ch.get("delta") or {}).get("content") or ""
                if piece:
                    text += piece
                    on_chars(len(text))
                if ch.get("finish_reason"):
                    finish = ch["finish_reason"]
    except (requests.exceptions.ReadTimeout, requests.exceptions.ChunkedEncodingError):
        if not text:
            raise RuntimeError("aucune réponse du modèle (délai dépassé).")
        finish = "stalled"
    return text, finish


def call_model(api_key, model, prompt, on_chars=None, cancel=None):
    payload = {
        "model": model,
        "temperature": 0.1,
        "max_tokens": MAX_OUTPUT_TOKENS,
        "stream": True,
        "messages": [
            {"role": "system", "content": "Tu es un assistant pédagogique rigoureux spécialisé en éthique. Tu dois distinguer les réponses certaines des réponses ambiguës. N'invente jamais une règle absente des documents."},
            {"role": "user", "content": prompt}
        ],
        "response_format": {"type": "json_object"}
    }
    if REASONING_RE.search(model):
        payload["reasoning"] = {"effort": "low"}  # limite la "réflexion" interminable
    cb = on_chars or (lambda n: None)
    try:
        text, finish = _stream(api_key, payload, cb, cancel)
    except ApiError as e:
        if e.status == 400:  # paramètre non géré par ce modèle : on réessaie sans
            payload.pop("response_format", None)
            payload.pop("reasoning", None)
        elif e.status in (429, 500, 502, 503, 504):
            time.sleep(4)
        else:
            raise RuntimeError(f"{model} : erreur API {e.status} — {e}")
        try:
            text, finish = _stream(api_key, payload, cb, cancel)
        except ApiError as e2:
            raise RuntimeError(f"{model} : erreur API {e2.status} — {e2}")
    partial = finish in ("length", "deadline", "stalled")
    try:
        data = extract_json(text)
    except Exception:
        try:
            data = salvage_questions(text)
            partial = True
        except Exception:
            raise ValueError("Le modèle n'a pas renvoyé un JSON valide" + (" (réponse coupée)." if partial else "."))
    data["_partial"] = partial
    return data


def _int(v, default):
    try:
        return int(v)
    except (TypeError, ValueError):
        m = re.search(r"\d+", str(v))
        return int(m.group(0)) if m else default


def normalize_questions(data):
    raw = data.get("questions", [])
    out = []
    for idx, q in enumerate(raw, 1):
        if not isinstance(q, dict):
            continue
        options = q.get("options", [])
        if isinstance(options, dict):
            options = [{"id": str(k), "text": str(v)} for k, v in options.items()]
        cleaned_options = []
        for j, opt in enumerate(options):
            if isinstance(opt, str):
                cleaned_options.append({"id": chr(65+j), "text": opt})
            else:
                oid = re.sub(r"[^A-Za-z0-9]", "", str(opt.get("id", ""))).upper() or chr(65+j)
                cleaned_options.append({"id": oid, "text": str(opt.get("text", ""))})
        if not cleaned_options:
            continue
        answers = q.get("correct_answers", [])
        if isinstance(answers, str):
            answers = re.split(r"[,; ]+", answers.strip())
        answers = [str(x).strip().upper() for x in answers if str(x).strip()]
        valid = {x["id"].upper() for x in cleaned_options}
        answers = [x for x in answers if x in valid]
        out.append({
            "number": _int(q.get("number", idx), idx),
            "question": str(q.get("question", "")).strip(),
            "options": cleaned_options,
            "correct_answers": answers,
            "explanation": str(q.get("explanation", "")).strip(),
            "confidence": str(q.get("confidence", "Faible")),
            "notes": str(q.get("notes", "")).strip()
        })
    return out


def analyze_with_three_models(api_key, models, exam_text, course_text, progress=None, cancel=None):
    prompt = f"""
Analyse cet ancien examen de QCM. Extrais toutes les questions dans l'ordre et toutes les propositions.
Pour CHAQUE question, détermine quelles propositions sont correctes en t'appuyant prioritairement sur le cours fourni.
Il peut y avoir une, plusieurs ou aucune réponse correcte. Ne suppose jamais qu'il n'y a qu'une seule réponse.
Si le cours ne permet pas de trancher, indique-le clairement dans notes et baisse confidence.
Réponds uniquement en JSON valide selon ce schéma :
{{
 "questions": [
  {{
   "number": 1,
   "question": "énoncé complet",
   "options": [{{"id":"A","text":"proposition"}}, {{"id":"B","text":"proposition"}}],
   "correct_answers": ["A","C"],
   "explanation": "raisonnement pédagogique concis",
   "confidence": "Élevée|Moyenne|Faible",
   "notes": "ambiguïté ou justification du niveau de confiance"
  }}
 ]
}}
Le champ correct_answers doit contenir uniquement les identifiants des propositions correctes.
N'ajoute aucune question qui n'existe pas dans l'examen.

COURS (priorité à ce document) :
{course_text or "[Aucun cours fourni. Utilise tes connaissances générales avec prudence et signale les incertitudes.]"}

EXAMEN :
{exam_text}
"""
    notify = progress or (lambda *a: None)

    def run(i, model):
        try:
            data = call_model(api_key, model, prompt, lambda n: notify(i, "chars", n), cancel)
            result = normalize_questions(data)
            if not result:
                raise ValueError("Aucune question structurée renvoyée.")
            notify(i, "done", len(result))
            warn = f"{model}: réponse coupée (délai ou longueur max), questions récupérées partiellement." if data.get("_partial") else None
            return i, model, result, None, warn
        except Cancelled:
            return i, model, None, None, None
        except Exception as e:
            notify(i, "fail", str(e))
            return i, model, None, f"{model}: {e}", None

    with ThreadPoolExecutor(max_workers=len(models)) as ex:  # les 3 modèles en parallèle
        outs = sorted(ex.map(lambda a: run(*a), enumerate(models)), key=lambda o: o[0])
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    results = [(m, r) for _, m, r, _, _ in outs if r]
    errors = [e for _, _, _, e, _ in outs if e]
    warnings = [w for *_, w in outs if w]
    if not results:
        raise RuntimeError("Les trois analyses ont échoué.\n" + "\n".join(errors))
    # Alignement par numéro de question ; on part du modèle qui en a extrait le plus.
    by_model = []
    for model, qs in results:
        d = {}
        for q in qs:
            d.setdefault(q["number"], q)
        by_model.append((model, d))
    base = list(max(by_model, key=lambda m: len(m[1]))[1].values())
    merged = []
    for q in base:
        votes = {}
        explanations = []
        n = 0
        for model, d in by_model:
            candidate = d.get(q["number"])
            if not candidate or not candidate.get("question"):
                continue
            n += 1
            for letter in candidate["correct_answers"]:
                votes[letter] = votes.get(letter, 0) + 1
            if candidate.get("explanation"):
                explanations.append(f"{model}: {candidate['explanation']}")
        majority = [letter for letter, count in votes.items() if count > n / 2]
        disagreement = []
        for letter, count in votes.items():
            if count not in (0, n):
                disagreement.append(f"{letter}: {count}/{n} modèles")
        q["suggested_answers"] = majority
        q["correct_answers"] = majority[:]
        q["explanation"] = "\n\n".join(explanations)
        q["model_votes"] = votes
        q["models_succeeded"] = n
        q["disagreement"] = disagreement
        if len(results) < 3:
            q["notes"] = (q.get("notes", "") + f" Analyse incomplète ({len(results)}/3 modèles). " + "; ".join(errors)).strip()
        elif disagreement:
            q["notes"] = (q.get("notes", "") + " Désaccord entre modèles : " + ", ".join(disagreement)).strip()
        if n < 2:
            q["confidence"] = "Faible"
        elif len(majority) == 0 or disagreement:
            q["confidence"] = "Faible"
        elif all(v == n for v in votes.values()):
            q["confidence"] = "Élevée"
        else:
            q["confidence"] = "Moyenne"
        merged.append(q)
    return merged, errors + warnings


# =============================== INTERFACE ==================================
C = dict(bg="#F3F4F8", card="#FFFFFF", side="#1E1B4B", side_on="#312E81", side_fg="#C7D2FE",
         primary="#4F46E5", primary_h="#4338CA", text="#111827", muted="#6B7280", border="#E5E7EB",
         ok="#15803D", ok_bg="#DCFCE7", ko="#B91C1C", ko_bg="#FEE2E2", warn="#B45309", warn_bg="#FEF3C7",
         sel_bg="#EEF2FF")
CONF = {"Élevée": (C["ok"], C["ok_bg"]), "Moyenne": (C["warn"], C["warn_bg"]), "Faible": (C["ko"], C["ko_bg"])}
FONT = "Segoe UI"


def F(size=10, bold=False):
    return (FONT, size, "bold" if bold else "normal")


class Btn(tk.Button):
    KINDS = {"primary": (C["primary"], "#FFFFFF", C["primary_h"]),
             "ghost": ("#E5E7EB", C["text"], "#D1D5DB"),
             "danger": (C["ko_bg"], C["ko"], "#FECACA")}

    def __init__(self, parent, text, command, kind="primary", **kw):
        self._bg, self._fg, self._hov = self.KINDS[kind]
        kw.setdefault("padx", 18)
        kw.setdefault("pady", 9)
        super().__init__(parent, text=text, command=command, bg=self._bg, fg=self._fg,
                         activebackground=self._hov, activeforeground=self._fg, relief="flat", bd=0,
                         font=F(10, True), cursor="hand2", disabledforeground="#9CA3AF", **kw)
        self.bind("<Enter>", lambda e: self["state"] == "normal" and self.config(bg=self._hov))
        self.bind("<Leave>", lambda e: self["state"] == "normal" and self.config(bg=self._bg))

    def enable(self, on=True):
        self.config(state="normal" if on else "disabled", bg=self._bg if on else "#E5E7EB",
                    cursor="hand2" if on else "arrow")


class Txt(tk.Label):
    def __init__(self, parent, text="", size=10, bold=False, color=None, bg=None, wrap=True, **kw):
        super().__init__(parent, text=text, font=F(size, bold), fg=color or C["text"],
                         bg=bg or parent["bg"], justify="left", anchor="w", **kw)
        if wrap:  # à packer avec fill="x"
            self.bind("<Configure>", lambda e: self.config(wraplength=max(e.width - 6, 80)))


def card(parent, **kw):
    return tk.Frame(parent, bg=C["card"], highlightbackground=C["border"], highlightthickness=1, **kw)


def chip(parent, text, fg, bg):
    return tk.Label(parent, text=text, font=F(9, True), fg=fg, bg=bg, padx=9, pady=2)


def head(parent, title, sub=""):
    tk.Label(parent, text=title, font=F(20, True), bg=parent["bg"], fg=C["text"]).pack(anchor="w")
    if sub:
        Txt(parent, sub, color=C["muted"]).pack(fill="x", pady=(4, 0))


class Scroll(tk.Frame):
    def __init__(self, parent):
        super().__init__(parent, bg=C["bg"])
        self.canvas = tk.Canvas(self, bg=C["bg"], highlightthickness=0)
        sb = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.inner = tk.Frame(self.canvas, bg=C["bg"])
        self.win = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfig(self.win, width=e.width))
        self.canvas.configure(yscrollcommand=sb.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

    def clear(self):
        for w in self.inner.winfo_children():
            w.destroy()
        self.canvas.yview_moveto(0)


NAV = [("settings", "Paramètres IA"), ("import", "Importer"), ("library", "Bibliothèque"),
       ("review", "Vérifier le corrigé"), ("quiz", "Examen")]


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Éthique QCM")
        self.geometry("1140x800")
        self.minsize(960, 660)
        self.configure(bg=C["bg"])
        self.config_data = load_config()
        self.exam_path = ""
        self.course_path = ""
        self.item = None
        self.questions = []
        self.run, self.pos, self.scores = [], 0, {}
        self.answered = False
        self.opts = {}
        self.page = ""
        self.review_vars = []
        self.rows = []
        self.events = queue.Queue()
        self.run_id = 0
        self.cancel = threading.Event()
        self.analyzing = False
        self.t0 = 0
        self._style()
        self._layout()
        self.bind_all("<MouseWheel>", self._wheel)
        self.bind_all("<Key>", self._key)
        self.bind_all("<Return>", self._enter)
        self.refresh_library()
        self.show("library" if lib_list() else ("settings" if not self.config_data.get("api_key") else "import"))
        self.after(200, self._poll)

    # ---------- squelette ----------
    def _style(self):
        s = ttk.Style(self)
        try:
            s.theme_use("clam")
        except Exception:
            pass
        s.configure("Horizontal.TProgressbar", troughcolor="#E5E7EB", background=C["primary"], bordercolor="#E5E7EB",
                    lightcolor=C["primary"], darkcolor=C["primary"], thickness=8)
        s.configure("TEntry", padding=7, fieldbackground="#FFFFFF", bordercolor=C["border"])
        s.configure("Vertical.TScrollbar", troughcolor=C["bg"], background="#CBD5E1", bordercolor=C["bg"],
                    arrowcolor=C["bg"], lightcolor="#CBD5E1", darkcolor="#CBD5E1")

    def _layout(self):
        side = tk.Frame(self, bg=C["side"], width=230)
        side.pack(side="left", fill="y")
        side.pack_propagate(False)
        tk.Label(side, text="Éthique QCM", font=F(17, True), fg="#FFFFFF", bg=C["side"]).pack(anchor="w", padx=22, pady=(26, 0))
        tk.Label(side, text="Examens corrigés par 3 IA", font=F(9), fg=C["side_fg"], bg=C["side"]).pack(anchor="w", padx=22, pady=(2, 24))
        self.nav = {}
        for key, label in NAV:
            b = tk.Label(side, text=label, anchor="w", font=F(11), fg=C["side_fg"], bg=C["side"], padx=22, pady=12, cursor="hand2")
            b.pack(fill="x")
            b.bind("<Button-1>", lambda e, k=key: self.show(k))
            b.bind("<Enter>", lambda e, k=key: self.nav[k].config(bg=C["side_on"]))
            b.bind("<Leave>", lambda e, k=key: self.nav[k].config(bg=C["side_on"] if self.page == k else C["side"]))
            self.nav[key] = b
        host = tk.Frame(self, bg=C["bg"])
        host.pack(side="left", fill="both", expand=True)
        host.grid_rowconfigure(0, weight=1)
        host.grid_columnconfigure(0, weight=1)
        self.pages = {}
        for key, _ in NAV:
            f = tk.Frame(host, bg=C["bg"], padx=30, pady=24)
            f.grid(row=0, column=0, sticky="nsew")
            self.pages[key] = f
        self._page_settings(self.pages["settings"])
        self._page_import(self.pages["import"])
        self._page_library(self.pages["library"])
        self._page_review(self.pages["review"])
        self._page_quiz(self.pages["quiz"])

    def show(self, page):
        self.page = page
        self.pages[page].tkraise()
        for k, b in self.nav.items():
            on = k == page
            b.config(bg=C["side_on"] if on else C["side"], fg="#FFFFFF" if on else C["side_fg"], font=F(11, on))

    def _wheel(self, e):
        w = self.winfo_containing(e.x_root, e.y_root)
        while w is not None and not isinstance(w, Scroll):
            w = w.master
        if w is not None:
            w.canvas.yview_scroll(int(-e.delta / 120), "units")

    def _key(self, e):
        if self.page != "quiz" or self.answered or not self.opts:
            return
        if isinstance(self.focus_get(), (ttk.Entry, tk.Entry, tk.Text)):
            return
        k = e.char.upper()
        if k in self.opts:
            self.toggle(k)

    def _enter(self, e):
        if self.page != "quiz" or isinstance(self.focus_get(), (tk.Text,)):
            return
        for b in (self.btn_validate, self.btn_next):
            if b.winfo_manager() and b["state"] == "normal":
                b.invoke()
                return

    # ---------- Paramètres ----------
    def _page_settings(self, f):
        head(f, "Connexion à OpenRouter", "Ta clé API reste sur cet ordinateur. Elle n'est pas intégrée au fichier EXE.")
        c = card(f, padx=24, pady=20)
        c.pack(fill="x", pady=(16, 0))
        tk.Label(c, text="Clé API OpenRouter", font=F(10, True), bg=C["card"]).pack(anchor="w")
        row = tk.Frame(c, bg=C["card"])
        row.pack(fill="x", pady=(5, 14))
        self.key_var = tk.StringVar(value=self.config_data.get("api_key", ""))
        self.key_entry = ttk.Entry(row, textvariable=self.key_var, show="•")
        self.key_entry.pack(side="left", fill="x", expand=True)
        Btn(row, "Afficher", lambda: self.key_entry.config(show="" if self.key_entry["show"] else "•"), "ghost", pady=6).pack(side="left", padx=(8, 0))
        self.model_vars = []
        for i, model in enumerate(self.config_data.get("models", DEFAULT_MODELS)):
            tk.Label(c, text=f"Modèle {i+1}", font=F(10, True), bg=C["card"]).pack(anchor="w")
            var = tk.StringVar(value=model)
            self.model_vars.append(var)
            ttk.Entry(c, textvariable=var).pack(fill="x", pady=(5, 12))
        row = tk.Frame(c, bg=C["card"])
        row.pack(fill="x", pady=(4, 0))
        Btn(row, "Enregistrer les paramètres", self.save_settings).pack(side="left")
        Btn(row, "Ouvrir le catalogue des modèles", lambda: webbrowser.open("https://openrouter.ai/models"), "ghost").pack(side="left", padx=8)
        Txt(f, "Les identifiants par défaut sont modifiables. Vérifie leur disponibilité et leur prix sur OpenRouter. Trois appels sont effectués par analyse.",
            color=C["muted"]).pack(fill="x", pady=16)

    def save_settings(self):
        self.config_data = {"api_key": self.key_var.get().strip(), "models": [v.get().strip() for v in self.model_vars]}
        if not self.config_data["api_key"]:
            messagebox.showwarning("Clé manquante", "Ajoute ta clé API OpenRouter.")
            return
        if any(not m for m in self.config_data["models"]):
            messagebox.showwarning("Modèle manquant", "Renseigne les trois identifiants de modèles.")
            return
        save_config(self.config_data)
        messagebox.showinfo("Paramètres", "Paramètres enregistrés sur cet ordinateur.")

    def save_settings_silent(self):
        self.config_data = {"api_key": self.key_var.get().strip(), "models": [v.get().strip() for v in self.model_vars]}
        save_config(self.config_data)

    # ---------- Import / analyse ----------
    def _page_import(self, f):
        head(f, "Importer les documents", "Le PDF d'examen est obligatoire. Le cours est facultatif, mais fortement recommandé pour fiabiliser le corrigé.")
        self.exam_label, self.course_label = self._picker(f, "Examen (PDF)", "Aucun examen sélectionné", "Choisir le PDF de l'examen", self.choose_exam)
        self.course_label = self._picker(f, "Cours (PDF, facultatif)", "Aucun cours sélectionné", "Choisir le PDF du cours (facultatif)", self.choose_course)[0]
        row = tk.Frame(f, bg=C["bg"])
        row.pack(fill="x", pady=(16, 0))
        self.analyze_btn = Btn(row, "Analyser le QCM avec les 3 IA", self.start_analysis)
        self.analyze_btn.pack(side="left")
        self.cancel_btn = Btn(row, "Annuler", self.cancel_analysis, "danger")
        self.cancel_btn.pack(side="left", padx=8)
        self.cancel_btn.enable(False)
        self.status = tk.Label(row, text="En attente.", font=F(10), fg=C["muted"], bg=C["bg"])
        self.status.pack(side="left", padx=10)
        self.rows_box = tk.Frame(f, bg=C["bg"])
        self.rows_box.pack(fill="x", pady=(14, 0))
        Txt(f, "Conseil : utilise un PDF où le texte peut être sélectionné avec la souris. Les PDF scannés ne sont pas encore pris en charge.",
            color=C["muted"]).pack(fill="x", pady=16, side="bottom")

    def _picker(self, f, title, empty, btn_text, cmd):
        c = card(f, padx=20, pady=14)
        c.pack(fill="x", pady=(14, 0))
        left = tk.Frame(c, bg=C["card"])
        left.pack(side="left", fill="x", expand=True)
        tk.Label(left, text=title, font=F(10, True), bg=C["card"]).pack(anchor="w")
        lbl = tk.Label(left, text=empty, font=F(10), fg=C["muted"], bg=C["card"])
        lbl.pack(anchor="w", pady=(2, 0))
        Btn(c, btn_text, cmd, "ghost").pack(side="right")
        return lbl, None

    def choose_exam(self):
        p = filedialog.askopenfilename(filetypes=[("PDF", "*.pdf")])
        if p:
            self.exam_path = p
            self.exam_label.config(text=Path(p).name, fg=C["text"])

    def choose_course(self):
        p = filedialog.askopenfilename(filetypes=[("PDF", "*.pdf")])
        if p:
            self.course_path = p
            self.course_label.config(text=Path(p).name, fg=C["text"])

    def build_rows(self, models):
        for w in self.rows_box.winfo_children():
            w.destroy()
        self.rows = []
        for m in models:
            c = card(self.rows_box, padx=16, pady=10)
            c.pack(fill="x", pady=3)
            top = tk.Frame(c, bg=C["card"])
            top.pack(fill="x")
            tk.Label(top, text=m, font=F(10, True), bg=C["card"]).pack(side="left")
            lbl = tk.Label(top, text="Démarrage…", font=F(10), fg=C["muted"], bg=C["card"])
            lbl.pack(side="right")
            bar = ttk.Progressbar(c, mode="indeterminate")
            bar.pack(fill="x", pady=(8, 0))
            bar.start(12)
            self.rows.append({"lbl": lbl, "bar": bar, "state": "run", "msg": "Démarrage…"})

    def start_analysis(self):
        if not self.config_data.get("api_key") and not self.key_var.get().strip():
            messagebox.showwarning("Configuration requise", "Configure d'abord ta clé API dans l'onglet Paramètres IA.")
            self.show("settings")
            return
        if not self.exam_path:
            messagebox.showwarning("PDF manquant", "Choisis d'abord un PDF d'examen.")
            return
        self.save_settings_silent()
        if not self.config_data["api_key"]:
            messagebox.showwarning("Configuration requise", "Configure d'abord ta clé API dans l'onglet Paramètres IA.")
            self.show("settings")
            return
        self.analyzing = True
        self.t0 = time.time()
        self.run_id += 1
        self.cancel = threading.Event()
        self.analyze_btn.enable(False)
        self.cancel_btn.enable(True)
        self.status.config(text="Lecture des PDF et analyse par les modèles IA…")
        self.build_rows(self.config_data["models"])
        self._name = Path(self.exam_path).stem
        threading.Thread(target=self._analysis_worker, daemon=True,
                         args=(self.run_id, self.cancel, self.exam_path, self.course_path, dict(self.config_data))).start()

    def _analysis_worker(self, rid, cancel, exam_path, course_path, cfg):
        def put(*a):
            self.events.put((rid,) + a)
        try:
            exam = pdf_text(exam_path)
            course = pdf_text(course_path) if course_path else ""
            put("status", "Analyse en parallèle par les trois modèles…")
            qs, errors = analyze_with_three_models(cfg["api_key"], cfg["models"], exam, course,
                                                   progress=lambda i, k, d: put("model", i, k, d), cancel=cancel)
            put("finished", qs, errors)
        except Cancelled:
            pass
        except Exception as e:
            put("failed", str(e))

    def cancel_analysis(self):
        self.cancel.set()
        self.run_id += 1  # les événements en retard sont ignorés
        self._end_analysis("Analyse annulée.")

    def _end_analysis(self, msg):
        self.analyzing = False
        self.analyze_btn.enable(True)
        self.cancel_btn.enable(False)
        for r in self.rows:
            r["bar"].stop()
        self.status.config(text=msg)

    def _poll(self):
        try:
            while True:
                ev = self.events.get_nowait()
                if ev[0] == self.run_id:
                    self._handle(ev[1:])
        except queue.Empty:
            pass
        if self.analyzing:
            el = int(time.time() - self.t0)
            for r in self.rows:
                if r["state"] == "run":
                    r["lbl"].config(text=f"{r['msg']} · {el} s (max {MODEL_DEADLINE // 60} min)")
        self.after(200, self._poll)

    def _handle(self, ev):
        kind = ev[0]
        if kind == "status":
            self.status.config(text=ev[1])
        elif kind == "model":
            _, i, k, d = ev
            r = self.rows[i]
            if k == "chars":
                r["msg"] = f"Réception… {d:,} car.".replace(",", " ")
            else:
                r["state"] = "ok" if k == "done" else "ko"
                r["bar"].stop()
                r["bar"].config(mode="determinate", value=100 if k == "done" else 0)
                if k == "done":
                    r["lbl"].config(text=f"Terminé · {d} question(s)", fg=C["ok"])
                else:
                    r["lbl"].config(text="Échec : " + d.split("—")[-1].strip()[:80], fg=C["ko"])
        elif kind == "finished":
            self.analysis_done(ev[1], ev[2])
        elif kind == "failed":
            self._end_analysis("Analyse interrompue.")
            messagebox.showerror("Erreur d'analyse", ev[1])

    def analysis_done(self, questions, errors):
        self._end_analysis(f"{len(questions)} question(s) détectée(s).")
        self.item = {"id": time.strftime("%Y%m%d-%H%M%S"), "name": self._name, "created": time.strftime("%d/%m/%Y %H:%M"),
                     "validated": False, "questions": questions, "attempts": []}
        self.questions = questions
        lib_save(self.item)
        self.refresh_library()
        self.populate_review()
        self.show("review")
        if errors:
            messagebox.showwarning("Analyse partielle", "Certains modèles n'ont pas répondu :\n" + "\n".join(errors))

    # ---------- Bibliothèque ----------
    def _page_library(self, f):
        head(f, "Bibliothèque", "Tes QCM restent enregistrés dans l'application : relance-les quand tu veux, sans refaire l'analyse.")
        self.lib_scroll = Scroll(f)
        self.lib_scroll.pack(fill="both", expand=True, pady=(14, 0))

    def refresh_library(self):
        s = self.lib_scroll
        s.clear()
        items = lib_list()
        if not items:
            c = card(s.inner, padx=24, pady=22)
            c.pack(fill="x", padx=(0, 8))
            Txt(c, "Aucun QCM enregistré pour le moment. Importe un PDF d'examen pour commencer.", color=C["muted"]).pack(fill="x")
            Btn(c, "Importer un examen", lambda: self.show("import")).pack(anchor="w", pady=(12, 0))
            return
        for it in items:
            c = card(s.inner, padx=20, pady=16)
            c.pack(fill="x", padx=(0, 8), pady=5)
            left = tk.Frame(c, bg=C["card"])
            left.pack(side="left", fill="x", expand=True)
            tk.Label(left, text=it["name"], font=F(12, True), bg=C["card"]).pack(anchor="w")
            meta = f"{len(it['questions'])} questions · créé le {it.get('created', '')}"
            full = [a for a in it.get("attempts", []) if not a.get("partial")]
            if full:
                meta += f" · dernier score {full[-1]['percent']:.0f} % · meilleur {max(a['percent'] for a in full):.0f} %"
            tk.Label(left, text=meta, font=F(9), fg=C["muted"], bg=C["card"]).pack(anchor="w", pady=(2, 6))
            ok = it.get("validated")
            chip(left, "Corrigé validé" if ok else "Corrigé à vérifier", C["ok"] if ok else C["warn"], C["ok_bg"] if ok else C["warn_bg"]).pack(anchor="w")
            btns = tk.Frame(c, bg=C["card"])
            btns.pack(side="right")
            Btn(btns, "Lancer l'examen", lambda it=it: self.open_item(it, True)).pack(side="left")
            Btn(btns, "Corrigé", lambda it=it: self.open_item(it, False), "ghost").pack(side="left", padx=6)
            Btn(btns, "Supprimer", lambda it=it: self.delete_item(it), "danger").pack(side="left")

    def delete_item(self, it):
        if messagebox.askyesno("Supprimer", f"Supprimer « {it['name']} » de la bibliothèque ?"):
            lib_delete(it)
            if self.item and self.item["id"] == it["id"]:
                self.item, self.questions = None, []
                self.populate_review()
                self.show_placeholder()
            self.refresh_library()

    def open_item(self, it, play):
        self.item = it
        self.questions = it["questions"]
        self.populate_review()
        if not play:
            self.show("review")
        elif it.get("validated") or not messagebox.askyesno("Corrigé non validé", "Ce QCM n'a pas encore de corrigé validé. Le vérifier maintenant ?"):
            self.start_run(list(range(len(self.questions))))
        else:
            self.show("review")

    # ---------- Vérification du corrigé ----------
    def _page_review(self, f):
        head(f, "Vérifier le corrigé proposé", "Coche les réponses que tu estimes correctes. Les propositions des IA ne sont pas des vérités garanties.")
        foot = tk.Frame(f, bg=C["bg"])
        foot.pack(side="bottom", fill="x", pady=(10, 0))
        Btn(foot, "Valider le corrigé et commencer", self.begin_quiz).pack(side="left")
        Btn(foot, "Enregistrer", self.save_review, "ghost").pack(side="left", padx=8)
        self.review_scroll = Scroll(f)
        self.review_scroll.pack(fill="both", expand=True, pady=(12, 0))
        self.populate_review()

    def sync_review(self):
        for i, vs in enumerate(self.review_vars):
            self.questions[i]["correct_answers"] = [k for k, v in vs.items() if v.get()]

    def save_review(self):
        if self.item:
            self.sync_review()
            lib_save(self.item)
            self.refresh_library()
            messagebox.showinfo("Corrigé", "Corrigé enregistré dans la bibliothèque.")

    def populate_review(self):
        s = self.review_scroll
        s.clear()
        self.review_vars = []
        if not self.questions:
            c = card(s.inner, padx=24, pady=20)
            c.pack(fill="x", padx=(0, 8))
            Txt(c, "Analyse d'abord un examen ou ouvre un QCM depuis la bibliothèque.", color=C["muted"]).pack(fill="x")
            return
        for i, q in enumerate(self.questions):
            c = card(s.inner, padx=20, pady=14)
            c.pack(fill="x", padx=(0, 8), pady=6)
            top = tk.Frame(c, bg=C["card"])
            top.pack(fill="x", pady=(0, 6))
            tk.Label(top, text=f"Question {q['number']}", font=F(11, True), bg=C["card"]).pack(side="left")
            conf = q.get("confidence", "Faible")
            fg, bg = CONF.get(conf, (C["ko"], C["ko_bg"]))
            chip(top, f"Confiance : {conf}", fg, bg).pack(side="left", padx=10)
            Btn(top, "Modifier", lambda i=i: self.edit_question(i), "ghost", padx=10, pady=3).pack(side="right")
            Txt(c, q["question"], size=10, bold=True).pack(fill="x", pady=(0, 6))
            vs = {}
            for opt in q["options"]:
                v = tk.BooleanVar(value=opt["id"].upper() in q["correct_answers"])
                vs[opt["id"]] = v
                cb = tk.Checkbutton(c, text=f"{opt['id']}. {opt['text']}", variable=v, bg=C["card"], activebackground=C["card"],
                                    font=F(10), anchor="w", justify="left", cursor="hand2", selectcolor="#FFFFFF")
                cb.bind("<Configure>", lambda e, cb=cb: cb.config(wraplength=max(e.width - 36, 80)))
                cb.pack(fill="x", pady=1)
            self.review_vars.append(vs)
            votes = q.get("model_votes", {})
            n = q.get("models_succeeded", 3)
            tk.Label(c, text="Votes des modèles : " + (", ".join(f"{k} {v}/{n}" for k, v in votes.items()) if votes else "non disponibles"),
                     font=F(9), fg=C["muted"], bg=C["card"]).pack(anchor="w", pady=(6, 0))
            if q.get("notes"):
                box = tk.Frame(c, bg=C["warn_bg"], padx=10, pady=6)
                box.pack(fill="x", pady=(6, 0))
                Txt(box, "À vérifier : " + q["notes"], size=9, color=C["warn"]).pack(fill="x")
            if q.get("explanation"):
                body = Txt(c, q["explanation"], size=9)
                tog = tk.Label(c, text="Voir l'analyse des IA ▾", fg=C["primary"], bg=C["card"], font=F(9, True), cursor="hand2")
                tog.pack(anchor="w", pady=(8, 0))

                def toggle(e, body=body, tog=tog):
                    if body.winfo_manager():
                        body.pack_forget()
                        tog.config(text="Voir l'analyse des IA ▾")
                    else:
                        body.pack(fill="x", pady=(4, 0))
                        tog.config(text="Masquer l'analyse ▴")
                tog.bind("<Button-1>", toggle)

    def edit_question(self, i):
        self.sync_review()
        q = self.questions[i]
        win = tk.Toplevel(self)
        win.title(f"Modifier la question {q['number']}")
        win.configure(bg=C["bg"], padx=20, pady=16)
        win.geometry("760x560")
        win.transient(self)
        win.grab_set()
        tk.Label(win, text="Énoncé", font=F(10, True), bg=C["bg"]).pack(anchor="w")
        st = tk.Text(win, height=5, wrap="word", font=F(10), relief="solid", bd=1)
        st.insert("1.0", q["question"])
        st.pack(fill="x", pady=(4, 12))
        tk.Label(win, text="Propositions", font=F(10, True), bg=C["bg"]).pack(anchor="w")
        entries = []
        for opt in q["options"]:
            r = tk.Frame(win, bg=C["bg"])
            r.pack(fill="x", pady=2)
            tk.Label(r, text=opt["id"], width=3, font=F(10, True), bg=C["bg"], fg=C["primary"]).pack(side="left")
            v = tk.StringVar(value=opt["text"])
            ttk.Entry(r, textvariable=v).pack(side="left", fill="x", expand=True)
            entries.append(v)

        def ok():
            q["question"] = st.get("1.0", "end").strip()
            for opt, v in zip(q["options"], entries):
                opt["text"] = v.get().strip()
            pos = self.review_scroll.canvas.yview()[0]
            win.destroy()
            self.populate_review()
            self.after(60, lambda: self.review_scroll.canvas.yview_moveto(pos))
        Btn(win, "Enregistrer", ok).pack(anchor="e", pady=14)

    def begin_quiz(self):
        if not self.questions:
            messagebox.showwarning("Aucun QCM", "Analyse d'abord un examen.")
            return
        self.sync_review()
        if any(not q["correct_answers"] for q in self.questions):
            if not messagebox.askyesno("Question sans réponse", "Au moins une question n'a aucune bonne réponse définie. Continuer quand même ?"):
                return
        if self.item:
            self.item["validated"] = True
            lib_save(self.item)
            self.refresh_library()
        self.start_run(list(range(len(self.questions))))

    # ---------- Examen ----------
    def _page_quiz(self, f):
        top = tk.Frame(f, bg=C["bg"])
        top.pack(fill="x")
        tk.Label(top, text="Examen interactif", font=F(20, True), bg=C["bg"]).pack(side="left")
        self.score_lbl = tk.Label(top, text="", font=F(11, True), fg=C["primary"], bg=C["bg"])
        self.score_lbl.pack(side="right")
        self.quiz_progress = tk.Label(f, text="Aucune session en cours", font=F(10), fg=C["muted"], bg=C["bg"])
        self.quiz_progress.pack(anchor="w", pady=(4, 6))
        self.bar = ttk.Progressbar(f, maximum=100)
        self.bar.pack(fill="x", pady=(0, 12))
        foot = tk.Frame(f, bg=C["bg"])
        foot.pack(side="bottom", fill="x", pady=(10, 0))
        self.btn_validate = Btn(foot, "Valider ma réponse", self.validate_answer)
        self.btn_next = Btn(foot, "Question suivante", self.next_question)
        self.btn_retry = Btn(foot, "Revoir mes erreurs", self.retry_errors)
        self.btn_restart = Btn(foot, "Recommencer", lambda: self.start_run(list(range(len(self.questions)))), "ghost")
        self.btn_lib = Btn(foot, "Bibliothèque", lambda: self.show("library"), "ghost")
        self.quiz_scroll = Scroll(f)
        self.quiz_scroll.pack(fill="both", expand=True)
        self.show_placeholder()

    def set_controls(self, *btns):
        for b in (self.btn_validate, self.btn_next, self.btn_retry, self.btn_restart, self.btn_lib):
            b.pack_forget()
        for b in btns:
            b.pack(side="left", padx=(0, 8))

    def show_placeholder(self):
        s = self.quiz_scroll
        s.clear()
        self.opts = {}
        c = card(s.inner, padx=24, pady=20)
        c.pack(fill="x", padx=(0, 8))
        Txt(c, "Valide d'abord un corrigé dans l'onglet précédent, ou lance un QCM depuis la bibliothèque.", color=C["muted"]).pack(fill="x")
        self.set_controls(self.btn_lib)

    def start_run(self, indices):
        if not indices:
            return
        self.run, self.pos, self.scores = indices, 0, {}
        self.show("quiz")
        self.show_question()

    def show_question(self):
        q = self.questions[self.run[self.pos]]
        self.answered = False
        self.quiz_progress.config(text=f"Question {self.pos + 1}/{len(self.run)}")
        self.bar["value"] = self.pos / len(self.run) * 100
        n = len(self.scores)
        self.score_lbl.config(text=f"Score : {sum(self.scores.values()):.1f} / {n}" if n else "")
        s = self.quiz_scroll
        s.clear()
        c = card(s.inner, padx=24, pady=20)
        c.pack(fill="x", padx=(0, 8), pady=(0, 10))
        Txt(c, q["question"], size=13, bold=True).pack(fill="x")
        Txt(c, "Coche toutes les propositions correctes (il peut y en avoir une, plusieurs ou aucune). Raccourcis : touches A, B, C… et Entrée.",
            size=9, color=C["muted"]).pack(fill="x", pady=(8, 0))
        self.opts = {}
        for opt in q["options"]:
            self._option_row(s.inner, opt)
        self.fb_holder = tk.Frame(s.inner, bg=C["bg"])
        self.fb_holder.pack(fill="x", padx=(0, 8), pady=(8, 0))
        self.btn_validate.enable(True)
        self.set_controls(self.btn_validate)

    def _option_row(self, parent, opt):
        row = tk.Frame(parent, bg=C["card"], highlightbackground=C["border"], highlightthickness=1, padx=14, pady=11, cursor="hand2")
        row.pack(fill="x", padx=(0, 8), pady=4)
        ind = tk.Label(row, text="☐", font=F(15), bg=C["card"], fg=C["muted"])
        ind.pack(side="left", padx=(0, 10))
        key = tk.Label(row, text=opt["id"], font=F(10, True), bg=C["card"], fg=C["primary"], width=2)
        key.pack(side="left")
        txt = Txt(row, opt["text"], size=11, bg=C["card"])
        txt.pack(side="left", fill="x", expand=True)
        k = opt["id"]
        for w in (row, ind, key, txt):
            w.bind("<Button-1>", lambda e, k=k: self.toggle(k))
        self.opts[k] = {"row": row, "w": (ind, key, txt), "on": False}

    def paint(self, k, mode=None):
        o = self.opts[k]
        if mode is None:
            mode = "on" if o["on"] else "off"
        bg, bd, mark, fg = {"off": (C["card"], C["border"], "☐", C["muted"]),
                            "on": (C["sel_bg"], C["primary"], "☑", C["primary"]),
                            "ok": (C["ok_bg"], C["ok"], "✔", C["ok"]),
                            "ko": (C["ko_bg"], C["ko"], "✘", C["ko"]),
                            "miss": (C["warn_bg"], C["warn"], "!", C["warn"])}[mode]
        o["row"].config(bg=bg, highlightbackground=bd)
        ind, key, txt = o["w"]
        ind.config(text=mark, fg=fg, bg=bg)
        key.config(bg=bg)
        txt.config(bg=bg)

    def toggle(self, k):
        if self.answered:
            return
        self.opts[k]["on"] = not self.opts[k]["on"]
        self.paint(k)

    def validate_answer(self):
        if self.answered:
            return
        self.answered = True
        qi = self.run[self.pos]
        q = self.questions[qi]
        chosen = {k for k, o in self.opts.items() if o["on"]}
        expected = set(q["correct_answers"])
        wrong = chosen - expected
        correct_chosen = chosen & expected
        score = 0.0 if wrong or not expected else len(correct_chosen) / len(expected)
        self.scores[qi] = score
        if wrong:
            reason = "Au moins une mauvaise proposition cochée : 0 pour cette question."
        elif not chosen:
            reason = "Aucune réponse cochée : 0 pour cette question."
        else:
            reason = f"{len(correct_chosen)}/{len(expected)} bonne(s) réponse(s) trouvée(s)."
        for k in self.opts:
            if k in expected and k in chosen:
                self.paint(k, "ok")
            elif k in chosen:
                self.paint(k, "ko")
            elif k in expected:
                self.paint(k, "miss")
            else:
                self.paint(k, "off")
        fg, bg, label = (C["ok"], C["ok_bg"], "Parfait") if score == 1 else \
                        (C["warn"], C["warn_bg"], "Partiel") if score > 0 else (C["ko"], C["ko_bg"], "Incorrect")
        c = tk.Frame(self.fb_holder, bg=bg, padx=20, pady=14)
        c.pack(fill="x")
        chip(c, label, "#FFFFFF", fg).pack(anchor="w")
        answer_text = ", ".join(sorted(expected)) or "Aucune"
        Txt(c, f"{reason}\nNote : {score*100:.1f}% de la question.\nRéponses attendues : {answer_text}", size=10, bold=True, color=fg).pack(fill="x", pady=(8, 0))
        if q.get("explanation"):
            Txt(c, q["explanation"], size=10).pack(fill="x", pady=(10, 0))
        if q.get("notes"):
            Txt(c, "À vérifier : " + q["notes"], size=9, color=C["warn"]).pack(fill="x", pady=(8, 0))
        self.score_lbl.config(text=f"Score : {sum(self.scores.values()):.1f} / {len(self.scores)}")
        last = self.pos + 1 >= len(self.run)
        self.btn_next.config(text="Voir les résultats" if last else "Question suivante")
        self.set_controls(self.btn_next)
        self.quiz_scroll.canvas.update_idletasks()
        self.quiz_scroll.canvas.yview_moveto(1)

    def next_question(self):
        if self.pos + 1 >= len(self.run):
            self.show_results()
            return
        self.pos += 1
        self.show_question()

    def retry_errors(self):
        self.start_run([i for i in self.run if self.scores.get(i, 0) < 1])

    def show_results(self):
        total = sum(self.scores.get(i, 0) for i in self.run)
        maximum = len(self.run)
        percent = (total / maximum * 100) if maximum else 0
        self.bar["value"] = 100
        self.quiz_progress.config(text="Examen terminé")
        self.score_lbl.config(text="")
        self.opts = {}
        color = C["ok"] if percent >= 70 else C["warn"] if percent >= 50 else C["ko"]
        s = self.quiz_scroll
        s.clear()
        c = card(s.inner, padx=24, pady=22)
        c.pack(fill="x", padx=(0, 8), pady=(0, 10))
        tk.Label(c, text="Examen terminé", font=F(12, True), fg=C["muted"], bg=C["card"]).pack(anchor="w")
        tk.Label(c, text=f"{total:.2f} / {maximum} points", font=F(30, True), fg=color, bg=C["card"]).pack(anchor="w", pady=(4, 0))
        tk.Label(c, text=f"{percent:.1f}%", font=F(14, True), fg=color, bg=C["card"]).pack(anchor="w")
        Txt(c, "Les résultats sont calculés question par question selon le barème défini.", size=9, color=C["muted"]).pack(fill="x", pady=(8, 0))
        for i in self.run:
            sc = self.scores.get(i, 0)
            r = card(s.inner, padx=16, pady=10)
            r.pack(fill="x", padx=(0, 8), pady=3)
            fg, bg = (C["ok"], C["ok_bg"]) if sc == 1 else (C["warn"], C["warn_bg"]) if sc > 0 else (C["ko"], C["ko_bg"])
            chip(r, f"{sc*100:.0f}%", fg, bg).pack(side="right")
            q = self.questions[i]
            stmt = q["question"].replace("\n", " ")
            tk.Label(r, text=f"Question {q['number']} — {stmt[:80]}{'…' if len(stmt) > 80 else ''}", font=F(10), bg=C["card"], anchor="w").pack(side="left")
        failed = any(self.scores.get(i, 0) < 1 for i in self.run)
        self.set_controls(*([self.btn_retry] if failed else []), self.btn_restart, self.btn_lib)
        full = len(self.run) == len(self.questions)
        attempt = {"date": time.strftime("%d/%m/%Y %H:%M"), "score": total, "maximum": maximum, "percent": percent, "partial": not full}
        try:
            if self.item:
                self.item.setdefault("attempts", []).append(attempt)
                lib_save(self.item)
                self.refresh_library()
            history = json.loads(HISTORY_PATH.read_text(encoding="utf-8")) if HISTORY_PATH.exists() else []
            history.append({"exam": (self.item or {}).get("name", ""), "score": total, "maximum": maximum, "percent": percent})
            HISTORY_PATH.write_text(json.dumps(history, indent=2, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass


if __name__ == "__main__":
    try:
        App().mainloop()
    except Exception as exc:
        messagebox.showerror("Erreur", f"{exc}\n\n{traceback.format_exc()}")
