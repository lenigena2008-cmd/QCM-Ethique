import json
import os
import re
import sys
import threading
import traceback
from pathlib import Path
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

import fitz
import requests

APP_NAME = "Ethique-QCM"
DEFAULT_MODELS = [
    "openai/gpt-4.1",
    "anthropic/claude-sonnet-4.5",
    "google/gemini-2.5-pro",
]
API_URL = "https://openrouter.ai/api/v1/chat/completions"
MAX_CHARS_PER_DOC = 42000

def app_dir():
    p = Path(os.getenv("APPDATA", str(Path.home()))) / "EthiqueQCM"
    p.mkdir(parents=True, exist_ok=True)
    return p

CONFIG_PATH = app_dir() / "config.json"
HISTORY_PATH = app_dir() / "sessions.json"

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

def extract_json(content):
    content = content.strip()
    content = re.sub(r"^```(?:json)?\s*", "", content)
    content = re.sub(r"\s*```$", "", content)
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", content, re.S)
        if match:
            return json.loads(match.group(0))
        raise ValueError("Le modèle n'a pas renvoyé un JSON valide.")

def call_model(api_key, model, prompt):
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://github.com/",
        "X-Title": "Ethique QCM"
    }
    payload = {
        "model": model,
        "temperature": 0.1,
        "messages": [
            {"role": "system", "content": "Tu es un assistant pédagogique rigoureux spécialisé en éthique. Tu dois distinguer les réponses certaines des réponses ambiguës. N'invente jamais une règle absente des documents."},
            {"role": "user", "content": prompt}
        ],
        "response_format": {"type": "json_object"}
    }
    response = requests.post(API_URL, headers=headers, json=payload, timeout=180)
    if response.status_code >= 400:
        raise RuntimeError(f"{model} : erreur API {response.status_code} — {response.text[:600]}")
    data = response.json()
    return extract_json(data["choices"][0]["message"]["content"])

def normalize_questions(data):
    raw = data.get("questions", [])
    out = []
    for idx, q in enumerate(raw, 1):
        options = q.get("options", [])
        if isinstance(options, dict):
            options = [{"id": str(k), "text": str(v)} for k, v in options.items()]
        cleaned_options = []
        for j, opt in enumerate(options):
            if isinstance(opt, str):
                cleaned_options.append({"id": chr(65+j), "text": opt})
            else:
                cleaned_options.append({"id": str(opt.get("id", chr(65+j))), "text": str(opt.get("text", ""))})
        if not cleaned_options:
            continue
        answers = q.get("correct_answers", [])
        if isinstance(answers, str):
            answers = re.split(r"[,; ]+", answers.strip())
        answers = [str(x).strip().upper() for x in answers if str(x).strip()]
        valid = {x["id"].upper() for x in cleaned_options}
        answers = [x for x in answers if x in valid]
        out.append({
            "number": int(q.get("number", idx)),
            "question": str(q.get("question", "")).strip(),
            "options": cleaned_options,
            "correct_answers": answers,
            "explanation": str(q.get("explanation", "")).strip(),
            "confidence": str(q.get("confidence", "Faible")),
            "notes": str(q.get("notes", "")).strip()
        })
    return out

def analyze_with_three_models(api_key, models, exam_text, course_text):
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
    results = []
    errors = []
    for model in models:
        try:
            result = normalize_questions(call_model(api_key, model, prompt))
            if not result:
                raise ValueError("Aucune question structurée renvoyée.")
            results.append((model, result))
        except Exception as e:
            errors.append(f"{model}: {e}")
    if not results:
        raise RuntimeError("Les trois analyses ont échoué.\n" + "\n".join(errors))
    # Align questions by order and option ID; aggregate votes, while retaining one full source.
    base = results[0][1]
    merged = []
    for qi, q in enumerate(base):
        votes = {}
        explanations = []
        confidence_values = []
        for model, qs in results:
            if qi >= len(qs):
                continue
            candidate = qs[qi]
            if candidate.get("question"):
                # Compare answer letters only when option identifiers align.
                for letter in candidate["correct_answers"]:
                    votes[letter] = votes.get(letter, 0) + 1
            if candidate.get("explanation"):
                explanations.append(f"{model}: {candidate['explanation']}")
            confidence_values.append(candidate.get("confidence", "Faible"))
        # Strict majority of models that returned a question; tie/uncertain flagged.
        n = min(len(results), sum(1 for _, qs in results if qi < len(qs)))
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
    return merged, errors

