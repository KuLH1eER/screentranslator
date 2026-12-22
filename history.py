# history.py — модуль истории переводов (SQLite)
import sqlite3
from datetime import datetime


class History:
    def __init__(self, path="history.db"):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute("""CREATE TABLE IF NOT EXISTS translation (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created TEXT NOT NULL,
            original TEXT NOT NULL,
            translated TEXT NOT NULL,
            service TEXT)""")

    def add(self, original, translated, service=None):
        with self.db:
            self.db.execute(
                "INSERT INTO translation (created, original, translated, service) VALUES (?, ?, ?, ?)",
                (datetime.now().isoformat(timespec="seconds"), original, translated, service))

    def search(self, word, limit=10):
        """Поиск по оригиналу и переводу (параметризованный запрос)."""
        return self.db.execute(
            "SELECT created, original, translated FROM translation "
            "WHERE original LIKE ? OR translated LIKE ? ORDER BY id DESC LIMIT ?",
            (f"%{word}%", f"%{word}%", limit)).fetchall()

    def count(self):
        return self.db.execute("SELECT COUNT(*) FROM translation").fetchone()[0]
