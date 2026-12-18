"""Saves your GA6 sign-in to .env on this laptop (never uploaded: .env is in .gitignore).

Get the quizSign token on the exam page while signed in: open
https://exam.sanand.workers.dev/tds-2026-09-ga6, press F12 -> Console, run
    copy(JSON.parse(localStorage.user).quizSign)
and paste it when asked (it stays hidden). The AI Pipe token is reused from the Telegram agent if present.
"""
import getpass
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
email = input("GA6 sign-in email (the one shown on the exam page): ").strip()
sign = getpass.getpass("GA6 quizSign token (hidden): ").strip()
if "@" not in email or len(sign) < 10:
    raise SystemExit("That email or token looks wrong; nothing saved.")
aipipe = ""
p2 = Path.home() / "tds-p2-agent" / ".env"
if p2.exists():
    m = re.search(r"^AIPIPE_TOKEN=(.+)$", p2.read_text(encoding="utf-8"), re.M)
    aipipe = m[1].strip() if m else ""
if not aipipe:
    aipipe = getpass.getpass("AI Pipe token (hidden): ").strip()
(HERE / ".env").write_text(f"EXAM_EMAIL={email}\nEXAM_QUIZSIGN={sign}\nAIPIPE_TOKEN={aipipe}\nLLM_MODEL=gpt-5.4-mini\n", encoding="utf-8")
print("Saved. Tell Claude 'done'.")