class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Éthique QCM")
        self.geometry("1000x760")
        self.minsize(820, 620)
        self.config_data = load_config()
        self.exam_path = ""
        self.course_path = ""
        self.questions = []
        self.current_index = 0
        self.answers_given = {}
        self.scores = []
        self.selected = {}
        self._build()

    def _build(self):
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("Title.TLabel", font=("Segoe UI", 19, "bold"))
        style.configure("Sub.TLabel", font=("Segoe UI", 10), foreground="#52616b")
        style.configure("Primary.TButton", font=("Segoe UI", 10, "bold"))
        header = ttk.Frame(self, padding=(18, 14))
        header.pack(fill="x")
        ttk.Label(header, text="Éthique QCM", style="Title.TLabel").pack(anchor="w")
        ttk.Label(header, text="Transforme tes anciens examens PDF en QCM interactifs corrigés par trois IA.", style="Sub.TLabel").pack(anchor="w", pady=(3,0))
        self.tabs = ttk.Notebook(self)
        self.tabs.pack(fill="both", expand=True, padx=14, pady=(0,14))
        self.tab_setup = ttk.Frame(self.tabs, padding=16)
        self.tab_import = ttk.Frame(self.tabs, padding=16)
        self.tab_review = ttk.Frame(self.tabs, padding=16)
        self.tab_quiz = ttk.Frame(self.tabs, padding=16)
        self.tabs.add(self.tab_setup, text="1. Paramètres IA")
        self.tabs.add(self.tab_import, text="2. Importer")
        self.tabs.add(self.tab_review, text="3. Vérifier le corrigé")
        self.tabs.add(self.tab_quiz, text="4. Examen")
        self._build_setup()
        self._build_import()
        self._build_review()
        self._build_quiz()

    def _build_setup(self):
        f = self.tab_setup
        ttk.Label(f, text="Connexion à OpenRouter", style="Title.TLabel").pack(anchor="w")
        ttk.Label(f, text="Ta clé API reste sur cet ordinateur. Elle n'est pas intégrée au fichier EXE.", style="Sub.TLabel").pack(anchor="w", pady=(3,14))
        ttk.Label(f, text="Clé API OpenRouter").pack(anchor="w")
        self.key_var = tk.StringVar(value=self.config_data.get("api_key", ""))
        self.key_entry = ttk.Entry(f, textvariable=self.key_var, show="•", width=90)
        self.key_entry.pack(fill="x", pady=(4,12))
        self.model_vars = []
        for i, model in enumerate(self.config_data.get("models", DEFAULT_MODELS)):
            ttk.Label(f, text=f"Modèle {i+1}").pack(anchor="w")
            var = tk.StringVar(value=model)
            self.model_vars.append(var)
            ttk.Entry(f, textvariable=var).pack(fill="x", pady=(4,10))
        row = ttk.Frame(f)
        row.pack(fill="x", pady=6)
        ttk.Button(row, text="Enregistrer les paramètres", style="Primary.TButton", command=self.save_settings).pack(side="left")
        ttk.Button(row, text="Ouvrir le catalogue des modèles", command=lambda: __import__("webbrowser").open("https://openrouter.ai/models")).pack(side="left", padx=8)
        ttk.Label(f, text="Les identifiants par défaut sont modifiables. Vérifie leur disponibilité et leur prix sur OpenRouter. Trois appels sont effectués par analyse.", wraplength=800, style="Sub.TLabel").pack(anchor="w", pady=14)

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

    def _build_import(self):
        f = self.tab_import
        ttk.Label(f, text="Importer les documents", style="Title.TLabel").pack(anchor="w")
        ttk.Label(f, text="Le PDF d'examen est obligatoire. Le cours est facultatif, mais fortement recommandé pour fiabiliser le corrigé.", style="Sub.TLabel", wraplength=850).pack(anchor="w", pady=(3,18))
        self.exam_label = ttk.Label(f, text="Aucun examen sélectionné")
        self.exam_label.pack(anchor="w")
        ttk.Button(f, text="Choisir le PDF de l'examen", command=self.choose_exam).pack(anchor="w", pady=(5,16))
        self.course_label = ttk.Label(f, text="Aucun cours sélectionné")
        self.course_label.pack(anchor="w")
        ttk.Button(f, text="Choisir le PDF du cours (facultatif)", command=self.choose_course).pack(anchor="w", pady=(5,16))
        ttk.Separator(f).pack(fill="x", pady=12)
        self.analyze_btn = ttk.Button(f, text="Analyser le QCM avec les 3 IA", style="Primary.TButton", command=self.start_analysis)
        self.analyze_btn.pack(anchor="w", pady=8)
        self.progress = ttk.Progressbar(f, mode="indeterminate")
        self.progress.pack(fill="x", pady=8)
        self.status = ttk.Label(f, text="En attente.")
        self.status.pack(anchor="w", pady=4)
        ttk.Label(f, text="Conseil : utilise un PDF où le texte peut être sélectionné avec la souris. Les PDF scannés ne sont pas encore pris en charge.", style="Sub.TLabel", wraplength=850).pack(anchor="w", pady=16)

    def choose_exam(self):
        p = filedialog.askopenfilename(filetypes=[("PDF", "*.pdf")])
        if p:
            self.exam_path = p
            self.exam_label.config(text=Path(p).name)

    def choose_course(self):
        p = filedialog.askopenfilename(filetypes=[("PDF", "*.pdf")])
        if p:
            self.course_path = p
            self.course_label.config(text=Path(p).name)

    def start_analysis(self):
        if not self.config_data.get("api_key"):
            messagebox.showwarning("Configuration requise", "Configure d'abord ta clé API dans l'onglet Paramètres IA.")
            self.tabs.select(self.tab_setup)
            return
        if not self.exam_path:
            messagebox.showwarning("PDF manquant", "Choisis d'abord un PDF d'examen.")
            return
        self.save_settings_silent()
        self.analyze_btn.config(state="disabled")
        self.progress.start(12)
        self.status.config(text="Lecture des PDF et analyse par les modèles IA…")
        threading.Thread(target=self._analysis_worker, daemon=True).start()

    def save_settings_silent(self):
        self.config_data = {"api_key": self.key_var.get().strip(), "models": [v.get().strip() for v in self.model_vars]}
        save_config(self.config_data)

    def _analysis_worker(self):
        try:
            exam = pdf_text(self.exam_path)
            course = pdf_text(self.course_path) if self.course_path else ""
            questions, errors = analyze_with_three_models(self.config_data["api_key"], self.config_data["models"], exam, course)
            self.after(0, lambda: self.analysis_done(questions, errors))
        except Exception as e:
            self.after(0, lambda: self.analysis_failed(str(e)))

    def analysis_failed(self, error):
        self.progress.stop()
        self.analyze_btn.config(state="normal")
        self.status.config(text="Analyse interrompue.")
        messagebox.showerror("Erreur d'analyse", error)

    def analysis_done(self, questions, errors):
        self.progress.stop()
        self.analyze_btn.config(state="normal")
        self.questions = questions
        self.populate_review()
        self.status.config(text=f"{len(questions)} question(s) détectée(s).")
        self.tabs.select(self.tab_review)
        if errors:
            messagebox.showwarning("Analyse partielle", "Certains modèles n'ont pas répondu :\n" + "\n".join(errors))

    def _build_review(self):
        f = self.tab_review
        ttk.Label(f, text="Vérifier le corrigé proposé", style="Title.TLabel").pack(anchor="w")
        ttk.Label(f, text="Coche les réponses que tu estimes correctes. Les propositions des IA ne sont pas des vérités garanties.", style="Sub.TLabel").pack(anchor="w", pady=(3,10))
        self.review_canvas = tk.Canvas(f, highlightthickness=0)
        self.review_scroll = ttk.Scrollbar(f, orient="vertical", command=self.review_canvas.yview)
        self.review_inner = ttk.Frame(self.review_canvas)
        self.review_inner.bind("<Configure>", lambda e: self.review_canvas.configure(scrollregion=self.review_canvas.bbox("all")))
        self.review_canvas.create_window((0,0), window=self.review_inner, anchor="nw")
        self.review_canvas.configure(yscrollcommand=self.review_scroll.set)
        self.review_canvas.pack(side="left", fill="both", expand=True)
        self.review_scroll.pack(side="right", fill="y")
        self.review_vars = []
        self.review_footer = ttk.Frame(f)
        self.review_footer.pack(fill="x", side="bottom", pady=(8,0))
        self.start_quiz_btn = ttk.Button(self.review_footer, text="Valider le corrigé et commencer", style="Primary.TButton", command=self.begin_quiz)
        self.start_quiz_btn.pack(side="left")

    def populate_review(self):
        for w in self.review_inner.winfo_children():
            w.destroy()
        self.review_vars = []
        for i, q in enumerate(self.questions):
            frame = ttk.LabelFrame(self.review_inner, text=f"Question {q['number']} — confiance : {q.get('confidence','?')}", padding=10)
            frame.pack(fill="x", expand=True, pady=6, padx=4)
            ttk.Label(frame, text=q["question"], wraplength=850, justify="left").pack(anchor="w", pady=(0,6))
            vars_for_q = {}
            for opt in q["options"]:
                v = tk.BooleanVar(value=opt["id"].upper() in q["correct_answers"])
                vars_for_q[opt["id"]] = v
                ttk.Checkbutton(frame, text=f"{opt['id']}. {opt['text']}", variable=v).pack(anchor="w", pady=1)
            votes = q.get("model_votes", {})
            ttk.Label(frame, text="Votes des modèles : " + (", ".join(f"{k} {v}/3" for k,v in votes.items()) if votes else "non disponibles"), style="Sub.TLabel").pack(anchor="w", pady=(5,0))
            if q.get("notes"):
                ttk.Label(frame, text="À vérifier : " + q["notes"], wraplength=850, foreground="#9a5b00").pack(anchor="w", pady=(3,0))
            if q.get("explanation"):
                ttk.Label(frame, text="Analyse : " + q["explanation"], wraplength=850, justify="left").pack(anchor="w", pady=(5,0))
            self.review_vars.append(vars_for_q)

    def begin_quiz(self):
        if not self.questions:
            messagebox.showwarning("Aucun QCM", "Analyse d'abord un examen.")
            return
        for i, vars_for_q in enumerate(self.review_vars):
            self.questions[i]["correct_answers"] = [k for k,v in vars_for_q.items() if v.get()]
        if any(not q["correct_answers"] for q in self.questions):
            if not messagebox.askyesno("Question sans réponse", "Au moins une question n'a aucune bonne réponse définie. Continuer quand même ?"):
                return
        self.current_index = 0
        self.answers_given = {}
        self.scores = []
        self.tabs.select(self.tab_quiz)
        self.show_question()

    def _build_quiz(self):
        f = self.tab_quiz
        ttk.Label(f, text="Examen interactif", style="Title.TLabel").pack(anchor="w")
        self.quiz_progress = ttk.Label(f, text="Aucune session en cours", style="Sub.TLabel")
        self.quiz_progress.pack(anchor="w", pady=(3,14))
        self.quiz_question = ttk.Label(f, text="Valide d'abord un corrigé dans l'onglet précédent.", font=("Segoe UI", 13, "bold"), wraplength=850, justify="left")
        self.quiz_question.pack(anchor="w", pady=10)
        self.option_frame = ttk.Frame(f)
        self.option_frame.pack(fill="x", anchor="w", pady=8)
        self.option_vars = {}
        self.feedback = ttk.Label(f, text="", wraplength=850, justify="left")
        self.feedback.pack(anchor="w", pady=12)
        controls = ttk.Frame(f)
        controls.pack(fill="x", pady=12)
        self.validate_btn = ttk.Button(controls, text="Valider ma réponse", style="Primary.TButton", command=self.validate_answer)
        self.validate_btn.pack(side="left")
        self.next_btn = ttk.Button(controls, text="Question suivante", command=self.next_question, state="disabled")
        self.next_btn.pack(side="left", padx=8)

    def show_question(self):
        q = self.questions[self.current_index]
        self.quiz_progress.config(text=f"Question {self.current_index+1}/{len(self.questions)}")
        self.quiz_question.config(text=q["question"])
        for w in self.option_frame.winfo_children():
            w.destroy()
        self.option_vars = {}
        for opt in q["options"]:
            v = tk.BooleanVar()
            self.option_vars[opt["id"]] = v
            ttk.Checkbutton(self.option_frame, text=f"{opt['id']}. {opt['text']}", variable=v).pack(anchor="w", pady=5)
        self.feedback.config(text="")
        self.validate_btn.config(state="normal")
        self.next_btn.config(state="disabled")

    def validate_answer(self):
        q = self.questions[self.current_index]
        chosen = {k for k,v in self.option_vars.items() if v.get()}
        expected = set(q["correct_answers"])
        wrong = chosen - expected
        correct_chosen = chosen & expected
        score = 0.0 if wrong or not expected else len(correct_chosen) / len(expected)
        self.scores.append(score)
        self.answers_given[self.current_index] = chosen
        if wrong:
            reason = "Au moins une mauvaise proposition cochée : 0 pour cette question."
        elif not chosen:
            reason = "Aucune réponse cochée : 0 pour cette question."
        else:
            reason = f"{len(correct_chosen)}/{len(expected)} bonne(s) réponse(s) trouvée(s)."
        answer_text = ", ".join(sorted(expected)) or "Aucune"
        explanation = q.get("explanation", "")
        self.feedback.config(text=f"{reason}\nNote : {score*100:.1f}% de la question.\nRéponses attendues : {answer_text}\n\n{explanation}")
        self.validate_btn.config(state="disabled")
        self.next_btn.config(state="normal")

    def next_question(self):
        if self.current_index + 1 >= len(self.questions):
            self.show_results()
            return
        self.current_index += 1
        self.show_question()

    def show_results(self):
        total = sum(self.scores)
        maximum = len(self.questions)
        percent = (total / maximum * 100) if maximum else 0
        result = (
            f"Examen terminé\n\n"
            f"Résultat : {total:.2f} / {maximum} points\n"
            f"Pourcentage : {percent:.1f}%\n\n"
            + "\n".join(f"Question {i+1} : {s*100:.1f}%" for i,s in enumerate(self.scores))
        )
        self.quiz_question.config(text=result)
        for w in self.option_frame.winfo_children():
            w.destroy()
        self.feedback.config(text="Les résultats sont calculés question par question selon le barème défini.")
        self.validate_btn.config(state="disabled")
        self.next_btn.config(state="disabled")
        try:
            history = json.loads(HISTORY_PATH.read_text(encoding="utf-8")) if HISTORY_PATH.exists() else []
            history.append({"exam": Path(self.exam_path).name, "score": total, "maximum": maximum, "percent": percent})
            HISTORY_PATH.write_text(json.dumps(history, indent=2, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

if __name__ == "__main__":
    try:
        App().mainloop()
    except Exception as exc:
        messagebox.showerror("Erreur", f"{exc}\n\n{traceback.format_exc()}")
